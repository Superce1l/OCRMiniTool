# -*- coding: utf-8 -*-
"""tests/test_jobs_api.py — E18：异步识别任务（/api/jobs）、OpenAPI 文档、--port

契约（第七批）：
  • POST /api/jobs {paths,…} → 200 {ok, job}（立即返回；JSON 直读，路径校验与
    /api/recognize 同一套）；已有任务在跑 → 409（不排队）
  • GET /api/jobs/{id} → 状态/结果（running / done / error / cancelled）；
    未知 id → 404（err.noJob）；GET /api/jobs → 摘要列表（不带 result 正文）
  • POST /api/jobs/{id}/cancel → 与 GUI 取消同一事件 → 任务变 cancelled
  • 只保留最近 MAX_JOBS 个已结束任务
  • GET /api/openapi.json → OpenAPI 3.0.3；server 里每条路由都必须出现在文档里，
    文档也不能凭空多出路由（双向契约）；$ref 全部可解析
  • GET /api/output-asset / /api/history-thumb → 图片字节 / 404
  • app_webview.parse_port：--port N / --port=N / OCRMT_PORT / 0；非法 → 0
  • 固定端口被占 → 回退随机端口（应用照常启动）

真起 127.0.0.1 随机端口服务；settings/outputs/logs 全部重定向到临时目录。
"""
import http.client
import json
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

import applog  # noqa: E402
import app_webview  # noqa: E402
import openapi_schema  # noqa: E402
import webview_backend as wb  # noqa: E402
import webview_server as ws  # noqa: E402
from ocr_engine import EngineError  # noqa: E402


def _rmtree(p: Path):
    import shutil
    shutil.rmtree(p, ignore_errors=True)


def _request(port: int, method: str, path: str, body=None, ctype="application/json",
             timeout=30):
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                 method=method,
                                 headers={"Content-Type": ctype} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def _json_req(port, method, path, body=None):
    code, headers, raw = _request(port, method, path, body)
    return code, json.loads(raw.decode("utf-8"))


def _wait(status_fn, want, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if status_fn() in want:
            return True
        time.sleep(0.02)
    return False


class ParsePortTest(unittest.TestCase):
    def test_flag_and_env(self):
        self.assertEqual(app_webview.parse_port(["--port", "8770"], {}), 8770)
        self.assertEqual(app_webview.parse_port(["--port=9000"], {}), 9000)
        self.assertEqual(app_webview.parse_port(["--x", "--port", "1"], {}), 1)
        self.assertEqual(app_webview.parse_port([], {"OCRMT_PORT": "9123"}), 9123)
        self.assertEqual(app_webview.parse_port([], {}), 0)
        self.assertEqual(app_webview.parse_port(["--port", "0"], {"OCRMT_PORT": "9"}), 0)

    def test_invalid_values_fall_back_to_zero(self):
        import contextlib
        import io
        for argv, env in ((["--port", "abc"], {}), (["--port", "-1"], {}),
                          (["--port", "65536"], {}), ([], {"OCRMT_PORT": ""}),
                          (["--port"], {"OCRMT_PORT": "x"}), (["--port", ""], {})):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(app_webview.parse_port(argv, env), 0, (argv, env))

    def test_precedence_flag_over_env(self):
        self.assertEqual(app_webview.parse_port(["--port=5"], {"OCRMT_PORT": "6"}), 5)


class OpenApiDocTest(unittest.TestCase):
    def setUp(self):
        self.doc = openapi_schema.build_openapi("1.9.0")

    def _walk_refs(self, o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "$ref":
                    yield v
                else:
                    yield from self._walk_refs(v)
        elif isinstance(o, list):
            for v in o:
                yield from self._walk_refs(v)

    def test_document_shape(self):
        self.assertEqual(self.doc["openapi"], "3.0.3")
        self.assertIn("1.9.0", self.doc["info"]["description"])
        self.assertIn("/api/jobs/{id}", self.doc["paths"])
        self.assertIn("/api/output-asset", self.doc["paths"])
        self.assertIn("/api/history-thumb", self.doc["paths"])
        json.dumps(self.doc)

    def test_all_refs_resolve(self):
        schemas = set(self.doc["components"]["schemas"])
        for ref in self._walk_refs(self.doc):
            self.assertIn(ref.rsplit("/", 1)[-1], schemas, ref)

    def test_every_operation_has_200_and_unique_id(self):
        ids = []
        for path, item in self.doc["paths"].items():
            for method, op in item.items():
                self.assertIn("200", op["responses"], (path, method))
                self.assertTrue(op.get("summary"), (path, method))
                ids.append(op["operationId"])
        self.assertEqual(len(ids), len(set(ids)), "operationId 必须唯一")

    def test_server_routes_match_document(self):
        """webview_server.py 里每条 /api 路由都在文档里；文档也不凭空多路由。"""
        src = (ROOT / "webview_server.py").read_text(encoding="utf-8")
        exact = set(re.findall(r'path == "(/api/[A-Za-z0-9.\-/]+|/health)"', src))
        prefixes = set(re.findall(r'path\.startswith\("(/api/[A-Za-z0-9.\-/]+)"\)', src))
        doc_paths = set(self.doc["paths"])
        missing = sorted(p for p in exact if p not in doc_paths)
        self.assertEqual(missing, [], f"server 有路由未写进文档：{missing}")
        # 前缀路由：/api/jobs/ 覆盖 /api/jobs/{id} 与 /api/jobs/{id}/cancel
        for pre in prefixes:
            self.assertTrue(any(dp.startswith(pre) for dp in doc_paths), pre)
        uncovered = sorted(
            dp for dp in doc_paths
            if dp not in exact and not any(dp.startswith(pre) for pre in prefixes))
        self.assertEqual(uncovered, [], f"文档里有 server 没有的路由：{uncovered}")

    def test_job_schema_statuses(self):
        job = self.doc["components"]["schemas"]["Job"]
        self.assertEqual(job["properties"]["status"]["enum"],
                         ["running", "done", "error", "cancelled"])


class PortFallbackTest(unittest.TestCase):
    def test_reuse_address_is_off(self):
        """SO_REUSEADDR 在 Windows 上允许第二个进程绑到已在监听的端口——必须关掉。"""
        self.assertIs(ws._QuietServer.allow_reuse_address, False)

    def test_occupied_port_falls_back_to_random(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy = sock.getsockname()[1]
        self._run_fallback_case(busy, sock)

    def test_port_held_by_reuse_address_listener_falls_back(self):
        """残留实例也设了 SO_REUSEADDR（旧版 HTTPServer 默认行为）时同样要回退。"""
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy = sock.getsockname()[1]
        self._run_fallback_case(busy, sock)

    def _run_fallback_case(self, busy, sock):
        tmp = Path(tempfile.mkdtemp(prefix="ocr_port_"))
        patches = [
            mock.patch.object(wb, "SETTINGS_FILE", tmp / "settings.json"),
            mock.patch.object(wb, "OUTPUT_DIR", tmp / "outputs"),
            mock.patch.object(applog, "_DIR", tmp / "logs"),
        ]
        (tmp / "outputs").mkdir()
        for p in patches:
            p.start()
        try:
            with mock.patch.object(ws, "log_warn") as lw:
                srv = ws.WebViewServer(port=busy)
                port = srv.start()
            self.assertNotEqual(port, busy, "被占端口必须回退")
            self.assertTrue(lw.called, "回退要记日志")
            srv.stop()
            srv2 = ws.WebViewServer(port=0)
            self.assertTrue(srv2.start() > 0)
            srv2.stop()
        finally:
            sock.close()
            applog._FH = None
            for p in patches:
                p.stop()
            _rmtree(tmp)


class JobsApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ocr_jobs_"))
        cls.out = cls.tmp / "outputs"
        cls.out.mkdir()
        (cls.tmp / "settings.json").write_text(json.dumps({"lang": "zh"}),
                                               encoding="utf-8")
        cls._patches = [
            mock.patch.object(wb, "SETTINGS_FILE", cls.tmp / "settings.json"),
            mock.patch.object(wb, "OUTPUT_DIR", cls.out),
            mock.patch.object(applog, "_DIR", cls.tmp / "logs"),
        ]
        for p in cls._patches:
            p.start()
        applog._FH = None
        applog._CURRENT_MONTH = ""
        cls.server = ws.WebViewServer(port=0)
        cls.server.start()
        cls.port = cls.server.port
        cls.src = cls.tmp / "src"
        cls.src.mkdir()
        cls.png = cls.src / "a.png"
        Image.new("RGB", (20, 20), (1, 2, 3)).save(cls.png)
        cls.png2 = cls.src / "b.png"
        Image.new("RGB", (20, 20), (3, 2, 1)).save(cls.png2)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.server.stop()
        finally:
            applog._FH = None
            for p in cls._patches:
                p.stop()
            _rmtree(cls.tmp)

    def setUp(self):
        self.backend = self.server.backend
        self.backend._jobs.clear()
        self.backend._job_running = None
        self.backend.cancel_event.clear()

    def _install(self, fn):
        patcher = mock.patch.object(self.backend, "recognize", side_effect=fn)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ── 生命周期 ─────────────────────────────────────────────
    def test_job_lifecycle_done(self):
        events = []

        def fake(opts, progress_cb=None):
            progress_cb(0.5, "一半")
            events.append("run")
            (self.out / "a.md").write_text("结果", encoding="utf-8")
            return {"mode": "merged", "text": "结果", "pages": ["结果"],
                    "outPath": str(self.out / "a.md"), "elapsed": 0.2,
                    "cancelled": False}
        self._install(fake)
        code, data = _json_req(self.port, "POST", "/api/jobs",
                               {"paths": [str(self.png)], "prompt": "hi"})
        self.assertEqual(code, 200)
        self.assertIs(data["ok"], True)
        job = data["job"]
        self.assertEqual(job["status"], "running")
        self.assertFalse(job["resultAvailable"])
        jid = job["id"]
        self.assertTrue(_wait(lambda: self.backend.get_job(jid)["status"],
                              {"done"}))
        code, view = _json_req(self.port, "GET", f"/api/jobs/{jid}")
        self.assertEqual(code, 200)
        self.assertEqual(view["status"], "done")
        self.assertTrue(view["resultAvailable"])
        self.assertEqual(view["result"]["text"], "结果")
        self.assertEqual(view["pages"], 1)
        self.assertEqual(events, ["run"])

    def test_busy_rejected_with_409(self):
        gate = threading.Event()

        def slow(opts, progress_cb=None):
            gate.wait(10)
            return {"mode": "merged", "text": "x", "pages": ["x"],
                    "outPath": "", "elapsed": 0, "cancelled": False}
        self._install(slow)
        code, first = _json_req(self.port, "POST", "/api/jobs", {"paths": [str(self.png)]})
        self.assertEqual(code, 200)
        try:
            code2, second = _json_req(self.port, "POST", "/api/jobs",
                                      {"paths": [str(self.png2)]})
            self.assertEqual(code2, 409, "已有任务在跑：不排队，直接 409")
            self.assertIn("error", second)
        finally:
            gate.set()
        self.assertTrue(_wait(lambda: self.backend.get_job(first["job"]["id"])["status"],
                              {"done"}))

    def test_cancel_makes_job_cancelled(self):
        gate = threading.Event()

        def slow(opts, progress_cb=None):
            gate.wait(10)
            return {"text": "", "pages": [], "outPath": "", "elapsed": 0,
                    "cancelled": True}
        self._install(slow)
        _, data = _json_req(self.port, "POST", "/api/jobs", {"paths": [str(self.png)]})
        jid = data["job"]["id"]
        code, _ = _json_req(self.port, "POST", f"/api/jobs/{jid}/cancel", {})
        self.assertEqual(code, 200)
        self.assertTrue(self.backend.cancel_event.is_set(), "与 GUI 取消同一事件")
        gate.set()
        self.assertTrue(_wait(lambda: self.backend.get_job(jid)["status"],
                              {"cancelled"}))
        # 已结束的任务再取消 → 404
        code, _ = _json_req(self.port, "POST", f"/api/jobs/{jid}/cancel", {})
        self.assertEqual(code, 404)
        self.backend.cancel_event.clear()

    def test_error_status(self):
        def boom(opts, progress_cb=None):
            raise EngineError("推理失败")
        self._install(boom)
        _, data = _json_req(self.port, "POST", "/api/jobs", {"paths": [str(self.png)]})
        jid = data["job"]["id"]
        self.assertTrue(_wait(lambda: self.backend.get_job(jid)["status"], {"error"}))
        view = self.backend.get_job(jid)
        self.assertIn("推理失败", view["error"])
        self.assertFalse(view["resultAvailable"])

    def test_unknown_job_404(self):
        code, data = _json_req(self.port, "GET", "/api/jobs/nope")
        self.assertEqual(code, 404)
        self.assertTrue(data["error"]["message"])
        code, _ = _json_req(self.port, "GET", "/api/jobs/a/b")
        self.assertEqual(code, 404)

    def test_list_is_summary_without_result(self):
        def fake(opts, progress_cb=None):
            return {"mode": "batch", "items": [{"name": "a.png", "ok": True}],
                    "text": "x", "pages": [], "elapsed": 0, "cancelled": False,
                    "total": 1, "done": 1}
        self._install(fake)
        _, data = _json_req(self.port, "POST", "/api/jobs",
                            {"paths": [str(self.png)], "mode": "batch"})
        jid = data["job"]["id"]
        self.assertTrue(_wait(lambda: self.backend.get_job(jid)["status"], {"done"}))
        code, listing = _json_req(self.port, "GET", "/api/jobs")
        self.assertEqual(code, 200)
        self.assertEqual(len(listing["jobs"]), 1)
        item = listing["jobs"][0]
        self.assertNotIn("result", item)
        self.assertEqual((item["done"], item["total"]), (1, 1))
        self.assertEqual(item["status"], "done")

    def test_bad_requests(self):
        for body, want in (({"paths": []}, 400),
                           ({"paths": ["relative.png"]}, 400),
                           ({"paths": [str(self.png)], "mode": "weird"}, 400)):
            code, data = _json_req(self.port, "POST", "/api/jobs", body)
            self.assertEqual(code, want, body)

    def test_opts_forwarded(self):
        seen = {}

        def fake(opts, progress_cb=None):
            seen.update(opts)
            return {"mode": "merged", "text": "x", "pages": ["x"], "outPath": "",
                    "elapsed": 0, "cancelled": False}
        self._install(fake)
        code, _ = _json_req(self.port, "POST", "/api/jobs",
                            {"paths": [str(self.png)], "prompt": "p",
                             "name": "自定义", "mode": "merged"})
        self.assertEqual(code, 200)
        self.assertTrue(_wait(lambda: "name" in seen, {True}))
        self.assertEqual(seen["name"], "自定义")
        self.assertEqual(seen["prompt"], "p")
        self.assertEqual(seen["names"], ["a.png"])
        self.assertEqual(seen["mode"], "merged")

    def test_eviction_keeps_last_max_jobs(self):
        def fake(opts, progress_cb=None):
            return {"mode": "merged", "text": "x", "pages": ["x"], "outPath": "",
                    "elapsed": 0, "cancelled": False}
        self._install(fake)
        ids = []
        for _ in range(wb.MAX_JOBS + 5):
            _, data = _json_req(self.port, "POST", "/api/jobs",
                                {"paths": [str(self.png)]})
            ids.append(data["job"]["id"])
            self.assertTrue(_wait(lambda j=data["job"]["id"]:
                                  self.backend.get_job(j)["status"], {"done"}))
        self.assertLessEqual(len(self.backend._jobs), wb.MAX_JOBS)
        self.assertIsNone(self.backend.get_job(ids[0]), "最早的应被淘汰")
        self.assertIsNotNone(self.backend.get_job(ids[-1]), "最新的必须保留")

    # ── 评审整改：线程/取消/请求行 的健壮性 ───────────────────
    def test_cancel_before_worker_starts_is_not_lost(self):
        """取消请求落在 recognize() 进门 clear() 之前：进度回调要把事件重新置上。"""
        started = threading.Event()

        def fake(opts, progress_cb=None):
            self.backend.cancel_event.clear()          # 真实 recognize() 的进门动作
            started.set()
            progress_cb(0.1, "准备")                    # 引擎首组推理前的第一次回调
            time.sleep(0.05)
            if self.backend.cancel_event.is_set():
                return {"text": "", "pages": [], "outPath": "", "elapsed": 0,
                        "cancelled": True}
            return {"text": "x", "pages": ["x"], "outPath": "", "elapsed": 0,
                    "cancelled": False}
        self._install(fake)
        _, data = _json_req(self.port, "POST", "/api/jobs", {"paths": [str(self.png)]})
        jid = data["job"]["id"]
        self.assertTrue(started.wait(5))
        code, _ = _json_req(self.port, "POST", f"/api/jobs/{jid}/cancel", {})
        self.assertEqual(code, 200)
        self.assertTrue(_wait(lambda: self.backend.get_job(jid)["status"], {"cancelled"}))
        view = self.backend.get_job(jid)
        self.assertTrue(view["cancelRequested"])
        self.backend.cancel_event.clear()

    def test_thread_start_failure_does_not_wedge_jobs(self):
        with mock.patch.object(threading, "Thread") as th:
            th.return_value.start.side_effect = RuntimeError("can't start")
            with self.assertRaises(RuntimeError):
                self.backend.start_job({"paths": [str(self.png)]})
        self.assertIsNone(self.backend._job_running, "起不来线程不能留一个永远在跑的任务")
        self.assertEqual(self.backend._jobs, {})
        # 之后的任务照常
        self._install(lambda opts, progress_cb=None: {"text": "x", "pages": ["x"],
                                                      "outPath": "", "elapsed": 0,
                                                      "cancelled": False})
        _, data = _json_req(self.port, "POST", "/api/jobs", {"paths": [str(self.png)]})
        self.assertIn(data["job"]["status"], ("running", "done"))
        self.assertTrue(_wait(lambda: self.backend.get_job(data["job"]["id"])["status"],
                              {"done"}))

    def test_base_exception_in_worker_marks_error(self):
        def boom(opts, progress_cb=None):
            raise KeyboardInterrupt()
        self._install(boom)
        _, data = _json_req(self.port, "POST", "/api/jobs", {"paths": [str(self.png)]})
        jid = data["job"]["id"]
        self.assertTrue(_wait(lambda: self.backend.get_job(jid)["status"], {"error"}))
        self.assertIsNone(self.backend._job_running)

    def test_binary_route_oserror_is_404(self):
        with mock.patch.object(self.backend, "read_output_asset",
                               side_effect=PermissionError("locked")):
            code, _, raw = _request(self.port, "GET",
                                    "/api/output-asset?path=doc_assets%2Fpage1_img1.png")
        self.assertEqual(code, 404)
        self.assertIn(b"error", raw)

    def test_malformed_request_target_is_handled(self):
        """非法 request-target：要回一个 4xx（旧版是连接直接断 + 栈），不能 5xx。"""
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
            s.sendall(b"GET //[ HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nConnection: close\r\n\r\n"
                      % self.port)
            head = s.recv(4096).split(b"\r\n", 1)[0]
        m = re.search(rb"HTTP/1\.[01] (\d{3})", head)
        self.assertIsNotNone(m, head)
        self.assertIn(int(m.group(1)), (400, 404), head)


class BinaryRoutesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ocr_bin_"))
        cls.out = cls.tmp / "outputs"
        cls.out.mkdir()
        (cls.tmp / "settings.json").write_text("{}", encoding="utf-8")
        cls._patches = [
            mock.patch.object(wb, "SETTINGS_FILE", cls.tmp / "settings.json"),
            mock.patch.object(wb, "OUTPUT_DIR", cls.out),
            mock.patch.object(applog, "_DIR", cls.tmp / "logs"),
        ]
        for p in cls._patches:
            p.start()
        applog._FH = None
        applog._CURRENT_MONTH = ""
        (cls.out / "doc_assets").mkdir()
        Image.new("RGB", (5, 4), (9, 8, 7)).save(cls.out / "doc_assets" / "page1_img1.png")
        (cls.out / "doc.md").write_text("x", encoding="utf-8")
        (cls.out / ".thumbs").mkdir()
        Image.new("RGB", (30, 20), (1, 1, 1)).save(cls.out / ".thumbs" / "doc.jpg", "JPEG")
        cls.server = ws.WebViewServer(port=0)
        cls.server.start()
        cls.port = cls.server.port

    @classmethod
    def tearDownClass(cls):
        try:
            cls.server.stop()
        finally:
            applog._FH = None
            for p in cls._patches:
                p.stop()
            _rmtree(cls.tmp)

    def test_output_asset_served(self):
        q = urllib.parse.quote("doc_assets/page1_img1.png")
        code, headers, raw = _request(self.port, "GET", f"/api/output-asset?path={q}")
        self.assertEqual(code, 200)
        self.assertEqual(headers.get("Content-Type"), "image/png")
        self.assertTrue(raw.startswith(b"\x89PNG"))
        code, _, raw = _request(self.port, "GET", "/api/output-asset?path=..%2Fdoc.md")
        self.assertEqual(code, 404)
        self.assertIn(b"error", raw)

    def test_history_thumb_served(self):
        code, headers, raw = _request(self.port, "GET",
                                      "/api/history-thumb?name=" + urllib.parse.quote("doc.md"))
        self.assertEqual(code, 200)
        self.assertEqual(headers.get("Content-Type"), "image/jpeg")
        self.assertTrue(raw.startswith(b"\xff\xd8"))
        code, _, _ = _request(self.port, "GET", "/api/history-thumb?name=missing.md")
        self.assertEqual(code, 404)
        code, data = _json_req(self.port, "GET", "/api/history")
        self.assertTrue(data["items"][0]["thumb"])

    def test_openapi_served(self):
        code, headers, raw = _request(self.port, "GET", "/api/openapi.json")
        self.assertEqual(code, 200)
        self.assertIn("application/json", headers.get("Content-Type"))
        doc = json.loads(raw.decode("utf-8"))
        self.assertEqual(doc["openapi"], "3.0.3")
        from version import APP_VERSION
        self.assertEqual(doc, openapi_schema.build_openapi(APP_VERSION))

    def test_host_check_applies_to_new_get_routes(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/openapi.json",
            headers={"Host": "evil.example.com"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
        self.assertEqual(code, 403, "新路由同样受 Host 校验保护")


if __name__ == "__main__":
    unittest.main()
