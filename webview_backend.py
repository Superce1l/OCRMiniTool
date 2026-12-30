"""webview_backend.py — OCRMiniTool 的 WebView 后端逻辑

持有：SettingsStore（settings.json 单点读写）、OcrEngine（Unlimited-OCR-2）、
下载/加载/识别三类后台任务（同一时刻各至多一个，互斥保护）。所有进度经
on_event 回调（webview_server 转成 SSE）推给前端：
  {"event": "dl-progress",  "payload": {"pct", "status"}}
  {"event": "load-progress","payload": {"pct", "status"}}
  {"event": "progress",     "payload": {"pct", "status"}}      # 识别
  {"event": "status",       "payload": {...}}                  # 状态变化广播

模型状态机（modelState）：
  absent → downloading → downloaded → loading → ready（error 可从多处进入）
"""
from __future__ import annotations

import base64
import json
import inspect
import locale
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path, PureWindowsPath

from applog import (log_download, log_error, log_info, log_model, log_ocr,
                    log_warn)
from downloader import (CancelledError, _TORCH_VERSION, download_model,
                        installed_torch_info, quick_check, quick_check_torch,
                        set_mirror)
from i18n import available_languages, set_lang, tr
from ocr_engine import EngineError, OcrEngine
from page_range import is_valid_spec as _is_valid_page_spec
from page_range import parse_pages as _parse_page_spec
from settings_store import SettingsStore
from version import APP_VERSION

# ── 路径（PyInstaller 冻结时在 EXE 旁）────────────────────────────
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).parent
else:
    BASE_DIR = Path(__file__).parent

SETTINGS_FILE = BASE_DIR / "settings.json"
MODEL_SUBDIR = "models/Unlimited-OCR-2"
OUTPUT_DIR = BASE_DIR / "outputs"
OUTPUT_DIR.mkdir(exist_ok=True)

DEFAULT_SETTINGS = {
    "modelDir": "",        # 空 = 程序目录下 models/Unlimited-OCR-2
    "mirror": "",          # HuggingFace 镜像，如 hf-mirror.com
    "devicePref": "auto",  # auto | cuda | cpu
    "torchFlavor": "",     # 推理引擎组件：""=auto(按硬件推荐) | cpu | cu128
    "outFormat": "md",     # 识别结果保存格式：md | txt | json
    "theme": "dark",       # 外观：dark（默认，「仪器台」主视觉）| light | system
    "scale": 100,
    "lang": "zh",          # 界面语言，默认中文（en | zh；i18n.py / i18n.js）
    "pythonPath": "",      # 自定义 Python 解释器（源码运行时）；空 = 启动器选择的 venv
    # ── 识别限幅 / 版面参数（P0 契约）──────────────────────────
    "maxPageTokens": 4096,   # 单页输出 token 上限；0 = 不限；合法 0 或 [256, 65536]
    "maxMergedPages": 20,    # 合并请求的页数上限；0 = 不限；合法 0 或 [1, 200]
    "cropMode": "auto",      # auto | gundam | base
    "dropHeaders": False,    # 是否丢弃页眉页脚块
    # ── E7 / E12 / E14：页范围与后处理开关 ──────────────────────
    "pdfPageRange": "",      # 仅 PDF：如 "1-3,5,10-"；空 = 全部页
    "joinLines": False,      # 后处理：把硬换行拆开的同段文本接回去
    "cjkSpacing": False,     # 后处理：中英文/数字之间补空格
    # ── E19：可配置输出目录（空 = 程序目录下 outputs，即模块级 OUTPUT_DIR）
    "outputDir": "",
    # ── E15：图片区域提取（仅 Markdown 输出生效；裁出的图写 <stem>_assets/）
    "extractImages": False,
    # ── E20：历史列表缩略图（源图首页缩略图写 outputs/.thumbs/，可关）
    "historyThumbs": True,
}

# 目录扫描 / 路径直读共用：允许的扩展名（与 ocr_engine 的图片扩展 + pdf 对齐）
SCAN_EXTS = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".webp",
                       ".tif", ".tiff", ".pdf"})
MAX_SCAN_FILES = 10_000      # /api/scan-dir 的硬上限（防止一次列爆内存）
MAX_SCAN_DEPTH = 64          # 目录深度硬上限
MAX_RECOGNIZE_PATHS = 200    # 一次识别允许的路径数上限（与上传链路同量级）

_CROP_MODES = ("auto", "gundam", "base")
_OUT_FORMATS = ("md", "txt", "json", "docx", "xlsx")   # 落盘格式（E2/E9/E10）
_OFFICE_FORMATS = ("docx", "xlsx")                    # 由 office_export 生成的两种
_ENGINE_GROUP_KWARGS = ("max_page_tokens", "max_merged_pages", "drop_headers",
                        "page_range", "join_lines", "cjk_spacing", "image_sink")
# E15：预览路由 / 提取产物允许的图片后缀（只认这几类，别的后缀一律 404）
_ASSET_IMAGE_MIME = {".png": "image/png", ".jpg": "image/jpeg",
                     ".jpeg": "image/jpeg", ".webp": "image/webp",
                     ".gif": "image/gif", ".bmp": "image/bmp"}
MAX_ASSET_BYTES = 32 * 1024 * 1024     # 单张预览图上限（防把大文件整个读进内存）
# E20：缩略图最长边（像素）；JPEG 给不透明图、PNG 给带 alpha 的图
THUMB_SIZE = (160, 160)
THUMB_DIRNAME = ".thumbs"
# E18：异步任务只保留最近 MAX_JOBS 个已结束的（结果含全文+blocks，必须有界）
MAX_JOBS = 16
_ASSETS_SUFFIX = "_assets"
_UNSAFE_LINK_CHARS_RE = re.compile(r"[^\w.\-]+", re.UNICODE)


def asset_dir_name(stem: str) -> str:
    """E15：`<stem>_assets`——把空格/括号/引号等对 Markdown 链接不友好的字符
    换成下划线（`报告 (1)` → `报告_1_assets`），限制长度，空值回退 result。
    纯函数：引擎的 sink、历史删除、测试都用它算同一个目录名。

    注意映射是**有损**的（`scan (1)` 与 `scan_1` 同名），所以：
      • 预留主文件名时（reserve_asset_stem）要同时避开已存在的资源目录；
      • AssetSink 绝不覆盖已存在的图片；
      • 删除历史的连带清理要确认没有别的结果还在用同一个目录。
    """
    safe = _UNSAFE_LINK_CHARS_RE.sub("_", str(stem or "")).strip("._")
    safe = re.sub(r"_{2,}", "_", safe) or "result"
    return f"{safe[:64]}{_ASSETS_SUFFIX}"


def reserve_asset_stem(out_dir: Path, name: str, ext: str,
                       limit: int = 1000) -> str:
    """E15：为「将要落盘的 `<name>.<ext>`」预留一个不冲突的主文件名。

    与 `_save_output` 的同名递增规则一致（`name` → `name (1)` → …），但**同时**
    避开已存在的 `<stem>_assets/` 目录：资源目录名是有损映射，`scan (1)` 与
    `scan_1` 都映射到 `scan_1_assets`，如果只看 .md 是否存在，第二次识别就会把
    图片写进第一次结果的目录里（评审发现的跨结果覆盖）。纯函数，GUI 与 CLI 共用。
    """
    out_dir = Path(out_dir)
    stem, i = name, 1
    while ((out_dir / f"{stem}.{ext}").exists()
           or (out_dir / asset_dir_name(stem)).exists()):
        stem = f"{name} ({i})"
        i += 1
        if i > limit:                      # 防御：同名上万份时别死循环
            stem = f"{name} ({limit})"
            break
    return stem


class AssetSink:
    """E15：引擎 `image_sink` 的落盘实现。

    引擎每裁出一张图就调一次：写 `<输出目录>/<stem>_assets/page{p}_img{k}.png`
    （先 .tmp 再 os.replace，原子），返回写进 Markdown 的相对链接
    `<stem>_assets/page{p}_img{k}.png`——相对输出目录，任何 Markdown 阅读器都能
    直接打开。识别失败/取消/最终不是 md 落盘时 `rollback()` 只删**本次**写的
    文件（目录是本次新建的才顺手删空目录），不碰用户已有的同名资源。

    **绝不覆盖**：目标文件已存在（目录是以前留下的）时返回 None，引擎会保留
    该处的占位符——宁可少一张图，也不改写另一份结果的图片。
    """

    def __init__(self, out_dir: Path, stem: str):
        self.out_dir = Path(out_dir)
        self.stem = str(stem)
        self.dir = self.out_dir / asset_dir_name(self.stem)
        self.rel = self.dir.name
        self.written: list[Path] = []
        self._created_dir = False

    def __call__(self, page_no, idx, image, bbox):
        name = f"page{int(page_no)}_img{int(idx)}.png"
        target = self.dir / name
        if target.exists():
            return None                      # 不是本次创建的文件：不覆盖
        if not self.dir.exists():
            self.dir.mkdir(parents=True)
            self._created_dir = True
        tmp = target.with_name(target.name + ".tmp")
        try:
            image.save(tmp, "PNG")
            os.replace(tmp, target)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        self.written.append(target)
        return f"{self.rel}/{name}"

    def rollback(self) -> int:
        """删掉本次写的图片；返回删掉的文件数。永不抛。"""
        n = 0
        for p in self.written:
            try:
                p.unlink(missing_ok=True)
                n += 1
            except OSError:
                pass
        self.written.clear()
        if self._created_dir:
            try:
                self.dir.rmdir()              # 非空（用户已有文件）会抛，忽略
            except OSError:
                pass
            self._created_dir = False
        return n


def _office_export():
    """懒加载 office_export（E9/E10 的 docx/xlsx 生成器）。

    该模块由另一路同事并行实现，签名固定：docx_bytes/xlsx_bytes（无表格 →
    ValueError("no tables")）。缺模块时抛 ImportError，调用方按「降级写 md」
    处理——识别本身绝不能因为导出器缺失而失败。
    """
    import office_export
    return office_export

# ── A9：识别请求护栏（页数 / 单文件体积）──────────────────────────
# 100+ 页 PDF 一次请求会同时驻留 GB 级 PIL 与临时 PNG（A8 未做），最坏生成
# 时长也不可控。这里在**置忙之前**硬拦，错误信息直接告诉用户怎么拆。
# 合并模式：一次请求会把所有文件当同一文档处理 → 按**总页数**限；
# 批量模式：逐文件独立推理，内存只与单文件相关 → 按**单文件页数**限，
#           否则目录扫描上限 200 个文件会被 150 页误伤。
MAX_RECOGNIZE_PAGES = 150        # 合并=总页数上限；批量=单文件页数上限
MAX_RECOGNIZE_FILE_MB = 512      # 单文件体积上限（MB）


class RecognizeLimitError(EngineError):
    """识别请求超过护栏上限：HTTP 400，不进入引擎、不置忙。"""

    status = 400


class BusyError(EngineError):
    """已有任务在跑（下载/加载/组件安装/识别）：HTTP 409。

    前端按 409 走「稍后再试」的轻提示，服务端只记 INFO——这是正常的并发
    语义，不是故障（旧实现返回 200 + {"ok": false}，前端只能靠文案猜）。
    """

    status = 409


def _pdf_page_count(path: Path) -> int:
    """PDF 页数；缺 pymupdf / 文件损坏等任何异常返回 0（未知 → 不拦）。"""
    try:
        import fitz   # pymupdf（可选依赖）
        doc = fitz.open(str(path))
        try:
            return int(doc.page_count)
        finally:
            doc.close()
    except Exception:
        return 0


def _selected_page_count(path: Path, page_range: str = "") -> int:
    """护栏用的「本次实际要识别的页数」。

    • 非 PDF → 1
    • PDF 无页范围 → 实际页数（0 = 未知，不计入）
    • PDF 有页范围 → `parse_pages(spec, total)` 的长度（夹取/去重后）。
      规格非法时**跳过页范围**（按实际页数计），把 err.badPageRange 留给引擎报，
      避免同一个非法输入在护栏层先变成一条误导性的「页数超限」。
    """
    if path.suffix.lower() != ".pdf":
        return 1
    pages = _pdf_page_count(path)
    spec = str(page_range or "").strip()
    if not spec or pages <= 0:
        return pages
    try:
        return len(_parse_page_spec(spec, pages))
    except ValueError:
        return pages


def _check_recognize_limits(paths, *, batch: bool = False,
                            page_range: str = "") -> None:
    """A9 护栏：单文件体积超限或页数超限 → RecognizeLimitError。

    必须在 `self.recognizing = True` **之前** 调用——这里抛错时还没置忙，
    不会把后端永久卡在 busy。stat 失败（不存在/无权限）跳过，交给引擎报
    更具体的原因（err.noPymupdf / 读图失败）。

    batch=False（合并解析）：累计所有文件页数（PDF 按实际页数、图片=1），
    超出 MAX_RECOGNIZE_PAGES 即拦。
    batch=True（批量识别）：只看单个文件是否超页数；总量不受页数上限约束
    （文件数上限由 MAX_RECOGNIZE_PATHS 管）。
    page_range（E7 联动）：PDF 设了页范围时按**选中页数**计——否则「500 页
    PDF 只选 5 页」会被 150 页上限误拦。规格非法时跳过页范围（按实际页数），
    由引擎报 err.badPageRange。
    """
    total_pages = 0
    for p in paths:
        p = Path(p)
        try:
            size = p.stat().st_size
        except OSError:
            continue
        mb = size / (1024 * 1024)
        if mb > MAX_RECOGNIZE_FILE_MB:
            raise RecognizeLimitError(
                tr("err.fileTooLarge", name=p.name, mb=f"{mb:.1f}",
                   limit=MAX_RECOGNIZE_FILE_MB))
        pages = _selected_page_count(p, page_range)
        if batch:
            # 单文件超页数：批量也不会把它拆开，整份仍会落到一次引擎调用
            if pages > MAX_RECOGNIZE_PAGES:
                raise RecognizeLimitError(
                    tr("err.tooManyPages", pages=pages,
                       limit=MAX_RECOGNIZE_PAGES))
        else:
            total_pages += pages            # 0 = 未知，不计入（引擎会报错）
    if not batch and total_pages > MAX_RECOGNIZE_PAGES:
        raise RecognizeLimitError(
            tr("err.tooManyPages", pages=total_pages,
               limit=MAX_RECOGNIZE_PAGES))


def _as_int(value) -> int | None:
    """宽松取整：int 原样，纯数字字符串转换，其余（含 bool）返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        if re.fullmatch(r"[+-]?\d+", s or ""):
            try:
                return int(s, 10)
            except ValueError:
                return None
    return None


def _as_bool(value) -> bool | None:
    """宽松取 bool：bool 原样，0/1 映射，其余返回 None。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _bad_value(key: str, value) -> dict:
    """`err.badValue` 错误响应。

    注意：i18n.tr(key, **params) 的第一个形参就叫 key，不能写
    `tr("err.badValue", key=...)`（TypeError: multiple values）。这里取模板后
    自行替换占位符，语义一致且不会因为占位符缺失抛异常。
    """
    msg = tr("err.badValue")
    return {"ok": False,
            "error": msg.replace("{key}", str(key)).replace("{value}",
                                                            str(value))}


def _is_link_like(path) -> bool:
    """是否符号链接或目录联接（junction）。

    只判 `is_symlink()` 不够：Windows 的目录联接（mklink /J、PowerShell
    -ItemType Junction）不是 symlink，`DirEntry.is_dir(follow_symlinks=False)`
    对它是 True——扫描会顺着它走出去。Python 3.12+ 有 os.path.isjunction。
    """
    try:
        if os.path.islink(path):
            return True
        isjunction = getattr(os.path, "isjunction", None)
        if isjunction is not None:
            return bool(isjunction(path))
    except OSError:
        return True
    return False


def normalize_settings_patch(patch: dict) -> tuple[dict, dict | None]:
    """校验并归一化四个识别参数键。

    返回 (归一后的 patch, 错误响应)。**错误时调用方不得写盘**（一个键都不写，
    避免"一半合法一半非法"的补丁落成半套设置）。整型接受数字字符串。
    """
    out = dict(patch or {})
    if "maxPageTokens" in out:
        v = _as_int(out["maxPageTokens"])
        if v is None or not (v == 0 or 256 <= v <= 65536):
            return {}, _bad_value("maxPageTokens", out["maxPageTokens"])
        out["maxPageTokens"] = v
    if "maxMergedPages" in out:
        v = _as_int(out["maxMergedPages"])
        if v is None or not (v == 0 or 1 <= v <= 200):
            return {}, _bad_value("maxMergedPages", out["maxMergedPages"])
        out["maxMergedPages"] = v
    if "cropMode" in out:
        v = str(out["cropMode"] if out["cropMode"] is not None else "").strip().lower()
        if v not in _CROP_MODES:
            return {}, _bad_value("cropMode", out["cropMode"])
        out["cropMode"] = v
    if "outFormat" in out:
        v = str(out["outFormat"] if out["outFormat"] is not None
                else "").strip().lower()
        if v not in _OUT_FORMATS:
            return {}, _bad_value("outFormat", out["outFormat"])
        out["outFormat"] = v
    if "dropHeaders" in out:
        v = _as_bool(out["dropHeaders"])
        if v is None:
            return {}, _bad_value("dropHeaders", out["dropHeaders"])
        out["dropHeaders"] = v
    if "pdfPageRange" in out:
        v = str(out["pdfPageRange"] if out["pdfPageRange"] is not None
                else "").strip()
        if v and not _is_valid_page_spec(v):
            return {}, _bad_value("pdfPageRange", out["pdfPageRange"])
        out["pdfPageRange"] = v
    for key in ("joinLines", "cjkSpacing", "extractImages", "historyThumbs"):
        if key in out:
            v = _as_bool(out[key])
            if v is None:
                return {}, _bad_value(key, out[key])
            out[key] = v
    if "outputDir" in out:
        raw = out["outputDir"]
        v = str(raw if raw is not None else "").strip()
        if v:
            # 环境变量/家目录展开后必须是绝对路径；归一成 abspath 再存盘
            expanded = os.path.expandvars(os.path.expanduser(v))
            if not os.path.isabs(expanded):
                return {}, _bad_value("outputDir", raw)
            v = os.path.abspath(expanded)
        out["outputDir"] = v
    return out, None


def normalize_recognize_paths(raw_paths) -> tuple[list[Path], dict | None]:
    """校验「按路径直读」的输入（与 /api/scan-dir 同一套边界）。

    只接受存在的绝对文件、扩展名白名单内、数量不超限、且自身不是符号链接
    （符号链接/目录联接一律不跟随）。返回 (路径列表, 错误响应)。
    """
    if not isinstance(raw_paths, (list, tuple)) or not raw_paths:
        return [], _bad_value("paths", str(raw_paths)[:80])
    if len(raw_paths) > MAX_RECOGNIZE_PATHS:
        return [], _bad_value("paths",
                              f"{len(raw_paths)} > {MAX_RECOGNIZE_PATHS}")
    out: list[Path] = []
    for raw in raw_paths:
        text = str(raw or "").strip()
        p = Path(os.path.expandvars(text)).expanduser()
        try:
            if (not text or not p.is_absolute() or _is_link_like(p)
                    or not p.is_file()
                    or p.suffix.lower() not in SCAN_EXTS):
                return [], {"ok": False,
                            "error": tr("err.badPath", path=text)}
        except OSError:
            return [], {"ok": False, "error": tr("err.badPath", path=text)}
        out.append(p)
    return out, None

# 首个启动进程（run.bat 选定的 venv python）写入环境变量；「恢复默认解释器」
# 重启时回退到它——因为彼时本进程可能已重挂到自定义解释器，sys.executable
# 不再是默认环境。
BASE_PYTHON_ENV = "OCRMT_BASE_PYTHON"


def decode_child_text(raw: bytes) -> str:
    """子进程输出解码：先 UTF-8，失败按系统 ANSI 代码页（zh-CN 上是 GBK）。

    目标解释器/程序按自己的 locale 输出 stderr；一律按 UTF-8 解会把
    "信息: 系统找不到指定的文件" 变成乱码塞进界面（实测 where.exe 探测）。
    只有全部编码都失败才用 replace 保底，保证永不抛。
    """
    if not raw:
        return ""
    for enc in ("utf-8", locale.getpreferredencoding(False), "mbcs"):
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError, ValueError):
            continue
    return raw.decode("utf-8", errors="replace")


def _import_fitz():
    """取 PyMuPDF 模块（新名 `pymupdf` 优先，老名 `fitz` 兼容）。

    缺失时抛 ImportError（调用方转成 err.noPymupdf 文案）。新名优先是为了
    避开 `import fitz` 在 PyMuPDF>=1.24 上的 FutureWarning。
    """
    try:
        import pymupdf  # type: ignore
        return pymupdf
    except ImportError:
        pass
    import fitz  # type: ignore  # 旧版本只有这个名字
    return fitz


def _clean_pdf_text(text) -> str:
    """块文本 → 单行纯文本（去 Markdown/HTML 标记、压缩空白）。

    复用后端的 _md_to_plain（与 GUI 的 txt 导出同一套规则）；任何异常退化为
    最小正则清洗，绝不让一个坏块把整份导出搞挂。
    """
    raw = str(text or "")
    try:
        plain = WebBackend._md_to_plain(raw)
    except Exception:
        plain = re.sub(r"<[^>\n]{1,120}>", "", raw)
    return re.sub(r"\s+", " ", plain).strip()


def _clampf(value: float, lo: float, hi: float) -> float:
    return lo if value < lo else (hi if value > hi else value)


def build_searchable_pdf(src_pdf, blocks, out_path, *, dpi: float = 200,
                         page_range: str = "") -> Path:
    """在原始 PDF 上叠加**不可见文本层**，生成可搜索/可复制的 PDF（E8）。

    src_pdf: 原 PDF 路径（页序/页面内容原样保留，只加文本层）。
    blocks:  E2 页信封 `[{page, blocks:[{bbox, text, ...}]}]`；page 是**本次
             识别的相对页序**（1 起），bbox 是模型输入图像的像素坐标。
    out_path: 输出路径；先写 `<out>.tmp.pdf` 再 os.replace（原子）。
    dpi:     blocks 的 bbox 对应的光栅化 dpi（引擎 pdf_to_images 默认 200）；
             像素 → pt 用 ×72/dpi。
    page_range: 识别时用的 PDF 页范围（相对页 → 原页的映射）；空 = 不筛选。

    返回实际写入的 out_path。fitz 缺失抛 ImportError；blocks 为空/无可用文本
    抛 ValueError（不产出空文件）。渲染方式：`insert_textbox(render_mode=3)`；
    放不下（返回负值）退回 `insert_text` 于块左上角——两者都不可见，只进
    文本层，中文用内置 CJK 字体 `china-s`（无需外挂字体）。
    """
    fitz = _import_fitz()
    src = Path(src_pdf)
    out = Path(out_path)
    # 安全闸：绝不覆盖源 PDF（导出目录=源目录且同名时会撞上；上层通常用
    # 「同名递增」避开，但构建器自己也必须挡住，否则原扫描件就被毁掉）
    try:
        same = os.path.normcase(os.path.abspath(str(src))) == \
            os.path.normcase(os.path.abspath(str(out)))
    except (OSError, ValueError):
        same = False
    if same:
        raise ValueError("输出路径不能与源 PDF 相同")
    try:
        dpi_v = float(dpi)
    except (TypeError, ValueError):
        dpi_v = 200.0
    if dpi_v <= 0:
        dpi_v = 200.0

    # 页信封 → {相对页号: [块, ...]}；缺 page 时按出现顺序兜底
    by_page: dict[int, list] = {}
    for idx, env in enumerate(blocks or [], 1):
        if not isinstance(env, dict):
            continue
        try:
            page_no = int(env.get("page") or idx)
        except (TypeError, ValueError):
            page_no = idx
        chunk = env.get("blocks")
        if isinstance(chunk, list) and chunk:
            by_page.setdefault(page_no, []).extend(
                b for b in chunk if isinstance(b, dict))

    # 先判「有没有值得写的东西」：空 blocks / 只有无坐标块 → 拒绝（不产出
    # 看着成功却没有文本层的空文件）；页越界只在写入阶段跳过，不算失败。
    candidates = 0
    for chunk in by_page.values():
        for blk in chunk:
            bbox = blk.get("bbox")
            if (isinstance(bbox, (list, tuple)) and len(bbox) == 4
                    and _clean_pdf_text(blk.get("text"))):
                candidates += 1
    if candidates == 0:
        raise ValueError("blocks 里没有可写入的文本/bbox")

    doc = fitz.open(str(src))
    written = 0
    try:
        total = int(getattr(doc, "page_count", 0) or 0)
        spec = str(page_range or "").strip()
        if spec:
            try:
                selected = _parse_page_spec(spec, total)
            except ValueError as e:
                raise ValueError(f"bad page range: {spec!r}") from e
        else:
            selected = list(range(1, total + 1))

        for rel_page, page_blocks in by_page.items():
            if spec:
                if rel_page < 1 or rel_page > len(selected):
                    continue                       # 相对页越界 → 跳过
                page_index = selected[rel_page - 1] - 1
            else:
                page_index = rel_page - 1
            if page_index < 0 or page_index >= total:
                continue
            page = doc[page_index]
            rect = page.rect
            for blk in page_blocks:
                text = _clean_pdf_text(blk.get("text"))
                bbox = blk.get("bbox")
                if not text or not isinstance(bbox, (list, tuple)) \
                        or len(bbox) != 4:
                    continue
                try:
                    x0, y0, x1, y1 = (float(v) for v in bbox)
                except (TypeError, ValueError):
                    continue
                scale = 72.0 / dpi_v
                x0 = _clampf(x0 * scale, rect.x0, rect.x1)
                y0 = _clampf(y0 * scale, rect.y0, rect.y1)
                x1 = _clampf(x1 * scale, rect.x0, rect.x1)
                y1 = _clampf(y1 * scale, rect.y0, rect.y1)
                if x1 - x0 < 1.0 or y1 - y0 < 1.0:
                    continue
                target = fitz.Rect(x0, y0, x1, y1)
                fontsize = _clampf((y1 - y0) * 0.8, 4.0, 12.0)
                rc = page.insert_textbox(
                    target, text, fontsize=fontsize, fontname="china-s",
                    render_mode=3, align=0)
                if rc < 0:
                    # 放不下（字号/行距超框）：退到左上角单行，仍然不可见
                    page.insert_text((x0, min(y1, y0 + fontsize)), text,
                                     fontsize=fontsize, fontname="china-s",
                                     render_mode=3)
                written += 1
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".tmp.pdf")
        try:
            doc.save(str(tmp), garbage=3, deflate=True)
            os.replace(tmp, out)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    finally:
        doc.close()
    return out


def reexec_if_custom_python():
    """settings.json 配了 pythonPath 且 ≠ 当前解释器 → 重挂过去（源码运行）。

    在任何重依赖 import 之前调用：本进程只负责拉起新进程后即刻退出。
    新进程以 CREATE_BREAKAWAY_FROM_JOB 脱离 KILL_ON_JOB_CLOSE 的 Job（否则
    本进程退出 = Job 关闭 = 新进程连带被杀）。目标解释器若缺依赖起不来，
    控制台会显示其报错；把 settings.json 的 pythonPath 清空即可还原。
    """
    if getattr(sys, "frozen", False):
        return
    os.environ.setdefault(BASE_PYTHON_ENV, sys.executable)
    try:
        data = json.loads(
            (BASE_DIR / "settings.json").read_text(encoding="utf-8"))
        target = str(data.get("pythonPath") or "").strip()
    except Exception:
        return
    if not target:
        return
    cur = Path(sys.executable).resolve()
    tgt = Path(os.path.expandvars(target)).expanduser().resolve()
    if sys.platform == "win32":
        same = cur.as_posix().lower() == tgt.as_posix().lower()
    else:
        same = cur == tgt
    if same or not tgt.is_file():
        return
    print(f"[OCR MiniTool] 按设置切换解释器：{sys.executable} → {target}")
    # BREAKAWAY：脱离 KILL_ON_JOB_CLOSE 的 Job（否则本进程退出＝Job 关闭＝
    # 新进程连带被杀）；不带 CREATE_NO_WINDOW，让新进程的控制台报错可见。
    flags = subprocess.CREATE_BREAKAWAY_FROM_JOB if sys.platform == "win32" else 0
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    try:
        subprocess.Popen([target] + [str(a) for a in sys.argv],
                         creationflags=flags, close_fds=False)
        os._exit(0)
    except OSError as e:
        print(f"[OCR MiniTool] 解释器切换失败（{e}），继续用当前解释器启动。")


class WebBackend:
    """WebView 后端：状态、设置、模型下载/加载、OCR 识别。"""

    def __init__(self, on_event=None):
        self._on_event = on_event or (lambda ev, payload: None)
        self._theme_cb = None
        self._win_ctrl = None            # 自绘标题栏的窗口控制器（None = 不是原生窗口）
        self.settings = SettingsStore(SETTINGS_FILE)
        self.engine = OcrEngine(self._model_dir())

        self._lock = threading.RLock()          # 任务状态互斥
        self.downloading = False
        self.loading = False
        self.recognizing = False
        self.env_downloading = False            # 推理引擎组件下载中
        self._task_label = ""
        self.cancel_event = threading.Event()
        self.env_cancel = threading.Event()
        # 界面语言（后端 SSE 进度/错误文案与原生对话框同语言）
        set_lang(self._settings_raw().get("lang"))
        # 下载/加载期间用户改了设置 → 需要重读 mirror/model dir
        self._apply_mirror_from_settings()
        # 记录加载期快照：状态字段反映真正加载的设备/目录
        self._loaded_device = None
        # probe_python 结果短缓存（「检测→应用」两步复用；60s 失效，
        # 用户中途给目标环境补装包后重新「检测」即可拿到新结果）
        self._probe_cache = ("", 0.0, None)
        # 硬件推荐短缓存：一次 GET /api/env 会在 env_status 与 _torch_flavor
        # 各取一次，缓存 60s 避免重复跑显卡枚举（PowerShell，~0.5s）
        self._rec_cache = (0.0, None)
        # E8：最近一次「可导出可搜索 PDF」的识别上下文
        # {path, dpi, blocks, page_range, name}；不满足条件时置 None（按钮随消失）
        self._last_pdf = None
        # E9/E10：最近一次 merged 结果的结构化 blocks（供 /api/export-office
        # 在响应里直接返回 docx/xlsx 字节，不写盘）；无 blocks 时不缓存
        self._last_result = None
        # E18：异步识别任务（/api/jobs）；同一时刻至多一个在跑（不排队）
        self._jobs: dict[str, dict] = {}
        self._job_lock = threading.Lock()
        self._job_running: str | None = None

    # ── 事件与设置 ───────────────────────────────────────────
    def _emit(self, event: str, payload: dict):
        try:
            self._on_event(event, payload)
        except Exception:
            pass

    def _publish_status(self):
        self._emit("status", self.get_status())

    def _model_dir(self) -> Path:
        d = (self._settings_raw().get("modelDir") or "").strip()
        return Path(d) if d else BASE_DIR / MODEL_SUBDIR

    def output_dir(self) -> Path:
        """识别结果 / 历史记录的落盘目录（E19）。

        设置 `outputDir` 为空 → 回落**模块级** `OUTPUT_DIR`（程序目录下
        outputs；既有测试通过 mock.patch.object(wb, "OUTPUT_DIR") 依赖它，
        所以这个模块常量必须保留、且空设置时必须仍走它）。
        非空 → 展开环境变量/家目录后使用；手改配置成相对路径等脏值时同样
        回落 OUTPUT_DIR（不让识别因为一个脏设置直接失败）。
        """
        try:
            raw = str(self._settings_raw().get("outputDir") or "").strip()
        except Exception:
            raw = ""
        if raw:
            try:
                p = Path(os.path.expandvars(os.path.expanduser(raw)))
                if p.is_absolute():
                    return p
            except (OSError, ValueError):
                pass
        return Path(OUTPUT_DIR)

    def _settings_raw(self) -> dict:
        # SettingsStore 自带缓存；这里只补默认值
        cur = dict(DEFAULT_SETTINGS)
        cur.update(self.settings.read())
        return cur

    def _apply_mirror_from_settings(self):
        set_mirror(self._settings_raw().get("mirror", ""))

    def get_settings(self) -> dict:
        cur = self._settings_raw()
        return {"modelDir": cur.get("modelDir", ""),
                "mirror": cur.get("mirror", ""),
                "devicePref": cur.get("devicePref", "auto"),
                "torchFlavor": cur.get("torchFlavor", ""),
                "outFormat": cur.get("outFormat", "md"),
                "theme": cur.get("theme", "dark"),   # 外观默认深色（设计系统「仪器台」主视觉；与 css :root 默认 token 一致）
                "scale": cur.get("scale", 100),
                "lang": cur.get("lang", "zh"),
                "pythonPath": cur.get("pythonPath", ""),
                # 识别限幅 / 版面参数（原样返回，缺省用 DEFAULT_SETTINGS）
                "maxPageTokens": cur.get("maxPageTokens", 4096),
                "maxMergedPages": cur.get("maxMergedPages", 20),
                "cropMode": cur.get("cropMode", "auto"),
                "dropHeaders": bool(cur.get("dropHeaders", False)),
                # E7 / E12 / E14：页范围与后处理开关
                "pdfPageRange": str(cur.get("pdfPageRange") or ""),
                "joinLines": bool(cur.get("joinLines", False)),
                "cjkSpacing": bool(cur.get("cjkSpacing", False)),
                # E19：输出目录（outputDir=设置原值，空表示跟随程序目录；
                # outDir=解析后的绝对落盘目录，前端展示/打开目录都用它）
                "outputDir": str(cur.get("outputDir") or ""),
                "outDir": str(self.output_dir()),
                # E15 / E20：图片区域提取、历史缩略图
                "extractImages": bool(cur.get("extractImages", False)),
                "historyThumbs": bool(cur.get("historyThumbs", True)),
                "languages": available_languages(),
                "defaultModelDir": str(BASE_DIR / MODEL_SUBDIR),
                # 源码运行才可切换解释器；PyInstaller 冻结版前端隐藏该设置
                "frozen": bool(getattr(sys, "frozen", False)),
                "interpreter": sys.executable}

    def set_settings(self, patch: dict) -> dict:
        patch = {k: v for k, v in (patch or {}).items() if k in DEFAULT_SETTINGS}
        # 四个识别参数先校验/归一：任何一个非法 → 整个补丁不落盘（原子语义）
        patch, bad = normalize_settings_patch(patch)
        if bad is not None:
            return bad
        # E19：输出目录变更的**运行期**校验（写盘之前，失败整批不写）
        if "outputDir" in patch:
            current = str(self._settings_raw().get("outputDir") or "").strip()
            if patch["outputDir"] != current:
                if self.has_running_tasks():
                    # 识别/下载中途换目录 → 结果会分裂到两个目录，直接拒绝
                    return {"ok": False, "error": tr("err.busy")}
                problem = self._probe_output_dir(patch["outputDir"])
                if problem is not None:
                    return {"ok": False, "error": problem}
        # 模型目录变化即时同步给引擎（仅空闲时切，避免下载/识别中途换目录——
        # 否则会出现「下载到新目录、加载却找旧目录」的分裂）
        if "modelDir" in patch and not self.has_running_tasks():
            new_dir = Path(str(patch["modelDir"]).strip() or (BASE_DIR / MODEL_SUBDIR))
            if new_dir != self.engine.model_dir:
                self.engine.model_dir = new_dir
        old_theme = self.persisted_theme()
        self.settings.update(patch)
        self._apply_mirror_from_settings()
        if "lang" in patch:
            set_lang(patch["lang"])
        new_theme = self.persisted_theme()
        if new_theme != old_theme and self._theme_cb:
            try:
                self._theme_cb(new_theme)
            except Exception:
                pass
        return self.get_settings()

    def persisted_theme(self) -> str:
        """目前持久化的外观设置（light/dark/system），供窗口层决定初始标题栏。默认深色。"""
        return self._settings_raw().get("theme", "dark") or "dark"

    def _probe_output_dir(self, output_dir: str) -> str | None:
        """E19：验证输出目录可创建、可写。返回 None=可用，否则返回错误文案。

        做法：mkdir(parents=True, exist_ok=True) + 写一个探针文件随即删掉。
        写盘前调用；任何失败都转成 err.outDirUnwritable（不抛异常给调用方）。
        """
        target = Path(output_dir) if output_dir else Path(OUTPUT_DIR)
        try:
            target.mkdir(parents=True, exist_ok=True)
            probe = target / f".ocrmini_write_probe_{os.getpid()}"
            probe.write_bytes(b"")
            probe.unlink(missing_ok=True)
        except OSError:
            return tr("err.outDirUnwritable", path=str(target))
        return None

    def set_theme_callback(self, cb):
        self._theme_cb = cb

    # ── 自绘标题栏（原生 WebView 窗口）──────────────────────────
    #   原生窗口没有系统标题栏，页面顶栏兼任：最小化 / 最大化 / 关闭 / 拖动经
    #   GET/POST /api/window 到这里，再交给 app_webview 登记的窗口控制器。
    #   没有控制器（浏览器标签页、Edge fallback、局域网端点）→ native=False，
    #   页面据此不显示那三个窗口按钮。
    def set_window_controller(self, ctrl):
        """由 app_webview 在开窗前注册：控制器提供 info / begin_drag / move /
        minimize / toggle_maximize / close。"""
        self._win_ctrl = ctrl

    def window_info(self) -> dict:
        ctrl = getattr(self, "_win_ctrl", None)
        if ctrl is None:
            return {"native": False, "maximized": False}
        try:
            return ctrl.info()
        except Exception as e:
            return {"native": False, "maximized": False, "error": str(e)}

    @staticmethod
    def _finite(body: dict, key: str) -> float:
        """JSON 里的数字字段：非有限值（NaN / inf）、字符串一律当 0，并夹在 ±1e4
        （一次拖动增量不该有上万像素，防止把窗口甩到屏幕外找不回来）。"""
        try:
            v = float(body.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(v):
            return 0.0
        return max(-1e4, min(1e4, v))

    def window_action(self, body: dict) -> dict:
        body = body or {}
        ctrl = getattr(self, "_win_ctrl", None)
        if ctrl is None:
            return {"ok": False, "native": False, "error": "not a native window"}
        action = str(body.get("action", "") or "")
        try:
            if action == "drag-start":
                return ctrl.begin_drag(self._finite(body, "x"), self._finite(body, "y"))
            if action == "move":
                return ctrl.move(self._finite(body, "dx"), self._finite(body, "dy"))
            if action == "minimize":
                return ctrl.minimize()
            if action == "toggle-max":
                return ctrl.toggle_maximize()
            if action == "close":
                return ctrl.close()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": False, "error": "unknown action"}

    def model_files_present(self) -> bool:
        return quick_check(self._model_dir())

    # ── 状态 ─────────────────────────────────────────────────
    def model_state(self) -> str:
        with self._lock:
            if self.loading:
                return "loading"
            if self.downloading:
                return "downloading"
        if self.engine.ready:
            return "ready"
        if self.engine.error:
            return "error"
        return "downloaded" if quick_check(self._model_dir()) else "absent"

    def get_status(self) -> dict:
        st = self.model_state()
        dev = self.engine.device_info()
        cur = self._settings_raw()
        return {
            "appName": tr("app.name"),
            "version": APP_VERSION,
            "modelState": st,
            "modelDir": str(self._model_dir()),
            "outDir": str(self.output_dir()),
            "modelError": self.engine.error,
            "loadedDevice": self._loaded_device,
            "devicePref": cur.get("devicePref", "auto"),
            "mirror": cur.get("mirror", ""),
            "torchFlavor": cur.get("torchFlavor", ""),
            "envInstalled": installed_torch_info(),
            "envDownloading": self.env_downloading,
            "torchPin": _TORCH_VERSION,
            "torch": dev.get("torch"),
            "transformers": dev.get("transformers"),
            "cuda": dev.get("cuda", False),
            "cudaBuild": dev.get("cudaBuild", ""),
            "cudaName": dev.get("cudaName", ""),
            "vramGb": dev.get("vramGb", 0.0),
            "interpreter": sys.executable,
            "frozen": bool(getattr(sys, "frozen", False)),
            "busy": self.has_running_tasks(),
            "busyLabel": self._task_label or "",
        }

    def has_running_tasks(self) -> bool:
        with self._lock:
            return (self.downloading or self.loading or self.recognizing
                    or self.env_downloading)

    def running_task_label(self) -> str:
        with self._lock:
            return self._task_label or ""

    # ── 模型下载 ─────────────────────────────────────────────
    def start_download(self) -> dict:
        with self._lock:
            if self.downloading or self.loading or self.recognizing \
                    or self.env_downloading:
                raise BusyError(tr("err.busy"))
            self.downloading = True
            self._task_label = tr("task.download")
        self.cancel_event.clear()

        def worker():
            t0 = time.time()
            try:
                model_dir = self._model_dir()
                last = [0.0]

                def cb(pct, msg):
                    now = time.time()
                    if pct >= 1.0 or now - last[0] > 0.25 or pct == 0:
                        last[0] = now
                        self._emit("dl-progress", {"pct": pct, "status": msg})

                download_model(model_dir, progress_cb=cb,
                               cancel_check=self.cancel_event.is_set)
                log_download(f"模型下载完成（{model_dir}，{time.time() - t0:.0f}s）")
                self._emit("dl-progress", {"pct": 1.0, "status": tr("dl.done")})
            except CancelledError:
                log_info("模型下载已取消")
                self._emit("dl-progress",
                           {"pct": 0, "status": tr("dl.cancelledResumable")})
            except Exception as e:
                log_error("模型下载失败", exc=e)
                self._emit("dl-progress",
                           {"pct": 0, "status": tr("dl.failed", err=e)})
            finally:
                with self._lock:
                    self.downloading = False
                    self._task_label = ""
                self._publish_status()

        threading.Thread(target=worker, name="model-download", daemon=True).start()
        return {"ok": True, "downloading": True}

    # ── 模型加载 ─────────────────────────────────────────────
    def start_load(self) -> dict:
        with self._lock:
            if self.loading or self.downloading or self.recognizing:
                raise BusyError(tr("err.busy"))
            if self.env_downloading:
                raise BusyError(tr("err.envBusy"))
            if not quick_check(self._model_dir()):
                return {"ok": False, "error": tr("err.modelMissing")}
            if not (quick_check_torch(self._torch_flavor(persist=True))
                    or self._torch_from_source_env()):
                return {"ok": False, "error": tr("err.noTorchComponent")}
            self.loading = True
            self._task_label = tr("task.load")
        self.cancel_event.clear()

        def worker():
            t0 = time.time()
            dev_pref = self._settings_raw().get("devicePref", "auto")

            def cb(msg):
                self._emit("load-progress", {"pct": 0.5, "status": msg})

            try:
                log_model(f"开始加载 Unlimited-OCR-2（device={dev_pref}）")
                self.engine.load(device_pref=dev_pref, cb=cb)
                self._loaded_device = self.engine.device
                log_model(f"模型加载完成（{self.engine.device}，"
                          f"{time.time() - t0:.0f}s）")
                self._emit("load-progress",
                           {"pct": 1.0, "status": tr("load.done")})
            except Exception as e:
                log_error("模型加载失败", exc=e)
                self.engine.report_error(str(e))
                self._emit("load-progress",
                           {"pct": 0, "status": tr("load.failed", err=e)})
            finally:
                with self._lock:
                    self.loading = False
                    self._task_label = ""
                self._publish_status()

        threading.Thread(target=worker, name="model-load", daemon=True).start()
        return {"ok": True, "loading": True}

    # ── 推理引擎组件（torch 运行时，按硬件选装）─────────────────
    def _recommend(self) -> dict:
        """硬件推荐（进程内 60s 缓存，供 env_status / _torch_flavor 共用）。"""
        from downloader import recommend_torch_flavor
        ts, rec = self._rec_cache
        if rec is not None and time.time() - ts < 60:
            return rec
        rec = recommend_torch_flavor()
        self._rec_cache = (time.time(), rec)
        return rec

    def _torch_flavor(self, persist: bool = False) -> str:
        """生效的组件 flavor：设置值合法用之；其次已装者；否则按硬件推荐。

        **纯查询**：推荐值只在 persist=True 的动作路径（如 start_load）写回
        设置；读路径（GET /api/env）绝不写盘——只读介质上也不该因此 500。
        """
        from downloader import installed_torch_info, torch_flavors
        s = self._settings_raw().get("torchFlavor") or ""
        if s in torch_flavors():
            return s
        info = installed_torch_info()
        if info and info.get("flavor") in torch_flavors():
            return info["flavor"]
        rec = self._recommend().get("recommended") or "cpu"
        if persist:
            try:
                self.settings.update({"torchFlavor": rec})
            except Exception as e:      # 写失败不影响本次查询结果
                log_error("保存推荐组件类型失败", exc=e)
        return rec

    def _torch_from_source_env(self) -> bool:
        """源码运行时，torch 来自 venv（README 的 `pip install -r requirements.txt`）。

        冻结版必须走 runtime/ 组件（安装包不含 torch）；但源码运行没有 runtime/
        目录，若只认组件标记，用户点「加载模型」会直接被告知"尚未安装推理引擎
        组件"——组件是打包发行版的机制，源码用户按文档装好依赖后仍被挡住。
        真机实测复现（v1.3.0：venv 有 torch 2.8.0+cpu 却无法加载模型）。
        """
        if getattr(sys, "frozen", False):
            return False
        import importlib.util as _ilu
        try:
            spec = _ilu.find_spec("torch")
        except (ImportError, ValueError):
            return False
        return bool(spec and spec.origin)

    def env_ready(self) -> bool:
        """推理引擎是否就绪（app 启动时决定要不要自动加载模型）。

        两条合法来源：① 冻结版的 runtime/ 组件；② 源码运行的 venv torch。
        """
        return (quick_check_torch(self._torch_flavor())
                or self._torch_from_source_env())

    def env_status(self) -> dict:
        """硬件检测 + 组件菜单 + 安装状态（前端「推理引擎」卡片渲染）。"""
        import shutil as _shutil
        from downloader import installed_torch_info
        try:
            rec = self._recommend()
        except Exception as e:
            log_error("硬件检测失败", exc=e)
            return {"ok": False, "error": str(e), "options": []}
        installed = installed_torch_info()
        options = rec["options"]
        for o in options:
            o["installed"] = bool(installed and installed.get("flavor") == o["key"])
        try:
            free_gb = round(_shutil.disk_usage(str(BASE_DIR)).free / 1e9, 1)
        except Exception:
            free_gb = None
        return {"ok": True,
                "selected": self._torch_flavor(),
                "recommended": rec["recommended"],
                "reason": rec["reason"],
                "options": options,
                "installed": installed,
                "envDownloading": self.env_downloading,
                "freeGb": free_gb}

    def set_env_flavor(self, flavor: str) -> dict:
        """记住使用者选的组件 flavor（下载是显式的另一动作）。"""
        from downloader import _TORCH_VERSION, installed_torch_info, torch_flavors
        if flavor not in torch_flavors():
            return {"ok": False, "message": tr("env.unknownFlavor", flavor=flavor)}
        self.settings.update({"torchFlavor": flavor})
        installed = installed_torch_info()
        fresh = bool(installed and installed.get("flavor") == flavor
                     and installed.get("torch") == _TORCH_VERSION)
        meta = torch_flavors()[flavor]
        label = tr(meta["label_key"], ver=_TORCH_VERSION)
        return {"ok": True, "flavor": flavor,
                "message": tr("env.flavorSet" if fresh else "env.flavorSetNeedDl",
                              label=label, size=meta["size_mb"])}

    def start_env_download(self, flavor: str) -> dict:
        """后台下载并安装推理引擎组件（进度走 SSE env-progress 事件）。"""
        from downloader import _TORCH_VERSION, installed_torch_info, \
            quick_check_torch, torch_flavors
        if flavor not in torch_flavors():
            return {"ok": False, "error": tr("env.unknownFlavor", flavor=flavor)}
        with self._lock:
            if self.env_downloading or self.downloading or self.loading \
                    or self.recognizing:
                raise BusyError(tr("err.busy"))
            if quick_check_torch(flavor):
                return {"ok": True, "already": True}
            # 切换组件（已装 A、要装 B）在运行中必然失败：进程已把旧 runtime 下的
            # .pyd 当 DLL 载入，Windows 不允许覆盖。真机实测（CPU→cu128）报
            # PermissionError 覆盖 PIL/_imaging...pyd，marker 不变、还残留 3.5GB
            # 安装包。这里提前拒绝并说清该怎么办，别让用户等到下载完才失败。
            cur = installed_torch_info() or {}
            if (cur.get("flavor") and cur["flavor"] != flavor
                    and "torch" in sys.modules):
                return {"ok": False, "error": tr("err.envSwitchNeedsRestart")}
            self.env_downloading = True
            self._task_label = tr("task.envDl")
        self.env_cancel.clear()

        def worker():
            def cb(pct, msg):
                self._emit("env-progress", {"pct": pct, "status": msg})
            try:
                from downloader import download_torch
                t0 = time.time()
                marker = download_torch(flavor, progress_cb=cb,
                                        cancel_check=self.env_cancel.is_set)
                log_download(f"推理引擎组件就绪：{flavor} / torch {marker['torch']}"
                             f"（{time.time() - t0:.0f}s）")
                self._emit("env-progress",
                           {"pct": 1.0, "status": tr("env.done", ver=marker["torch"])})
            except CancelledError:
                log_info("推理引擎组件下载已取消")
                self._emit("env-progress",
                           {"pct": 0, "status": tr("env.cancelled")})
            except Exception as e:
                log_error("推理引擎组件下载失败", exc=e)
                self._emit("env-progress",
                           {"pct": 0, "status": tr("dl.failed", err=e)})
            finally:
                with self._lock:
                    self.env_downloading = False
                    self._task_label = ""
                self._publish_status()

        threading.Thread(target=worker, name="env-download", daemon=True).start()
        return {"ok": True, "downloading": True}

    def cancel_env_download(self) -> bool:
        if self.env_downloading:
            self.env_cancel.set()
        return True

    # ── OCR 识别 ─────────────────────────────────────────────
    def _page_range_setting(self) -> str:
        """当前设置的 PDF 页范围（读不到设置时按"不筛选"处理，绝不因此拦识别）。"""
        try:
            return str(self._settings_raw().get("pdfPageRange") or "").strip()
        except Exception:
            return ""

    def _engine_recognize_kwargs(self) -> dict:
        """把识别参数设置翻译成引擎关键字。

        cropMode 原样透传给引擎（"auto" / "gundam" / "base"）：引擎的 "auto"
        才会按图片形状自动降级长截图（高宽比 > 3 → base，CPU 上 2–5×），
        映射成 None 等于退回旧行为、让这个开关失效（实测过的缺陷）。
        脏值（空/未知）一律回落 "auto"。

        E7 / E12 / E14：page_range（仅 PDF 生效）、join_lines、cjk_spacing。
        旧引擎不认识这些关键字时由 `_call_engine_recognize` 的签名探测裁掉。
        """
        cur = self._settings_raw()
        crop = str(cur.get("cropMode") or "auto").strip().lower()
        if crop not in ("auto", "gundam", "base"):
            crop = "auto"
        return {
            "max_page_tokens": _as_int(cur.get("maxPageTokens")) or 0,
            "max_merged_pages": _as_int(cur.get("maxMergedPages")) or 0,
            "drop_headers": bool(cur.get("dropHeaders", False)),
            "crop_mode": crop,
            "page_range": str(cur.get("pdfPageRange") or "").strip(),
            "join_lines": bool(cur.get("joinLines", False)),
            "cjk_spacing": bool(cur.get("cjkSpacing", False)),
        }

    def _call_engine_recognize(self, image_paths, **kwargs) -> dict:
        """调用 engine.recognize，兼容新旧签名（engine-perf 正在改签名）。

        做法：①用 inspect 探测引擎实际接受的参数名，只传它认识的（新引擎全传、
        旧引擎自动裁掉 max_page_tokens/max_merged_pages/drop_headers）；②探测
        失败（C 扩展/装饰器）按"全传"处理；③万一是绑定期 TypeError（引擎签名
        比探测到的还老），只在报文明确是"unexpected keyword argument"时用旧
        签名子集重试一次——绝不吞掉推理过程中的 TypeError 造成二次推理。
        """
        kwargs.update(self._engine_recognize_kwargs())
        try:
            params = inspect.signature(self.engine.recognize).parameters
            accepted = set(params)
            has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD
                             for p in params.values())
        except (TypeError, ValueError):
            accepted, has_var_kw = set(), True
        call = kwargs if has_var_kw else {
            k: v for k, v in kwargs.items() if k in accepted}
        try:
            return self.engine.recognize(image_paths, **call)
        except TypeError as e:
            msg = str(e)
            if "unexpected keyword argument" not in msg and \
                    "got an unexpected" not in msg:
                raise
            minimal = {k: v for k, v in call.items()
                       if k not in _ENGINE_GROUP_KWARGS}
            return self.engine.recognize(image_paths, **minimal)

    def recognize(self, opts: dict, progress_cb=None) -> dict:
        """opts: {paths: [str], name: 原始主文件名, prompt: str, mode: "merged"|"batch"}

        进度经 progress_cb(pct, status)（server 转 SSE）；返回结果 dict。

        merged（默认）：全部文件作为同一文档的多页合并为一次请求（跨页上下文）。
        batch：批量识别——每个文件独立识别、独立出结果，失败隔离，可随时取消
        （当前文件即时中断，其余跳过）。
        """
        with self._lock:
            if self.recognizing or self.loading or self.downloading \
                    or self.env_downloading:
                raise BusyError(tr("err.busy"))
            if not self.engine.ready:
                raise EngineError(tr("err.modelNotLoaded"))
            paths = [Path(p) for p in (opts.get("paths") or [])]
            if not paths:
                raise EngineError(tr("err.noFiles"))
            # E7 联动：PDF 页范围只算选中页，避免「大 PDF 只选几页」被 150 页误拦
            _check_recognize_limits(paths, batch=(opts.get("mode") == "batch"),
                                    page_range=self._page_range_setting())
            self.recognizing = True
            self._task_label = tr("task.ocr")
        self.cancel_event.clear()
        # E8：新一轮识别开始 → 先作废旧的可搜索 PDF 上下文（成功后再重建，
        # 这样批量/非 PDF/无 blocks 的结果不会让「导出」按钮指向旧文件）
        self._last_pdf = None
        # E9/E10：同理作废旧的结构化结果缓存（merged 成功且有 blocks 才重建）
        self._last_result = None
        mode = "batch" if opts.get("mode") == "batch" else "merged"

        try:
            if mode == "batch":
                return self._recognize_batch(paths, opts, progress_cb)

            name = (opts.get("name") or "result").strip() or "result"
            name = self._sanitize_name(name)
            prompt = opts.get("prompt") or ""
            t0 = time.time()
            total = len(paths)
            last = {"pct": 0.02, "stage": tr("prog.running")}

            def _cb(stage, done, tot, elapsed):
                pct = 0.05 + 0.9 * ((done / max(1, tot)) / max(1, total))
                last["pct"] = min(pct, 0.97)
                last["stage"] = (stage or tr("prog.running")).rstrip("…")
                mins = elapsed / 60
                time_s = tr("time.min", m=f"{mins:.1f}") if mins >= 1 else \
                    tr("time.sec", s=f"{elapsed:.0f}")
                if progress_cb:
                    progress_cb(last["pct"],
                                tr("prog.merged", stage=last["stage"], time=time_s))

            # 心跳：单次模型请求内部无法回报百分比，但流式钩子会累计已生成
            # 字数——每 5 秒刷新「已生成 N 字 + 已用时」，界面清晰可见进展。
            stop_ticker = threading.Event()

            def _ticker():
                while not stop_ticker.wait(5.0):
                    if progress_cb:
                        chars = self.engine.generated_chars()
                        mins = (time.time() - t0) / 60
                        progress_cb(last["pct"],
                                    tr("prog.ticker", stage=last["stage"],
                                       chars=chars,
                                       time=tr("time.min", m=f"{mins:.1f}")))

            threading.Thread(target=_ticker, name="ocr-ticker",
                             daemon=True).start()
            # E15：设置开启且落盘格式是 md → 先预留主文件名（同名递增），裁出的
            # 图片写 <stem>_assets/，Markdown 里的链接才能与主文件名对上
            sink = self._make_image_sink(name, str(self._settings_raw().get("outFormat", "md")))
            try:
                log_ocr(f"开始识别：{name}（{total} 个文件）")
                result = self._call_engine_recognize(
                    paths, prompt=prompt, progress_cb=_cb,
                    cancel_event=self.cancel_event, image_sink=sink)
            except BaseException:
                if sink is not None:
                    sink.rollback()            # 失败/取消：不留无主图片
                raise
            finally:
                stop_ticker.set()

            fmt_now = str(self._settings_raw().get("outFormat", "md"))
            try:
                out_path = self._save_output(
                    name, result, fmt_now,
                    stem=sink.stem if sink is not None else None)
            except BaseException:
                if sink is not None:
                    sink.rollback()            # 主文件没落盘：图片也不能留
                raise
            images = result.get("images") if isinstance(result, dict) else None
            if sink is not None:
                if out_path.suffix.lower() == ".md":
                    if images:
                        log_ocr(f"图片区域提取：{len(images)} 张 → {sink.dir.name}/")
                else:
                    # 识别中途把输出格式改成了非 md：链接不会落盘，图片回滚
                    dropped = sink.rollback()
                    if dropped:
                        log_warn(f"输出格式不再是 Markdown，已回滚 {dropped} 张提取图片")
                    images = []
            # E20：源图首页缩略图（历史列表用）；失败不影响识别结果
            self._maybe_save_thumbnail(paths[0], out_path)
            elapsed = result.get("elapsed", time.time() - t0)
            log_ocr(f"识别完成：{name}（{len(result.get('pages', []))} 页，"
                    f"{elapsed:.0f}s）→ {out_path.name}")
            if progress_cb:
                progress_cb(1.0, tr("prog.done"))
            payload = {
                "mode": "merged",
                "text": result.get("text", ""),
                "pages": result.get("pages", []),
                "outPath": str(out_path),
                # E9/E10：实际落盘格式（docx/xlsx 失败会降级成 md，前端/日志
                # 以这个字段为准，而不是用户设置的期望格式）
                "savedFormat": out_path.suffix.lower().lstrip("."),
                "elapsed": elapsed,
                "cancelled": False,
            }
            # 引擎新增的中性字段原样透传（截断/页数不符/分组/丢弃块/表格告警/
            # 版面块/提取的图片）；旧引擎没有这些键就自然缺省，不报错。
            for key in ("truncated", "pagesMismatch", "finishReason",
                        "groups", "droppedBlocks", "tokens", "tableWarnings",
                        "blocks"):
                if key in result:
                    payload[key] = result[key]
            # E15：提取记录与资源目录名（前端提示用；未开启/旧引擎为空）
            payload["images"] = list(images or [])
            if sink is not None and images:
                payload["assetsDir"] = sink.dir.name
            # 期望页数 / 实际页数：界面提示条要说清「期望 N 页、实际 M 页」，
            # 只靠 truncated/pagesMismatch 布尔值说不清差多少。
            inf = result.get("infer")
            if isinstance(inf, dict):
                if inf.get("expectedPages") is not None:
                    payload["expectedPages"] = inf["expectedPages"]
                if inf.get("numPagesOut") is not None:
                    payload["actualPages"] = inf["numPagesOut"]
            # E8：merged + 恰好一个 PDF 输入 + 有 blocks → 记住可导出上下文，
            # 并告诉前端「可导出可搜索 PDF」。其它情形保持不可用（上面已清空）。
            if (len(paths) == 1 and paths[0].suffix.lower() == ".pdf"
                    and result.get("blocks")):
                self._last_pdf = {
                    "path": str(paths[0]),
                    "dpi": 200,                      # 与 pdf_to_images 默认一致
                    "blocks": result.get("blocks"),
                    "page_range": self._page_range_setting(),
                    "name": name,
                }
                payload["pdfAvailable"] = True
                payload["pdfSource"] = paths[0].name
            # E9/E10：缓存最近一次 merged 的结构化结果（供 /api/export-office
            # 在响应里返回 docx/xlsx 字节）；无 blocks 不缓存（上面已清空）。
            if result.get("blocks"):
                self._last_result = {"blocks": result.get("blocks"),
                                     "name": name}
            return payload
        except EngineError as e:
            if self.cancel_event.is_set():
                log_ocr("识别已取消")
                if progress_cb:
                    progress_cb(0, tr("prog.cancelled"))
                return {"text": "", "pages": [], "outPath": "",
                        "elapsed": 0, "cancelled": True}
            log_error("识别失败", exc=e)
            raise
        finally:
            with self._lock:
                self.recognizing = False
                self._task_label = ""
            self._publish_status()

    def _recognize_batch(self, paths: list[Path], opts: dict,
                         progress_cb=None) -> dict:
        """批量识别：逐文件独立推理。返回 {items, cancelled, elapsed}。

        • 每个文件单独保存 outputs/<文件名>.md；单个文件失败不中断队列
        • 取消：当前文件即时中断（流式钩子），其余未开始文件跳过
        • 进度：第 i/N 个文件 × 文件内进度 + 已生成字数（心跳刷新）
        """
        prompt = opts.get("prompt") or ""
        names = opts.get("names") or []
        fmt = self._settings_raw().get("outFormat", "md")
        total = len(paths)
        t0 = time.time()
        items: list[dict] = []
        last = {"pct": 0.02, "label": ""}

        def _report():
            if progress_cb:
                progress_cb(last["pct"], last["label"])

        def _skip_item(idx: int):
            # 展示名一律用原始文件名（上传临时名 part_N_upload 不对外）
            name = (names[idx] if idx < len(names) and names[idx]
                    else paths[idx].name)
            items.append({"name": name, "ok": False, "skipped": True,
                          "text": "", "elapsed": 0, "chars": 0})

        # 心跳：把「第 i/N 个 + 已生成字数 + 已用时」每 5 秒推给界面
        stop_ticker = threading.Event()

        def _ticker():
            while not stop_ticker.wait(5.0):
                if progress_cb:
                    chars = self.engine.generated_chars()
                    mins = (time.time() - t0) / 60
                    progress_cb(last["pct"],
                                tr("prog.ticker", stage=last["label"],
                                   chars=chars,
                                   time=tr("time.min", m=f"{mins:.1f}")))

        threading.Thread(target=_ticker, name="ocr-batch-ticker",
                         daemon=True).start()
        cancelled = False
        try:
            log_ocr(f"开始批量识别：{total} 个文件")
            for i, path in enumerate(paths):
                if self.cancel_event.is_set():
                    cancelled = True
                    for j in range(i, len(paths)):
                        _skip_item(j)
                    break

                # 展示名用原始文件名（上传临时文件名 part_N_upload 不对外）
                display = (names[i] if i < len(names) and names[i]
                           else path.name)
                label = tr("prog.batchItem", i=i + 1, n=total, name=display)
                last["pct"] = 0.02 + 0.95 * (i / total)
                last["label"] = label
                _report()
                f_start = time.time()

                def _file_cb(stage, done, tot, elapsed, _i=i, _n=total):
                    frac = 0.05 + 0.9 * (done / max(1, tot))
                    last["pct"] = min(0.02 + 0.95 * ((_i + frac) / _n), 0.97)
                    mins = elapsed / 60
                    time_s = tr("time.min", m=f"{mins:.1f}") if mins >= 1 else \
                        tr("time.sec", s=f"{elapsed:.0f}")
                    if progress_cb:
                        progress_cb(last["pct"],
                                    tr("prog.batchFile", label=label,
                                       stage=stage, time=time_s))

                sink = self._make_image_sink(
                    self._sanitize_name(Path(display).stem), fmt)
                try:
                    result = self._call_engine_recognize(
                        [path], prompt=prompt, progress_cb=_file_cb,
                        cancel_event=self.cancel_event, image_sink=sink)
                    try:
                        out_path = self._save_output(
                            self._sanitize_name(Path(display).stem), result, fmt,
                            stem=sink.stem if sink is not None else None)
                    except BaseException:
                        if sink is not None:
                            sink.rollback()
                        raise
                    b_images = result.get("images") if isinstance(result, dict) else None
                    if sink is not None and out_path.suffix.lower() != ".md":
                        sink.rollback()                # 非 md 落盘：链接不会生效
                        b_images = []
                    # E20：每个成功条目一张源图首页缩略图
                    self._maybe_save_thumbnail(path, out_path)
                    chars = len(result.get("text", ""))
                    item = {"name": display, "ok": True,
                            "text": result.get("text", ""),
                            "pages": result.get("pages", []),
                            "outPath": str(out_path),
                            "savedFormat": out_path.suffix.lower().lstrip("."),
                            "elapsed": result.get("elapsed", 0),
                            "chars": chars}
                    # 批量条目也带截断/页数不符/表格告警/版面块（缺省自然不带）
                    for key in ("truncated", "pagesMismatch", "finishReason",
                                "tableWarnings", "blocks"):
                        if key in result:
                            item[key] = result[key]
                    # E15：提取记录与资源目录名
                    item["images"] = list(b_images or [])
                    if sink is not None and b_images:
                        item["assetsDir"] = sink.dir.name
                    inf = result.get("infer")
                    if isinstance(inf, dict):
                        if inf.get("expectedPages") is not None:
                            item["expectedPages"] = inf["expectedPages"]
                        if inf.get("numPagesOut") is not None:
                            item["actualPages"] = inf["numPagesOut"]
                    items.append(item)
                    log_ocr(f"批量 {i + 1}/{total} 完成：{display}"
                            f"（{chars} 字，{result.get('elapsed', 0):.0f}s）")
                except EngineError as e:
                    if sink is not None:
                        sink.rollback()                 # 失败/取消：不留无主图片
                    if self.cancel_event.is_set():
                        cancelled = True
                        items.append({"name": display, "ok": False,
                                      "skipped": True, "text": "",
                                      "elapsed": 0, "chars": 0})
                        for j in range(i + 1, len(paths)):
                            _skip_item(j)
                        break
                    log_error(f"批量 {i + 1}/{total} 失败：{display}", exc=e)
                    # 完整错误交给界面「错误详情」面板展示；只做兜底上限，
                    # 避免单个超长堆栈把 SSE/JSON 撑爆（原先 300 字让用户看不懂）
                    items.append({"name": display, "ok": False,
                                  "error": str(e)[:4000], "text": "",
                                  "elapsed": time.time() - f_start,
                                  "chars": 0})
                except BaseException:
                    # 非 EngineError（写盘 OSError、编程错误…）：同样回滚本文件的
                    # 图片再往上抛——不留无主图片，也不吞掉真错误
                    if sink is not None:
                        sink.rollback()
                    raise

            if progress_cb:
                progress_cb(1.0, tr("prog.cancelled") if cancelled
                            else tr("prog.done"))
            done_n = sum(1 for it in items if it.get("ok"))
            log_ocr(f"批量识别结束：{done_n}/{total} 成功"
                    f"{'（已取消）' if cancelled else ''}，"
                    f"总耗时 {time.time() - t0:.0f}s")
            return {"mode": "batch", "items": items,
                    "text": "\n\n".join(it.get("text", "") for it in items
                                        if it.get("ok")),
                    "elapsed": time.time() - t0,
                    "cancelled": cancelled,
                    "total": total, "done": done_n}
        finally:
            stop_ticker.set()

    @staticmethod
    def _sanitize_name(name: str) -> str:
        """文件名净化：去非法字符 / 控制字符，避开 Windows 保留设备名。

        保留设备名（CON/PRN/AUX/NUL/COM1-9/LPT1-9，带任何扩展名与前后空格
        都同样保留）在 Windows 上打不开：`aux.png` 会让落盘抛
        FileNotFoundError、NUL 字符会让 Path 抛 ValueError——识别跑完才在
        写盘阶段整体失败（实测）。这里统一加下划线前缀绕开。
        """
        banned = '<>:"/\\|?*'
        name = "".join(c for c in name
                       if c not in banned and c != "\x00" and c.isprintable())
        name = name.strip().strip(".")      # 前后空白与点：避免 "..evil"/隐藏名
        name = name or "result"
        if WebBackend._is_reserved_windows_name(name):
            name = "_" + name
        return name[:80]

    @staticmethod
    def _is_reserved_windows_name(name: str) -> bool:
        """是否是 Windows 保留设备名（含 "aux.png"、"CON " 这类写法）。"""
        stem = name.split(".", 1)[0].strip().upper()
        if stem in {"CON", "PRN", "AUX", "NUL"}:
            return True
        return bool(re.fullmatch(r"(?:COM|LPT)[1-9]", stem))

    @staticmethod
    def _md_to_plain(md: str) -> str:
        """Markdown → 纯文本：剥 HTML 表格标签（单元格转 tab）、标题井号、
        粗斜体、链接图片、代码围栏与列表符，保留行结构。"""
        s = md or ""
        s = re.sub(r"</t[hd]>", "\t", s, flags=re.I)
        s = re.sub(r"</tr>", "\n", s, flags=re.I)
        s = re.sub(r"<[^>\n]{1,120}>", "", s)                 # 剩余 HTML 标签
        s = re.sub(r"^#{1,6}\s+", "", s, flags=re.M)          # 标题
        s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)              # 粗体
        s = re.sub(r"\*([^*\n]+)\*", r"\1", s)                # 斜体
        # 围栏必须先于行内代码处理：否则 ```py 会被行内代码规则吃掉一对反引号，
        # 语言标记（py / c++ / javascript）残留在正文里（实测）。
        s = re.sub(r"(?:```|~~~)[A-Za-z0-9_+#.\-]*[ \t]*\r?\n?", "", s)
        s = re.sub(r"`([^`]+)`", r"\1", s)                    # 行内代码
        s = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", s)      # 链接 / 图片
        s = re.sub(r"^[\s>]*[-*+]\s+", "", s, flags=re.M)     # 列表符
        s = re.sub(r"[ \t]+\n", "\n", s)
        return s.strip()

    @staticmethod
    def _json_pages(result: dict, page_count: int = 0) -> list[dict]:
        """引擎 `result["blocks"]` → JSON 文件的 `pages` 数组 `[{page, blocks}]`。

        引擎（E2）的真实形态是**页信封**：
          `[{"page": 1, "blocks": [{type,label,level,bbox,text,mergePrev}...]}, …]`
        （页号是本次导出的页序、从 1 起连续；整页块被清空时该页不出现）。
        这里同时兼容简化写法，便于旧引擎/测试桩：
          • `[[block, …], …]` 每页一个块列表 → 页号按下标 1..n；
          • `[block, …]` 单页扁平 → 归到第 1 页；
          • 缺省/非 list → 按 `page_count` 生成空 blocks 的页（旧引擎）。
        块的字段原样透传，后端不解释、不改写。
        """
        raw = result.get("blocks") if isinstance(result, dict) else None
        out: list[dict] = []
        if isinstance(raw, list) and raw:
            if all(isinstance(x, dict) for x in raw):
                if any("blocks" in x for x in raw):      # 引擎页信封形态
                    for idx, env in enumerate(raw):
                        blocks = env.get("blocks")
                        if not isinstance(blocks, list):
                            blocks = []
                        num = env.get("page")
                        try:
                            num = int(num)
                        except (TypeError, ValueError):
                            num = idx + 1
                        out.append({"page": num, "blocks": blocks})
                else:                                    # 单页扁平块列表
                    out = [{"page": 1, "blocks": list(raw)}]
            else:                                        # 每页一个块列表
                out = [{"page": i + 1,
                        "blocks": list(p) if isinstance(p, (list, tuple))
                        else []}
                       for i, p in enumerate(raw)]
        if not out:
            out = [{"page": i + 1, "blocks": []}
                   for i in range(max(0, int(page_count or 0)))]
        return out

    def _save_office(self, name: str, result: dict, fmt: str) -> Path | None:
        """E9/E10：用 office_export 从 result["blocks"] 生成 docx/xlsx 并原子落盘。

        返回写入路径；**任何失败都返回 None**（由调用方降级写 md）：
          • 结果没有 blocks（旧引擎/非结构化）；
          • office_export 未落地（ImportError）；
          • xlsx 没有可导出表格（ValueError("no tables")）；
          • 生成/写盘异常。
        理由：识别已经成功，导出失败不该让整次识别失败（用户仍应拿到 md）。
        """
        blocks = result.get("blocks") if isinstance(result, dict) else None
        if not blocks:
            log_warn(f"导出 {fmt} 失败：结果没有 blocks，已降级为 Markdown")
            return None
        try:
            mod = _office_export()
            if fmt == "docx":
                data = mod.docx_bytes(blocks, title=name)
            else:
                data = mod.xlsx_bytes(blocks, name=name)
            if not isinstance(data, (bytes, bytearray)) or not data:
                raise ValueError("empty office bytes")
        except Exception as e:                   # ImportError / no tables / 其它
            log_warn(f"导出 {fmt} 失败（{type(e).__name__}: {e}），"
                     f"已降级为 Markdown")
            return None
        out_dir = self.output_dir()
        out = out_dir / f"{name}.{fmt}"
        i = 1
        while out.exists():
            out = out_dir / f"{name} ({i}).{fmt}"
            i += 1
        tmp = out.with_name(out.name + ".tmp")
        try:
            tmp.write_bytes(bytes(data))
            os.replace(tmp, out)
        except OSError as e:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            log_warn(f"导出 {fmt} 写盘失败（{type(e).__name__}: {e}），"
                     f"已降级为 Markdown")
            return None
        return out

    def _reserve_stem(self, name: str, ext: str) -> str:
        """E15：为 `<name>.<ext>` 预留主文件名（同名递增 (1)(2)…），**同时避开
        已存在的 `<stem>_assets/` 目录**（资源目录名是有损映射，见 reserve_asset_stem）。

        必须在识别**之前**算出来：引擎裁图时就要知道资源目录名
        `<stem>_assets/`，而同名递增的序号只有看了目录才知道。识别期间后端
        是单任务的，预留后到落盘之间不会被本程序的另一次识别抢占。
        """
        return reserve_asset_stem(self.output_dir(), self._sanitize_name(name), ext)

    def _make_image_sink(self, name: str, fmt: str) -> AssetSink | None:
        """E15：设置 extractImages 开启且落盘格式是 md → AssetSink，否则 None。

        只有 md 落盘才有意义：txt/json/docx/xlsx 里不会出现图片链接；图片
        提取还有磁盘/隐私成本，别的格式不开。
        """
        if not bool(self._settings_raw().get("extractImages", False)):
            return None
        if str(fmt or "md") not in _OUT_FORMATS:
            fmt = "md"
        if fmt != "md":
            return None
        return AssetSink(self.output_dir(), self._reserve_stem(name, "md"))

    def _save_output(self, name: str, result: dict, fmt: str = "md",
                     stem: str | None = None) -> Path:
        """识别结果落盘。fmt = md / txt / json / docx / xlsx。

        先写 `<out>.tmp` 再 os.replace：中途崩溃/被杀不会留下半截结果文件
        （旧实现直接 write_text，断电或 os._exit 会留下截断的 .md）。

        stem（E15）：调用方已预留的主文件名（不含扩展名）；给了就用它，
        保证 Markdown 里的 `<stem>_assets/...` 链接与实际文件名一致。不给
        时与旧行为完全相同（按 name 同名递增）。

        json（E2）结构：
          {"version": 1, "name": "<净化后的名字>",
           "pages": [{"page": 1, "blocks": [{...}, ...]}, ...]}
        blocks 直接来自引擎（原始像素坐标、渲染片段），后端不加工。

        docx/xlsx（E9/E10）：交给 office_export 从 blocks 生成；**失败时
        降级写 `.md`**（返回的 Path 后缀即实际格式，调用方据此报 savedFormat）。
        """
        out_dir = self.output_dir()          # E19：可配置输出目录（空 → OUTPUT_DIR）
        out_dir.mkdir(parents=True, exist_ok=True)
        name = self._sanitize_name(name)          # 兜底：调用方已净化也不亏
        ext = fmt if fmt in _OUT_FORMATS else "md"
        if ext in _OFFICE_FORMATS:
            saved = self._save_office(name, result, ext)
            if saved is not None:
                return saved
            ext = "md"                           # 降级：走下面的 Markdown 分支
        base = self._sanitize_name(stem) if stem else name
        out = out_dir / f"{base}.{ext}"
        i = 1
        while out.exists():                      # 预留后极少触发（外部竞争）
            out = out_dir / f"{base} ({i}).{ext}"
            i += 1
        pages = result.get("pages") or [result.get("text", "")]
        if fmt == "json":
            n_pages = len(result.get("pages") or [])
            data = {"version": 1, "name": name,
                    "pages": self._json_pages(result, n_pages)}
            text = json.dumps(data, ensure_ascii=False, indent=2)
        elif fmt == "txt":
            lines = [name, ""] if len(pages) > 1 else []
            if len(pages) > 1:
                for i, p in enumerate(pages):
                    lines += [tr("out.pageTxt", n=i + 1),
                              self._md_to_plain(p), ""]
            else:
                lines += [self._md_to_plain(pages[0]), ""]
            text = "\n".join(lines)
        else:
            lines = [f"# {name}", ""]
            if len(pages) > 1:
                for i, p in enumerate(pages):
                    lines += [tr("out.pageMd", n=i + 1), "", p.strip(), ""]
            else:
                lines += [pages[0].strip(), ""]
            text = "\n".join(lines)
        tmp = out.with_name(out.name + ".tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, out)
        except BaseException:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return out

    def cancel(self) -> bool:
        """请求取消当前任务（下载/识别页间生效）。"""
        self.cancel_event.set()
        return True

    def wait_for_tasks(self, timeout: float = 2.0) -> bool:
        """有界等待后台任务收尾，返回 True＝已全部结束。

        退出路径专用：先 cancel_all() 再最多等 timeout 秒——下载因此留下可
        续传残档、识别不静默丢结果；随后调用方仍是 os._exit 硬退出（torch/
        DLL 正常卸载有卡死实录，不能改回 sys.exit）。
        """
        deadline = time.time() + max(0.0, timeout)
        while time.time() < deadline:
            if not self.has_running_tasks():
                return True
            time.sleep(0.05)
        return not self.has_running_tasks()

    # ── 目录扫描（前端「选目录批量」）──────────────────────────
    def scan_dir(self, path: str, recursive: bool = True,
                 max_files: int = 500, max_depth: int = 8) -> dict:
        """列出目录下的可识别文件（只回路径，不回传内容）。

        前端拿到路径后走 `/api/recognize` 的 `{"paths": [...]}` 直读形式。
        安全边界（对应 E5）：只接受存在的绝对目录；不跟随符号链接/目录联接
        （`os.scandir` + `follow_symlinks=False`，链接项直接跳过）；深度与
        文件数双限；扩展名白名单（SCAN_EXTS）；单个目录读取失败跳过而不整体
        失败；结果按路径排序，稳定可复现。
        """
        bad = {"ok": False, "error": tr("err.badPath", path=path if path else "")}
        raw = str(path or "").strip().strip('"')
        if not raw:
            return bad
        root = Path(os.path.expandvars(raw)).expanduser()
        try:
            if (not root.is_absolute() or _is_link_like(root)
                    or not root.is_dir()):
                return bad
        except OSError:
            return bad

        limit = max(1, min(_as_int(max_files) or 500, MAX_SCAN_FILES))
        depth_limit = max(1, min(_as_int(max_depth) or 8, MAX_SCAN_DEPTH))

        files: list[dict] = []
        truncated = False
        stack: list[tuple[Path, int]] = [(root, 0)]
        while stack and not truncated:
            cur, depth = stack.pop()
            try:
                entries = list(os.scandir(cur))
            except OSError:
                continue                       # 单个目录读不了 → 跳过
            entries.sort(key=lambda e: e.name.lower())
            for entry in entries:
                try:
                    if _is_link_like(entry.path):
                        continue               # 不跟随符号链接/目录联接
                    if entry.is_dir(follow_symlinks=False):
                        if recursive and depth < depth_limit:
                            stack.append((Path(entry.path), depth + 1))
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    ext = Path(entry.name).suffix.lower()
                    if ext not in SCAN_EXTS:
                        continue
                    size = entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
                if len(files) >= limit:
                    # 只有真的还有「第 limit+1 个」符合条件的文件才算截断；
                    # 恰好等于上限时不能误报（前端会提示"只取了前 N 个"）。
                    truncated = True
                    break
                files.append({"path": entry.path, "name": entry.name,
                              "size": int(size), "ext": ext})
        files.sort(key=lambda f: f["path"].lower())
        return {"ok": True, "files": files, "count": len(files),
                "truncated": truncated}

    # ── 历史输出 ─────────────────────────────────────────────
    def list_history(self) -> dict:
        try:
            out_dir = self.output_dir()      # E19：历史与识别结果同一个目录
            items = []
            for p in sorted((q for q in out_dir.iterdir()
                             if q.suffix.lower() in (".md", ".txt")),
                            key=lambda x: x.stat().st_mtime,
                            reverse=True)[:50]:
                try:
                    st = p.stat()
                except OSError:
                    continue
                items.append({"name": p.name, "path": str(p),
                              "mtime": int(st.st_mtime),
                              "size": st.st_size,
                              # E20：缩略图开着且文件在才为真（关掉设置后列表
                              # 里已有的缩略图也应立刻消失）
                              "thumb": (self._thumbs_enabled()
                                        and self._thumb_existing(p.stem) is not None)})
            return {"items": items}
        except Exception:
            return {"items": []}

    def history_read(self, name: str) -> dict:
        """按文件名读取历史结果（防路径穿越：只允许 outputs/ 下的 .md/.txt）。"""
        p = self._history_path(name)
        if not p.is_file():
            return {"ok": False, "error": tr("err.noRecord")}
        try:
            text = p.read_text(encoding="utf-8")
            out = {"ok": True, "name": p.name, "text": text}
            # E15：这份结果是否带有提取图片（资源目录还在）；前端只用来提示
            assets = self.output_dir() / asset_dir_name(p.stem)
            out["assetsDir"] = assets.name if assets.is_dir() else ""
            return out
        except OSError as e:
            return {"ok": False, "error": str(e)}

    def history_delete(self, name: str) -> dict:
        p = self._history_path(name)
        if not p.is_file():
            return {"ok": False, "error": tr("err.noRecord")}
        try:
            recycle = self._recycle_file(p)
            # E15 / E20：连带删掉这份结果的附属物——提取图片目录与缩略图。
            # 用户删的是「这条结果」，留下孤儿图片/缩略图只会占盘且不可见；
            # 但别的结果还在共用同一个目录/缩略图时保留（见 _remove_companions）。
            removed = self._remove_companions(p.stem, keep=p)
            return {"ok": True, "recycled": recycle, "removed": removed}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def _remove_companions(self, stem: str, keep: Path | None = None) -> list[str]:
        """删掉 <stem>_assets/ 目录与 .thumbs/<stem>.*（优先回收站）。

        只删**本程序命名规则**能算出来的那两个路径，且**没有别的结果还在用**：
        资源目录名是有损映射（`scan (1)` 与 `scan_1` 同目录）、缩略图按 stem 共享
        （`report.md` 与 `report.txt` 同一张）——输出目录里还有其它结果映射到
        同一个目录/同名缩略图时就保留（keep 是刚被删的主文件，排除在外）。
        任何失败只跳过，不让「删除历史」整体失败。返回被删掉的相对路径列表。
        """
        removed: list[str] = []
        out_dir = self.output_dir()
        assets = out_dir / asset_dir_name(stem)
        if assets.is_dir() and not self._shared_with_other_result(assets.name, keep):
            if self._recycle_dir(assets) or not assets.exists():
                removed.append(assets.name)
        for thumb in self._thumb_candidates(stem):
            if thumb.is_file() and not self._shared_with_other_result(
                    f"{THUMB_DIRNAME}/{thumb.name}", keep, thumbs_only=True):
                try:
                    self._recycle_file(thumb)
                    removed.append(f"{THUMB_DIRNAME}/{thumb.name}")
                except Exception:
                    pass
        return removed

    def _shared_with_other_result(self, companion: str, keep: Path | None,
                                  thumbs_only: bool = False) -> bool:
        """companion（相对输出目录）是否还被另一份结果使用。

        资源目录：任何 `asset_dir_name(p.stem) == 目录名` 的结果文件（.md/.txt/
        .json/.docx/.xlsx）还在就算共用；缩略图：同名 stem 的结果文件还在就算。
        """
        out_dir = self.output_dir()
        name = companion.split("/", 1)[-1]
        try:
            entries = list(out_dir.iterdir())
        except OSError:
            return True                       # 列不出来就宁可不删
        for p in entries:
            if not p.is_file() or p == keep:
                continue
            if p.suffix.lower() not in (".md", ".txt", ".json", ".docx", ".xlsx"):
                continue
            if thumbs_only:
                if p.stem + p.suffix.lower() != name and Path(name).stem == p.stem:
                    return True
            elif asset_dir_name(p.stem) == name:
                return True
        return False

    def _history_path(self, name: str) -> Path:
        """历史文件名 → 输出目录下的实际路径（保持 .md/.txt 后缀；E19）。

        目录走 `self.output_dir()`（历史读/删与识别落盘必须同一个目录）。
        """
        safe = self._sanitize_name(Path(name).name)
        if not safe.lower().endswith((".md", ".txt")):
            safe += ".md"
        return self.output_dir() / safe

    @staticmethod
    def _recycle_file(p: Path) -> bool:
        """删除到回收站（优先）；失败回退直接删除。"""
        try:
            try:
                from send2trash import send2trash
                send2trash(str(p))
                return True
            except ImportError:
                pass
            # PowerShell VisualBasic 删除到回收站（免第三方依赖）；
            # 文件名单引号翻倍转义，防注入 / 提前闭合字符串
            ps = ("Add-Type -AssemblyName Microsoft.VisualBasic; "
                  f"[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile("
                  f"'{str(p).replace(chr(39), chr(39) * 2)}', "
                  f"'OnlyErrorDialogs', 'SendToRecycleBin')")
            subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, timeout=30)
            return not p.exists()
        except Exception:
            p.unlink(missing_ok=True)
            return False

    # 本程序生成的资源文件名（page{N}_img{K}.png）；回退到永久删除前用它确认
    # 目录里只有我们自己的产物，绝不 rmtree 用户手工放进去的东西
    _OWNED_ASSET_RE = re.compile(r"^page\d+_img\d+\.png(\.tmp)?$")

    @classmethod
    def _recycle_dir(cls, p: Path) -> bool:
        """目录删除到回收站（优先）。

        回收站这条路失败（超时 / 没有 PowerShell / send2trash 异常）时，**只有**
        目录里全是本程序生成的 `pageN_imgK.png` 才回退永久删除——这些都是可
        重新识别再生的产物；目录里有任何别的文件就原样留着、返回 False。
        """
        try:
            try:
                from send2trash import send2trash
                send2trash(str(p))
                return True
            except ImportError:
                pass
            ps = ("Add-Type -AssemblyName Microsoft.VisualBasic; "
                  f"[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory("
                  f"'{str(p).replace(chr(39), chr(39) * 2)}', "
                  f"'OnlyErrorDialogs', 'SendToRecycleBin')")
            subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, timeout=30)
            return not p.exists()
        except Exception:
            try:
                entries = list(p.iterdir())
            except OSError:
                return False
            if entries and all(cls._OWNED_ASSET_RE.match(e.name) for e in entries):
                shutil.rmtree(p, ignore_errors=True)
            return False

    # ── E15：结果里的图片资源（GUI 预览用）────────────────────────
    def read_output_asset(self, rel: str) -> tuple[bytes, str]:
        """读输出目录下的一张图片，返回 (字节, MIME)。不在目录内/非图片/过大
        → FileNotFoundError（server 转 404）。

        Markdown 里是相对输出目录的链接（`<stem>_assets/page1_img1.png`），
        预览时前端把它转成 `/api/output-asset?path=…`。安全边界与
        history-read 同级：resolve 后必须仍在输出目录内（符号链接/目录联接
        一律跳出即拒绝），后缀只认图片，单文件 ≤ MAX_ASSET_BYTES。
        """
        base = self.output_dir().resolve()
        rel = str(rel or "")
        if not rel or "\x00" in rel:
            raise FileNotFoundError("empty path")
        # 绝对路径 / 盘符 / UNC 一律在 resolve **之前**拒绝：`base / "\\\\host\\share"`
        # 的结果就是那个 UNC 路径本身，resolve() 会先去碰网络（NTLM 外泄面）
        # 再谈边界；跨站 <img> 的 GET 不带 Origin，能过 Host 校验。
        if (os.path.isabs(rel) or PureWindowsPath(rel).drive
                or rel.startswith(("\\\\", "//")) or rel.startswith("/")):
            raise FileNotFoundError("absolute path")
        try:
            target = (base / rel).resolve()
            target.relative_to(base)
        except (OSError, ValueError, RuntimeError) as e:
            raise FileNotFoundError("outside output dir") from e
        try:
            if not target.is_file() or target.suffix.lower() not in _ASSET_IMAGE_MIME:
                raise FileNotFoundError("not an image asset")
            if target.stat().st_size > MAX_ASSET_BYTES:
                raise FileNotFoundError("asset too large")
            return target.read_bytes(), _ASSET_IMAGE_MIME[target.suffix.lower()]
        except OSError as e:                      # 被锁 / 刚被删
            raise FileNotFoundError("unreadable") from e

    # ── E20：历史缩略图 ────────────────────────────────────────
    def _thumbs_enabled(self) -> bool:
        try:
            return bool(self._settings_raw().get("historyThumbs", True))
        except Exception:
            return False

    def _thumb_candidates(self, stem: str) -> list[Path]:
        """某条结果可能的缩略图路径（.jpg / .png 两种格式各一）。"""
        d = self.output_dir() / THUMB_DIRNAME
        return [d / f"{stem}.jpg", d / f"{stem}.png"]

    def _thumb_existing(self, stem: str) -> Path | None:
        for c in self._thumb_candidates(stem):
            if c.is_file():
                return c
        return None

    def _maybe_save_thumbnail(self, source: Path, out_path: Path) -> Path | None:
        """给一份刚落盘的结果生成源图首页缩略图（.thumbs/<stem>.jpg|png）。

        只对会进历史列表的 .md/.txt 做；设置 historyThumbs 关闭时删掉旧缩略图
        （同名重跑的情况）。**任何失败都静默**（记一行日志），识别结果不受
        影响。PDF 首页按引擎允许的最低 72 dpi 渲染（A4≈595×842 px，36 会被
        `_normalize_dpi` 夹回 72）再缩到 ≤160；图片按 EXIF 转正。
        """
        if out_path.suffix.lower() not in (".md", ".txt"):
            return None
        stem = out_path.stem
        old = self._thumb_existing(stem)
        if not self._thumbs_enabled():
            if old is not None:
                try:
                    old.unlink(missing_ok=True)
                except OSError:
                    pass
            return None
        try:
            from PIL import Image, ImageOps   # 懒导入：模块导入期不依赖 PIL
            img = self._first_page_image(source)
            if img is None:
                return None
            with img:
                img = ImageOps.exif_transpose(img)      # 手机照片方向转正
                has_alpha = (img.mode in ("RGBA", "LA")
                             or (img.mode == "P" and "transparency" in img.info))
                img = img.convert("RGBA" if has_alpha else "RGB")
                img.thumbnail(THUMB_SIZE)
                d = self.output_dir() / THUMB_DIRNAME
                d.mkdir(parents=True, exist_ok=True)
                ext = ".png" if has_alpha else ".jpg"
                target = d / f"{stem}{ext}"
                stale = d / f"{stem}{'.jpg' if ext == '.png' else '.png'}"
                tmp = target.with_name(target.name + ".tmp")
                if ext == ".png":
                    img.save(tmp, "PNG")
                else:
                    img.save(tmp, "JPEG", quality=82, optimize=True)
                os.replace(tmp, target)
                try:
                    stale.unlink(missing_ok=True)   # 同名旧缩略图换了格式
                except OSError:
                    pass
                return target
        except Exception as e:
            log_warn(f"缩略图生成失败（{getattr(source, 'name', source)}）："
                     f"{type(e).__name__}: {e}")
            return None

    @staticmethod
    def _first_page_image(source: Path):
        """源图首页：图片直接打开；PDF 首页低分辨率渲染（缺 pymupdf → None）。"""
        source = Path(source)
        if source.suffix.lower() == ".pdf":
            from ocr_engine import OcrEngine
            return OcrEngine.pdf_render_page(source, 1, dpi=72)
        from PIL import Image
        return Image.open(source)

    def history_thumb(self, name: str) -> tuple[bytes, str] | None:
        """历史条目的缩略图字节；没有 / 设置已关闭 → None（server 回 404）。"""
        if not self._thumbs_enabled():
            return None
        p = self._history_path(name)
        thumb = self._thumb_existing(p.stem)
        if thumb is None:
            return None
        try:
            data = thumb.read_bytes()
        except OSError:
            return None
        return data, _ASSET_IMAGE_MIME.get(thumb.suffix.lower(), "image/jpeg")

    # ── Python 解释器切换（源码运行；issue #2）────────────────
    @staticmethod
    def normalize_python_path(raw: str) -> str:
        """用户输入 → python.exe 绝对路径。接受 exe 或 venv 根目录。

        目录形式自动补 Scripts\\python.exe（Windows）/ bin/python（其他）；
        路径不存在抛 EngineError，由调用方转成界面提示。
        """
        raw = (raw or "").strip().strip('"')
        if not raw:
            return ""
        p = Path(os.path.expandvars(raw)).expanduser()
        if not p.exists():
            raise EngineError(tr("py.pathMissing", path=str(p)))
        if p.is_dir():
            exe = p / ("Scripts/python.exe" if sys.platform == "win32"
                       else "bin/python")
            if not exe.is_file():
                raise EngineError(tr("py.notVenvDir", path=str(p)))
            p = exe
        return str(p.resolve())

    def probe_python(self, raw: str) -> dict:
        """隔离探测目标解释器：版本 + torch/CUDA + transformers + pywebview。

        子进程用 -I（隔离模式）起，cwd 指向临时目录——不继承本项目目录，
        也不会误加载用户 PYTHONPATH 上的同名模块。torch 冷导入可达数十秒，
        超时放宽到 120s。返回 dict（含 error 字段＝探测失败说明）。
        """
        try:
            exe = self.normalize_python_path(raw)
        except EngineError as e:
            return {"ok": False, "path": raw, "error": str(e)}
        if not exe:
            return {"ok": False, "path": "", "error": tr("py.emptyPath")}
        cached = self._probe_cache
        if cached[0] == exe and time.time() - cached[1] < 60:
            return dict(cached[2])
        code = (
            "import json, sys\n"
            "info = {'python': sys.executable,\n"
            "         'version': sys.version.split()[0], 'ok': True}\n"
            "for m, key in (('torch', 'torch'),\n"
            "                ('transformers', 'transformers'),\n"
            "                ('webview', 'pywebview')):\n"
            "    try:\n"
            "        mod = __import__(m)\n"
            "        info[key] = getattr(mod, '__version__', '') or 'ok'\n"
            "    except Exception:\n"
            "        info[key] = ''\n"
            "try:\n"
            "    import torch\n"
            "    info['cudaBuild'] = torch.version.cuda or ''\n"
            "    info['cuda'] = bool(torch.cuda.is_available())\n"
            "    info['cudaName'] = torch.cuda.get_device_name(0) if info['cuda'] else ''\n"
            "    info['vramGb'] = round(torch.cuda.get_device_properties(0)"
            ".total_memory / 1e9, 1) if info['cuda'] else 0.0\n"
            "except Exception as e:\n"
            "    info['cuda'] = False\n"
            "    info['cudaBuild'] = ''\n"
            "    info['probeError'] = type(e).__name__ + ': ' + str(e)[:200]\n"
            "print(json.dumps(info))\n"
        )
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            r = subprocess.run(
                [exe, "-I", "-c", code], capture_output=True, timeout=120,
                creationflags=flags, cwd=tempfile.gettempdir())
        except subprocess.TimeoutExpired:
            return {"ok": False, "path": exe, "error": tr("py.probeTimeout")}
        except OSError as e:
            return {"ok": False, "path": exe, "error": str(e)}
        if r.returncode != 0:
            tail = decode_child_text(r.stderr or b"").strip()
            return {"ok": False, "path": exe,
                    "error": tr("py.probeFailed", err=tail.splitlines()[-1][:200]
                                if tail else f"exit {r.returncode}")}
        try:
            info = json.loads(decode_child_text(r.stdout)
                              .strip().splitlines()[-1])
        except Exception:
            return {"ok": False, "path": exe, "error": tr("py.probeBadOutput")}
        info["path"] = info.get("python", exe)
        # 三件套齐全才算「可用于重启」：torch（含 CUDA 与否交给界面展示）、
        # transformers、pywebview（缺了起不了原生窗口，仅降级 Edge）
        info["depsOk"] = bool(info.get("torch")) and bool(info.get("transformers"))
        self._probe_cache = (exe, time.time(), dict(info))
        return info

    def browse_file(self, start: str = "", title: str = "") -> dict:
        """原生「选择文件」对话框（选 python.exe 用）。"""
        try:
            import tkinter as tk
            from tkinter import filedialog
            if not title:
                title = tr("dlg.pickPython")
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            try:
                initial = str(start) if start and Path(start).exists() else str(BASE_DIR)
                initialfile = Path(initial).name if Path(initial).suffix.lower() == ".exe" else ""
                path = filedialog.askopenfilename(
                    title=title, initialdir=initial,
                    initialfile=initialfile,
                    filetypes=[("Python", "python*.exe"), ("EXE", "*.exe"),
                               ("All", "*.*")],
                    parent=root)
            finally:
                root.destroy()
            return {"ok": bool(path), "path": path or ""}
        except Exception as e:
            return {"ok": False, "path": "", "error": str(e)}

    def apply_python(self, raw: str) -> dict:
        """保存 pythonPath 并以目标解释器重启应用。

        raw 为空 = 恢复默认（重启回启动器选定的 venv）。重启 = 先以
        CREATE_BREAKAWAY_FROM_JOB 拉起新进程（本进程在 KILL_ON_JOB_CLOSE 的
        Job 里，新进程若继承会被连带杀掉），应答返回后再退出本进程。
        """
        if getattr(sys, "frozen", False):
            return {"ok": False, "error": tr("py.frozenUnsupported")}
        try:
            exe = self.normalize_python_path(raw)
        except EngineError as e:
            return {"ok": False, "error": str(e)}
        if exe and os.path.normcase(exe) == os.path.normcase(sys.executable) \
                and not self._settings_raw().get("pythonPath"):
            return {"ok": False, "error": tr("py.sameInterpreter")}
        # 依赖未过探测（前端「检测」按钮已跑过）也放行重启——探测是建议性
        # 前置；但这里再拦一次「torch/transformers 双缺」的明显坏选择，
        # 避免一键把应用重启进起不来的环境。
        if exe:
            probe = self.probe_python(exe)
            if not probe.get("depsOk"):
                return {"ok": False, "error": tr("py.probeNotOk", err=probe.get("error") or "")}
        self.settings.update({"pythonPath": exe})
        target = exe or os.environ.get(BASE_PYTHON_ENV, "") or sys.executable
        log_info(f"切换 Python 解释器 → {target or '(默认)'}；重启进程")
        threading.Thread(target=self._restart_into, args=(target,),
                         name="python-restart", daemon=True).start()
        return {"ok": True, "restarting": True, "pythonPath": exe}

    def _restart_into(self, target_exe: str):
        """拉起 target_exe 下的同参数新进程，然后硬退出本进程。"""
        time.sleep(0.4)                       # 让 HTTP 应答先落到前端
        argv = [target_exe] + [str(a) for a in sys.argv]
        flags = subprocess.CREATE_BREAKAWAY_FROM_JOB \
            if sys.platform == "win32" else 0
        try:
            subprocess.Popen(argv, creationflags=flags, close_fds=False)
        except OSError as e:
            # 拉不起来（多见于 Job 不容脱离）：不退出，保留当前会话；设置已
            # 落盘，下次手动重启即按新解释器走（app_webview 的 reexec 检查）。
            log_error("重启失败（新解释器进程未能启动），请手动重启应用", exc=e)
            return
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        os._exit(0)

    # ── 桌面辅助 ─────────────────────────────────────────────
    def open_output_dir(self) -> bool:
        """在资源管理器打开输出目录（E19：跟随设置；不存在先建）。"""
        try:
            out_dir = self.output_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            os.startfile(str(out_dir))   # noqa: S606
            return True
        except Exception:
            return False

    # ── E8：可搜索 PDF 导出 ──────────────────────────────────
    def export_searchable_pdf(self) -> dict:
        """把最近一次识别的 PDF 结果导出为「原文+不可见文本层」的可搜索 PDF。

        返回 {"ok": True, "path": ...} 或 {"ok": False, "error": ...}。
        只有 merged 模式、单个 PDF 输入、引擎给了 blocks 时才可用（见
        `self._last_pdf`）；输出目录跟随 E19 的 self.output_dir()，同名递增。
        """
        ctx = self._last_pdf
        if not ctx or not ctx.get("blocks"):
            return {"ok": False, "error": tr("err.pdfUnavailable")}
        try:
            _import_fitz()
        except ImportError:
            return {"ok": False, "error": tr("err.noPymupdf")}
        name = self._sanitize_name(ctx.get("name") or
                                   Path(str(ctx.get("path") or "")).stem or
                                   "result")
        try:
            out_dir = self.output_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            out = out_dir / f"{name}.pdf"
            i = 1
            while out.exists():
                out = out_dir / f"{name} ({i}).pdf"
                i += 1
            build_searchable_pdf(
                ctx["path"], ctx["blocks"], out,
                dpi=int(ctx.get("dpi") or 200),
                page_range=str(ctx.get("page_range") or ""))
        except Exception as e:
            log_error("导出可搜索 PDF 失败", exc=e)
            return {"ok": False, "error": str(e)[:300]}
        return {"ok": True, "path": str(out)}

    # ── E9/E10：docx / xlsx 导出（只在响应里回字节，不写盘）──────────
    def export_office(self, fmt: str) -> dict:
        """把最近一次识别的 blocks 导出为 docx/xlsx，**字节只随响应返回**。

        契约：成功 → {"ok": True, "name": "<净化名>.<ext>", "data_b64": ...}
        （base64 供前端用保存对话框下载，不落盘，避免和「自动保存」重复写）；
        失败 → {"ok": False, "error": tr("err.officeUnavailable")}；xlsx 没有
        可导出表格 → {"ok": False, "error": tr("err.officeNoTable")}。
        fmt 只接受 docx/xlsx（其它一律按「不可用」返回，不抛异常）。
        """
        fmt_norm = str(fmt or "").strip().lower()
        if fmt_norm not in _OFFICE_FORMATS:
            return {"ok": False, "error": tr("err.officeUnavailable")}
        ctx = self._last_result
        if not ctx or not ctx.get("blocks"):
            return {"ok": False, "error": tr("err.officeUnavailable")}
        try:
            mod = _office_export()
            if fmt_norm == "docx":
                data = mod.docx_bytes(ctx["blocks"],
                                      title=str(ctx.get("name") or ""))
            else:
                data = mod.xlsx_bytes(ctx["blocks"],
                                      name=str(ctx.get("name") or ""))
        except ValueError as e:
            if fmt_norm == "xlsx" and "no tables" in str(e).lower():
                return {"ok": False, "error": tr("err.officeNoTable")}
            log_error(f"导出 {fmt_norm} 失败", exc=e)
            return {"ok": False, "error": tr("err.officeUnavailable")}
        except Exception as e:                   # 模块缺失/生成异常
            log_error(f"导出 {fmt_norm} 失败", exc=e)
            return {"ok": False, "error": tr("err.officeUnavailable")}
        if not isinstance(data, (bytes, bytearray)) or not data:
            return {"ok": False, "error": tr("err.officeUnavailable")}
        name = self._sanitize_name(ctx.get("name") or "result")
        return {"ok": True,
                "name": f"{name}.{fmt_norm}",
                "data_b64": base64.b64encode(bytes(data)).decode("ascii")}

    def browse_folder(self, start: str = "", title: str = "") -> dict:
        try:
            import tkinter as tk
            from tkinter import filedialog
            if not title:
                title = tr("dlg.pickFolder")
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            try:
                start_dir = start if start and Path(start).exists() else str(BASE_DIR)
                path = filedialog.askdirectory(
                    title=title, initialdir=start_dir, parent=root)
            finally:
                root.destroy()
            return {"ok": bool(path), "path": path or ""}
        except Exception as e:
            return {"ok": False, "path": "", "error": str(e)}

    # ── E18：异步识别任务（POST /api/jobs → GET /api/jobs/{id}）───────────
    # 给脚本/自动化用：HTTP 请求立刻返回 jobId，识别在后台线程跑，调用方轮询。
    # 互斥语义与同步接口一致——同一时刻只有一个识别；已有任务（含另一个
    # job）在跑时**不排队**，直接 BusyError（HTTP 409）。
    def start_job(self, opts: dict) -> dict:
        """登记并启动一个异步识别任务。返回 {"ok": True, "job": 摘要}。

        opts 与 recognize() 同构（{paths, names, name, prompt, mode}），路径
        校验由调用方（server）先做。忙时抛 BusyError（409），不排队。
        """
        with self._job_lock:
            if self._job_running is not None or self.has_running_tasks():
                raise BusyError(tr("err.busy"))
            job_id = secrets.token_hex(6)
            job = {"id": job_id, "name": str((opts or {}).get("name") or ""),
                   "createdAt": time.time(), "startedAt": None,
                   "finishedAt": None, "progress": {"pct": 0, "status": ""},
                   "result": None, "error": None, "cancelRequested": False,
                   "status": "running"}
            self._jobs[job_id] = job
            self._job_running = job_id
        try:
            threading.Thread(target=self._job_worker, args=(job_id, dict(opts or {})),
                             name=f"ocr-job-{job_id}", daemon=True).start()
        except BaseException:
            # 线程都起不来（罕见：解释器正在关闭 / 资源耗尽）：不能把 _job_running
            # 留在「永远在跑」，否则之后每个 POST /api/jobs 都 409 直到重启
            with self._job_lock:
                self._jobs.pop(job_id, None)
                self._job_running = None
            raise
        return {"ok": True, "job": self.job_view(job, with_result=False)}

    def _job_finish_locked(self, job: dict, status: str, error=None):
        """在 _job_lock 内原子地收尾：状态、结束时间、_job_running 一起翻。"""
        if job["status"] != "running":
            return
        job["status"] = status
        job["error"] = error
        job["finishedAt"] = time.time()
        if self._job_running == job["id"]:
            self._job_running = None

    def _job_worker(self, job_id: str, opts: dict):
        job = self._jobs.get(job_id)
        if job is None:                                   # pragma: no cover
            with self._job_lock:
                if self._job_running == job_id:
                    self._job_running = None
            return
        job["startedAt"] = time.time()

        def _cb(pct, status):
            job["progress"] = {"pct": pct, "status": status}
            # 取消竞态：recognize() 进门会 clear() 共享的 cancel_event，若取消请求
            # 落在那之前就会被吞掉。这里在每次进度回调时把「已请求取消」重新
            # 置回去——引擎的第一次回调在首组推理之前，所以仍能免掉一次白跑。
            if job.get("cancelRequested"):
                self.cancel_event.set()
            # 独立事件名：GUI 不订阅，进度条不会被后台任务「点亮」后忘掉收起
            self._emit("job-progress", {"jobId": job_id, "pct": pct,
                                        "status": status})
        try:
            res = self.recognize(opts, progress_cb=_cb)
            job["result"] = res
            with self._job_lock:
                self._job_finish_locked(
                    job, "cancelled" if res.get("cancelled") else "done")
        except BaseException as e:                        # 409/护栏/推理错误/意外
            with self._job_lock:
                self._job_finish_locked(job, "error",
                                        (str(e) or type(e).__name__)[:2000])
        finally:
            with self._job_lock:
                self._job_finish_locked(job, "error", "worker exited")
                self._evict_jobs_locked()

    def _evict_jobs_locked(self):
        """只保留最近 MAX_JOBS 个已结束任务（结果可能很大，必须有界）。"""
        finished = sorted((j for j in self._jobs.values()
                           if j["status"] != "running"),
                          key=lambda j: j["finishedAt"] or 0)
        if len(finished) > MAX_JOBS:
            for j in finished[:-MAX_JOBS]:
                self._jobs.pop(j["id"], None)

    @staticmethod
    def job_view(job: dict, with_result: bool = True) -> dict:
        """任务的对外视图：摘要在前；with_result=False 时只报结果规模，不带正文。"""
        out = {"id": job["id"], "status": job["status"], "name": job["name"],
               "createdAt": job["createdAt"], "startedAt": job["startedAt"],
               "finishedAt": job["finishedAt"], "progress": dict(job["progress"]),
               "error": job["error"],
               "cancelRequested": bool(job.get("cancelRequested"))}
        res = job.get("result")
        if isinstance(res, dict):
            out["resultAvailable"] = True
            out["pages"] = len(res.get("pages") or [])
            out["outPath"] = res.get("outPath") or ""
            if res.get("mode") == "batch":
                out["done"] = res.get("done")
                out["total"] = res.get("total")
        else:
            out["resultAvailable"] = False
        if with_result:
            out["result"] = res
        return out

    def get_job(self, job_id: str, with_result: bool = True) -> dict | None:
        job = self._jobs.get(str(job_id or ""))
        return self.job_view(job, with_result) if job else None

    def list_jobs(self) -> list[dict]:
        return [self.job_view(j, with_result=False)
                for j in sorted(self._jobs.values(), key=lambda j: j["createdAt"])]

    def cancel_job(self, job_id: str) -> bool:
        """请求取消任务（与 GUI 的「取消」同一事件）；不存在/已结束 → False。

        同时记下 cancelRequested：recognize() 进门会 clear() 共享事件，工作线程
        的进度回调看到该标记会把事件重新置上（见 _job_worker._cb）。
        """
        with self._job_lock:
            job = self._jobs.get(str(job_id or ""))
            if job is None or job["status"] != "running":
                return False
            job["cancelRequested"] = True
        self.cancel_event.set()
        return True

    # 关窗确认（app_webview 的 closing 用）
    def cancel_all(self):
        try:
            self.cancel_event.set()
        except Exception:
            pass
