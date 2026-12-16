"""app_webview.py — OCRMiniTool 桌面启动器（本机 HTTP server + 原生 WebView2 窗口）

与 STTMiniTool 同一架构：pywebview 只加载本机网址（不用 js_api，规避
pythonnet 序列化递归），前端经 HTTP/SSE 与 server 通讯。WebView2 不可用时
fallback：系统 Edge --app 无痕窗口 → 默认浏览器。

启动顺序：起本机 server（只绑 127.0.0.1）→ 模型已下载则背景自动加载 →
开原生窗口。
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
import time
import webbrowser
from ctypes import wintypes
from pathlib import Path

from i18n import tr
from proc_guard import setup_kill_on_close_job
from webview_backend import reexec_if_custom_python
from webview_server import WebViewServer

APP_NAME = "OCR MiniTool"     # main() 里按 settings.json 的 lang 经 i18n 重设
WIN_W, WIN_H = 1024, 720
MIN_W, MIN_H = 900, 640
PORT_ENV = "OCRMT_PORT"       # 固定端口的另一来源（给不便改快捷方式的场景）


def parse_port(argv=None, env=None) -> int:
    """本机 HTTP 端口（E18）：`--port N` / `--port=N` > 环境变量 OCRMT_PORT > 0。

    0 = 随机端口（旧行为，默认）。取值必须落在 0..65535；非法/越界 → 0 并打一行
    提示——端口参数是给第三方集成用的便利，绝不能因为它让应用起不来。
    固定端口被别的进程占用时 WebViewServer.start() 会退回随机端口（见那里）。
    纯函数：argv/env 都可注入，便于单测。
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    environ = os.environ if env is None else env
    raw, i = "", 0
    while i < len(argv):
        a = str(argv[i])
        if a == "--port" and i + 1 < len(argv):
            raw, i = str(argv[i + 1]), i + 2
            continue
        if a.startswith("--port="):
            raw = a[len("--port="):].strip()
        i += 1
    raw = raw.strip() or str(environ.get(PORT_ENV, "") or "").strip()
    if not raw:
        return 0
    try:
        n = int(raw, 10)
    except ValueError:
        print(f"[OCR MiniTool] 端口参数无效：{raw!r}（应为 0..65535 的整数），改用随机端口")
        return 0
    if 0 <= n <= 65535:
        return n
    print(f"[OCR MiniTool] 端口超出范围：{n}（应为 0..65535），改用随机端口")
    return 0


def _log(level: str, msg: str) -> None:
    """applog 兜底调用：import 或写日志任何异常都不得影响启动与窗口。"""
    try:
        import applog
        fn = applog.log_warn if level == "warn" else applog.log_info
        fn(msg)
    except Exception:
        pass


def _log_startup(extra: str = "") -> None:
    """写启动 header（版本/pid/python/frozen/平台/cwd）；同样绝不抛。"""
    try:
        import applog
        applog.log_startup(extra)
    except Exception:
        pass


# ════════════════════════════════════════════════════════
# 屏幕适配：启动时按工作区收敛窗口尺寸（与 STTMiniTool 同一套实现）
# ════════════════════════════════════════════════════════
_SPI_GETWORKAREA = 0x0030
_BOTTOM_MARGIN = 8


def _workarea_logical() -> tuple[int, int, int, int]:
    """主屏工作区（任务栏以外），逻辑像素，回 (x, y, w, h)。"""
    if sys.platform != "win32":
        return (0, 0, 0, 0)
    try:
        from ctypes import wintypes
        u = ctypes.windll.user32
        rect = wintypes.RECT()
        if not u.SystemParametersInfoW(_SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
            return (0, 0, 0, 0)
        return (rect.left, rect.top,
                rect.right - rect.left,
                max(0, (rect.bottom - rect.top) - _BOTTOM_MARGIN))
    except Exception:
        return (0, 0, 0, 0)


def fit_window_to_screen(w: int, h: int, min_w: int, min_h: int):
    wa_x, wa_y, wa_w, wa_h = _workarea_logical()
    if wa_w > 0 and wa_h > 0:
        w, h = min(w, wa_w), min(h, wa_h)
        min_w, min_h = min(min_w, w), min(min_h, h)
        x = wa_x + max(0, (wa_w - w) // 2)
        y = wa_y + max(0, (wa_h - h) // 2)
    else:
        x = y = None
    return x, y, w, h, min_w, min_h


# ════════════════════════════════════════════════════════
# 标题栏配色 + 窗口图标（与 STTMiniTool 同一套 Win32 手法）
# ════════════════════════════════════════════════════════
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36
_COLOR_WHITE = 0x00FFFFFF
_COLOR_BLACK = 0x00000000
_COLOR_DARK_BG = 0x00261D1E      # COLORREF 0x00BBGGRR ← #1E1D26

_initial_theme = "light"
_BACKEND_REF = [None]


def _os_dark() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            v, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
            return v == 0
    except Exception:
        return False


def _resolve_dark(theme: str) -> bool:
    if theme == "dark":
        return True
    if theme == "light":
        return False
    return _os_dark()


def _set_titlebar(hwnd: int, dark: bool) -> bool:
    if not hwnd or sys.platform != "win32":
        return False
    try:
        dwm = ctypes.windll.dwmapi
    except Exception:
        return False

    def _set(attr: int, value: int) -> int:
        v = ctypes.c_int(value)
        return dwm.DwmSetWindowAttribute(
            wintypes_hwnd(hwnd), attr, ctypes.byref(v), ctypes.sizeof(v))

    cap = _COLOR_DARK_BG if dark else _COLOR_WHITE
    txt = _COLOR_WHITE if dark else _COLOR_BLACK
    ok = False
    try:
        _set(_DWMWA_USE_IMMERSIVE_DARK_MODE, 1 if dark else 0)
    except Exception:
        pass
    try:
        if _set(_DWMWA_CAPTION_COLOR, cap) == 0:
            ok = True
        _set(_DWMWA_TEXT_COLOR, txt)
    except Exception:
        pass
    return ok


def apply_titlebar_theme(theme: str):
    dark = _resolve_dark(theme or "light")
    hwnd = _find_app_hwnd()
    if hwnd:
        _set_titlebar(hwnd, dark)


def wintypes_hwnd(hwnd: int):
    return ctypes.c_void_p(int(hwnd))


def _find_app_hwnd() -> int:
    if sys.platform != "win32":
        return 0
    try:
        return int(ctypes.windll.user32.FindWindowW(None, APP_NAME) or 0)
    except Exception:
        return 0


# ════════════════════════════════════════════════════════
# 单实例：命名互斥 + 聚焦旧窗口
# ════════════════════════════════════════════════════════
_SINGLE_INSTANCE_MUTEX = "Local\\OCRMiniTool.SingleInstance"
_MUTEX_HANDLE = None


def _focus_existing_window() -> bool:
    """把已在运行的窗口拉到前台（找不到/失败静默返回 False）。"""
    if sys.platform != "win32":
        return False
    try:
        u = ctypes.windll.user32
        titles = [APP_NAME]
        try:
            titles.append(tr("app.name"))
        except Exception:
            pass
        for title in titles:
            if not title:
                continue
            hwnd = int(u.FindWindowW(None, title) or 0)
            if hwnd:
                u.ShowWindow(hwnd, 9)          # SW_RESTORE
                u.SetForegroundWindow(hwnd)
                return True
    except Exception:
        pass
    return False


def acquire_single_instance() -> bool:
    """Win32 命名互斥：True＝本进程是唯一实例（或无法判定，静默放行）。

    False＝已有实例在运行（已尝试聚焦旧窗口，调用方应退出）。
    **任何**失败（非 Windows／无权限／API 异常）都返回 True——绝不能因为
    单实例检测把应用卡在起不来的状态。
    """
    global _MUTEX_HANDLE
    if sys.platform != "win32" or _MUTEX_HANDLE is not None:
        return True
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL,
                                     wintypes.LPCWSTR]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.CreateMutexW(None, True, _SINGLE_INSTANCE_MUTEX)
        already = ctypes.get_last_error() == 183        # ERROR_ALREADY_EXISTS
        if not handle:
            return True                                 # 权限等原因拿不到 → 放行
        if already:
            try:
                k32.CloseHandle(handle)
            except Exception:
                pass
            _focus_existing_window()
            return False
        _MUTEX_HANDLE = handle
        return True
    except Exception:
        return True


def release_single_instance():
    """释放互斥（正常退出由进程结束自动释放，这里供测试/复用）。"""
    global _MUTEX_HANDLE
    if _MUTEX_HANDLE is None:
        return
    try:
        ctypes.windll.kernel32.CloseHandle(_MUTEX_HANDLE)
    except Exception:
        pass
    _MUTEX_HANDLE = None


_APP_USER_MODEL_ID = "OCRMiniTool"
_WM_SETICON = 0x0080
_ICON_SMALL, _ICON_BIG = 0, 1
_IMAGE_ICON = 1
_LR_LOADFROMFILE, _LR_DEFAULTSIZE = 0x00000010, 0x00000040


def set_app_user_model_id():
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(_APP_USER_MODEL_ID)
    except Exception:
        pass


def _resolve_icon_path() -> Path | None:
    cands = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cands.append(Path(meipass) / "icon.ico")
        cands.append(Path(sys.executable).parent / "icon.ico")
    cands.append(Path(__file__).resolve().parent / "assets" / "icon.ico")
    for c in cands:
        if c and c.exists():
            return c
    return None


def _set_window_icon(hwnd: int, ico: Path) -> bool:
    if not hwnd or sys.platform != "win32":
        return False
    try:
        u = ctypes.windll.user32
        u.LoadImageW.restype = wintypes.HANDLE
        u.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                                 ctypes.c_int, ctypes.c_int, wintypes.UINT]
        u.SendMessageW.restype = ctypes.c_ssize_t
        u.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                   wintypes.WPARAM, wintypes.LPARAM]
        path = str(ico)
        big = u.LoadImageW(None, path, _IMAGE_ICON, 0, 0,
                           _LR_LOADFROMFILE | _LR_DEFAULTSIZE)
        small = u.LoadImageW(None, path, _IMAGE_ICON, 16, 16, _LR_LOADFROMFILE)
        h = wintypes_hwnd(hwnd)
        if big:
            u.SendMessageW(h, _WM_SETICON, _ICON_BIG, big)
        if small:
            u.SendMessageW(h, _WM_SETICON, _ICON_SMALL, small)
        return bool(big or small)
    except Exception:
        return False


def _decorate_window_async():
    ico = _resolve_icon_path()
    dark = _resolve_dark(_initial_theme)

    def worker():
        themed = False
        iconed = ico is None
        for _ in range(40):
            hwnd = _find_app_hwnd()
            if hwnd:
                if not themed:
                    themed = _set_titlebar(hwnd, dark)
                if not iconed:
                    iconed = _set_window_icon(hwnd, ico)
                if themed and iconed:
                    return
            time.sleep(0.15)
    threading.Thread(target=worker, name="window-decorate", daemon=True).start()


# ════════════════════════════════════════════════════════
# WebView2 Runtime 检测（缺失时 pywebview 会卡空白窗，须提前绕开）
# ════════════════════════════════════════════════════════
_WEBVIEW2_CLIENT = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"


def webview2_available() -> bool:
    if sys.platform != "win32":
        return False
    import winreg
    for hive, path in (
        (winreg.HKEY_LOCAL_MACHINE,
         rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_CLIENT}"),
        (winreg.HKEY_LOCAL_MACHINE,
         rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_CLIENT}"),
        (winreg.HKEY_CURRENT_USER,
         rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_CLIENT}"),
    ):
        try:
            with winreg.OpenKey(hive, path) as k:
                pv, _ = winreg.QueryValueEx(k, "pv")
                if pv and pv not in ("", "0.0.0.0"):
                    return True
        except OSError:
            continue
    return False


# ════════════════════════════════════════════════════════
# 原生窗口 / Edge fallback
# ════════════════════════════════════════════════════════
def _confirm_quit_with_task(label: str) -> bool:
    if sys.platform != "win32":
        return True
    import ctypes as _ct
    MB_OKCANCEL, MB_ICONWARNING = 0x1, 0x30
    msg = tr("dlg.quitBody", label=label)
    r = _ct.windll.user32.MessageBoxW(0, msg, APP_NAME, MB_OKCANCEL | MB_ICONWARNING)
    return r == 1


def _autoload_model_when_ready(srv) -> None:
    """窗口出来之后再自动加载模型（真机实测：加载抢在建窗之前会把窗口拖到 20s）。

    模型已下载 + 推理引擎就绪才自动加载；否则停在模型页让用户补齐缺的那块。
    任何异常都不该影响窗口可用性，因此整体吞掉。
    """
    try:
        if srv.backend.model_files_present() and srv.backend.env_ready():
            from applog import log_model
            log_model("自动加载：模型与推理引擎就绪，开始后台加载")
            srv.backend.start_load()
        else:
            print(f"[{APP_NAME}] 模型或推理引擎组件未就绪 → 等使用者在模型页下载。")
    except Exception:
        pass


def run_native_window(url: str, on_start=None) -> bool:
    try:
        import webview
    except Exception as e:
        _log("warn", f"pywebview 不可用，改用 Edge：{e}")
        return False
    try:
        try:
            webview.settings['ALLOW_DOWNLOADS'] = True
        except Exception:
            pass
        x, y, w, h, mn_w, mn_h = fit_window_to_screen(WIN_W, WIN_H, MIN_W, MIN_H)
        window = webview.create_window(
            APP_NAME, url=url,
            x=x, y=y, width=w, height=h, min_size=(mn_w, mn_h),
        )

        def _on_closing():
            backend = _BACKEND_REF[0]
            if backend is None or not backend.has_running_tasks():
                return True
            if not _confirm_quit_with_task(backend.running_task_label()):
                return False
            try:
                backend.cancel_all()
            except Exception:
                pass
            return True

        window.events.closing += _on_closing
        _decorate_window_async()
        _log("info", f"原生 WebView2 窗口已创建：{url}")
        # 回调在 GUI 线程之外的新线程里跑：窗口先可见，再开始吃 CPU 加载
        webview.start(on_start) if on_start else webview.start()
        return True
    except Exception as e:
        print(f"[{APP_NAME}] 原生窗口失败，改用 Edge：{e}")
        _log("warn", f"原生窗口失败，改用 Edge：{e}")
        return False


def _find_edge() -> str | None:
    for c in [
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Edge/Application/msedge.exe",
    ]:
        if c and Path(c).is_file():
            return str(c)
    return None


def _profile_dir() -> str:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "OCRMiniTool" / "edge-profile"
    base.mkdir(parents=True, exist_ok=True)
    return str(base)


def open_edge_app(url: str) -> subprocess.Popen | None:
    edge = _find_edge()
    if edge:
        _, _, w, h, _, _ = fit_window_to_screen(WIN_W, WIN_H, MIN_W, MIN_H)
        args = [
            edge, f"--app={url}", "--inprivate",
            f"--user-data-dir={_profile_dir()}",
            f"--window-size={w},{h}",
            "--no-first-run", "--no-default-browser-check", "--disable-sync",
            "--disable-background-networking",
            "--disable-features=msImplicitSignin,msEdgeSyncEnabled,msEdgeWelcomePage,EdgeFollowEnabled",
        ]
        flags = 0x08000000 if sys.platform == "win32" else 0
        try:
            proc = subprocess.Popen(args, creationflags=flags)
            _decorate_window_async()
            _log("info", f"使用 Edge --app 窗口：{url}")
            return proc
        except Exception as e:
            _log("warn", f"Edge --app 启动失败，回退默认浏览器：{e}")
    else:
        _log("warn", "未找到 Edge，回退默认浏览器")
    webbrowser.open(url)
    return None


def main():
    # ── MOTW 自清（onedir 发行版必需，必须最先执行）─────────────────────
    #   发行 zip 解压时 Zone.Identifier 落到 _internal 的每个 DLL，.NET 拒载
    #   带 MOTW 的程序集 → pythonnet/clr 失败、pywebview 静默回退 Edge。
    #   onefile 时代 DLL 运行时解压到 %TEMP% 无 MOTW 天然免疫；onedir 改为
    #   启动自清（详见 motw_unblock；与 run.bat 记的低完整性标签是两回事）。
    #   放 main() 第一行、reexec 之前——重挂出的新进程会再跑一遍 main()，
    #   幂等无害。
    try:
        from motw_unblock import unblock_app_files
        unblock_app_files()
    except Exception:
        pass

    # 启动头（C11）：版本/pid/python/frozen/平台/cwd。放在 reexec 之前，
    # 这样"按设置里的解释器重挂"前后两个进程都会各留一行，便于对照。
    _log_startup()

    # 设置里指定了自定义 Python 解释器 → 先重挂再干别的（此时还没起 server、
    # 没自动加载模型，本进程拉起新进程后即刻退出）。
    reexec_if_custom_python()

    # 单实例：已有实例在跑 → 聚焦旧窗口并退出。绝不能双开：两个进程会各自
    # 自动加载模型（显存翻倍）、同写 outputs/ 与 settings.json、同时下载模型。
    # 检测失败静默放行（acquire_single_instance 内部已兜住所有异常）。
    if not acquire_single_instance():
        print("[OCR MiniTool] 已在运行，已切换到现有窗口。")
        return

    # UTF-8 模式：避免简中 Windows（GBK）控制台 print 中文/符号出错
    os.environ.setdefault("PYTHONUTF8", "1")

    setup_kill_on_close_job()
    set_app_user_model_id()

    # E18：--port / OCRMT_PORT 固定端口（0 = 随机，旧行为）
    port = parse_port()
    srv = WebViewServer(host="127.0.0.1", port=port)
    srv.start()
    if port and srv.port != port:
        _log("warn", f"请求的端口 {port} 不可用，实际使用 {srv.port}")
    _BACKEND_REF[0] = srv.backend
    _log("info", f"服务已启动：{srv.url}")

    # 窗口标题/退出弹窗按 settings.json 的语言（WebBackend 构造时已 set_lang）
    global APP_NAME
    try:
        APP_NAME = tr("app.name")
    except Exception:
        pass

    global _initial_theme
    try:
        _initial_theme = srv.backend.persisted_theme()
        srv.backend.set_theme_callback(apply_titlebar_theme)
    except Exception:
        pass

    url = srv.url
    print(f"[{APP_NAME}] {url}")

    has_wv2 = webview2_available()
    if not has_wv2:
        print(f"[{APP_NAME}] 未检测到 WebView2 Runtime，改用 Edge --app 窗口。")
        _log("warn", "未检测到 WebView2 Runtime，改用 Edge --app 窗口")
    native_url = url + ("&" if "?" in url else "?") + "native=1"
    native_ok = has_wv2 and run_native_window(
        native_url, on_start=lambda: _autoload_model_when_ready(srv))
    try:
        if not native_ok:
            proc = open_edge_app(url)
            threading.Thread(
                target=lambda: (time.sleep(2.0),
                                _autoload_model_when_ready(srv)),
                name="autoload", daemon=True).start()
            if proc is not None:
                proc.wait()
            else:
                threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        # 退出前给任务最多 2s 收尾（取消 + 有界等待）：下载因此留下可续传
        # 残档、识别不静默丢结果。随后仍走 os._exit（原因见下方注释）。
        try:
            srv.backend.cancel_all()
            srv.backend.wait_for_tasks(2.0)
        except Exception:
            pass
        # os._exit：跳过 atexit/GC/DLL 卸载（torch 常驻资源清理可能卡死成
        # 僵尸进程），由 OS 直接回收；Job handle 关闭连带终止残余子进程。
        try:
            srv.stop()
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(0)


if __name__ == "__main__":
    main()
