# -*- coding: utf-8 -*-
"""tests/test_frontend_bench.py — 前端「仪器台」设计系统（与 STTMiniTool v2.5.3 同源）静态契约

改版只能靠真机界面验证，CI 里退化为源码契约断言：把设计系统的骨架锚点固定下来，
防止后续重构悄悄退回「暖纸白 + 侧栏 + 卡片」的旧版。断言只依赖代码片段，不写死行号。

覆盖：
  A) 设计令牌：:root 即深色（color-scheme: dark + 五级底色 + 冷光信号），
     浅色由 :root[data-theme="light"] 覆盖；旧 token 名保留为别名（app.js 内联样式仍引用）
  B) 版面：顶栏 rail 取代侧栏；取景框拖放区；模型页两栏；设置页纯行列表（无 .card 外壳）
  C) 自绘标题栏：#rail / #win-controls 三键 / js/windowControls.js；bridge 的
     getWindowInfo / windowAction → /api/window；非原生窗口不挂 html.native
  D) 默认主题改为深色：app.js 回退值、bridge mock、后端 get_settings / persisted_theme
  E) 字体仍走系统本地字体栈（不引外链，见 test_frontend_security）
  F) 文案：win.* / set.group* / set.pyCurrent 双语齐备且被引用
"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
WEB = ROOT / "webview"
INDEX = WEB / "index.html"
CSS = WEB / "css" / "app.css"
APP_JS = WEB / "js" / "app.js"
BRIDGE_JS = WEB / "js" / "bridge.js"
WIN_JS = WEB / "js" / "windowControls.js"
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


class DesignTokensTest(unittest.TestCase):
    """A) 令牌：深色为 :root 默认，浅色覆盖；别名保留。"""

    def test_root_is_dark_and_light_is_opt_in(self):
        css = read(CSS)
        root = chunk(css, ":root {", ":root[data-theme=\"light\"]")
        self.assertIn("color-scheme: dark", root)
        for tok in ("--bg-0", "--bg-1", "--bg-2", "--bg-3", "--bg-4",
                    "--line", "--line-2", "--ink", "--ink-2", "--muted", "--faint",
                    "--signal", "--signal-soft", "--signal-tint",
                    "--live", "--ok", "--warn", "--err", "--r-xs", "--r-sm", "--r-md"):
            self.assertIn(f"{tok}:", root, tok)
        self.assertIn("--bg-1:   #0E0F11", root, "深色应用底 = #0E0F11（与 app_webview._window_bg_color 同值）")
        self.assertIn("--signal: #7DD5F2", root)
        light = chunk(css, ":root[data-theme=\"light\"] {", "/* ── 重置")
        self.assertIn("color-scheme: light", light)
        self.assertIn("--bg-1:   #F3F4F6", light, "浅色「冷白」应用底 = #F3F4F6")
        self.assertIn("--signal: #0B87A6", light)
        # 旧写法（:root 浅色 + [data-theme="dark"] 覆盖）必须消失
        self.assertNotIn(':root[data-theme="dark"]', css)

    def test_legacy_tokens_are_aliases(self):
        css = read(CSS)
        for alias in ("--paper: var(--bg-1)", "--panel: var(--bg-2)", "--accent: var(--signal)",
                      "--accent-soft: var(--signal-soft)", "--accent-tint: var(--signal-tint)",
                      "--warn-fg: var(--warn)", "--line-strong: var(--line-2)"):
            self.assertIn(alias, css, alias)

    def test_flat_language_no_shadows_or_gradients_on_components(self):
        css = read(CSS)
        # 组件层不许出现 box-shadow 光晕（弹层阴影 --shadow-pop 除外）
        self.assertNotIn("box-shadow: 0 4px 12px", css)
        self.assertNotIn("linear-gradient(90deg, var(--accent)", css)
        self.assertNotIn("border-radius: var(--r-pill);\n  padding: 9px 16px", css)
        # 进度条是 2px 冷光实线
        bar = chunk(css, ".bar {", ".bar > i")
        self.assertIn("height: 2px", bar)
        self.assertIn("background: var(--signal)", chunk(css, ".bar > i {", "\n"))
        # 开关是 30×16 方形
        track = chunk(css, ".switch .track {", "}")
        self.assertIn("width: 30px; height: 16px", track)
        # 标签 2px 圆角
        self.assertIn("border-radius: var(--r-xs)", chunk(css, ".chip {", "}"))


class LayoutTest(unittest.TestCase):
    """B) 版面：顶栏 rail / 取景框拖放区 / 两栏模型页 / 纯行列表设置页。"""

    def test_rail_replaces_sidebar(self):
        html = read(INDEX)
        self.assertIn('<header class="rail" id="rail">', html)
        self.assertIn('class="brand"', html)
        self.assertIn('class="nav-item active" data-view="ocr"', html)
        self.assertNotIn('class="sidebar"', html)
        self.assertNotIn("<aside class=\"sidebar\"", html)
        # 旧顶栏大标题（.topbar）被视图标题行取代
        self.assertNotIn("topbar", html)
        self.assertIn('class="view-head"', html)
        self.assertIn('id="view-title"', html)
        css = read(CSS)
        self.assertIn(".rail {", css)
        self.assertIn("--rail-h: 52px", css)
        self.assertIn(".nav-item.active::after", css)       # 2px 墨色下划线
        self.assertIn("height: 2px; background: var(--ink)", css)
        self.assertNotIn(".sidebar {", css)

    def test_viewfinder_drop_zone(self):
        html = read(INDEX)
        dz = chunk(html, '<div class="dz">', "</div>\n\n        <!-- 已选文件列表 -->")
        self.assertIn('class="dz-wave"', dz)
        for c in ("c1", "c2", "c3", "c4"):
            self.assertIn(f'class="dz-c {c}"', dz, c)
        self.assertIn('id="drop"', dz)
        self.assertNotIn('class="ico"', dz, "取景框拖放区不再有弹跳箭头图标")
        css = read(CSS)
        self.assertIn(".dz:has(.drop.hot)", css)
        self.assertIn(".dz-c.c1", css)
        self.assertIn("border-color: var(--signal)", css)    # hover / 拖入时括号变冷光
        # 旧虚线框必须消失
        self.assertNotIn("border: 1.5px dashed", css)
        # 已选文件时拖放区收成一条（仍是拖放目标）
        self.assertIn(".dz.has-files .drop { height: 104px; }", css)
        self.assertIn('$(".dz")?.classList.toggle("has-files", total > 0)', read(APP_JS))

    def test_prompt_is_a_collapsed_disclosure(self):
        html = read(INDEX)
        self.assertIn("<details", html)
        self.assertIn('id="prompt-disc"', html)
        self.assertIn('class="disclose"', html)
        self.assertIn("<summary>", html)
        self.assertNotIn("open>", chunk(html, "<details", ">") + ">")   # 默认折叠
        css = read(CSS)
        self.assertIn(".disclose[open] summary .plus { transform: rotate(45deg); }", css)

    def test_model_page_is_two_column_checklist(self):
        html = read(INDEX)
        self.assertIn('class="model-cols"', html)
        self.assertIn('<aside class="model-side">', html)
        self.assertIn('class="model-main"', html)
        self.assertIn('id="env-panel" class="health-panel"', html)
        self.assertIn('id="flavor-list" class="radio-cards"', html)
        for no in ("01", "02", "03"):
            self.assertIn(f'<span class="no">{no}</span>', html)
        # 旧 .model-card 卡片外壳消失
        self.assertNotIn("model-card", html)
        css = read(CSS)
        self.assertIn(".model-cols { display: grid; grid-template-columns: 300px minmax(0, 1fr)", css)
        self.assertIn(".radio-card.sel .rd::after", css)       # 选中 = 实心单选

    def test_settings_are_pure_row_list(self):
        html = read(INDEX)
        settings = chunk(html, '<section class="view settings"', "</section>\n\n    </div>")
        self.assertNotIn('class="card"', settings, "设置页不再有卡片外壳")
        self.assertGreaterEqual(settings.count('class="settings-group"'), 3)
        self.assertGreaterEqual(settings.count('class="row"'), 18)
        self.assertIn('class="about"', settings)
        for key in ("set.groupGeneral", "set.groupModels", "set.ocrSection", "set.pyTitle"):
            self.assertIn(f'data-i18n="{key}"', settings, key)
        # 内联布局样式收敛到 CSS（进度条宽度等由 JS 写的除外）
        self.assertNotIn("style=\"margin-top:", settings)
        self.assertNotIn("style=\"display:flex", settings)
        self.assertNotIn("style=\"width:", settings)
        css = read(CSS)
        self.assertIn(".settings-group { border-top: 1px solid var(--line); }", css)
        self.assertIn(".settings .row > .input { width: 260px", css)

    def test_radio_cards_rendered_by_js(self):
        app = read(APP_JS)
        body = chunk(app, "function renderFlavorCard", '$("#btn-flavor-download").addEventListener')
        self.assertIn('class="radio-card${active ? " sel" : ""}', body)
        self.assertIn('class="rd"', body)
        self.assertIn('name="flavor"', body)
        self.assertIn('data-flavor="${o.key}"', body)
        # 旧的内联样式卡片必须消失
        self.assertNotIn("border-color:var(--accent)", body)
        self.assertNotIn("rgba(0,0,0,.03)", body)
        self.assertNotIn("#b45309", read(APP_JS), "提示色不再写死浅色主题下的十六进制值")
        self.assertIn("probe-warn", read(APP_JS))
        self.assertIn("probe-ok", read(APP_JS))


class WindowControlsTest(unittest.TestCase):
    """C) 自绘标题栏：页面侧。"""

    def test_markup_and_script(self):
        html = read(INDEX)
        controls = chunk(html, 'id="win-controls"', "</div>\n  </header>")
        self.assertIn("hidden", chunk(html, 'id="win-controls"', ">"))
        for bid in ("win-min", "win-max", "win-close"):
            self.assertIn(f'id="{bid}"', controls)
        for key in ("win.min", "win.max", "win.close"):
            self.assertIn(f'data-i18n-title="{key}"', controls)
        self.assertIn('class="g-restore"', controls)
        self.assertIn('src="js/windowControls.js', html)
        self.assertTrue(WIN_JS.is_file(), "缺少 js/windowControls.js")

    def test_window_controls_js_contract(self):
        js = read(WIN_JS)
        self.assertIn('document.documentElement.classList.add("native")', js)
        self.assertIn("if (!info || !info.native) return false;", js)   # 非原生窗口：不挂 native、不显示按钮
        self.assertIn("API.getWindowInfo()", js)
        self.assertIn('API.windowAction("toggle-max")', js)
        self.assertIn('API.windowAction("minimize")', js)
        self.assertIn('API.windowAction("close")', js)
        self.assertIn('API.windowAction("drag-start"', js)
        self.assertIn('API.windowAction("move"', js)
        self.assertIn("r.restored", js)
        self.assertIn('rail.addEventListener("dblclick"', js)
        self.assertIn("API.ready.then", js)                            # 等传输模式探测完再问窗口
        # 顶栏里的可交互元素不算拖动区
        self.assertIn(".status-dot", js)
        self.assertIn("[role='button']", js)

    def test_bridge_exposes_window_api(self):
        bridge = read(BRIDGE_JS)
        body = chunk(bridge, "async getWindowInfo()", "async setEnvFlavor(")
        self.assertIn('apiGet("/api/window")', body)
        self.assertIn("async windowAction(action, extra)", body)
        self.assertIn('apiPost("/api/window", Object.assign({ action }, extra || {}))', body)
        self.assertIn("return { native: false, maximized: false };", body)   # mock：非原生
        self.assertIn('return { ok: false, native: false };', body)

    def test_css_only_shows_controls_in_native_window(self):
        css = read(CSS)
        self.assertIn(".win-controls { display: none; }", css)
        self.assertIn("html.native .win-controls {", css)
        self.assertIn(".win-controls.maximized .win-max .g-restore { display: block; }", css)
        self.assertIn(".win-btn.win-close:hover, .win-btn.win-close:active { background: #c42b1c", css)
        self.assertIn(".rail { user-select: none; }", css)


class DarkDefaultTest(unittest.TestCase):
    """D) 默认主题改为深色：前端回退值、mock、后端三处对齐。"""

    def test_frontend_fallbacks_are_dark(self):
        app = read(APP_JS)
        self.assertIn('applyTheme(s.theme || "dark")', app)
        self.assertIn('(state.settings?.theme || "dark") === "system"', app)
        self.assertIn('b.dataset.v === (s.theme || "dark")', app)
        self.assertNotIn('|| "light"', app)
        bridge = read(BRIDGE_JS)
        self.assertIn('theme: "dark", scale: 100', bridge)
        self.assertNotIn('theme: "light"', bridge)
        html = read(INDEX)
        seg = chunk(html, 'id="set-theme"', "</div>")
        self.assertIn('<button class="on" data-v="dark"', seg, "深色档默认选中且排在首位")
        self.assertLess(seg.find('data-v="dark"'), seg.find('data-v="light"'))

    def test_backend_defaults_are_dark(self):
        import webview_backend as wb
        self.assertEqual(wb.DEFAULT_SETTINGS["theme"], "dark")
        self.assertEqual(wb.WebBackend.persisted_theme.__doc__ is not None, True)
        src = (ROOT / "webview_backend.py").read_text(encoding="utf-8")
        self.assertIn('"theme": cur.get("theme", "dark")', src)
        self.assertIn('.get("theme", "dark") or "dark"', src)
        self.assertIn("self._win_ctrl = None", src)
        self.assertIn("def set_window_controller(self, ctrl):", src)
        self.assertIn("def window_info(self) -> dict:", src)
        self.assertIn("def window_action(self, body: dict) -> dict:", src)


class ActivityBadgeTest(unittest.TestCase):
    """顶栏标签的活动提示点（识别 / 下载加载进行中）。"""

    def test_nav_busy_toggled_from_js(self):
        app = read(APP_JS)
        self.assertIn("function setNavBusy(view, on)", app)
        self.assertIn('setNavBusy("model", st.modelState === "downloading" || st.modelState === "loading")', app)
        self.assertIn('setNavBusy("ocr", state.running)', app)
        css = read(CSS)
        self.assertIn(".nav-item.busy .lbl::before", css)
        self.assertIn("background: var(--signal); margin-right: 7px", css)


class BenchLocaleKeysTest(unittest.TestCase):
    """F) 新文案双语齐备且被引用。"""

    NEW_KEYS = ("win.min", "win.max", "win.restore", "win.close",
                "set.groupGeneral", "set.groupModels", "set.pyCurrent")

    def test_keys_present_in_both_locales(self):
        for key in self.NEW_KEYS:
            self.assertIn(key, ZH, f"zh.json 缺少 {key}")
            self.assertIn(key, EN, f"en.json 缺少 {key}")

    def test_keys_referenced(self):
        html, js = read(INDEX), read(WIN_JS)
        for key in ("win.min", "win.max", "win.close", "set.groupGeneral", "set.groupModels",
                    "set.pyCurrent"):
            self.assertIn(key, html, key)
        self.assertIn('"win.restore"', js)
        # 拖放区不再是虚线框：提示文案同步
        self.assertIn("取景框", ZH["msg.dropOutside"])
        self.assertIn("framed area", EN["msg.dropOutside"])


class LocalFontStackKeptTest(unittest.TestCase):
    """E) 字体仍是系统本地字体栈（与 STT 的内置字体方案不同：本仓不引外链、不打包字体）。"""

    def test_system_font_stack(self):
        css = read(CSS)
        self.assertIn('"Segoe UI"', css)
        self.assertIn('"Microsoft YaHei UI"', css)
        self.assertIn('"Cascadia Mono"', css)
        self.assertIn("zoom: var(--ui-zoom", css)       # 界面缩放机制不变


if __name__ == "__main__":
    unittest.main()
