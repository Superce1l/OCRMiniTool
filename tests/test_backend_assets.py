# -*- coding: utf-8 -*-
"""tests/test_backend_assets.py — E15：图片区域提取的后端落盘 / 回滚 / 预览读取

契约（第七批）：
  • 设置 extractImages（默认 False）；只在落盘格式为 md 时生效
  • AssetSink：`<输出目录>/<stem>_assets/page{p}_img{k}.png`，Markdown 里写相对
    链接；主文件名在识别前预留（同名递增），资源目录名跟着 stem 走
  • 识别失败 / 取消 / 主文件没落盘 / 中途改成非 md → 回滚本次写的图片
  • history_delete 连带删除 <stem>_assets/；history_read 报 assetsDir
  • read_output_asset：只读输出目录内的图片，越界/非图片/过大 → FileNotFoundError
  • 旧引擎（recognize 不认识 image_sink）不受影响

全部用临时目录（settings/outputs/logs 都重定向），不碰真实用户数据。
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

import applog  # noqa: E402
import ocr_engine  # noqa: E402
import webview_backend as wb  # noqa: E402
from ocr_engine import EngineError, OcrEngine  # noqa: E402


def blk(label, content, bbox="[100,200,500,800]"):
    return f"<BLOCK>{label}{bbox}<FORK>{content}"


def img_blk(bbox="[100,200,500,800]", page=1):
    x1, y1, x2, y2 = (int(v) for v in bbox.strip("[]").split(","))
    return blk("image", f"![](page{page}_{x1}_{y1}_{x2}_{y2}.jpg)", bbox)


RAW_ONE = "<PAGE>" + blk("text", "正文") + img_blk()


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ocr_assets_"))
        self.out = self.tmp / "outputs"
        self.out.mkdir()
        self.settings_file = self.tmp / "settings.json"
        self.settings_file.write_text(json.dumps({"lang": "zh"}), encoding="utf-8")
        self._patches = [
            mock.patch.object(wb, "SETTINGS_FILE", self.settings_file),
            mock.patch.object(wb, "OUTPUT_DIR", self.out),
            mock.patch.object(applog, "_DIR", self.tmp / "logs"),
        ]
        for p in self._patches:
            p.start()
        applog._FH = None
        applog._CURRENT_MONTH = ""
        ocr_engine._STREAM_HOOK.update(cancel_event=None, state=None)
        self.backend = wb.WebBackend()
        self.backend.engine.ready = True
        self.page = self._png("page.png", 400, 300)

    def tearDown(self):
        applog._FH = None
        ocr_engine._STREAM_HOOK.update(cancel_event=None, state=None)
        for p in self._patches:
            p.stop()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _png(self, name, w, h):
        d = self.tmp / "src"
        d.mkdir(exist_ok=True)
        p = d / name
        Image.new("RGB", (w, h), (10, 20, 30)).save(p)
        return p

    def _real_engine(self, raw_by_path=None):
        """真 OcrEngine.recognize + 假 _infer：端到端走后处理与 sink。"""
        raw_by_path = raw_by_path or {}

        def fake_infer(self_eng, images, prompt, crop_mode=None, max_new_tokens=None):
            raw = raw_by_path.get(Path(images[0]).name, RAW_ONE) if images else RAW_ONE
            return raw, {}
        patcher = mock.patch.object(OcrEngine, "_infer", new=fake_infer)
        patcher.start()
        self.addCleanup(patcher.stop)


class AssetDirNameTest(unittest.TestCase):
    def test_unsafe_chars_replaced(self):
        self.assertEqual(wb.asset_dir_name("报告 (1)"), "报告_1_assets")
        self.assertEqual(wb.asset_dir_name("a b/c"), "a_b_c_assets")
        self.assertEqual(wb.asset_dir_name("x[y]{z}"), "x_y_z_assets")
        self.assertEqual(wb.asset_dir_name("plain-name_v2.3"), "plain-name_v2.3_assets")

    def test_empty_and_long(self):
        self.assertEqual(wb.asset_dir_name(""), "result_assets")
        self.assertEqual(wb.asset_dir_name("..."), "result_assets")
        self.assertEqual(len(wb.asset_dir_name("x" * 200)), 64 + len("_assets"))

    def test_cjk_kept(self):
        self.assertEqual(wb.asset_dir_name("扫描件"), "扫描件_assets")


class SettingsTest(_Base):
    def test_defaults_and_validation(self):
        s = self.backend.get_settings()
        self.assertIs(s["extractImages"], False)
        self.assertIs(s["historyThumbs"], True)
        res = self.backend.set_settings({"extractImages": 1, "historyThumbs": 0})
        self.assertNotIn("ok", res)                      # 成功返回的是设置对象
        self.assertIs(res["extractImages"], True)
        self.assertIs(res["historyThumbs"], False)
        saved = json.loads(self.settings_file.read_text(encoding="utf-8"))
        self.assertIs(saved["extractImages"], True)
        bad = self.backend.set_settings({"extractImages": "maybe"})
        self.assertIs(bad["ok"], False)
        self.assertIn("extractImages", bad["error"])
        self.assertIs(self.backend.get_settings()["extractImages"], True, "非法补丁不落盘")

    def test_make_image_sink_follows_setting_and_format(self):
        self.assertIsNone(self.backend._make_image_sink("doc", "md"))
        self.backend.set_settings({"extractImages": True})
        self.assertIsNone(self.backend._make_image_sink("doc", "txt"))
        self.assertIsNone(self.backend._make_image_sink("doc", "docx"))
        sink = self.backend._make_image_sink("doc", "md")
        self.assertIsInstance(sink, wb.AssetSink)
        self.assertEqual(sink.dir, self.out / "doc_assets")
        self.assertEqual(sink.stem, "doc")

    def test_reserve_stem_increments_on_collision(self):
        (self.out / "doc.md").write_text("old", encoding="utf-8")
        (self.out / "doc (1).md").write_text("old", encoding="utf-8")
        self.assertEqual(self.backend._reserve_stem("doc", "md"), "doc (2)")
        self.assertEqual(self.backend._reserve_stem("fresh", "md"), "fresh")


class ExtractEndToEndTest(_Base):
    def test_merged_markdown_links_and_payload(self):
        self.backend.set_settings({"extractImages": True})
        self._real_engine()
        res = self.backend.recognize({"paths": [str(self.page)], "name": "doc"})
        md = self.out / "doc.md"
        self.assertTrue(md.is_file())
        text = md.read_text(encoding="utf-8")
        self.assertIn("![［图片区域 第1页 (100,200)-(500,800)］](doc_assets/page1_img1.png)", text)
        self.assertNotIn("*［图片区域", text)
        asset = self.out / "doc_assets" / "page1_img1.png"
        self.assertTrue(asset.is_file(), "裁出的图片必须落盘")
        with Image.open(asset) as im:
            self.assertEqual(im.size, (160, 180))
        self.assertEqual(res["images"], [{"page": 1, "index": 1,
                                          "bbox": [100, 200, 500, 800],
                                          "target": "doc_assets/page1_img1.png"}])
        self.assertEqual(res["assetsDir"], "doc_assets")
        self.assertEqual(res["outPath"], str(md))
        # 历史读取报资源目录；历史列表不把资源目录当结果
        hr = self.backend.history_read("doc.md")
        self.assertTrue(hr["ok"])
        self.assertEqual(hr["assetsDir"], "doc_assets")
        self.assertEqual([i["name"] for i in self.backend.list_history()["items"]], ["doc.md"])
        self.assertFalse(list(self.out.glob("*.tmp")), "不应残留 .tmp")

    def test_disabled_by_default_no_assets_dir(self):
        self._real_engine()
        res = self.backend.recognize({"paths": [str(self.page)], "name": "doc"})
        self.assertEqual(res["images"], [])
        self.assertNotIn("assetsDir", res)
        self.assertFalse((self.out / "doc_assets").exists())
        self.assertIn("图片区域", (self.out / "doc.md").read_text(encoding="utf-8"))

    def test_same_name_rerun_gets_new_stem_and_own_assets(self):
        self.backend.set_settings({"extractImages": True})
        self._real_engine()
        self.backend.recognize({"paths": [str(self.page)], "name": "doc"})
        self.backend.recognize({"paths": [str(self.page)], "name": "doc"})
        names = sorted(p.name for p in self.out.iterdir() if p.is_file())
        self.assertEqual(names, ["doc (1).md", "doc.md"])
        self.assertTrue((self.out / "doc (1)_assets".replace(" (1)", "_1")).is_dir()
                        or (self.out / wb.asset_dir_name("doc (1)")).is_dir())
        text = (self.out / "doc (1).md").read_text(encoding="utf-8")
        self.assertIn(f"]({wb.asset_dir_name('doc (1)')}/page1_img1.png)", text,
                      "第二次结果的链接必须指向它自己的资源目录")

    def test_txt_format_never_extracts(self):
        self.backend.set_settings({"extractImages": True, "outFormat": "txt"})
        self._real_engine()
        res = self.backend.recognize({"paths": [str(self.page)], "name": "doc"})
        self.assertEqual(Path(res["outPath"]).suffix, ".txt")
        self.assertEqual(res["images"], [])
        self.assertFalse((self.out / "doc_assets").exists())

    def test_format_switched_away_from_md_rolls_back(self):
        self.backend.set_settings({"extractImages": True})
        self._real_engine()

        def switch(*a, **k):
            self.backend.set_settings({"outFormat": "txt"})
            return real_recognize(*a, **k)
        real_recognize = self.backend.engine.recognize
        with mock.patch.object(self.backend.engine, "recognize", side_effect=switch):
            res = self.backend.recognize({"paths": [str(self.page)], "name": "doc"})
        self.assertEqual(Path(res["outPath"]).suffix, ".txt")
        self.assertEqual(res["images"], [])
        self.assertFalse((self.out / "doc_assets").exists(), "非 md 落盘必须回滚图片")

    def test_failure_rolls_back_assets(self):
        self.backend.set_settings({"extractImages": True})

        def boom(paths, prompt="", progress_cb=None, cancel_event=None, **kw):
            sink = kw.get("image_sink")
            sink(1, 1, Image.new("RGB", (4, 4)), [0, 0, 999, 999])   # 先写一张再失败
            raise EngineError("推理失败")
        with mock.patch.object(self.backend.engine, "recognize", side_effect=boom):
            with self.assertRaises(EngineError):
                self.backend.recognize({"paths": [str(self.page)], "name": "doc"})
        self.assertFalse((self.out / "doc_assets").exists(), "失败后不留无主图片")
        self.assertFalse((self.out / "doc.md").exists())

    def test_cancel_rolls_back_assets(self):
        self.backend.set_settings({"extractImages": True})

        def cancelled(paths, prompt="", progress_cb=None, cancel_event=None, **kw):
            kw["image_sink"](1, 1, Image.new("RGB", (4, 4)), [0, 0, 999, 999])
            self.backend.cancel_event.set()
            raise EngineError("cancelled")
        with mock.patch.object(self.backend.engine, "recognize", side_effect=cancelled):
            res = self.backend.recognize({"paths": [str(self.page)], "name": "doc"})
        self.assertTrue(res["cancelled"])
        self.assertFalse((self.out / "doc_assets").exists())
        self.backend.cancel_event.clear()

    def test_save_failure_rolls_back_assets(self):
        self.backend.set_settings({"extractImages": True})
        self._real_engine()
        with mock.patch.object(self.backend, "_save_output", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.backend.recognize({"paths": [str(self.page)], "name": "doc"})
        self.assertFalse((self.out / "doc_assets").exists())

    def test_batch_items_carry_images_and_failures_roll_back(self):
        self.backend.set_settings({"extractImages": True})
        p2 = self._png("bad.png", 50, 50)

        def fake_infer(self_eng, images, prompt, crop_mode=None, max_new_tokens=None):
            if Path(images[0]).name == "bad.png":
                raise EngineError("坏图")
            return RAW_ONE, {}
        with mock.patch.object(OcrEngine, "_infer", new=fake_infer):
            res = self.backend.recognize({"paths": [str(self.page), str(p2)],
                                          "names": ["page.png", "bad.png"],
                                          "mode": "batch"})
        ok, bad = res["items"]
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["images"][0]["target"], "page_assets/page1_img1.png")
        self.assertEqual(ok["assetsDir"], "page_assets")
        self.assertFalse(bad["ok"])
        self.assertNotIn("assetsDir", bad)
        self.assertTrue((self.out / "page_assets" / "page1_img1.png").is_file())
        self.assertFalse((self.out / "bad_assets").exists())

    def test_preexisting_assets_dir_is_kept_on_rollback(self):
        """资源目录是用户以前就有的：回滚只删本次写的文件，不删目录与旧文件。"""
        old = self.out / "doc_assets"
        old.mkdir()
        keep = old / "keep.png"
        keep.write_bytes(b"old")
        self.backend.set_settings({"extractImages": True})
        sink = self.backend._make_image_sink("doc", "md")
        sink(1, 1, Image.new("RGB", (4, 4)), [0, 0, 9, 9])
        self.assertEqual(sink.rollback(), 1)
        self.assertTrue(keep.exists())
        self.assertTrue(old.is_dir())

    def test_old_engine_without_image_sink_param(self):
        self.backend.set_settings({"extractImages": True})

        def old_recognize(self, image_paths, prompt="", progress_cb=None,
                          cancel_event=None):
            return {"text": "旧引擎", "pages": ["旧引擎"], "elapsed": 0.1}
        with mock.patch.object(OcrEngine, "recognize", new=old_recognize):
            res = self.backend.recognize({"paths": [str(self.page)], "name": "doc"})
        self.assertEqual(res["text"], "旧引擎")
        self.assertEqual(res["images"], [])
        self.assertFalse((self.out / "doc_assets").exists())

    def test_reserve_stem_avoids_lossy_asset_dir_collision(self):
        """`scan (1)` 与 `scan_1` 映射到同一个 scan_1_assets/：预留时必须跳过去。"""
        (self.out / "scan.md").write_text("x", encoding="utf-8")
        (self.out / "scan_1_assets").mkdir()
        (self.out / "scan_1_assets" / "page1_img1.png").write_bytes(b"other")
        self.assertEqual(self.backend._reserve_stem("scan", "md"), "scan (2)")
        self.assertEqual(self.backend._reserve_stem("fresh", "md"), "fresh")

    def test_sink_never_overwrites_existing_image(self):
        """资源目录里已有同名图片（别的结果的）：不覆盖、返回 None、rollback 不动它。"""
        old = self.out / "doc_assets"
        old.mkdir()
        keep = old / "page1_img1.png"
        keep.write_bytes(b"keep-me")
        s = wb.AssetSink(self.out, "doc")
        self.assertIsNone(s(1, 1, Image.new("RGB", (4, 4)), [0, 0, 9, 9]))
        self.assertEqual(keep.read_bytes(), b"keep-me")
        self.assertEqual(s.rollback(), 0)
        self.assertTrue(keep.exists())

    def test_remove_companions_respects_shared_dir_and_thumb(self):
        """删一份历史不能连带删掉另一份结果还在用的资源目录 / 同名缩略图。"""
        assets = self.out / "scan_1_assets"
        assets.mkdir()
        (assets / "page1_img1.png").write_bytes(b"x")
        thumbs = self.out / ".thumbs"
        thumbs.mkdir()
        (thumbs / "report.jpg").write_bytes(b"t")
        for name in ("scan (1).md", "scan_1.md", "report.md", "report.txt"):
            (self.out / name).write_text("x", encoding="utf-8")
        with mock.patch.object(wb.WebBackend, "_recycle_dir", return_value=True) as rd, \
                mock.patch.object(wb.WebBackend, "_recycle_file", return_value=True) as rf:
            # 删 scan_1.md：scan (1).md 还映射到同一个目录 → 保留
            removed = self.backend._remove_companions("scan_1", keep=self.out / "scan_1.md")
            self.assertEqual(removed, [])
            rd.assert_not_called()
            # 删 report.txt：report.md 还在用同一张缩略图 → 保留
            removed = self.backend._remove_companions("report", keep=self.out / "report.txt")
            self.assertEqual(removed, [])
            rf.assert_not_called()
            # 最后一份：目录与缩略图都可以删
            (self.out / "scan (1).md").unlink()
            removed = self.backend._remove_companions("scan_1", keep=self.out / "scan_1.md")
            self.assertEqual(removed, ["scan_1_assets"])
            rd.assert_called_once_with(assets)
            (self.out / "report.md").unlink()
            removed = self.backend._remove_companions("report", keep=self.out / "report.txt")
            self.assertEqual(removed, [".thumbs/report.jpg"])

    def test_recycle_dir_fallback_only_removes_owned_files(self):
        """回收站失败时的永久删除兜底：目录里有非本程序文件就原样留着。"""
        owned = self.out / "a_assets"
        owned.mkdir()
        (owned / "page1_img1.png").write_bytes(b"x")
        (owned / "page2_img3.png.tmp").write_bytes(b"x")
        mixed = self.out / "b_assets"
        mixed.mkdir()
        (mixed / "page1_img1.png").write_bytes(b"x")
        (mixed / "我的笔记.txt").write_text("keep", encoding="utf-8")
        boom = subprocess.TimeoutExpired("powershell", 30)
        with mock.patch.dict(sys.modules, {"send2trash": None}), \
                mock.patch.object(wb, "subprocess") as sp:
            sp.run.side_effect = boom
            self.assertFalse(wb.WebBackend._recycle_dir(owned))
            self.assertFalse(owned.exists(), "只有本程序产物 → 兜底删除")
            self.assertFalse(wb.WebBackend._recycle_dir(mixed))
            self.assertTrue(mixed.exists(), "有用户文件 → 不能永久删除")

    def test_batch_non_engine_error_rolls_back_and_raises(self):
        self.backend.set_settings({"extractImages": True})
        p2 = self._png("boom.png", 50, 50)

        def fake_infer(self_eng, images, prompt, crop_mode=None, max_new_tokens=None):
            if Path(images[0]).name == "boom.png":
                raise OSError("disk full")
            return RAW_ONE, {}
        with mock.patch.object(OcrEngine, "_infer", new=fake_infer):
            with self.assertRaises(OSError):
                self.backend.recognize({"paths": [str(self.page), str(p2)],
                                        "names": ["page.png", "boom.png"],
                                        "mode": "batch"})
        self.assertFalse((self.out / "boom_assets").exists(), "非 EngineError 也要回滚")

    def test_history_delete_removes_assets(self):
        self.backend.set_settings({"extractImages": True})
        self._real_engine()
        self.backend.recognize({"paths": [str(self.page)], "name": "doc"})
        self.assertTrue((self.out / "doc_assets").is_dir())
        with mock.patch.object(wb.WebBackend, "_recycle_dir", return_value=True) as rd, \
                mock.patch.object(wb.WebBackend, "_recycle_file", return_value=True) as rf:
            res = self.backend.history_delete("doc.md")
        self.assertTrue(res["ok"])
        # 资源目录 + 默认开启的缩略图（E20）一起带走
        self.assertEqual(res["removed"], ["doc_assets", ".thumbs/doc.jpg"])
        rd.assert_called_once_with(self.out / "doc_assets")
        self.assertEqual(rf.call_count, 2, "主文件 + 缩略图各回收一次")


class ReadOutputAssetTest(_Base):
    def setUp(self):
        super().setUp()
        self.assets = self.out / "doc_assets"
        self.assets.mkdir()
        self.png = self.assets / "page1_img1.png"
        Image.new("RGB", (3, 3), (1, 2, 3)).save(self.png)
        (self.out / "note.txt").write_text("x", encoding="utf-8")

    def test_reads_image_with_mime(self):
        data, mime = self.backend.read_output_asset("doc_assets/page1_img1.png")
        self.assertEqual(mime, "image/png")
        self.assertTrue(data.startswith(b"\x89PNG"))

    def test_rejects_escape_and_non_image(self):
        for bad in ("../note.txt", "..\\note.txt", "doc_assets/../../x.png",
                    "note.txt", "doc_assets/missing.png", "",
                    "doc_assets/page1_img1.png\x00", "doc_assets",
                    str(self.png),                        # 绝对路径：resolve 前就拒绝
                    "\\\\host\\share\\x.png", "\\host\\share\\x.png",  # UNC
                    "C:foo.png", "C:\\Temp\\foo.png", "/etc/passwd"):
            with self.assertRaises(FileNotFoundError, msg=bad):
                self.backend.read_output_asset(bad)

    def test_unreadable_asset_is_not_found(self):
        """文件被锁/刚被删（OSError）与 resolve 的 RuntimeError 都按「没有」处理。"""
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("locked")):
            with self.assertRaises(FileNotFoundError):
                self.backend.read_output_asset("doc_assets/page1_img1.png")
        real_resolve = Path.resolve

        def flaky_resolve(p, *a, **k):
            if p.suffix.lower() == ".png":
                raise RuntimeError("symlink loop")      # 只在解析资源路径时出错
            return real_resolve(p, *a, **k)
        with mock.patch.object(Path, "resolve", new=flaky_resolve):
            with self.assertRaises(FileNotFoundError):
                self.backend.read_output_asset("doc_assets/page1_img1.png")

    def test_rejects_oversized(self):
        with mock.patch.object(wb, "MAX_ASSET_BYTES", 3):
            with self.assertRaises(FileNotFoundError):
                self.backend.read_output_asset("doc_assets/page1_img1.png")

    def test_junction_outside_is_rejected(self):
        outside = Path(tempfile.mkdtemp(prefix="ocr_outside_"))
        Image.new("RGB", (2, 2)).save(outside / "secret.png")
        junction = self.out / "escape"
        import subprocess
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"New-Item -ItemType Junction -Path '{junction}' -Target '{outside}' | Out-Null"],
            capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace")
        if r.returncode != 0 or not junction.exists():
            self.skipTest(f"当前环境无法创建目录联接：{r.stderr[:120]}")
        with self.assertRaises(FileNotFoundError):
            self.backend.read_output_asset("escape/secret.png")
        import shutil
        os.rmdir(junction)            # 只解除联接本身，不删目标内容
        shutil.rmtree(outside, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
