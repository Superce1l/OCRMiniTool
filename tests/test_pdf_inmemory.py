# -*- coding: utf-8 -*-
"""tests/test_pdf_inmemory.py — A8：PDF 页内存渲染（不写临时 PNG）

契约（第七批）：
  • OcrEngine.pdf_page_list(pdf, page_range) → 本次要处理的页号（原页号）
  • OcrEngine.pdf_to_pages(pdf, dpi, page_range) → [(原页号, PIL.Image)]
  • 像素必须与旧实现 pdf_to_images() 落盘的 PNG **逐字节一致**（RGB / 灰度 /
    带 alpha 三种 pixmap 都要过），否则模型看到的图就变了
  • dpi 归一（None/非法 → 200，夹 [72, 600]）、非法规格 → EngineError
  • 文件不存在 / 损坏 → EngineError（err.pdfOpenFailed），不是裸异常
  • recognize() 走内存路径：不建临时目录、模型收到 PIL.Image、提取图片时
    直接从内存页图裁剪

依赖 PyMuPDF：用带 pymupdf 的解释器跑（如 build_venv），否则跳过需要 fitz 的
用例，纯函数用例仍然执行。不联网、不碰项目目录。
"""
from __future__ import annotations

import gc
import shutil
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

import applog  # noqa: E402
import ocr_engine  # noqa: E402
from ocr_engine import EngineError, OcrEngine, _pixmap_to_image  # noqa: E402

try:                                   # PyMuPDF 新名优先，老名兼容
    import pymupdf as fitz             # type: ignore
    FITZ_OK = True
except ImportError:                    # pragma: no cover
    try:
        import fitz                    # type: ignore
        FITZ_OK = True
    except ImportError:                # pragma: no cover
        fitz = None
        FITZ_OK = False

_NEED_FITZ = unittest.skipUnless(FITZ_OK, "需要 PyMuPDF")


def _rmtree(p: Path):
    """删临时目录（先 GC 再删，失败重试几次）。

    assertRaises 的上下文对象把异常吊到测试方法返回之后；异常↔traceback↔帧
    是环，要等 GC 才回收，而「PDF 打不开」那条路径上 PyMuPDF 的文件句柄正挂在
    这些帧里——不先 collect，Windows 上坏 PDF 被占着（WinError 32），整个目录
    都会留在 %TEMP%（实测每次全量跑漏一个目录）。
    """
    for _ in range(10):
        gc.collect()
        if not p.exists():
            return
        shutil.rmtree(p, ignore_errors=True)
        if not p.exists():
            return
        time.sleep(0.05)


# ══════════════════════════════════════════════════════════════════
# 纯函数：bbox / 假 pixmap
# ══════════════════════════════════════════════════════════════════
class PageSourceTest(unittest.TestCase):
    def test_image_source_has_no_page(self):
        s = ocr_engine._PageSource(Path("a.png"))
        self.assertFalse(s.is_pdf_page)
        self.assertIsNone(s.page_no)
        self.assertIsNone(s.dpi)
        self.assertEqual(s.label(), "a.png")

    def test_pdf_source_label_and_dpi(self):
        s = ocr_engine._PageSource(Path("book.pdf"), 7, 150)
        self.assertTrue(s.is_pdf_page)
        self.assertEqual((s.page_no, s.dpi), (7, 150))
        self.assertEqual(s.label(), "book.pdf#7")
        self.assertIn("book.pdf#7", repr(s))


class FakePixmapFallbackTest(unittest.TestCase):
    """行距 ≠ width×n（对齐填充）或模式罕见 → 走 PNG 编解码兜底，像素仍正确。"""

    def _png_bytes(self, mode, size):
        import io
        buf = io.BytesIO()
        Image.new(mode, size, (200, 10, 10) if mode == "RGB" else 128).save(buf, "PNG")
        return buf.getvalue()

    def test_padded_stride_falls_back_to_png(self):
        w, h, n = 3, 2, 3
        row = w * n
        samples = b"".join(bytes([1, 2, 3]) * w + b"\x00\x00" for _ in range(h))  # stride=row+2
        pix = types.SimpleNamespace(width=w, height=h, n=n, alpha=0,
                                    stride=row + 2, samples=samples,
                                    tobytes=lambda fmt: self._png_bytes("RGB", (w, h)))
        img = _pixmap_to_image(pix)
        self.assertEqual((img.mode, img.size), ("RGB", (w, h)))
        self.assertEqual(img.getpixel((0, 0)), (200, 10, 10))

    def test_unknown_mode_falls_back_to_png(self):
        w, h = 2, 2
        pix = types.SimpleNamespace(width=w, height=h, n=5, alpha=0, stride=w * 5,
                                    samples=b"\x00" * (w * h * 5),
                                    tobytes=lambda fmt: self._png_bytes("L", (w, h)))
        img = _pixmap_to_image(pix)
        self.assertEqual((img.mode, img.size), ("L", (w, h)))


class BboxPixelsTest(unittest.TestCase):
    def test_999_is_full_extent(self):
        # 上游口径 v/999*size：999 → 正好等于宽/高
        self.assertEqual(ocr_engine.bbox_to_pixels([0, 0, 999, 999], 400, 300),
                         (0, 0, 400, 300))

    def test_middle_box(self):
        x1, y1, x2, y2 = ocr_engine.bbox_to_pixels([100, 200, 500, 800], 400, 300)
        self.assertEqual((x1, y1, x2, y2), (40, 60, 200, 240))

    def test_clamped_and_degenerate(self):
        self.assertEqual(ocr_engine.bbox_to_pixels([-50, 0, 1200, 999], 100, 100),
                         (0, 0, 100, 100))
        self.assertIsNone(ocr_engine.bbox_to_pixels([10, 10, 10, 500], 100, 100))   # 零宽
        self.assertIsNone(ocr_engine.bbox_to_pixels([500, 10, 10, 500], 100, 100))  # 反向
        self.assertIsNone(ocr_engine.bbox_to_pixels([0, 0, 1, 1], 100, 100))        # <1px

    def test_bad_input(self):
        for bad in (None, "abcd", [1, 2, 3], ["a", 0, 1, 1], (1, 2, 3, 4, 5)):
            self.assertIsNone(ocr_engine.bbox_to_pixels(bad, 10, 10), bad)
        self.assertIsNone(ocr_engine.bbox_to_pixels([0, 0, 999, 999], 0, 10))


# ══════════════════════════════════════════════════════════════════
# 真 fitz：像素等价 / 页号 / 错误路径
# ══════════════════════════════════════════════════════════════════
@_NEED_FITZ
class InMemoryRenderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ocr_a8_"))
        self.pdf = self.tmp / "doc.pdf"
        doc = fitz.open()
        for i in range(1, 4):
            page = doc.new_page(width=595, height=842)
            page.insert_text((72, 100), f"PAGE {i}", fontsize=14)
            # 每页一块不同颜色的矩形：RGB 三通道取值各异，能发现通道/行距错位
            rgb = ((i * 60) / 255, (255 - i * 40) / 255, (20 + i * 70) / 255)
            page.draw_rect(fitz.Rect(50, 150, 300, 400), color=rgb, fill=rgb)
            page.draw_rect(fitz.Rect(320, 150, 560, 400), color=(0, 0, 0),
                           fill=(230 / 255, 240 / 255, 250 / 255))
        doc.save(str(self.pdf))
        doc.close()
        self._old = applog.log_ocr
        applog.log_ocr = lambda m: None

    def tearDown(self):
        applog.log_ocr = self._old
        _rmtree(self.tmp)

    def _file_pages(self, dpi, page_range=""):
        out = self.tmp / "png"
        out.mkdir(exist_ok=True)
        return OcrEngine.pdf_to_images(self.pdf, dpi=dpi, out_dir=out,
                                       page_range=page_range)

    def test_pixels_identical_to_png_files(self):
        for dpi in (72, 150, 200):
            files = self._file_pages(dpi)
            mem = OcrEngine.pdf_to_pages(self.pdf, dpi=dpi)
            self.assertEqual(len(mem), len(files), f"dpi={dpi}")
            for (n, img), f in zip(mem, files):
                with Image.open(f) as ref:
                    self.assertEqual((n, img.mode, img.size), (n, ref.mode, ref.size),
                                     f"dpi={dpi} 第{n}页 尺寸/模式不一致")
                    self.assertEqual(img.tobytes(), ref.tobytes(),
                                     f"dpi={dpi} 第{n}页 像素不一致")

    def test_page_size_follows_dpi(self):
        (n, img), = OcrEngine.pdf_to_pages(self.pdf, dpi=144, page_range="1")
        self.assertEqual(img.size, (round(595 * 144 / 72), round(842 * 144 / 72)))

    def test_page_range_and_original_numbers(self):
        mem = OcrEngine.pdf_to_pages(self.pdf, dpi=72, page_range="3,1")
        self.assertEqual([n for n, _ in mem], [1, 3])
        self.assertEqual(OcrEngine.pdf_page_list(self.pdf, "2-3"), [2, 3])
        self.assertEqual(OcrEngine.pdf_page_list(self.pdf), [1, 2, 3])
        self.assertEqual(OcrEngine.pdf_page_list(self.pdf, "9-"), [3])

    def test_dpi_normalized(self):
        """None → 200；9999 夹到 600；10 夹到 72。口径 = 旧文件路径在同一 dpi 的尺寸。"""
        for given, want in ((None, 200), (9999, 600), (10, 72)):
            _, mem = OcrEngine.pdf_to_pages(self.pdf, dpi=given, page_range="1")[0]
            ref_file = self._file_pages(want, "1")[0]
            with Image.open(ref_file) as ref:
                self.assertEqual(mem.size, ref.size, f"dpi={given!r}")
        _, lo = OcrEngine.pdf_to_pages(self.pdf, dpi=10, page_range="1")[0]
        _, hi = OcrEngine.pdf_to_pages(self.pdf, dpi=9999, page_range="1")[0]
        self.assertGreater(hi.size[0], lo.size[0], "600 dpi 必须比 72 dpi 宽")

    def test_bad_range_is_engine_error(self):
        for spec in ("abc", "1-x", "3-1"):
            with self.assertRaises(EngineError) as cm:
                OcrEngine.pdf_to_pages(self.pdf, page_range=spec)
            self.assertIn(spec, str(cm.exception))
            with self.assertRaises(EngineError):
                OcrEngine.pdf_page_list(self.pdf, spec)

    def test_missing_and_corrupt_pdf_are_engine_errors(self):
        with self.assertRaises(EngineError) as cm:
            OcrEngine.pdf_page_list(self.tmp / "nope.pdf")
        self.assertIn("nope.pdf", str(cm.exception))
        bad = self.tmp / "bad.pdf"
        bad.write_bytes(b"%PDF-1.4 not really a pdf")
        with self.assertRaises(EngineError) as cm:
            OcrEngine.pdf_to_pages(bad)
        self.assertIn("bad.pdf", str(cm.exception))

    def test_render_page_out_of_range(self):
        with self.assertRaises(EngineError):
            OcrEngine.pdf_render_page(self.pdf, 4)


@_NEED_FITZ
class PixmapModesTest(unittest.TestCase):
    """灰度 / 带 alpha / CMYK pixmap：frombytes 路径与 PNG 落盘逐字节一致。"""

    def _check(self, pix):
        import io
        ref = Image.open(io.BytesIO(pix.tobytes("png")))
        img = _pixmap_to_image(pix)
        self.assertEqual((img.mode, img.size), (ref.mode, ref.size))
        self.assertEqual(img.tobytes(), ref.tobytes())

    def test_gray(self):
        w, h = 7, 5
        data = bytes(range(w * h))
        self._check(fitz.Pixmap(fitz.csGRAY, w, h, data, 0))

    def test_rgba_uses_png_fallback(self):
        """带 alpha 的 pixmap 走 PNG 兜底：结果与 tobytes('png') 解码一致。"""
        w, h = 6, 4
        data = bytes((i * 7) % 256 for i in range(w * h * 4))
        self._check(fitz.Pixmap(fitz.csRGB, w, h, data, 1))

    def test_rgb(self):
        w, h = 6, 4
        data = bytes((i * 5) % 256 for i in range(w * h * 3))
        self._check(fitz.Pixmap(fitz.csRGB, w, h, data, 0))
        # RGB 走的是 frombytes 快路径（与 samples 直接相等）
        img = _pixmap_to_image(fitz.Pixmap(fitz.csRGB, w, h, data, 0))
        self.assertEqual(img.mode, "RGB")
        self.assertEqual(img.tobytes(), data)

    def test_page_render_with_alpha_matches_png(self):
        """get_pixmap(alpha=True)：内存图像与 pix.save() 的 PNG 逐字节一致。"""
        import io
        doc = fitz.open()
        page = doc.new_page(width=80, height=60)
        page.draw_rect(fitz.Rect(0, 0, 80, 60), color=None, fill=(0.8, 0.2, 0.4))
        pix = page.get_pixmap(matrix=fitz.Matrix(1, 1), alpha=True)
        doc.close()
        ref = Image.open(io.BytesIO(pix.tobytes("png")))
        img = _pixmap_to_image(pix)
        self.assertEqual((img.mode, img.size), (ref.mode, ref.size))
        self.assertEqual(img.tobytes(), ref.tobytes())


# ══════════════════════════════════════════════════════════════════
# recognize() 端到端（真 PDF + 假模型）
# ══════════════════════════════════════════════════════════════════
@_NEED_FITZ
class RecognizeInMemoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ocr_a8r_"))
        self.pdf = self.tmp / "one.pdf"
        doc = fitz.open()
        page = doc.new_page(width=400, height=300)
        page.draw_rect(fitz.Rect(0, 0, 400, 300), color=None, fill=(10 / 255, 200 / 255, 30 / 255))
        doc.save(str(self.pdf))
        doc.close()
        self._had = "torch" in sys.modules
        self._old_torch = sys.modules.get("torch")
        sys.modules["torch"] = types.SimpleNamespace(
            inference_mode=lambda: mock.MagicMock())
        self._old_log = applog.log_ocr
        applog.log_ocr = lambda m: None

    def tearDown(self):
        if self._had and self._old_torch is not None:
            sys.modules["torch"] = self._old_torch
        else:
            sys.modules.pop("torch", None)
        applog.log_ocr = self._old_log
        _rmtree(self.tmp)

    def _engine(self, text=None):
        eng = OcrEngine(self.tmp / "model")
        eng.ready = True
        eng.device = "cpu"
        eng.tokenizer = object()
        calls = []

        def infer(tokenizer, **kwargs):
            calls.append(kwargs)
            pages = []
            for item in kwargs["image_file"]:
                tag = "PDFPAGE" if not isinstance(item, str) else "FILE"
                pages.append(f"<PAGE><BLOCK>text[0,0,9,9]<FORK>{tag}")
            return {"text": text if text is not None else "".join(pages),
                    "token_ids": [1] * 3, "finish_reason": "stop",
                    "num_pages_out": len(kwargs["image_file"]),
                    "expected_pages": len(kwargs["image_file"]), "time": 1.0,
                    "prefill_time": 0.5}
        eng.model = types.SimpleNamespace(infer=infer)
        eng.calls = calls
        return eng

    def test_model_gets_rendered_page_and_sink_crops_it(self):
        raw = ("<PAGE><BLOCK>image[0,0,999,999]<FORK>![](page1_0_0_999_999.jpg)")
        eng = self._engine(raw)
        got = []

        def sink(page_no, idx, crop, bbox):
            got.append((page_no, idx, crop.size, bbox))
            return f"one_assets/page{page_no}_img{idx}.png"
        with mock.patch("tempfile.mkdtemp", side_effect=AssertionError("不应写临时文件")):
            res = eng.recognize([self.pdf], dpi=72, image_sink=sink)
        page_img = eng.calls[0]["image_file"][0]
        self.assertIsInstance(page_img, Image.Image)
        self.assertEqual(page_img.size, (400, 300))
        # 整页 bbox → 裁出来的就是整页；像素 = 绿色底
        self.assertEqual(got, [(1, 1, (400, 300), [0, 0, 999, 999])])
        self.assertEqual(got[0][2][0], page_img.size[0])
        self.assertEqual(res["images"][0]["target"], "one_assets/page1_img1.png")
        self.assertIn("![［图片区域 第1页 (0,0)-(999,999)］](one_assets/page1_img1.png)",
                      res["pages"][0])

    def test_two_pdfs_and_images_mixed(self):
        eng = self._engine()
        png = self.tmp / "b.png"
        Image.new("RGB", (20, 20), "white").save(png)
        with mock.patch("tempfile.mkdtemp", side_effect=AssertionError("不应写临时文件")):
            res = eng.recognize([self.pdf, png], max_merged_pages=1)
        self.assertEqual(res["pages"], ["PDFPAGE", "FILE"])
        self.assertIsInstance(eng.calls[0]["image_file"][0], Image.Image)
        self.assertEqual(eng.calls[1]["image_file"], [str(png)])


if __name__ == "__main__":
    unittest.main()
