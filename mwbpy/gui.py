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
6. 点右上角叉 = 最小化到系统托盘（核心继续共享），托盘菜单可恢复窗口/退出；
7. 记住上次成功连接的对端，开机自启后自动连接（与对端角色互补，自动恢复共享）。

与命令行版共用 mwbpy.engine / link / hooks；窗口关闭即停掉共享，
不会把鼠标锁住。
"""

import json
import os
import queue
import socket
import sys
import threading
import time
import winreg
from dataclasses import replace
from datetime import datetime
from logging import Handler, Formatter, LogRecord

# tkinter 在 PyInstaller 里需要显式导入以便触发打包 hook
import tkinter as tk
from tkinter import ttk

from . import config as C
from . import win32 as W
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
    """托盘图标：蓝底圆角 + 白色 M 字母（PIL 绘制，无外部图片资源）。"""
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
    try:
        os.makedirs(cfg.log_dir, exist_ok=True)
        body = json.dumps(data, ensure_ascii=False, indent=2)
        with open(gui_state_path(cfg), "w", encoding="utf-8") as f:
            f.write(body)
    except Exception:
        pass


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
    def __init__(self, root: tk.Tk, cfg: C.Config, start_hidden: bool = False):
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

        root.title("MWBpy 键鼠共享")
        self._build_ui()
        self._fit_window()
        self._refresh_ips()
        self._refresh_peers(force=True)
        self._refresh_arrange()

        setup(cfg.log_level, cfg.log_dir)
        log = get_logger()
        log.addHandler(GuiLogHandler(self._log_q))
        log.info("界面已启动，角色=%s 本方=%s", cfg.role, cfg.name)

        self._autostart_var.set(get_autostart())
        self._start_core(cfg)
        # 开机自启默认开启：仅首次运行（gui.json 无记录）自动写入注册表并记住，
        # 之后以用户手动开关为准（勾选状态存本机 gui.json，不随 config.json 同步）。
        self._ensure_default_autostart()
        # 点叉=最小化到托盘；托盘菜单可恢复窗口或真正退出
        self._init_tray()
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        # 开机自启后自动恢复上次连接：延迟到核心起来后执行（800ms）
        self.root.after(800, self._auto_connect_last)
        self.root.after(300, self._poll)
        # 开机自启的静默启动：主窗口不弹出，只驻留系统托盘，共享照常运行。
        # 在进入主循环前隐藏，窗口不会被映射，因此不会闪现。
        # 托盘不可用时降级为正常显示，避免用户无法找回窗口。
        if start_hidden and self._tray is not None:
            self.root.withdraw()
            get_logger().info("静默启动：主窗口已隐藏到托盘，共享继续运行")

    # ---------- 界面（紧凑版） ----------

    def _fit_window(self):
        """UI 构建完成后：窗口不小于内容需求（画布放大后不被 pack 裁切）、
        不超出屏幕，并居中显示。

        DPI 感知后 tk 的 winfo/geometry 均以逻辑像素计，屏幕尺寸也要用
        winfo_screenwidth/height（逻辑屏），不能拿物理虚拟屏做 clamp。
        """
        try:
            self.root.update_idletasks()
            reqw, reqh = self.root.winfo_reqwidth(), self.root.winfo_reqheight()
            ww, wh = self.root.winfo_width(), self.root.winfo_height()
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            ww = max(ww, min(reqw, sw))
            wh = max(wh, min(reqh, sh))
            ww = min(ww, sw)
            wh = min(wh, sh)
            self.root.geometry(f"{ww}x{wh}")
            self.root.update_idletasks()
            ww, wh = self.root.winfo_width(), self.root.winfo_height()
            cx = max((sw - ww) // 2, 0)
            cy = max((sh - wh) // 2, 0)
            self.root.geometry(f"{ww}x{wh}+{cx}+{cy}")
        except Exception as exc:
            get_logger().error("窗口适配失败：%r", exc)

    def _build_ui(self):
        f = ttk.Frame(self.root, padding=12)
        f.pack(fill="both", expand=True)

        # 顶栏：标题 + 开机自启
        top = ttk.Frame(f)
        top.pack(fill="x")
        ttk.Label(top, text="MWBpy 键鼠共享", font=("Microsoft YaHei UI", 15, "bold")).pack(side="left")
        self._autostart_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="开机自启", variable=self._autostart_var,
                        command=self._toggle_autostart).pack(side="right")

        # 连接状态（醒目大字，绿=已连接 / 红=未连接）
        self._conn = ttk.Label(f, text="未连接", font=("Microsoft YaHei UI", 18, "bold"),
                               foreground="#c5221f")
        self._conn.pack(anchor="w", pady=(6, 0))
        self._conn_sub = ttk.Label(f, text="…", font=("Microsoft YaHei UI", 10), foreground="#666666")
        self._conn_sub.pack(anchor="w")

        # 本机信息
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(8, 4))
        ttk.Label(row, text="本机IP:").pack(side="left")
        self._ips = ttk.Label(row, text="…", font=("Consolas", 11), foreground="#0b57d0")
        self._ips.pack(side="left", padx=(4, 6))
        ttk.Button(row, text="刷新", width=7, command=self._refresh_ips).pack(side="right")

        # 可连接的对方（单行紧凑框：设备名 + IP）
        g2 = ttk.LabelFrame(f, text="可连接的对方（点击即连接）", padding=6)
        g2.pack(fill="x", pady=(4, 6))
        self._peer_list = tk.Listbox(g2, height=1, font=("Consolas", 11),
                                     activestyle="none", selectbackground="#cfe3ff")
        self._peer_list.pack(fill="x")
        self._peer_list.bind("<ButtonRelease-1>", self._on_peer_click)

        # 手动连接（仅一个"连接"按钮；不需要"等待对方连接"——GUI 默认即在等待）
        row2 = ttk.Frame(f)
        row2.pack(fill="x", pady=(2, 6))
        ttk.Label(row2, text="对方IP:").pack(side="left")
        self._peer_entry = ttk.Entry(row2, font=("Consolas", 11), width=14)
        self._peer_entry.pack(side="left", fill="x", expand=True, padx=(4, 6))
        ttk.Button(row2, text="连接", width=6, command=self._connect_peer).pack(side="left")

        # 排列：用一个代表屏幕的框，拖动"对方"到本机旁边确认相对位置
        g4 = ttk.LabelFrame(f, text="两台电脑排列（拖动“对方”屏幕到本机旁）", padding=8)
        g4.pack(fill="x", pady=(0, 6))
        self._arr_canvas = tk.Canvas(g4, width=ARR_W, height=ARR_H, background="#ffffff",
                                     highlightthickness=1, highlightbackground="#d0d0d0")
        self._arr_canvas.pack()
        self._arr_canvas.bind("<Button-1>", self._arr_press)
        self._arr_canvas.bind("<B1-Motion>", self._drag_peer)
        self._arr_canvas.bind("<ButtonRelease-1>", self._drop_peer)

        # 操作提示（连接中/设置成功等；连接状态看上面的大字）
        self._status = ttk.Label(f, text="", font=("Microsoft YaHei UI", 10))
        self._status.pack(anchor="w", pady=(0, 0))

        # 日志（默认折叠）
        self._show_log = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="显示日志", variable=self._show_log,
                        command=self._toggle_log).pack(anchor="w", pady=(4, 0))
        self._log_wrap = ttk.Frame(f)
        self._log_text = tk.Text(self._log_wrap, height=8, font=("Consolas", 9), wrap="none",
                                 state="disabled", background="#f7f7f7")
        lsb = ttk.Scrollbar(self._log_wrap, command=self._log_text.yview)
        self._log_text.configure(yscrollcommand=lsb.set)
        self._log_text.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")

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
                hooks = HookManager(engine)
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
                set_autostart(True)
            self._autostart_var.set(bool(st.get("autostart", get_autostart())))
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
            threading.Thread(target=icon.run, daemon=True).start()
        except Exception:
            self._tray = None

    def _tray_show(self, _icon=None, _item=None):
        try:
            self.root.after(0, self._restore_window)
        except Exception:
            pass

    def _restore_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _tray_quit(self, _icon=None, _item=None):
        try:
            self.root.after(0, lambda: self._quit("界面退出"))
        except Exception:
            pass

    def _toggle_autostart(self):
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

    def _toggle_log(self):
        if self._show_log.get():
            self._log_wrap.pack(fill="both", expand=True)
            self._drain_log()
        else:
            self._log_wrap.pack_forget()

    # ---------- 轮询 / 展示 ----------

    def _set_status(self, text, color=None):
        self._status.config(text=text, foreground=color or "#222222")

    def _poll(self):
        try:
            self._drain_log()
            core = self.core
            if core:
                eng, link, cfg = core["engine"], core["link"], core["cfg"]
                if link.connected:
                    peer = getattr(link, "_peer_name", None) or cfg.peer_host or "对方"
                    self._conn.config(text="已连接", foreground="#188038")
                    self._conn_sub.config(text=f"正在共享键鼠：{peer}")
                else:
                    self._conn.config(text="未连接", foreground="#c5221f")
                    if cfg.role == "connect":
                        self._conn_sub.config(text=f"正在连接 {cfg.peer_host}:{cfg.peer_port} …")
                    else:
                        self._conn_sub.config(text="等待对方连接…")
                now = time.time()
                if now - self._last_status >= 5.0:
                    self._last_status = now
                    self._write_status(cfg, eng, link)
            self._refresh_peers()
        finally:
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
        try:
            try:
                state = load_gui_state(self.cfg)
                state["window_w"] = self.root.winfo_width()
                state["window_h"] = self.root.winfo_height()
                save_gui_state(self.cfg, state)
            except Exception:
                pass
            if self._tray is not None:
                self.root.withdraw()
                return
        finally:
            if self._tray is None:
                self._quit("界面关闭")

    def _quit(self, reason="界面关闭"):
        """真正退出：停共享核心 + 停托盘 + 销毁窗口。"""
        try:
            self._stop_core(reason)
        except Exception:
            pass
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass
            self._tray = None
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


def run_gui(cfg: C.Config, start_hidden: bool = False) -> int:
    """GUI 入口（由 __main__.py 的 --gui 调用）。"""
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
        dpi = W.get_system_dpi()
        if dpi and dpi != 96:
            root.tk.call("tk", "scaling", dpi / 72.0)
        # 默认正常大小；若用户手动调过窗口并保存过，用保存的尺寸
        state = load_gui_state(cfg)
        w, h = state.get("window_w"), state.get("window_h")
        try:
            w, h = int(w), int(h)
        except (TypeError, ValueError):
            w, h = 1200, 820
        root.geometry(f"{max(w, 900)}x{max(h, 680)}")
        root.minsize(900, 680)
        # 窗口撑到内容需求并居中：在 App 构建完 UI 后执行（_fit_window），
        # 此时才能测得真实内容尺寸，避免画布被 pack 裁切。
        App(root, cfg, start_hidden=start_hidden)
        root.mainloop()
        return 0
    except Exception:
        get_logger().error("GUI 启动失败", exc_info=True)
        return 1
