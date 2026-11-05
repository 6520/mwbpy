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


class Engine:
    def __init__(self, cfg, link):
        self.cfg = cfg
        self.link = link
        self.mode = "local"
        self._anchor = None          # remote_out 时钉住的点
        self._vpos = None            # remote_in 时的虚拟光标位置
        self._last_pt = None         # local 时上一帧坐标
        self._entry = None           # remote_in 时从哪条边进入
        self._entry_along = 0.5      # remote_in 进入时的沿边相对位置（自动交还用）
        # 本机抢回控制权（安全网）：remote_in 下本机鼠标一动就抢回，
        # 空闲 grab_idle 秒后自动交还对端。_borrow 存在期间 = 本机临时持有控制权。
        self._grab_prev = None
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
        # 光标移动也放到后台线程：钩子回调里调 SetCursorPos 有卡死风险
        self._cursor_q = queue.Queue(maxsize=8)
        threading.Thread(target=self._cursor_worker, name="cursor", daemon=True).start()
        # 最近一批由本程序主动设置的光标位置（整数坐标）。
        # SetCursorPos 不携带"注入"标记，它触发的移动会被自己的钩子收到，
        # 靠这批位置把"自己移动的"和"本机用户真实移动的"区分开，避免误触发抢回。
        # 保留最近若干个：高帧率下后台线程连续执行多帧时，钩子线程即使稍滞后，
        # 中间帧的位置仍在集合里，不会漏匹配。
        self._recent_set_pos = deque(maxlen=16)
        # 鼠标位移合批：每个移动事件单独加密封包，高频鼠标会把链路压垮
        # （队列堆积、心跳超时 → 表现为"用着用着就断"）。这里攒 4 毫秒发一次，
        # 快速移动（超过 FLUSH_AT 像素）则即时发送不等批周期。
        self._pending = [0, 0]
        threading.Thread(target=self._out_worker, name="mwb-out", daemon=True).start()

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
                self.link.send(P.encode_move(dx, dy))
                self.counters["moves_out"] += 1
            except Exception:
                pass

    def _out_worker(self):
        while True:
            # 前提是 raise_timer_resolution() 已把定时器分辨率提到 1ms，
            # 否则 0.004 会被取整成 ~15.6ms，光标变成 ~64Hz 一跳。
            time.sleep(0.004)
            # 抢回后本机鼠标空闲超时 → 自动把控制权交还对端
            b = self._borrow
            if b is not None and time.time() >= b["until"]:
                self._auto_return()
            if self.mode != "remote_out":
                with self._lock:
                    self._pending[0] = self._pending[1] = 0
                continue
            self._flush_pending()

    def _cursor_worker(self):
        while True:
            item = self._cursor_q.get()
            if item is None:
                return
            try:
                W.set_cursor_pos(*item)
                # 记录实际设置到的位置：该位置随后触发的钩子事件据此被识别为"程序移动"
                self._recent_set_pos.append((int(item[0]), int(item[1])))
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
        # remote_out：吞掉事件，位移按锚点计算后先攒着，由 _out_worker 合批发送
        if self._anchor is None:
            self._anchor = (x, y)
        dx = x - self._anchor[0]
        dy = y - self._anchor[1]
        if dx or dy:
            with self._lock:
                self._pending[0] += dx
                self._pending[1] += dy
                pend = abs(self._pending[0]) + abs(self._pending[1])
            # 快速移动：攒够 FLUSH_AT 像素就立刻发，不等到合批周期
            if pend >= FLUSH_AT:
                self._flush_pending()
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
        if abs(x - prev[0]) + abs(y - prev[1]) < self.cfg.grab_at:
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
        if state != "connected" and self.mode != "local":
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

        - remote_in（我们正被对面控制）：对面的注入全打在安全桌面上无效，
          主动发 RETURN 让对面回 local，本机也回 local。
        - remote_out（我们正控制对面）：本机钩子收不到事件，对面光标停在原地；
          本机自己回 local 即可，对面自己动一下鼠标会通过 grab 机制收回。
        """
        log.info("检测到会话锁定（锁屏），收回控制权")
        try:
            self._release_modifiers()
        except Exception:
            pass
        if self.mode == "remote_in" and self.link.connected:
            entry = self._entry or OPPOSITE.get(self.cfg.peer_side, "left")
            try:
                self._send_ctl(P.encode_return(entry))
            except Exception:
                pass
        if self.mode != "local":
            self._to_local("系统锁屏", notify=False)

    def on_session_unlock(self):
        """解锁切回默认桌面：清状态、补光标可见性 refcount、光标回屏幕中央。

        锁屏期间 Winlogon 桌面消耗了 ShowCursor 引用计数，解锁后默认桌面的
        光标可能停在隐藏态（SetCursorPos 仍生效但箭头画不出来）。这里连续
        ShowCursor(TRUE) 几次把计数补正。
        """
        log.info("检测到会话解锁，恢复光标与状态机")
        if self.mode != "local":
            self._to_local("系统解锁", notify=False)
        # 补正光标可见性 refcount（连续 4 次足够把被安全桌面压低的计数补回正数）
        try:
            for _ in range(4):
                W.show_cursor(True)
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
            self._remote_in_move(payload["dx"], payload["dy"])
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
            self._borrow = None
            self._await_resume = False
            self._resume_cancelled = False
            if self.cfg.inject:
                self._move_cursor_async(*pos)
            self.counters["cross_in"] += 1
            log.info("对端开始控制本机（从 %s 边进入）", entry)

    def _in_scale(self):
        """对端鼠标进入本机时的位移缩放系数。

        默认按"本机物理宽度 / 对端物理宽度"：对端屏幕窄就放大、宽就缩小，
        让光标在两边屏幕上走过相同的屏幕比例，消除 DPI/分辨率差异。
        config 里 dpi_scale 按机器名配置了就用配置值（可手动微调）。
        """
        cfgv = self.cfg.dpi_scale
        if cfgv:
            v = cfgv.get(self.cfg.name)
            if v:
                return float(v)
        ps = getattr(self.link, "peer_screen", None)
        if ps and ps.get("w"):
            pw = int(ps["w"])
            vs = self._vscreen
            if pw > 0 and vs and vs[2] > 0:
                return vs[2] / float(pw)
        return 1.0

    def _remote_in_move(self, dx, dy):
        if self.mode != "remote_in" or self._vpos is None:
            return
        if abs(dx) > MAX_DELTA or abs(dy) > MAX_DELTA:
            return
        left, top, w, h = self.geometry()
        scale = self._in_scale()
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
