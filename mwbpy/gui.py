# -*- coding: utf-8 -*-
"""MWBpy 图形界面（Tkinter + pystray 托盘，其余纯标准库）。

功能：
1. 打开窗口自动显示/手动刷新本机 IP；
2. 列出"可连接的对方"（读同步盘上对方 logs\\<机器名>\\status.json，
   正在运行 MWBpy 的机器会出现在列表里，点一下即连接）；
3. 两台电脑任意一台输入对方 IP 也能手动连接（另一台保持"等待对方连接"）；
4. 排列两台电脑的顺序（本机在左/右/上/下，即鼠标从本机哪条边滑到对方），
   设置存本机独有 logs\\<机器名>\\gui.json，不写共享 config.json（防网盘互覆）；
5. 开机自启开关（HKCU 注册表 Run 项，无需管理员权限），首次运行默认开启；
5a. 管理员模式开关：注册"登录时以最高权限运行"的计划任务提权运行，
    规避高权限前台窗口（卸载器等）触发 UIPI 拦截注入、跨屏光标卡死的问题；
    开启后接管开机自启（Run 项删掉，关闭时按原状态恢复）；
6. 点右上角叉 = 最小化到系统托盘（核心继续共享），托盘菜单可恢复窗口/退出；
7. 记住上次成功连接的对端，开机自启后自动连接（与对端角色互补，自动恢复共享）。

与命令行版共用 mwbpy.engine / link / hooks；窗口关闭即停掉共享，
不会把鼠标锁住。
"""

import json
import math
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import winreg
from dataclasses import replace
from datetime import datetime
from logging import Handler, Formatter, LogRecord

# tkinter 在 PyInstaller 里需要显式导入以便触发打包 hook
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from . import config as C
from . import win32 as W
from .backup import (BackupConfig, BackupError, BackupWatcher, DEFAULT_EXCLUDES,
                     validate_paths)
from .share import (BULK_PORT_OFFSET, ShareConfig, ShareManager, human_size,
                    load_share_config, save_share_config, set_context_menu)
from .hotkey import (HotkeyConfig, ShareTrigger, load_hotkey_config,
                     save_hotkey_config)
from .engine import Engine
from .hooks import HookManager
from .link import Link
from .logbook import get_logger, setup

try:
    from .__main__ import _other_instance_alive
except Exception:  # 防御：取不到判活函数就按"不判活"处理
    def _other_instance_alive(log_dir):
        return False

# 系统托盘（点叉=最小化到托盘）。pystray 不可用时降级为"点叉直接退出"。
try:
    import pystray
    from PIL import Image, ImageDraw
    # 必须显式导入：pystray 把托盘图标以 ICO 格式序列化，依赖此插件注册 ICO 编解码；
    # 仅把它打进 bundle 不会自动 import，会导致托盘线程 KeyError:'ICO' 静默崩溃、托盘消失。
    # 注意：一旦在打包 excludes 里误排除了 PIL 的 ImagePalette 依赖（GimpGradientFile 等），
    # 这里 import 会抛 ImportError——绝不能再静默吞掉，否则托盘失效却毫无线索。
    try:
        import PIL.IcoImagePlugin
        import PIL.Image as _PILImage
        if 'ICO' not in _PILImage.SAVE:
            get_logger().error(
                "[托盘] ICO 格式未能注册（PIL 插件可能被误排除），托盘图标将失效")
    except Exception as e:
        get_logger().error("[托盘] import PIL.IcoImagePlugin 失败：%r（托盘图标将失效）", e)
    HAVE_TRAY = True
except Exception:
    HAVE_TRAY = False


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "MWBpy"
_LOG_FMT = Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")

# 排列按钮：label -> (peer_side 取值)。"本机在左"=鼠标从本机右边缘滑向对方。
SIDE_CHOICES = [("本机在左", "right"), ("本机在右", "left"),
                ("本机在上", "bottom"), ("本机在下", "top")]
SIDE_DESC = {"right": "对方在本机右侧", "left": "对方在本机左侧",
             "bottom": "对方在本机下方", "top": "对方在本机上方"}
# 从哪条边滑出的文字描述（鼠标从本机该边滑到对方）
SIDE_EDGE = {"right": "右", "left": "左", "bottom": "下", "top": "上"}

# ---- 排列画布布局（本机框居中，对方框 4 个吸附槽位：左右两个、上下两个）----
ARR_W, ARR_H = 720, 440
LOCAL_CENTER = (360, 220)            # 本机框中心
LOCAL_BOX = (240, 148, 480, 292)     # 本机框 240x144（接近屏幕比例）
PEER_W, PEER_H = 240, 144            # 对方框/槽位尺寸（同屏幕比例）
SLOTS = {"right": (588, 220), "left": (132, 220),
         "bottom": (360, 358), "top": (360, 80)}
SNAP_R = 72                          # 吸附半径（画布像素）
MID_3_5 = (0.2, 0.8)                 # 相邻边可传送区间：中间 3/5，上下各留 1/5
EDGE_GAP = 6                         # 传送指示线外移到框边界外，避免被框填充盖住
COL_OK = "#1e8e3e"                   # 可传送（绿色边框）
COL_BAD = "#b0b0b0"                  # 不可传送（灰色边框）
COL_SLOT = "#c9c9c9"                 # 槽位虚线

# ---------- 界面统一色板 / 共用组件（B 方案视觉层；不含任何业务逻辑） ----------
# 说明：只新增颜色常量与构造 helper，绝不替换 ttk 主题、不动字号体系
# （tk scaling / 负数字号 / Treeview 行高补偿都是高 DPI 定案）。
UI_ACCENT = "#185FA5"     # 主色：主按钮、选中态、进行中
UI_ACCENT_D = "#0C447C"
UI_OK = "#1D9E75"         # 成功 / 已连接
UI_WARN = "#BA7517"       # 警告
UI_ERR = "#A32D2D"        # 错误 / 未连接
UI_TEXT = "#2C2C2A"
UI_TEXT2 = "#5F5E5A"
UI_MUTED = "#888780"
UI_SURFACE = "#F7F8FA"
UI_BORDER = "#E5E5E5"


def icon_path() -> str:
    """返回 mwbpy.ico 的可用路径（打包态 _MEIPASS / 开发态仓库）；找不到返回空串。"""
    if getattr(sys, "frozen", False):
        bases = [getattr(sys, "_MEIPASS", "")]
    else:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        bases = [root, os.path.join(root, "design")]
    for base in bases:
        if not base:
            continue
        for rel in (os.path.join("mwbpy", "assets", "mwbpy.ico"), "mwbpy.ico"):
            p = os.path.join(base, rel)
            if os.path.isfile(p):
                return p
    return ""


def _init_ui_style() -> None:
    """只配置颜色 / 内边距 / 字重。必须在 root 创建后调用。"""
    try:
        st = ttk.Style()
        st.configure("CardTitle.TLabel", font=("Microsoft YaHei UI", 11, "bold"),
                     foreground=UI_TEXT)
        st.configure("Muted.TLabel", foreground=UI_MUTED)
        st.configure("Sub.TLabel", foreground=UI_TEXT2)
        st.configure("TNotebook.Tab", padding=(14, 6))
    except Exception:
        pass


def ui_card(parent, title=None, pad=12):
    """方角卡片：1px 边框 + 内边距。返回 (outer, inner)，控件一律放 inner。

    不显式设置卡片底色——tk.Frame 与 ttk 控件在 Windows 默认主题下底色不同，
    强设会出现色块；只留边框和留白，视觉统一且零色差风险。
    """
    outer = tk.Frame(parent, highlightbackground=UI_BORDER,
                     highlightthickness=1, bd=0)
    inner = ttk.Frame(outer, padding=pad)
    inner.pack(fill="both", expand=True)
    if title:
        ttk.Label(inner, text=title, style="CardTitle.TLabel").pack(
            anchor="w", pady=(0, 8))
    return outer, inner


def ui_button(parent, text, command, primary=False, width=None):
    """主/次按钮。用 tk.Button（ttk 在 Windows 默认主题下不接受 background）。"""
    kw = {"width": width} if width else {}
    common = dict(text=text, command=command, relief="flat", bd=0,
                  cursor="hand2", font=("Microsoft YaHei UI", 10))
    if primary:
        return tk.Button(parent, bg=UI_ACCENT, fg="#ffffff",
                         activebackground=UI_ACCENT_D, activeforeground="#ffffff",
                         padx=12, pady=5, **common, **kw)
    return tk.Button(parent, bg=UI_SURFACE, fg=UI_TEXT,
                     activebackground=UI_BORDER, activeforeground=UI_TEXT,
                     padx=10, pady=5, **common, **kw)


def ui_path_row(parent, label, var, browse_cmd, open_cmd=None,
                autosave_cb=None, width=10):
    """统一路径行：标签 + Entry + 浏览 + 打开；返回 entry（供外部绑定）。"""
    row = ttk.Frame(parent)
    row.pack(fill="x", pady=3)
    ttk.Label(row, text=label, width=width).pack(side="left")
    ent = ttk.Entry(row, textvariable=var, font=("Consolas", 10))
    ent.pack(side="left", fill="x", expand=True, padx=4)
    if autosave_cb is not None:
        ent.bind("<Return>", autosave_cb)
        ent.bind("<FocusOut>", autosave_cb)
    ui_button(row, "浏览…", browse_cmd).pack(side="left")
    if open_cmd is not None:
        ui_button(row, "打开", open_cmd).pack(side="left", padx=(4, 0))
    return ent


def ui_empty(parent, text):
    """记录卡空状态：place 覆盖，不参与布局，展开/隐藏都不会撑动窗口。"""
    lb = tk.Label(parent, text=text, fg=UI_MUTED, bg=UI_SURFACE,
                  font=("Microsoft YaHei UI", 10), padx=12, pady=8)
    try:
        lb.place(relx=0.5, rely=0.42, anchor="center")
    except Exception:
        pass
    return lb


def ui_empty_sync(label, tree):
    """由 _poll 统一同步：表格有行就隐藏空状态。"""
    try:
        if tree.get_children():
            label.place_forget()
        elif not label.winfo_ismapped():
            label.place(relx=0.5, rely=0.42, anchor="center")
    except Exception:
        pass


def ui_tree_tags(tree):
    """记录卡语义色 tag。"""
    try:
        tree.tag_configure("ok", foreground=UI_OK)
        tree.tag_configure("run", foreground=UI_ACCENT)
        tree.tag_configure("warn", foreground=UI_WARN)
        tree.tag_configure("err", foreground=UI_ERR)
        tree.tag_configure("fresh", background="#F2F7FD")
    except Exception:
        pass


def _tab_kw(app, key):
    """标签页图标选项；资源缺失时退化成纯文字标签，绝不影响建窗。"""
    img = getattr(app, "_tab_imgs", {}).get(key)
    return {"image": img, "compound": "left"} if img is not None else {}


_STATUS_COLORS = {"#0b57d0": UI_ACCENT, "#0d56c9": UI_ACCENT,
                  "#188038": UI_OK, "#1e8e3e": UI_OK,
                  "#c5221f": UI_ERR, "#b00020": UI_ERR,
                  "#666666": UI_TEXT2, "#888888": UI_MUTED,
                  "#222222": UI_TEXT, "red": UI_ERR, "green": UI_OK}


def ui_color(c):
    """把历史散落的色值收敛到统一色板；调用点无需改动。"""
    if not c:
        return UI_TEXT
    return _STATUS_COLORS.get(str(c).lower(), c)


def ui_bar(pct):
    """5 格字符进度条（Treeview 单元格不能嵌控件，避免 Canvas 覆盖层）。"""
    p = max(0, min(100, int(pct)))
    n = p * 5 // 100
    return "■" * n + "□" * (5 - n) + " %d%%" % p


def ui_open_dir(path):
    """打开本机目录（源文件夹/备份目录共用，失败静默）。"""
    try:
        p = os.path.normpath(str(path or "").strip())
        if p and os.path.isdir(p):
            os.startfile(p)
    except Exception:
        pass


def _treeview_style(name: str) -> str:
    """长列表专用的 Treeview 样式，返回样式名。

    Windows 高 DPI 下 ttk 的默认 rowheight 不会跟着字体缩放，字体变大了、
    行高还是那十几像素，于是相邻两行的文字上下压在一起（用户截图里
    17:46:24 / 17:44:53 / 17:44:17 三行叠字就是这个原因）。这里按当前
    字体实际像素高度算行高，并给表头留足内边距，避免标题贴着第一行数据。
    """
    try:
        from tkinter import font as tkfont
        base = ttk.Style().lookup("Treeview", "font") or "TkDefaultFont"
        row_h = max(26, int(tkfont.nametofont(base).metrics("linespace")) + 10)
    except Exception:
        row_h = 26
    try:
        st = ttk.Style()
        st.configure(name, rowheight=row_h)
        st.configure(name + ".Heading", padding=(6, 7))
    except Exception:
        pass
    return name


def _trunc_name(name: str, max_chars: int = 12) -> str:
    """长设备名截断显示（超长加 …）。"""
    return name if len(name) <= max_chars else name[:max_chars] + "…"


def _fit_font(name: str, base: int = 9):
    """按名字长度分级字号，保证长名不挤压。"""
    n = len(name)
    pt = 10 if n <= 6 else 9 if n <= 10 else 8 if n <= 16 else 7
    return ("Microsoft YaHei UI", pt, "bold")


def _nearest_slot(x: int, y: int) -> str:
    """4 个吸附槽中距离 (x,y) 最近的一个（必中其一）。"""
    best, bd = "right", 1e18
    for s, (sx, sy) in SLOTS.items():
        d = (x - sx) ** 2 + (y - sy) ** 2
        if d < bd:
            bd, best = d, s
    return best


def _draw_zone_edge(c, box, edge: str, adjacent: bool):
    """画一条边的传送指示：相邻边中间 3/5 绿色边框、上下 1/5 灰色边框；
    非相邻边整条灰色边框。不画叉。线画在框边界外侧 EDGE_GAP 处，
    避免被相邻框的填充色盖住。box=(x1,y1,x2,y2)。"""
    x1, y1, x2, y2 = box
    if edge in ("right", "left"):
        ex = (x2 + EDGE_GAP) if edge == "right" else (x1 - EDGE_GAP)
        h = y2 - y1
        c.create_line(ex, y1, ex, y2, fill=COL_BAD, width=1)  # 整条灰底
        if adjacent:
            m1, m2 = y1 + MID_3_5[0] * h, y1 + MID_3_5[1] * h
            c.create_line(ex, m1, ex, m2, fill=COL_OK, width=5)  # 中间 3/5 绿
    else:
        ey = (y2 + EDGE_GAP) if edge == "bottom" else (y1 - EDGE_GAP)
        w = x2 - x1
        c.create_line(x1, ey, x2, ey, fill=COL_BAD, width=1)  # 整条灰底
        if adjacent:
            m1, m2 = x1 + MID_3_5[0] * w, x1 + MID_3_5[1] * w
            c.create_line(m1, ey, m2, ey, fill=COL_OK, width=5)  # 中间 3/5 绿


def side_from_offset(dx: int, dy: int) -> str:
    """按"对方中心 - 本机中心"偏移判定排列：对方在右→right，在左→left，
    在下→bottom，在上→top。拖拽排列时用。"""
    if abs(dx) >= abs(dy):
        return "right" if dx > 0 else "left"
    return "bottom" if dy > 0 else "top"


# ---------- 开机自启 ----------

def _make_tray_image():
    """托盘图标：优先读 ico 的 32px 档；读不到时回退到旧的自绘 M 图标。"""
    p = icon_path()
    if p:
        try:
            img = Image.open(p)
            try:
                # 多尺寸 ICO 默认打开最大档；托盘要用为小尺寸单独绘制的 32px 档
                sizes = img.ico.sizes()
                if (32, 32) in sizes:
                    img.size = (32, 32)
            except Exception:
                pass
            return img.convert("RGBA")
        except Exception:
            pass
    img = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, 30, 30), radius=8, fill=(13, 86, 201, 255))
    d.text((7, 6), "M", fill=(255, 255, 255, 255),
           font=None)  # 默认位图字体足够清晰
    return img


def autostart_cmd():
    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}" --gui --start-hidden'
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return f'"{sys.executable}" "{os.path.join(root, "run.py")}" --gui --start-hidden'


def get_autostart() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_NAME)
        return True
    except FileNotFoundError:
        return False


def set_autostart(enabled: bool) -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as k:
            if enabled:
                winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, autostart_cmd())
            else:
                try:
                    winreg.DeleteValue(k, RUN_NAME)
                except FileNotFoundError:
                    pass
            return True
    except Exception:
        return False


# ---------- 管理员模式（计划任务提权） ----------
# 为什么需要：普通权限进程在"前台窗口权限更高"（卸载器等提权程序弹确认框）时，
# SetCursorPos / SendInput 会被 Windows UIPI 静默拦截——跨屏光标钉死在入屏边缘，
# 引擎里 9 次"进入→1 秒退出"乒乓、看起来像"光标消失"。
# 以管理员运行后与高权限前台同级，注入不再被拦。
# 实现：注册"登录时以最高权限运行"的计划任务替代注册表 Run 自启。
# 不能给 exe 打 requireAdministrator 清单——那会导致 Run 项自启被 Windows 静默跳过，
# 而计划任务（/RL HIGHEST）登录触发即可静默提权、不弹 UAC。

ADMIN_TASK_NAME = "MWBpy"
CREATE_NO_WINDOW = 0x08000000


def admin_task_exists() -> bool:
    try:
        r = subprocess.run(["schtasks", "/Query", "/TN", ADMIN_TASK_NAME],
                           capture_output=True, creationflags=CREATE_NO_WINDOW)
        return r.returncode == 0
    except Exception:
        return False


def _wait_admin_task(target: bool, timeout: float = 5.0) -> bool:
    """轮询等待计划任务达到目标状态（True=存在 / False=不存在）。

    经 UAC 提权的 schtasks 是独立新进程，ShellExecuteW 返回只代表"已受理
    启动"，不代表注册/删除已落地——立刻查询会撞上空窗，把成功误报成失败
    （表现为"第一次点开关总提示失败，第二次才成功"）。
    """
    deadline = time.time() + timeout
    while True:
        if admin_task_exists() == target:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.25)


def set_admin_task(enabled: bool) -> str:
    """注册/删除管理员计划任务。返回 ""=成功，否则为失败原因文本。

    注册 /RL HIGHEST 任务需要管理员权限：当前进程非管理员时先直接试，
    被拒则经 UAC（ShellExecuteW runas）提权再试；用户点"否"视为失败。
    """
    cmd = autostart_cmd()
    try:
        if enabled:
            subprocess.run(["schtasks", "/Create", "/F", "/TN", ADMIN_TASK_NAME,
                            "/SC", "ONLOGON", "/RL", "HIGHEST", "/TR", cmd],
                           capture_output=True, creationflags=CREATE_NO_WINDOW)
            if admin_task_exists():
                return ""
            # 直接注册失败（当前进程多半非管理员）：经 UAC 提权重试一次。
            # /TR 值应为原始 cmd（"exe" args）：命令行里外层加引号、cmd 内
            # 每个引号转义成 \"。经验证（CommandLineToArgvW 解析）schtasks
            # 实际收到的 /TR 值 = `"D:\mwb\mwbpy.exe" --gui --start-hidden`，
            # 任务 XML 才会正确拆成 Command="D:\mwb\mwbpy.exe" + Arguments。
            # （17:19 首次实测踩坑：双重转义导致 XML Command 变成整个带引号
            #   长串，开机自启必失败。）
            tr = cmd.replace('"', '\\"')
            if not W.shell_runas(
                    "schtasks.exe",
                    f'/Create /F /TN {ADMIN_TASK_NAME} /SC ONLOGON /RL HIGHEST '
                    f'/TR "{tr}"'):
                return "UAC 被取消，计划任务未注册"
            # 提权后的 schtasks 是异步进程：轮询等它落地，最多 5 秒
            return "" if _wait_admin_task(True) else "计划任务注册未生效，请稍后再试一次"
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", ADMIN_TASK_NAME],
                       capture_output=True, creationflags=CREATE_NO_WINDOW)
        if not admin_task_exists():
            return ""
        if not W.shell_runas("schtasks.exe", f"/Delete /F /TN {ADMIN_TASK_NAME}"):
            return "UAC 被取消，计划任务未删除"
        return "" if _wait_admin_task(False) else "计划任务删除未生效，请稍后再试一次"
    except Exception as exc:
        return repr(exc)


def read_admin_task_cmd():
    """读计划任务 XML 里存储的 Command 字段（任务不存在/不可读返回 None）。

    不走 schtasks（部分环境被拦截），直接读 C:\\Windows\\System32\\Tasks\\MWBpy。
    """
    try:
        import xml.etree.ElementTree as ET
        path = os.path.join(os.environ.get("WINDIR", r"C:\Windows"),
                            "System32", "Tasks", ADMIN_TASK_NAME)
        root = ET.parse(path).getroot()
        # 任务 XML 带默认命名空间（…/mit/task），find("./Actions/…") 匹配不上，
        # 按局部名取第一个 Command（Exec 动作有且只有一个）
        for e in root.iter():
            if e.tag.endswith("}Command") or e.tag == "Command":
                return e.text
        return None
    except Exception:
        return None


def fix_admin_task_path() -> str:
    """exe 被移动后自动校准管理员自启路径：任务里存的还是旧路径时重注册。

    已提权进程（计划任务拉起的正常情况）直接静默成功；普通权限进程会弹
    一次 UAC（仅移动 exe 后的首次手动启动发生一次）。返回 ""=无需改或成功。
    """
    if not getattr(sys, "frozen", False):
        return ""  # 开发态任务命令指向 run.py，路径随仓库走，不做校准
    exe = os.path.abspath(sys.executable)
    stored = (read_admin_task_cmd() or "").strip('"')
    if not stored:
        return ""  # 任务不存在=管理员模式未开启，交给开关管理
    if os.path.normcase(os.path.normpath(stored)) == os.path.normcase(exe):
        return ""
    err = set_admin_task(True)
    if err:
        get_logger().warning("管理员自启路径校准失败（任务存=%s，实际=%s）：%s",
                             stored, exe, err)
        return ""
    get_logger().info("管理员自启路径已校准：%s -> %s", stored, exe)
    return "管理员自启路径已更新"


def fix_run_item_path() -> str:
    """普通注册表自启项同样按路径存储：exe 移动后重写为当前位置。

    只在"该项已存在"时更新（不存在=未开启或管理员模式已接管，不越权创建）。
    """
    try:
        if not get_autostart():
            return ""
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            val, _ = winreg.QueryValueEx(k, RUN_NAME)
        want = autostart_cmd()
        if val == want:
            return ""
        set_autostart(True)
        get_logger().info("普通自启路径已校准：%s -> %s", val, want)
        return "开机自启路径已更新"
    except Exception as exc:
        get_logger().warning("普通自启路径校准失败：%r", exc)
        return ""


# ---------- 本机独有设置（logs\\<机器名>\\gui.json，不随 config.json 同步覆盖） ----------

def gui_state_path(cfg: C.Config) -> str:
    return os.path.join(cfg.log_dir, "gui.json")


def load_gui_state(cfg: C.Config) -> dict:
    try:
        with open(gui_state_path(cfg), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_gui_state(cfg: C.Config, data: dict) -> None:
    # 和 share / hotkey 两个 save 一样走「临时文件 + 原子替换」。以前直接
    # open(w) 截断写，断电/强杀正好落在写入中途时 gui.json 会变成半个 JSON，
    # 下次 load 返回 {}，备份、共享、热键、排列方向全部本机设置一起丢失。
    try:
        os.makedirs(cfg.log_dir, exist_ok=True)
        body = json.dumps(data, ensure_ascii=False, indent=2)
        path = gui_state_path(cfg)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, path)
    except Exception:
        pass


# ---------- 窗口几何：DPI 归一 + 持久化 ----------
# 实测：DPI 感知(PER_MONITOR_AWARE_V2)下 Tk 的 geometry() 用物理像素。
# 200% 屏上 1445x977 只有 7.5"x5.1"，100% 屏上同数字是 14.8"x8.3"——
# 这就是"笔记本窗口小、台式窗口大"的根因。这里记录保存时的 DPI，读取时
# 按当前机器 DPI 等比还原；旧记录没有 geom_dpi 时按 96 DPI 基准迁移一次
# （笔记本 1445x977 会放大到接近台式的物理观感），之后保存即带上 geom_dpi。
DEFAULT_GEOM_W = 1400
DEFAULT_GEOM_H = 800
MIN_GEOM_W = 900
MIN_GEOM_H = 680


def _current_dpi() -> float:
    try:
        dpi = float(W.get_system_dpi() or 96.0)
    except Exception:
        dpi = 96.0
    return dpi if dpi > 0 else 96.0


def resolve_window_geometry(state: dict, dpi: float,
                            screen_w: int = 0, screen_h: int = 0) -> dict:
    """把 gui.json 的窗口几何解析成当前 DPI 下的物理像素。

    返回 {w, h, x, y, zoomed, has_saved}。无记录时默认尺寸按 DPI 缩放；
    有 geom_dpi 时按 dpi/geom_dpi 等比换算；旧记录无 geom_dpi 时按 96 DPI
    基准迁移一次。给出屏幕尺寸时限制在 94%/90% 以内，避免迁移后近全屏。
    位置留给 _fit_window 按虚拟屏边界 clamp 后应用。
    """
    w, h = state.get("window_w"), state.get("window_h")
    try:
        w, h = int(w), int(h)
        has_saved = w >= 400 and h >= 300
    except (TypeError, ValueError):
        w = h = 0
        has_saved = False
    # 旧版 minsize 恰好是 900x680：关机时若窗口退到最小，gui.json 会留下这个
    # 值。它不是用户真实偏好，按"无记录"处理，否则 200% 屏迁移后仍偏小。
    if has_saved and not state.get("geom_dpi") \
            and w <= MIN_GEOM_W + 2 and h <= MIN_GEOM_H + 2:
        has_saved = False
    if has_saved:
        saved = state.get("geom_dpi")
        try:
            saved = float(saved) if saved else 0.0
        except (TypeError, ValueError):
            saved = 0.0
        # 旧记录没有 geom_dpi：按 96 DPI 基准迁移（否则笔记本 200% 屏上
        # 原有的 1445x977 会原样保留，仍然显小）；首次显示后保存即带上该字段
        k = dpi / (saved if saved > 0 else 96.0)
        if 0.25 <= k <= 4.0:           # 异常 DPI 不做离谱缩放
            w, h = round(w * k), round(h * k)
        else:
            k = 1.0
    else:
        k = dpi / 96.0
        w = round(DEFAULT_GEOM_W * k)
        h = round(DEFAULT_GEOM_H * k)
    if screen_w > 0 and screen_h > 0:
        w = min(w, max(480, int(screen_w * 0.94)))
        h = min(h, max(360, int(screen_h * 0.90)))
    x = y = None
    if has_saved:
        try:
            # 位置也是物理像素，必须和尺寸用同一个 DPI 系数换算；否则
            # 跨 DPI/分辨率后窗口被放大而位置还在原处，就会跑到右下被裁切。
            x, y = int(state["window_x"]), int(state["window_y"])
            x, y = round(x * k), round(y * k)
        except (KeyError, TypeError, ValueError):
            x = y = None
    return {"w": w, "h": h, "x": x, "y": y,
            "zoomed": bool(state.get("window_zoomed", False)),
            "has_saved": has_saved}


# ---------- 设备发现：读同步盘上其他机器的 status.json ----------

def discover_peers(cfg: C.Config, alive_seconds: float = 15.0):
    """返回正在运行 MWBpy 的其它机器列表（经百度网盘同步的 status.json）。"""
    base = os.path.dirname(cfg.log_dir)
    own_dir = os.path.basename(cfg.log_dir)
    peers = []
    try:
        names = [d for d in os.listdir(base) if os.path.isdir(os.path.join(base, d))]
    except OSError:
        return peers
    for d in sorted(names):
        if d == own_dir:
            continue
        sp = os.path.join(base, d, "status.json")
        if not os.path.exists(sp):
            continue
        try:
            with open(sp, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("exited") or not data.get("pid"):
            continue
        ts = data.get("updated")
        if not ts:
            continue
        try:
            t = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
            if (datetime.now() - t).total_seconds() > alive_seconds:
                continue
        except Exception:
            continue
        ips = data.get("ips") or []
        ip = next((x for x in ips if x.startswith(("192.168.", "10.", "172."))),
                  ips[0] if ips else "")
        peers.append({
            "host": data.get("name") or d,
            "dir": d,
            "ip": ip,
            "role": data.get("role", ""),
            "connected": bool(data.get("link_connected")),
            "updated": ts,
        })
    return sorted(peers, key=lambda p: p["host"])


class GuiLogHandler(Handler):
    """把 mwbpy 日志送进队列，由 GUI 主线程轮询显示（跨线程安全）。"""

    def __init__(self, q):
        super().__init__()
        self.q = q
        self.setFormatter(_LOG_FMT)

    def emit(self, record: LogRecord):
        try:
            self.q.put_nowait(self.format(record))
        except Exception:
            pass


class App:
    def __init__(self, root: tk.Tk, cfg: C.Config, start_hidden: bool = False,
                 geom: dict = None):
        self.root = root
        # 共享 config.json 会被百度网盘同步到两端；若其中 role=connect，
        # 对端 GUI 也会变成"连接方"，甚至去连自己的 IP，导致两端都无人监听、
        # 永远连不上。因此 GUI 一律以"等待连接"起步：
        # 谁在界面上填了对方 IP 点"连接"，谁才成为连接方，另一端保持等待。
        cfg = replace(cfg, role="listen")
        # 本机独有设置优先于共享 config.json 的排列方向
        state = load_gui_state(cfg)
        if state.get("peer_side") in ("right", "left", "top", "bottom"):
            cfg = replace(cfg, peer_side=state["peer_side"])
        self.cfg = cfg
        self.core = None  # {"engine","link","hooks","stop","cfg"}
        self._log_q = queue.Queue(maxsize=500)
        self._busy = False
        self._last_status = 0.0
        self._last_peers = 0.0
        self._peer_rows = []  # Listbox 行索引 -> 对端信息
        self._tray = None     # 托盘图标（点叉后驻留）
        # 本地备份：独立 watcher 线程，事件经队列切回 UI 线程（不新开 UI 线程）
        self._bk_watcher = None
        self._bk_q = queue.Queue(maxsize=500)
        self._bk_last_stats = 0.0
        # 文件共享：独立 bulk 通道（独立端口 + 独立线程），不碰键鼠主链路
        self._share = None
        self._share_q = queue.Queue(maxsize=500)
        self._share_last_stats = 0.0
        self._share_row = {}
        # 托盘气泡节流状态：tid -> {"t": 上次气泡时间, "pct": 上次气泡百分比}
        self._share_notify = {}
        # 传送热键：独立观察线程，只在命中时读一次剪贴板（不监听、不改写）
        self._trigger = None
        # 截图模块：独立 F1 热键 + 钉屏/钉对面，与主链路完全解耦
        self._snap = None
        self._closing = False         # 退出后不再排下一次 _poll，避免 Tk 回调报错
        # 窗口几何：run_gui 解析好的当前 DPI 物理尺寸/位置/最大化态
        self._geom = geom or {}
        self._ui_dpi = _current_dpi()
        self._want_zoomed = bool(self._geom.get("zoomed"))
        self._geom_ready = False      # _fit_window 完成后才监听 Configure，
        self._geom_after = None       # 免得启动布局把用户保存的尺寸覆盖掉
        # 静默启动到托盘时，首次从托盘显示要再摆一次正中间，避免窗口管理器
        # 在首次映射时按自己的级联算法放到右下角。
        self._center_on_first_restore = bool(start_hidden)

        root.title("MWBpy 键鼠共享")
        self._build_ui()
        self._fit_window()
        # 用户手动缩放/移动后节流落盘；比 WM_ENDSESSION 更可靠（关机/强杀/托盘退出都覆盖）
        self.root.bind("<Configure>", self._on_root_configure)
        self._geom_ready = True
        self._refresh_ips()
        self._refresh_peers(force=True)
        self._refresh_arrange()

        setup(cfg.log_level, cfg.log_dir)
        log = get_logger()
        log.addHandler(GuiLogHandler(self._log_q))
        log.info("界面已启动，角色=%s 本方=%s", cfg.role, cfg.name)

        # 本地备份、文件共享都与共享核心完全解耦：起不来也绝不影响键鼠共享
        try:
            self._bk_boot()
        except Exception as exc:
            log.error("本地备份初始化失败：%r", exc)
        try:
            self._share_boot()
        except Exception as exc:
            log.error("文件共享初始化失败：%r", exc)

        self._autostart_var.set(get_autostart())
        self._start_core(cfg)
        # 截图模块：独立 F1 热键 + 钉屏/钉对面，与键鼠主链路完全解耦；
        # 起不来也绝不影响键鼠共享/文件共享。
        try:
            from . import snap as SN
            self._snap = SN.SnapManager(self.root, self.cfg,
                                        get_peer_ip=self._share_peer_ip,
                                        get_mode=lambda: (self.core["engine"].mode
                                                         if self.core else "local"),
                                        get_share=lambda: self._share,
                                        on_status=self._snap_msg_set)
            self._snap.start()
            # 同步本机配置里的启用/框选开关到设置页
            # （_build_snap_tab 早于 SnapManager 创建，那时还读不到 gui.json 的保存值）
            if hasattr(self, "_snap_enabled"):
                self._snap_enabled.set(self._snap.scfg.enabled)
            self._snap_note()
        except Exception as exc:
            self._snap = None
            log.error("截图模块启动失败：%r", exc)
        # 开机自启默认开启：仅首次运行（gui.json 无记录）自动写入注册表并记住，
        # 之后以用户手动开关为准（勾选状态存本机 gui.json，不随 config.json 同步）。
        self._ensure_default_autostart()
        # 点叉=最小化到托盘；托盘菜单可恢复窗口或真正退出
        self._init_tray()
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        # 开机自启后自动恢复上次连接：延迟到核心起来后执行（800ms）
        self.root.after(800, self._auto_connect_last)
        # exe 移动位置后的自启路径自动校准（后台线程，仅路径不一致时才动作）
        self.root.after(3000, self._fix_autostart_paths_later)
        self.root.after(300, self._poll)
        # 静默启动：主窗口在 run_gui 里于 tk.Tk() 之后就已隐藏（早于
        # iconbitmap，避免默认小窗闪现），这里只做兜底：托盘不可用时恢复
        # 正常显示，避免用户无法找回窗口。非静默启动由 run_gui 统一显示。
        if start_hidden:
            if self._tray is not None:
                get_logger().info("静默启动：主窗口已隐藏到托盘，共享继续运行")
            else:
                self.root.deiconify()

    # ---------- 界面（紧凑版） ----------

    def _fit_window(self):
        """UI 构建完成后定尺寸/位置，并 clamp 到屏幕内。

        实测 DPI 感知下 winfo/geometry 用的是物理像素（200% 屏
        winfo_screenwidth=2880），之前注释写的"逻辑像素"是错的。
        有保存记录时尊重用户设的尺寸，只保证不小于硬下限；仅首次运行
        （无记录）才按内容请求尺寸撑开，避免 200% 屏上控件把窗口撑爆。
        """
        try:
            self.root.update_idletasks()
            reqw, reqh = self.root.winfo_reqwidth(), self.root.winfo_reqheight()
            ww, wh = self.root.winfo_width(), self.root.winfo_height()
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            k = self._ui_dpi / 96.0
            min_w = max(480, min(round(MIN_GEOM_W * k), sw - 40))
            min_h = max(360, min(round(MIN_GEOM_H * k), sh - 40))
            if not self._geom.get("has_saved"):
                ww = max(ww, min(reqw, sw))
                wh = max(wh, min(reqh, sh))
            ww = max(ww, min_w)
            wh = max(wh, min_h)
            ww, wh = min(ww, sw), min(wh, sh)
            # 关键：withdraw 未映射时 winfo_width() 可能还是陈旧的 200x200，
            # 直接用它算中心会算出右下角。这里以已经 clamp 过的目标尺寸为准，
            # 并先 update 让 geometry 真正作用到 HWND，再读一次实际尺寸。
            self.root.geometry(f"{ww}x{wh}")
            self.root.update_idletasks()
            # 启动位置一律居中：保存的位置可能来自不同的分辨率/DPI/屏幕排列，
            # 只留 100px 在屏内的钳制会让窗口看起来"贴在右下角还被裁掉"。
            # 用户会话内手动移动仍然照常保存，但每次启动都从屏幕中间开始。
            vx, vy, vw, vh = W.virtual_screen()
            cx = vx + max(0, (vw - ww) // 2)
            cy = vy + max(0, (vh - wh) // 2)
            self._geom_center = (cx, cy)
            self.root.geometry(f"{ww}x{wh}+{cx}+{cy}")
            self.root.update_idletasks()
        except Exception as exc:
            get_logger().error("窗口适配失败：%r", exc)

    def _save_window_geometry(self):
        """统一保存窗口几何：所有退出路径 + 用户手动缩放后都走这里。

        只在 normal/zoomed 状态保存；最小化/隐藏时尺寸无意义，保留上次有效值。
        zoomed 时不覆盖 normal 尺寸，保证取消最大化后仍是用户原来的大小。
        """
        if getattr(self, "_closing", False):
            return
        try:
            st = self.root.state()
        except Exception:
            st = "normal"
        if st not in ("normal", "zoomed"):
            return
        state = load_gui_state(self.cfg)
        state["window_zoomed"] = (st == "zoomed")
        self._want_zoomed = state["window_zoomed"]
        if st == "normal":
            w, h = self.root.winfo_width(), self.root.winfo_height()
            if w > 1 and h > 1:
                state["window_w"], state["window_h"] = int(w), int(h)
                state["window_x"] = int(self.root.winfo_x())
                state["window_y"] = int(self.root.winfo_y())
                state["geom_dpi"] = round(_current_dpi(), 2)
        save_gui_state(self.cfg, state)

    def _on_root_configure(self, event=None):
        """用户手动改尺寸/位置后节流落盘。

        比 WM_ENDSESSION 更可靠：关机、强杀、托盘退出都不会漏保存。
        """
        if event is not None and event.widget is not self.root:
            return
        if not self._geom_ready or self._closing or self._geom_after:
            return
        try:
            self._geom_after = self.root.after(1200, self._on_geom_save_timer)
        except Exception:
            pass

    def _on_geom_save_timer(self):
        self._geom_after = None
        self._save_window_geometry()

    def _build_ui(self):
        # 全局页头（Notebook 之外，四页共享）。pack 顺序：头 → 底栏 → 中间主体。
        header = ttk.Frame(self.root, padding=(16, 12, 16, 8))
        header.pack(fill="x", side="top")
        mark = tk.Canvas(header, width=34, height=34, highlightthickness=0,
                         bd=0, bg=UI_ACCENT)
        mark.pack(side="left", padx=(0, 10))
        try:
            mark.create_rectangle(7, 10, 16, 22, fill="#ffffff", outline="")
            mark.create_rectangle(18, 10, 27, 22, fill="#B5D4F4", outline="")
        except Exception:
            pass
        titles = ttk.Frame(header)
        titles.pack(side="left")
        ttk.Label(titles, text="MWBpy",
                  font=("Microsoft YaHei UI", 15, "bold")).pack(anchor="w")
        ttk.Label(titles, text="键鼠共享", style="Muted.TLabel").pack(anchor="w")

        right = ttk.Frame(header)
        right.pack(side="right")
        ui_button(right, "设置", self._open_settings).pack(side="right", padx=(10, 0))
        stbox = ttk.Frame(right)
        stbox.pack(side="right")
        # _conn / _conn_sub 仍是 _poll 直接更新的原控件（tk.Label 也支持 config foreground）
        self._conn = tk.Label(stbox, text="● 未连接",
                              font=("Microsoft YaHei UI", 12, "bold"),
                              bg=UI_SURFACE, fg=UI_ERR, padx=12, pady=4, bd=0)
        self._conn.pack(anchor="e")
        self._conn_sub = ttk.Label(stbox, text="…", style="Muted.TLabel")
        self._conn_sub.pack(anchor="e")

        footer = ttk.Frame(self.root, padding=(16, 6, 16, 6))
        footer.pack(fill="x", side="bottom")
        self._status = ttk.Label(footer, text="", style="Sub.TLabel")
        self._status.pack(side="left")
        try:
            from .snap import BUILD_TAG as _tag
        except Exception:
            _tag = ""
        ttk.Label(footer, text="MWBpy" + (" · " + _tag if _tag else ""),
                  style="Muted.TLabel").pack(side="right")

        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True, padx=12, pady=(0, 4))
        self._notebook = nb

        # 标签页图标：PNG 资源缺失时自动退化成纯文字，绝不影响建窗
        self._tab_imgs = {}
        _ico = icon_path()
        if _ico:
            _base = os.path.dirname(_ico)
            for _key, _fn in (("conn", "tab_conn.png"),
                              ("backup", "tab_backup.png"),
                              ("share", "tab_share.png"),
                              ("snap", "tab_snap.png")):
                try:
                    _p = os.path.join(_base, _fn)
                    if os.path.isfile(_p):
                        self._tab_imgs[_key] = tk.PhotoImage(file=_p)
                except Exception:
                    pass

        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="连接", **_tab_kw(self, "conn"))

        # 连接页两栏：右栏保留 720x440 排列画布与全部坐标常量，左栏填掉原空白
        cols = ttk.Frame(f)
        cols.pack(fill="both", expand=True)
        left_outer, left = ui_card(cols, "连接")
        left_outer.pack(side="left", fill="both", expand=True, padx=(0, 10))
        right_outer, right_col = ui_card(cols, "屏幕排列")
        right_outer.pack(side="left", fill="y")

        row = ttk.Frame(left)
        row.pack(fill="x", pady=(0, 8))
        ttk.Label(row, text="本机IP:").pack(side="left")
        self._ips = ttk.Label(row, text="…", font=("Consolas", 11),
                              foreground=UI_ACCENT)
        self._ips.pack(side="left", padx=(4, 6))
        ui_button(row, "刷新", self._refresh_ips).pack(side="right")

        g2, g2i = ui_card(left, "可连接的对方（点击即连接）", pad=8)
        g2.pack(fill="x", pady=(0, 8))
        self._peer_list = tk.Listbox(g2i, height=1, font=("Consolas", 11),
                                     activestyle="none", selectbackground="#cfe3ff")
        self._peer_list.pack(fill="x")
        self._peer_list.bind("<ButtonRelease-1>", self._on_peer_click)

        row2 = ttk.Frame(left)
        row2.pack(fill="x")
        ttk.Label(row2, text="对方IP:").pack(side="left")
        self._peer_entry = ttk.Entry(row2, font=("Consolas", 11), width=14)
        self._peer_entry.pack(side="left", fill="x", expand=True, padx=(4, 6))
        ui_button(row2, "连接", self._connect_peer, primary=True).pack(side="left")

        how, howi = ui_card(left, "如何使用", pad=10)
        how.pack(fill="x", pady=(14, 0))
        for _s in ("1　两台电脑都运行 MWBpy，确认上面的本机 IP",
                   "2　点击列表里的对方，或填写对方 IP 后点「连接」",
                   "3　把鼠标移到屏幕边缘即可进入对端"):
            ttk.Label(howi, text=_s, style="Sub.TLabel").pack(anchor="w", pady=2)

        # 屏幕排列：Canvas 尺寸 / SLOTS / LOCAL_BOX / 拖动回调全部原样
        self._arr_canvas = tk.Canvas(right_col, width=ARR_W, height=ARR_H,
                                     background="#ffffff",
                                     highlightthickness=1,
                                     highlightbackground=UI_BORDER)
        self._arr_canvas.pack()
        self._arr_canvas.bind("<Button-1>", self._arr_press)
        self._arr_canvas.bind("<B1-Motion>", self._drag_peer)
        self._arr_canvas.bind("<ButtonRelease-1>", self._drop_peer)
        ttk.Label(right_col, style="Muted.TLabel",
                  text="拖动「对方」屏幕到本机四侧，靠近自动吸附；连接后同步到对端。").pack(
                      anchor="w", pady=(8, 0))

        self._build_backup_tab(nb)
        self._build_share_tab(nb)
        self._build_snap_tab(nb)
        # 设置弹层最后构建：此时各页的 BooleanVar 都已就绪
        self._build_settings()

    # ---------- 全局设置弹层（跨页设置集中；变量名与回调完全不变） ----------

    def _build_settings(self):
        self._autostart_var = tk.BooleanVar(value=False)
        self._admin_var = tk.BooleanVar(value=admin_task_exists())
        self._show_log = tk.BooleanVar(value=False)

        win = tk.Toplevel(self.root)
        win.title("MWBpy 设置")
        win.withdraw()
        win.protocol("WM_DELETE_WINDOW", self._hide_settings)
        self._settings_win = win
        wrap = ttk.Frame(win, padding=16)
        wrap.pack(fill="both", expand=True)
        ttk.Label(wrap, text="设置",
                  font=("Microsoft YaHei UI", 14, "bold")).pack(anchor="w")
        ttk.Label(wrap, text="这些设置只对本机生效，不随共享配置同步",
                  style="Muted.TLabel").pack(anchor="w", pady=(0, 12))

        o1, i1 = ui_card(wrap, "启动与权限")
        o1.pack(fill="x", pady=(0, 10))
        self._autostart_cb = ttk.Checkbutton(i1, text="开机自启",
                                             variable=self._autostart_var,
                                             command=self._toggle_autostart)
        self._autostart_cb.pack(anchor="w")
        ttk.Checkbutton(i1, text="管理员模式（避免高权限窗口拦截跨屏光标）",
                        variable=self._admin_var,
                        command=self._toggle_admin_mode).pack(anchor="w", pady=(6, 0))
        if self._admin_var.get():
            self._autostart_var.set(True)
            self._autostart_cb.state(["disabled"])

        o2, i2 = ui_card(wrap, "文件传送")
        o2.pack(fill="x", pady=(0, 10))
        if hasattr(self, "_hk_mode"):
            ttk.Checkbutton(i2, text="连击 Ctrl 传送（默认双击任意 Ctrl）",
                            variable=self._hk_mode, onvalue="tap", offvalue="off",
                            command=self._hk_apply).pack(anchor="w")
        # _hk_note 会更新这个标签（原先在共享页里，现随设置集中）
        self._hk_hint = ttk.Label(i2, text="", foreground=UI_OK)
        self._hk_hint.pack(anchor="w", pady=(4, 0))

        o3, i3 = ui_card(wrap, "诊断")
        o3.pack(fill="x")
        ttk.Checkbutton(i3, text="显示日志", variable=self._show_log,
                        command=self._toggle_log).pack(anchor="w")
        self._log_wrap = ttk.Frame(i3)
        self._log_text = tk.Text(self._log_wrap, height=8, font=("Consolas", 9),
                                 wrap="none", state="disabled",
                                 background=UI_SURFACE)
        lsb = ttk.Scrollbar(self._log_wrap, command=self._log_text.yview)
        self._log_text.configure(yscrollcommand=lsb.set)
        self._log_text.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")
        ui_button(wrap, "关闭", self._hide_settings).pack(anchor="e", pady=(12, 0))

    def _open_settings(self):
        try:
            w = self._settings_win
            w.deiconify()
            w.lift()
            try:
                x = self.root.winfo_rootx() + max((self.root.winfo_width() - 420) // 2, 0)
                y = self.root.winfo_rooty() + 80
                w.geometry("+%d+%d" % (max(x, 0), max(y, 0)))
            except Exception:
                pass
        except Exception:
            pass

    def _hide_settings(self):
        try:
            self._settings_win.withdraw()
        except Exception:
            pass

    def _manual_capture(self):
        """截图页「立即截图」：复用 SnapManager 已有的手动入口，不改截图逻辑。"""
        try:
            if getattr(self, "_snap", None) is None:
                self._set_status("截图模块未启动", UI_ERR)
                return
            self._snap.capture_now()
        except Exception as exc:
            get_logger().warning("手动截图失败：%r", exc)
            self._set_status("截图失败：" + str(exc), UI_ERR)

    def _clear_share_log(self):
        try:
            self._sh_tree.delete(*self._sh_tree.get_children())
            self._share_row.clear()
        except Exception:
            pass

    def _clear_backup_log(self):
        try:
            self._bk_tree.delete(*self._bk_tree.get_children())
            self._bk_row_target.clear()
        except Exception:
            pass

    # ---------- 本地备份页（纯本地，不碰共享核心） ----------

    def _build_backup_tab(self, nb):
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="本地备份", **_tab_kw(self, "backup"))

        self._bk_enabled = tk.BooleanVar(value=False)
        self._bk_src = tk.StringVar()
        self._bk_dst = tk.StringVar()
        self._bk_mirror = tk.BooleanVar(value=True)
        self._bk_interval = tk.StringVar(value="1.5")
        self._bk_debounce = tk.StringVar(value="0.8")
        self._bk_max_mb = tk.StringVar(value="0")
        self._bk_exclude = tk.StringVar(value=", ".join(DEFAULT_EXCLUDES))
        self._bk_retention = tk.BooleanVar(value=False)
        self._bk_days = tk.StringVar(value="30")
        self._bk_count = tk.StringVar(value="0")
        self._bk_src_applied = ""
        self._bk_dst_applied = ""

        # 页头：启用开关 + 状态
        top = ttk.Frame(f)
        top.pack(fill="x")
        ttk.Checkbutton(top, text="启用", variable=self._bk_enabled,
                        command=self._bk_apply).pack(side="left")
        self._bk_status = ttk.Label(top, text="未启用", style="Muted.TLabel")
        self._bk_status.pack(side="right")
        ttk.Label(f, style="Muted.TLabel",
                  text="文件夹有改动时，按「原名 + 时间戳」自动另存一份。").pack(
                      anchor="w", pady=(6, 8))

        # 统一路径行积木 + 流向箭头
        o1, i1 = ui_card(f, "文件夹流向", pad=10)
        o1.pack(fill="x", pady=(0, 8))
        ui_path_row(i1, "监视文件夹", self._bk_src,
                    lambda: self._bk_browse(self._bk_src),
                    open_cmd=lambda: ui_open_dir(self._bk_src.get()),
                    autosave_cb=self._bk_autosave)
        ttk.Label(i1, text="↓", foreground=UI_ACCENT).pack(anchor="w", padx=(4, 0))
        ui_path_row(i1, "备份到", self._bk_dst,
                    lambda: self._bk_browse(self._bk_dst),
                    open_cmd=self._bk_open_dst,
                    autosave_cb=self._bk_autosave)

        ops = ttk.Frame(f)
        ops.pack(fill="x", pady=(0, 10))
        ui_button(ops, "立即备份", self._bk_baseline, primary=True).pack(side="left")
        ui_button(ops, "打开备份目录", self._bk_open_dst).pack(side="left", padx=(8, 0))

        # 统一记录卡：Treeview 创建/列配置/滚动条/双击绑定全部原样
        o2, i2 = ui_card(f, None, pad=8)
        o2.pack(fill="both", expand=True)
        bar = ttk.Frame(i2)
        bar.pack(fill="x")
        ttk.Label(bar, text="最近备份（双击打开）",
                  style="CardTitle.TLabel").pack(side="left")
        ui_button(bar, "清空", self._clear_backup_log).pack(side="right")
        grid = ttk.Frame(i2)
        grid.pack(fill="both", expand=True, pady=(8, 0))
        cols = ("time", "source", "backup")
        self._bk_tree = ttk.Treeview(grid, columns=cols, show="headings", height=9,
                                     style=_treeview_style("Backup.Treeview"))
        for col, title, width, minw in (("time", "时间", 160, 150),
                                        ("source", "原文件", 280, 130),
                                        ("backup", "备份文件", 340, 150)):
            self._bk_tree.heading(col, text=title, anchor="w")
            self._bk_tree.column(col, width=width, minwidth=minw,
                                 stretch=True, anchor="w")
        vsb = ttk.Scrollbar(grid, orient="vertical", command=self._bk_tree.yview)
        hsb = ttk.Scrollbar(grid, orient="horizontal", command=self._bk_tree.xview)
        self._bk_tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self._bk_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        grid.columnconfigure(0, weight=1)
        grid.rowconfigure(0, weight=1)
        ui_tree_tags(self._bk_tree)
        self._bk_empty = ui_empty(grid, "还没有备份记录")
        self._bk_tree.bind("<Double-1>", self._bk_open_selected)
        self._bk_row_target = {}

    def _bk_emit(self, kind, data):
        try:
            self._bk_q.put_nowait((kind, data))
        except queue.Full:
            pass

    def _bk_set_status(self, text, color="#222222"):
        try:
            self._bk_status.config(text=text, foreground=ui_color(color))
        except Exception:
            pass

    def _bk_browse(self, var):
        try:
            cur = var.get().strip()
            path = filedialog.askdirectory(
                title="选择文件夹", initialdir=cur if os.path.isdir(cur) else None)
            if path:
                var.set(os.path.normpath(path))
                # 选完立即让配置生效：停掉旧 watcher、按新路径重建，
                # 否则界面路径改了、后台监视的还是旧目录（会一直备份旧目录）。
                self._bk_autosave()
        except Exception as exc:
            self._bk_set_status(f"选择文件夹失败：{exc}", "#c5221f")

    def _bk_read_cfg(self) -> BackupConfig:
        return BackupConfig.from_dict({
            "src": self._bk_src.get().strip(),
            "dst": self._bk_dst.get().strip(),
            "enabled": bool(self._bk_enabled.get()),
            "mirror_dirs": bool(self._bk_mirror.get()),
            "exclude": self._bk_exclude.get(),
            "scan_interval": self._bk_interval.get(),
            "debounce": self._bk_debounce.get(),
            "max_file_mb": self._bk_max_mb.get(),
            "retention_enabled": bool(self._bk_retention.get()),
            "retention_days": self._bk_days.get(),
            "retention_count": self._bk_count.get(),
        })

    def _bk_load_vars(self, cfg: BackupConfig):
        self._bk_enabled.set(cfg.enabled)
        self._bk_src.set(cfg.src)
        self._bk_dst.set(cfg.dst)
        self._bk_mirror.set(cfg.mirror_dirs)
        self._bk_interval.set(str(cfg.scan_interval))
        self._bk_debounce.set(str(cfg.debounce))
        self._bk_max_mb.set(str(cfg.max_file_mb))
        self._bk_exclude.set(", ".join(cfg.exclude))
        self._bk_retention.set(cfg.retention_enabled)
        self._bk_days.set(str(cfg.retention_days))
        self._bk_count.set(str(cfg.retention_count))

    def _bk_boot(self):
        """启动时恢复本机独有的备份设置（gui.json），启用则拉起 watcher。"""
        cfg = BackupConfig.from_dict(load_gui_state(self.cfg).get("backup"))
        self._bk_load_vars(cfg)
        # 记账：当前界面显示的就是已生效的路径（哪怕未启用），
        # 避免启动后第一次交互被误判为「路径有变化」而多余重启。
        self._bk_src_applied = cfg.src
        self._bk_dst_applied = cfg.dst
        self._bk_refresh_recent(cfg)
        if not cfg.enabled:
            self._bk_set_status("未启用")
            return
        err = validate_paths(cfg.src, cfg.dst)
        if err:
            self._bk_enabled.set(False)
            self._bk_set_status("上次配置已失效：" + err, "#c5221f")
            # 写回停用，避免每次开机都拿一个已经失效的路径重试
            try:
                cfg.enabled = False
                st = load_gui_state(self.cfg)
                st["backup"] = cfg.to_dict()
                save_gui_state(self.cfg, st)
            except Exception:
                pass
            return
        try:
            w = BackupWatcher(cfg, self._bk_emit)
            w.start()
            self._bk_watcher = w
            self._bk_set_status("运行中", "#188038")
        except (BackupError, OSError) as exc:
            self._bk_enabled.set(False)
            self._bk_set_status(f"启动失败：{exc}", "#c5221f")

    def _bk_autosave(self, *a):
        # 替代原「保存」按钮：两个路径变了就自动保存并重建 watcher。
        # 仅在值真正变化时才重启，避免失焦/回车时的无意义重建。
        # 注意：不在这一层预置 _bk_*_applied，而是让 _bk_apply 在「真正保存成功」
        # 之后才记账——否则「上一轮还在收尾」提前返回时会把未生效的新路径记成
        # 已生效，导致以后再也检测不到变更、永不重启。
        new_src = self._bk_src.get().strip()
        new_dst = self._bk_dst.get().strip()
        if (new_src == getattr(self, "_bk_src_applied", "")
                and new_dst == getattr(self, "_bk_dst_applied", "")):
            return
        self._bk_apply()

    def _bk_apply(self):
        """改了设置就保存并重启 watcher；共享核心完全不参与。"""
        cfg = self._bk_read_cfg()
        if cfg.enabled:
            err = validate_paths(cfg.src, cfg.dst)
            if err:
                self._bk_set_status(err, "#c5221f")
                if self._bk_watcher is not None:
                    # 已经有 watcher 在跑：把输入框改回正在生效的目录，
                    # 避免界面显示一个并未生效的路径、状态却还是「已启用」。
                    self._bk_dst.set(self._bk_watcher.cfg.dst)
                    self._bk_src.set(self._bk_watcher.cfg.src)
                else:
                    self._bk_enabled.set(False)
                return
        # 先停旧线程再落盘：stop 超时说明还在复制大文件，这时不能起第二个
        # watcher 写同一个 sqlite 索引，也不能保存一个并未生效的配置。
        if not self._bk_stop():
            self._bk_set_status("上一轮备份还在收尾，请稍后再保存", "#c5221f")
            return
        try:
            st = load_gui_state(self.cfg)
            st["backup"] = cfg.to_dict()
            save_gui_state(self.cfg, st)
        except Exception as exc:
            get_logger().warning("保存本地备份设置失败：%r", exc)
        # 配置已落盘：无论启用还是停用，都记下当前生效的路径，
        # 这样下次改动才能被正确识别为「有新变化」而重启 watcher。
        self._bk_src_applied = cfg.src
        self._bk_dst_applied = cfg.dst
        if not cfg.enabled:
            self._bk_refresh_recent(cfg)
            self._bk_set_status("已停用", "#666666")
            return
        try:
            w = BackupWatcher(cfg, self._bk_emit)
            w.start()
            self._bk_watcher = w
            self._bk_refresh_recent(cfg)
            self._bk_set_status("运行中", "#188038")
        except (BackupError, OSError) as exc:
            # 启动失败却把 enabled=true 存下来，会导致每次开机都重试同一个
            # 坏配置并反复报错。这里同步写回停用状态。
            self._bk_enabled.set(False)
            cfg.enabled = False
            try:
                st = load_gui_state(self.cfg)
                st["backup"] = cfg.to_dict()
                save_gui_state(self.cfg, st)
            except Exception:
                pass
            self._bk_set_status(f"启动失败，已自动停用：{exc}", "#c5221f")

    def _bk_stop(self) -> bool:
        """返回旧线程是否已经干净退出（False=还在收尾，不能起新 watcher）。"""
        w, self._bk_watcher = self._bk_watcher, None
        if w is None:
            return True
        try:
            w.stop(timeout=1.5)   # UI 线程里最多等 1.5 秒，别让窗口假死
        except Exception:
            pass
        try:
            return not w.stats()["running"]
        except Exception:
            return True

    def _bk_baseline(self):
        if self._bk_watcher is None:
            self._bk_set_status("请先启用本地备份", "#c5221f")
            return
        self._bk_watcher.request_baseline()
        self._bk_set_status("已排入备份队列", "#0b57d0")

    def _bk_open_dst(self):
        dst = self._bk_dst.get().strip()
        if not os.path.isdir(dst):
            messagebox.showerror("本地备份", "备份文件夹还不存在或路径无效")
            return
        try:
            os.startfile(dst)
        except Exception as exc:
            self._bk_set_status(f"打开失败：{exc}", "#c5221f")

    def _bk_open_selected(self, _evt):
        try:
            iid = self._bk_tree.selection()[0]
            path = self._bk_row_target.get(iid)
            if path and os.path.isfile(path):
                os.startfile(path)
        except Exception:
            pass

    @staticmethod
    def _bk_time(ts) -> str:
        """精确到毫秒：同一秒内的几十条全量备份不会全显示成同一个时间。"""
        try:
            return datetime.fromtimestamp(float(ts)).strftime("%m-%d %H:%M:%S.%f")[:-3]
        except Exception:
            return ""

    def _bk_refresh_recent(self, cfg: BackupConfig):
        if not hasattr(self, "_bk_tree"):
            return
        self._bk_tree.delete(*self._bk_tree.get_children())
        self._bk_row_target.clear()
        if not cfg.dst:
            return
        try:
            rows = BackupWatcher(cfg).recent(30)
        except Exception:
            rows = []
        for idx, r in enumerate(rows):
            when = self._bk_time(r["ts"])
            iid = self._bk_tree.insert(
                "", "end", values=(when, r["relpath"], r["backup_name"]),
                tags=("fresh",) if idx == len(rows) - 1 else ())
            self._bk_row_target[iid] = os.path.join(
                cfg.dst, *r["rel_target"].split("/"))

    def _bk_drain(self):
        """在现有 _poll（每 300ms）里把备份线程的事件切回 UI 线程。"""
        try:
            while True:
                kind, data = self._bk_q.get_nowait()
                if kind == "backup":
                    when = self._bk_time(data["ts"])
                    iid = self._bk_tree.insert("", 0, values=(
                        when, data["relpath"], data["backup_name"]),
                        tags=("fresh",))
                    self._bk_row_target[iid] = os.path.join(
                        data.get("dst") or self._bk_dst.get().strip(),
                        *data["rel_target"].split("/"))
                    children = self._bk_tree.get_children()
                    for prev in children[1:]:
                        try:
                            self._bk_tree.item(prev, tags=())
                        except Exception:
                            pass
                    for old in children[30:]:
                        self._bk_row_target.pop(old, None)
                        self._bk_tree.delete(old)
                elif kind == "error":
                    get_logger().warning("[本地备份] %s", data.get("message", ""))
                elif kind == "deleted":
                    get_logger().info("[本地备份] %s 已删除（历史备份保留）",
                                      data.get("relpath", ""))
        except queue.Empty:
            pass
        now = time.time()
        if now - self._bk_last_stats < 2.0:
            return
        self._bk_last_stats = now
        w = self._bk_watcher
        if w is None:
            return
        s = w.stats()
        last = (datetime.fromtimestamp(s["last_ts"]).strftime("%m-%d %H:%M")
                if s["last_ts"] else "无")
        text = (f"{'运行中' if s['running'] else '已停止'} · "
                f"累计 {s['total']} 份 · 上次 {last}")
        if s["last_error"]:
            text += f" · 错误：{str(s['last_error'])[:40]}"
            self._bk_set_status(text, "#c5221f")
        else:
            self._bk_set_status(text, "#188038")

    # ---------- 文件共享页（独立 bulk 通道，不碰键鼠主链路） ----------

    def _build_share_tab(self, nb):
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="文件共享", **_tab_kw(self, "share"))

        # 端口/限速/上限是技术参数，自动接收/右键菜单/文字进剪贴板是定稿行为，
        # 热键细节也固定为「双击任意 Ctrl」——都不占版面。变量仍在，
        # 沿用本机 gui.json 已保存的值，用户只需管开关和接收文件夹。
        self._sh_enabled = tk.BooleanVar(value=True)
        self._sh_recv = tk.StringVar()
        self._sh_port = tk.StringVar(value=str(int(self.cfg.listen_port) + BULK_PORT_OFFSET))
        self._sh_rate = tk.StringVar(value="0")
        self._sh_max = tk.StringVar(value="500")
        self._hk_mode = tk.StringVar(value="tap")
        self._hk_hint = None

        head = ttk.Frame(f)
        head.pack(fill="x")
        ttk.Checkbutton(head, text="启用", variable=self._sh_enabled,
                        command=self._share_apply).pack(side="left")
        self._sh_status = ttk.Label(head, text="未启动", style="Muted.TLabel")
        self._sh_status.pack(side="right")

        o0, i0 = ui_card(f, "三步传送", pad=10)
        o0.pack(fill="x", pady=(8, 8))
        for _s in ("1　复制文件或文字", "2　双击任意 Ctrl 发送", "3　对面自动接收"):
            ttk.Label(i0, text=_s, style="Sub.TLabel").pack(anchor="w", pady=1)

        o1, i1 = ui_card(f, "接收文件夹", pad=10)
        o1.pack(fill="x", pady=(0, 10))
        self._sh_recv_applied = ""
        ui_path_row(i1, "路径", self._sh_recv, self._share_browse,
                    open_cmd=self._share_open_recv,
                    autosave_cb=self._share_autosave, width=6)

        o2, i2 = ui_card(f, None, pad=8)
        o2.pack(fill="both", expand=True)
        bar = ttk.Frame(i2)
        bar.pack(fill="x")
        ttk.Label(bar, text="传输记录", style="CardTitle.TLabel").pack(side="left")
        ui_button(bar, "清空", self._clear_share_log).pack(side="right")
        grid = ttk.Frame(i2)
        grid.pack(fill="both", expand=True, pady=(8, 0))
        cols = ("time", "dir", "name", "progress", "state")
        self._sh_tree = ttk.Treeview(grid, columns=cols, show="headings", height=8,
                                     style=_treeview_style("Share.Treeview"))
        for col, title, width, minw in (("time", "时间", 150, 130),
                                        ("dir", "方向", 60, 54),
                                        ("name", "文件", 260, 160),
                                        ("progress", "进度", 110, 90),
                                        ("state", "状态", 190, 150)):
            self._sh_tree.heading(col, text=title, anchor="w")
            self._sh_tree.column(col, width=width, minwidth=minw,
                                 stretch=True, anchor="w")
        vsb = ttk.Scrollbar(grid, orient="vertical", command=self._sh_tree.yview)
        hsb = ttk.Scrollbar(grid, orient="horizontal", command=self._sh_tree.xview)
        self._sh_tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self._sh_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        grid.columnconfigure(0, weight=1)
        grid.rowconfigure(0, weight=1)
        ui_tree_tags(self._sh_tree)
        self._sh_empty = ui_empty(grid, "还没有传输记录 · 复制文件后双击 Ctrl 发送")

    # ---------- 传送热键（纯观察，不改按键转发） ----------

    def _hk_read_cfg(self) -> HotkeyConfig:
        # 界面只留开/关，其余一律用定稿默认「双击任意 Ctrl / 400ms」。
        # 旧 gui.json 可能存过三击右 Ctrl 或组合键，那些控件删掉后用户无从改回，
        # 留着会造成「双击 Ctrl 没反应」，所以不再继承这些参数。
        return HotkeyConfig(
            enabled=self._hk_mode.get() != "off",
            mode="tap", taps=2, window_ms=400, ctrl_side="any",
        )

    def _hk_load_vars(self, hcfg: HotkeyConfig):
        self._hk_mode.set("off" if (not hcfg.enabled or hcfg.mode == "off") else "tap")

    def _hk_apply(self):
        hcfg = self._hk_read_cfg()
        save_hotkey_config(self.cfg, hcfg)
        if self._trigger is not None:
            self._trigger.set_config(hcfg)
        self._hk_note("已保存" if hcfg.enabled else "已关闭")

    def _hk_note(self, text, color="#188038"):
        try:
            self._hk_hint.config(text=text, foreground=ui_color(color))
        except Exception:
            pass

    def _share_emit(self, kind, data):
        try:
            self._share_q.put_nowait((kind, data))
        except queue.Full:
            pass

    def _share_clipboard_request(self, payload, meta):
        """接收线程回调：把写剪贴板投递到 Tk 主线程执行。

        Win32 剪贴板需要一个能长期存活的窗口做 owner。以前在临时接收线程里
        OpenClipboard(NULL) + EmptyClipboard，owner 被置空，SetClipboardData
        经常静默失败、或者线程一退出内容就丢了——界面却仍显示"已保存"，
        用户在对面怎么 Ctrl+V 都贴不出来。
        """
        try:
            self.root.after(0, lambda: self._share_do_clipboard(payload, meta))
        except Exception:
            pass

    def _share_do_clipboard(self, payload, meta):
        """主线程：真正写剪贴板，并把结果标到传输记录那一行。"""
        from .clip import set_clipboard_text, set_clipboard_items

        name = str(meta.get("name", "?"))
        tid = meta.get("id", "")
        kind = payload.get("kind")
        try:
            hwnd = int(self.root.winfo_id())
        except Exception:
            hwnd = None
        ok = False
        try:
            if kind == "text":
                ok = set_clipboard_text(payload.get("text", ""), hwnd=hwnd)
                if not ok:
                    # 双保险：某些远程/高完整性环境下 Win32 那套仍可能被拒，
                    # 退回 Tk 自己的剪贴板实现（它用的窗口 owner 一定属于主线程）。
                    try:
                        self.root.clipboard_clear()
                        self.root.clipboard_append(payload.get("text", ""))
                        ok = True
                        get_logger().info("[文件共享] %s 已用界面兜底方式放进剪贴板", name)
                    except Exception as exc:
                        get_logger().warning("[文件共享] 界面兜底写剪贴板也失败：%r", exc)
            elif kind == "image":
                ok = set_clipboard_items(paths=[payload["path"]], image_path=payload["path"],
                                        hwnd=hwnd)
            else:  # files / 文件夹
                ok = set_clipboard_items(paths=payload.get("paths", []), hwnd=hwnd)
        except Exception as exc:
            ok = False
            get_logger().warning("[文件共享] 写剪贴板异常：%r", exc)
        if ok:
            label = ("可粘贴 ✓" if kind == "text" else
                     "可粘贴 ✓（图片）" if kind == "image" else
                     "可粘贴 ✓（文件）")
            get_logger().info("[文件共享] %s 已放进本机剪贴板，可直接 Ctrl+V", name)
            self._share_emit("clipboard", {"id": tid, "text": label, "ok": True})
        else:
            get_logger().warning("[文件共享] %s 写入剪贴板失败（可能被其它程序占用），"
                                 "请打开接收文件夹手动使用", name)
            self._share_emit("clipboard", {"id": tid,
                                           "text": "仅存盘 · 剪贴板忙", "ok": False})

    def _share_status(self, text, color="#222222"):
        try:
            self._sh_status.config(text=text, foreground=ui_color(color))
        except Exception:
            pass

    def _share_read_cfg(self) -> ShareConfig:
        # 全自动接收 / 右键菜单常驻 / 文字自动进剪贴板是定稿行为，不再给开关；
        # 端口、限速、上限是技术参数，沿用 gui.json 里已保存的值（界面隐藏）。
        # 注意 clipboard_echo 只认 auto_paste 键，旧代码传 clipboard_echo 会被忽略。
        return ShareConfig.from_dict({
            "enabled": bool(self._sh_enabled.get()),
            "recv_dir": self._sh_recv.get().strip(),
            "port": self._sh_port.get(),
            "rate_mb": self._sh_rate.get(),
            "max_file_mb": self._sh_max.get(),
            "auto_receive": True,
            "context_menu": True,
            "auto_paste": True,
        })

    def _share_load_vars(self, scfg: ShareConfig):
        self._sh_enabled.set(scfg.enabled)
        self._sh_recv.set(scfg.recv_dir)
        self._sh_port.set(str(scfg.port or int(self.cfg.listen_port) + BULK_PORT_OFFSET))
        self._sh_rate.set(str(scfg.rate_mb))
        self._sh_max.set(str(scfg.max_file_mb))
        self._hk_load_vars(load_hotkey_config(self.cfg))

    def _share_peer_ip(self) -> str:
        """对端 IP 优先从已建立的主链路取，取不到再退回同步盘上的设备发现。"""
        core = self.core
        if not core:
            return ""
        link, c = core["link"], core["cfg"]
        if not link.connected:
            return ""
        if c.role == "connect":
            return c.peer_host
        addr = (getattr(link, "_peer_addr", "") or "").split(":")[0]
        if addr:
            return addr
        try:
            peers = discover_peers(self.cfg)
            if peers:
                return peers[0]["ip"]
        except Exception:
            pass
        return ""

    def _share_boot(self):
        self._share_load_vars(load_share_config(self.cfg))
        scfg = self._share_read_cfg()
        # 热键观察线程与通道解耦：通道没启用也要能给出明确提示。
        # 用界面这边的定稿配置启动并写回，避免旧 gui.json 里的三击 / 组合键
        # 和界面显示的「双击任意 Ctrl」不一致。
        hcfg = self._hk_read_cfg()
        try:
            save_hotkey_config(self.cfg, hcfg)
        except Exception:
            pass
        try:
            self._trigger = ShareTrigger(lambda: self._share, self._share_emit, hcfg)
            self._trigger.start()
        except Exception as exc:
            get_logger().warning("传送热键启动失败：%r", exc)
        # 右键菜单是核心入口，始终注册（exe 挪过位置时顺带把 command 重写成当前路径）
        try:
            set_context_menu(True)
        except Exception as exc:
            get_logger().warning("注册右键菜单失败：%r", exc)
        if not scfg.enabled:
            self._share_status("已停用")
            return
        try:
            m = ShareManager(self.cfg, scfg, self._share_emit, self._share_peer_ip,
                             clipboard_fn=self._share_clipboard_request,
                             pin_fn=self._share_pin_request)
            m.start()
            self._share = m
            self._share_status(f"运行中 · 端口 {m.port}", "#188038")
        except Exception as exc:
            self._share_status(f"启动失败：{exc}", "#c5221f")

    def _share_apply(self):
        scfg = self._share_read_cfg()
        self._share_stop()
        try:
            set_context_menu(True)
        except Exception as exc:
            get_logger().warning("注册右键菜单失败：%r", exc)
        save_share_config(self.cfg, scfg)
        if not scfg.enabled:
            self._share_status("已停用", "#666666")
            return
        try:
            m = ShareManager(self.cfg, scfg, self._share_emit, self._share_peer_ip,
                             clipboard_fn=self._share_clipboard_request,
                             pin_fn=self._share_pin_request)
            m.start()
            self._share = m
            self._share_status(f"运行中 · 端口 {m.port}", "#188038")
        except Exception as exc:
            # 端口被占之类启动失败，不能把 enabled=true 留在本机配置里，
            # 否则每次开机都重试同一个错误、界面一直显示启动失败。
            self._sh_enabled.set(False)
            scfg.enabled = False
            save_share_config(self.cfg, scfg)
            self._share_status(f"启动失败，已自动停用：{exc}", "#c5221f")

    def _share_stop(self):
        m, self._share = self._share, None
        if m is not None:
            try:
                m.stop()
            except Exception:
                pass

    # ---------- 截图（F1 截取鼠标所在屏 + 标注 + 钉屏） ----------

    def _build_snap_tab(self, nb):
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="截图", **_tab_kw(self, "snap"))

        self._snap_enabled = tk.BooleanVar(value=True)
        top = ttk.Frame(f)
        top.pack(fill="x")
        ttk.Checkbutton(top, text="启用截图（F1）", variable=self._snap_enabled,
                        command=self._snap_apply).pack(side="left")
        self._snap_status = ttk.Label(top, text="", style="Muted.TLabel")
        self._snap_status.pack(side="right")

        ui_button(f, "立即截图　F1", self._manual_capture,
                  primary=True).pack(anchor="w", pady=(10, 0))

        o1, i1 = ui_card(f, "快捷键", pad=10)
        o1.pack(fill="x", pady=(10, 0))
        for k, v in (("F1", "截取鼠标所在屏 / 再按一次重新框选"),
                     ("Esc", "放弃本次截图"),
                     ("Ctrl+Z", "撤销上一笔"),
                     ("Ctrl+Y", "重做"),
                     ("Ctrl / Alt + 拖拽", "标注模式下临时移动选区")):
            r = ttk.Frame(i1)
            r.pack(fill="x", pady=2)
            ttk.Label(r, text=k, font=("Consolas", 10), foreground=UI_ACCENT,
                      width=20).pack(side="left")
            ttk.Label(r, text=v, style="Sub.TLabel").pack(side="left")

        o2, i2 = ui_card(f, "工具栏图例", pad=10)
        o2.pack(fill="x", pady=(10, 0))
        for _line in ("移动 · 箭头 · 矩形 · 文字 · 画笔（悬停图标查看说明）",
                      "复制 / 保存（绿） · 钉本机 / 钉对面（橙） · 撤销 · 关闭"):
            ttk.Label(i2, text=_line, style="Sub.TLabel").pack(anchor="w", pady=2)

        # 运行时状态（截不到图时显示原因，便于排查）
        self._snap_msg = ttk.Label(f, text="", foreground=UI_ERR)
        self._snap_msg.pack(anchor="w", pady=(8, 0))

    def _snap_msg_set(self, text):
        try:
            # 「鼠标在对端 / 由对端截图」是正常状态，不该用报错红；只有真出错才标红。
            bad = any(k in (text or "") for k in ("失败", "错误", "异常", "未加载"))
            self._snap_msg.config(text=text or "",
                                  foreground=UI_ERR if bad else UI_OK)
        except Exception:
            pass

    def _snap_note(self):
        try:
            en = self._snap_enabled.get()
            self._snap_status.config(text="已启用" if en else "已停用",
                                    foreground=UI_OK if en else UI_TEXT2)
        except Exception:
            pass

    def _snap_apply(self):
        en = bool(self._snap_enabled.get())
        if self._snap is not None:
            try:
                self._snap.set_enabled(en)      # 内部会把 enabled 落盘到 gui.json
            except Exception as exc:
                get_logger().warning("截图开关失败：%r", exc)
        self._snap_note()

    def _share_pin_request(self, payload, meta):
        """接收线程回调：把钉屏图片投递到 Tk 主线程显示。"""
        try:
            self.root.after(0, lambda: self._share_do_pin(payload, meta))
        except Exception:
            pass

    def _share_do_pin(self, payload, meta):
        data = payload.get("data")
        if not data:
            return
        # 发送端把「钉屏位置」与「源 DPI」编码在文件名里（pin@x_y.png 或
        # pin@x_y@dpi.png），对端据此钉在选区附近并按 DPI 比缩放，抵消两台
        # 机器分辨率 / 缩放不同导致的放大缩小。旧格式（无 DPI）也能兼容。
        origin = None
        src_dpi = 0
        name = str((meta or {}).get("name") or "")
        if self._snap is not None:
            try:
                ox, oy, src_dpi = self._snap.parse_pin_name(name)
                if ox is not None and oy is not None:
                    origin = (ox, oy)
            except Exception:
                origin, src_dpi = None, 0
        if self._snap is not None:
            self._snap.show_pin_bytes(data, peer=True, origin=origin, src_dpi=src_dpi)

    def _share_open_recv(self):
        d = self._sh_recv.get().strip()
        if not os.path.isdir(d):
            messagebox.showerror("文件共享", "接收文件夹还不存在或路径无效")
            return
        try:
            os.startfile(d)
        except Exception as exc:
            self._share_status(f"打开失败：{exc}", "#c5221f")

    def _share_browse(self):
        # 选完目录后让路径立即生效（替代原「保存」按钮）
        self._bk_browse(self._sh_recv)
        self._share_autosave()

    def _share_autosave(self, *a):
        # 替代原「保存」按钮：接收文件夹路径变了就自动保存并重建通道。
        # 仅在值真正变化时才重启，避免失焦/回车时的无意义重建。
        new = self._sh_recv.get().strip()
        if not new or new == getattr(self, "_sh_recv_applied", ""):
            return
        self._sh_recv_applied = new
        self._share_apply()

    def _share_drain(self):
        def stamp():
            # 同一秒里连发几条时，原来的整点时间戳会让记录看起来重复叠在一起
            return datetime.now().strftime("%H:%M:%S.%f")[:-3]

        try:
            while True:
                kind, d = self._share_q.get_nowait()
                tid = d.get("id", "")
                if kind == "start":
                    iid = self._sh_tree.insert("", 0, values=(
                        stamp(),
                        "↑ 发送" if d.get("direction") == "send" else "↓ 接收",
                        d.get("name", ""), ui_bar(0), "● 传输中"),
                        tags=("run",))
                    self._share_row[tid] = iid
                elif kind == "progress":
                    iid = self._share_row.get(tid)
                    if iid:
                        total = max(1, int(d.get("total", 1)))
                        pct = int(d.get("done", 0)) * 100 // total
                        self._sh_tree.set(iid, "progress", ui_bar(pct))
                    # 接收中的进度提示：每跨过 1% 刷新一次（toast 复用同一窗口，
                    # 只是原地改文字，不产生新气泡）。小于 1 MiB 的文件跳过进度，
                    # 直接等完成提示（否则连弹两条很吵）。
                    if d.get("direction") == "recv" and int(d.get("total", 0)) >= 1048576:
                        total = max(1, int(d.get("total", 1)))
                        done = int(d.get("done", 0))
                        pct = done * 100 // total
                        st = self._share_notify.setdefault(tid, {"pct": -1})
                        if pct > st["pct"]:
                            st["pct"] = pct
                            self._tray_notify("MWBpy", f"{d.get('name', '')} {pct}%")
                elif kind == "done":
                    iid = self._share_row.get(tid)
                    if iid:
                        self._sh_tree.set(iid, "progress", ui_bar(100))
                        self._sh_tree.set(iid, "state", "● 已发送")
                        self._sh_tree.item(iid, tags=("ok",))
                elif kind == "received":
                    state = f"已保存 · {human_size(int(d.get('size', 0)))}"
                    iid = self._share_row.get(tid)
                    if iid:
                        self._sh_tree.set(iid, "progress", ui_bar(100))
                        self._sh_tree.set(iid, "state", "● " + state)
                        self._sh_tree.item(iid, tags=("ok",))
                    else:
                        self._share_row[tid] = self._sh_tree.insert("", 0, values=(
                            stamp(), "↓ 接收", d.get("name", ""), ui_bar(100),
                            "● " + state), tags=("ok",))
                    # 完成提示：接收端唯一需要的通知（主窗口多半在托盘里）。
                    # 钉屏图片不发——钉屏浮窗本身就是通知。
                    if d.get("kind") != "pin":
                        self._tray_notify("MWBpy 传送完成", d.get("name", ""))
                elif kind == "clipboard":
                    # 收到文字后写剪贴板的结果（主线程执行），直接标在记录行上，
                    # 免得"显示已保存"却不知道到底能不能 Ctrl+V。
                    iid = self._share_row.get(tid)
                    if iid and self._sh_tree.exists(iid):
                        self._sh_tree.set(iid, "state",
                                          "● " + str(d.get("text", "")))
                        self._sh_tree.item(iid, tags=(
                            "ok" if d.get("ok") else "warn",))
                elif kind == "hotkey":
                    msg = str(d.get("message", ""))
                    ok = bool(d.get("ok"))
                    self._hk_note(msg, "#188038" if ok else "#c5221f")
                    if not ok:
                        get_logger().warning("[传送热键] %s", msg)
                elif kind == "error":
                    get_logger().warning("[文件共享] %s", d.get("message", ""))
                    self._share_status(str(d.get("message", "")), "#c5221f")
        except queue.Empty:
            pass
        rows = self._sh_tree.get_children()
        for old in rows[30:]:
            self._share_row = {k: v for k, v in self._share_row.items() if v != old}
            self._sh_tree.delete(old)
        now = time.time()
        if now - self._share_last_stats < 2.0:
            return
        self._share_last_stats = now
        m = self._share
        if m is None:
            return
        s = m.stats()
        text = (f"{'运行中' if s['enabled'] else '已停用'} · 端口 {s['port']} · "
                f"进行中 {s['active']} · 已完成 {s['done']}")
        if s["last_error"]:
            text += f" · 错误：{str(s['last_error'])[:40]}"
        self._share_status(text, "#c5221f" if s["last_error"] else "#188038")

    # ---------- 本机 IP ----------

    def _refresh_ips(self):
        ips = W.get_local_ips()
        self._ips.config(text="、".join(ips) if ips else "未获取到（请检查网络）")
        self._ips_text = ips

    # ---------- 设备列表 ----------

    def _refresh_peers(self, force=False):
        now = time.time()
        if not force and now - self._last_peers < 3.0:
            return
        self._last_peers = now
        box = self._peer_list
        box.delete(0, "end")
        self._peer_rows = []
        cur_connected = bool(self.core and self.core["link"].connected)
        if cur_connected:
            # 已连接：直接显示当前对端，不再扫描——发现依赖百度网盘同步的
            # status.json（同步延迟可能>15s），扫描会反复把已连接对端判成
            # "未发现"，造成列表反复跳。
            peer = getattr(self.core["link"], "_peer_name", None)
            host = peer or self.cfg.peer_host or "对方"
            ip = self.cfg.peer_host or ""
            box.insert("end", f"● {host}  {ip}")
            self._peer_rows.append({"host": host, "dir": "", "ip": ip,
                                    "role": "", "connected": True, "updated": ""})
            return
        peers = discover_peers(self.cfg)
        if not peers:
            box.insert("end", "（未发现其他在线机器，请确认对方已打开 MWBpy）")
            self._peer_rows.append(None)
            return
        for p in peers:
            box.insert("end", f"○ {p['host']}  {p['ip'] or '未上报IP'}")
            self._peer_rows.append(p)

    def _on_peer_click(self, _evt):
        sel = self._peer_list.curselection()
        if not sel:
            return
        p = self._peer_rows[sel[0]]
        if not p:
            return
        # 已连着这个对方：再点只是选中，不做断开重连，避免"一点就断"
        if p.get("connected") or (
            self.core and self.core["link"].connected
            and (self.cfg.peer_host or "") == (p.get("ip") or "")
        ):
            self._set_status(f"已与 {p.get('host')} 连接", "green")
            return
        if p["ip"]:
            self._peer_entry.delete(0, "end")
            self._peer_entry.insert(0, p["ip"])
            self._connect_peer()
        else:
            self._peer_entry.delete(0, "end")
            self._peer_entry.focus_set()
            self._set_status(f"{p['host']} 未上报IP（对方版本较旧），请手动输入", "red")

    # ---------- 核心（共享引擎）启停 ----------

    def _start_core(self, cfg):
        log = get_logger()
        if _other_instance_alive(cfg.log_dir):
            log.error("已经有一个 MWBpy 在运行，请先关掉那个黑窗口（或按 Ctrl+Alt+Q）再启动界面。")
            self._set_status("已有实例在运行，本次未启动共享。", "red")
            return
        W.enable_dpi_awareness()
        W.raise_timer_resolution()

        engine = Engine(cfg, None)
        engine.set_side_sync_hook(self._on_side_sync)
        hooks = None
        stop = threading.Event()
        try:
            if cfg.hooks:
                # key_observer 只观察、不返回值、不注入；注入键仍被 engine 挡住，
                # 但焦点在哪台就由哪台数连击（见 hooks.observe_key）。
                hooks = HookManager(engine, key_observer=(
                    self._trigger.observe if self._trigger is not None else None))
                if not hooks.start():
                    log.error("钩子安装失败：%s", "; ".join(hooks.errors) or "未知原因")
                    self._set_status("钩子安装失败，共享未启动", "red")
                    return

            def on_state(state, detail):
                try:
                    engine.on_link_state(state, detail)
                except Exception:
                    pass
                log.info("[链路] %s：%s", state, detail)
                if state == "connected":
                    # 记住"上次成功连接的对端"，供开机自启后自动连接
                    try:
                        st = load_gui_state(cfg)
                        st["last_peer_ip"] = cfg.peer_host
                        st["last_role"] = cfg.role
                        save_gui_state(cfg, st)
                    except Exception:
                        pass

            link = Link(cfg, engine.on_message, on_state, on_peer_side=engine.on_peer_side)
            engine.link = link
            link.start()
        except Exception:
            log.error("启动共享失败", exc_info=True)
            if hooks:
                try:
                    hooks.stop()
                except Exception:
                    pass
            return

        def _geometry_loop():
            while not stop.wait(5):
                engine.refresh_geometry()

        threading.Thread(target=_geometry_loop, name="geometry", daemon=True).start()
        self.core = {"engine": engine, "link": link, "hooks": hooks, "stop": stop,
                     "cfg": cfg}
        self._write_status(cfg, engine, link)
        self._set_status("共享已启动", "green")

    def _stop_core(self, reason="退出"):
        core, self.core = self.core, None
        if not core:
            return
        log = get_logger()
        log.info("停止共享：%s", reason)
        engine, link, hooks, stop = core["engine"], core["link"], core["hooks"], core["stop"]
        try:
            stop.set()
        except Exception:
            pass
        try:
            engine._to_local(reason)
        except Exception:
            pass
        try:
            engine.shutdown_workers()
        except Exception:
            pass
        try:
            self._write_status(core["cfg"], engine, link, reason)
        except Exception:
            pass
        if hooks:
            try:
                hooks.stop()
            except Exception:
                pass
        try:
            link.stop()
        except Exception:
            pass

    def _restart(self, new_cfg):
        if self._busy:
            return
        self._busy = True
        try:
            self._stop_core("切换连接方式")
            self.cfg = new_cfg
            self._start_core(new_cfg)
        finally:
            self._busy = False

    # ---------- 动作 ----------

    def _connect_peer(self):
        peer = self._peer_entry.get().strip()
        if not peer:
            self._set_status("请先填写对方IP或点击列表中的机器", "red")
            return
        try:
            socket.gethostbyname(peer)  # 支持 IP 或主机名
        except OSError:
            self._set_status(f"对方地址无法解析：{peer}", "red")
            return
        # 已连着同一个对方：不再断开重连（重连会造成"一点就断"和短暂掉线）
        if self.core and self.core["link"].connected \
                and (self.cfg.peer_host or "") == peer:
            self._set_status(f"已与 {peer} 连接，无需重复连接", "green")
            return
        new = replace(self.cfg, role="connect", peer_host=peer, peer_port=self.cfg.peer_port)
        self._set_status(f"正在连接 {peer}:{self.cfg.peer_port} …", "#0b57d0")
        self._restart(new)

    def _set_side(self, side):
        state = load_gui_state(self.cfg)
        state["peer_side"] = side
        save_gui_state(self.cfg, state)
        # 排列是引擎实时读取的配置值（self.cfg 与运行中 engine 是同一对象），
        # 直接改属性即生效；不需要重启核心，连接保持不断。
        self.cfg.peer_side = side
        self._refresh_arrange()
        self._set_status(f"已设置：{self._peer_label()} 在本机{SIDE_EDGE[side]}侧，"
                         f"鼠标从本机{SIDE_EDGE[side]}边滑到{self._peer_label()}", "#0b57d0")
        # 落槽后实时把新排列通知对端：对端按镜像更新自己的槽位
        core = self.core
        if core and core["link"].connected:
            try:
                core["link"].send_side(side)
            except Exception:
                pass

    def _on_side_sync(self, side):
        """链路线程回调：对端排列已同步，切回 UI 线程再更新显示与持久化。"""
        try:
            self.root.after(0, lambda: self._apply_synced_side(side))
        except Exception:
            pass

    def _apply_synced_side(self, side):
        """握手后按对端排列的镜像更新本机（engine.cfg 已同步，这里补持久化+界面）。"""
        try:
            state = load_gui_state(self.cfg)
            state["peer_side"] = side
            save_gui_state(self.cfg, state)
        except Exception:
            pass
        self._refresh_arrange()
        self._set_status(f"已与{self._peer_label()}同步排列：{self._peer_label()} 在本机{SIDE_EDGE[side]}侧"
                         f"（鼠标从本机{SIDE_EDGE[side]}边滑到{self._peer_label()}）", "#0b57d0")

    def _peer_label(self):
        """对方设备的名称：已连接时用对端机器名，否则用"对方"。"""
        core = self.core
        if core:
            peer = getattr(core["link"], "_peer_name", None)
            if peer:
                return peer
        return "对方"

    def _peer_box_rect(self, cx: int, cy: int):
        """对方框矩形（以中心 cx,cy 展开，宽 PEER_W 高 PEER_H）。"""
        return (cx - PEER_W // 2, cy - PEER_H // 2,
                cx + PEER_W // 2, cy + PEER_H // 2)

    def _draw_arrange(self, peer_xy, active_side):
        """重画排列画布：4 槽位 + 本机框 + 传送指示 + 对方框 + 设备名。

        active_side: 吸附中的目标排列（高亮槽位/对方框，并按目标排列画传送指示）；
        未吸附时按当前排列画传送指示——任何状态都显示绿/灰边。
        """
        c = self._arr_canvas
        c.delete("all")
        side = active_side or self.cfg.peer_side
        px, py = peer_xy
        peer_box = self._peer_box_rect(px, py)
        my_name = _trunc_name(self.cfg.name or "本机")
        peer_label = _trunc_name(self._peer_label())

        # 1) 4 个吸附槽位（紧贴本机框四侧；当前排列的槽实线提示）
        for s, (sx, sy) in SLOTS.items():
            r = self._peer_box_rect(sx, sy)
            hl = (s == side)
            c.create_rectangle(r, outline=("#0b57d0" if hl else COL_SLOT),
                               width=3 if hl else 1,
                               dash=None if hl else (4, 3))

        # 2) 本机框 + 设备名（浅灰细边框，传送指示线叠在上面可见）
        c.create_rectangle(LOCAL_BOX, fill="#cfe3ff", outline="#9aa0a6", width=1)
        c.create_text(LOCAL_CENTER[0], LOCAL_CENTER[1], text=my_name, justify="center",
                      font=_fit_font(my_name), fill="#0b57d0")

        # 3) 传送指示：本机 4 边 + 对方 4 边（相邻边=本机 side 边 / 对方对边）
        opp = {"right": "left", "left": "right", "bottom": "top", "top": "bottom"}[side]
        for e in ("right", "left", "bottom", "top"):
            _draw_zone_edge(c, LOCAL_BOX, e, adjacent=(e == side))
            _draw_zone_edge(c, peer_box, e, adjacent=(e == opp))

        # 4) 对方框 + 设备名（吸附时高亮蓝）
        c.create_rectangle(peer_box, fill="#d1e7ff" if active_side else "#e8e8e8",
                           outline="#0b57d0" if active_side else "#9aa0a6",
                           width=3 if active_side else 1)
        c.create_text(px, py, text=peer_label, justify="center",
                      font=_fit_font(peer_label),
                      fill="#0b57d0" if active_side else "#444444")

    def _refresh_arrange(self):
        """按当前排列重画 Canvas（本机框居中，对方框按相对位置摆放）。"""
        side = self.cfg.peer_side
        self._peer_pos = SLOTS[side]
        self._draw_arrange(self._peer_pos, side)

    def _arr_press(self, evt):
        """按下排列画布：未连接不允许拖动，给即时提示。"""
        if not (self.core and self.core["link"].connected):
            self._set_status("请先连接两台电脑，再拖动调整排列", "#b00020")

    def _drag_peer(self, evt):
        """拖动中：靠近 4 个槽位之一则吸附并实时预览传送区，否则跟随鼠标。"""
        if not (self.core and self.core["link"].connected):
            return  # 未连接：禁止拖动排列
        x, y = evt.x, evt.y
        side = _nearest_slot(x, y)
        sx, sy = SLOTS[side]
        if (x - sx) ** 2 + (y - sy) ** 2 <= SNAP_R ** 2:
            self._peer_pos = (sx, sy)
            self._draw_arrange((sx, sy), side)
            self._set_status(f"将设为：{self._peer_label()} 在本机{SIDE_EDGE[side]}侧"
                             f"（鼠标从本机{SIDE_EDGE[side]}边滑到{self._peer_label()}）", "#0b57d0")
        else:
            self._peer_pos = (x, y)
            self._draw_arrange((x, y), None)
            self._set_status("把“对方”屏幕拖到本机四侧的任一槽位（靠近自动吸附）即可设置排列",
                             "#666666")

    def _drop_peer(self, evt):
        """松手：落在 4 个吸附槽中最近的一个，直接生效（并实时同步对端镜像）。"""
        if not (self.core and self.core["link"].connected):
            return  # 未连接：禁止设置排列
        side = _nearest_slot(evt.x, evt.y)
        self._set_side(side)

    def _ensure_default_autostart(self):
        """首次运行默认开启开机自启（gui.json 无记录才写注册表，之后以用户开关为准）。"""
        try:
            st = load_gui_state(self.cfg)
            if "autostart" not in st:
                st["autostart"] = True
                save_gui_state(self.cfg, st)
                # 管理员模式接管自启时（计划任务存在）不写 Run 项，避免抢启动
                if not admin_task_exists():
                    set_autostart(True)
            self._autostart_var.set(bool(st.get("autostart", get_autostart()))
                                    or admin_task_exists())
        except Exception:
            self._autostart_var.set(get_autostart())

    def _init_tray(self):
        """创建系统托盘图标（点叉后驻留；托盘菜单：显示窗口 / 退出）。"""
        self._tray = None
        if not HAVE_TRAY:
            return
        try:
            menu = pystray.Menu(
                pystray.MenuItem("显示窗口", self._tray_show, default=True),
                pystray.MenuItem("退出", self._tray_quit),
            )
            icon = pystray.Icon("MWBpy", _make_tray_image(),
                                "MWBpy 键鼠共享", menu)
            self._tray = icon

            def _run_icon():
                try:
                    icon.run()
                except Exception as exc:
                    # 托盘线程崩溃（典型：PIL.IcoImagePlugin 缺失 → KeyError:'ICO'）：
                    # 必须降级为“无托盘”，并把窗口重新显示出来，否则在静默启动
                    # （主窗口已 withdraw 到托盘）下程序会变成“看不见也关不掉”。
                    self._tray = None
                    try:
                        get_logger().warning(
                            "系统托盘启动失败，已降级：%r（点窗口✕将直接退出）", exc)
                    except Exception:
                        pass
                    try:
                        self.root.after(0, self._restore_window)
                    except Exception:
                        pass

            threading.Thread(target=_run_icon, daemon=True).start()
            get_logger().info("[托盘] 托盘已初始化：图标线程已启动（HAVE_TRAY=%s）", HAVE_TRAY)
        except Exception:
            self._tray = None

    def _tray_show(self, _icon=None, _item=None):
        try:
            self.root.after(0, self._restore_window)
        except Exception:
            pass

    def _tray_notify(self, title, msg):
        """通知：自绘右下角 toast 浮窗。

        为什么不用托盘气泡（Shell_NotifyIcon NIF_INFO / pystray notify）：
        2026-11-11 本机实测，notify() 返回成功但气泡被 Windows 通知设置
        （专注助手/应用通知权限）吞掉，用户永远看不到——系统级开关代码
        无法绕开。自绘浮窗不依赖通知中心，所见即所得。
        调用方在 Tk 主线程（_share_drain），无需再切线程。
        """
        self._toast(title, msg)

    def _toast(self, title, msg, ms=4000):
        """右下角置顶通知浮窗：浅色圆角卡片（方案 C），复用同一窗口。

        圆角实现（Windows 特性）：给 Toplevel 设 -transparentcolor 色键，
        Canvas 底色用该键色，圆角外的像素即变透明——视觉上是真圆角。
        固定尺寸：正文标签固定 2 行高、宽度=wraplength+内边距，
        文本长短不改变窗口大小（否则"完成"提示比进度长会跳一下）。
        """
        # 字号/边距按屏幕 DPI 等比缩放：物理像素在 200% 高分屏上视觉减半，
        # 不缩放的话笔记本上小到看不清（台式 100% 时 factor=1 不变）。
        f = getattr(self, "_toast_f", None)
        if f is None:
            try:
                f = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
            except Exception:
                f = 1.0
            self._toast_f = f
        key = "#010203"                     # 透明色键（卡片绝不使用该颜色）
        win = getattr(self, "_toast_win", None)
        if win is None or not win.winfo_exists():
            win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.withdraw()
            win.attributes("-topmost", True)
            win.configure(bg=key)
            try:
                win.attributes("-transparentcolor", key)
            except Exception:
                pass                        # 非 Windows/旧系统：方角深色卡片兜底
            cv = tk.Canvas(win, bg=key, highlightthickness=0, bd=0)
            # 浅色卡片（方案 C）：白底 + 蓝标题 + 深灰正文；字号用负数像素
            # （Tk 点数字号会乘 tk scaling，200% 缩放屏上会爆大——见 snap_gui 教训）
            lt = tk.Label(win, text="", fg="#007aff", bg="#ffffff",
                          font=("Microsoft YaHei UI", -max(13, round(13 * f)), "bold"),
                          anchor="w", justify="left", height=1)
            lm = tk.Label(win, text="", fg="#3c4043", bg="#ffffff",
                          font=("Microsoft YaHei UI", -max(12, round(12 * f))),
                          anchor="w", justify="left",
                          wraplength=round(340 * f), height=2)
            self._toast_win = win
            self._toast_cv = cv
            self._toast_lt = lt
            self._toast_lm = lm

        cv = self._toast_cv
        padx = round(16 * f)
        ptop = round(12 * f)
        pbot = round(14 * f)
        gap = round(4 * f)
        bar = max(3, round(4 * f))
        r = max(6, round(12 * f))
        from tkinter import font as tkfont
        ft = tkfont.Font(font=self._toast_lt.cget("font"))
        fm = tkfont.Font(font=self._toast_lm.cget("font"))
        # 宽度随文本自适应：标题/正文较宽者 + 边距，下限防太窄、上限防超宽。
        # 文案精简后固定 340px 太空旷；右下角锚定，宽度变化只动左边缘。
        need = max(ft.measure(title), fm.measure(msg))
        wrap = min(max(need, round(160 * f)), round(340 * f))
        self._toast_lm.configure(wraplength=wrap)
        cw = bar + padx * 2 + wrap
        ch = ptop + ft.metrics("linespace") + gap + 2 * fm.metrics("linespace") + pbot
        cv.configure(width=cw, height=ch)
        cv.delete("all")

        def _arc_pts(cx, cy, a0, a1, rad, steps=8):
            pts = []
            for i in range(steps + 1):
                a = math.radians(a0 + (a1 - a0) * i / steps)
                pts.extend([cx + rad * math.cos(a), cy + rad * math.sin(a)])
            return pts

        # 分层画法：先画蓝色圆角卡片，白色卡片右移 bar 宽盖上去，
        # 露出的左侧月牙即"左侧竖条"，圆角天然对齐（比分段拼点多边形稳）
        def _card_pts(x1):
            pts = [x1 + r, 0]
            pts += [cw - r, 0]
            pts += _arc_pts(cw - r, r, 270, 360, r)          # 右上
            pts += [cw, ch - r]
            pts += _arc_pts(cw - r, ch - r, 0, 90, r)        # 右下
            pts += [x1 + r, ch]
            pts += _arc_pts(x1 + r, ch - r, 90, 180, r)      # 左下
            pts += [x1, r]
            pts += _arc_pts(x1 + r, r, 180, 270, r)          # 左上
            return pts

        cv.create_polygon(_card_pts(0), smooth=True,
                          fill="#007aff", outline="")
        cv.create_polygon(_card_pts(bar), smooth=True, fill="#ffffff",
                          outline="#dadce0", width=1)
        # 文字以窗口内嵌方式放在卡片上（宽固定 → 文本长短不影响卡片大小）
        cv.create_window(bar + padx, ptop, window=self._toast_lt,
                         anchor="nw", width=wrap)
        cv.create_window(bar + padx, ptop + ft.metrics("linespace") + gap,
                         window=self._toast_lm, anchor="nw", width=wrap)
        cv.pack(fill="both", expand=True)
        self._toast_lt.configure(text=title)
        self._toast_lm.configure(text=msg)
        win.update_idletasks()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        # 右下角：横留 20px，竖留 80px 给任务栏（边距同样随 DPI 缩放）
        win.geometry(f"{cw}x{ch}+{max(0, sw - cw - round(20 * f))}"
                     f"+{max(0, sh - ch - round(80 * f))}")
        win.deiconify()
        win.lift()
        old = getattr(self, "_toast_after", None)
        if old:
            try:
                self.root.after_cancel(old)
            except Exception:
                pass
        self._toast_after = self.root.after(
            ms, lambda: (win.winfo_exists() and win.withdraw()))

    def _popup(self, title, text):
        """在 UI 线程弹窗（托盘回调来自 pystray 线程，必须切回主线程）。"""
        try:
            self.root.after(0, lambda: messagebox.showinfo(title, text, parent=self.root))
        except Exception:
            pass

    def _restore_window(self):
        self.root.deiconify()
        # 静默启动/点叉后从托盘恢复：还原用户上次的最大化状态
        if self._want_zoomed:
            try:
                self.root.state("zoomed")
            except Exception:
                pass
        elif getattr(self, "_center_on_first_restore", False):
            # 隐藏状态下首次映射，窗口管理器可能不认 withdraw 期间设的
            # +x+y，首次显示后显式再摆一次正中间。
            try:
                ww, wh = self.root.winfo_width(), self.root.winfo_height()
                vx, vy, vw, vh = W.virtual_screen()
                cx = vx + max(0, (vw - ww) // 2)
                cy = vy + max(0, (vh - wh) // 2)
                self.root.geometry(f"{ww}x{wh}+{cx}+{cy}")
            except Exception:
                pass
            self._center_on_first_restore = False
        self.root.lift()
        self.root.focus_force()

    def _tray_quit(self, _icon=None, _item=None):
        try:
            self.root.after(0, lambda: self._quit("界面退出"))
        except Exception:
            pass

    def _toggle_autostart(self):
        # 管理员模式已接管开机自启（计划任务）：此时 Run 项被有意删掉，
        # 再打开会造成开机时普通版/管理员版抢启动，直接拦截并回弹。
        if self._admin_var.get() and admin_task_exists():
            self._autostart_var.set(False)
            self._set_status("管理员模式已接管开机自启；如需普通自启请先关闭管理员模式", "red")
            return
        ok = set_autostart(self._autostart_var.get())
        try:
            st = load_gui_state(self.cfg)
            st["autostart"] = bool(self._autostart_var.get())
            save_gui_state(self.cfg, st)
        except Exception:
            pass
        if not ok:
            self._autostart_var.set(get_autostart())
            self._set_status("开机自启设置失败（注册表写入被拒绝？）", "red")

    # ---------- 管理员模式 ----------

    def _toggle_admin_mode(self):
        want = self._admin_var.get()
        try:
            st = load_gui_state(self.cfg)
        except Exception:
            st = {}
        if want:
            err = set_admin_task(True)
            if err:
                self._admin_var.set(False)
                self._set_status("管理员模式开启失败：" + err, "red")
                return
            # 计划任务接管了"开机自启"：Run 项删掉避免开机时普通版/管理员版抢启动；
            # 勾选保持"选中+锁定"（自启事实上仍然生效，只是机制换成计划任务）
            st["admin_prev_autostart"] = bool(st.get("autostart", get_autostart()))
            st["admin_mode"] = True
            save_gui_state(self.cfg, st)
            set_autostart(False)
            self._autostart_var.set(True)
            self._autostart_cb.state(["disabled"])
            get_logger().info("管理员模式已开启：计划任务 %s 已注册（登录时以最高权限运行）",
                              ADMIN_TASK_NAME)
            if not W.is_elevated() and getattr(sys, "frozen", False):
                # 当前还是普通权限：询问是否立即提权重启（弹 UAC）
                self._admin_ask_restart()
            else:
                self._toast("管理员模式已开启",
                            "已在管理员权限下运行，开机自启照常生效", ms=5000)
        else:
            err = set_admin_task(False)
            if err:
                self._admin_var.set(True)
                self._set_status("管理员模式关闭失败：" + err, "red")
                return
            st["admin_mode"] = False
            restore = bool(st.pop("admin_prev_autostart", False))
            save_gui_state(self.cfg, st)
            self._autostart_cb.state(["!disabled"])
            if restore:
                set_autostart(True)
                self._autostart_var.set(True)
            else:
                self._autostart_var.set(get_autostart())
            get_logger().info("管理员模式已关闭：计划任务 %s 已删除", ADMIN_TASK_NAME)
            self._toast("管理员模式已关闭",
                        "下次启动恢复普通权限，开机自启已恢复", ms=5000)

    def _admin_ask_restart(self):
        """询问是否立即提权重启。对话框强制前置：静默启动时主窗口在托盘、
        messagebox 可能被压在后面或一闪而过，用户会以为"没有任何提示"。"""
        try:
            self.root.deiconify()
            self.root.attributes("-topmost", True)
            self.root.lift()
            ans = messagebox.askyesno(
                "管理员模式",
                "已开启管理员模式（开机自启仍生效，由计划任务接管）。\n\n"
                "现在就以管理员权限重启 MWBpy 吗？\n"
                "重启后与对端的连接会自动恢复。",
                parent=self.root)
        finally:
            try:
                self.root.attributes("-topmost", False)
            except Exception:
                pass
        if ans:
            self._relaunch_as_admin()
        else:
            self._set_status("管理员模式已开启：下次启动程序时以管理员权限运行", "green")

    def _relaunch_as_admin(self):
        """以管理员身份重启本程序。

        新实例带 --wait-exit <旧PID>，等旧实例退出后再占单实例互斥体；
        旧实例经 UAC 确认后 1.5 秒自毁。任何一步失败当前实例都继续运行。
        """
        pid = os.getpid()
        if getattr(sys, "frozen", False):
            exe = os.path.abspath(sys.executable)
            params = f"--gui --start-hidden --wait-exit {pid}"
        else:
            root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            exe = sys.executable
            params = f'"{os.path.join(root_dir, "run.py")}" --gui --start-hidden --wait-exit {pid}'
        get_logger().info("请求以管理员权限重启：新实例将等待旧 PID %d 退出", pid)
        ok = W.shell_runas(exe, params)
        if not ok:
            self._set_status("未获得管理员权限（UAC 取消？），当前实例继续运行", "red")
            return
        self._set_status("正在以管理员权限重启…", "green")
        self.root.after(1500, lambda: self._quit("管理员模式重启"))

    def _fix_autostart_paths_later(self):
        """启动后自动校准自启路径（exe 被移动到别的文件夹也能照常自启）。

        计划任务/Run 项里存的都是注册那一刻的绝对路径；exe 移动后这些
        指向旧位置，开机自启会找错文件。这里在启动 3 秒后（界面稳定、
        连接恢复之后再做）后台检测并重写；只有真的移动过才会触发，
        普通权限下重注册计划任务会弹一次 UAC。
        """
        def work():
            msgs = []
            try:
                m = fix_admin_task_path()
                if m:
                    msgs.append(m)
            except Exception as exc:
                get_logger().warning("管理员自启路径校准异常：%r", exc)
            try:
                m = fix_run_item_path()
                if m:
                    msgs.append(m)
            except Exception as exc:
                get_logger().warning("普通自启路径校准异常：%r", exc)
            if msgs:
                text = "程序位置已变化，" + "；".join(msgs)
                self.root.after(0, lambda: self._toast("自启已校准", text, ms=6000))

        threading.Thread(target=work, daemon=True).start()

    def _toggle_log(self):
        if self._show_log.get():
            self._log_wrap.pack(fill="both", expand=True)
            self._drain_log()
        else:
            self._log_wrap.pack_forget()

    # ---------- 轮询 / 展示 ----------

    def _set_status(self, text, color=None):
        self._status.config(text=text, foreground=ui_color(color))

    def _sync_empty_states(self):
        """两张记录卡的空状态由 _poll 统一同步，不改任何写入逻辑。"""
        for lb, tree in ((getattr(self, "_sh_empty", None), getattr(self, "_sh_tree", None)),
                         (getattr(self, "_bk_empty", None), getattr(self, "_bk_tree", None))):
            if lb is not None and tree is not None:
                ui_empty_sync(lb, tree)

    def _poll(self):
        if self._closing:
            return
        try:
            self._drain_log()
            self._bk_drain()
            self._share_drain()
            core = self.core
            if core:
                eng, link, cfg = core["engine"], core["link"], core["cfg"]
                if link.connected:
                    peer = getattr(link, "_peer_name", None) or cfg.peer_host or "对方"
                    self._conn.config(text="● 已连接", foreground=UI_OK)
                    self._conn_sub.config(text=f"正在共享键鼠：{peer}")
                else:
                    self._conn.config(text="● 未连接", foreground=UI_ERR)
                    if cfg.role == "connect":
                        self._conn_sub.config(text=f"正在连接 {cfg.peer_host}:{cfg.peer_port} …")
                    else:
                        self._conn_sub.config(text="等待对方连接…")
                now = time.time()
                if now - self._last_status >= 5.0:
                    self._last_status = now
                    self._write_status(cfg, eng, link)
            self._refresh_peers()
            self._sync_empty_states()
        finally:
            if not self._closing:
                self.root.after(300, self._poll)

    def _drain_log(self):
        if not self._show_log.get():
            return
        text = self._log_text
        try:
            while True:
                line = self._log_q.get_nowait()
                text.config(state="normal")
                text.insert("end", line + "\n")
                if int(text.index("end-1c").split(".")[0]) > 300:
                    text.delete("1.0", "150.0")
                text.config(state="disabled")
                text.see("end")
        except queue.Empty:
            pass

    # ---------- 状态文件（与命令行版同格式，含本机IP供对方列表显示） ----------

    def _write_status(self, cfg, engine, link, reason=None):
        try:
            path = os.path.join(cfg.log_dir, "status.json")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            data = {
                "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "pid": os.getpid(),
                "role": cfg.role,
                "name": cfg.name,
                "peer_side": cfg.peer_side,
                "mode": engine.mode,
                "link_connected": link.connected,
                "counters": engine.counters,
                "link_stats": dict(link.stats),
                "edge_debug": engine.edge_debug,
                "screen": list(W.virtual_screen()),
                "ips": W.get_local_ips(),
            }
            if reason:
                data["exited"] = reason
            body = json.dumps(data, ensure_ascii=False, indent=2)
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(body)
            except OSError:
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(body)
                os.replace(tmp, path)
        except Exception:
            pass

    def _on_close(self):
        # 点右上角叉 = 最小化到托盘，共享核心继续运行；
        # 没有托盘能力时（pystray 缺失/失败）降级为真正退出。
        # 无论哪条分支都先落盘窗口几何（统一走 _save_window_geometry）。
        try:
            self._save_window_geometry()
            if self._tray is not None:
                self.root.withdraw()
                return
        finally:
            if self._tray is None:
                self._quit("界面关闭")

    def _quit(self, reason="界面关闭"):
        """真正退出：停共享核心 + 停备份 + 停热键 + 停文件通道 + 停托盘 + 销毁窗口。

        关键改动：UI 线程只做两件“快”的事（标记 closing、立刻卸载全局钩子释放
        鼠标键盘），真正的收尾搬到后台线程，否则 join 钩子线程（最长 2 秒）会
        把界面线程卡住，表现为“关程序卡一下、鼠标很卡”。
        """
        if self._closing:
            return
        # 托盘退出 / 管理员提权重启 / 无托盘降级都经这里，统一补一次落盘
        self._save_window_geometry()
        self._closing = True
        # 立刻停掉全局钩子，释放鼠标/键盘输入，避免退出时输入卡顿
        try:
            if self._trigger is not None:
                self._trigger.stop()
        except Exception:
            pass
        if self.core and self.core.get("hooks"):
            try:
                self.core["hooks"].uninstall_fast()
            except Exception:
                pass
        threading.Thread(target=self._shutdown_bg, args=(reason,),
                        name="mwb-shutdown", daemon=True).start()

    def _shutdown_bg(self, reason):
        log = get_logger()
        try:
            try:
                self._bk_stop()
            except Exception as exc:
                log.warning("停止本地备份失败：%r", exc)
            try:
                self._share_stop()
            except Exception as exc:
                log.warning("停止文件共享失败：%r", exc)
            try:
                if self._snap is not None:
                    self._snap.stop()
            except Exception as exc:
                log.warning("停止截图模块失败：%r", exc)
            try:
                self._stop_core(reason)
            except Exception as exc:
                log.warning("停止共享核心失败：%r", exc)
        except Exception as exc:
            log.warning("关闭过程异常：%r", exc)
        finally:
            # 一切收尾都在后台做完了，回到 UI 线程销毁窗口（销毁必须在 UI 线程）
            try:
                self.root.after(0, self._destroy_root)
            except Exception:
                pass

    def _destroy_root(self):
        try:
            if self._tray is not None:
                try:
                    self._tray.stop()
                except Exception:
                    pass
                self._tray = None
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def _auto_connect_last(self):
        """开机自启后自动连接上次成功连接过的机器。

        上次谁主动连接（last_role=connect）谁就继续主动连，另一端保持等待
        （last_role=listen）——两端记忆互补，开机自启后自动恢复共享，
        不需要用户再点一次连接。对端未开机时由 Link 自动重试。
        """
        try:
            if self._busy or not self.core:
                return
            if self.core["link"].connected:
                return
            st = load_gui_state(self.cfg)
            ip = (st.get("last_peer_ip") or "").strip()
            role = st.get("last_role") or ""
            if role == "connect" and ip:
                self._peer_entry.delete(0, "end")
                self._peer_entry.insert(0, ip)
                self._set_status(f"正在自动连接上次的 {ip} …", "#0b57d0")
                self._connect_peer()
        except Exception:
            pass


def run_gui(cfg: C.Config, start_hidden: bool = False, wait_exit: int = 0) -> int:
    """GUI 入口（由 __main__.py 的 --gui 调用）。

    wait_exit：管理员模式重启时由新实例传入旧实例的 PID——先等旧实例退出
    （最多 8 秒）再占单实例互斥体，否则新旧实例会在互斥体上撞车、新实例被弹退。
    """
    if wait_exit:
        W.wait_pid_exit(wait_exit, timeout=8.0)
    # 致命崩溃把 C 级栈落盘，方便事后定位“程序自己退出”这类问题
    W.enable_fault_log(cfg.log_dir)
    # 单实例闸门：在创建任何窗口之前先占命名互斥体。
    # 已有实例时，把那个窗口唤到前台，本实例直接退出，不允许开第二个。
    if not W.acquire_single_instance("Local\\MWBpy-SingleInstance"):
        W.bring_window_to_front("MWBpy 键鼠共享")
        return 0
    try:
        # 先声明 DPI 感知再建窗口：高分屏下 Tk 才能按真实 DPI 渲染（否则控件很小）
        W.enable_dpi_awareness()
        W.hide_console()
        root = tk.Tk()
        # 必须在 iconbitmap 之前立刻 withdraw：实测 iconbitmap() 会强制创建并
        # 映射主窗口 HWND（Tk 默认 216x239、标题还是 "tk"、IsWindowVisible=1），
        # 若等 UI 建完再隐藏，启动会先弹出一个空白小窗，直到 _build_ui /
        # _fit_window 才长成 1200x820；静默启动则会"闪一下才缩进托盘"。
        # 不管哪种启动方式都先隐藏，布局完成后再一次性 deiconify。
        root.withdraw()
        _init_ui_style()
        ico = ""
        try:
            ico = icon_path()
            if ico:
                root.iconbitmap(ico)
        except Exception:
            pass
        # Tk 回调异常默认只写 stderr（打包后是隐藏控制台、彻底不可见），
        # 曾经因此把"管理员模式开启成功但提示代码崩了"埋成无反馈之谜。
        # 这里挂钩到日志文件：任何界面回调异常都会留下痕迹。
        def _tk_exc_hook(exc_type, exc, tb):
            get_logger().error("界面回调异常：%s: %s", exc_type.__name__, exc,
                               exc_info=(exc_type, exc, tb))
        root.report_callback_exception = _tk_exc_hook
        dpi = _current_dpi()
        if dpi != 96:
            root.tk.call("tk", "scaling", dpi / 72.0)
        # 窗口几何：gui.json 记录保存时的 DPI，读取时按当前机器 DPI 等比还原，
        # 两台 100%/200% 屏看到的是同样的物理观感；旧记录按本机物理像素原样用。
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        geom = resolve_window_geometry(load_gui_state(cfg), dpi, sw, sh)
        root.geometry(f"{geom['w']}x{geom['h']}")
        k = dpi / 96.0
        root.minsize(max(480, min(round(MIN_GEOM_W * k), sw - 40)),
                     max(360, min(round(MIN_GEOM_H * k), sh - 40)))
        # 窗口撑到内容需求并定位：在 App 构建完 UI 后执行（_fit_window），
        # 此时才能测得真实内容尺寸，避免画布被 pack 裁切。
        # withdraw 期间 update_idletasks 仍能正常算出内容尺寸，窗口不会被映射。
        App(root, cfg, start_hidden=start_hidden, geom=geom)
        if not start_hidden:
            # 布局已完成，此时显示即为最终尺寸，不会出现 216x239 空白小窗。
            # deiconify 后再设一次图标，确保窗口映射后标题栏图标生效。
            try:
                if ico:
                    root.iconbitmap(ico)
            except Exception:
                pass
            root.deiconify()
            if geom["zoomed"]:
                try:
                    root.state("zoomed")
                except Exception:
                    pass
        try:
            root.mainloop()
        except Exception:
            # 主事件循环异常（Tk 偶尔没兜住的回调异常）会让进程“凭空消失”，
            # 而隐藏的控制台看不到原因。把栈落盘到 crash.log，便于定位
            # “用着用着程序自己退了”这类问题。
            _log_crash("GUI 主事件循环异常，程序退出")
            return 1
        return 0
    except Exception:
        get_logger().error("GUI 启动失败", exc_info=True)
        _log_crash("GUI 启动失败")
        return 1


def _log_crash(msg):
    """把致命异常栈追到程序目录下的 logs/crash.log（控制台隐藏时也能事后查）。"""
    try:
        import traceback as _tb
        from datetime import datetime as _dt
        if getattr(sys, "frozen", False):
            base = os.path.dirname(os.path.abspath(sys.executable))
        else:
            base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(base, "logs", "crash.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n=== %s ===\n%s\n%s\n" % (
                _dt.now().strftime("%Y-%m-%d %H:%M:%S"), msg,
                _tb.format_exc()))
    except Exception:
        pass
