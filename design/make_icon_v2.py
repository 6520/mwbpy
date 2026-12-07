# -*- coding: utf-8 -*-
"""生成正式图标资源（不改程序逻辑、不打包）。

最终定案：与窗口页头 logo 完全一致的「扁平双屏」——直角蓝底 #185FA5，
中间左白右浅蓝两个矩形，无圆角/箭头/描边/渐变；16~256 全部尺寸统一一个图案，
不再按尺寸分级。页头 logo 原始参数见 mwbpy/gui.py 的 _build_ui（34x34 Canvas）。

运行：D:/python/python.exe design/make_icon_v2.py
产出：
  design/mwbpy.ico               正式多尺寸 ICO（16/20/24/32/40/48/64/128/256）
  design/mwbpy_icon_flat_256.png 256 主图
  design/mwbpy_icon_flat_1024.png 1024 主图
  design/icon_flat_preview.png   三版对比（含 16px 菜单场景 + 页头 logo 原样）

生成后需把 design/mwbpy.ico 复制到 mwbpy/assets/mwbpy.ico，
打包时 spec 里的 icon 才会用上新图。
"""
import os
import sys

from PIL import Image, ImageDraw

OUT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, OUT)

from icon_candidates import make, cand_a, cand_b, cand_e  # noqa: E402
from make_icon import render as render_old, write_ico, _font  # noqa: E402

SIZES = [16, 20, 24, 32, 40, 48, 64, 128, 256]

# 页头 logo 原始配色（gui.py: UI_ACCENT / #ffffff / #B5D4F4）
ACCENT = (24, 95, 165, 255)
WHITE = (255, 255, 255, 255)
LIGHT = (181, 212, 244, 255)


def logo_original():
    """按 gui.py _build_ui 的原参数重画 34x34 页头 logo，用于预览对照。"""
    im = Image.new("RGB", (34, 34), ACCENT[:3])
    d = ImageDraw.Draw(im)
    d.rectangle([7, 10, 16, 22], fill=WHITE[:3])
    d.rectangle([18, 10, 27, 22], fill=LIGHT[:3])
    return im


def render_flat(size):
    """把 34x34 页头 logo 按目标尺寸整数像素重画，全尺寸统一、边缘零抗锯齿。"""
    k = size / 34.0
    bw = max(2, int(round(10 * k)))     # 每块宽
    bh = max(2, int(round(13 * k)))     # 每块高
    gap = max(1, int(round(1 * k)))     # 中间蓝缝，小尺寸至少 1px
    total = 2 * bw + gap
    x0 = (size - total) // 2
    y0 = (size - bh) // 2
    im = Image.new("RGBA", (size, size), ACCENT)
    d = ImageDraw.Draw(im)
    d.rectangle([x0, y0, x0 + bw - 1, y0 + bh - 1], fill=WHITE)
    d.rectangle([x0 + bw + gap, y0, x0 + bw + gap + bw - 1, y0 + bh - 1], fill=LIGHT)
    return im


def flat_preview():
    W, H = 1120, 790
    sheet = Image.new("RGB", (W, H), (243, 246, 251))
    d = ImageDraw.Draw(sheet)
    d.text((36, 22), "MWBpy 图标 · 与窗口页头 logo 统一", font=_font(26, True), fill=(24, 34, 48))
    d.text((36, 62), "直角蓝底 #185FA5 + 左白右浅蓝两个矩形，16~256 全部尺寸同一个图案",
           font=_font(14), fill=(100, 112, 130))

    # 页头 logo 原样对照
    lg = logo_original().resize((68, 68), Image.NEAREST)
    sheet.paste(lg, (900, 24))
    d.text((980, 44), "页头 logo", font=_font(15, True), fill=(28, 40, 56))
    d.text((980, 68), "gui.py 原样", font=_font(12), fill=(110, 120, 136))

    sizes = [16, 20, 24, 32, 48, 128, 256]
    for i, s in enumerate(sizes):
        d.text((290 + i * 116 + 48, 112), f"{s}px", font=_font(13, True),
               fill=(70, 82, 98), anchor="mm")

    rows = [("旧版 v1 · 桌面全景", render_old),
            ("上一版 v2 · 分级稿", render_v2),
            ("最终 · 扁平双屏", render_flat)]
    for row, (label, fn) in enumerate(rows):
        cy = 134 + row * 150
        d.rounded_rectangle([24, cy, W - 24, cy + 138], radius=12, fill=(255, 255, 255))
        d.text((44, cy + 62), label, font=_font(18, True), fill=(28, 40, 56), anchor="lm")
        for i, s in enumerate(sizes):
            cx = 290 + i * 116
            d.rounded_rectangle([cx + 4, cy + 10, cx + 100, cy + 118], radius=8,
                                fill=(248, 250, 253))
            shown = min(s, 88)
            im = fn(s)
            if shown != s:
                im = im.resize((shown, shown), Image.LANCZOS)
            sheet.paste(im, (cx + 52 - shown // 2, cy + 64 - shown // 2), im)

    sy = 600
    d.text((36, sy), "16px 菜单场景", font=_font(18, True), fill=(24, 34, 48))
    for i, (label, fn) in enumerate(rows):
        cx = 36 + i * 360
        yy = sy + 36
        d.rounded_rectangle([cx, yy, cx + 330, yy + 72], radius=12, fill=(255, 255, 255))
        im = fn(16)
        sheet.paste(im, (cx + 20, yy + 26), im)
        d.text((cx + 48, yy + 34), "MWBpy 键鼠共享", font=_font(16), fill=(28, 40, 56), anchor="lm")
        d.text((cx + 165, yy + 58), label, font=_font(11), fill=(140, 150, 165), anchor="lm")

    d.text((36, 738), "ICO 内 9 档全部由 render_flat 单独绘制（整数像素），不缩放、不分级、无抗锯齿糊边",
           font=_font(13), fill=(110, 120, 136))
    p = os.path.join(OUT, "icon_flat_preview.png")
    sheet.save(p)
    return p


def render_v2(size):
    fn = cand_a if size <= 32 else (cand_b if size <= 48 else cand_e)
    return make(size, fn)


def before_after():
    W, H = 1120, 540
    sheet = Image.new("RGB", (W, H), (243, 246, 251))
    d = ImageDraw.Draw(sheet)
    d.text((36, 22), "现版  vs  简化版", font=_font(26, True), fill=(24, 34, 48))
    d.text((36, 62), "小尺寸换成专用极简稿；大尺寸只留双屏 + 跨屏指针，去掉键位颗粒、实体鼠标、描边和渐变",
           font=_font(14), fill=(100, 112, 130))

    sizes = [16, 20, 24, 32, 48, 128, 256]
    for i, s in enumerate(sizes):
        d.text((290 + i * 116 + 48, 108), f"{s}px", font=_font(13, True),
               fill=(70, 82, 98), anchor="mm")

    for row, (label, fn) in enumerate((("现版", render_old), ("简化版", render_v2))):
        cy = 128 + row * 150
        d.rounded_rectangle([24, cy, W - 24, cy + 138], radius=12, fill=(255, 255, 255))
        d.text((44, cy + 62), label, font=_font(19, True), fill=(28, 40, 56), anchor="lm")
        for i, s in enumerate(sizes):
            cx = 290 + i * 116
            d.rounded_rectangle([cx + 4, cy + 10, cx + 100, cy + 118], radius=8,
                                fill=(248, 250, 253))
            shown = min(s, 88)
            im = fn(s)
            if shown != s:
                im = im.resize((shown, shown), Image.LANCZOS)
            sheet.paste(im, (cx + 52 - shown // 2, cy + 64 - shown // 2), im)

    sy = 440
    for i, (label, fn) in enumerate((("现版 · 16px", render_old), ("简化版 · 16px", render_v2))):
        cx = 36 + i * 540
        d.rounded_rectangle([cx, sy, cx + 500, sy + 72], radius=12, fill=(255, 255, 255))
        im = fn(16)
        sheet.paste(im, (cx + 20, sy + 26), im)
        d.text((cx + 48, sy + 34), "MWBpy 键鼠共享", font=_font(17), fill=(28, 40, 56), anchor="lm")
        d.text((cx + 480, sy + 34), label, font=_font(12), fill=(140, 150, 165), anchor="rm")

    p = os.path.join(OUT, "icon_before_after.png")
    sheet.save(p)
    return p


def main():
    icons = {s: render_flat(s) for s in SIZES}
    ico = os.path.join(OUT, "mwbpy.ico")
    write_ico([icons[s] for s in SIZES], ico)
    render_flat(1024).save(os.path.join(OUT, "mwbpy_icon_flat_1024.png"))
    icons[256].save(os.path.join(OUT, "mwbpy_icon_flat_256.png"))
    p = flat_preview()
    for f in (ico, os.path.join(OUT, "mwbpy_icon_flat_256.png"), p):
        print(f"{os.path.basename(f)}: {os.path.getsize(f):,} bytes")


if __name__ == "__main__":
    main()
