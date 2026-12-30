# -*- coding: utf-8 -*-
"""tests/test_window_api.py — 自绘标题栏：/api/window 的后端分发与最大化矩形计算

与 STTMiniTool v2.5.3 的 tests/test_window_api.py 同一套用例（不碰真实窗口）：
  • 没有窗口控制器（浏览器 / Edge fallback）→ native=False，操作一律 ok=False
  • 有控制器：window_info 透传；五种 action 各自落到对应方法并带上数值参数
  • 数值字段清洗：NaN / inf / 字符串 → 0；超大值夹到 ±1e4
  • 控制器抛错 → ok=False + error，不把异常漏成 500；未知 action → ok=False
  • app_webview._maxinfo_fit：最大化矩形从整块显示器钳到工作区（底部 / 左侧任务栏）
  • 窗口过程子类：没登记过的句柄，消息原样交给默认过程
  • HTTP：GET /api/window 回 JSON；POST 非本机来源 403（本机 server 只绑 loopback，
    这里只验证路由存在且回包口径）；OpenAPI 文档含 /api/window
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app_webview as av  # noqa: E402
import webview_backend as wb  # noqa: E402
from openapi_schema import build_openapi  # noqa: E402


def _rmtree(p: Path):
    for f in sorted(p.rglob("*"), reverse=True):
        try:
            f.unlink() if f.is_file() else f.rmdir()
        except OSError:
            pass
    try:
        p.rmdir()
    except OSError:
        pass


class FakeController:
    """app_webview._WindowController 的最小替身：只记录调用。"""

    def __init__(self, maximized=False, boom=False):
        self.calls = []
        self.maximized = maximized
        self.boom = boom

    def _rec(self, name, *a):
        if self.boom:
            raise RuntimeError("window gone")
        self.calls.append((name,) + a)

    def info(self):
        self._rec("info")
        return {"native": True, "maximized": self.maximized}

    def begin_drag(self, x, y):
        self._rec("begin_drag", x, y)
        return {"ok": True, "restored": self.maximized}

    def move(self, dx, dy):
        self._rec("move", dx, dy)
        return {"ok": True}

    def minimize(self):
        self._rec("minimize")
        return {"ok": True}

    def toggle_maximize(self):
        self._rec("toggle_maximize")
        return {"ok": True, "maximized": not self.maximized}

    def close(self):
        self._rec("close")
        return {"ok": True}


class _WindowApiCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ocr_win_"))
        self.out = self.tmp / "outputs"
        self.out.mkdir()
        self.settings = self.tmp / "settings.json"
        self.settings.write_text(json.dumps({"lang": "zh"}), encoding="utf-8")
        self._patches = [
            mock.patch.object(wb, "SETTINGS_FILE", self.settings),
            mock.patch.object(wb, "OUTPUT_DIR", self.out),
        ]
        for p in self._patches:
            p.start()
        self.backend = wb.WebBackend()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        _rmtree(self.tmp)


class WindowApiWithoutController(_WindowApiCase):
    def test_info_is_not_native(self):
        self.assertEqual(self.backend.window_info(), {"native": False, "maximized": False})

    def test_actions_are_noops(self):
        for body in ({"action": "close"}, {"action": "move", "dx": 3, "dy": 4},
                     {"action": "toggle-max"}, {}, None):
            res = self.backend.window_action(body)
            self.assertFalse(res["ok"])
            self.assertFalse(res["native"])               # 页面据此不显示窗口按钮


class WindowApiWithController(_WindowApiCase):
    def setUp(self):
        super().setUp()
        self.ctrl = FakeController()
        self.backend.set_window_controller(self.ctrl)

    def test_info_passthrough(self):
        self.assertEqual(self.backend.window_info(), {"native": True, "maximized": False})
        self.ctrl.maximized = True
        self.assertTrue(self.backend.window_info()["maximized"])

    def test_each_action_dispatches(self):
        self.assertEqual(self.backend.window_action({"action": "minimize"}), {"ok": True})
        self.assertEqual(self.backend.window_action({"action": "close"}), {"ok": True})
        self.assertTrue(self.backend.window_action({"action": "toggle-max"})["maximized"])
        self.assertEqual(self.backend.window_action({"action": "move", "dx": 1.5, "dy": -2}), {"ok": True})
        self.assertEqual(self.backend.window_action({"action": "drag-start", "x": 100, "y": 40}),
                         {"ok": True, "restored": False})
        self.assertEqual(self.ctrl.calls, [
            ("minimize",), ("close",), ("toggle_maximize",),
            ("move", 1.5, -2.0), ("begin_drag", 100.0, 40.0)])

    def test_numbers_are_sanitised(self):
        f = wb.WebBackend._finite
        self.assertEqual(f({"dx": "abc"}, "dx"), 0.0)
        self.assertEqual(f({"dx": None}, "dx"), 0.0)
        self.assertEqual(f({"dx": float("nan")}, "dx"), 0.0)
        self.assertEqual(f({"dx": float("inf")}, "dx"), 0.0)
        self.assertEqual(f({"dx": -float("inf")}, "dx"), 0.0)
        self.assertEqual(f({}, "dx"), 0.0)
        self.assertEqual(f({"dx": 10 ** 9}, "dx"), 1e4)
        self.assertEqual(f({"dx": -(10 ** 9)}, "dx"), -1e4)
        self.assertEqual(f({"dx": "12"}, "dx"), 12.0)
        self.backend.window_action({"action": "move", "dx": float("nan"), "dy": 7})
        self.assertEqual(self.ctrl.calls[-1], ("move", 0.0, 7.0))

    def test_controller_error_is_reported_not_raised(self):
        self.backend.set_window_controller(FakeController(boom=True))
        res = self.backend.window_action({"action": "close"})
        self.assertFalse(res["ok"])
        self.assertIn("window gone", res["error"])
        info = self.backend.window_info()
        self.assertFalse(info["native"])               # 窗口已经没了 → 页面当作非原生窗口

    def test_unknown_action(self):
        res = self.backend.window_action({"action": "explode"})
        self.assertFalse(res["ok"])
        self.assertEqual(self.ctrl.calls, [])


class MaxInfoFit(unittest.TestCase):
    def _fit(self):
        return av._maxinfo_fit

    def test_bottom_taskbar(self):
        # 实机（1920×1200 @150%，任务栏在底部 60px）：默认值 = 显示器向四边各扩 10px
        fit = self._fit()
        pos, size = fit((-10, -10), (1940, 1220), (0, 0, 1920, 1200), (0, 0, 1920, 1140))
        self.assertEqual(pos, (-10, -10))              # 上边框仍在屏幕外
        self.assertEqual(size, (1940, 1160))           # 底边 = 工作区底 + 下边框 → 客户区不压任务栏
        # 客户区 = 窗口矩形去边框：正好是工作区
        self.assertEqual((pos[0] + 10, pos[1] + 10, pos[0] + size[0] - 10, pos[1] + size[1] - 10),
                         (0, 0, 1920, 1140))

    def test_left_taskbar(self):
        fit = self._fit()
        pos, size = fit((-8, -8), (1936, 1096), (0, 0, 1920, 1080), (200, 0, 1920, 1040))
        self.assertEqual(pos, (192, -8))
        self.assertEqual(size, (1736, 1056))
        self.assertEqual((pos[0] + 8, pos[1] + 8, pos[0] + size[0] - 8, pos[1] + size[1] - 8),
                         (200, 0, 1920, 1040))

    def test_workarea_equals_monitor_is_identity(self):
        fit = self._fit()
        # 任务栏自动隐藏：工作区 == 显示器 → 结果应与默认值完全一致
        self.assertEqual(fit((-10, -10), (1940, 1220), (0, 0, 1920, 1200), (0, 0, 1920, 1200)),
                         ((-10, -10), (1940, 1220)))


class WndProcHook(unittest.TestCase):
    """窗口过程子类：没登记过的窗口句柄，消息原样交给默认过程（不抛、不拦）"""

    def test_unhooked_hwnd_falls_through(self):
        lp = (300 << 16) | 500                       # MAKELPARAM(x=500, y=300)
        self.assertIsInstance(av._hook_proc(0, av._WM_NCHITTEST, 0, lp), int)
        self.assertIsInstance(av._hook_proc(0, 0x0010, 0, 0), int)      # WM_CLOSE
        self.assertEqual(av._hook_proc(0, 0x0082, 0, 0), 0)             # WM_NCDESTROY：无登记 → 清理为空操作

    def test_install_on_bogus_hwnd_is_safe(self):
        # 句柄 0 / 非 win32：静默回 False，不抛
        self.assertFalse(av._install_maxinfo_fix(0))
        av._remove_maxinfo_fix(0)                    # 幂等、不抛


class WindowConstants(unittest.TestCase):
    def test_dark_theme_is_default_everywhere(self):
        """「仪器台」默认深色：窗口层初始主题 / 标题栏底色都与 css :root 一致。"""
        self.assertEqual(av._initial_theme, "dark")
        self.assertEqual(av._COLOR_DARK_BG, 0x000A0908)    # #08090A = --bg-0
        self.assertEqual(av._COLOR_LIGHT_BG, 0x00EAE6E4)   # #E4E6EA = 浅色 --bg-0
        with mock.patch.object(av, "_os_dark", return_value=False):
            self.assertTrue(av._resolve_dark("dark"))
            self.assertFalse(av._resolve_dark("system"))
            self.assertFalse(av._resolve_dark("light"))

    def test_window_bg_follows_initial_theme(self):
        with mock.patch.object(av, "_initial_theme", "dark"):
            self.assertEqual(av._window_bg_color(), "#0E0F11")   # --bg-1 深色
        with mock.patch.object(av, "_initial_theme", "light"):
            self.assertEqual(av._window_bg_color(), "#F3F4F6")   # --bg-1 浅色


class WindowRouteAndDoc(unittest.TestCase):
    """HTTP 路由与 OpenAPI 文档契约（test_jobs_api 会卡「server 路由 ⇄ 文档」双向一致）。"""

    def test_server_has_both_window_routes(self):
        src = (ROOT / "webview_server.py").read_text(encoding="utf-8")
        self.assertEqual(src.count('path == "/api/window"'), 2, "GET 与 POST 各一条")
        self.assertIn("server.backend.window_info()", src)
        self.assertIn("server.backend.window_action(self._read_json_body())", src)

    def test_openapi_documents_window(self):
        doc = build_openapi("0.0.0")
        self.assertIn("/api/window", doc["paths"])
        item = doc["paths"]["/api/window"]
        self.assertIn("get", item)
        self.assertIn("post", item)
        ids = [op["operationId"] for op in item.values()]
        self.assertEqual(len(ids), len(set(ids)))
        for op in item.values():
            self.assertIn("200", op["responses"])
        # 引用的 schema 都存在
        self.assertIn("WindowInfo", doc["components"]["schemas"])
        self.assertIn("WindowAction", doc["components"]["schemas"])
        self.assertIn("WindowActionResult", doc["components"]["schemas"])
        enum = doc["components"]["schemas"]["WindowAction"]["properties"]["action"]["enum"]
        self.assertEqual(enum, ["drag-start", "move", "minimize", "toggle-max", "close"])


if __name__ == "__main__":
    unittest.main()
