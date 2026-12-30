# v1.10.0 — 界面重设计「仪器台」· 自绘标题栏 · 新程序图标

> 把界面从「冷纸白 + 扫描青的通用 SaaS 模板」换成**一台冷灰石墨的仪器**——与
> [STTMiniTool](https://github.com/Superce1l/STTMiniTool) v2.5.3 起同一套设计系统：
> 结构用墨色，活动用一束冷光，状态用克制的语义色。原生窗口去掉系统标题栏，顶栏导航
> 兼任标题栏。**零新增运行时依赖**，识别链路代码零改动。
> 状态：**已发布（2026-12-30）**——Windows x64 免安装包，见 Release 资产。
> 设计规范与实机截图：[docs/design/DESIGN.md](design/DESIGN.md)。

## 亮点

- **「仪器台」设计系统**（`webview/css/app.css` 重写）：五级底色台阶（bg-0 … bg-4）+ 发丝线
  建立层级，没有阴影 / 渐变 / 彩色光晕；全站唯一的彩色出口是冷光 `--signal`，只给
  「正在发生」的东西——进度条、选中行、运行中的标签点。读数（文件大小 / 耗时 / 字数 /
  版本 / 路径）全部等宽 + `tabular-nums`。控件 4px、面板 8px、标签 2px 圆角。
- **深色为默认主题**，浅色「冷白」/ 跟随系统在设置里可切（三处对齐：css `:root`、
  前端回退值、后端默认值）；已有 `settings.json` 里的 `theme` 照旧生效，无需迁移。
- **顶栏导航（52px）替代 88px 图标侧栏**：`品牌 · 识别 / 模型 / 设置 · 模型状态等宽读数 ·
  窗口按钮`；激活标签 = 墨色文字 + 2px 下划线；识别进行中 / 模型下载加载中，对应标签前
  亮一枚冷光点（在别的页也看得到有事情正在发生）。
- **识别页**：取景框式拖放区（四角括号 + 一页「文字行」装饰，hover / 拖入变冷光；已选
  文件后收成一条，文件以标签行列出、目录来源虚线描边）；参数行像读一行规格；「识别
  指令」默认折叠成一行 disclosure；**批量结果 / 最近识别 = 账本行**（状态标签 + 等宽
  备注 + 悬停出操作，选中行 2px 冷光左规线），不再是卡片堆；告警 / 错误横幅一律左侧
  2px 语义色规线。
- **模型页两栏检查单**：左栏「01 运行环境」自检（6px 状态点 + 等宽详情）；右栏「02 推理
  引擎」**单选卡**（选中 = 墨色描边 + 实心单选，「推荐」冷光标签、「已安装」绿标签、
  不适用整卡半透明）+「03 OCR 模型」状态与下载 / 加载。内容区 < 780px 回落单栏。
- **设置页纯行列表**：`01 通用 / 02 模型与下载 / 03 识别参数 / 04 Python 解释器`，发丝线
  分隔，卡片外壳全部去掉；开关改 30×16 方形。
- **自绘标题栏**：原生窗口去掉 `WS_CAPTION`（`WS_THICKFRAME / SYSMENU / MAXIMIZEBOX /
  MINIMIZEBOX` 原样保留——四边缩放、Alt+Space、Alt+F4、Win + 方向键贴边照常）。顶栏
  空白处拖动移窗（最大化状态下起拖 → 先还原并挪到指针下，与拖系统标题栏手感一致）、
  双击最大化、右侧 `─ □ ✕`；关闭走 `WM_CLOSE`，「有任务在跑」的关窗拦截照常生效。
  窗口以 `hidden` 建出、装饰完再 `show()`，首帧就是自绘标题栏、底色跟主题不闪白。
- **窗口过程四项修正**（`GWL_WNDPROC` 子类）：`WM_GETMINMAXINFO` 把最大化矩形钳到工作区
  （无标题栏窗口否则会盖住任务栏）；`WM_WINDOWPOSCHANGING` 按回系统给的还原矩形
  （WinForms 还原后会多补一刀尺寸，150% 下每还原一次 +2×+36 px）；`WM_NCCALCSIZE` 盖住
  顶部框架（浅色主题下的黑条）；`WM_NCHITTEST` 自判顶边缩放带。关窗前摘掉子类。
- **新程序图标**（`assets/make_icon.py` 纯 Pillow 重写）：石墨圆角底 + 取景框四角 + 三行
  文字，最上一行冷光——与顶栏品牌标记同一几何；EXE / 任务栏 / Alt+Tab / favicon 一套。
- 新路由 `GET`/`POST /api/window`（见 [docs/api.md](api.md) §5）：页面据此判断是不是原生
  窗口（浏览器 / Edge fallback 回 `native=false`，不显示窗口按钮）。

## 行为变化（升级前请知悉）

| 变化 | 说明 |
|---|---|
| **默认外观** | 新装或 `settings.json` 没有 `theme` 时为**深色**；已写过 `theme` 的用户保持原设置（想体验默认深色去设置切） |
| **原生窗口没有系统标题栏** | 标题栏的三件事（拖动 / 双击最大化 / 最小化·最大化·关闭）由顶栏 + `/api/window` 分担；Alt+Space 的系统菜单、Alt+F4、Win + 方向键贴边、四边缩放都是原生行为，照常可用 |
| **字体不随程序内置** | 与 STTMiniTool 不同：本仓不引外链、不打包字体，仍走系统字体栈（Segoe UI / 微软雅黑 / Cascadia Mono → Consolas） |
| **Edge `--app` fallback** | 它的标题栏去不掉：Win11 套 DWM 配色（与 `--bg-0` 同值），Win10 保持系统色（DWM 限制，这正是原生窗口改自绘的原因） |
| **拖放区** | 不再是虚线框 + 弹跳箭头；已选文件时收成一条（仍是拖放目标，可继续追加） |
| **识别指令** | 默认折叠，点标题行展开 |
| **顶栏状态点** | 仍在：点击直达「模型」页；文字仍是本地化状态 |
| 新路由 | `GET /api/window`、`POST /api/window`（仅本机；`action`：`drag-start` / `move` / `minimize` / `toggle-max` / `close`） |
| 设置页 | 分组顺序调整为 通用 → 模型与下载 → 识别参数 → Python 解释器；控件与键名不变 |
| 程序图标 / favicon | 全部换新；EXE FileVersion / ProductVersion = 1.10.0 |

## 修复（改版顺手）

- 引擎组件卡与 Python 探测结果**写死浅色主题色值**（`#b45309` / `#15803d` / `rgba(0,0,0,.03)`），
  深色下对比度不足：改走 `.radio-card` / `.probe-warn` / `.probe-ok`，随主题走。
- 设置页 / 模型页散落的内联布局样式（`style="display:flex…"` / `margin-top` / `width`）
  收敛到 CSS；行内只剩进度条宽度这类必须由 JS 写的值。
- 无头 Edge 逐页核对（深 / 浅 × 1280 / 900 / 760 宽）暴露并修掉四处：`#py-card` 内区段
  标题被 `:first-child` 规则吃掉上边距；已选文件后拖放区仍占满高；5 档「输出格式」分段
  在窄行撑破行（现在允许收缩、按钮自行换行）；模型页在 780px 以下两栏回落单栏。
- 「拖到拖放区以外」的提示文案：虚线框 → 取景框。
- `_set_window_icon` 的尺寸不再写死 16：按 `GetSystemMetrics` 的系统图标尺寸重载
  （高 DPI 下任务栏大图 / Alt+Tab 小图不再被系统放大成糊图）；`WM_SETICON` 改
  `SendMessageTimeout`，窗口线程卡住时最多等 1 秒。
- `_set_titlebar`：暗色属性号 20 不成再试 19（Win10 1809～1909）；Win11 边框色一并套。

## 已知限制

- 自绘标题栏**没有做「拖到屏幕边缘贴边分屏」**（Win + 方向键可用）。
- 无标题栏窗口的系统菜单（Alt+Space）里仍列着「还原 / 移动 / 大小 / 最大化」，这是原生
  行为，照常可用。
- 页面缩放到 200% 时顶栏只剩品牌标记 + 三个标签 + 状态点（品牌中文名隐藏），这是有意的
  窄布局。
- 本次发行包的冒烟**未跑真模型**（构建机未装推理引擎组件）；识别链路、导出、HTTP API
  的代码路径相对 v1.9.0 零改动，由 1145 条回归用例覆盖。

## 验证

- `tests/run_tests.py` → **1145/1145**（1110 → 1145，净增 35：`test_frontend_bench.py`
  仪器台静态契约 19 + `test_window_api.py` 窗口 API / `_maxinfo_fit` / 子类兜底 /
  OpenAPI 契约 16）；既有 `test_frontend_*` 只更新了两处锚点（缓存版本号、`#flavor-progress`
  的截取终点），行为契约零变化。
- `ruff check .` 通过；`tools/check.py` 0 错误；`node --check` 5 个 JS 全过；
  `node tools/frontend_sanitize_check.js` 全过。
- **实机**（源码运行，Win10 1909 10.0.18363，1920×1200 @150%）：`WS_CAPTION` 已清、
  `THICKFRAME / SYSMENU / MAXIMIZEBOX / MINIMIZEBOX` 保留；最大化后窗口矩形
  (−10,−10)–(1930,1150) → 客户区正好 = 工作区 1920×1140，不压任务栏；还原矩形与最大化前
  逐像素一致；拖动 CSS (−100,+50) → 物理 (−150,+75)；最小化 / 还原正确；`✕` → 退出码 0、
  无残留进程、端口释放、`settings.json` 逐字节未改；日志无 WARN / ERROR。
- 无头 Edge 159（mock 模式）CDP 逐页截图：深 / 浅 × 1280 / 900 / 760 宽，无控制台异常、
  无横向溢出（`docs/design/screens/`）。
- **打包版冒烟**：见下方「打包记录」。

## 打包记录

- `tools/build_exe.py --zip`（build_venv，PyInstaller 6.22.3，96 s）：EXE 29.8 MiB、onedir 293.9 MiB /
  3395 文件 → `OCRMiniTool-v1.10.0-windows-x64.zip` 144.0 MiB；EXE 属性 FileVersion / ProductVersion
  = 1.10.0；zip 内无 `settings.json` / `logs/` / `outputs/`；`_internal\webview_assets\` 带
  `windowControls.js`、新 `app.css`、新 `index.html`。
- **打包版冒烟**（产物拷到 `%LOCALAPPDATA%\OCRMiniTool-smoke` 运行，避开受管工作区的 Low 完整性
  标签；Win10 1909 @150%）：启动 `v1.10.0 · frozen=是`，`/api/status` 版本 1.10.0、
  `/api/window` → `native:true`、OpenAPI 含 `/api/window`；窗口 `WS_CAPTION` 已清，最大化后客户区
  = 工作区 1920×1140、还原矩形与启动时一致；页面 `html.native` + 窗口按钮显示、
  `windowControls.js` 已加载、`app.css?v=4` 生效、**全新安装默认深色**；`/api/window close`
  → 进程退出，日志 0 WARN / 0 ERROR。
- 未跑真模型（构建机未装推理引擎组件）。

## 升级提示

- 直接替换程序目录即可；`settings.json` / `models/` / `runtime/` / `outputs/` 不受影响。
- 老用户升级后仍是原来的浅色——这是你的设置在生效；想看新的默认外观，设置 → 外观主题 → 深色。
- 推理引擎组件（cpu / cu128）与本版无关，仍从 `runtime-torch2.8.0` 那个 Release 下载。
