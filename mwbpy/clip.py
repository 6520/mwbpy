# -*- coding: utf-8 -*-
"""剪贴板快照读取（一次性、纯标准库 ctypes）。

读取只在用户主动触发（连击热键 / 手动按钮）时调用一次；**不轮询、不监听**，
不会影响发送端原有的 Ctrl+C / Ctrl+V。写入（set_clipboard_text）只发生在
接收端收到文字时，把内容放进本机剪贴板供直接粘贴，由 Tk 主线程执行。

优先级：文件列表(CF_HDROP) > 图片(CF_DIB/DIBV5) > 文字(CF_UNICODETEXT)。
读到的内容会被打包成 (kind, name, data)，直接交给 share.send_bytes / send_paths，
和右键菜单发文件共用同一条 bulk 通道。

图片处理：CF_DIB 是未经压缩的原始位图（全屏截图 6~8 MiB）。常见的 24/32bpp
BI_RGB 用 zlib 手工编码成 PNG（保留透明、体积更小）；遇到调色板/BI_BITFIELDS
等不认识的变体，就补一个 14 字节 BMP 文件头原样落盘成 .bmp，绝不猜像素格式。
全程零图像库、零第三方依赖。
"""

import ctypes
import os
import struct
import time
import zlib
from ctypes import wintypes
from dataclasses import dataclass

CF_UNICODETEXT = 13
CF_HDROP = 15
CF_DIB = 8
CF_DIBV5 = 17
CF_PNG = 0xC11F          # 49439：现代程序（Word/Chrome/PPT）都认的图片剪贴板格式

BI_RGB = 0
MAX_TEXT_BYTES = 20 * 1024 * 1024       # 文字上限 20 MiB
MAX_IMAGE_BYTES = 64 * 1024 * 1024      # 原始位图上限 64 MiB

_PNG_SIG = b"\x89PNG\r\n\x1a\n"


class ClipError(Exception):
    """剪贴板读不到、格式不支持或内容超限。"""


@dataclass
class ClipItem:
    kind: str            # "paths" | "text" | "image"
    name: str            # 接收端落盘用的文件名
    data: bytes = b""    # text / image 的字节内容
    paths: tuple = ()    # paths 类型的路径列表
    detail: str = ""     # 给界面看的简短描述，绝不含内容本身


# ---------- Win32 剪贴板原语 ----------

_user32 = None
_kernel32 = None


def _libs():
    global _user32, _kernel32
    if _user32 is None:
        u = ctypes.WinDLL("user32", use_last_error=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        u.OpenClipboard.argtypes = [wintypes.HWND]
        u.OpenClipboard.restype = wintypes.BOOL
        u.CloseClipboard.argtypes = []
        u.CloseClipboard.restype = wintypes.BOOL
        u.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        u.IsClipboardFormatAvailable.restype = wintypes.BOOL
        u.GetClipboardData.argtypes = [wintypes.UINT]
        u.GetClipboardData.restype = wintypes.HGLOBAL
        u.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        u.SetClipboardData.restype = wintypes.HANDLE
        u.EmptyClipboard.argtypes = []
        u.EmptyClipboard.restype = wintypes.BOOL
        k.GlobalLock.argtypes = [wintypes.HGLOBAL]
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        k.GlobalUnlock.restype = wintypes.BOOL
        k.GlobalSize.argtypes = [wintypes.HGLOBAL]
        k.GlobalSize.restype = ctypes.c_size_t
        k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k.GlobalAlloc.restype = wintypes.HGLOBAL
        k.GlobalFree.argtypes = [wintypes.HGLOBAL]
        k.GlobalFree.restype = wintypes.HGLOBAL
        _user32, _kernel32 = u, k
    return _user32, _kernel32


def _raw_format(fmt: int) -> bytes:
    """取某个格式的剪贴板数据，返回拷贝出来的 bytes（调用方已持有剪贴板）。"""
    u, k = _libs()
    h = u.GetClipboardData(fmt)
    if not h:
        raise ClipError(f"剪贴板格式 {fmt} 取不到数据")
    size = k.GlobalSize(h)
    ptr = k.GlobalLock(h)
    if not ptr:
        raise ClipError(f"剪贴板格式 {fmt} 无法锁定内存")
    try:
        return ctypes.string_at(ptr, size)
    finally:
        k.GlobalUnlock(h)


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


# ---------- 各格式解析 ----------

def _utf16_nul(raw: bytes) -> int:
    """返回第一个 UTF-16LE NUL 单元的字节偏移；没有就返回对齐后的长度。

    不能用 raw.split(b"\\x00\\x00", 1)：例如 "A\\u0100B" 的字节是
    41 00 00 01 ...，中间的 00 00 会被当成字符串结尾，文本直接被截成乱码。
    """
    end = len(raw) - (len(raw) % 2)
    for i in range(0, end, 2):
        if raw[i] == 0 and raw[i + 1] == 0:
            return i
    return end


def _parse_hdrop(raw: bytes):
    # DROPFILES: DWORD pFiles; POINT pt(8); BOOL fNC; BOOL fWide  = 20 字节
    if len(raw) < 20:
        raise ClipError("文件列表数据不完整")
    off, _px, _py, _nc, wide = struct.unpack_from("<IiiII", raw, 0)
    if off <= 0 or off > len(raw):
        raise ClipError("文件列表偏移无效")
    body = raw[off:]
    if wide:
        # 路径用单个 NUL 单元分隔、两个连续 NUL 单元结尾。GlobalSize 可能比
        # 实际内容大（尾部是未初始化内存），先切到结尾再 split，别把垃圾也
        # 当成路径。不要按字节裁剪到奇数长度，否则 decode 会补 U+FFFD。
        end = len(body) - (len(body) % 2)
        cut = end
        for i in range(0, end - 3, 2):
            if body[i:i + 4] == b"\x00\x00\x00\x00":
                cut = i
                break
        text = body[:cut].decode("utf-16-le", errors="replace")
        paths = [p for p in text.split("\x00") if p]
    else:
        text = body.split(b"\x00\x00", 1)[0].decode("mbcs", errors="replace")
        paths = [p for p in text.split("\x00") if p]
    # 只保留真实存在的路径：从压缩包/网页/邮件里"复制"出来的往往没有本机文件
    paths = [os.path.normpath(p) for p in paths if p.strip()]
    paths = [p for p in paths if os.path.exists(p)]
    if not paths:
        raise ClipError("剪贴板里的文件在本机找不到（压缩包/网页里复制出来的内容无法传送）")
    return paths


def _dib_to_png(dib: bytes):
    """把 CF_DIB 转成 (扩展名, 字节)。不认识的格式退回原样 BMP。"""
    if len(dib) < 40:
        raise ClipError("图片数据不完整")
    (bi_size, width, height, planes, bpp, comp, _size_img,
     _xppm, _yppm, clr_used, _clr_imp) = struct.unpack_from("<IiiHHIIiiII", dib, 0)
    if planes != 1 or width <= 0 or height == 0 or width > 20000 or abs(height) > 20000:
        raise ClipError("图片尺寸异常")
    top_down = height < 0
    height = abs(height)
    if bi_size < 40 or bi_size > len(dib):
        raise ClipError("位图头无效")

    # 像素起始偏移：头 + BI_BITFIELDS 的 3 个掩码 + 调色板
    pixel_off = bi_size
    if comp == 3 and bi_size == 40:       # BI_BITFIELDS（BITMAPINFOHEADER 之后）
        pixel_off += 12
    if bpp <= 8:
        n_colors = clr_used or (1 << bpp)
        pixel_off += n_colors * 4
    if pixel_off >= len(dib):
        raise ClipError("位图缺少像素数据")

    if comp != BI_RGB or bpp not in (24, 32):
        # 调色板 / 16bpp / BI_BITFIELDS 等：补 BMP 文件头原样落盘，保真、零解析风险
        header = b"BM" + struct.pack("<IHHI", 14 + len(dib), 0, 0, 14 + pixel_off)
        return ".bmp", header + dib

    stride = ((width * bpp + 31) // 32) * 4
    need = stride * height
    if pixel_off + need > len(dib):
        raise ClipError("位图像素数据被截断")
    channels = 3 if bpp == 24 else 4
    rows = []
    for i in range(height):
        row = dib[pixel_off + i * stride: pixel_off + i * stride + width * bpp // 8]
        out = bytearray(len(row))
        if channels == 4:
            out[0::4] = row[2::4]      # B G R A -> R G B A
            out[1::4] = row[1::4]
            out[2::4] = row[0::4]
            alpha = row[3::4]
            # 很多程序把未使用的 alpha 全填 0，直接当透明会让整张图消失
            if not alpha or max(alpha) == 0:
                out[3::4] = b"\xff" * width
            else:
                out[3::4] = alpha
        else:
            out[0::3] = row[2::3]      # B G R -> R G B
            out[1::3] = row[1::3]
            out[2::3] = row[0::3]
        rows.append(bytes(out))
    if not top_down:                   # BI_RGB 正高度 = 底向上，PNG 要顶向下
        rows.reverse()
    return ".png", _encode_png(width, height, channels, rows)


def _encode_png(width: int, height: int, channels: int, rows) -> bytes:
    def chunk(tag: bytes, body: bytes) -> bytes:
        return (struct.pack(">I", len(body)) + tag + body +
                struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF))

    color_type = 6 if channels == 4 else 2
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    raw = b"".join(b"\x00" + r for r in rows)   # 每行 filter=0
    return (_PNG_SIG + chunk(b"IHDR", ihdr) +
            chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _parse_text(raw: bytes) -> bytes:
    # CF_UNICODETEXT 是 NUL 结尾的 UTF-16LE；带 BOM 让 Windows 记事本/Excel 不乱码
    text = raw[:_utf16_nul(raw)].decode("utf-16-le", errors="replace")
    text = text.rstrip("\x00")
    if not text.strip():
        raise ClipError("剪贴板里没有文字")
    body = ("\ufeff" + text).encode("utf-8")
    if len(body) > MAX_TEXT_BYTES:
        raise ClipError("文字内容超过 20 MiB，已跳过")
    return body


# ---------- 对外接口 ----------

def read_clipboard() -> ClipItem:
    """一次性读取当前剪贴板的主内容；不改变剪贴板内容。"""
    u, _ = _libs()
    for _ in range(4):                      # 别的程序正占着剪贴板时短暂重试
        if u.OpenClipboard(None):
            break
        time.sleep(0.03)
    else:
        raise ClipError("剪贴板正被其它程序占用，请稍后再试")
    try:
        if u.IsClipboardFormatAvailable(CF_HDROP):
            paths = _parse_hdrop(_raw_format(CF_HDROP))
            return ClipItem("paths", "", paths=tuple(paths),
                            detail=f"{len(paths)} 个文件")
        fmt = CF_DIB if u.IsClipboardFormatAvailable(CF_DIB) else (
            CF_DIBV5 if u.IsClipboardFormatAvailable(CF_DIBV5) else 0)
        if fmt:
            raw = _raw_format(fmt)
            if len(raw) > MAX_IMAGE_BYTES:
                raise ClipError("图片超过 64 MiB，已跳过")
            try:
                ext, body = _dib_to_png(raw)
            except ClipError:
                # 位图头损坏/不认识时，剪贴板里往往还有一份文字（例如网页里
                # 复制的图片带着 URL）。别让一次传送整个失败，继续往下找。
                pass
            else:
                prefix = "截图" if ext == ".png" else "图片"
                return ClipItem("image", f"{prefix}_{_stamp()}{ext}", data=body,
                                detail=f"图片 {len(body) // 1024} KiB")
        if u.IsClipboardFormatAvailable(CF_UNICODETEXT):
            body = _parse_text(_raw_format(CF_UNICODETEXT))
            from .share import TXT_PREFIX
            return ClipItem("text", f"{TXT_PREFIX}{_stamp()}.txt", data=body,
                            detail=f"文字 {len(body)} 字节")
        raise ClipError("剪贴板里没有可传送的内容（支持文字、图片、文件）")
    finally:
        u.CloseClipboard()


def get_clipboard_text():
    """读回当前剪贴板的纯文字（没有文字返回 None）；用于验证写入是否真生效。"""
    u, k = _libs()
    if not u.OpenClipboard(None):
        return None
    try:
        if not u.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        h = u.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        size = k.GlobalSize(h)
        ptr = k.GlobalLock(h)
        if not ptr:
            return None
        try:
            raw = ctypes.string_at(ptr, size)
        finally:
            k.GlobalUnlock(h)
        return raw[:_utf16_nul(raw)].decode("utf-16-le", errors="replace")
    finally:
        u.CloseClipboard()


def set_clipboard_text(text: str, hwnd=None) -> bool:
    """把收到的文字写进本机剪贴板，方便直接 Ctrl+V。返回是否真的写成功。

    hwnd 必须属于调用线程且长期存活：OpenClipboard(NULL) 时 EmptyClipboard
    会把剪贴板 owner 置空，MSDN 明确说明这会让 SetClipboardData 失败；即使
    侥幸成功，临时线程一退出内容也常跟着丢。GUI 传主窗口句柄，命令行模式
    传 None 时会再退回 NULL 试一次，但结果一定要由调用方检查。
    """
    u, k = _libs()
    opened = False
    for owner in ((hwnd, None) if hwnd else (None,)):
        for _ in range(10):             # 剪贴板常被别的程序短暂占用
            if u.OpenClipboard(owner):
                opened = True
                break
            time.sleep(0.05)
        if opened:
            break
    if not opened:
        return False
    written = False
    try:
        # 文本里带 NUL 会让系统把剪贴板内容从中间截断；顺手挡住超大内容，
        # 免得一次写入把几十 MiB 塞进全局内存。
        body = text.replace("\x00", "").encode("utf-16-le") + b"\x00\x00"
        if len(body) > MAX_TEXT_BYTES * 2:
            return False
        h = k.GlobalAlloc(0x2000, len(body))     # GMEM_MOVEABLE
        if not h:
            return False
        ptr = k.GlobalLock(h)
        if not ptr:
            k.GlobalFree(h)
            return False
        try:
            ctypes.memmove(ptr, body, len(body))
        finally:
            k.GlobalUnlock(h)
        if not u.EmptyClipboard():
            k.GlobalFree(h)
            return False
        if not u.SetClipboardData(CF_UNICODETEXT, h):
            k.GlobalFree(h)
            return False
        written = True                           # 成功时所有权归系统，不能 GlobalFree
    finally:
        u.CloseClipboard()
    # 只看 SetClipboardData 的返回值不够：有些环境里它会"成功"但内容并没进
    # 剪贴板，界面却显示已保存。真正读回一次，对不上就当失败让上层兜底。
    if written:
        time.sleep(0.01)
        try:
            return get_clipboard_text() == text.replace("\x00", "")
        except Exception:
            return False
    return False


# ---------- 接收侧：把收到的文件/图片放回剪贴板，方便直接 Ctrl+V ----------

def _build_hdrop(paths):
    """构造 DROPFILES 内存块（宽字符、相对偏移 20）。"""
    body = "\x00".join(os.path.normpath(p) for p in paths if p) + "\x00\x00"
    return struct.pack("<IiiII", 20, 0, 0, 0, 1) + body.encode("utf-16-le")


def _png_to_dib(path: str) -> bytes:
    """把收到的 PNG 解码成 CF_DIB 用的原始位图（24/32bpp、底向上、BGR(A)）。

    只认我们自己生成的 RGB/RGBA PNG；其它变体抛 ClipError，让上层退回 CF_PNG。
    """
    with open(path, "rb") as f:
        data = f.read()
    if not data.startswith(_PNG_SIG):
        raise ClipError("不是 PNG")
    pos = 8
    width = height = bitdepth = colortype = None
    idat = bytearray()
    while pos + 8 <= len(data):
        ln = struct.unpack_from(">I", data, pos)[0]
        typ = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + ln]
        if typ == b"IHDR":
            width, height, bitdepth, colortype = struct.unpack_from(">IIBB", chunk, 0)
        elif typ == b"IDAT":
            idat += chunk
        elif typ == b"IEND":
            break
        pos += 12 + ln
    if width is None:
        raise ClipError("PNG 缺少 IHDR")
    if bitdepth != 8 or colortype not in (2, 6):
        raise ClipError(f"不支持的 PNG 像素格式 colortype={colortype}")
    ch = 3 if colortype == 2 else 4
    raw = zlib.decompress(bytes(idat))
    stride = width * ch
    if len(raw) != stride * height + height:      # 每行前面还有 1 字节滤波器类型
        raise ClipError("PNG 像素数据长度不符")
    out = bytearray()
    prev = bytes(stride)
    for y in range(height):
        ftype = raw[0]
        line = bytearray(raw[1:1 + stride])
        raw = raw[1 + stride:]
        if ftype == 1:                      # Sub
            for i in range(ch, stride):
                line[i] = (line[i] + line[i - ch]) & 0xFF
        elif ftype == 2:                    # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:                    # Average
            for i in range(stride):
                a = line[i - ch] if i >= ch else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:                    # Paeth
            for i in range(stride):
                a = line[i - ch] if i >= ch else 0
                b = prev[i]
                c = prev[i - ch] if i >= ch else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        elif ftype != 0:
            raise ClipError("不支持的 PNG 滤波器")
        # PNG 的 Up / Average / Paeth 行滤波以「上一行原始 RGB 字节」为参考，
        # 必须先保存 prev 再做 RGB→BGR 交换。若把交换后的 BGR 当作参考行，
        # 反滤波就会把上一行的 B 加到本行 R、上一行的 R 加到本行 B，误差逐行
        # 累积：G 通道完好、R/B 互换成对、整行彩条，且纯色空白行（R==B）不受
        # 影响——于是只有文字 / ClearType 彩色边缘处出现绿色花屏。
        # 仅 CF_DIB 这条路径受影响，保存 PNG、工作台显示、其它截图工具都正常。
        prev = bytes(line)
        # RGB→BGR（或 RGBA→BGRA），Paint/Word 要的是 BGR 序
        if ch == 3:
            for i in range(0, stride, 3):
                line[i], line[i + 2] = line[i + 2], line[i]
        else:
            for i in range(0, stride, 4):
                line[i], line[i + 2] = line[i + 2], line[i]
        out += bytes(line)
    bpp = ch * 8
    rowbytes = (stride + 3) & ~3
    dib_rows = bytearray()
    for y in range(height - 1, -1, -1):     # 底向上排列
        dib_rows += out[y * stride:(y + 1) * stride]
        dib_rows += b"\x00" * (rowbytes - stride)
    header = struct.pack("<IiiHHIIiiII", 40, width, height, 1, bpp, 0,
                         len(dib_rows), 0, 0, 0, 0)
    return header + bytes(dib_rows)


def _bmp_to_dib(path: str) -> bytes:
    """BMP 文件去掉 14 字节 BITMAPFILEHEADER 就是 CF_DIB 直接可用的内存块。"""
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < 14 or data[:2] != b"BM":
        raise ClipError("不是 BMP")
    off = struct.unpack_from("<I", data, 10)[0]
    return data[14:off] + data[off:]


def _alloc_moveable(u, k, blob: bytes):
    """分配 GMEM_MOVEABLE 内存并拷入；SetClipboardData 成功后所有权归系统，
    调用方必须把返回的句柄置空，切勿再 GlobalFree。"""
    h = k.GlobalAlloc(0x2000, len(blob))
    if not h:
        return None
    ptr = k.GlobalLock(h)
    if not ptr:
        k.GlobalFree(h)
        return None
    try:
        ctypes.memmove(ptr, blob, len(blob))
    finally:
        k.GlobalUnlock(h)
    return h


def set_clipboard_items(paths=None, image_path=None, hwnd=None) -> bool:
    """把收到的文件/图片放进剪贴板，供直接 Ctrl+V。

    - 文件/文件夹：写 CF_HDROP，资源管理器里 Ctrl+V 即复制（图片同样可当文件粘出）。
    - 图片：额外写 CF_PNG（现代应用）与 CF_DIB（Paint/Word），粘贴出的是图片内容。
    返回是否至少有一种格式写成功。hwnd 必须属于调用线程且长期存活（GUI 主窗口）。
    """
    if not paths and not image_path:
        return False
    u, k = _libs()
    opened = False
    for owner in ((hwnd, None) if hwnd else (None,)):
        for _ in range(10):
            if u.OpenClipboard(owner):
                opened = True
                break
            time.sleep(0.05)
        if opened:
            break
    if not opened:
        return False
    handles = []          # (fmt, h) —— 成功写入的句柄（所有权已转移，不能释放）
    pending = []          # (h) —— 还没成功写上、失败时要释放的句柄
    try:
        if not u.EmptyClipboard():
            return False
        if paths:
            blob = _build_hdrop(list(paths))
            h = _alloc_moveable(u, k, blob)
            if h and u.SetClipboardData(CF_HDROP, h):
                handles.append(h)
            elif h:
                pending.append(h)
        if image_path:
            low = image_path.lower()
            if low.endswith(".bmp"):
                try:
                    dib = _bmp_to_dib(image_path)
                except ClipError:
                    dib = None
                if dib:
                    h = _alloc_moveable(u, k, dib)
                    if h and u.SetClipboardData(CF_DIB, h):
                        handles.append(h)
                    elif h:
                        pending.append(h)
            else:
                with open(image_path, "rb") as f:
                    png = f.read()
                h = _alloc_moveable(u, k, png)
                if h and u.SetClipboardData(CF_PNG, h):
                    handles.append(h)
                elif h:
                    pending.append(h)
                try:
                    dib = _png_to_dib(image_path)
                except ClipError:
                    dib = None
                if dib:
                    h = _alloc_moveable(u, k, dib)
                    if h and u.SetClipboardData(CF_DIB, h):
                        handles.append(h)
                    elif h:
                        pending.append(h)
        return bool(handles)
    finally:
        for h in pending:
            try:
                k.GlobalFree(h)
            except Exception:
                pass
        u.CloseClipboard()


def set_clipboard_files(paths, hwnd=None) -> bool:
    """仅放文件/文件夹（CF_HDROP）的便捷封装。"""
    return set_clipboard_items(paths=list(paths or []), hwnd=hwnd)
