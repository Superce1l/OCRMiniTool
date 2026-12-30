"""make_icon.py — 生成应用图标（icon.png / icon_256.png / icon.ico / favicon.png）

与 webview/index.html 顶栏品牌标记同一几何（设计系统「仪器台」）：石墨圆角底 +
取景框四角 + 三行文字，最上一行冷光青——「结构 = 墨色，活动 = 冷光」。
用 Pillow 直接绘制（超采样后缩放），无需外部 SVG 转换器。

用法：python assets/make_icon.py
"""
from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw

# 与 css/app.css 的 token 同值
BASE = (46, 50, 56)          # 石墨底（比 --bg-4 #24272C 略亮，深色任务栏上也看得出轮廓）
INK = (236, 238, 241)        # --ink：四角与文字行
SIGNAL = (125, 213, 242)     # --signal：正在被「读到」的那一行


def _line(d: ImageDraw.ImageDraw, x0, y0, x1, y1, color, w):
    """圆头粗线（两端各补一个圆，等价 stroke-linecap: round）。"""
    d.line([(x0, y0), (x1, y1)], fill=color, width=w)
    r = w / 2
    for (px, py) in ((x0, y0), (x1, y1)):
        d.ellipse([px - r, py - r, px + r, py + r], fill=color)


def draw_icon(size: int, ss: int = 4) -> Image.Image:
    """以 48 单位网格绘制，先按 ss 倍超采样再缩到 size。"""
    big = size * ss
    s = big / 48.0
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # 圆角石墨底板
    d.rounded_rectangle([2 * s, 2 * s, 46 * s, 46 * s], radius=11 * s, fill=BASE)

    w = round(3 * s)
    # 取景框四角（内缩 11，臂长 8）
    for (cx, cy, dx, dy) in ((11, 11, 1, 1), (37, 11, -1, 1), (11, 37, 1, -1), (37, 37, -1, -1)):
        _line(d, cx * s, cy * s, (cx + 8 * dx) * s, cy * s, INK, w)
        _line(d, cx * s, cy * s, cx * s, (cy + 8 * dy) * s, INK, w)

    # 三行文字：最上一行冷光（正在识别），其余墨色
    _line(d, 17 * s, 17.5 * s, 31 * s, 17.5 * s, SIGNAL, w)
    _line(d, 17 * s, 23 * s, 31 * s, 23 * s, INK, w)
    _line(d, 17 * s, 28.5 * s, 25 * s, 28.5 * s, INK, w)

    return img.resize((size, size), Image.LANCZOS) if ss != 1 else img


def main():
    out = Path(__file__).resolve().parent
    icon512 = draw_icon(512)
    icon512.save(out / "icon.png")
    icon512.resize((256, 256), Image.LANCZOS).save(out / "icon_256.png")
    # 各尺寸独立超采样绘制（比从 512 直接缩更锐：16/24/32 是任务栏 / Alt+Tab 实际用到的）
    sizes = [(16, 16), (20, 20), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    icon512.save(out / "icon.ico", sizes=sizes)   # PNG 压缩帧（Vista+ 支持；与旧图标同一封装）
    draw_icon(32).save(out.parent / "webview" / "favicon.png")
    print(f"icons written to {out}")


if __name__ == "__main__":
    sys.exit(main())
