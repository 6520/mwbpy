# -*- coding: utf-8 -*-
"""截图工作台、标注编辑器与钉屏浮窗（tkinter 相关，懒加载）。

这些类只在用户真正截图时才被 SnapManager 懒加载，因此本模块顶层 import tkinter
不会影响 ``import mwbpy.snap`` 在无 tkinter 环境下的可用性。

正常流程只有 **一个窗口**：RegionSelector 冻结屏幕 → 框选 → 在选区下方的浮动
工具条上标注 / 复制 / 钉本机 / 钉对面 / 保存。Editor 仅作为「工作台建不起来」
时的异常兜底保留，不再出现在正常流程里。
"""

import io
import tkinter as tk
from tkinter import colorchooser, font as tkfont, messagebox, simpledialog, ttk

from PIL import Image, ImageDraw, ImageFont, ImageTk

from . import win32 as W
from .snap import _is_channel_broken, _png_bytes, repair_channel_noise

# 工具：选择/裁剪、箭头、矩形、文字、画笔
TOOLS = (("select", "裁剪(拖选)"), ("arrow", "箭头"), ("rect", "矩形"),
         ("text", "文字"), ("pen", "画笔"))
PALETTE = ("#ff3b30", "#ff9500", "#ffcc00", "#34c759", "#007aff",
           "#af52de", "#ffffff", "#000000")
DEFAULT_PEN_W = 3


# ---------- DPI 自适应（100% 大屏 / 200% 高分屏视觉尺寸一致） ----------

def ui_scale() -> float:
    """把工作台 UI 尺寸从「200% DPI 设计基准」换算到当前屏幕。

    程序声明了 DPI 感知，Tk 用的是**物理像素**：200% 屏 2880 宽、100% 屏
    1920 宽。固定 56px 的图标按钮在低 DPI 大屏上占屏比例大 1.5 倍、物理
    尺寸也更大，用户会觉得「特别大」。以 192dpi（200%）为 1.0 基准按 DPI
    线性缩小，给 0.7 下限避免低 DPI 屏上缩到看不清。

    模块级函数而非方法：自检可以 monkeypatch 成 0.7 来模拟 100% 屏。
    """
    try:
        dpi = float(W.get_system_dpi())
    except Exception:
        return 1.0
    if dpi <= 0:
        return 1.0
    return max(0.7, min(1.0, dpi / 192.0))


def _px(v, scale) -> int:
    """按 UI 缩放因子取整，最小 1 像素。"""
    return max(1, int(round(v * scale)))


# ---------- 公共渲染（Canvas 预览 / PIL 导出，工作台与旧编辑器共用） ----------

def copy_shapes(shapes):
    """深拷贝图形列表（pen 的 points 是列表，浅拷贝会串改历史）。"""
    out = []
    for s in shapes:
        t = dict(s)
        if "points" in t:
            t["points"] = list(t["points"])
        out.append(t)
    return out


def draw_canvas_shape(canvas, s, scale=1.0, ox=0, oy=0):
    """在 Canvas 上画一个标注图形。s 的坐标是图片坐标，
    画布坐标 = 图片坐标 * scale + (ox, oy)。"""
    col = s.get("color", "#ff3b30")
    w = max(1, int(s.get("w", DEFAULT_PEN_W) * scale))
    t = s["type"]
    px = lambda v: v * scale + ox
    py = lambda v: v * scale + oy
    if t in ("arrow", "rect", "select"):
        x1, y1, x2, y2 = px(s["x1"]), py(s["y1"]), px(s["x2"]), py(s["y2"])
        if t == "select":
            canvas.create_rectangle(x1, y1, x2, y2, outline=col,
                                    width=max(2, w), dash=(6, 4))
        elif t == "rect":
            canvas.create_rectangle(x1, y1, x2, y2, outline=col, width=w)
        else:
            canvas.create_line(x1, y1, x2, y2, fill=col, width=w,
                               arrow=tk.LAST, arrowshape=(w * 3, w * 3, w))
    elif t == "pen":
        pts = [(px(a), py(b)) for a, b in s["points"]]
        if len(pts) > 1:
            canvas.create_line(pts, fill=col, width=w, smooth=True,
                               capstyle="round")
    elif t == "text":
        # 必须用负号「像素字号」：正数字号是点数，会被 tk scaling 放大，
        # 200% 屏上预览文字会比烧进 PNG 的成品大好几倍。
        canvas.create_text(px(s["x"]), py(s["y"]), text=s["text"],
                           fill=col, font=(None, -max(8, int(s["size"] * scale))),
                           anchor="nw")


def draw_pil_shape(d: ImageDraw.ImageDraw, s):
    """把一个标注图形烧进 PIL ImageDraw（坐标须已是目标图坐标）。"""
    col = s.get("color", "#ff3b30")
    w = max(1, int(s.get("w", DEFAULT_PEN_W)))
    t = s["type"]
    if t == "rect":
        d.rectangle([s["x1"], s["y1"], s["x2"], s["y2"]], outline=col, width=w)
    elif t == "arrow":
        x1, y1, x2, y2 = s["x1"], s["y1"], s["x2"], s["y2"]
        d.line([(x1, y1), (x2, y2)], fill=col, width=w)
        _arrow_head(d, x1, y1, x2, y2, w, col)
    elif t == "pen":
        if len(s["points"]) > 1:
            d.line(s["points"], fill=col, width=w, joint="curve")
    elif t == "text":
        f = _pil_font(s.get("size", 18))
        d.text((s["x"], s["y"]), s["text"], fill=col, font=f)


def shift_shape(s, dx, dy):
    """把图形从「冻结全屏坐标」平移到「裁剪图坐标」。"""
    if not dx and not dy:
        return s
    t = dict(s)
    for k in ("x1", "x2", "x"):
        if k in t:
            t[k] -= dx
    for k in ("y1", "y2", "y"):
        if k in t:
            t[k] -= dy
    if t["type"] == "pen":
        t["points"] = [(a - dx, b - dy) for a, b in s["points"]]
    return t


def render_annotated_png(img, shapes, box=None):
    """按 box 裁剪并把 shapes 平移后烧录，返回 PNG 字节。

    工作台里标注始终画在「冻结全屏」坐标系，输出时才裁到选区——这样用户
    随时改选区也不会让已画好的标注错位。
    """
    if box:
        l, t, r, b = (int(round(v)) for v in box)
        l, t = max(0, l), max(0, t)
        r, b = min(img.width, r), min(img.height, b)
        out = img.crop((l, t, r, b)) if r > l and b > t else img.copy()
        dx, dy = l, t
    else:
        out, dx, dy = img.copy(), 0, 0
    d = ImageDraw.Draw(out)
    for s in shapes:
        draw_pil_shape(d, shift_shape(s, dx, dy))
    return _png_bytes(out)


# ---------- 一体化截图工作台（冻结屏 + 选区 + 标注 + 输出，单窗口） ----------

class RegionSelector(tk.Toplevel):
    """一个窗口完成「冻结屏幕 → 框选区域 → 标注 → 复制 / 钉屏 / 保存」。

    **不再弹第二个编辑器窗口**，也**没有「锁定 / 改选区」阶段**：选区边框与
    8 个白色手柄始终可见、随时可拖拽调整；框外拖拽重选。

    鼠标默认是「移动」这个正常模式：框内拖拽 = 整体移动选区；点了「箭头 /
    矩形 / 文字 / 画笔」才切成对应标注工具，此时框内拖拽才画标注；点「移动」
    可随时回到默认模式。Ctrl/Alt + 框内拖拽在标注模式下也能临时移动选区。
    已画的标注用冻结全屏坐标保存，改选区不会错位、不会丢失。文字直接在冻结
    画面上开 Entry 输入，标注固定红色。

    工具条在选区框下方、**只有一排**，含 移动/箭头/矩形/文字/画笔 + 撤销 +
    输出；按用户要求全部用 Canvas 矢量图标（不画中文标签，不用外部图片），
    没有重做按钮（Ctrl+Y 快捷键仍可用），也没有调色/色板、确定/整屏/重选/
    取消/改选区这些流程按钮。按钮是大号方形，尺寸随屏幕可用宽度自适应，
    小屏不拥挤、大屏不拉伸。鼠标悬停会高亮按钮并在其上方弹出「名称 · 用途」
    气泡——这是唯一的提示，屏幕顶部不再有重复的提示条。
    Enter = 整屏；Esc / 「关闭」= 取消。

    输出回调 ``on_done(action, png_bytes, origin)``，action ∈ copy/pin_local/
    pin_peer/save；origin 是选区左上角对应的**虚拟屏坐标**，供钉屏浮窗在选区
    附近（略微偏移）显示；
    ``on_cancel()`` 在取消 / 关闭时触发；abort() 供外部（连按 F1）强制关闭。
    """

    HANDLE = 9            # 手柄命中半径（像素）
    MIN_SIZE = 10         # 小于此尺寸视为误点
    BTN_H, BTN_GAP = 26, 6
    PANEL_PAD = 10
    TOOLBAR_MAX_W = 760      # 大屏上限：按钮不被拉得过宽
    TOOLBAR_MARGIN = 12      # 工具条距屏幕左右边缘的最小距离
    BTN_MIN, BTN_MAX = 34, 56   # 方形按钮边长（图标按钮，比旧文字按钮大得多）
    TOOLBAR_TOP_MIN = 8          # 工具条 / 气泡距屏幕顶部的最小距离
    # 画面内嵌文字输入框：用「像素字号（负号）」而不是点数字号，200% DPI 下
    # 点数字号会被放大一倍，把 30px 高的框挤成一条线；现在框高 / 字号 / 宽度
    # 统一按物理像素给，输入框明显更高更好打字。
    TEXT_ENTRY_W = 320
    TEXT_ENTRY_H = 42
    TEXT_FONT_PX = 18
    # 图标悬停气泡：字体从 13px 放大到 19px，内边距同步加大，长中文说明也能看清
    TOOLTIP_FONT_PX = 19
    TOOLTIP_PAD = 11
    TOOLTIP_GAP = 46             # 气泡底边与按钮顶边的距离（字号变大后要拉开）
    DIM = 0.55            # 选区外压暗强度（纯 PIL 合成，绝不用 Tk stipple）
    FIXED_COLOR = "#ff3b30"   # 标注固定红色，不再提供调色/色板

    # 图标按钮的「名称 · 用途」：去掉中文标签后只靠悬停气泡说明
    TIPS = {
        "t:select":    ("移动", "框内拖拽整体移动选区（默认）"),
        "t:arrow":     ("箭头", "框内拖拽画箭头"),
        "t:rect":      ("矩形", "框内拖拽画矩形框"),
        "t:text":      ("文字", "在画面上点一下直接输入文字"),
        "t:pen":       ("画笔", "框内按住拖动自由涂画"),
        "undo":        ("撤销", "撤销上一笔（右键 / Ctrl+Z 同样可用）"),
        "copy":        ("复制", "把成品写入剪贴板，不自动发对端"),
        "pin_local":   ("钉本机", "把成品钉在本机屏幕上"),
        "pin_peer":    ("钉对面", "把成品钉到另一台电脑屏幕上"),
        "save":        ("保存", "把成品另存为 PNG 文件"),
        "close":       ("关闭", "放弃本次截图（Esc 同样可用）"),
    }

    def __init__(self, master, img: Image.Image, rect, on_done, on_cancel=None,
                 initial_full=False, channel_checked=False):
        super().__init__(master)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self._img = img.convert("RGB") if img.mode != "RGB" else img
        # 最后一道防线：不管上层抓屏有没有漏判，进工作台前先自检一次。
        # 这样冻结画面和最终导出用的是同一张已修好的图，用户不可能再拿到花屏。
        # F1 主链路的 capture_cursor_monitor_ex 已经自检 + 修复过，传入
        # channel_checked=True 跳过这一次全图逐像素扫描（实测约 40ms）。
        try:
            if not channel_checked and _is_channel_broken(self._img):
                self._img = repair_channel_noise(self._img)
        except Exception:
            pass
        self._rect = tuple(int(v) for v in rect)
        self._on_done = on_done
        self._on_cancel = on_cancel
        self._sel = None                 # [x1,y1,x2,y2]，冻结图坐标
        self._sel_drag = None            # 选区拖拽 (mode, sx, sy, orig_sel)
        self._drag = None                # 标注中的临时图形
        self._buttons = []               # [(x1,y1,x2,y2,action)]
        self._btn_items = {}             # action -> 按钮底色矩形 canvas id
        self._tip_items = []             # 悬停气泡的 canvas id
        self._hover_act = None           # 当前悬停的按钮 action
        self._dark = None                # 预压暗底图（PIL blend 整个会话只做一次）
        self._dark_tkimg = None          # 压暗底图 PhotoImage（整个会话只转换一次）
        self._bright_tk = None           # 选区亮窗 PhotoImage（拖动时只重裁选区小块）
        self._text_entry = None          # 画面内嵌文字输入框（不弹独立窗口）
        self._text_pos = None
        self._closed = False

        # 标注状态（历史只存图形，冻结图不变，省内存）
        # 默认「移动」= 正常鼠标模式：框内拖拽整体移动选区；
        # 点箭头/矩形/文字/画笔后才切到标注工具。
        self.tool = tk.StringVar(value="select")
        self.color = self.FIXED_COLOR
        self.pen_w = DEFAULT_PEN_W
        self.shapes = []
        self.history = []
        self.hist_idx = -1
        self.scale = 1.0                 # 冻结画面 1:1 显示

        # DPI 自适应：类常量是 200% 高分屏上的设计基准值，这里一次性换算成
        # 当前屏幕该用的实际像素。100% 大屏整体缩小，图标/输入框/气泡不再
        # 显得特别大；200% 屏 s=1.0，观感与之前完全一致。
        s = ui_scale()
        self.ui = s
        self.ui_panel_pad = _px(self.PANEL_PAD, s)
        self.ui_max_w = _px(self.TOOLBAR_MAX_W, s)
        self.ui_margin = _px(self.TOOLBAR_MARGIN, s)
        self.ui_btn_min = _px(self.BTN_MIN, s)
        self.ui_btn_max = _px(self.BTN_MAX, s)
        self.ui_top_min = _px(self.TOOLBAR_TOP_MIN, s)
        self.ui_gap = max(4, _px(8, s))
        self.ui_gap_small = max(3, _px(6, s))
        self.ui_gap_tiny = max(2, _px(4, s))
        self.ui_btn_floor = max(16, _px(24, s))
        self.ui_text_w = _px(self.TEXT_ENTRY_W, s)
        self.ui_text_h = _px(self.TEXT_ENTRY_H, s)
        self.ui_text_font = max(10, _px(self.TEXT_FONT_PX, s))
        self.ui_tip_font = max(11, _px(self.TOOLTIP_FONT_PX, s))
        self.ui_tip_pad = max(5, _px(self.TOOLTIP_PAD, s))
        self.ui_tip_gap = max(24, _px(self.TOOLTIP_GAP, s))
        self.ui_border = max(1, _px(2, s))
        self.ui_handle = max(2, _px(4, s))
        self.ui_line = max(1, _px(3, s))
        self.ui_tag_w = _px(112, s)
        self.ui_tag_h = max(14, _px(20, s))
        self.ui_tag_font = max(9, _px(11, s))
        self.pen_w = max(1, _px(DEFAULT_PEN_W, s))   # 画笔线宽同步缩放
        self._push()

        self._build()
        if initial_full:
            # 关掉框选开关时：整屏即选区，边框仍可随时缩小调整。
            self._sel = [0, 0, self._img.width, self._img.height]
        self._draw()

    # ---- 窗口搭建 ----

    def _build(self):
        l, t, r, b = self._rect
        w, h = max(1, r - l), max(1, b - t)
        if (w, h) != self._img.size:      # 保险：让冻结画面严格贴合该显示器
            self._img = self._img.resize((w, h))
        # overrideredirect 窗口支持负坐标；副屏在主屏左/上时必须保留负号
        self.geometry(f"{w}x{h}+{l}+{t}")
        self.canvas = tk.Canvas(self, width=w, height=h, highlightthickness=0,
                                bd=0, cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self._down)
        self.canvas.bind("<B1-Motion>", self._move)
        self.canvas.bind("<ButtonRelease-1>", self._up)
        self.canvas.bind("<Button-3>", self._right_click)
        self.canvas.bind("<Motion>", self._on_hover)
        # 窗口级绑定同时兜住「内嵌文字输入框没抢到焦点」的情况：
        # 有输入框时 Return 提交文字 / Esc 取消输入，否则才走整图确认 / 取消。
        self.bind("<Escape>", lambda e: self._on_escape())
        self.bind("<Return>", lambda e: self._on_return())
        self.bind("<KP_Enter>", lambda e: self._on_return())
        self.bind("<Control-z>", lambda e: self._undo())
        self.bind("<Control-y>", lambda e: self._redo())
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        try:
            self.deiconify()
            self.lift()
            self.focus_force()           # 让 Enter / Esc / Ctrl+Z 能收到
        except Exception:
            pass

    def _with_dialog(self, fn):
        """弹子对话框时临时取消置顶，否则全屏 topmost 工作台会把输入框盖住。"""
        try:
            self.attributes("-topmost", False)
        except Exception:
            pass
        try:
            return fn()
        finally:
            try:
                self.attributes("-topmost", True)
                self.lift()
                self.focus_force()
            except Exception:
                pass

    # ---- 绘制 ----

    def _ensure_dark_tk(self):
        """把压暗效果预烧进「显示用」底图（成品导出仍用干净的 self._img）。

        曾经用 Canvas 的 ``stipple="gray50"`` 矩形压暗选区外，在 Windows 32 位
        色深 / 部分显卡驱动下会渲染成成片绿色、青色、黄色点阵（像素呈 R/B
        通道互换成对出现的特征），整张冻结画面像花屏。改用 PIL 合成后 Canvas
        只贴一张普通 RGB 位图，不再有任何 stipple 图层。

        性能关键（2026-11-11）：压暗底图在整个截图会话里**永不变**，blend 与
        PhotoImage 转换各只做一次。旧版把"选区亮窗"也烧进这张全屏位图，导致
        拖动选区时每个鼠标事件都要全屏 copy+crop+paste+PhotoImage（几十 ms），
        画框不跟手；现在亮窗改为独立的小块裁剪（见 _draw_sel_ui）。
        """
        if self._dark_tkimg is not None:
            return
        w, h = self._img.size
        if self._dark is None:
            self._dark = Image.blend(
                self._img, Image.new("RGB", (w, h), (0, 0, 0)), self.DIM)
        self._dark_tkimg = ImageTk.PhotoImage(self._dark)

    def _draw_sel_ui(self):
        """只画「选区层」：亮窗 + 边框 + 8 手柄 + 尺寸标签，全部挂 selui tag。

        亮窗从干净原图裁出选区贴在压暗底图之上（视觉与旧的"烧进位图"完全
        等价），但拖动时只重裁选区大小的小块，不再是全屏 PIL 操作。
        拖动热路径只 delete("selui") + 调本函数，底图/标注/工具栏全部不动。
        """
        if self._sel is None:
            return
        c = self.canvas
        w, h = self._img.size
        x1, y1, x2, y2 = (int(v) for v in self._sel)
        x1c, y1c = max(0, x1), max(0, y1)
        x2c, y2c = min(w, x2), min(h, y2)
        if x2c > x1c and y2c > y1c:
            self._bright_tk = ImageTk.PhotoImage(self._img.crop((x1c, y1c, x2c, y2c)))
            c.create_image(x1c, y1c, image=self._bright_tk, anchor="nw",
                           tags=("selui",))
        # 边框与手柄「始终」显示：不再有锁定阶段，任何时候都能直接拖着调整。
        c.create_rectangle(x1, y1, x2, y2, outline="#ff3b30",
                           width=self.ui_border, tags=("selui",))
        hs = self.ui_handle
        for hx, hy in ((x1, y1), (x2, y1), (x1, y2), (x2, y2),
                       ((x1 + x2) // 2, y1), ((x1 + x2) // 2, y2),
                       (x1, (y1 + y2) // 2), (x2, (y1 + y2) // 2)):
            c.create_rectangle(hx - hs, hy - hs, hx + hs, hy + hs,
                               fill="#ffffff", outline="#ff3b30", width=1,
                               tags=("selui",))
        self._draw_size_tag(x1, y1, x2, y2)

    def _draw(self):
        c = self.canvas
        c.delete("all")
        self._buttons = []
        self._ensure_dark_tk()
        c.create_image(0, 0, image=self._dark_tkimg, anchor="nw")
        self._draw_sel_ui()
        # 标注画在压暗层之上，保证选区内的笔迹清晰
        for s in self.shapes:
            draw_canvas_shape(c, s, 1.0)
        if self._drag:
            draw_canvas_shape(c, self._drag, 1.0)
        # 拖新框过程中隐藏功能条：刚按下第一个点还没框完时不该出现，
        # 松手框完（_up 置 _sel_drag=None）再显示。拖已有选区（move/resize）
        # 不隐藏——那不是画框，功能条继续可用。
        if not (self._sel_drag and self._sel_drag[0] == "new"):
            self._draw_toolbar()
        # 顶部提示条已按用户要求移除：图标悬停气泡是唯一提示，不再重复占屏。
        # delete("all") 之后 canvas id 会被复用，必须先丢掉旧气泡的 id，
        # 否则 _draw_tooltip 的 c.delete(旧 id) 会误删刚画好的图标。
        self._tip_items = []
        self._draw_tooltip()

    def _draw_size_tag(self, x1, y1, x2, y2):
        c = self.canvas
        th = self.ui_tag_h
        ty = y1 - th - 4 if y1 >= th + 6 else y1 + 4
        c.create_rectangle(x1, ty, x1 + self.ui_tag_w, ty + th,
                           fill="#101010", outline="", tags=("selui",))
        c.create_text(x1 + max(3, _px(6, self.ui)), ty + th // 2,
                      text=f"{x2 - x1} × {y2 - y1}",
                      fill="#ffffff", font=("Consolas", -self.ui_tag_font),
                      anchor="w", tags=("selui",))

    def _toolbar_items(self):
        """单排工具条：(名称, 动作, 保留权重)。

        按钮上**不画任何文字**，名称只用于悬停气泡（见 TIPS）。
        默认「移动」是正常鼠标模式；点了箭头/矩形/文字/画笔才切成标注工具。
        按用户要求删掉「重做」按钮（Ctrl+Y 快捷键仍可用），所有按钮只排一排。
        """
        return [
            ("移动", "t:select", 1.0),
            ("箭头", "t:arrow", 1.0), ("矩形", "t:rect", 1.0),
            ("文字", "t:text", 1.0), ("画笔", "t:pen", 1.0),
            ("撤销", "undo", 1.0),
            ("复制", "copy", 1.0), ("保存", "save", 1.0),
            ("钉本机", "pin_local", 1.0), ("钉对面", "pin_peer", 1.0),
            ("关闭", "close", 1.0),
        ]

    def _toolbar_layout(self):
        """一排「方形图标按钮」按屏幕可用宽度整体缩放。

        全是等边方形，因此不再需要按中文标签字数分配宽度；图标是矢量图元，
        随按钮一起等比放大。大屏封顶 BTN_MAX 像素/格，小屏整体缩小但仍是
        一排、不重叠、不超屏。字号（气泡 / 提示条）仍必须用像素（负号 size）：
        Tk 的点数字号会乘 tk scaling，200% 缩放时 9pt 会渲染成 24px。
        """
        w = self._img.width
        items = self._toolbar_items()
        n = len(items)
        m = self.ui_margin
        avail = max(self.ui_btn_floor * n, min(w - m * 2, self.ui_max_w))
        gap = self.ui_gap if avail >= _px(600, self.ui) else self.ui_gap_small
        size = max(self.ui_btn_min,
                   min(self.ui_btn_max, (avail - gap * (n - 1)) // n))
        if size * n + gap * (n - 1) > w - 2 * m:      # 极窄屏兜底
            gap = self.ui_gap_tiny
            size = max(self.ui_btn_floor,
                       (w - 2 * m - gap * (n - 1)) // n)
        widths = [size] * n
        font_px = max(9, _px(13, self.ui)) if size >= _px(48, self.ui) \
            else max(9, _px(12, self.ui))
        return items, widths, gap, size, font_px

    def _btn_fill(self, act):
        """按钮底色：选中蓝 / 输出绿 / 钉屏橙 / 普通深灰，悬停时整体提亮。"""
        hover = act == self._hover_act
        if act == "t:" + self.tool.get():
            return "#3a9dff" if hover else "#007aff"
        if act in ("copy", "save"):
            return "#3da043" if hover else "#2e7d32"      # 输出类：绿
        if act in ("pin_local", "pin_peer"):
            return "#fb8c00" if hover else "#ef6c00"      # 钉屏类：橙
        return "#555555" if hover else "#333333"

    def _refresh_btn_fills(self):
        """悬停变化时只改按钮底色/描边，绝不重绘整张冻结画面。"""
        c = self.canvas
        for act, rid in self._btn_items.items():
            hot = act == self._hover_act
            try:
                c.itemconfigure(rid, fill=self._btn_fill(act),
                                outline="#ffffff" if hot else "#888888",
                                width=2 if hot else 1)
            except tk.TclError:
                pass

    # ---- 图标（纯 Canvas 矢量图元，零文字、零外部图片资源） ----

    def _draw_icon(self, c, act, cx, cy, size, bg):
        """在按钮中心画一个白色线框图标；坐标全部按 size 等比缩放。"""
        r = size * 0.30
        lw = self.ui_line if size >= _px(46, self.ui) else max(1, self.ui_line - 1)
        WH = "#ffffff"

        def L(pts, **kw):
            o = dict(fill=WH, width=lw, capstyle="round", joinstyle="round")
            o.update(kw)
            return c.create_line(*[v for p in pts for v in p], **o)

        def R(box, **kw):
            o = dict(outline=WH, width=lw)
            o.update(kw)
            return c.create_rectangle(*box, **o)

        def O(box, **kw):
            o = dict(outline=WH, width=lw)
            o.update(kw)
            return c.create_oval(*box, **o)

        def P(pts, **kw):
            # 用按钮底色填充而不是空字符串：部分 Tk 版本对 -fill "" 会报未知颜色
            o = dict(outline=WH, width=lw, fill=bg)
            o.update(kw)
            return c.create_polygon(*[v for p in pts for v in p], **o)

        def PIN(px, py, pr):
            """大头针：圆帽 + 帽沿 + 针。pin_peer 在右侧再加一个箭头。"""
            L([(px, py + pr * 0.10), (px, py + pr * 0.92)])
            O((px - pr * 0.55, py - pr * 0.78, px + pr * 0.55, py + pr * 0.16))
            L([(px - pr * 0.80, py - pr * 0.30), (px + pr * 0.80, py - pr * 0.30)])

        shape = (int(r * 0.52), int(r * 0.66), int(r * 0.24))

        if act == "t:select":                 # 四向箭头 = 移动
            L([(cx - r, cy), (cx + r, cy)])
            L([(cx, cy - r), (cx, cy + r)])
            a = r * 0.34
            L([(cx - r + a, cy - a), (cx - r, cy), (cx - r + a, cy + a)])
            L([(cx + r - a, cy - a), (cx + r, cy), (cx + r - a, cy + a)])
            L([(cx - a, cy - r + a), (cx, cy - r), (cx + a, cy - r + a)])
            L([(cx - a, cy + r - a), (cx, cy + r), (cx + a, cy + r - a)])
        elif act == "t:arrow":                # 斜向箭头
            L([(cx - r * 0.85, cy + r * 0.85), (cx + r * 0.72, cy - r * 0.72)],
              arrow="last", arrowshape=shape)
        elif act == "t:rect":                 # 矩形框
            R((cx - r, cy - r * 0.72, cx + r, cy + r * 0.72))
        elif act == "t:text":                 # 线段组成的 T
            L([(cx - r * 0.78, cy - r * 0.62), (cx + r * 0.78, cy - r * 0.62)])
            L([(cx, cy - r * 0.62), (cx, cy + r * 0.68)])
            L([(cx - r * 0.38, cy + r * 0.68), (cx + r * 0.38, cy + r * 0.68)])
        elif act == "t:pen":                  # 铅笔
            P([(cx + x * r, cy + y * r) for x, y in
               ((-0.80, 0.80), (-0.52, 0.30), (0.55, -0.80),
                (0.80, -0.55), (-0.30, 0.55))])
            L([(cx - r * 0.22, cy - r * 0.22), (cx + r * 0.22, cy + r * 0.22)])
        elif act == "undo":                   # 回转撤销箭头
            L([(cx + r * 0.75, cy + r * 0.50), (cx + r * 0.80, cy - r * 0.50),
               (cx, cy - r * 0.78), (cx - r * 0.72, cy - r * 0.10)],
              smooth=1, arrow="last", arrowshape=shape)
        elif act == "copy":                   # 两张重叠纸
            R((cx - r * 0.18, cy - r * 0.75, cx + r * 0.75, cy + r * 0.35))
            R((cx - r * 0.75, cy - r * 0.35, cx + r * 0.18, cy + r * 0.75),
              fill=bg)
        elif act == "pin_local":
            PIN(cx, cy, r)
        elif act == "pin_peer":               # 图钉 + 发往对端的箭头
            PIN(cx - r * 0.22, cy, r * 0.80)
            L([(cx + r * 0.30, cy + r * 0.12), (cx + r * 0.95, cy + r * 0.12)],
              arrow="last", arrowshape=shape)
        elif act == "save":                   # 软盘
            R((cx - r * 0.80, cy - r * 0.80, cx + r * 0.80, cy + r * 0.80))
            R((cx - r * 0.42, cy - r * 0.80, cx + r * 0.42, cy - r * 0.12))
            L([(cx, cy - r * 0.80), (cx, cy - r * 0.12)])
            R((cx - r * 0.45, cy + r * 0.28, cx + r * 0.45, cy + r * 0.80))
        elif act == "close":                  # 叉号
            L([(cx - r * 0.55, cy - r * 0.55), (cx + r * 0.55, cy + r * 0.55)])
            L([(cx + r * 0.55, cy - r * 0.55), (cx - r * 0.55, cy + r * 0.55)])

    def _draw_toolbar(self):
        c = self.canvas
        w, h = self._img.size
        items, widths, gap, bh, _font = self._toolbar_layout()
        panel_w = sum(widths) + gap * (len(items) - 1)
        panel_h = bh                        # 无底板后工具栏高度就是按钮本身
        if self._sel:
            x1, y1, x2, y2 = (int(v) for v in self._sel)
        else:
            x1, y1, x2, y2 = 0, 0, w, h
        m = self.ui_margin
        sp = max(4, _px(8, self.ui))
        # 右对齐：工具栏右边缘贴齐选区右边框（越界时夹回屏内）
        bx = max(m, min(w - panel_w - m, x2 - panel_w))
        by = y2 + sp
        if by + panel_h > h - 4:
            by = y1 - panel_h - sp
        if by < self.ui_top_min:           # 不贴到屏幕顶边
            by = max(self.ui_top_min, h - panel_h - sp)
        # 无底板：按钮直接浮在压暗画面上（用户要求去掉深色面板）
        self._btn_items = {}
        rx = bx
        for (_lab, act, _weight), bw in zip(items, widths):
            fill = self._btn_fill(act)
            rid = c.create_rectangle(rx, by, rx + bw, by + bh, fill=fill,
                                     outline="#888888", width=1)
            self._btn_items[act] = rid
            self._draw_icon(c, act, rx + bw / 2, by + bh / 2, bw, fill)
            self._buttons.append((rx, by, rx + bw, by + bh, act))
            rx += bw + gap
        # 重绘后可能鼠标仍停在某个按钮上，把高亮状态一起恢复
        self._refresh_btn_fills()

    # ---- 悬停说明（图标没有文字标签，必须给出名称） ----

    def _on_hover(self, ev):
        act = None
        for b in self._buttons:
            if b[0] <= ev.x <= b[2] and b[1] <= ev.y <= b[3]:
                act = b[4]
                break
        if act == self._hover_act:
            return
        self._hover_act = act
        self._refresh_btn_fills()
        self._draw_tooltip()

    def _draw_tooltip(self):
        """在悬停图标上方画放大的「名称 · 用途」气泡；位置自动夹在屏幕内。

        字号用负号像素（与画布其它文字一致，不会被 DPI 放大），从 13px 提到
        19px 之后气泡更宽更高，所以水平 / 垂直都要按实测 bbox 重新夹取：小屏
        上不能被切掉，靠屏幕底边时也不能跑出画面。
        """
        c = self.canvas
        for it in self._tip_items:
            try:
                c.delete(it)
            except tk.TclError:
                pass
        self._tip_items = []
        act = self._hover_act
        if not act or act not in self.TIPS:
            return
        rect = next((b for b in self._buttons if b[4] == act), None)
        if not rect:
            return
        x1, y1, x2, y2, _ = rect
        name, tip = self.TIPS[act]
        text = f"{name} · {tip}"
        cx = (x1 + x2) // 2
        w, h = self._img.size
        pad = self.ui_tip_pad
        half = pad // 2
        ty = y1 - self.ui_tip_gap
        if ty < self.ui_top_min:
            ty = y2 + self.ui_gap
        tid = c.create_text(cx, ty + self.ui_tip_font // 2 + half,
                            text=text, fill="#ffffff", anchor="center",
                            font=("Microsoft YaHei UI", -self.ui_tip_font))
        bb = c.bbox(tid)
        if not bb:
            c.delete(tid)
            return
        dx = dy = 0
        if bb[0] - pad < 4:
            dx = 4 - (bb[0] - pad)
        elif bb[2] + pad > w - 4:
            dx = (w - 4) - (bb[2] + pad)
        top, bot = bb[1] - half, bb[3] + half
        if top < self.ui_top_min:
            dy = self.ui_top_min - top
        elif bot > h - 4:
            dy = (h - 4) - bot
        if dx or dy:
            c.move(tid, dx, dy)
            bb = c.bbox(tid)
        rid = c.create_rectangle(bb[0] - pad, bb[1] - half,
                                 bb[2] + pad, bb[3] + half,
                                 fill="#0b0b0b", outline="#888888", width=1)
        c.tag_raise(tid, rid)
        self._tip_items = [rid, tid]

    # ---- 选区交互 ----

    def _clamp_point(self, x, y):
        w, h = self._img.size
        return (max(0, min(w, int(x))), max(0, min(h, int(y))))

    @staticmethod
    def _modifier_down():
        """真实检测 Ctrl / Alt 是否按下（VK_CONTROL / VK_MENU）。

        绝不能用 Tk 的 ``ev.state`` 判断：实测 Windows 上 ``<ButtonPress-1>``
        的 state 恒为 8 (Mod1)，与常见 Alt 掩码 0x8/0x20000 一与就为真，会把
        **每一次普通左键**都当成「按了 Alt」，于是框内拖拽全被判为移动选区，
        箭头 / 矩形 / 文字 / 画笔一个都用不了。直接问 Windows 才可靠。
        """
        try:
            import ctypes
            u = ctypes.windll.user32
            return bool((u.GetKeyState(0x11) | u.GetKeyState(0x12)) & 0x8000)
        except Exception:
            return False

    def _down(self, ev):
        if self._text_entry is not None:
            # 画面上有内嵌输入框时，这一下点击只用于提交并收起，避免误画一笔
            self._commit_text()
            return
        for bx1, by1, bx2, by2, act in self._buttons:
            if bx1 <= ev.x <= bx2 and by1 <= ev.y <= by2:
                self._on_button(act)
                return
        x, y = self._clamp_point(ev.x, ev.y)
        mode = "new"
        if self._sel:
            hit = self._hit_handle(x, y)
            if hit:
                # 边框上的角 / 边中点：随时可直接拖动调整范围（不需要「改选区」）
                mode = hit
            elif (self._sel[0] < x < self._sel[2]
                  and self._sel[1] < y < self._sel[3]):
                tool = self.tool.get()
                # 默认「移动」模式（或标注模式下按住 Ctrl/Alt）：整体拖选区。
                # 只有点了「箭头/矩形/文字/画笔」，框内拖拽才是画标注。
                if tool in ("arrow", "rect", "text", "pen") and not self._modifier_down():
                    self._sel_drag = None
                    self._annot_down(ev)
                    return
                mode = "move"
        self._sel_drag = (mode, x, y, list(self._sel) if self._sel else None)
        if mode == "new":
            # 框外按下 = 重新拖一个选区（已画标注保留，坐标是冻结全屏坐标）
            self._sel = [x, y, x, y]
        self._draw()

    def _hit_handle(self, x, y):
        x1, y1, x2, y2 = self._sel
        tol = self.HANDLE
        nl, nr = abs(x - x1) <= tol, abs(x - x2) <= tol
        nt, nb = abs(y - y1) <= tol, abs(y - y2) <= tol
        if nt and nl:
            return "nw"
        if nt and nr:
            return "ne"
        if nb and nl:
            return "sw"
        if nb and nr:
            return "se"
        if nt and x1 - tol <= x <= x2 + tol:
            return "n"
        if nb and x1 - tol <= x <= x2 + tol:
            return "s"
        if nl and y1 - tol <= y <= y2 + tol:
            return "w"
        if nr and y1 - tol <= y <= y2 + tol:
            return "e"
        return None

    def _move(self, ev):
        if not self._sel_drag:
            self._annot_move(ev)
            return
        mode, sx, sy, orig = self._sel_drag
        x, y = self._clamp_point(ev.x, ev.y)
        if mode == "new":
            self._sel = [min(sx, x), min(sy, y), max(sx, x), max(sy, y)]
        elif mode == "move":
            w, h = orig[2] - orig[0], orig[3] - orig[1]
            nx = max(0, min(self._img.width - w, orig[0] + x - sx))
            ny = max(0, min(self._img.height - h, orig[1] + y - sy))
            self._sel = [nx, ny, nx + w, ny + h]
        else:
            self._sel = self._resize(orig, mode, x, y)
        # 拖拽热路径：只重画选区层（亮窗+边框+手柄+尺寸标签），
        # 底图/标注/工具栏/气泡全部不动——画框跟手的关键（旧版每次全量 _draw）。
        c = self.canvas
        c.delete("selui")
        self._draw_sel_ui()

    def _resize(self, o, mode, x, y):
        """拉伸选区并夹在图片边界内（selftest 用 stub 直接调，别改签名）。"""
        x1, y1, x2, y2 = o
        ms = self.MIN_SIZE
        if "n" in mode:
            y1 = min(y, y2 - ms)
        if "s" in mode:
            y2 = max(y, y1 + ms)
        if "w" in mode:
            x1 = min(x, x2 - ms)
        if "e" in mode:
            x2 = max(x, x1 + ms)
        x1, y1 = max(0, x1), max(0, y1)
        x2 = min(self._img.width, x2)
        y2 = min(self._img.height, y2)
        return [x1, y1, x2, y2]

    def _up(self, ev):
        if not self._sel_drag:
            self._annot_up(ev)
            return
        mode = self._sel_drag[0]
        self._sel_drag = None
        if (mode == "new" and self._sel
                and (self._sel[2] - self._sel[0] < self.MIN_SIZE
                     or self._sel[3] - self._sel[1] < self.MIN_SIZE)):
            self._sel = None              # 误点：清掉，可重新拖或按 Enter 取整屏
        # 松手不锁定：边框 / 手柄继续显示，之后随时能拖着改范围。
        self._draw()

    def _right_click(self, ev):
        # 右键 = 撤销上一笔标注（避免误点把整张图丢掉）；取消请用 Esc / 关闭
        self._drag = None
        if self.shapes:
            self.shapes.pop()
            self._push()
        self._draw()

    # ---- 标注交互 ----

    def _clamp_to_sel(self, x, y):
        if self._sel:
            x1, y1, x2, y2 = (int(v) for v in self._sel)
            return (max(x1, min(x2, int(x))), max(y1, min(y2, int(y))))
        return self._clamp_point(x, y)

    def _annot_down(self, ev):
        tool = self.tool.get()
        if tool not in ("arrow", "rect", "text", "pen"):
            return                 # 默认「移动」模式不画标注，也不偷偷切成箭头
        x, y = self._clamp_to_sel(ev.x, ev.y)
        if tool == "text":
            self._add_text(x, y)
            return
        if tool == "pen":
            self._drag = {"type": "pen", "points": [(x, y)],
                          "color": self.color, "w": self.pen_w}
        else:
            self._drag = {"type": tool, "x1": x, "y1": y, "x2": x, "y2": y,
                          "color": self.color, "w": self.pen_w}
        self._draw()

    def _annot_move(self, ev):
        if not self._drag:
            return
        x, y = self._clamp_to_sel(ev.x, ev.y)
        if self._drag["type"] == "pen":
            self._drag["points"].append((x, y))
        else:
            self._drag["x2"], self._drag["y2"] = x, y
        self._draw()

    def _annot_up(self, ev):
        if not self._drag:
            return
        d = self._drag
        self._drag = None
        if d["type"] == "pen":
            keep = len(d["points"]) >= 2
        elif d["type"] in ("arrow", "rect"):
            keep = (abs(d["x2"] - d["x1"]) >= 3 or abs(d["y2"] - d["y1"]) >= 3)
        else:
            keep = True
        if keep:
            self.shapes.append(d)
            self._push()
        self._draw()

    def _add_text(self, x, y):
        """文字直接在冻结画面上开一个 Entry 输入，不再弹独立对话窗口。

        高度 / 字号 / 宽度都按物理像素给：字号用**负数**才是像素（正数会被
        Windows 的 tk scaling 按 DPI 放大），否则 200% 缩放下字会比框还高。
        整块输入框必须完整留在冻结画面内，贴着底边点文字也不会被切掉。
        """
        self._close_text_entry(False)
        w, h = self._img.size
        ew, eh = self.ui_text_w, self.ui_text_h
        ex = max(0, min(x, w - ew - 6))
        ey = max(8, min(y, h - eh - 8))
        e = tk.Entry(
            self.canvas, font=("Microsoft YaHei UI", -self.ui_text_font),
            bg="#ffffff", fg="#111111", bd=1, relief="solid",
            highlightthickness=2, highlightcolor=self.FIXED_COLOR,
            highlightbackground=self.FIXED_COLOR, insertbackground="#111111")
        e.place(x=ex, y=ey, width=ew, height=eh)
        self._text_entry = e
        self._text_pos = (x, y)
        e.bind("<Return>", lambda ev: (self._commit_text(), "break")[1])
        e.bind("<Escape>", self._text_escape)
        e.bind("<FocusOut>", lambda ev: self._commit_text())
        # place() 之后 widget 可能还没 map，focus_set 会被顶层窗口抢回去；
        # 用 focus_force + after_idle 补一次，保证用户点完就能直接打字。
        try:
            e.focus_force()
            self.after_idle(lambda: e.winfo_exists() and e.focus_force())
        except Exception:
            pass

    def _on_return(self):
        if self._text_entry is not None:
            self._commit_text()
        else:
            self._set_full()

    def _on_escape(self):
        if self._text_entry is not None:
            self._close_text_entry(False)
        else:
            self._cancel()

    def _text_escape(self, ev):
        self._close_text_entry(False)
        return "break"                     # 阻止冒泡到窗口级 Esc（否则整张图被取消）

    def _commit_text(self):
        e = self._text_entry
        if e is None:
            return
        self._text_entry = None            # 先摘引用，destroy 触发 FocusOut 也不会重入
        txt = ""
        try:
            txt = (e.get() or "").strip()
        except Exception:
            pass
        x, y = self._text_pos or (0, 0)
        try:
            e.destroy()
        except Exception:
            pass
        if txt:
            self.shapes.append({"type": "text", "x": x, "y": y, "text": txt,
                                "color": self.FIXED_COLOR,
                                "size": self.ui_text_font})
            self._push()
        self._draw()

    def _close_text_entry(self, commit=True):
        if self._text_entry is None:
            return
        if commit:
            self._commit_text()
        else:
            e, self._text_entry = self._text_entry, None
            try:
                e.destroy()
            except Exception:
                pass

    # ---- 撤销 / 重做 ----

    def _snapshot(self):
        return copy_shapes(self.shapes)

    def _push(self):
        self.history = self.history[:self.hist_idx + 1]
        self.history.append(self._snapshot())
        self.hist_idx = len(self.history) - 1

    def _restore(self):
        if 0 <= self.hist_idx < len(self.history):
            self.shapes = copy_shapes(self.history[self.hist_idx])
            self._draw()

    def _undo(self):
        if self.hist_idx > 0:
            self.hist_idx -= 1
            self._restore()

    def _redo(self):
        if self.hist_idx < len(self.history) - 1:
            self.hist_idx += 1
            self._restore()

    # ---- 按钮与阶段 ----

    def _on_button(self, act):
        if act in ("cancel", "close"):
            self._cancel()
        elif act.startswith("t:"):
            self.tool.set(act[2:])
            self._draw()
        elif act == "undo":
            self._undo()
        elif act == "redo":
            self._redo()
        elif act in ("copy", "pin_local", "pin_peer", "save"):
            self._finish(act)

    def _set_full(self):
        """Enter = 选区设为整屏；边框仍可继续缩小调整。"""
        self._sel = [0, 0, self._img.width, self._img.height]
        self._sel_drag = None
        self._drag = None
        self._draw()

    # ---- 成品导出 / 收尾 ----

    def _finish(self, action):
        if self._closed:
            return
        w, h = self._img.size
        box = self._sel or [0, 0, w, h]
        try:
            png = render_annotated_png(self._img, self.shapes, box)
        except Exception as exc:
            self._with_dialog(
                lambda: messagebox.showerror("导出失败", str(exc), parent=self))
            return
        if action == "save":
            from tkinter import filedialog
            path = self._with_dialog(lambda: filedialog.asksaveasfilename(
                defaultextension=".png", filetypes=[("PNG", "*.png")],
                initialfile="截图.png", parent=self))
            if not path:
                return                    # 取消保存：留在窗口继续编辑
            try:
                with open(path, "wb") as f:
                    f.write(png)
            except Exception as exc:
                self._with_dialog(
                    lambda: messagebox.showerror("保存失败", str(exc), parent=self))
                return
        # 钉屏必须钉在「选区原来所在的屏幕位置附近」，而不是默认跑到左上角：
        # 冻结图坐标 + 该显示器在虚拟屏里的原点 = 真实屏幕坐标
        # （副屏在左 / 上时原点可能是负数，overrideredirect 窗口支持负坐标）。
        # 实际显示时会再叠加一点点偏移，让用户确认「这一张确实钉上了」。
        origin = None
        if action in ("pin_local", "pin_peer"):
            try:
                origin = (int(self._rect[0] + box[0]),
                          int(self._rect[1] + box[1]))
            except Exception:
                origin = None
        self._cleanup()
        if callable(self._on_done):
            self._on_done(action, png, origin)

    def _cancel(self):
        self._cleanup()
        if callable(self._on_cancel):
            self._on_cancel()

    def abort(self):
        """外部（例如连按 F1）强制关闭，不触发任何回调。"""
        self._cleanup()

    def _cleanup(self):
        if self._closed:
            return
        self._closed = True
        self._sel_drag = None
        self._drag = None
        self._close_text_entry(False)
        try:
            self.destroy()
        except Exception:
            pass


# ---------- 标注编辑器（旧流程；正常路径已不用，仅异常兜底） ----------

class Editor(tk.Toplevel):
    """截图标注：裁剪 + 箭头/矩形/文字/画笔 + 撤销重做；成品可复制/钉本机/钉对面。"""

    def __init__(self, master, img: Image.Image, on_done: callable):
        super().__init__(master)
        self.attributes("-topmost", True)
        self.title("截图标注")
        try:
            # 主窗口同款 ico（不 import gui，避免与 snap 形成循环依赖）
            import os as _os
            import sys as _sys
            if getattr(_sys, "frozen", False):
                _base = getattr(_sys, "_MEIPASS", "")
            else:
                _base = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
            _p = _os.path.join(_base, "mwbpy", "assets", "mwbpy.ico")
            if _os.path.isfile(_p):
                self.iconbitmap(_p)
        except Exception:
            pass
        self._on_done = on_done
        self.img = img.convert("RGB") if img.mode != "RGB" else img
        self.shapes = []                       # 图片坐标下的图形列表
        self.history = []
        self.hist_idx = -1
        self.tool = tk.StringVar(value="select")
        self.color = "#ff3b30"
        self.pen_w = DEFAULT_PEN_W
        self.scale = 1.0
        self._tkimg = None
        self._tk_src = None                     # _tkimg 对应的 PIL 图（identity 缓存键）
        self._tk_scale = None                   # _tkimg 对应的缩放比例（缓存键）
        self._drag = None                       # 拖拽中的临时图形
        self._build()
        self._fit()
        self._push(self._snapshot())
        self._draw()
        # 健壮性：若主窗口被最小化到托盘（withdraw），新 Toplevel 可能继承隐藏状态、
        # 导致编辑器「打开却看不见」。这里强制显示并把焦点拉回来（否则文字输入没焦点）。
        try:
            self.deiconify()
            self.lift()
            self.focus_force()
        except Exception:
            pass

    # ---- UI 搭建 ----

    def _build(self):
        bar = ttk.Frame(self)
        bar.pack(side="top", fill="x")
        for key, label in TOOLS:
            ttk.Button(bar, text=label, width=9,
                       command=lambda k=key: self._set_tool(k)).pack(side="left", padx=2)
        ttk.Separator(bar, orient="vertical").pack(side="left", padx=4, fill="y")
        self._swatch = []
        for c in PALETTE:
            b = tk.Button(bar, width=2, bg=c, relief="ridge",
                          command=lambda col=c: self._set_color(col))
            b.pack(side="left", padx=1)
            self._swatch.append((c, b))
        ttk.Button(bar, text="调色", width=5,
                   command=self._pick_color).pack(side="left", padx=2)
        ttk.Button(bar, text="↶撤销", width=6, command=self._undo).pack(side="left", padx=2)
        ttk.Separator(bar, orient="vertical").pack(side="left", padx=4, fill="y")
        ttk.Button(bar, text="复制", width=6, command=lambda: self._finish("copy")).pack(side="left", padx=2)
        ttk.Button(bar, text="钉本机", width=7, command=lambda: self._finish("pin_local")).pack(side="left", padx=2)
        ttk.Button(bar, text="钉对面", width=7, command=lambda: self._finish("pin_peer")).pack(side="left", padx=2)
        ttk.Button(bar, text="保存", width=6, command=lambda: self._finish("save")).pack(side="left", padx=2)
        ttk.Button(bar, text="关闭", width=6, command=self.destroy).pack(side="right", padx=2)

        self._status = ttk.Label(
            self,
            text=("F1 先冻结屏幕框选区域，再进这里标注 · 裁剪：选「裁剪(拖选)」在图上拖框，"
                  "框外内容会被裁掉 · 箭头/矩形/画笔拖拽 · 文字点选输入 · "
                  "成品可复制 / 钉本机 / 钉对面"),
            foreground="#666666", wraplength=980)
        self._status.pack(side="bottom", fill="x")

        self.canvas = tk.Canvas(self, bg="#1e1e1e", highlightthickness=0,
                                cursor="cross")
        self.canvas.pack(side="top", fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self._down)
        self.canvas.bind("<B1-Motion>", self._move)
        self.canvas.bind("<ButtonRelease-1>", self._up)

    def _set_tool(self, key):
        self.tool.set(key)

    def _set_color(self, col):
        self.color = col

    def _pick_color(self):
        c = colorchooser.askcolor(self.color, title="选择颜色")
        if c and c[1]:
            self.color = c[1]

    # ---- 适配窗口 ----

    def _fit(self):
        sw = self.winfo_screenwidth() or 1920
        sh = self.winfo_screenheight() or 1080
        max_w, max_h = sw * 0.9, sh * 0.82
        sc = min(max_w / self.img.width, max_h / self.img.height, 1.0)
        self.scale = max(0.1, sc)
        w = max(1, int(self.img.width * self.scale))
        h = max(1, int(self.img.height * self.scale))
        self.geometry(f"{w}x{h}")
        self.canvas.config(width=w, height=h)
        self.update_idletasks()

    # ---- 坐标换算（鼠标画布坐标 -> 图片坐标）----

    def _to_img(self, x, y):
        return (x / self.scale, y / self.scale)

    # ---- 绘制 ----

    def _draw(self):
        self.canvas.delete("all")
        # 底图缓存（2026-11-11）：整图 resize + PhotoImage 转换是全屏级 PIL 操作，
        # 旧版每次鼠标移动都重做（几十 ms）→ 画箭头/画笔不跟手。
        # img 未变且缩放未变时直接复用；裁剪/旋转会换 self.img 对象，identity 失效自动重建。
        if self._tkimg is None or self._tk_src is not self.img \
                or self._tk_scale != self.scale:
            disp = self.img.resize((int(self.img.width * self.scale),
                                    int(self.img.height * self.scale)))
            self._tkimg = ImageTk.PhotoImage(disp)
            self._tk_src = self.img
            self._tk_scale = self.scale
        self.canvas.create_image(0, 0, image=self._tkimg, anchor="nw")
        for s in self.shapes:
            self._draw_shape(s)
        if self._drag:
            self._draw_shape(self._drag, preview=True)

    def _draw_shape(self, s, preview=False):
        draw_canvas_shape(self.canvas, s, self.scale)

    # ---- 鼠标交互 ----

    def _down(self, ev):
        ix, iy = self._to_img(ev.x, ev.y)
        tool = self.tool.get()
        if tool == "text":
            self._add_text(ix, iy)
            return
        if tool == "pen":
            self._drag = {"type": "pen", "points": [(ix, iy)], "color": self.color, "w": self.pen_w}
        elif tool == "select":
            # 之前这里误写成 "rect"，导致 _up 里 `d["type"] == "select"` 永远不成立、
            # 裁剪从未被调用（只在图上画了个蓝框）。改为 "select" 才能走 _apply_crop。
            self._drag = {"type": "select", "x1": ix, "y1": iy, "x2": ix, "y2": iy,
                          "color": "#007aff", "w": 2}
        else:  # arrow / rect
            self._drag = {"type": tool, "x1": ix, "y1": iy, "x2": ix, "y2": iy,
                          "color": self.color, "w": self.pen_w}

    def _move(self, ev):
        if not self._drag:
            return
        ix, iy = self._to_img(ev.x, ev.y)
        if self._drag["type"] == "pen":
            self._drag["points"].append((ix, iy))
        else:
            self._drag["x2"], self._drag["y2"] = ix, iy
        self._draw()

    def _up(self, ev):
        if not self._drag:
            return
        d = self._drag
        self._drag = None
        if d["type"] == "pen":
            if len(d["points"]) >= 2:
                self.shapes.append(d)
                self._push(self._snapshot())
        elif d["type"] == "select":
            self._apply_crop(d)              # 选择工具=裁剪
        else:
            x1, y1, x2, y2 = d["x1"], d["y1"], d["x2"], d["y2"]
            if abs(x2 - x1) >= 3 or abs(y2 - y1) >= 3:
                self.shapes.append(d)
                self._push(self._snapshot())
        self._draw()

    def _add_text(self, ix, iy):
        txt = simpledialog.askstring("文字", "输入标注文字：", parent=self)
        if not txt:
            return
        size = max(12, int(18 / self.scale)) if self.scale < 1 else 18
        self.shapes.append({"type": "text", "x": ix, "y": iy, "text": txt,
                            "color": self.color, "size": size})
        self._push(self._snapshot())
        self._draw()

    def _apply_crop(self, d):
        x1, y1, x2, y2 = d["x1"], d["y1"], d["x2"], d["y2"]
        l = int(min(x1, x2)); r = int(max(x1, x2))
        t = int(min(y1, y2)); b = int(max(y1, y2))
        if r - l < 5 or b - t < 5:
            return                          # 太小，视为误点
        self.img = self.img.crop((l, t, r, b))
        self.shapes = []                    # 裁剪后坐标失效，清空标注
        self._fit()
        self._push(self._snapshot())
        try:
            self._status.config(text=f"已裁剪为 {r - l} × {b - t}（框外内容已去除，标注已清空）；"
                                     "想重新框选请再按 F1")
        except Exception:
            pass

    # ---- 撤销/重做 ----

    def _snapshot(self):
        return (self.img.copy(), copy_shapes(self.shapes))

    def _push(self, state):
        self.history = self.history[:self.hist_idx + 1]
        self.history.append(state)
        self.hist_idx = len(self.history) - 1

    def _restore(self):
        if 0 <= self.hist_idx < len(self.history):
            self.img, self.shapes = self.history[self.hist_idx]
            self.img = self.img.copy()
            self.shapes = copy_shapes(self.shapes)
            self._fit()
            self._draw()

    def _undo(self):
        if self.hist_idx > 0:
            self.hist_idx -= 1
            self._restore()

    def _redo(self):
        if self.hist_idx < len(self.history) - 1:
            self.hist_idx += 1
            self._restore()

    # ---- 成品导出 ----

    def _render_png(self) -> bytes:
        return render_annotated_png(self.img, self.shapes)

    @staticmethod
    def _draw_pil(d: ImageDraw.ImageDraw, s):
        draw_pil_shape(d, s)

    # ---- 收尾 ----

    def _finish(self, action):
        try:
            png = self._render_png()
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc), parent=self)
            return
        if action == "save":
            from tkinter import filedialog
            path = filedialog.asksaveasfilename(
                defaultextension=".png", filetypes=[("PNG", "*.png")],
                initialfile="截图.png", parent=self)
            if path:
                with open(path, "wb") as f:
                    f.write(png)
            self.destroy()
            return
        try:
            if callable(self._on_done):
                self._on_done(action, png, None)   # 兜底编辑器没有选区屏幕坐标
        finally:
            self.destroy()


def _arrow_head(d, x1, y1, x2, y2, w, col):
    import math
    ang = math.atan2(y2 - y1, x2 - x1)
    sz = max(8, w * 3)
    for a in (ang + math.radians(150), ang - math.radians(150)):
        hx = x2 - sz * math.cos(a)
        hy = y2 - sz * math.sin(a)
        d.line([(x2, y2), (hx, hy)], fill=col, width=w)


def _pil_font(size: int):
    for name in ("msyh.ttc", "msyhbd.ttc", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            pass
    try:
        return ImageFont.load_default()
    except Exception:
        return None


# ---------- 钉屏浮窗 ----------

class PinWindow(tk.Toplevel):
    """置顶无边框浮窗：钉在选区原位置附近，可拖拽、滚轮缩放、Esc/右键/双击关闭。

    ``pos`` 是选区左上角的**虚拟屏坐标**（可能为负，副屏在左/上时常见），
    由工作台在导出成品时算出并透传过来；不传才退回默认的左上角。

    默认再往右下挪 ``PIN_OFFSET`` 这么一小截：完全原地时钉图恰好盖住它自己
    截下来的那块画面，肉眼根本看不出「这一张到底钉上没有」。挪开一点露出边缘
    就有明确的视觉反馈，同时仍然紧贴选区、不会跑到屏幕左上角。``offset`` 由
    SnapManager 按已有浮窗数量与虚拟屏边界算好传进来（多次钉屏小幅级联，贴
    右 / 下边缘时自动翻向，保证整张图还在屏幕里）。
    """

    PIN_OFFSET = (16, 16)        # 基础偏移（像素）
    PIN_CASCADE = 8              # 每多一张浮窗再多挪一点，避免完全叠住
    PIN_CASCADE_MAX = 4          # 级联上限：仍然只是「稍微」偏一点

    def __init__(self, master, data: bytes, pos=None, offset=None, src_dpi=None):
        super().__init__(master)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self._img = Image.open(io.BytesIO(data)).convert("RGB")
        self.scale = 1.0               # 用户滚轮缩放
        self._dpi_scale = 1.0          # 跨屏钉图：按「本机显示器 DPI ÷ 源 DPI」缩放，
                                       # 抵消两台机器分辨率 / 缩放不同导致的放大缩小
        self._src_dpi = src_dpi or 0
        self._tkimg = None
        self._pos = None             # 选区原始坐标（保留，方便排查 / 对端定位）
        self._place = None           # 实际显示坐标 = 原始坐标 + 偏移
        self._pin_offset = tuple(offset) if offset else self.PIN_OFFSET
        if pos:
            try:
                self._pos = (int(pos[0]), int(pos[1]))
                self._place = (self._pos[0] + int(self._pin_offset[0]),
                               self._pos[1] + int(self._pin_offset[1]))
            except Exception:
                self._pos = self._place = None
        self._label = tk.Label(self, bd=0, bg="#000000")
        self._label.pack()
        self._drag_offset = (0, 0)   # 拖拽时「鼠标 - 窗口左上角」的差值
        self._bind_events()
        self._render()
        if self._place:
            # 只设位置、不带宽高：Tk 会把已经渲染好的图片窗口搬到目标处
            self.geometry(f"+{self._place[0]}+{self._place[1]}")
        try:
            self.focus_force()          # 刚钉完直接按 Esc 就能删掉这一张
        except Exception:
            pass

    def _render(self):
        # 跨屏钉图：按「本机显示器 DPI ÷ 源 DPI」缩放，抵消两台机器
        # 分辨率 / 缩放不同导致的放大缩小（同一套视觉大小，与像素数无关）。
        if self._src_dpi:
            try:
                if self._place:
                    local = W.dpi_for_point(self._place[0], self._place[1])
                else:
                    local = W.get_system_dpi()
                self._dpi_scale = max(0.1, min(8.0, (local or 96.0) / float(self._src_dpi)))
            except Exception:
                self._dpi_scale = 1.0
        eff = self.scale * self._dpi_scale
        w = max(1, int(self._img.width * eff))
        h = max(1, int(self._img.height * eff))
        disp = self._img.resize((w, h))
        self._tkimg = ImageTk.PhotoImage(disp)
        self._label.config(image=self._tkimg)
        # 滚轮缩放时必须保留用户拖到的位置，不能被拉回最初的钉屏坐标
        if self.winfo_ismapped():
            self.geometry(f"{w}x{h}+{self.winfo_x()}+{self.winfo_y()}")
        else:
            self.geometry(f"{w}x{h}")

    def close(self):
        """统一关闭入口：Esc / 右键 / 双击 / 外部 Esc 轮询都走这里。"""
        try:
            self.destroy()
        except Exception:
            pass

    def _bind_events(self):
        # 注意：方法名不能叫 _bind —— tk.Misc.bind() 内部会调 self._bind(...)，
        # 覆盖了它就会在「窗口自身绑 Esc」时抛 TypeError（参数不匹配）。
        for w in (self, self._label):
            w.bind("<Escape>", lambda e: self.close())
        self._label.bind("<ButtonPress-1>", self._press)
        self._label.bind("<B1-Motion>", self._drag)
        self._label.bind("<Button-3>", lambda e: self.close())     # 右键关闭
        self._label.bind("<Double-Button-1>", lambda e: self.close())  # 双击关闭
        self._label.bind("<MouseWheel>", self._zoom)

    def _press(self, ev):
        try:
            self.focus_force()          # 点过之后 Esc 也能关掉它
        except Exception:
            pass
        self._drag_offset = (ev.x_root - self.winfo_x(),
                             ev.y_root - self.winfo_y())

    def _drag(self, ev):
        self.geometry(f"+{ev.x_root - self._drag_offset[0]}"
                      f"+{ev.y_root - self._drag_offset[1]}")

    def _zoom(self, ev):
        self.scale = max(0.1, min(5.0, self.scale * (1.1 if ev.delta > 0 else 0.9)))
        self._render()
