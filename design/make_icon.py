# -*- coding: utf-8 -*-
"""MWBpy 图标生成脚本（方案① 桌面全景 · 旧稿，仅保留用于对比）。

注意：正式图标已改为「小尺寸极简版」，由 make_icon_v2.py 生成 design/mwbpy.ico。
本文件只输出 *_v1_legacy.* 文件，误运行也不会覆盖正式图标。
运行：D:/python/python.exe design/make_icon.py

产出（均为旧稿，仅供参考）：
  mwbpy_icon_1024_v1_legacy.png
  mwbpy_icon_256_v1_legacy.png
  preview_sizes_v1_legacy.png
  mwbpy_v1_legacy.ico
"""
import io
import os
import struct

from PIL import Image, ImageDraw, ImageFont

OUT = os.path.dirname(os.path.abspath(__file__))

C0 = (58, 151, 245)     # 渐变亮端
C1 = (18, 103, 216)     # 渐变中段
C2 = (9, 59, 150)       # 渐变暗端
BLUE = (18, 103, 216)
DARK = (10, 63, 158)
LIGHT = (207, 224, 255)
WHITE = (255, 255, 255)
KEY = (66, 137, 223)


def _lerp(a, b, t):
    return tuple(int(round(x + (y - x) * t)) for x, y in zip(a, b))


def _gradient(w):
    """小图生成后放大，得到平滑的斜向三段渐变。"""
    n = 96
    g = Image.new("RGB", (n, n))
    px = g.load()
    for y in range(n):
        for x in range(n):
            t = (x / (n - 1) + y / (n - 1)) / 2.0
            c = _lerp(C0, C1, t / 0.55) if t < 0.55 else _lerp(C1, C2, (t - 0.55) / 0.45)
            px[x, y] = c
    return g.resize((w, w), Image.BICUBIC)


def _mask(w, ratio):
    m = Image.new("L", (w, w), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, w - 1, w - 1],
                                        radius=int(w * ratio), fill=255)
    return m


def _poly_px(points, k):
    return [(int(round(x * k)), int(round(y * k))) for x, y in points]


def _rect_px(box, k):
    return [int(round(v * k)) for v in box]


def _draw_full(d, k, ss):
    """160 坐标系：完整桌面全景（>=64px）。"""
    S = lambda v: int(round(v * k))
    px = lambda n: max(1, int(round(n * k)))
    # 双屏
    d.rounded_rectangle(_rect_px((16, 28, 72, 76), k), radius=S(8),
                        fill=LIGHT + (255,), outline=WHITE + (255,), width=px(2))
    d.rounded_rectangle(_rect_px((20, 32, 68, 72), k), radius=S(5),
                        fill=(177, 205, 253, 255))
    d.rounded_rectangle(_rect_px((88, 28, 144, 76), k), radius=S(8),
                        fill=WHITE + (255,))
    d.rounded_rectangle(_rect_px((92, 32, 140, 72), k), radius=S(6),
                        fill=(47, 125, 224, 255))
    d.line([S(80), S(26), S(80), S(78)], fill=WHITE + (90,), width=px(3))
    # 指针（先画一点暗色偏移当投影）
    cursor = [(64, 36), (64, 78), (74, 68), (80, 84),
              (88, 80), (82, 64), (96, 62)]
    pts = _poly_px(cursor, k)
    sh = [(x, y + S(2)) for x, y in pts]
    d.polygon(sh, fill=(6, 42, 112, 90))
    d.polygon(pts, fill=WHITE + (255,))
    d.line(pts + [pts[0]], fill=DARK + (255,), width=px(3), joint="curve")
    # 键盘
    d.rounded_rectangle(_rect_px((16, 96, 120, 130), k), radius=S(8),
                        fill=WHITE + (255,))
    for yy in (103, 113):
        for xx in (24, 40, 56, 72, 88, 104):
            d.rounded_rectangle(_rect_px((xx, yy, xx + 10, yy + 6), k),
                                radius=S(1.5), fill=KEY + (255,))
    d.rounded_rectangle(_rect_px((52, 122, 88, 126), k), radius=S(2),
                        fill=KEY + (255,))
    # 实体鼠标
    d.rounded_rectangle(_rect_px((128, 96, 148, 130), k), radius=S(10),
                        fill=WHITE + (255,))
    d.line([S(138), S(96), S(138), S(110)], fill=BLUE + (255,), width=px(2))
    d.line([S(128), S(110), S(148), S(110)], fill=BLUE + (255,), width=px(2))


def _draw_mid(d, k):
    """48 坐标系：托盘尺寸（40 / 48px）——去掉键位颗粒，保留四要素轮廓。"""
    S = lambda v: int(round(v * k))
    px = lambda n: max(1, int(round(n * k)))
    d.rounded_rectangle(_rect_px((5, 8, 22, 23), k), radius=S(3), fill=LIGHT + (255,))
    d.rounded_rectangle(_rect_px((26, 8, 43, 23), k), radius=S(3), fill=WHITE + (255,))
    cursor = [(19, 10), (19, 26), (24, 21), (27, 28),
              (31, 26), (28, 20), (34, 19)]
    pts = _poly_px(cursor, k)
    d.polygon(pts, fill=WHITE + (255,))
    d.line(pts + [pts[0]], fill=DARK + (255,), width=px(1.2), joint="curve")
    d.rounded_rectangle(_rect_px((6, 30, 36, 39), k), radius=S(3), fill=WHITE + (255,))
    for x0, x1 in ((10, 14), (18, 22), (26, 32)):
        d.line([S(x0), S(34.5), S(x1), S(34.5)], fill=BLUE + (255,), width=px(1.5))
    d.rounded_rectangle(_rect_px((38, 29, 45, 40), k), radius=S(3), fill=WHITE + (255,))


def _draw_small(d, k):
    """16 坐标系：任务栏/标题栏（<=32px）——只留双屏 + 指针 + 键盘底线。"""
    S = lambda v: v * k
    d.rounded_rectangle(_rect_px((1, 3, 7, 8), k), radius=S(1), fill=LIGHT + (255,))
    d.rounded_rectangle(_rect_px((9, 3, 15, 8), k), radius=S(1), fill=WHITE + (255,))
    cursor = [(6, 3), (6, 10), (8.5, 8), (10, 12),
              (12, 11), (10.5, 8), (14, 7.5)]
    d.polygon(_poly_px(cursor, k), fill=WHITE + (255,))
    d.rounded_rectangle(_rect_px((2, 12, 14, 14), k), radius=S(1), fill=WHITE + (255,))


def render(size, level=None, ss=None):
    """按尺寸单独绘制（小尺寸不靠缩放，避免糊成一团）。"""
    if level is None:
        level = "full" if size >= 64 else ("mid" if size >= 40 else "small")
    if ss is None:
        ss = 2 if size > 256 else (4 if size >= 64 else 8)
    w = size * ss
    norm = {"full": 160.0, "mid": 48.0, "small": 16.0}[level]
    k = w / norm

    img = Image.new("RGBA", (w, w), (0, 0, 0, 0))
    mask = _mask(w, 0.225 if level != "small" else 0.25)
    if level == "small":
        bg = Image.new("RGB", (w, w), C1)
    else:
        bg = _gradient(w)
    img.paste(bg, (0, 0), mask)

    if level != "small":
        # 顶部微光 + 内描边
        sheen = Image.new("RGBA", (w, w), (0, 0, 0, 0))
        sd = ImageDraw.Draw(sheen)
        for y in range(int(w * 0.5)):
            a = int(46 * (1 - y / (w * 0.5)))
            sd.line([(0, y), (w, y)], fill=(255, 255, 255, a))
        img = Image.alpha_composite(img, Image.composite(
            sheen, Image.new("RGBA", (w, w), (0, 0, 0, 0)), mask))
        ImageDraw.Draw(img).rounded_rectangle(
            [w * 0.02, w * 0.02, w * 0.98, w * 0.98], radius=int(w * 0.206),
            outline=(255, 255, 255, 56), width=max(1, int(w * 0.0125)))

    d = ImageDraw.Draw(img)
    if level == "full":
        _draw_full(d, k, ss)
    elif level == "mid":
        _draw_mid(d, k)
    else:
        _draw_small(d, k)
    return img.resize((size, size), Image.LANCZOS)


def write_ico(images, path):
    """手写 ICO 容器：每档用 PNG 压缩（Vista+ 支持），可放各自单独绘制的图。"""
    blobs = []
    for im in images:
        b = io.BytesIO()
        im.save(b, format="PNG", optimize=True)
        blobs.append(b.getvalue())
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = b""
    for im, data in zip(images, blobs):
        w, h = im.size
        entries += struct.pack("<BBBBHHII",
                               w if w < 256 else 0, h if h < 256 else 0,
                               0, 0, 1, 32, len(data), offset)
        offset += len(data)
    with open(path, "wb") as f:
        f.write(header + entries + b"".join(blobs))


def _font(size, bold=False):
    p = "C:/Windows/Fonts/msyhbd.ttc" if bold else "C:/Windows/Fonts/msyh.ttc"
    try:
        return ImageFont.truetype(p, size)
    except OSError:
        return ImageFont.load_default()


def preview(sizes, path):
    """生成对照图：上排实际尺寸，下排小尺寸放大 3 倍。"""
    W, H = 1120, 560
    sheet = Image.new("RGB", (W, H), (242, 245, 250))
    d = ImageDraw.Draw(sheet)
    d.text((40, 24), "MWBpy 图标 · 方案① 桌面全景（旧稿）", font=_font(26, True), fill=(31, 41, 55))
    d.text((40, 64), "双屏 + 键盘 + 实体鼠标 + 跨屏指针 · 每个尺寸单独绘制",
           font=_font(15), fill=(107, 114, 128))
    d.text((40, 104), "实际尺寸", font=_font(16, True), fill=(31, 41, 55))

    icons = {s: render(s) for s in sizes}
    x = 40
    for s in sizes:
        cw, ch, cy = 140, 190, 132
        d.rounded_rectangle([x, cy, x + cw, cy + ch], radius=14, fill=(255, 255, 255))
        im = icons[s]
        shown = s if s <= 128 else 120          # 256 缩到卡片内显示，避免溢出
        if shown != s:
            im = im.resize((shown, shown), Image.LANCZOS)
        sheet.paste(im, (x + (cw - shown) // 2, cy + (150 - shown) // 2), im)
        label = f"{s} px" if shown == s else f"{s} px (缩小显示)"
        d.text((x + cw // 2, cy + 158), label, font=_font(13),
               fill=(75, 85, 99), anchor="mm")
        x += 150

    d.text((40, 344), "小尺寸放大 3 倍（检查像素边缘）", font=_font(16, True), fill=(31, 41, 55))
    x = 40
    for s in (48, 32, 24, 16):
        cw, ch, cy = 200, 180, 376
        d.rounded_rectangle([x, cy, x + cw, cy + ch], radius=14, fill=(255, 255, 255))
        z = icons[s].resize((s * 3, s * 3), Image.LANCZOS)
        sheet.paste(z, (x + (cw - s * 3) // 2, cy + (140 - s * 3) // 2), z)
        d.text((x + cw // 2, cy + 152), f"{s} px × 3", font=_font(14),
               fill=(75, 85, 99), anchor="mm")
        x += 220
    sheet.save(path)


def main():
    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    icons = {s: render(s) for s in sizes}

    master = render(1024, "full", ss=2)
    master.save(os.path.join(OUT, "mwbpy_icon_1024_v1_legacy.png"))
    icons[256].save(os.path.join(OUT, "mwbpy_icon_256_v1_legacy.png"))
    write_ico([icons[s] for s in sizes], os.path.join(OUT, "mwbpy_v1_legacy.ico"))
    preview([256, 128, 64, 48, 32, 24, 16], os.path.join(OUT, "preview_sizes_v1_legacy.png"))
    for name in ("mwbpy_icon_1024_v1_legacy.png", "mwbpy_icon_256_v1_legacy.png",
                 "preview_sizes_v1_legacy.png", "mwbpy_v1_legacy.ico"):
        p = os.path.join(OUT, name)
        print(f"{name}: {os.path.getsize(p):,} bytes")


if __name__ == "__main__":
    main()
