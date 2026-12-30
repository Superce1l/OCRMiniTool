# -*- coding: utf-8 -*-
"""tests/test_frontend_batch7.py — 第七批前端：E15 图片预览 / 设置开关 / E20 缩略图

静态契约测试（不依赖 GUI）：
  • 设置页新增「提取图片区域」「最近识别显示缩略图」两个开关（switch + data-i18n-aria）
  • fillSettings 用 setBoolSetting 回填；change → pushSettings 对应键
  • 预览渲染：相对路径的图片链接改走 /api/output-asset?path=…（仅 web 模式；
    带 scheme / 绝对路径 / 锚点不动），原文与复制/保存不受影响
  • 结果标题行 #result-images 徽标：有 images 才显示
  • 历史列表：后端给 thumb=true 且 web 模式才画 .hthumb；CSS 有对应样式
  • 语言包两侧都有新增键；静态资源版本号已递增（避免 WebView 缓存旧 JS）
"""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "webview"
APP_JS = WEB / "js" / "app.js"
INDEX = WEB / "index.html"
CSS = WEB / "css" / "app.css"
ZH = json.loads((WEB / "locales" / "zh.json").read_text(encoding="utf-8"))
EN = json.loads((WEB / "locales" / "en.json").read_text(encoding="utf-8"))


def read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def chunk(text: str, start: str, end: str) -> str:
    i = text.find(start)
    assert i >= 0, f"未找到起点：{start}"
    j = text.find(end, i + len(start))
    assert j > i, f"未找到终点：{end}"
    return text[i:j]


class SettingsTogglesTest(unittest.TestCase):
    def test_switches_present_with_i18n(self):
        html = read(INDEX)
        self.assertIn('id="set-extract-images"', html)
        self.assertIn('id="set-history-thumbs"', html)
        self.assertIn('data-i18n-aria="set.extractImages"', html)
        self.assertIn('data-i18n-aria="set.historyThumbs"', html)
        self.assertIn('data-i18n="set.extractImages"', html)
        self.assertIn('data-i18n="set.historyThumbs"', html)
        seg = chunk(html, 'id="ocr-params-card"', "<!-- Python 解释器")
        self.assertIn('id="set-extract-images"', seg, "开关应放在识别参数卡里")
        self.assertIn('id="set-history-thumbs"', seg)

    def test_fill_and_push(self):
        app = read(APP_JS)
        body = chunk(app, "function fillSettings", "let saveTimer")
        self.assertIn('setBoolSetting(s, "extractImages", "#set-extract-images")', body)
        self.assertIn('setBoolSetting(s, "historyThumbs", "#set-history-thumbs")', body)
        self.assertIn('pushSettings({ extractImages: $("#set-extract-images").checked })', app)
        self.assertIn('pushSettings({ historyThumbs: $("#set-history-thumbs").checked })', app)

    def test_history_thumbs_refreshes_list(self):
        app = read(APP_JS)
        body = chunk(app, '$("#set-history-thumbs").addEventListener', "/* E19：输出目录")
        self.assertIn("refreshHistory()", body, "关掉缩略图后列表应立即刷新")

    def test_locale_keys_exist(self):
        for k in ("set.extractImages", "set.extractImagesDesc", "set.historyThumbs",
                  "set.historyThumbsDesc", "result.imagesCount"):
            self.assertIn(k, ZH, k)
            self.assertIn(k, EN, k)
        self.assertIn("{n}", ZH["result.imagesCount"])
        self.assertIn("{n}", EN["result.imagesCount"])


class ImagePreviewTest(unittest.TestCase):
    def test_preview_url_only_for_relative_in_web_mode(self):
        app = read(APP_JS)
        body = chunk(app, "const previewImageUrl = src =>", "const inline = s =>")
        self.assertIn('API.mode !== "web"', body)
        self.assertIn("INLINE_SCHEME_RE.test(v)", body)
        self.assertIn('v.startsWith("/")', body)
        self.assertIn('"/api/output-asset?path=" + encodeURIComponent(v)', body)

    def test_inline_image_uses_preview_url(self):
        app = read(APP_JS)
        body = chunk(app, "const inline = s =>", "for (let li = 0;")
        self.assertIn("const url = previewImageUrl(src);", body)
        self.assertIn('src="${url || src}"', body, "非 web 模式/外链保持原地址")
        self.assertIn('replace(/^&(?:lt|#60|#x3c);|&(?:gt|#62|#x3e);$/gi, "")', body,
                      "<dest> 包裹的链接目标：escapeHtml 后尖括号已是实体，要按实体剥掉")

    def test_result_images_chip(self):
        html = read(INDEX)
        self.assertIn('id="result-images"', html)
        app = read(APP_JS)
        body = chunk(app, "function updateResultMeta", "function updateEditedChip")
        self.assertIn('chip.hidden = !n', body)
        self.assertIn('t("result.imagesCount", { n })', body)

    def test_copy_and_save_use_raw_text(self):
        """复制/保存走 state.lastResult 的原文，不含预览路由——链接仍是相对路径。"""
        app = read(APP_JS)
        save = chunk(app, '$("#btn-save").addEventListener("click"',
                     '$("#btn-open-dir").addEventListener')
        self.assertNotIn("previewImageUrl", save)
        self.assertNotIn("/api/output-asset", save)


class HistoryThumbTest(unittest.TestCase):
    def test_thumb_rendered_only_with_flag_in_web_mode(self):
        app = read(APP_JS)
        body = chunk(app, "async function refreshHistory", "async function deleteHistoryItem")
        self.assertIn('it.thumb && API.mode === "web"', body)
        self.assertIn('class="hthumb"', body)
        self.assertIn('src="/api/history-thumb?name=${encodeURIComponent(it.name)}"', body,
                      "历史文件名要 URL 编码")
        self.assertIn('class="history-item${thumb ? " has-thumb" : ""}"', body)

    def test_css_present(self):
        css = read(CSS)
        self.assertIn(".history-item .hthumb", css)
        self.assertIn(".history-item.has-thumb", css)
        self.assertIn("object-fit: cover", css)
        self.assertIn(".md-render img", css)


class AssetVersionTest(unittest.TestCase):
    def test_cache_busters_bumped(self):
        """「仪器台」改版：css / app.js / bridge.js 版本号同步递增，新增 windowControls.js。"""
        html = read(INDEX)
        self.assertIn('css/app.css?v=4"', html)
        self.assertIn('js/app.js?v=6"', html)
        self.assertIn('js/bridge.js?v=6"', html)
        self.assertIn('js/i18n.js?v=4"', html)
        self.assertIn('js/windowControls.js?v=1"', html)


if __name__ == "__main__":
    unittest.main()
