# -*- coding: utf-8 -*-
"""tests/test_image_extract.py — E15：图片/图表区域按 bbox 裁剪（引擎层）

契约（第七批）：
  • recognize(..., image_sink=sink)：sink(page_no, index, crop_image, bbox) 返回
    该图的 Markdown 链接目标；引擎把该页的 `*［图片区域 …］*` 占位符换成
    `![［图片区域 …］](目标)`，并返回 images=[{page,index,bbox,target}]
  • bbox 是 0–999 归一坐标，像素框 = v/999×(宽,高)（与上游 draw_bounding_boxes
    一致）；裁图像素必须与 PIL 直接 crop 逐字节相同
  • 配对：占位符坐标 == 块 bbox 精确配对，否则按阅读序补配；多余的占位符保留
  • 不传 sink → 行为与旧版完全一致（占位符保留、images == []）
  • 单张失败（sink 抛异常 / 返回 None / 退化 bbox）只跳过该张，识别不失败
  • 页图可以是文件路径（图片输入）或内存 PIL.Image（A8 的 PDF 页）
  • cjk_spacing / join_lines / 多组合并不影响占位符识别与页号
"""
from __future__ import annotations

import shutil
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
from ocr_engine import OcrEngine  # noqa: E402
import ocr_postprocess  # noqa: E402


def blk(label, content, bbox="[100,200,500,800]"):
    return f"<BLOCK>{label}{bbox}<FORK>{content}"


def img_blk(bbox="[100,200,500,800]", page=1, coords=None):
    x1, y1, x2, y2 = coords or tuple(int(v) for v in bbox.strip("[]").split(","))
    return blk("image", f"![](page{page}_{x1}_{y1}_{x2}_{y2}.jpg)", bbox)


def _bare_engine():
    eng = object.__new__(OcrEngine)
    eng.ready = True
    eng._lock = threading.Lock()
    eng.cancel_event = threading.Event()
    eng.model = None
    eng.tokenizer = None
    eng.stream_state = {"chars": 0}
    eng._error = None
    eng._last_infer = None
    eng.generated_chars = lambda: 0
    return eng


class RecordingSink:
    def __init__(self, prefix="doc_assets", fail_on=None, decline=None):
        self.prefix = prefix
        self.calls = []
        self.fail_on = fail_on or set()
        self.decline = decline or set()

    def __call__(self, page_no, idx, crop, bbox):
        self.calls.append({"page": page_no, "index": idx, "crop": crop.copy(),
                           "bbox": bbox, "mode": crop.mode})
        if (page_no, idx) in self.fail_on:
            raise OSError("disk full")
        if (page_no, idx) in self.decline:
            return None
        return f"{self.prefix}/page{page_no}_img{idx}.png"


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ocr_e15_"))
        self.logs = {"ocr": [], "warn": []}
        self._old = (applog.log_ocr, applog.log_warn)
        applog.log_ocr = self.logs["ocr"].append
        applog.log_warn = self.logs["warn"].append
        ocr_engine._STREAM_HOOK.update(cancel_event=None, state=None)

    def tearDown(self):
        applog.log_ocr, applog.log_warn = self._old
        ocr_engine._STREAM_HOOK.update(cancel_event=None, state=None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _png(self, name, w, h):
        """四象限不同颜色的测试页：裁剪位置错了像素就对不上。"""
        p = self.tmp / name
        img = Image.new("RGB", (w, h), "white")
        colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)]
        for i, c in enumerate(colors):
            x0 = (i % 2) * (w // 2)
            y0 = (i // 2) * (h - h // 2)
            for y in range(y0, h if i // 2 else h // 2):
                for x in range(x0, w if i % 2 else w // 2):
                    img.putpixel((x, y), c)
        img.save(p)
        return p

    def _run(self, eng, paths, raw, sink=None, pages=None, raw_fn=None, **kw):
        """raw_fn(first_page_no, n_pages) → 该组的原始输出（多组时按组生成）。"""
        cursor = [0]

        def fake_infer(self_eng, images, prompt, crop_mode=None, max_new_tokens=None):
            n = len(images)
            text = raw_fn(cursor[0] + 1, n) if raw_fn else raw
            cursor[0] += n
            return text, {}
        patchers = [mock.patch.object(OcrEngine, "_infer", new=fake_infer)]
        if pages is not None:      # 模拟 A8：页以内存 PIL.Image 交给模型
            patchers.append(mock.patch.object(
                OcrEngine, "_render_pages",
                new=lambda self_eng, group: [pages.pop(0) for _ in group]))
            patchers.append(mock.patch.object(
                OcrEngine, "pdf_page_list",
                new=lambda self_eng, pdf_path, page_range="": [1]))
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        return eng.recognize(paths, image_sink=sink, **kw)


FIXTURES = ROOT / "tests" / "fixtures"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class RealModelFormatTest(_Base):
    """用 Unlimited-OCR-2 的**真实**输出（tests/fixtures/）走一遍提取。

    真实输出里图片/图表块是「空内容 + bbox」，占位符由 ocr_postprocess 按 bbox
    生成；这里验证占位符 → 裁图 → 链接在真实数据上闭环（v1.9.0 打包冒烟发现：
    旧实现把这种块整个丢掉，E15 一张都提不出来）。
    """

    def _pages(self, n=3, w=400, h=300):
        return [Image.open(self._png(f"p{i}.png", w, h)).convert("RGB") for i in range(1, n + 1)]

    def test_real_pdf3_extracts_one_image_per_page(self):
        pages = self._pages()
        sink = RecordingSink()
        res = self._run(_bare_engine(), [self.tmp / f"p{i}.png" for i in range(1, 4)],
                        _fixture("real_unlimitedocr2_pdf3.txt"), sink)
        self.assertEqual([(f["page"], f["index"]) for f in res["images"]],
                         [(1, 1), (2, 1), (3, 1)])
        self.assertEqual([f["target"] for f in res["images"]],
                         ["doc_assets/page1_img1.png", "doc_assets/page2_img1.png",
                          "doc_assets/page3_img1.png"])
        for i, page_md in enumerate(res["pages"], start=1):
            self.assertIn(f"![［图片区域 第{i}页 (", page_md)
            self.assertNotIn("*［图片区域", page_md)
        # 裁剪框 = bbox_to_pixels(模型 bbox, 400, 300)，裁图像素与 PIL 直接 crop 相同
        from ocr_engine import bbox_to_pixels
        page = pages[0]
        for call, bbox in zip(sink.calls, ([197, 308, 849, 580], [158, 266, 843, 584],
                                           [197, 308, 849, 579])):
            self.assertEqual(call["bbox"], bbox)
            box = bbox_to_pixels(bbox, 400, 300)
            self.assertEqual(call["crop"].size, (box[2] - box[0], box[3] - box[1]))
            self.assertEqual(call["crop"].tobytes(), page.crop(box).tobytes())
        for im in pages:
            im.close()

    def test_real_photo_only_page_links_whole_page(self):
        pages = self._pages(1)
        sink = RecordingSink()
        res = self._run(_bare_engine(), [self.tmp / "p1.png"],
                        _fixture("real_unlimitedocr2_photo_only.txt"), sink)
        self.assertEqual(res["pages"], ["![［图片区域 第1页 (0,0)-(999,999)］](doc_assets/page1_img1.png)"])
        self.assertEqual(sink.calls[0]["crop"].size, (400, 300))

    def test_real_output_without_sink_keeps_placeholders(self):
        """不开提取：真实输出的图片区域现在是可见占位符（以前无声消失）。"""
        res = self._run(_bare_engine(), [self.tmp / "p1.png"],
                        _fixture("real_unlimitedocr2_photo_only.txt"))
        self.assertEqual(res["pages"], ["*［图片区域 第1页 (0,0)-(999,999)］*"])
        self.assertEqual(res["images"], [])
        single = self._run(_bare_engine(), [self.tmp / "p1.png"],
                           _fixture("real_unlimitedocr2_single_screenshot.txt"))
        self.assertEqual(single["pages"][0].splitlines()[-1],
                         "*［图片区域 第1页 (211,264)-(805,701)］*")
        types = [b["type"] for b in single["blocks"][0]["blocks"]]
        self.assertEqual(types, ["header", "text", "text", "image_caption", "chart"])

    def test_real_output_page_numbers_are_absolute_across_groups(self):
        """引擎逐页渲染：占位符页号必须是绝对页号（第 2 页起不能都标成第 1 页）。"""
        segs = [s for s in ocr_postprocess.PAGE_SPLIT_RE.split(
            _fixture("real_unlimitedocr2_pdf3.txt")) if s.strip()]
        self.assertEqual(len(segs), 3)
        self._pages()                         # 生成 p1..p3.png（页图必须是真文件）

        def raw_fn(first, n):
            return "".join(f"<PAGE>{segs[first - 1 + i]}" for i in range(n))
        sink = RecordingSink()
        res = self._run(_bare_engine(), [self.tmp / f"p{i}.png" for i in range(1, 4)],
                        None, sink, raw_fn=raw_fn, max_merged_pages=2)
        self.assertEqual(res["groups"], 2)
        self.assertIn("![［图片区域 第1页 (197,308)-(849,580)］](doc_assets/page1_img1.png)",
                      res["pages"][0])
        self.assertIn("![［图片区域 第2页 (158,266)-(843,584)］](doc_assets/page2_img1.png)",
                      res["pages"][1])
        self.assertIn("![［图片区域 第3页 (197,308)-(849,579)］](doc_assets/page3_img1.png)",
                      res["pages"][2])
        # 第二组是单页组：_render(text) 也要带绝对页号
        no_sink = self._run(_bare_engine(), [self.tmp / f"p{i}.png" for i in range(1, 4)],
                            None, None, raw_fn=raw_fn, max_merged_pages=2)
        self.assertIn("*［图片区域 第2页 (158,266)-(843,584)］*", no_sink["pages"][1])
        self.assertIn("*［图片区域 第3页 (197,308)-(849,579)］*", no_sink["pages"][2])
        self.assertNotIn("第1页 (158,266)", no_sink["pages"][1])


class PlaceholderReplaceUnitTest(_Base):
    """replace_image_placeholders：纯函数层的配对/替换规则。"""

    def setUp(self):
        super().setUp()
        self.img = Image.new("RGB", (400, 300), (9, 9, 9))
        self.md = ("正文一段。\n\n*［图片区域 第1页 (100,200)-(500,800)］*\n\n"
                   "结尾。")

    def test_replaces_with_alt_and_target(self):
        sink = RecordingSink()
        out, found = ocr_engine.replace_image_placeholders(
            self.md, [{"type": "image", "bbox": [100, 200, 500, 800]}], self.img, sink, 1)
        self.assertEqual(
            out, "正文一段。\n\n![［图片区域 第1页 (100,200)-(500,800)］](doc_assets/page1_img1.png)\n\n结尾。")
        self.assertEqual(found, [{"page": 1, "index": 1, "bbox": [100, 200, 500, 800],
                                  "target": "doc_assets/page1_img1.png"}])

    def test_crop_pixels_equal_pil_crop(self):
        """裁出来的像素必须等于直接对页图 PIL crop 的结果（逐字节）。"""
        page = self._png("px.png", 400, 300)
        with Image.open(page) as im:
            sink = RecordingSink()
            ocr_engine.replace_image_placeholders(
                self.md, [{"type": "image", "bbox": [100, 200, 500, 800]}], im, sink, 1)
            self.assertEqual(sink.calls[0]["crop"].tobytes(),
                             im.crop((40, 60, 200, 240)).tobytes())

    def test_cjk_spaced_placeholder_matches(self):
        sink = RecordingSink()
        md = "*［图片区域 第 1 页 (100, 200)-(500, 800)］*"
        out, found = ocr_engine.replace_image_placeholders(
            md, [{"type": "image", "bbox": [100, 200, 500, 800]}], self.img, sink, 1)
        self.assertEqual(len(found), 1)
        self.assertTrue(out.startswith("![［图片区域 第1页 (100,200)-(500,800)］]("))

    def test_target_with_space_is_angle_bracketed(self):
        sink = lambda p, i, c, b: "my assets/page1_img1.png"
        out, _ = ocr_engine.replace_image_placeholders(
            self.md, [{"type": "image", "bbox": [100, 200, 500, 800]}], self.img, sink, 1)
        self.assertIn("](<my assets/page1_img1.png>)", out)

    def test_more_placeholders_than_blocks_keeps_extra(self):
        md = ("*［图片区域 第1页 (100,200)-(500,800)］*\n\n"
              "*［图片区域 第1页 (0,0)-(10,10)］*")
        out, found = ocr_engine.replace_image_placeholders(
            md, [{"type": "image", "bbox": [100, 200, 500, 800]}], self.img,
            RecordingSink(), 1)
        self.assertEqual(len(found), 1)
        self.assertIn("*［图片区域 第1页 (0,0)-(10,10)］*", out)
        self.assertNotIn("(100,200)-(500,800)］*", out)

    def test_bbox_mismatch_falls_back_to_reading_order(self):
        # 占位符坐标与块 bbox 不同（模型内容里的文件名与块框不一致）→ 仍按顺序配对
        sink = RecordingSink()
        out, found = ocr_engine.replace_image_placeholders(
            "*［图片区域 第1页 (1,1)-(2,2)］*",
            [{"type": "image", "bbox": [100, 200, 500, 800]}], self.img, sink, 1)
        self.assertEqual(len(found), 1)
        self.assertEqual(sink.calls[0]["bbox"], [100, 200, 500, 800])   # 用块 bbox 裁
        self.assertIn("第1页 (1,1)-(2,2)］", out)                          # alt 保留原文

    def test_exact_bbox_match_wins_over_order(self):
        # 两个占位符、两个块：第一个占位符的坐标对应第二个块 → 精确配对优先
        sink = RecordingSink()
        md = ("*［图片区域 第1页 (0,0)-(999,999)］*\n\n*［图片区域 第1页 (100,200)-(500,800)］*")
        blocks = [{"type": "image", "bbox": [100, 200, 500, 800]},
                  {"type": "figure", "bbox": [0, 0, 999, 999]}]
        out, found = ocr_engine.replace_image_placeholders(md, blocks, self.img, sink, 1)
        by_target = {f["index"]: f["bbox"] for f in found}
        self.assertEqual(by_target[1], [0, 0, 999, 999])     # 第一个占位符 → 全页块
        self.assertEqual(by_target[2], [100, 200, 500, 800])
        self.assertLess(out.find("page1_img1.png"), out.find("page1_img2.png"))

    def test_no_sink_or_no_image_or_no_blocks_is_noop(self):
        blocks = [{"type": "image", "bbox": [100, 200, 500, 800]}]
        for out, found in (
                ocr_engine.replace_image_placeholders(self.md, blocks, self.img, None, 1),
                ocr_engine.replace_image_placeholders(self.md, blocks, None, RecordingSink(), 1),
                ocr_engine.replace_image_placeholders(self.md, [], self.img, RecordingSink(), 1)):
            self.assertEqual(out, self.md)
            self.assertEqual(found, [])

    def test_sink_declines_or_raises_keeps_placeholder(self):
        blocks = [{"type": "image", "bbox": [100, 200, 500, 800]}]
        out, found = ocr_engine.replace_image_placeholders(
            self.md, blocks, self.img, RecordingSink(decline={(1, 1)}), 1)
        self.assertEqual((out, found), (self.md, []))
        with mock.patch.object(applog, "log_warn") as warn:
            out, found = ocr_engine.replace_image_placeholders(
                self.md, blocks, self.img, RecordingSink(fail_on={(1, 1)}), 1)
        self.assertEqual((out, found), (self.md, []))
        self.assertTrue(warn.called, "sink 抛异常必须记一条告警")

    def test_degenerate_block_bbox_is_skipped(self):
        sink = RecordingSink()
        blocks = [{"type": "image", "bbox": [0, 0, 999, 999]},          # 正常
                  {"type": "image", "bbox": [10, 10, 10, 500]},         # 零宽
                  {"type": "image", "bbox": None}]                      # 无框
        md = ("*［图片区域 第1页 (0,0)-(999,999)］*\n\n*［图片区域 第1页 (10,10)-(10,500)］*\n\n"
              "*［图片区域 第1页 (1,1)-(2,2)］*")
        out, found = ocr_engine.replace_image_placeholders(md, blocks, self.img, sink, 1)
        self.assertEqual(found, [{"page": 1, "index": 1, "bbox": [0, 0, 999, 999],
                                  "target": "doc_assets/page1_img1.png"}])
        self.assertEqual(out.count("］*"), 2, "两个退化块的占位符应原样保留")

    def test_non_rgb_source_converted_for_png(self):
        pal = Image.new("P", (400, 300), 3).convert("RGB")
        p = pal.quantize()
        sink = RecordingSink()
        _, found = ocr_engine.replace_image_placeholders(
            self.md, [{"type": "image", "bbox": [100, 200, 500, 800]}], p, sink, 1)
        self.assertEqual(sink.calls[0]["mode"], "RGB")


class RecognizeExtractTest(_Base):
    def test_single_page_two_images(self):
        page = self._png("p1.png", 400, 300)
        raw = ("<PAGE>" + blk("text", "第一段", "[0,0,999,100]")
               + img_blk("[100,200,500,800]")
               + blk("text", "中间", "[0,850,999,999]")
               + img_blk("[0,0,500,100]"))
        sink = RecordingSink()
        res = self._run(_bare_engine(), [page], raw, sink)
        md = res["pages"][0]
        self.assertNotIn("*［图片区域", md)
        self.assertIn("![［图片区域 第1页 (100,200)-(500,800)］](doc_assets/page1_img1.png)", md)
        self.assertIn("![［图片区域 第1页 (0,0)-(500,100)］](doc_assets/page1_img2.png)", md)
        self.assertIn("第一段", md)
        self.assertEqual([f["target"] for f in res["images"]],
                         ["doc_assets/page1_img1.png", "doc_assets/page1_img2.png"])
        # 像素框：100/999*400=40, 200/999*300=60, 500/999*400=200, 800/999*300=240
        self.assertEqual(sink.calls[0]["crop"].size, (160, 180))
        with Image.open(page) as im:
            self.assertEqual(sink.calls[0]["crop"].tobytes(),
                             im.crop((40, 60, 200, 240)).tobytes())
            # 第二张：0,0,500,100 → (0,0,200,30)，落在左上角红色象限
            self.assertEqual(sink.calls[1]["crop"].getpixel((5, 5)), (255, 0, 0))
            # 第一张：(40,60)-(200,240)，x<200 全在左半边，y 跨上下象限
            c = sink.calls[0]["crop"]
            self.assertEqual(c.getpixel((5, 5)), (255, 0, 0))        # 左上红
            self.assertEqual(c.getpixel((5, c.size[1] - 5)), (0, 0, 255))  # 左下蓝
            self.assertEqual(sink.calls[1]["crop"].getpixel((c.size[0] - 5, 5)), (255, 0, 0))

    def test_without_sink_behavior_unchanged(self):
        page = self._png("p1.png", 400, 300)
        raw = "<PAGE>" + blk("text", "正文") + img_blk()
        res = self._run(_bare_engine(), [page], raw, None)
        self.assertEqual(res["pages"][0],
                         ocr_postprocess.to_gui_markdown(raw))
        self.assertIn("图片区域", res["pages"][0])
        self.assertEqual(res["images"], [])
        self.assertFalse(any("图片区域提取" in m for m in self.logs["ocr"]))

    def test_multi_page_numbering_and_grouping(self):
        p1, p2, p3 = (self._png("p1.png", 400, 300), self._png("p2.png", 200, 400),
                      self._png("p3.png", 300, 300))
        sink = RecordingSink(prefix="book_assets")

        def raw_fn(first, n):
            return "".join(
                f"<PAGE>{img_blk(page=first + i)}" if first + i != 2 else
                f"<PAGE>{img_blk(page=2)}{img_blk('[0,0,999,999]', 2, (0, 0, 999, 999))}"
                for i in range(n))
        res = self._run(_bare_engine(), [p1, p2, p3], None, sink, raw_fn=raw_fn,
                        max_merged_pages=2)
        self.assertEqual(res["groups"], 2)
        self.assertEqual([(f["page"], f["index"]) for f in res["images"]],
                         [(1, 1), (2, 1), (2, 2), (3, 1)])
        self.assertIn("book_assets/page2_img2.png", res["pages"][1])
        self.assertIn("book_assets/page3_img1.png", res["pages"][2])
        self.assertEqual(len(sink.calls), 4)
        # 第 2 页尺寸 200×400：[0,0,999,999] → 整页
        self.assertEqual(sink.calls[2]["crop"].size, (200, 400))
        self.assertTrue(any("图片区域提取：4 张" in m for m in self.logs["ocr"]))

    def test_in_memory_pages_from_pdf_path(self):
        """页图是内存 PIL.Image（A8 的 PDF 页）时同样可裁，且不再打开文件。"""
        mem = Image.new("RGB", (100, 200), (3, 4, 5))
        raw = "<PAGE>" + img_blk("[0,0,999,999]")
        sink = RecordingSink()
        with mock.patch("PIL.Image.open", side_effect=AssertionError("内存页不应再开文件")):
            res = self._run(_bare_engine(), [Path("doc.pdf")], raw, sink,
                            pages=[mem], page_range="")
        self.assertEqual(sink.calls[0]["crop"].size, (100, 200))
        self.assertEqual(res["images"][0]["target"], "doc_assets/page1_img1.png")
        self.assertIn("![［图片区域 第1页 (0,0)-(999,999)］](doc_assets/page1_img1.png)",
                      res["pages"][0])

    def test_postprocess_options_do_not_break_extraction(self):
        page = self._png("p1.png", 400, 300)
        raw = "<PAGE>" + blk("text", "上一行没有句号所以会被接上") + img_blk()
        sink = RecordingSink()
        res = self._run(_bare_engine(), [page], raw, sink,
                        join_lines=True, cjk_spacing=True)
        self.assertEqual(len(res["images"]), 1)
        self.assertNotIn("*［图片区域", res["pages"][0])
        self.assertIn("doc_assets/page1_img1.png", res["pages"][0])

    def test_page_file_missing_keeps_placeholder(self):
        raw = "<PAGE>" + img_blk()
        sink = RecordingSink()
        res = self._run(_bare_engine(), [self.tmp / "missing.png"], raw, sink)
        self.assertEqual(res["images"], [])
        self.assertIn("图片区域", res["pages"][0])
        self.assertEqual(sink.calls, [])
        self.assertTrue(self.logs["warn"], "页图打不开应记告警")

    def test_sink_failure_does_not_fail_recognition(self):
        page = self._png("p1.png", 400, 300)
        raw = "<PAGE>" + blk("text", "正文") + img_blk() + img_blk("[0,0,500,100]")
        sink = RecordingSink(fail_on={(1, 1)})
        res = self._run(_bare_engine(), [page], raw, sink)
        self.assertIn("正文", res["pages"][0])
        self.assertEqual(len(res["images"]), 1)              # 第二张仍成功
        self.assertEqual(res["images"][0]["index"], 2)
        self.assertEqual(res["pages"][0].count("doc_assets/"), 1)
        self.assertEqual(res["pages"][0].count("图片区域"), 2)  # 一张占位符 + 一张 alt

    def test_blank_middle_page_keeps_page_numbers_aligned(self):
        """组内有一个空页（<PAGE><PAGE>）：pages 与 blocks 的页号必须一致，
        第 3 页的图片要按第 3 页提取（评审发现：过滤空页会让后面全部错位）。"""
        p1, p2, p3 = self._png("p1.png", 400, 300), self._png("p2.png", 400, 300), \
            self._png("p3.png", 400, 300)
        raw = ("<PAGE>" + blk("text", "第一页") + "<PAGE>" + "<PAGE>"
               + img_blk(page=3))
        sink = RecordingSink()
        res = self._run(_bare_engine(), [p1, p2, p3], raw, sink)
        self.assertEqual(len(res["pages"]), 3)
        self.assertEqual(res["pages"][1], "")
        self.assertIn("<!-- page 3 -->", res["text"])
        self.assertEqual([(f["page"], f["index"]) for f in res["images"]], [(3, 1)])
        self.assertEqual(sink.calls[0]["crop"].size, (160, 180))
        self.assertEqual([e["page"] for e in res["blocks"]], [1, 3])

    def test_dropped_headers_does_not_drop_images(self):
        page = self._png("p1.png", 400, 300)
        raw = ("<PAGE>" + blk("header", "页眉", "[0,0,999,30]") + img_blk()
               + blk("footer", "页脚", "[0,980,999,999]"))
        sink = RecordingSink()
        res = self._run(_bare_engine(), [page], raw, sink, drop_headers=True)
        self.assertEqual(len(res["images"]), 1)
        self.assertNotIn("页眉", res["pages"][0])
        self.assertIn("doc_assets/page1_img1.png", res["pages"][0])


if __name__ == "__main__":
    unittest.main()
