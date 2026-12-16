# -*- coding: utf-8 -*-
"""tests/test_cli_images.py — CLI 的 --extract-images（E15）

契约（第七批）：
  • `--extract-images` + `--format md` 落盘：图片写 <结果名>_assets/，Markdown 里
    的占位符换成相对链接；--json 管道输出的 results[].images 带提取记录
  • 只对 md 落盘生效：--format txt / 纯管道（无 --out 且 --json）→ 提示并忽略
  • 旧引擎（recognize 不认识 image_sink）→ 提示并忽略，不报错
  • 识别失败 → 回滚已写的图片
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

import cli  # noqa: E402


def _rmtree(p: Path):
    shutil.rmtree(p, ignore_errors=True)


class _SinkEngine:
    """假引擎：认 image_sink 时裁一张 4×4 的图交给它，并返回带占位符的 Markdown。"""

    def __init__(self, *, with_sink=True, fail=False):
        self.ready = True
        self.cancel_event = None
        self.calls = []
        self.with_sink = with_sink
        self.fail = fail
        if with_sink:
            self.recognize = self._recognize_sink

    def load(self, device_pref="auto"):
        return True

    def recognize(self, image_paths, prompt="", progress_cb=None, cancel_event=None):
        return self._run(image_paths, prompt, None)

    def _recognize_sink(self, image_paths, prompt="", progress_cb=None,
                        cancel_event=None, image_sink=None):
        return self._run(image_paths, prompt, image_sink)

    def _run(self, image_paths, prompt, image_sink):
        self.calls.append({"paths": [str(p) for p in image_paths], "sink": image_sink})
        md = ("正文\n\n*［图片区域 第1页 (0,0)-(999,999)］*")
        images = []
        if image_sink is not None:
            target = image_sink(1, 1, Image.new("RGB", (4, 4), (7, 8, 9)),
                                [0, 0, 999, 999])
            md = md.replace("*［图片区域 第1页 (0,0)-(999,999)］*",
                            f"![［图片区域 第1页 (0,0)-(999,999)］]({target})")
            images.append({"page": 1, "index": 1, "bbox": [0, 0, 999, 999],
                           "target": target})
        if self.fail:
            raise RuntimeError("boom")
        return {"text": md, "pages": [md], "elapsed": 0.1, "images": images}


class ExtractImagesCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ocr_cli_img_"))
        self.png = self.tmp / "doc.png"
        Image.new("RGB", (30, 20), (1, 2, 3)).save(self.png)
        self.out = self.tmp / "out"

    def tearDown(self):
        _rmtree(self.tmp)

    def _run(self, argv, engine):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv, engine_factory=lambda: engine)
        return rc, out.getvalue(), err.getvalue()

    def test_md_output_links_and_assets(self):
        eng = _SinkEngine()
        rc, stdout, _ = self._run(["--input", str(self.png), "--out", str(self.out),
                                   "--extract-images"], eng)
        self.assertEqual(rc, cli.EXIT_OK)
        md = self.out / "doc.md"
        self.assertTrue(md.is_file())
        text = md.read_text(encoding="utf-8")
        self.assertIn("![［图片区域 第1页 (0,0)-(999,999)］](doc_assets/page1_img1.png)", text)
        self.assertNotIn("*［图片区域", text)
        self.assertTrue((self.out / "doc_assets" / "page1_img1.png").is_file())
        self.assertIn("图片 1 张 → doc_assets/", stdout)
        self.assertIsNotNone(eng.calls[0]["sink"])

    def test_same_name_rerun_uses_new_stem(self):
        eng = _SinkEngine()
        for _ in range(2):
            rc, _, _ = self._run(["--input", str(self.png), "--out", str(self.out),
                                  "--extract-images", "--quiet"], eng)
            self.assertEqual(rc, cli.EXIT_OK)
        self.assertTrue((self.out / "doc (1).md").is_file())
        text = (self.out / "doc (1).md").read_text(encoding="utf-8")
        self.assertIn("](doc_1_assets/page1_img1.png)", text)
        self.assertTrue((self.out / "doc_1_assets" / "page1_img1.png").is_file())

    def test_json_pipe_lists_images(self):
        """--format md --json：既落盘又输出 JSON（stdout 干净，提取记录在 results[].images）。"""
        eng = _SinkEngine()
        rc, stdout, _ = self._run(["--input", str(self.png), "--out", str(self.out),
                                   "--format", "md", "--extract-images", "--json"], eng)
        self.assertEqual(rc, cli.EXIT_OK)
        item = json.loads(stdout)["results"][0]
        self.assertEqual(item["images"][0]["target"], "doc_assets/page1_img1.png")
        self.assertEqual(item["outPath"], str(self.out / "doc.md"))

    def test_ignored_for_txt_and_pipe_only(self):
        eng = _SinkEngine()
        rc, _, err = self._run(["--input", str(self.png), "--out", str(self.out),
                                "--extract-images", "--format", "txt"], eng)
        self.assertEqual(rc, cli.EXIT_OK)
        self.assertIsNone(eng.calls[0]["sink"])
        self.assertFalse((self.out / "doc_assets").exists())
        self.assertIn("--extract-images", err)
        eng2 = _SinkEngine()
        rc, _, err = self._run(["--input", str(self.png), "--extract-images",
                                "--json"], eng2)
        self.assertEqual(rc, cli.EXIT_OK)
        self.assertIsNone(eng2.calls[0]["sink"], "纯管道没有落盘目标：忽略")

    def test_old_engine_without_sink_param(self):
        eng = _SinkEngine(with_sink=False)
        rc, _, err = self._run(["--input", str(self.png), "--out", str(self.out),
                                "--extract-images"], eng)
        self.assertEqual(rc, cli.EXIT_OK, "旧引擎：只提示，不算失败")
        self.assertIn("--extract-images", err)
        self.assertFalse((self.out / "doc_assets").exists())
        self.assertIn("图片区域", (self.out / "doc.md").read_text(encoding="utf-8"))

    def test_failure_rolls_back(self):
        eng = _SinkEngine(fail=True)
        rc, _, _ = self._run(["--input", str(self.png), "--out", str(self.out),
                              "--extract-images"], eng)
        self.assertEqual(rc, cli.EXIT_PARTIAL)
        self.assertFalse((self.out / "doc_assets").exists(), "失败不留无主图片")
        self.assertFalse((self.out / "doc.md").exists())

    def test_target_avoids_lossy_asset_dir_collision(self):
        """doc.md 已存在且 doc_1_assets/ 是别的结果（doc_1.png）的：目标要跳到 doc (2).md。"""
        eng = _SinkEngine()
        self.out.mkdir()
        (self.out / "doc.md").write_text("x", encoding="utf-8")
        (self.out / "doc_1_assets").mkdir()
        (self.out / "doc_1_assets" / "page1_img1.png").write_bytes(b"other")
        rc, _, _ = self._run(["--input", str(self.png), "--out", str(self.out),
                              "--extract-images"], eng)
        self.assertEqual(rc, cli.EXIT_OK)
        self.assertTrue((self.out / "doc (2).md").is_file())
        self.assertIn("](doc_2_assets/page1_img1.png)",
                      (self.out / "doc (2).md").read_text(encoding="utf-8"))
        self.assertEqual((self.out / "doc_1_assets" / "page1_img1.png").read_bytes(), b"other",
                         "别的结果的图片不能被覆盖")

    def test_flag_off_by_default(self):
        eng = _SinkEngine()
        rc, _, _ = self._run(["--input", str(self.png), "--out", str(self.out)], eng)
        self.assertEqual(rc, cli.EXIT_OK)
        self.assertIsNone(eng.calls[0]["sink"])
        self.assertFalse((self.out / "doc_assets").exists())

    def test_argparser_has_flag(self):
        ap = cli.build_arg_parser()
        ns = ap.parse_args(["--input", "x.png", "--extract-images"])
        self.assertTrue(ns.extract_images)


if __name__ == "__main__":
    unittest.main()
