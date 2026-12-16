# -*- coding: utf-8 -*-
"""tests/test_thumbnails.py — E20：历史列表缩略图

契约（第七批）：
  • 设置 historyThumbs（默认 True）；识别落盘 .md/.txt 后给源图首页生成
    `.thumbs/<stem>.jpg`（不透明）或 `.png`（带 alpha），最长边 ≤160
  • 图片按 EXIF 方向转正；PDF 用 36 dpi 渲染首页（缺 pymupdf → 不生成）
  • list_history 每项带 thumb: bool；history_thumb(name) 回 (字节, MIME)
  • 关闭设置 → 不生成，且同名旧缩略图被删掉
  • history_delete 连带删缩略图；任何失败都不影响识别结果
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

import applog  # noqa: E402
import webview_backend as wb  # noqa: E402

try:
    import pymupdf as fitz   # type: ignore
    FITZ_OK = True
except ImportError:          # pragma: no cover
    try:
        import fitz          # type: ignore
        FITZ_OK = True
    except ImportError:      # pragma: no cover
        fitz = None
        FITZ_OK = False

_NEED_FITZ = unittest.skipUnless(FITZ_OK, "需要 PyMuPDF")


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ocr_thumb_"))
        self.out = self.tmp / "outputs"
        self.out.mkdir()
        self.src = self.tmp / "src"
        self.src.mkdir()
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
        self.warns = []
        self._old_warn = wb.log_warn        # backend 用 from-import 绑定，patch 模块名
        wb.log_warn = self.warns.append
        self.backend = wb.WebBackend()
        self.backend.engine.ready = True

    def tearDown(self):
        wb.log_warn = self._old_warn
        applog._FH = None
        for p in self._patches:
            p.stop()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _stub_recognize(self, text="结果"):
        def fake(image_paths, prompt="", progress_cb=None, cancel_event=None, **kw):
            return {"text": text, "pages": [text], "elapsed": 0.1}
        patcher = mock.patch.object(self.backend.engine, "recognize", new=fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _img(self, name, size, mode="RGB", **save_kw):
        p = self.src / name
        color = {"RGB": (200, 30, 30), "RGBA": (200, 30, 30, 128), "L": 90}[mode]
        Image.new(mode, size, color).save(p, **save_kw)
        return p

    def _thumb(self, stem):
        return self.backend._thumb_existing(stem)


class SaveThumbnailTest(_Base):
    def test_opaque_image_becomes_jpg_within_160(self):
        src = self._img("big.png", (1200, 400))
        out = self.out / "doc.md"
        out.write_text("x", encoding="utf-8")
        got = self.backend._maybe_save_thumbnail(src, out)
        self.assertEqual(got, self.out / ".thumbs" / "doc.jpg")
        with Image.open(got) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertLessEqual(max(im.size), 160)
            self.assertEqual(im.size, (160, 53))

    def test_alpha_image_becomes_png(self):
        src = self._img("a.png", (300, 100), "RGBA")
        out = self.out / "doc.md"
        out.write_text("x", encoding="utf-8")
        got = self.backend._maybe_save_thumbnail(src, out)
        self.assertEqual(got.name, "doc.png")
        with Image.open(got) as im:
            self.assertEqual(im.mode, "RGBA")

    def test_tall_image_keeps_aspect(self):
        src = self._img("tall.jpg", (100, 1000))
        out = self.out / "t.txt"
        out.write_text("x", encoding="utf-8")
        with Image.open(self.backend._maybe_save_thumbnail(src, out)) as im:
            self.assertEqual(im.size, (16, 160))

    def test_exif_orientation_applied(self):
        exif = Image.Exif()
        exif[0x0112] = 6                     # Rotate 90 CW
        src = self.src / "rot.jpg"
        Image.new("RGB", (300, 100), (1, 2, 3)).save(src, "JPEG", exif=exif.tobytes())
        out = self.out / "rot.md"
        out.write_text("x", encoding="utf-8")
        with Image.open(self.backend._maybe_save_thumbnail(src, out)) as im:
            self.assertEqual(im.size, (53, 160), "EXIF 方向 6 应把 300×100 转成竖图")

    def test_non_history_formats_skipped(self):
        src = self._img("x.png", (50, 50))
        for name in ("doc.json", "doc.docx", "doc.pdf"):
            self.assertIsNone(self.backend._maybe_save_thumbnail(src, self.out / name))
        self.assertFalse((self.out / ".thumbs").exists())

    def test_setting_off_removes_stale(self):
        src = self._img("x.png", (50, 50))
        out = self.out / "doc.md"
        out.write_text("x", encoding="utf-8")
        self.assertIsNotNone(self.backend._maybe_save_thumbnail(src, out))
        self.backend.set_settings({"historyThumbs": False})
        self.assertIsNone(self.backend._maybe_save_thumbnail(src, out))
        self.assertIsNone(self._thumb("doc"), "关闭后同名旧缩略图应被删掉")

    def test_corrupt_source_is_silent(self):
        bad = self.src / "bad.png"
        bad.write_bytes(b"not an image")
        out = self.out / "bad.md"
        out.write_text("x", encoding="utf-8")
        self.assertIsNone(self.backend._maybe_save_thumbnail(bad, out))
        self.assertTrue(self.warns and "缩略图" in self.warns[0])

    def test_missing_source_is_silent(self):
        out = self.out / "m.md"
        out.write_text("x", encoding="utf-8")
        self.assertIsNone(self.backend._maybe_save_thumbnail(self.src / "nope.png", out))

    def test_format_change_removes_other_ext(self):
        src_jpg = self._img("a.jpg", (50, 50))
        src_png = self._img("b.png", (50, 50), "RGBA")
        out = self.out / "doc.md"
        out.write_text("x", encoding="utf-8")
        self.backend._maybe_save_thumbnail(src_jpg, out)
        self.assertTrue((self.out / ".thumbs" / "doc.jpg").exists())
        self.backend._maybe_save_thumbnail(src_png, out)
        self.assertTrue((self.out / ".thumbs" / "doc.png").exists())
        self.assertFalse((self.out / ".thumbs" / "doc.jpg").exists(), "换了格式要清掉旧的")

    @_NEED_FITZ
    def test_pdf_first_page(self):
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        page.draw_rect(fitz.Rect(0, 0, 595, 842), color=None, fill=(0.2, 0.5, 0.8))
        pdf = self.src / "doc.pdf"
        doc.save(str(pdf))
        doc.close()
        out = self.out / "doc.md"
        out.write_text("x", encoding="utf-8")
        got = self.backend._maybe_save_thumbnail(pdf, out)
        with Image.open(got) as im:
            self.assertEqual(im.size, (113, 160))
            r, g, b = im.getpixel((im.size[0] // 2, im.size[1] // 2))
            self.assertGreater(b, r, "应是蓝底")


class HistoryIntegrationTest(_Base):
    def test_recognize_creates_thumb_and_list_flags_it(self):
        src = self._img("one.png", (400, 200))
        self._stub_recognize("结果一")
        self.backend.recognize({"paths": [str(src)], "name": "one"})
        self.assertTrue((self.out / ".thumbs" / "one.jpg").is_file())
        # 旧结果没有缩略图 → thumb=False
        (self.out / "old.md").write_text("旧", encoding="utf-8")
        items = {i["name"]: i["thumb"] for i in self.backend.list_history()["items"]}
        self.assertIs(items["one.md"], True)
        self.assertIs(items["old.md"], False)
        data, mime = self.backend.history_thumb("one.md")
        self.assertEqual(mime, "image/jpeg")
        self.assertTrue(data.startswith(b"\xff\xd8"))
        self.assertIsNone(self.backend.history_thumb("old.md"))
        self.assertIsNone(self.backend.history_thumb("missing.md"))

    def test_batch_creates_thumb_per_success(self):
        a = self._img("a.png", (10, 10))
        b = self._img("b.png", (10, 10))

        def fake(image_paths, prompt="", progress_cb=None, cancel_event=None, **kw):
            if Path(image_paths[0]).name == "b.png":
                raise EngineError("boom")
            return {"text": "A", "pages": ["A"], "elapsed": 0}
        from ocr_engine import EngineError
        with mock.patch.object(self.backend.engine, "recognize", new=fake):
            self.backend.recognize({"paths": [str(a), str(b)],
                                    "names": ["a.png", "b.png"], "mode": "batch"})
        self.assertTrue((self.out / ".thumbs" / "a.jpg").is_file())
        self.assertFalse((self.out / ".thumbs" / "b.jpg").exists())

    def test_setting_off_no_thumb(self):
        self.backend.set_settings({"historyThumbs": False})
        src = self._img("one.png", (400, 200))
        self._stub_recognize()
        self.backend.recognize({"paths": [str(src)], "name": "one"})
        self.assertFalse((self.out / ".thumbs").exists())

    def test_setting_off_hides_existing_thumbs(self):
        """关掉开关后，已生成的缩略图在列表与路由里都要立刻消失。"""
        src = self._img("one.png", (400, 200))
        self._stub_recognize()
        self.backend.recognize({"paths": [str(src)], "name": "one"})
        self.assertTrue(self.backend.list_history()["items"][0]["thumb"])
        self.assertIsNotNone(self.backend.history_thumb("one.md"))
        self.backend.set_settings({"historyThumbs": False})
        self.assertFalse(self.backend.list_history()["items"][0]["thumb"])
        self.assertIsNone(self.backend.history_thumb("one.md"))
        self.assertTrue((self.out / ".thumbs" / "one.jpg").is_file(), "文件本身不删（重开即恢复）")
        self.backend.set_settings({"historyThumbs": True})
        self.assertTrue(self.backend.list_history()["items"][0]["thumb"])

    def test_history_delete_removes_thumb(self):
        src = self._img("one.png", (400, 200))
        self._stub_recognize()
        self.backend.recognize({"paths": [str(src)], "name": "one"})
        self.assertTrue((self.out / ".thumbs" / "one.jpg").is_file())
        with mock.patch.object(wb.WebBackend, "_recycle_file", return_value=True) as rf:
            res = self.backend.history_delete("one.md")
        self.assertTrue(res["ok"])
        self.assertEqual(res["removed"], [".thumbs/one.jpg"])
        self.assertEqual(rf.call_count, 2, "主文件 + 缩略图各回收一次")


if __name__ == "__main__":
    unittest.main()
