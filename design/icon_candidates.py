# -*- coding: utf-8 -*-
"""图标简化候选对比图（只生成设计预览，不改程序代码、不打包）。

运行：D:/python/python.exe design/icon_candidates.py
输出：design/icon_candidates.png
"""
import os
import sys

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from make_icon import render as render_current, _font  # 现版作为对照

OUT = os.path.dirname(os.path.abspath(__file__))
BLUE = (18, 103, 216)
DEEP = (8, 55, 140, 255)
WHITE = (255, 255, 255, 255)
LIGHT = (176, 208, 252, 255)
SCREEN2 = (74, 146, 232, 255)
NORM = 32.0
SS = 8


def _b(box, k):
    return [int(round(v * k)) for v in box]


def _p(pts, k):
    return [(int(round(x * k)), int(round(y * k))) for x, y in pts]


def rr(d, box, r, fill, outline=None, width=1.0, k=1):
    kw = {}
    if outline is not None:
        kw["outline"] = outline
        kw["width"] = max(1, int(round(width * k)))
    d.rounded_rectangle(_b(box, k), radius=max(1, int(round(r * k))), fill=fill, **kw)


def poly(d, pts, fill, outline=None, width=1.0, k=1):
    p = _p(pts, k)
    d.polygon(p, fill=fill)
    if outline is not None:
        d.line(p + [p[0]], fill=outline, width=max(1, int(round(width * k))), joint="curve")


def make(size, fn, color=BLUE, ss=None):
    """32 单位坐标系单独绘制 + 超采样，纯色底、无渐变/描边/高光。"""
    if ss is None:
        ss = SS if size <= 256 else 2
    w = size * ss
    im = Image.new("RGBA", (w, w), (0, 0, 0, 0))
    m = Image.new("L", (w, w), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, w - 1, w - 1], radius=int(w * 0.225), fill=255)
    im.paste(Image.new("RGB", (w, w), color), (0, 0), m)
    d = ImageDraw.Draw(im)
    fn(d, w / NORM)
    return im.resize((size, size), Image.LANCZOS)


# ---- 候选稿（全部只画白色实心几何，元素数 <= 3） ----

def cand_a(d, k):
    """A 双屏 + 中间传送箭头：三个互不重叠的白块，横向一排。"""
    rr(d, (2, 7.5, 10.5, 20.5), 2.2, WHITE, k=k)
    rr(d, (22, 7.5, 30.5, 20.5), 2.2, WHITE, k=k)
    rr(d, (11.5, 13.3, 17, 16.7), 0.9, WHITE, k=k)
    poly(d, [(16, 10.8), (21.5, 15), (16, 19.2)], WHITE, k=k)


def cand_b(d, k):
    """B 双屏在上 + 大光标在下：上下分层，光标是主角，与屏幕留出间隙。"""
    rr(d, (3, 4.5, 15, 15.5), 2.2, WHITE, k=k)
    rr(d, (17, 4.5, 29, 15.5), 2.2, WHITE, k=k)
    cursor = [(8, 17.5), (8, 27), (12.5, 23.5), (15.5, 29.5),
              (19.5, 28), (16, 22.3), (23.5, 21.3)]
    poly(d, cursor, WHITE, DEEP, 0.9, k)


def cand_c(d, k):
    """C 单一大光标 + 右上角小屏：只留两个白色元素。"""
    rr(d, (21.5, 3.5, 29, 11), 1.8, WHITE, k=k)
    cursor = [(6, 3), (6, 26), (12.5, 20), (16.5, 29),
              (21, 27), (17, 18.5), (26, 17.5)]
    poly(d, cursor, WHITE, DEEP, 0.8, k)


def cand_d(d, k):
    """D 字母徽标 M + 小箭头：小尺寸识别度最高，语义最抽象。"""
    try:
        f = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", int(round(23 * k)))
    except OSError:
        f = ImageFont.load_default()
    d.text((13 * k, 16.5 * k), "M", font=f, anchor="mm", fill=WHITE)
    poly(d, [(24.5, 4.5), (29.5, 7.5), (24.5, 10.5)], WHITE, k=k)


def cand_e(d, k):
    """E 大图也做减法：双屏 + 箭头，去掉键盘键位/实体鼠标/投影。"""
    rr(d, (3, 5.5, 15.2, 20), 2.4, WHITE, k=k)
    rr(d, (4.2, 6.7, 14, 18.8), 1.6, LIGHT, k=k)
    rr(d, (16.8, 5.5, 29, 20), 2.4, WHITE, k=k)
    rr(d, (18, 6.7, 27.8, 18.8), 1.6, SCREEN2, k=k)
    cursor = [(13, 12), (13, 27), (17, 23.5), (20, 30),
              (24, 28), (21, 22), (28, 21)]
    poly(d, cursor, WHITE, DEEP, 1.0, k)


CANDIDATES = [
    ("现版（桌面全景）", None, "双屏+指针+键盘+鼠标，小尺寸全挤在一起"),
    ("A  双屏 + 传送箭头", cand_a, "3 个白块互不重叠，最贴近原语义"),
    ("B  双屏 + 大光标", cand_b, "上下分层，光标是主角"),
    ("C  单光标 + 小屏", cand_c, "只 2 个元素，极简"),
    ("D  字母 M 徽标", cand_d, "最好认，但弱化了双屏含义"),
    ("E  全景做减法", cand_e, "大图也去掉键位/鼠标/描边"),
]


def get(name, size):
    for label, fn, _ in CANDIDATES:
        if label == name:
            return render_current(size) if fn is None else make(size, fn)
    raise KeyError(name)


def main():
    W, H = 1280, 1400
    sheet = Image.new("RGB", (W, H), (243, 246, 251))
    d = ImageDraw.Draw(sheet)
    d.text((36, 22), "MWBpy 图标 · 小尺寸简化候选", font=_font(28, True), fill=(24, 34, 48))
    d.text((36, 62), "小尺寸（<=32px）改成专用极简稿：纯色底、不用渐变/描边/高光，元素 <= 3 个，互不重叠",
           font=_font(15), fill=(100, 112, 130))

    sizes = [16, 20, 24, 32, 48]
    x0 = 300
    for i, s in enumerate(sizes):
        d.text((x0 + i * 118 + 50, 104), f"{s}px", font=_font(14, True),
               fill=(70, 82, 98), anchor="mm")
    d.text((960, 104), "16 / 24 / 32 px 放大 3 倍", font=_font(14, True),
           fill=(70, 82, 98), anchor="mm")

    row_y = 128
    row_h = 118
    for label, fn, desc in CANDIDATES:
        cy = row_y
        d.rounded_rectangle([24, cy, W - 24, cy + row_h - 8], radius=12, fill=(255, 255, 255))
        d.text((40, cy + 30), label, font=_font(17, True), fill=(28, 40, 56))
        d.text((40, cy + 62), desc, font=_font(12), fill=(110, 120, 136))
        for i, s in enumerate(sizes):
            cx = x0 + i * 118
            d.rounded_rectangle([cx + 6, cy + 12, cx + 106, cy + 100], radius=8,
                                fill=(248, 250, 253))
            im = get(label, s)
            px = cx + 56 - s // 2
            py = cy + 56 - s // 2
            sheet.paste(im, (px, py), im)
        for j, s in enumerate((16, 24, 32)):
            cx = 900 + j * 116
            big = get(label, s).resize((s * 3, s * 3), Image.LANCZOS)
            sheet.paste(big, (cx + 55 - s * 3 // 2, cy + 56 - s * 3 // 2), big)
        row_y += row_h

    # 模拟真实场景：白色菜单里的小图标 + 深色托盘
    sy = row_y + 6
    d.text((36, sy), "实际使用场景模拟", font=_font(20, True), fill=(24, 34, 48))
    sy += 38
    d.rounded_rectangle([24, sy, 760, sy + 44 * len(CANDIDATES) + 16], radius=12, fill=(255, 255, 255))
    for i, (label, _, _) in enumerate(CANDIDATES):
        yy = sy + 8 + i * 44
        im = get(label, 16)
        sheet.paste(im, (44, yy + 10), im)
        d.text((70, yy + 18), "MWBpy 键鼠共享", font=_font(16), fill=(28, 40, 56), anchor="lm")
        d.text((300, yy + 18), label, font=_font(13), fill=(140, 150, 165), anchor="lm")

    ty = sy + 4
    d.rounded_rectangle([790, ty, W - 24, ty + 44 * len(CANDIDATES) + 16], radius=12, fill=(38, 44, 56))
    for i, (label, _, _) in enumerate(CANDIDATES):
        yy = ty + 8 + i * 44
        im = get(label, 24)
        sheet.paste(im, (810, yy + 6), im)
        d.text((844, yy + 18), label, font=_font(14), fill=(226, 232, 240), anchor="lm")

    # 推荐组合：一套 ICO 里按尺寸分级，各档各用最合适的稿
    ry = 1182
    d.text((36, ry), "推荐组合 · 一套 ICO 内按尺寸分级", font=_font(20, True), fill=(24, 34, 48))
    d.text((36, ry + 28),
           "16/20/24/32 = A 极简双屏箭头    ·    40/48 = B 双屏大光标    ·    64/128/256 = E 简化全景",
           font=_font(13), fill=(110, 120, 136))
    d.rounded_rectangle([24, ry + 54, W - 24, ry + 54 + 152], radius=12, fill=(255, 255, 255))
    combo = [(16, cand_a), (20, cand_a), (24, cand_a), (32, cand_a),
             (40, cand_b), (48, cand_b), (64, cand_e), (128, cand_e), (256, cand_e)]
    for i, (s, fn) in enumerate(combo):
        cx = 34 + i * 136
        shown = min(s, 108)
        im = make(s, fn)
        if shown != s:
            im = im.resize((shown, shown), Image.LANCZOS)
        sheet.paste(im, (cx + (120 - shown) // 2, ry + 64 + (112 - shown) // 2), im)
        d.text((cx + 60, ry + 64 + 128), f"{s} px", font=_font(13),
               fill=(75, 85, 99), anchor="mm")

    out = os.path.join(OUT, "icon_candidates.png")
    sheet.save(out)
    print(f"saved: {out} ({os.path.getsize(out):,} bytes)")


if __name__ == "__main__":
    main()
