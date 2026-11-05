"""全局低级钩子。

要点：
1. 钩子必须装在带消息循环的线程里，所以单独起线程跑 GetMessage。
2. 回调必须在 300 毫秒内返回，否则 Windows 会静默摘掉钩子——回调里只做判断和入队，
   日志一律不在这里打。
3. 回调返回 1 = 吞掉该事件；返回 CallNextHookEx = 放行。
"""

import ctypes
import threading
import time

from . import win32 as W
from .logbook import get_logger

log = get_logger()


class HookManager:
    def __init__(self, engine):
        self.engine = engine
        self._thread = None
        self._tid = 0
        self._h_mouse = None
        self._h_key = None
        self._proc_mouse = None
        self._proc_key = None
        self._notify_hwnd = None       # message-only 窗口：接收 WM_WTSSESSION_CHANGE
        self._wndproc_ref = None       # 必须持有引用，否则回调被 GC 回收会崩
        self._notify_class = None
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._running = False
        self.errors = []

    def start(self, timeout: float = 3.0) -> bool:
        self._thread = threading.Thread(target=self._run, name="mwb-hooks", daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self._running

    def stop(self):
        self._stop.set()
        if self._tid:
            W.user32.PostThreadMessageW(self._tid, W.WM_QUIT, 0, 0)
        if self._thread:
            self._thread.join(timeout=2)

    # ---- 内部 ----

    def _run(self):
        try:
            self._tid = W.kernel32.GetCurrentThreadId()
            self._proc_mouse = W.HOOKPROC(self._on_mouse)
            self._proc_key = W.HOOKPROC(self._on_key)
            hmod = W.kernel32.GetModuleHandleW(None)
            self._h_mouse = W.user32.SetWindowsHookExW(W.WH_MOUSE_LL, self._proc_mouse, hmod, 0)
            if not self._h_mouse:
                self.errors.append(f"鼠标钩子安装失败，错误码 {ctypes.get_last_error()}")
            self._h_key = W.user32.SetWindowsHookExW(W.WH_KEYBOARD_LL, self._proc_key, hmod, 0)
            if not self._h_key:
                self.errors.append(f"键盘钩子安装失败，错误码 {ctypes.get_last_error()}")

            self._running = bool(self._h_mouse and self._h_key)
            self._ready.set()
            if not self._running:
                return

            log.info("全局键鼠钩子已挂上（线程 %s）", self._tid)

            # 建一个 message-only 窗口，专门接收 WM_WTSSESSION_CHANGE（锁屏/解锁）。
            # 必须在本线程建窗口、本线程跑消息循环，否则消息不会投递到这里。
            self._setup_session_notify(hmod)

            msg = W.MSG()
            # 不用 GetMessage：只有低级钩子、没有输入时它会永久阻塞，
            # 于是关窗口/按 Ctrl+C 都退不出去，只能重启电脑。
            # 改成"取一次就睡 5 毫秒"的循环，随时能响应退出。
            while not self._stop.is_set():
                got = W.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, W.PM_REMOVE)
                if got:
                    if msg.message == W.WM_QUIT:
                        break
                    W.user32.TranslateMessage(ctypes.byref(msg))
                    W.user32.DispatchMessageW(ctypes.byref(msg))
                else:
                    # 提高分辨率后（见 raise_timer_resolution），这是真实的 2ms 空闲轮询
                    time.sleep(0.002)
        except Exception as exc:  # 任何异常都不能让钩子线程默默死掉
            self.errors.append(f"钩子线程异常：{exc!r}")
            log.error("钩子线程异常：%r", exc)
        finally:
            if self._notify_hwnd:
                try:
                    if W.wtsapi32:
                        W.wtsapi32.WTSUnRegisterSessionNotification(self._notify_hwnd)
                    W.user32.DestroyWindow(self._notify_hwnd)
                except Exception:
                    pass
                self._notify_hwnd = None
            if self._h_mouse:
                W.user32.UnhookWindowsHookEx(self._h_mouse)
            if self._h_key:
                W.user32.UnhookWindowsHookEx(self._h_key)
            self._running = False
            self._ready.set()

    def _setup_session_notify(self, hmod):
        """在当前钩子线程建 message-only 窗口，注册会话锁定/解锁通知。"""
        if W.wtsapi32 is None:
            log.warning("wtsapi32 不可用，不监听锁屏/解锁事件")
            return
        try:
            self._wndproc_ref = W.WNDPROC(self._wnd_proc)
            class_name = "MWBpySessionNotify"
            wc = W.WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(W.WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hmod
            atom = W.user32.RegisterClassExW(ctypes.byref(wc))
            if not atom:
                # 类已注册过（上次运行残留）也没关系，继续建窗口
                err = ctypes.get_last_error()
                if err != 0 and err != 1410:  # 1410=ERROR_CLASS_ALREADY_EXISTS
                    log.warning("注册通知窗口类失败，错误码 %s", err)
                    return
            self._notify_class = class_name
            self._notify_hwnd = W.user32.CreateWindowExW(
                0, class_name, "MWBpySessionNotify", 0,
                0, 0, 0, 0,
                W.HWND_MESSAGE, None, hmod, None)
            if not self._notify_hwnd:
                log.warning("创建通知窗口失败，错误码 %s", ctypes.get_last_error())
                return
            if not W.wtsapi32.WTSRegisterSessionNotification(self._notify_hwnd, W.NOTIFY_FOR_THIS_SESSION):
                log.warning("注册会话通知失败，错误码 %s", ctypes.get_last_error())
                return
            log.info("已注册锁屏/解锁会话通知")
        except Exception as exc:
            log.warning("初始化会话通知失败：%r", exc)
            self._notify_hwnd = None

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        """message-only 窗口过程：只处理会话锁定/解锁，其余交给 DefWindowProc。"""
        try:
            if msg == W.WM_WTSSESSION_CHANGE:
                if wparam == W.WTS_SESSION_LOCK:
                    try:
                        self.engine.on_session_lock()
                    except Exception as exc:
                        log.warning("锁屏回调出错：%r", exc)
                elif wparam == W.WTS_SESSION_UNLOCK:
                    try:
                        self.engine.on_session_unlock()
                    except Exception as exc:
                        log.warning("解锁回调出错：%r", exc)
        except Exception:
            pass
        return W.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _on_mouse(self, code, wparam, lparam):
        try:
            if code < 0:
                return W.user32.CallNextHookEx(None, code, wparam, lparam)
            info = ctypes.cast(lparam, ctypes.POINTER(W.MSLLHOOKSTRUCT)).contents
            # 自己注入的事件必须立刻放行：否则 remote_in 下会把注入的鼠标再当成
            # "用户的移动"处理，和对面来回放大，形成风暴（打字时光标乱跳、随后断线）。
            if W.is_injecting() or (info.flags & W.LLMHF_INJECTED):
                return W.user32.CallNextHookEx(None, code, wparam, lparam)
            msg = int(wparam)
            swallow = False
            if msg == W.WM_MOUSEMOVE:
                swallow = self.engine.on_mouse_move(info.pt.x, info.pt.y)
            elif msg in (W.WM_LBUTTONDOWN, W.WM_LBUTTONUP, W.WM_RBUTTONDOWN, W.WM_RBUTTONUP,
                         W.WM_MBUTTONDOWN, W.WM_MBUTTONUP, W.WM_XBUTTONDOWN, W.WM_XBUTTONUP):
                swallow = self.engine.on_mouse_button(msg, info.mouseData)
            elif msg == W.WM_MOUSEWHEEL:
                delta = ctypes.c_short((info.mouseData >> 16) & 0xFFFF).value
                # MSLLHOOKSTRUCT.mouseData 高 16 位本身就是 wheel delta（一格=±120），
                # 直接透传给对端/注入即可，不要再乘 WHEEL_DELTA——否则对面一格滚 120 格。
                swallow = self.engine.on_wheel(delta, horizontal=False)
            elif msg == W.WM_MOUSEHWHEEL:
                delta = ctypes.c_short((info.mouseData >> 16) & 0xFFFF).value
                swallow = self.engine.on_wheel(delta, horizontal=True)
            if swallow:
                return 1
            return W.user32.CallNextHookEx(None, code, wparam, lparam)
        except Exception:
            # 出错就放行，绝不能把用户的鼠标卡死
            return W.user32.CallNextHookEx(None, code, wparam, lparam)

    def _on_key(self, code, wparam, lparam):
        try:
            if code < 0:
                return W.user32.CallNextHookEx(None, code, wparam, lparam)
            info = ctypes.cast(lparam, ctypes.POINTER(W.KBDLLHOOKSTRUCT)).contents
            # 同理：注入的按键直接放行。之前没有这道闸，remote_in 下每注入一个键，
            # 自己的钩子又收到一次、再注入一次 —— 无限自激，键打不出来、链路也被拖断。
            if W.is_injecting() or (info.flags & W.LLKHF_INJECTED):
                return W.user32.CallNextHookEx(None, code, wparam, lparam)
            # 只有 KEYUP / SYSKEYUP 才算"抬起"；此前把 KEYDOWN 也算成抬起，
            # 导致远控时只发抬起、对端打不出字。
            is_up = int(wparam) in (W.WM_KEYUP, W.WM_SYSKEYUP)
            extended = bool(info.flags & 0x01)
            if self.engine.on_key(int(info.vkCode), int(info.scanCode), is_up, extended):
                return 1
            return W.user32.CallNextHookEx(None, code, wparam, lparam)
        except Exception:
            return W.user32.CallNextHookEx(None, code, wparam, lparam)
