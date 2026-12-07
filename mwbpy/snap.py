# -*- coding: utf-8 -*-
"""截图 + 标注 + 钉屏 + 钉对面（新增独立模块，零改动既有键鼠/共享逻辑）。

设计原则（与定稿一致）：
- 只新增，不改 hooks/engine/share/clip 的既有代码路径；跨机时复用 share 通道，写剪贴板
  时复用 clip，取系统几何信息时复用 win32。
- 屏幕抓取只截「鼠标当前所在的显示器」，随后「冻结」该屏画面让用户直接拖拽框选区域
  （选区边框/手柄全程可拉伸调整、默认框内拖拽移动选区、点工具后框内标注、框外重选），绕开「Windows 截图一次性选区、
  无法微调」的限制；抓屏走自写 GDI 32bpp DIB，避免部分电脑上 Pillow 通道错位花屏。
- 允许多次截图并存：标注编辑器与钉屏浮窗都可开多张；抓屏时**保留并把钉屏浮窗
  置顶**，让用户能把上一张钉图一起截进新图（拼图对照），只隐藏编辑器/旧工作台。
- 钉屏浮窗钉在选区原来的屏幕位置**再略微偏移**（完全原地盖住原画面，用户看不出
  是否钉成功；多张钉图小幅级联避免完全叠住），按 Esc 可删除（鼠标所在那张优先）。
- F1 热键用 RegisterHotKey 单独起消息循环线程，与双击 Ctrl 的连击检测、低级钩子完全
  解耦。跨机时严格遵守「鼠标在哪台屏幕，就由哪台截」：
  * local（鼠标在本机）/ remote_in（本机被控，鼠标仍在本机屏幕）→ 本机按
    GetCursorPos 抓鼠标所在的那台显示器；
  * remote_out（鼠标已切到对端屏幕）→ 本台不弹工作台。此时 F1 已被键鼠主链路
    转发并在对端注入，对端处于 remote_in，会截「它自己」鼠标所在的屏幕。
  这样两端不会同时弹出全屏工作台，也不会截到本台没人操作的边缘屏。
  ``capture_now()`` 是留给程序内部 / 自检的手动入口，任何模式下都截本机。
  设置页不再放「框选开关」和「立即截图」按钮，只保留启用开关与一句说明。

注意：本模块刻意**不在顶层 import tkinter**（无头环境/打包外的某些解释器没有 tkinter），
tkinter 相关的编辑器/钉屏类放在 snap_gui.py，由本模块在需要时才懒加载，保证
``import mwbpy.snap`` 在任何环境都不因 tkinter 缺失而失败。
"""

import ctypes
import io
import json
import os
import tempfile
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable, Optional

from PIL import Image, ImageGrab

from . import win32 as W
from .logbook import get_logger

VK_F1 = 0x70
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
# 每次重新打包都改这个标记：用户只要看一眼日志里的 [版本] 行，就能确认
# 那台电脑上跑的到底是不是新 exe（单实例互斥体经常导致「覆盖没生效」）。
BUILD_TAG = "20261204-1540"


# ---------- 本机配置（gui.json 的 snap 段） ----------

@dataclass
class SnapConfig:
    enabled: bool = True
    # F1 后一律「冻结屏幕 + 拖拽框选区域」，全程单窗口标注。
    # 设置页已移除该开关：字段保留只为兼容旧 gui.json，加载时强制为 True，
    # 免得老配置里存过 false 的用户升级后变成「F1 直接整屏」。
    region_select: bool = True

    @classmethod
    def from_dict(cls, d) -> "SnapConfig":
        d = d if isinstance(d, dict) else {}
        return cls(enabled=bool(d.get("enabled", True)), region_select=True)

    def to_dict(self) -> dict:
        return {"enabled": self.enabled, "region_select": self.region_select}


def _snap_state_path(cfg) -> str:
    return os.path.join(cfg.log_dir, "gui.json")


def load_snap_config(cfg) -> SnapConfig:
    try:
        with open(_snap_state_path(cfg), "r", encoding="utf-8") as f:
            data = json.load(f)
        return SnapConfig.from_dict((data or {}).get("snap"))
    except Exception:
        return SnapConfig()


def save_snap_config(cfg, scfg: SnapConfig) -> None:
    try:
        os.makedirs(cfg.log_dir, exist_ok=True)
        try:
            with open(_snap_state_path(cfg), "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        data["snap"] = scfg.to_dict()
        tmp = _snap_state_path(cfg) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=2))
        os.replace(tmp, _snap_state_path(cfg))
    except Exception as exc:
        get_logger().warning("保存截图设置失败：%r", exc)


# ---------- 屏幕抓取 ----------

# 现场故障：部分电脑上「整张截图泛绿、白底上出现亮绿横条」。对成品 PNG 做像素统计，
# 绿色主色是 (101,255,5) 与 (5,255,101) 逐行交替、G 恒为 255、R/B 互换——这是
# 32bpp（BGRA，含 alpha=255）位图被按 24bpp RGB 逐字节解析时的典型错位：alpha 的
# 0xFF 周期性落到 G 通道上，白色/纯黑区域因为三通道相同看不出错，一旦遇到文字边缘
# 就泛绿。Pillow 的 ImageGrab.grab(all_screens=True) 在个别显卡 / 16 位色深 /
# 远程桌面 / 混合 DPI 多显示器环境下会走这条错位路径，且换了显卡驱动才复现。
# 因此主路径改成自己建 32bpp DIBSection、按 BGRX 显式解码，再对结果做颜色自检，
# 任何一级抓法异常都会自动换下一级，绝不把花屏图交给用户。

class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


def _gdi_grab(box, bpp=32):
    """GDI BitBlt 抓指定虚拟屏矩形（支持负坐标），返回干净的 RGB Image。

    默认 32bpp BI_RGB DIBSection（每像素 B,G,R,X）；``bpp=24`` 时改用
    24bpp（B,G,R，行按 4 字节对齐）。两种位深都显式指定 rawmode / stride /
    行序（-1 = DIB 自下而上），不依赖 Pillow 的抓屏实现。多提供一种位深是
    为了应对个别显卡驱动在某个位深上写坏数据（会把 32bpp 写成 24bpp 布局）。
    """
    l, t, r, b = (int(v) for v in box)
    w, h = r - l, b - t
    if w <= 0 or h <= 0:
        raise ValueError("抓屏矩形无效：%r" % (box,))
    if bpp not in (24, 32):
        raise ValueError("不支持的位深：%r" % (bpp,))
    stride = ((w * 3 + 3) // 4) * 4 if bpp == 24 else w * 4
    rawmode = "BGR" if bpp == 24 else "BGRX"
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    gdi.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.POINTER(_BITMAPINFO),
                                     wintypes.UINT, ctypes.POINTER(ctypes.c_void_p),
                                     wintypes.HANDLE, wintypes.DWORD]
    gdi.CreateDIBSection.restype = wintypes.HBITMAP
    gdi.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi.CreateCompatibleDC.restype = wintypes.HDC
    gdi.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi.SelectObject.restype = wintypes.HGDIOBJ
    gdi.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int,
                           ctypes.c_int, ctypes.c_int, wintypes.HDC,
                           ctypes.c_int, ctypes.c_int, wintypes.DWORD]
    gdi.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi.DeleteDC.argtypes = [wintypes.HDC]
    user.GetDC.argtypes = [wintypes.HWND]
    user.GetDC.restype = wintypes.HDC
    user.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]

    hdc = user.GetDC(0)
    if not hdc:
        raise ctypes.WinError(ctypes.get_last_error())
    hmem = hbmp = None
    try:
        hmem = gdi.CreateCompatibleDC(hdc)
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = h          # 正值 = bottom-up DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = bpp
        bmi.bmiHeader.biCompression = 0     # BI_RGB
        bmi.bmiHeader.biSizeImage = stride * h
        ptr = ctypes.c_void_p()
        hbmp = gdi.CreateDIBSection(hdc, ctypes.byref(bmi), 0,
                                    ctypes.byref(ptr), 0, 0)
        if not hbmp or not ptr.value:
            raise ctypes.WinError(ctypes.get_last_error())
        gdi.SelectObject(hmem, hbmp)
        # SRCCOPY | CAPTUREBLT；源坐标是虚拟屏坐标，副屏在左/上时为负，GDI 支持
        if not gdi.BitBlt(hmem, 0, 0, w, h, hdc, l, t, 0x40CC0020):
            raise ctypes.WinError(ctypes.get_last_error())
        buf = ctypes.string_at(ptr, stride * h)
        return Image.frombytes("RGB", (w, h), buf, "raw",
                               rawmode, stride, -1).copy()
    finally:
        if hbmp:
            gdi.DeleteObject(hbmp)
        if hmem:
            gdi.DeleteDC(hmem)
        user.ReleaseDC(0, hdc)


def channel_noise(img):
    """返回 (高亮高饱和伪影比例, 相邻行 R/B 互换对比例)。

    通道错位会把 alpha 的 0xFF 周期性塞进 R/G/B 之一，伪影不一定是绿色：
    现场还出现过青 (1,255,253)、黄蓝互换 (255,255,72)、紫蓝互换 (73,0,203)。
    因此第一个指标改成「高亮且高饱和」，第二个指标不再局限于绿色像素，
    统计任意颜色的相邻行 R/B 互换对——这是字节错位最可靠的指纹。
    """
    im = img.convert("RGB")
    w, h = im.size
    px = im.load()
    step = max(1, min(w, h) // 220)
    bad = pairs = total = 0
    for y in range(0, h - 1, step):
        for x in range(0, w - 1, step):
            r, g, b = px[x, y]
            total += 1
            if max(r, g, b) >= 190 and (max(r, g, b) - min(r, g, b)) >= 45:
                bad += 1
            r2, g2, b2 = px[x, y + 1]
            if (abs(r - b2) <= 14 and abs(b - r2) <= 14
                    and abs(g - g2) <= 14 and abs(r - b) >= 40):
                pairs += 1
    return bad / max(1, total), pairs / max(1, total)


def _broken_from_noise(bad, pairs):
    """已算好 (bad, pairs) 时直接判定，避免对同一张全屏图重复跑 channel_noise。

    F1 热路径里抓屏自检已经算过一次，工作台不需要再扫一遍（每次约 40ms）。
    """
    # 必须有「R/B 互换对」这个决定性证据，纯彩色壁纸 / 大面积蓝色 UI 不会误判
    return pairs > 0.012 or (bad > 0.06 and pairs > 0.002)


def _is_channel_broken(img):
    """外部入口（签名保持不变）：手里只有图时自行统计一次。"""
    return _broken_from_noise(*channel_noise(img))


def repair_channel_noise(img):
    """所有抓屏方式都错位时的兜底：把高亮高饱和伪影像素压成本像素灰度。

    亮绿、青、黄、紫等错位色共同特征是 max>=190 且 max-min>=45；正常白 /
    灰 / 黑文字三通道接近相等，不在掩码内，逐字节保留。用 PIL C 层的
    lighter/darker/subtract/LUT/composite 完成，不逐像素走 Python 循环。
    """
    from PIL import ImageChops

    im = img.convert("RGB")
    r, g, b = im.split()
    mx = ImageChops.lighter(ImageChops.lighter(r, g), b)
    mn = ImageChops.darker(ImageChops.darker(r, g), b)
    diff = ImageChops.subtract(mx, mn)
    mask = ImageChops.multiply(
        mx.point(lambda v: 255 if v >= 190 else 0),
        diff.point(lambda v: 255 if v >= 45 else 0))
    gray = im.convert("L").convert("RGB")
    return Image.composite(gray, im, mask)


def capture_cursor_monitor_ex():
    """截下「鼠标当前所在显示器」，返回 ``(PIL Image, 显示器虚拟屏矩形)``。

    矩形是 Windows 虚拟屏坐标 ``(l, t, r, b)``，供「冻结屏幕」选区窗口精确覆盖该显示器。
    主路径 ``_gdi_grab(rect)`` 直接抓该显示器矩形，不再先抓整块虚拟屏再裁；既避开
    ``ImageGrab.grab(all_screens=True)`` 的通道错位，也避开负坐标虚拟屏原点的换算。
    """
    vx, vy, vw, vh = W.virtual_screen()
    monitors = W.list_monitors()       # [(left,top,right,bottom), ...] 虚拟屏坐标
    if not monitors:
        monitors = [(vx, vy, vx + vw, vy + vh)]
    cur = W.get_cursor_pos()
    rect = None
    if cur:
        cx, cy = cur
        for m in monitors:
            if m[0] <= cx < m[2] and m[1] <= cy < m[3]:
                rect = m
                break
    if rect is None:
        rect = monitors[0]             # 光标不在任何屏（罕见）→ 第一块屏
    l, t, r, b = (int(v) for v in rect)

    box = (l, t, r, b)

    def _all_screens():
        full = ImageGrab.grab(all_screens=True)
        il, it = max(0, l - vx), max(0, t - vy)
        ir, ib = min(full.width, r - vx), min(full.height, b - vy)
        if ir > il and ib > it:
            return full.crop((il, it, ir, ib))
        return full.copy()

    # 依次尝试，拿到第一张「颜色正常」的图就停，正常电脑上 F1 仍是秒开。
    # 只有自检报错时才继续换抓法，并把每种抓法的噪声写进日志方便取证。
    ways = (
        ("gdi32", lambda: _gdi_grab(box)),
        ("gdi24", lambda: _gdi_grab(box, 24)),   # 驱动把 32bpp 写坏时换 24bpp
        ("bbox", lambda: ImageGrab.grab(bbox=box)),
        ("all_screens", _all_screens),
    )
    result = None
    tried = []
    for name, fn in ways:
        try:
            im = fn()
            if im is None:
                continue
            if im.mode != "RGB":
                im = im.convert("RGB")
            bad, pairs = channel_noise(im)
            broken = _broken_from_noise(bad, pairs)   # 不再重复扫描整图
        except Exception as exc:
            get_logger().warning("[截图] %s 抓屏失败：%r", name, exc)
            tried.append(name + "=ERR")
            continue
        tried.append(f"{name}={bad:.3f}/{pairs:.3f}{' BAD' if broken else ' OK'}")
        score = bad + pairs
        if result is None or score < result[0]:
            result = (score, name, im, broken)
        if not broken:
            break
    if result is None:
        raise RuntimeError("屏幕抓取失败：所有抓屏方式均不可用")
    noise, name, img, broken = result
    get_logger().info("[截图] 抓屏候选 %s → 采用 %s", " | ".join(tried), name)
    if broken:
        # 极端情况：该电脑所有抓屏路径都返回错位数据（虚拟显卡 / 16 位色深等）。
        # 仍要给用户一张能用的图，把亮绿/青/黄/紫伪影统一压成灰度。
        get_logger().warning("[截图] 所有抓屏方式均检测到通道错位（noise=%.3f，"
                             "方式=%s），已启用全色修复", noise, name)
        try:
            img = repair_channel_noise(img)
        except Exception as exc:
            get_logger().warning("[截图] 颜色修复失败：%r", exc)
    return img, (l, t, r, b)


def capture_cursor_monitor() -> Image.Image:
    """兼容旧调用：只返回截图（selftest 与旧流程用）。"""
    img, _ = capture_cursor_monitor_ex()
    return img


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------- 管理器（tkinter 无关，可在任何线程创建） ----------

class SnapManager:
    """把截图/钉屏能力接入主程序：注册 F1、弹出编辑器、钉本机/钉对面。

    所有与 tkinter 真正打交道的动作（建窗口）都通过 ``root.after(0, ...)`` 切回主线程，
    本对象本身可在任何线程创建。
    """

    def __init__(self, root, cfg,
                 get_peer_ip: Optional[Callable[[], str]] = None,
                 get_mode: Optional[Callable[[], str]] = None,
                 get_share: Optional[Callable[[], object]] = None,
                 on_status: Optional[Callable[[str], None]] = None):
        self.root = root
        self.cfg = cfg
        self.get_peer_ip = get_peer_ip
        self.get_mode = get_mode
        self.get_share = get_share
        self.on_status = on_status
        self.scfg = load_snap_config(cfg)
        self._hk_stop: Optional[threading.Event] = None
        self._hk_thread: Optional[threading.Thread] = None
        self._hk_id = 0xF1               # 热键 ID（与 F1 无关，仅本进程内唯一）
        self._hk_tid = []                # 热键消息循环线程的 OS 线程 ID（用于退出时唤醒）
        self._capturing = False        # 只保护「抓屏+建窗」这一小段，不再长期占用
        self._editors = set()          # 允许多个标注编辑器并存
        self._selector = None          # 当前冻结屏选区窗口（同时只保留一个）
        self._pins = set()             # 本机钉屏浮窗（抓屏时要保留并置顶，让它们被截进新图）
        self._esc_job = None           # Esc 轮询的 after job（只在有浮窗时运行）
        self._esc_prev = False        # Esc 边沿检测，避免一次长按连删多张
        self._esc_guard_until = 0.0   # 工作台刚关闭的短暂保护期，别把同一次 Esc 算到浮窗头上

    def _status(self, msg: str) -> None:
        try:
            if callable(self.on_status):
                self.on_status(msg)
        except Exception:
            pass

    # ---- 生命周期 ----

    def start(self) -> None:
        get_logger().info("[版本] 截图模块 build=%s", BUILD_TAG)
        if self.scfg.enabled:
            self._register_hotkey()

    def stop(self) -> None:
        self._unregister_hotkey()
        if self._esc_job is not None:
            try:
                self.root.after_cancel(self._esc_job)
            except Exception:
                pass
            self._esc_job = None

    def set_enabled(self, enabled: bool) -> None:
        self.scfg.enabled = bool(enabled)
        save_snap_config(self.cfg, self.scfg)
        if enabled:
            self._register_hotkey()
        else:
            self._unregister_hotkey()

    # ---- F1 热键（独立消息循环线程） ----

    def _register_hotkey(self) -> None:
        if self._hk_thread is not None:
            return
        stop = threading.Event()
        self._hk_stop = stop
        user32 = ctypes.windll.user32

        # 关键：argtypes 必须在线程真正使用它们之前设好（对 ctypes 函数是全局生效的）。
        try:
            user32.RegisterHotKey.argtypes = [wintypes.HWND, wintypes.INT,
                                              wintypes.UINT, wintypes.UINT]
            user32.RegisterHotKey.restype = wintypes.BOOL
            user32.UnregisterHotKey.argtypes = [wintypes.HWND, wintypes.INT]
            user32.UnregisterHotKey.restype = wintypes.BOOL
            user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG),
                                           wintypes.HWND, wintypes.UINT, wintypes.UINT]
            user32.GetMessageW.restype = wintypes.INT
            user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT,
                                                  wintypes.WPARAM, wintypes.LPARAM]
            user32.PostThreadMessageW.restype = wintypes.BOOL
        except Exception:
            pass

        def worker(tid_holder):
            # RegisterHotKey 的 hWnd 传 NULL 时，WM_HOTKEY 会投到「调用 RegisterHotKey
            # 的那个线程」的消息队列。因此必须在本消息循环线程里注册，否则消息被投到别的
            # 线程（主线程）被 tkinter 吞掉，F1 永远不触发。这正是之前 F1 失效的根因。
            if not user32.RegisterHotKey(0, self._hk_id, 0, VK_F1):
                get_logger().warning("[截图] 注册 F1 热键失败（可能被其它程序占用，如 Snipaste）")
                self._status("F1 注册失败（可能被其它程序占用）")
                return
            tid_holder.append(ctypes.windll.kernel32.GetCurrentThreadId())
            msg = wintypes.MSG()
            while not stop.is_set():
                r = user32.GetMessageW(ctypes.byref(msg), 0, 0, 0)
                if r == 0 or r == -1:
                    break
                if msg.message == WM_HOTKEY:
                    try:
                        self._on_hotkey()
                    except Exception:
                        pass
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            try:
                user32.UnregisterHotKey(0, self._hk_id)
            except Exception:
                pass

        tid_holder = []
        t = threading.Thread(target=worker, args=(tid_holder,),
                             name="snap-hotkey", daemon=True)
        t.start()
        self._hk_thread = t
        self._hk_tid = tid_holder  # 仅用于退出时 PostThreadMessageW 唤醒 GetMessageW

    def _unregister_hotkey(self) -> None:
        if self._hk_stop is not None:
            self._hk_stop.set()
            self._hk_stop = None
        # GetMessageW 会一直阻塞，光靠 stop 事件唤醒不了；必须往该线程队列里塞一个
        # WM_QUIT 让它从 GetMessageW 返回并退出循环（否则线程常驻、进程退出时拖泥带水）。
        if getattr(self, "_hk_tid", None):
            try:
                ctypes.windll.user32.PostThreadMessageW(self._hk_tid[0], WM_QUIT, 0, 0)
            except Exception:
                pass
            self._hk_tid = None
        self._hk_thread = None

    def _on_hotkey(self) -> None:
        # 切回主线程执行，避免在非 GUI 线程操作 tkinter
        try:
            self.root.after(0, lambda: self._trigger_capture("hotkey"))
        except Exception:
            pass

    def capture_now(self) -> None:
        """程序内部 / 自检用的手动入口：明确截本机，不受跨机让位规则影响。"""
        self._trigger_capture("manual")

    def _trigger_capture(self, source: str = "hotkey") -> None:
        if self._capturing:
            return                      # 仅防止「抓屏+建窗」这一瞬间的重入
        mode = "local"
        if self.get_mode is not None:
            try:
                mode = self.get_mode() or "local"
            except Exception:
                pass
        if mode == "remote_out" and source == "hotkey":
            # 鼠标已经切到对端屏幕，本机的光标只是停在边界，截本机没有意义。
            # 低级键盘钩子在 remote_out 下会把这次 F1 吞掉并转发给对端，对端
            # 注入后处于 remote_in，会命中它自己的 F1 热键并截它鼠标所在的屏。
            # 本台这里只给一句明确状态、绝不弹窗，也绝不关掉本机已有工作台，
            # 避免两台同时弹全屏工作台。
            get_logger().info("[截图] 鼠标在对端屏幕，F1 已转由对端截图")
            self._status("鼠标已切到对端屏幕 → 由对端截图（本台不弹窗）")
            return
        # 重要：不再因为「已有截图」而拒绝。标注编辑器、钉屏浮窗都可任意多张并存。
        # 唯一需要避让的是「冻结屏选区窗口」——若用户连按 F1，取消旧选区后重新截。
        if self._selector is not None:
            try:
                self._selector.abort()
            except Exception:
                pass
            self._selector = None
        # local / remote_in（被控但鼠标仍在本机屏幕）/ 手动入口：一律抓本机
        # GetCursorPos 所在的那台显示器，这正是「鼠标在哪就截哪」。
        self._capturing = True
        hidden = []
        try:
            # 只隐藏编辑器 / 旧工作台；钉屏浮窗要留在屏幕上并置顶，这样下一次
            # 截图能把已经钉住的图一起截进来（用户要求「拼在一起看」）。
            hidden = self._prepare_capture()
            try:
                self.root.update_idletasks()
                self.root.update()
            except Exception:
                pass
            # 隐藏编辑器后只需约一帧（16ms）让 DWM 把 Z 序 / 残影刷掉即可；
            # 原来的 80ms 相当于白等 4~5 帧，是「按 F1 后过一会儿才抓屏」的主因。
            time.sleep(0.02)
            img, rect = capture_cursor_monitor_ex()
        except Exception as exc:
            get_logger().warning("[截图] 抓取屏幕失败：%r", exc)
            self._status(f"抓取失败：{exc}")
            return
        finally:
            self._restore_overlays(hidden)
            self._capturing = False
        # 一体化工作台：F1 后一律先进「冻结屏 + 拖选区」，边框/手柄随时可调。
        # 设置页不再提供「默认整屏」开关，所以 initial_full 恒为 False。
        self._open_selector(img, rect, initial_full=False)

    # ---- 抓屏前的窗口准备（多次截图 + 钉图拼图的关键） ----

    def _prepare_capture(self):
        """隐藏编辑器，但把钉屏浮窗留在屏幕上并置顶。

        旧实现把 ``_pins`` 也 withdraw 了，导致第二张截图永远截不到第一张钉图。
        现在用户可以把多张钉图拼进一张新截图，所以它们必须可见且在最上层。
        """
        hidden = []
        for win in list(self._editors):
            try:
                if win.winfo_exists():
                    win.withdraw()
                    hidden.append(win)
            except Exception:
                pass
        if self._selector is not None:
            try:
                self._selector.withdraw()
            except Exception:
                pass
        for win in list(self._pins):
            try:
                if not win.winfo_exists():
                    continue
                win.deiconify()
                win.attributes("-topmost", True)
                win.lift()
            except Exception:
                pass
        return hidden

    def _restore_overlays(self, hidden):
        """只恢复被 withdraw 的编辑器；钉屏浮窗全程可见，不需要恢复。"""
        for win in hidden:
            try:
                if not win.winfo_exists():
                    continue
                win.deiconify()
                try:
                    win.attributes("-topmost", True)
                except Exception:
                    pass
            except Exception:
                pass

    # ---- 冻结屏框选 / 编辑器 / 钉屏（懒加载 tkinter 类） ----

    def _open_selector(self, img: Image.Image, rect,
                       initial_full: bool = False) -> None:
        """打开一体化工作台（冻结屏 + 选区 + 标注 + 输出，全程单窗口）。"""
        from .snap_gui import RegionSelector

        def _done(action, png, origin=None):
            self._selector = None
            self._esc_guard_until = time.monotonic() + 0.5
            self._on_editor_done(action, png, origin)

        def _cancel():
            self._selector = None
            self._esc_guard_until = time.monotonic() + 0.5
            self._status("已取消本次截图")

        try:
            # 抓屏阶段已做过颜色自检并在必要时修复，工作台不必再对整图
            # 扫一次（省 ~40ms）。其它入口未传该参数时仍保留原自检兜底。
            sel = RegionSelector(self.root, img, rect,
                                 on_done=_done, on_cancel=_cancel,
                                 initial_full=initial_full,
                                 channel_checked=True)
            self._selector = sel
            self._status("冻结屏幕：默认拖动选区、点图标切标注工具；悬停图标看说明；已钉的图会被一起截进来")
        except Exception as exc:
            self._selector = None
            get_logger().warning("[截图] 打开工作台失败：%r", exc)
            self._status(f"工作台打开失败：{exc}，已退回整屏编辑器")
            self._open_editor(img)      # 兜底：工作台建不起来也不能让截图功能整体失效

    def _open_editor(self, img: Image.Image) -> None:
        from .snap_gui import Editor

        def _done(action, png, origin=None):
            self._editors.discard(ed)
            self._on_editor_done(action, png, origin)

        try:
            ed = Editor(self.root, img, on_done=_done)
            self._editors.add(ed)
            # 用户点「关闭」直接销毁时不走 _done，这里也要摘除，避免多次截图累积死引用
            try:
                ed.bind("<Destroy>", lambda e: self._editors.discard(ed))
            except Exception:
                pass
        except Exception as exc:
            get_logger().warning("[截图] 打开编辑器失败：%r", exc)
            self._status(f"编辑器打开失败：{exc}")

    def _on_editor_done(self, action: str, png: bytes, origin=None) -> None:
        if action == "copy":
            self._copy_to_clipboard(png)
        elif action == "pin_local":
            self.show_pin_bytes(png, peer=False, origin=origin)
            self._status("已钉到本机屏幕（选区旁略微偏移 · 拖拽/滚轮缩放 · Esc 或右键删除）")
        elif action == "pin_peer":
            self.pin_to_peer(png, origin)
        elif action == "save":
            self._status("截图已保存到本机")

    def _pin_offset_for(self, origin, data):
        """算出钉图相对选区的「一小截」偏移，让新钉的图肉眼可见。

        基础偏移取 ``PinWindow.PIN_OFFSET``；已有浮窗越多再按 ``PIN_CASCADE``
        小幅级联（封顶 ``PIN_CASCADE_MAX`` 级），既不会让多张钉图完全叠住，
        也不会把「钉在选区附近」变成「跑到别处」。选区贴虚拟屏右 / 下边缘时
        把偏移方向翻到左 / 上，实在放不下就贴边，保证整张图仍在屏幕内。
        """
        try:
            from .snap_gui import PinWindow
            base = PinWindow.PIN_OFFSET
            step, cap = PinWindow.PIN_CASCADE, PinWindow.PIN_CASCADE_MAX
        except Exception:                  # 无 tkinter 环境也能算出安全的默认值
            base, step, cap = (16, 16), 8, 4
        n = min(len(self._pins), cap)
        dx = base[0] + n * step
        dy = base[1] + n * step
        if origin:
            try:
                vx, vy, vw, vh = W.virtual_screen()
                iw, ih = Image.open(io.BytesIO(data)).size
                ox, oy = int(origin[0]), int(origin[1])
                if ox + dx + iw > vx + vw:
                    dx = -dx if ox - dx >= vx else max(0, vx + vw - iw - ox)
                if oy + dy + ih > vy + vh:
                    dy = -dy if oy - dy >= vy else max(0, vy + vh - ih - oy)
            except Exception:
                pass
        return (dx, dy)

    def show_pin_bytes(self, data: bytes, peer: bool = False, origin=None, src_dpi=0) -> None:

        def _go():
            try:
                from .snap_gui import PinWindow
                # origin = 选区左上角的虚拟屏坐标；有就钉在选区旁边（略微偏移），
                # 没有才退回 Tk 默认位置。偏移在创建窗口的这一刻算，_pins 最准。
                offset = self._pin_offset_for(origin, data)
                pin = PinWindow(self.root, data, pos=origin, offset=offset, src_dpi=src_dpi)
                # 登记浮窗：抓屏时要保留并置顶，让用户把钉图拼进新截图。
                self._pins.add(pin)
                try:
                    pin.bind("<Destroy>", lambda e: self._pins.discard(pin))
                except Exception:
                    pass
                self._start_esc_poll()
            except Exception as exc:
                get_logger().warning("[截图] 打开钉屏失败：%r", exc)
        try:
            self.root.after(0, _go)
        except Exception:
            pass

    # ---- Esc 删除钉屏浮窗（观察按键，不拦截，其它程序的 Esc 照常生效） ----

    def _start_esc_poll(self):
        """只在有浮窗时跑一个 120ms 的轻量轮询，浮窗全关即自动停止。"""
        if self._esc_job is not None:
            return
        try:
            self._esc_job = self.root.after(120, self._esc_tick)
        except Exception:
            self._esc_job = None

    def _esc_tick(self):
        self._esc_job = None
        pins = []
        for p in list(self._pins):
            try:
                if p.winfo_exists():
                    pins.append(p)
            except Exception:
                pass
        if not pins:
            return                                   # 没有浮窗，轮询结束
        try:
            down = bool(ctypes.windll.user32.GetAsyncKeyState(0x1B) & 0x8000)
        except Exception:
            down = False
        # 工作台 / 编辑器的 Esc 是「取消截图」，不能顺手把钉图也删了
        busy = (self._selector is not None or bool(self._editors)
                or time.monotonic() < self._esc_guard_until)
        if down and not self._esc_prev and not busy:
            self._close_pin_at_cursor(pins)
        self._esc_prev = down
        try:
            self._esc_job = self.root.after(120, self._esc_tick)
        except Exception:
            self._esc_job = None

    def _close_pin_at_cursor(self, pins):
        """优先删鼠标所在的那张；只有一张时（刚钉完）无条件删它。"""
        target = None
        try:
            cur = W.get_cursor_pos()
        except Exception:
            cur = None
        if cur:
            cx, cy = cur
            for p in pins:
                try:
                    x, y = p.winfo_rootx(), p.winfo_rooty()
                    if (x <= cx < x + p.winfo_width()
                            and y <= cy < y + p.winfo_height()):
                        target = p
                        break
                except Exception:
                    pass
        if target is None and len(pins) == 1:
            target = pins[0]
        if target is not None:
            try:
                target.close()
            except Exception:
                try:
                    target.destroy()
                except Exception:
                    pass

    @staticmethod
    def make_pin_name(origin, src_dpi=0):
        """生成钉屏文件名：把选区坐标（及源 DPI）编码进去，对端据此还原位置与缩放。

        兼容两种格式：旧 ``pin@x_y.png``（无 DPI）与新 ``pin@x_y@dpi.png``。
        """
        if origin:
            try:
                if src_dpi:
                    return "pin@%d_%d@%d.png" % (int(origin[0]), int(origin[1]), int(src_dpi))
                return "pin@%d_%d.png" % (int(origin[0]), int(origin[1]))
            except Exception:
                pass
        return "pin.png"

    @staticmethod
    def parse_pin_name(name):
        """解析钉屏文件名 → (origin_x, origin_y, src_dpi)。

        兼容旧格式 ``pin@x_y.png``（src_dpi=0）与新格式 ``pin@x_y@dpi.png``。
        坐标可为负（副屏在左 / 上时虚拟屏坐标为负）。
        """
        name = str(name or "")
        if not (name.startswith("pin@") and name.endswith(".png")):
            return (None, None, 0)
        body = name[4:-4]
        try:
            if "@" in body:
                coord, dpi_s = body.split("@", 1)
                dpi = int(dpi_s)
            else:
                coord, dpi = body, 0
            xs, ys = coord.split("_")
            return (int(xs), int(ys), dpi)
        except Exception:
            pass
        return (None, None, 0)

    def pin_to_peer(self, data: bytes, origin=None) -> None:
        """钉到对面电脑：经 share 通道发送（kind="pin"），对端接收时直接开钉屏窗。"""
        share = self.get_share() if self.get_share is not None else None
        if share is None:
            get_logger().warning("[截图] 文件共享未启用，无法钉到对面")
            return
        ip = ""
        if self.get_peer_ip is not None:
            try:
                ip = (self.get_peer_ip() or "").strip()
            except Exception:
                ip = ""
        if not ip:
            get_logger().warning("[截图] 尚未连上对面电脑，无法钉到对面")
            return
        # 位置与源 DPI 编码进文件名（不改动 share 协议 / 图片字节）：对端收到后
        # 解析，既能把钉图钉在选区附近（各自叠加同样的「略微偏移」），又能按
        # 「本机 DPI ÷ 源 DPI」缩放，抵消两台机器分辨率 / 缩放不同导致的放大缩小。
        try:
            src_dpi = int(W.get_system_dpi() or 0)
        except Exception:
            src_dpi = 0
        try:
            name = self.make_pin_name(origin, src_dpi)
        except Exception:
            name = "pin.png"
        try:
            share.send_bytes(name, data, kind="pin")
            get_logger().info("[截图] 已发起钉到对面电脑")
        except Exception as exc:
            get_logger().warning("[截图] 钉到对面失败：%r", exc)

    def _copy_to_clipboard(self, png: bytes) -> None:
        from .clip import set_clipboard_items

        try:
            fd, tmp = tempfile.mkstemp(prefix="mwbpy-pin-", suffix=".png")
            os.close(fd)
            with open(tmp, "wb") as f:
                f.write(png)
            try:
                hwnd = int(self.root.winfo_id())
            except Exception:
                hwnd = None
            ok = set_clipboard_items(image_path=tmp, hwnd=hwnd)
            if ok:
                get_logger().info("[截图] 图片已放入剪贴板，可直接 Ctrl+V / 双击 Ctrl 发送")
                self._status("已复制到剪贴板（可 Ctrl+V / 双击 Ctrl 发送对端）")
            else:
                get_logger().warning("[截图] 写入剪贴板失败（可能被其它程序占用）")
                self._status("复制到剪贴板失败（可能被其它程序占用）")
        except Exception as exc:
            get_logger().warning("[截图] 复制失败：%r", exc)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
