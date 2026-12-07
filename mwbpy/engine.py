"""控制权状态机：本机 → 对端 → 本机。

三种状态：
  local       光标由本机控制，钩子只做"是否撞边"的判断
  remote_out  本机把控制权推出去了：吞掉本机鼠标键盘，改成发给对端
  remote_in   对端把控制权推进来了：本机负责注入对端的输入

关键实现选择：remote_out 时**吞掉**本机鼠标事件（不再放行给系统），因此光标物理上
停在离开屏幕的那一像素；此后每个事件的坐标 = 锚点 + 本次原始位移，所以位移直接用
"当前坐标 - 锚点"计算，不需要再维护上一帧位置。
"""

import queue
import threading
import time
from collections import deque

from . import protocol as P
from . import win32 as W
from .logbook import get_logger

log = get_logger()

PANIC_VK = 0x51  # Q
VK_CTRL, VK_ALT = 0x11, 0x12

OPPOSITE = {"left": "right", "right": "left", "top": "bottom", "bottom": "top"}

MAX_DELTA = 2000  # 单次事件位移上限，防异常跳变

# 撞边判定：Windows 到屏幕边缘会把光标夹住，之后不再产生带位移的事件，
# 所以不能要求"刚好到达最后一像素"，改成留 4 像素宽的边缘带。
EDGE_BAND = 4
# 光标必须先离边缘超过这个距离，下一次撞边才算数（避免停在边缘反复触发）
ARM_DIST = 60
# 交还控制权后的冷却时间，防止同一次抖动立刻又跨回去（乒乓）
COOLDOWN = 0.4
# 被控制方判定"推出去"需要越过边缘多少像素（太小会被 1~2 像素抖动弹回来）
EXIT_MARGIN = 14
# 位移合批的"即时发送阈值"：攒够这么多像素立刻发，不等合批周期。
# 快速移动时如果不即时发，位移要等一个批周期（4~16ms）才出去，可感延迟高。
FLUSH_AT = 24

# 光标线程队列里的特殊任务：确认/恢复系统光标可见（不是坐标）
_WAKE_CURSOR = object()


class Engine:
    def __init__(self, cfg, link):
        self.cfg = cfg
        self.link = link        
        self._scale_logged = False   # 接收端缩放系数只打印一次，便于确认 config 是否生效
        self._scale_last_val = None  # 上次打印过的缩放系数（同值不重复打印）
        self.mode = "local"
        self._anchor = None          # remote_out 时钉住的点
        self._src_dpi = 0.0          # remote_out 时「光标当前所在屏」DPI，随 move 发给对端
        self._vpos = None            # remote_in 时的虚拟光标位置
        self._last_pt = None         # local 时上一帧坐标
        self._entry = None           # remote_in 时从哪条边进入
        self._entry_along = 0.5      # remote_in 进入时的沿边相对位置（自动交还用）
        # 本机抢回控制权（安全网）：remote_in 下本机鼠标一动就抢回，
        # 空闲 grab_idle 秒后自动交还对端。_borrow 存在期间 = 本机临时持有控制权。
        self._grab_prev = None
        self._grab_dist = 0.0      # 慢速移动累计位移，达到 grab_at 即抢回
        self._borrow = None          # {"entry":..., "along":..., "until":...}
        self._await_resume = False   # 已请求对端重新接管，等它的 CROSS
        self._resume_cancelled = False  # 等 CROSS 期间本机用户又动了：取消本次交还
        self._vscreen = None
        self._vscreen_ts = 0.0
        self._ctrl = False
        self._alt = False
        self._armed = False          # 是否允许下一次撞边（离开边缘后才允许）
        self._cooldown_until = 0.0   # 交还控制权后的短暂冷却
        self._edge_log_ts = 0.0      # 边缘诊断日志的节流时间戳
        self.edge_debug = None       # 最近一次"贴近边缘"的观测，供 status.json 导出
        self._lock = threading.RLock()
        self.counters = {"cross_out": 0, "cross_in": 0, "moves_out": 0, "moves_in": 0,
                         "keys_out": 0, "keys_in": 0, "returns": 0, "lost": 0, "grabs": 0}
        self._on_return_hook = None
        self._on_side_sync_hook = None  # GUI 注册：排列与对端对齐后回调（链路线程）
        # 几何信息在这里取一次，之后只由后台线程刷新。
        # 绝不能在钩子回调里枚举显示器：那是在系统输入锁内调用，
        # 一旦显示驱动那边有锁，整个进程会卡死在回调里，连结束都结束不掉。
        try:
            self._vscreen = W.virtual_screen()
        except Exception:
            self._vscreen = (0, 0, 1920, 1080)
        self._vscreen_ts = time.time()
        # 光标移动也放到后台线程：钩子回调里调 SetCursorPos 有卡死风险。
        # 队列 8 格 = 4ms 合批下 32ms 容错（2026-11-12 17:21 用户定案）：
        # 曾试过 64（256ms 容错），但 GUI 主线程偶发停顿时光标把积压逐帧
        # "追"完，体感是落后手一截的拖拽感；8 格时满了直接丢最旧跳最新，
        # 宁可一次小跳动也不要持续落后。
        self._cursor_q = queue.Queue(maxsize=8)
        self._shutdown = threading.Event()
        threading.Thread(target=self._cursor_worker, name="cursor", daemon=True).start()
        # 最近一批由本程序主动设置的光标位置（整数坐标）。
        # SetCursorPos 不携带"注入"标记，它触发的移动会被自己的钩子收到，
        # 靠这批位置把"自己移动的"和"本机用户真实移动的"区分开，避免误触发抢回。
        # 保留最近若干个：高帧率下后台线程连续执行多帧时，钩子线程即使稍滞后，
        # 中间帧的位置仍在集合里，不会漏匹配。
        self._recent_set_pos = deque(maxlen=16)
        self._last_set_ts = 0.0
        # 光标可见性守护：开机/锁屏后系统可能把光标留在"不绘制"状态
        self._last_wake_ts = 0.0
        self._vis_check_ts = 0.0
        self._connected_ts = 0.0
        self._link_was_down = False   # 上一次链路状态是否为「非 connected」：
                                      # 用于重连后兜底——跨断链不可能还保持控制权，
                                      # 必须回到 local，否则主控会卡在 remote_out（鼠标动不了）。
        self._was_locked = False      # 锁屏看门狗：上一次检测到的锁屏状态
        self._wake_reason = ""
        self._wake_warn_ts = 0.0
        self._wake_fails = 0          # 连续唤醒失败次数，用于指数退避
        self._wake_next_ts = 0.0      # 守护检测下次允许重试的时刻
        # 鼠标位移合批：每个移动事件单独加密封包，高频鼠标会把链路压垮
        # （队列堆积、心跳超时 → 表现为"用着用着就断"）。这里攒 4 毫秒发一次。
        # （2026-11-12 从 2ms 回滚到 4ms：500 包/秒把接收端光标队列的容错压到
        #   16ms，GUI 主线程稍有停顿就丢帧——跨屏光标"卡卡的"；4ms 时 32ms
        #   容错从不触发。跨屏画框跟手的大头是 snap_gui 绘制缓存，不靠这个。）
        # 快速移动（超过 FLUSH_AT 像素）则即时发送不等批周期。
        self._pending = [0, 0]
        threading.Thread(target=self._out_worker, name="mwb-out", daemon=True).start()
        try:
            W.start_raw_input()
        except Exception:
            pass

    def _send_ctl(self, msg):
        """按键 / 点击 / 滚轮 / 跨屏指令走快车道，绝不排在几千个位移后面。"""
        try:
            return self.link.send_prio(msg)
        except AttributeError:
            return self.link.send(msg)

    def _flush_pending(self):
        """把攒下的位移立刻发出去（点击/滚轮/按键之前必须先刷，否则点错位置）。"""
        with self._lock:
            dx, dy = self._pending
            self._pending[0] = self._pending[1] = 0
        if (dx or dy) and self.link.connected:
            try:
                src = int(self._src_dpi) if self._src_dpi else 0
                self.link.send(P.encode_move(dx, dy, src))
                self.counters["moves_out"] += 1
            except Exception:
                pass

    def _out_worker(self):
        while not self._shutdown.is_set():
            # 前提是 raise_timer_resolution() 已把定时器分辨率提到 1ms，
            # 否则 0.004 会被取整成 ~15.6ms，光标变成 ~64Hz 一跳。
            time.sleep(0.004)
            # 可见性守护（1 秒一次）：开机/锁屏后系统可能把光标留在
            # hidden / suppressed 状态，而 remote_in 全程只用 SetCursorPos，
            # 不产生输入事件，永远等不到系统重画。这里兜底，不依赖会话通知。
            now = time.time()
            if now - self._vis_check_ts >= 1.0:
                self._vis_check_ts = now
                # 锁屏看门狗：WTS 通知在桌面切换时不可靠，这里用 OpenInputDesktop
                # 兜底。状态变化时主动触发锁屏/解锁回调，确保状态机与光标不被"卡死"
                # （这正是"解锁后主控鼠标动不了、必须去被控端挪鼠标才恢复"的根因）。
                try:
                    locked = W.is_session_locked()
                    if locked != self._was_locked:
                        self._was_locked = locked
                        if locked:
                            self.on_session_lock()
                        else:
                            self.on_session_unlock()
                except Exception:
                    pass
                link = self.link
                # 连接建立后的 20 秒内（开机自启窗口）或正被对端控制时才管，
                # 平时不去打扰用户主动隐藏光标（全屏视频、看片等）。
                if link is not None and link.connected and (
                        self.mode == "remote_in" or now - self._connected_ts < 20.0):
                    try:
                        visible, _ = W.cursor_state()
                        # 有些会话根本没有鼠标设备，或用户主动隐藏了光标。
                        # 一直每 3 秒注入一次真实移动会不停打扰前台程序，
                        # 连续失败后按 2/4/8/16/30 秒退避。
                        if visible is False and now >= self._wake_next_ts:
                            self.wake_cursor_async("守护检测：系统光标未绘制")
                    except Exception:
                        pass
            # 抢回后本机鼠标空闲超时 → 自动把控制权交还对端
            b = self._borrow
            if b is not None and time.time() >= b["until"]:
                try:
                    self._auto_return()
                except Exception as exc:
                    # 单轮异常绝不能让 out_worker 线程死掉（否则 remote_out 静默失效）；
                    # 仅记日志，下一轮继续。
                    log.warning("自动交还控制权异常（已跳过）：%r", exc)
            if self.mode == "local":
                # local 模式丢弃累积的微动：本机用户移动由钩子线程按光标位置差
                # 处理跨屏，Raw Input 增量在此清空，避免进入 remote_out 时把历史
                # 累积当成一次巨大位移发出去（旧版就存在这个隐患）。
                W.take_raw_delta()
            elif self.mode != "remote_out":
                # remote_in / 未连接：清掉累积的微动，防止下次进入 remote_out 时
                # 把历史累积当成一次巨大位移发出去（旧版就存在这个隐患）。
                W.take_raw_delta()
                with self._lock:
                    self._pending[0] = self._pending[1] = 0
                continue
            dx, dy = W.take_raw_delta()   # ★ Raw Input 物理增量：边缘夹持时位置不变，但物理增量持续可得
            if dx or dy:
                # 严谨版：取「光标当前所在显示器」的 DPI 作为源屏 DPI，随位移发给对端。
                # 扩展屏 / 投影仪 DPI 与主屏不同也能精确换算（不再用握手时的主屏静态 DPI）。
                try:
                    cx, cy = W.get_cursor_pos()
                    self._src_dpi = W.dpi_for_point(cx, cy) or 0.0
                except Exception:
                    pass
                with self._lock:
                    self._pending[0] += dx
                    self._pending[1] += dy
            self._flush_pending()
    def _cursor_worker(self):
        while True:
            item = self._cursor_q.get()
            if item is None:
                return
            if item is _WAKE_CURSOR:
                try:
                    self._do_wake_cursor()
                except Exception:
                    pass
                continue
            try:
                #W.set_cursor_pos(*item)
                # 先登记再设置：SetCursorPos 触发的事件可能抢在"登记"之前到达钩子，
                # 导致坐标匹配失败、被误判成用户真实移动而触发抢回（鼠标漂移/反向的根因）       
                # 记录实际设置到的位置：该位置随后触发的钩子事件据此被识别为"程序移动"
                self._recent_set_pos.append((int(item[0]), int(item[1])))
                self._last_set_ts = time.time()   # 记录本次注入时刻（修改2：时间围栏）
                W.set_cursor_pos(*item)
                px, py = W.get_cursor_pos()       # 读回实际落点（可能被屏幕边缘夹住）
                if (int(px), int(py)) != (int(item[0]), int(item[1])):
                    self._recent_set_pos.append((int(px), int(py)))   # 把实际落点也登记上
            except Exception:
                pass

    def _move_cursor_async(self, x, y):
        try:
            if self._cursor_q.full():
                try:
                    self._cursor_q.get_nowait()
                except queue.Empty:
                    pass
            self._cursor_q.put_nowait((int(x), int(y)))
        except Exception:
            pass

    def shutdown_workers(self):
        """退出时显式停止后台光标/位移线程（虽是 daemon，显式停更干净，
        避免退出过程中仍回写光标、造成输入抖动）。"""
        try:
            self._shutdown.set()
        except Exception:
            pass
        try:
            self._cursor_q.put_nowait(None)
        except Exception:
            pass

    def wake_cursor_async(self, reason="", force=False):
        """把"确认/恢复系统光标可见"排进光标线程（3 秒节流）。

        开机自启、锁屏解锁、链路刚连上、对端刚接管时各调一次；
        已经可见时完全不动光标，不会给用户造成可见的抖动。
        """
        now = time.time()
        if not force and now - self._last_wake_ts < 3.0:
            return
        self._last_wake_ts = now
        self._wake_reason = reason
        try:
            if self._cursor_q.full():
                try:
                    self._cursor_q.get_nowait()
                except queue.Empty:
                    pass
            self._cursor_q.put_nowait(_WAKE_CURSOR)
        except Exception:
            pass

    def _do_wake_cursor(self):
        """系统光标没在画时，用一次真实鼠标输入把它唤醒。

        ShowCursor(TRUE) 在这里没用：显示计数是每线程的，且系统要等
        WM_SETCURSOR 才重画；SetCursorPos 又不产生输入事件。
        """
        visible, flags = W.cursor_state()
        if visible:
            return
        ok = W.wake_cursor()
        # 唤醒用的 SetCursorPos 会让钩子收到一次移动，登记成"程序移动"，
        # 免得 remote_in 下被误判成本机用户在动、触发抢回。
        pos = W.get_cursor_pos()
        if pos:
            self._recent_set_pos.append((int(pos[0]), int(pos[1])))
            self._last_set_ts = time.time()
        visible2, flags2 = W.cursor_state()
        now = time.time()
        if visible2:
            self._wake_fails = 0
            self._wake_next_ts = 0.0
            log.info("光标已唤醒（%s）：flags %s → %s", self._wake_reason, flags, flags2)
        else:
            self._wake_fails = min(self._wake_fails + 1, 5)
            self._wake_next_ts = now + min(30.0, 2.0 ** self._wake_fails)
            if now - self._wake_warn_ts > 30:
                self._wake_warn_ts = now
                log.warning("光标仍不可见（%s）：flags %s → %s，注入=%s；"
                            "该会话可能没有鼠标设备，或系统主动隐藏了光标",
                            self._wake_reason, flags, flags2, ok)

    # ---------- 几何 ----------

    def refresh_geometry(self):
        """由后台线程定期调用，钩子回调永远只读缓存。"""
        try:
            self._vscreen = W.virtual_screen()
            self._vscreen_ts = time.time()
        except Exception:
            pass

    def geometry(self, force=False):
        if self._vscreen is None:
            self._vscreen = (0, 0, 1920, 1080)
        return self._vscreen

    def _edge_point(self, side):
        """side 指本机屏幕的边，返回该边上的一点（用于把光标钉住）。"""
        left, top, w, h = self.geometry()
        if side == "right":
            return (left + w - 1, None)
        if side == "left":
            return (left, None)
        if side == "top":
            return (None, top)
        return (None, top + h - 1)

    # ---------- 处理本机输入（由钩子线程调用）----------

    def on_mouse_move(self, x, y):
        if self.mode == "remote_in" and self.link.connected:
            # 对端正在控制本机：本机移动一律吞掉。
            # 先区分这次移动是不是我们自己设置光标引起的：SetCursorPos 不带注入标记，
            # 但它的坐标一定等于最近一次程序化设置的位置。匹配就直接吞掉、不参与抢回；
            # 只有坐标对不上（本机用户真的把光标从设定位置移开了）才走安全网检测。
            # 命中最近程序化位置集合中的任意一个，即判定为我们自己移动的事件
            if any(abs(x - px) <= 1 and abs(y - py) <= 1 for px, py in self._recent_set_pos):
                return True
            if time.time()-self._last_set_ts <0.05:
                return True
            if self.cfg.grab:
                # 一次真实抢回后，旧的程序化位置已失效，清掉避免后续误匹配
                self._recent_set_pos.clear()
                self._track_grab(x, y)
            return True
        if not self.link.connected:
            if self.mode != "local":
                self._to_local("连接已断开", notify=False)
            self._last_pt = (x, y)
            return False
        if self.mode == "local":
            # 本机抢回后处于 local：每次移动都刷新"自动交还"的倒计时；
            # 若正在等对端重新接管（RESUME 已发出），本机一动就取消本次交还。
            if self._await_resume:
                self._await_resume = False
                self._resume_cancelled = True
                self._send_ctl(P.encode_return(self.cfg.peer_side))
            elif self._borrow is not None:
                self._borrow["until"] = time.time() + self.cfg.grab_idle
            prev, self._last_pt = self._last_pt, (x, y)
            if prev is None:
                return False
            dx, dy = x - prev[0], y - prev[1]
            side = self._crossing(x, y, dx, dy)
            if side:
                self._enter_remote(side, x, y)
                return True
            return False        
        # remote_out：吞掉事件。位移不再从光标位置差计算（光标被边缘夹住时
        # 位置不变、算出来恒为 0），改由 _out_worker 每 2ms 从 Raw Input
        # 物理增量（lLastX/lLastY）合批发送——物理移动量夹住时依然拿得到。
        return True

    # ---------- 本机抢回控制权（安全网） ----------

    def _track_grab(self, x, y):
        """remote_in 下累计本机真实移动，达到阈值立即抢回。

        钩子回调里同步执行：即使主循环卡死，只要钩子线程还活着就能抢回；
        进程真崩溃时 Windows 自动摘钩，本机鼠标自然恢复，不存在永久锁死。
        """
        prev = self._grab_prev
        self._grab_prev = (x, y)
        if prev is None:
            return
        # 累计位移判定：慢速移动单帧距离小于 grab_at，按累计值判断避免失灵
        self._grab_dist += abs(x - prev[0]) + abs(y - prev[1])
        if self._grab_dist < self.cfg.grab_at:
            return
        self._grab_local()

    def _grab_local(self):
        """把控制权从对端手里抢回本机，并让对端回到本机模式（解钉它的光标）。"""
        if self.mode != "remote_in":
            return
        entry = self._entry or OPPOSITE.get(self.cfg.peer_side, "left")
        along = getattr(self, "_entry_along", 0.5) or 0.5
        with self._lock:
            self._to_local("本机鼠标抢回控制权", notify=False)
            self._borrow = {"entry": entry, "along": along,
                            "until": time.time() + self.cfg.grab_idle}
            # 抢回后把光标从接住边缘拉回屏幕内，避免用户一动又撞边交还
            left, top, w, h = self.geometry()
            if entry == "right":
                gx, gy = left + w - 100, top + int(along * h)
            elif entry == "left":
                gx, gy = left + 100, top + int(along * h)
            elif entry == "top":
                gx, gy = left + int(along * w), top + 100
            else:
                gx, gy = left + int(along * w), top + h - 100
            self._move_cursor_async(gx, gy)
        self._send_ctl(P.encode_return(self.cfg.peer_side))
        self.counters["grabs"] += 1
        log.info("本机抢回控制权：%s 秒内不动鼠标就自动交还对端", self.cfg.grab_idle)

    def _auto_return(self):
        """抢回后本机鼠标停止移动 grab_idle 秒，自动把控制权交还对端。"""
        b, self._borrow = self._borrow, None
        if b is None or self.mode != "local" or not self.link.connected:
            return
        self._await_resume = True
        self._resume_cancelled = False
        self._send_ctl(P.encode_resume(b["entry"], b["along"]))
        log.info("本机鼠标已停止移动，自动交还控制权给对端")

    def _on_resume_request(self, entry_side, along):
        """对端请求重新接管：把它进我屏幕的那条边换算成我出去的边，
        光标钉到对应边缘并回发 CROSS，对端随即恢复 remote_in。"""
        if self.mode == "remote_in":
            log.info("忽略自动接管请求：本机正被对端控制")
            return
        exit_side = OPPOSITE.get(entry_side, OPPOSITE.get(self.cfg.peer_side, "right"))
        left, top, w, h = self.geometry()
        if exit_side == "right":
            x, y = left + w - 1, top + int(along * h)
        elif exit_side == "left":
            x, y = left, top + int(along * h)
        elif exit_side == "top":
            x, y = left + int(along * w), top
        else:
            x, y = left + int(along * w), top + h - 1
        self._enter_remote(exit_side, x, y)
        log.info("自动接管：本机从 %s 边把控制权交还给对端", exit_side)

    def on_mouse_button(self, msg, mouse_data):
        idx = _button_index(msg, mouse_data)
        if idx is None:
            return False
        down = msg in (W.WM_LBUTTONDOWN, W.WM_RBUTTONDOWN, W.WM_MBUTTONDOWN, W.WM_XBUTTONDOWN)
        if self.mode == "remote_in":
            self._inject_button(idx, down)
            return True
        if self.mode == "remote_out" and self.link.connected:
            self._flush_pending()          # 点之前先把位移刷出去，否则会在错误的位置点
            self._send_ctl(P.encode_button(idx, down))
            return True
        return False

    def on_wheel(self, delta, horizontal=False):
        if self.mode == "remote_in":
            if self.cfg.inject:
                W.inject_wheel(delta, horizontal)
            return True
        if self.mode == "remote_out" and self.link.connected:
            self._flush_pending()
            self._send_ctl(P.encode_wheel(delta))
            return True
        return False

    def on_key(self, vk, scan, is_up, extended):
        # 紧急退出热键：Ctrl+Alt+Q，任何状态下都生效，且不吞掉
        if vk in (VK_CTRL, VK_ALT):
            if vk == VK_CTRL:
                self._ctrl = not is_up
            else:
                self._alt = not is_up
        elif vk == PANIC_VK and not is_up and self._ctrl and self._alt:
            log.warning("检测到紧急退出热键 Ctrl+Alt+Q，强制收回控制权")
            if self.mode != "local":
                self._release_modifiers()
                self._to_local("紧急退出热键")
            return False

        if self.mode == "remote_in":
            if not self.link.connected:
                self._to_local("链路已断", notify=False)
                return False
            if self.cfg.inject:
                W.inject_key(scan, vk, is_up, extended)
            self.counters["keys_in"] += 1
            return True
        if self.mode == "remote_out" and self.link.connected:
            self._flush_pending()
            self._send_ctl(P.encode_key(vk, scan, is_up, extended))
            self.counters["keys_out"] += 1
            return True
        return False

    # ---------- 跨屏 ----------

    def _crossing(self, x, y, dx, dy):
        """判断是否该把控制权交出去。

        规则（按两端握手同步后的排列，只认"相邻边"）：
        1. 只有 peer_side 这一条相邻边可以跨屏；其余边贴边不做任何判定、不吸附。
        2. 相邻边的上下（或左右）各留 1/5 不允许跨屏——贴任务栏/标题栏等
           边缘区域时不误触发；只有中间 3/5 区域允许跨屏。
        3. 用 4 像素宽的边缘带；先决条件是"曾经离开过边缘"（armed），
           所以停在边缘不会反复触发。
        """
        if time.time() < self._cooldown_until:
            return None
        left, top, w, h = self.geometry()
        right_edge, bottom_edge = left + w - 1, top + h - 1

        # 诊断：把"贴近边缘时钩子上报的坐标"记录下来。真机排查靠这一条，
        # 因为钩子坐标与显示器几何是否一致只有现场数据能说清。
        dist = min(x - left, right_edge - x, y - top, bottom_edge - y)
        if dist <= EDGE_BAND * 3:
            self.edge_debug = {"x": int(x), "y": int(y), "dx": int(dx), "dy": int(dy),
                               "dist": int(dist), "armed": bool(self._armed),
                               "t": round(time.time(), 2)}
            now = time.time()
            if now - self._edge_log_ts > 0.5:
                self._edge_log_ts = now
                log.info("贴近边缘：x=%s y=%s dx=%s dy=%s 距边=%s armed=%s 屏幕=%s",
                         int(x), int(y), int(dx), int(dy), int(dist),
                         self._armed, (left, top, w, h))

        side = self.cfg.peer_side
        # 只允许 peer_side 这一条相邻边跨屏；其余边直接不判定（不吸附鼠标）。
        if side == "right":
            # 相邻边上下各留 1/5：只在中间 3/5 高度内允许跨屏
            if y < top + 0.2 * h or y > top + 0.8 * h:
                return None
            # 离开过这条边（或横向离开任一端）60px 以上才允许下次撞边；
            # 防止停在边缘反复触发（快速甩动丢帧时也能兜住）
            if (right_edge - x) > ARM_DIST or (x - left) > ARM_DIST:
                self._armed = True
            if not self._armed:
                return None
            if (right_edge - x) <= EDGE_BAND and dx >= 0:
                return "right"
            if dx > 0 and (x + dx) >= right_edge:
                return "right"
            return None
        if side == "left":
            if y < top + 0.2 * h or y > top + 0.8 * h:
                return None
            if (x - left) > ARM_DIST or (right_edge - x) > ARM_DIST:
                self._armed = True
            if not self._armed:
                return None
            if (x - left) <= EDGE_BAND and dx <= 0:
                return "left"
            if dx < 0 and (x + dx) <= left:
                return "left"
            return None
        if side == "top":
            if x < left + 0.2 * w or x > left + 0.8 * w:
                return None
            if (y - top) > ARM_DIST or (bottom_edge - y) > ARM_DIST:
                self._armed = True
            if not self._armed:
                return None
            if (y - top) <= EDGE_BAND and dy <= 0:
                return "top"
            if dy < 0 and (y + dy) <= top:
                return "top"
            return None
        if side == "bottom":
            if x < left + 0.2 * w or x > left + 0.8 * w:
                return None
            if (bottom_edge - y) > ARM_DIST or (y - top) > ARM_DIST:
                self._armed = True
            if not self._armed:
                return None
            if (bottom_edge - y) <= EDGE_BAND and dy >= 0:
                return "bottom"
            if dy > 0 and (y + dy) >= bottom_edge:
                return "bottom"
            return None
        return None

    def _enter_remote(self, side, x, y):
        with self._lock:
            left, top, w, h = self.geometry()
            self.mode = "remote_out"            
            self._anchor = (x, y)
            self._armed = False  # 必须先离开边缘，才允许再次撞边
            self._pending[0] = self._pending[1] = 0
            if self.cfg.inject:
                self._move_cursor_async(x, y)  # 钉在边缘，避免光标跳走（交给后台线程）
            W.take_raw_delta()
            # 传给对端一个"沿边缘的相对位置"，让它把光标放在对应高度
            along = (y - top) / h if side in ("right", "left") else (x - left) / w
            if self.link.connected:
                self._send_ctl(P.encode_cross(side, max(0.0, min(1.0, along))))
            self.counters["cross_out"] += 1
            log.info("控制权交给对端（从 %s 边出去）", side)

    def _to_local(self, reason, notify=True):
        with self._lock:
            was = self.mode
            self.mode = "local"
            self._anchor = None
            self._vpos = None
            self._entry = None
            self._entry_along = 0.5
            self._last_pt = None
            self._armed = False
            # 抢回/自动交还相关的临时状态一律清掉，防止残留导致下次误判
            self._grab_prev = None
            self._grab_dist = 0.0
            self._recent_set_pos.clear()
            self._borrow = None
            self._await_resume = False
            self._resume_cancelled = False
            self._cooldown_until = time.time() + COOLDOWN
            self._pending[0] = self._pending[1] = 0
            if was == "remote_out" and notify and self.link.connected:
                self._send_ctl(P.encode_return(self.cfg.peer_side))
            if was != "local":
                log.info("控制权收回本机（%s）", reason)

    # ---------- 处理对端消息 ----------

    def on_link_state(self, state, detail=""):
        """链路断开时必须立刻收回控制权，否则会把本机键鼠锁死。"""
        if state == "connected":
            # 开机自启后自动连上时，桌面刚切回来，光标常还停在未绘制状态；
            # 这一条覆盖"开机后自动连接"这个不产生 UNLOCK 通知的场景。
            self._connected_ts = time.time()
            self.wake_cursor_async("链路建立")
            # 兜底：刚从断链恢复（锁屏/网络抖动/崩溃重启），跨断链不可能还保持控制权，
            # 必须确保回到 local，否则主控会卡在 remote_out（本地鼠标被持续捕获/转发、
            # 光标被钉死，"鼠标根本动不了"，只能等对方把光标跨回才恢复）。
            if self._link_was_down:
                self._link_was_down = False
                if self.mode != "local":
                    log.warning("重连后强制收回控制权（之前链路曾断开：%s）", detail)
                    self._release_modifiers()
                    self._to_local("链路恢复", notify=False)
            return
        # state != "connected"（reconnecting / waiting / disconnected …）
        self._link_was_down = True
        if self.mode != "local":
            log.warning("链路状态变为 %s（%s），强制收回控制权", state, detail)
            self._release_modifiers()
            self._to_local("链路中断", notify=False)

    def _release_modifiers(self):
        """遥控状态下按了 Ctrl/Alt 再 panic，必须把按下状态补一个抬起，避免对端卡修饰键。"""
        if self.mode == "remote_out" and self.link.connected:
            for vk, scan in ((VK_CTRL, 0x1D), (VK_ALT, 0x38)):
                self._send_ctl(P.encode_key(vk, scan, True, False))
            self._ctrl = self._alt = False

    # ---------- 会话锁定/解锁（Win+L 锁屏） ----------

    def on_session_lock(self):
        """系统切到 Winlogon 安全桌面：普通进程无法向安全桌面注入输入。

        锁屏时主动通知对端也收回控制权——否则对端会卡在 remote_in，光标被钉死
        （正是"解锁后主控鼠标动不了、必须去被控端挪鼠标才恢复"的根因）。
        本机无论 remote_in / remote_out 都先收回，再通知对端。
        """
        log.info("检测到会话锁定（锁屏），收回控制权")
        try:
            self._release_modifiers()
        except Exception:
            pass
        # 无论本机是被控制还是控制对方，锁屏都要让对端也收回：
        # 否则对端可能停在 remote_in（光标被钉死/隐藏），一直等本机注入。
        if self.link.connected and self.mode != "local":
            try:
                self._send_ctl(P.encode_return(OPPOSITE.get(self.cfg.peer_side, "left")))
            except Exception:
                pass
        if self.mode != "local":
            self._to_local("系统锁屏", notify=False)

    def on_session_unlock(self):
        """解锁/重新登录切回默认桌面：清状态、唤醒光标、光标回屏幕中央。

        原来这里循环 ShowCursor(TRUE) 是想补显示计数，但那个计数是每线程的
        （跨线程补正无效），而且系统要等一次真实鼠标输入才重画箭头。
        改为用 GetCursorInfo 判定 + 注入一次 1 像素往返移动来唤醒。
        """
        log.info("检测到会话解锁，恢复光标与状态机")
        if self.mode != "local":
            self._to_local("系统解锁", notify=False)
        # 解锁是低频事件，强制排一次唤醒（不受 3 秒节流影响）
        try:
            self.wake_cursor_async("会话解锁/登录", force=True)
        except Exception:
            pass
        # 解锁后显示器几何可能变过（外接屏/分辨率），刷新缓存
        try:
            self.refresh_geometry()
        except Exception:
            pass
        # 光标回屏幕中央，避免停在锁屏前的边缘死角（用户找不到箭头）
        try:
            left, top, w, h = self.geometry()
            self._move_cursor_async(left + w // 2, top + h // 2)
        except Exception:
            pass

    def on_message(self, t, payload):
        if t == P.CROSS:
            if self._resume_cancelled:
                # 用户取消本次自动交还后才到达的 CROSS（在途消息）：忽略
                self._resume_cancelled = False
                return
            self._enter_remote_in(payload["side"], payload.get("y_norm", 0.5))
        elif t == P.RETURN:
            self.counters["returns"] += 1
            self._to_local("对端交还控制权", notify=False)
        elif t == P.RESUME:
            self._on_resume_request(payload.get("side", "left"), payload.get("y_norm", 0.5))
        elif t == P.MOVE:
            self._remote_in_move(payload["dx"], payload["dy"], payload.get("src_dpi", 0))
        elif t == P.BUTTON:
            if self.mode == "remote_in":
                self._inject_button(payload["idx"], payload["down"])
        elif t == P.WHEEL:
            if self.mode == "remote_in" and self.cfg.inject:
                W.inject_wheel(payload["delta"])
        elif t == P.KEY:
            if self.mode == "remote_in" and self.cfg.inject:
                W.inject_key(payload["scan"], payload["vk"], payload["up"], payload["extended"])
                self.counters["keys_in"] += 1
        elif t == P.INFO:
            log.info("对端消息：%s", payload.get("text", ""))

    def _enter_remote_in(self, exit_side, along):
        """对端说"我从 left 边出去了"，本机就要在 right 边接住光标。"""
        with self._lock:
            entry = OPPOSITE.get(exit_side, "left")
            left, top, w, h = self.geometry()
            if entry == "left":
                pos = (left + 1, top + int(along * h))
            elif entry == "right":
                pos = (left + w - 2, top + int(along * h))
            elif entry == "top":
                pos = (left + int(along * w), top + 1)
            else:
                pos = (left + int(along * w), top + h - 2)
            self._vpos = pos
            self.mode = "remote_in"
            self._entry = entry
            self._entry_along = along
            # 新一轮 remote_in 会话：清掉上一次抢回/自动交还的残留状态
            self._grab_prev = None
            self._grab_dist = 0.0
            self._borrow = None
            self._await_resume = False
            self._resume_cancelled = False
            if self.cfg.inject:
                self._move_cursor_async(*pos)
            # 刚被接管时光标若还停在锁屏后的隐藏态，这里再确认一次
            self.wake_cursor_async("对端接管本机")
            self.counters["cross_in"] += 1
            log.info("对端开始控制本机（从 %s 边进入）", entry)

    def _in_scale(self, src_dpi=0):
        """对端鼠标进入本机时的位移缩放系数（自动，两项相乘）。

        根因（2026-11-11 双机实测三轮定案）：

        第 1 项 —— DPI 弹道项 src_dpi / 96：
          - Windows 本地光标手感随屏幕缩放变化：1 微动 = 1 逻辑像素 = DPI/96 个物理像素
            （笔记本 200% → ×2.0；台式 100% → ×1.0；注入回路 V 实测证实）。
          - 跨屏链路发送的是微动原值，接收端 SetCursorPos 绝对定位恒 1:1
            （live_K 实测 ≈ 当前 scale，两台均验证），不经过 DPI 弹道。
          - 因此对端鼠标到本机的速度 = 微动 × 1.0，而它在对端本机的速度 = 微动 × DPI_对端/96，
            第 1 项 = src_dpi / 96 还原对端鼠标"在自己家"的手感。
          - src_dpi 由发送端随每条 MOVE 附带（光标所在屏的实时 DPI，混合 DPI 多屏也正确）；
            对端为旧版本（src_dpi=0）时该项回退 1.0。

        第 2 项 —— 屏幕密度项（对称）本机物理宽 ÷ 对端物理宽：
          - 用户对照实验定案：改缩放（200%↔100%）手感不变，改分辨率手感立变——
            "慢/快"的残差来自两屏物理像素尺寸不同（1 像素物理步距不同）。
          - 对称物理模型：跨屏后光标扫过的【物理距离】应与对端在自己家一致，
            故按像素密度比全对称补偿（不做单边截断）。
          - 实测锚点（2026-11-11 晚三轮）：台式(1920)→笔记本原生(2880) = 1.5 实测一致 ✓；
            台式→笔记本1920x1200 = 1.0 实测一致 ✓；笔记本→台式 2.0 实测偏快，
            对称式给 2.0×(1920/2880)=1.333 —— 与早期手调值 1.33 吻合，待实测确认。
          - round-trip 自洽：两方向系数之积 = DPI 比（A=1.333 × B=1.5 = 2.0），
            这是物理一致性的要求（两方向用的是两只不同的鼠标）。
          - 两端宽度均为物理像素（PMv2 下 GetSystemMetrics 即物理值）：对端宽来自
            握手 peer_screen.w，本机宽取 virtual_screen 宽。任一取不到时该项回退 1.0。

        config.dpi_scale 保留为手动逃生口（按本机机器名）：填了则完全覆盖自动值；
        默认留空即走自动换算。
        """
        cfgv = self.cfg.dpi_scale
        src = self.cfg.loaded_from or "（内置默认，未加载外部 config）"
        if cfgv:
            v = cfgv.get(self.cfg.name)
            if v:
                self._log_scale(float(v),
                                f"手动 config.dpi_scale[{self.cfg.name}]（覆盖自动），配置: {src}")
                return float(v)
        try:
            sd = float(src_dpi or 0)
        except Exception:
            sd = 0.0
        dpi_part = (sd / 96.0) if sd > 0 else 1.0
        dpi_why = (f"发送端屏DPI {sd:.0f} ÷ 96" if sd > 0
                   else "对端未携带 src_dpi（旧版本对端），DPI 项回退 1.0")
        # 密度项：本机物理宽 ÷ 对端物理宽，单边截断 max(1, ·)
        density = 1.0
        my_w = peer_w = 0
        try:
            my_w = int(W.virtual_screen()[2] or 0)
        except Exception:
            my_w = 0
        try:
            peer_w = int((self.link.peer_screen or {}).get("w") or 0)
        except Exception:
            peer_w = 0
        density_why = "对端宽度未知，密度项回退 1.0"
        if my_w > 0 and peer_w > 0:
            density = my_w / peer_w
            if density > 1.0:
                density_why = f"本机物理宽 {my_w} ÷ 对端物理宽 {peer_w} = {density:.3f}（对端屏更密，放大补偿）"
            elif density < 1.0:
                density_why = f"本机物理宽 {my_w} ÷ 对端物理宽 {peer_w} = {density:.3f}（本机屏更密，缩小补偿）"
            else:
                density_why = f"本机物理宽 {my_w} = 对端物理宽 {peer_w}（密度相同）"
        scale = dpi_part * density
        if abs(density - 1.0) < 1e-9:
            self._log_scale(scale, f"自动 = {dpi_why}")
        else:
            self._log_scale(scale, f"自动 = DPI项({dpi_why}) × 密度项({density_why})")
        return scale

    def _log_scale(self, v, why):
        """缩放系数变化时记录一条日志（同值只记一次，混合 DPI 多屏切屏时会更新）。"""
        if self._scale_logged and self._scale_last_val == v:
            return
        self._scale_logged = True
        self._scale_last_val = v
        log.info("[鼠标缩放] 接收对端鼠标时 scale=%.4f（%s）", v, why)

    def _remote_in_move(self, dx, dy, src_dpi=0):
        if self.mode != "remote_in" or self._vpos is None:
            return
        if abs(dx) > MAX_DELTA or abs(dy) > MAX_DELTA:
            return
        left, top, w, h = self.geometry()
        scale = self._in_scale(src_dpi=src_dpi)
        nx, ny = self._vpos[0] + dx * scale, self._vpos[1] + dy * scale
        entry = self._entry or "left"
        peer = self.cfg.peer_side or "left"   # 本机相邻边：只有这条边出界才交回
        # 排列规则：远程光标只能在相邻边（peer_side 边）滑出屏幕并交回对端；
        # 其余边一律夹在屏幕边缘（不交回、不跨屏），防止"滑到最左边又被送回"。
        # 必须先判相邻边出界（未夹住前），否则 clamp 后永远判不到。
        if peer in ("left", "right"):
            ny = max(top, min(top + h - 1, ny))
            if peer == "right":
                if nx < left:            # 非相邻边（左）：夹在左缘，不交还、不跨屏
                    nx = left
                elif nx > left + w - 1 + EXIT_MARGIN:
                    if top + 0.2 * h <= ny <= top + 0.8 * h:
                        self._return_to_peer(entry)
                        return
                    nx = left + w - 1    # 相邻边出界但上下 1/5：不交还，夹右缘
            else:  # peer == "left"
                if nx > left + w - 1:    # 非相邻边（右）：夹在右缘，不交还、不跨屏
                    nx = left + w - 1
                elif nx < left - EXIT_MARGIN:
                    if top + 0.2 * h <= ny <= top + 0.8 * h:
                        self._return_to_peer(entry)
                        return
                    nx = left            # 相邻边出界但上下 1/5：不交还，夹左缘
        else:  # peer in ("top", "bottom")
            if nx < left:
                nx = left
            elif nx > left + w - 1:
                nx = left + w - 1
            if peer == "top":
                if ny > top + h - 1:     # 非相邻边（下）：夹下缘，不交还、不跨屏
                    ny = top + h - 1
                elif ny < top - EXIT_MARGIN:
                    if left + 0.2 * w <= nx <= left + 0.8 * w:
                        self._return_to_peer(entry)
                        return
                    ny = top             # 相邻边出界但左右 1/5：不交还，夹上缘
            else:  # peer == "bottom"
                if ny < top:             # 非相邻边（上）：夹上缘，不交还、不跨屏
                    ny = top
                elif ny > top + h - 1 + EXIT_MARGIN:
                    if left + 0.2 * w <= nx <= left + 0.8 * w:
                        self._return_to_peer(entry)
                        return
                    ny = top + h - 1     # 相邻边出界但左右 1/5：不交还，夹下缘
        self._vpos = (nx, ny)
        if self.cfg.inject:
            # 走后台光标线程异步设置，不在网络接收线程里同步调系统 API：
            # 队列满时丢旧保新，只跟最新位置，接收与心跳都不会被拖慢
            self._move_cursor_async(int(nx), int(ny))
        self.counters["moves_in"] += 1

    def _return_to_peer(self, side):
        log.info("把控制权交回对端")
        if self.link.connected:
            self._send_ctl(P.encode_return(side))
        self._to_local("光标退出本机边界", notify=False)

    def _inject_button(self, idx, down):
        if not self.cfg.inject:
            return
        if not W.inject_button(idx, down):
            log.warning("注入鼠标按键失败（可能目标窗口权限更高）")

    # ---------- 排列同步 ----------

    def set_side_sync_hook(self, fn):
        """GUI 注册：排列与对端对齐后回调（回调在链路线程，需自行切回 UI 线程）。"""
        self._on_side_sync_hook = fn

    def on_peer_side(self, peer_side):
        """对端发来的 peer_side（对端视角：对方=我在它的哪一边）。

        本机应为镜像（opposite）。连接握手后调用：两端排列自动对齐，
        避免各设各的导致跨屏入口边错位（表现为"偶尔不好控制"）。
        """
        if peer_side not in OPPOSITE:
            return
        expected = OPPOSITE[peer_side]
        if self.cfg.peer_side == expected:
            return
        old = self.cfg.peer_side
        self.cfg.peer_side = expected
        log.info("排列与对端同步：%s → %s（对端视角 %s）", old, expected, peer_side)
        if self._on_side_sync_hook:
            try:
                self._on_side_sync_hook(expected)
            except Exception:
                pass

    # ---------- 状态小工具 ----------

    def status_line(self):
        return (f"mode={self.mode} link={'connected' if self.link.connected else 'down'} "
                f"cross_out={self.counters['cross_out']} cross_in={self.counters['cross_in']} "
                f"moves_out={self.counters['moves_out']} moves_in={self.counters['moves_in']} "
                f"keys_out={self.counters['keys_out']} keys_in={self.counters['keys_in']}")


def _button_index(msg, mouse_data):
    if msg in (W.WM_LBUTTONDOWN, W.WM_LBUTTONUP):
        return 1
    if msg in (W.WM_RBUTTONDOWN, W.WM_RBUTTONUP):
        return 2
    if msg in (W.WM_MBUTTONDOWN, W.WM_MBUTTONUP):
        return 3
    if msg in (W.WM_XBUTTONDOWN, W.WM_XBUTTONUP):
        high = (mouse_data >> 16) & 0xFFFF
        return 4 if high == W.XBUTTON1 else 5
    return None
