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


# ---------- 会话通知窗口：原生回调必须与 HookManager 生命周期彻底解耦 ----------
#
# 现场故障：fault.log 里两次「Windows fatal exception: access violation」都落在
# 钩子线程的 _install_and_pump 消息泵上（原生层，Python try/except 兜不住，
# 进程直接消失，用户表现为「卡死 + 崩溃退出」）。根因是窗口类的 WNDPROC 是
# 一个 ctypes thunk：窗口类只在**首次** RegisterClassExW 时记下函数地址，之后
# 重装钩子/重建 HookManager 时返回 1410 不再更新；一旦持有那个 thunk 的实例被
# GC，窗口类就指向野指针，任何一条消息 Dispatch 过去都是访问违规。
#
# 因此：
# 1. WNDPROC 只做 DefWindowProcW，thunk 提到模块级全局，进程生命周期内永不回收；
# 2. 业务（锁屏/解锁）改为在 Python 消息泵里直接处理，不再进原生回调栈；
# 3. 通知窗口全进程只建一次并复用，不再每轮重装都新建窗口 + 重复注册。
_NOTIFY_CLASS = "MWBpySessionNotify"      # 模块级字符串：保证 LPCWSTR 缓冲区常驻
_NOTIFY_LOCK = threading.Lock()
_NOTIFY_HWND = None
_NOTIFY_TID = 0
_CLASS_REGISTERED = False


def _session_wndproc(hwnd, msg, wp, lp):
    """只交给 DefWindowProcW；绝不做业务，绝不在原生回调里调 Python 对象方法。"""
    try:
        return W.user32.DefWindowProcW(hwnd, msg, wp, lp)
    except Exception:
        return 0


_SESSION_WNDPROC = W.WNDPROC(_session_wndproc)   # 永久持有，绝不能被 GC


def observe_key(injected: bool, mode: str) -> bool:
    """这套键鼠当前该由哪一端数连击（纯逻辑，便于离线自测）。

    只有「实际生效在当前操作的那台屏幕上」的那一次按键才交给热键观察者：

    - ``local``：控制权在本机，看物理键盘；注入键是别的程序发的，不理。
    - ``remote_out``：本机正在控制对面，物理键全都被吞掉并转发给对面，
      本机不数（否则读的是本机旧剪贴板，会和对面各发一次）。
    - ``remote_in``：本机正被对面控制，转发来的键会在这里注入一次，
      看这一次注入；本机物理键 engine 本来就会再注入一份，只认注入的
      那一份才不会重复计数。

    于是「焦点在哪台，双击 Ctrl 就把那台的剪贴板送到对面」在两端都成立，
    且每种按键恰好被观察一次。
    """
    if mode == "remote_out":
        return False
    if mode == "remote_in":
        return bool(injected)
    return not injected


class HookManager:
    def __init__(self, engine, key_observer=None):
        self.engine = engine
        # 可选的纯观察回调（文件共享的连击热键）。它只读按键事件、不返回值，
        # 绝不影响下面 engine.on_key 的吞键/转发决定，主链路一行不改。
        # 也可以在 start() 之后直接赋值这个属性。
        self.key_observer = key_observer
        self._thread = None
        self._tid = 0
        self._h_mouse = None
        self._h_key = None
        # 钩子回调只创建一次并永久持有；窗口过程 thunk 已提到模块级全局
        # （见文件头注释），不再挂在实例上，避免实例被回收后窗口类指向野指针。
        self._proc_mouse = W.HOOKPROC(self._on_mouse)
        self._proc_key = W.HOOKPROC(self._on_key)
        self._notify_hwnd = None       # 当前使用的会话通知窗口（模块级共享）
        self._notify_class = None
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._running = False
        self.errors = []
        self._last_observe_mode = ""   # 跨屏切换时清一次检测器残留

    def start(self, timeout: float = 3.0) -> bool:
        if self._thread is not None:
            # 上一次的钩子线程还没退干净。绝不能装第二个低级钩子，
            # 也不能重建 _stop（旧线程会读到新 Event 而永远不退出）。
            return False
        # 旧的 Event 已经 set，不重置的话 _ready.wait 会立刻返回，
        # 把上一次的 _running 当成这次的结果。
        self._stop = threading.Event()
        self._ready = threading.Event()
        self.errors = []
        self._running = False
        self._thread = threading.Thread(target=self._run, name="mwb-hooks", daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self._running

    def stop(self):
        self._stop.set()
        if self._tid:
            W.user32.PostThreadMessageW(self._tid, W.WM_QUIT, 0, 0)
        t = self._thread
        if t:
            t.join(timeout=2)
        if t is None or not t.is_alive():
            self._thread = None
            self._tid = 0

    def uninstall_fast(self):
        """只通知钩子线程退出、立刻卸掉低级钩子，不阻塞等待。

        在 UI 线程关闭程序时调用：钩子线程收到 WM_QUIT 后会在几毫秒内执行
        UnhookWindowsHookEx，立即释放被占用的鼠标/键盘输入；线程本身的收尾
        留给后台线程去 join，绝不在界面线程上卡住（否则退出时整屏卡顿）。
        """
        self._stop.set()
        if self._tid:
            try:
                W.user32.PostThreadMessageW(self._tid, W.WM_QUIT, 0, 0)
            except Exception:
                pass

    def join(self, timeout=2.0):
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)

    # ---- 内部 ----

    def _run(self):
        """钩子线程主循环：装钩子 + 泵消息。

        关键容错：任何一次异常（含偶发的访问冲突）只触发"就地重装钩子"，
        绝不连累主进程退出。重装前先把旧钩子/窗口卸干净，避免低级钩子重复安装
        或句柄残留；若已被要求停止（uninstall_fast/stop 置位）则干净退出。
        """
        while not self._stop.is_set():
            try:
                self._install_and_pump()
            except Exception as exc:  # 任何异常都不能让钩子线程默默死掉
                self.errors.append(f"钩子线程异常：{exc!r}")
                log.error("钩子线程异常：%r", exc)
            finally:
                self._teardown_hooks()
            if self._stop.is_set():
                break
            # 退避后重试重装；期间若被要求停止会在下一轮开头跳出
            time.sleep(0.5)
        self._running = False
        self._ready.set()

    def _install_and_pump(self):
        self._tid = W.kernel32.GetCurrentThreadId()
        # 钩子回调 thunk 已在 __init__ 创建一次并永久持有，这里直接复用；
        # 窗口过程 thunk 是模块级全局，绝不随实例回收。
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

        # 建一个隐藏顶层窗口，专门接收 WM_WTSSESSION_CHANGE（锁屏/解锁）。
        # 必须在本线程建窗口、本线程跑消息循环，否则消息不会投递到这里。
        self._setup_session_notify(hmod)

        msg = W.MSG()
        # 不用 GetMessage：只有低级钩子、没有输入时它会永久阻塞，
        # 于是关窗口/按 Ctrl+C 都退不出去，只能重启电脑。
        # 改成"取一次就睡 5 毫秒"的循环，随时能响应退出。
        while not self._stop.is_set():
            try:
                got = W.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, W.PM_REMOVE)
                if got:
                    if msg.message == W.WM_QUIT:
                        break
                    if msg.message == W.WM_WTSSESSION_CHANGE:
                        # 锁屏/解锁直接在 Python 泵里处理，不再 Dispatch 进原生
                        # 窗口过程：历史上在系统回调里调 engine 曾触发访问违规。
                        self._on_session_change(int(msg.wParam))
                        continue
                    W.user32.TranslateMessage(ctypes.byref(msg))
                    W.user32.DispatchMessageW(ctypes.byref(msg))
                else:
                    # 提高分辨率后（见 raise_timer_resolution），这是真实的 2ms 空闲轮询
                    time.sleep(0.002)
            except Exception as exc:
                # 单条消息泵出错绝不能让整个循环停掉（否则整屏输入锁死）
                log.warning("钩子消息循环单步异常（已跳过）：%r", exc)

    def _teardown_hooks(self):
        """只卸低级钩子；**绝不碰通知窗口**。

        会话通知窗口由模块级全局持有、全进程复用，重装钩子时不能注销也不能
        销毁：以前在锁屏切到 Winlogon 安全桌面时跨桌面操作它触发过访问冲突，
        把整个进程打崩。窗口与 WTS 注册由 OS 在进程退出时统一清理。
        """
        if self._h_mouse:
            try:
                W.user32.UnhookWindowsHookEx(self._h_mouse)
            except Exception:
                pass
            self._h_mouse = None
        if self._h_key:
            try:
                W.user32.UnhookWindowsHookEx(self._h_key)
            except Exception:
                pass
            self._h_key = None
        self._notify_hwnd = None
        self._notify_class = None

    def _on_session_change(self, wparam):
        """在 Python 消息泵里处理会话通知，业务回调不进原生窗口过程。"""
        try:
            if wparam == W.WTS_SESSION_LOCK:
                self.engine.on_session_lock()
            elif wparam in (W.WTS_SESSION_UNLOCK, W.WTS_SESSION_LOGON):
                # 解锁 / 重新登录：重新确认光标可见、状态机回 local
                self.engine.on_session_unlock()
        except Exception as exc:
            log.warning("会话通知回调出错：%r", exc)

    def _setup_session_notify(self, hmod):
        """建（或复用）隐藏顶层窗口，注册会话锁定/解锁/登录通知。

        全进程只做一次：窗口类的 WNDPROC 只在首次注册时记下地址，重复建窗
        既浪费句柄又容易在线程切换后把消息投到已死线程的队列。锁内完成。
        """
        global _NOTIFY_HWND, _NOTIFY_TID, _CLASS_REGISTERED
        if W.wtsapi32 is None:
            log.warning("wtsapi32 不可用，不监听锁屏/解锁事件")
            return
        with _NOTIFY_LOCK:
            try:
                tid = W.kernel32.GetCurrentThreadId()
                if (_NOTIFY_HWND and _NOTIFY_TID == tid
                        and W.user32.IsWindow(_NOTIFY_HWND)):
                    self._notify_hwnd = _NOTIFY_HWND
                    self._notify_class = _NOTIFY_CLASS
                    return                       # 同线程重装：直接复用
                if not _CLASS_REGISTERED:
                    wc = W.WNDCLASSEXW()
                    wc.cbSize = ctypes.sizeof(W.WNDCLASSEXW)
                    wc.lpfnWndProc = _SESSION_WNDPROC   # 模块级 thunk，永不 GC
                    wc.hInstance = hmod
                    # 类名必须真的写进结构体：漏掉时 RegisterClassExW 返回 87，
                    # 后面的窗口 / 注册通知全都不会执行。
                    wc.lpszClassName = _NOTIFY_CLASS
                    atom = W.user32.RegisterClassExW(ctypes.byref(wc))
                    if not atom:
                        err = ctypes.get_last_error()
                        if err != 0 and err != 1410:  # 1410=类已存在，可继续
                            log.warning("注册通知窗口类失败，错误码 %s", err)
                            return
                    _CLASS_REGISTERED = True
                # 隐藏顶层窗口（WS_EX_TOOLWINDOW | WS_POPUP），不用 message-only：
                # 后者在部分系统上收不到 WM_WTSSESSION_CHANGE。
                hwnd = W.user32.CreateWindowExW(
                    W.WS_EX_TOOLWINDOW, _NOTIFY_CLASS, _NOTIFY_CLASS, W.WS_POPUP,
                    0, 0, 0, 0,
                    None, None, hmod, None)
                if not hwnd:
                    log.warning("创建通知窗口失败，错误码 %s", ctypes.get_last_error())
                    return
                if not W.wtsapi32.WTSRegisterSessionNotification(
                        hwnd, W.NOTIFY_FOR_THIS_SESSION):
                    log.warning("注册会话通知失败，错误码 %s", ctypes.get_last_error())
                    return
                _NOTIFY_HWND = hwnd
                _NOTIFY_TID = tid
                self._notify_hwnd = hwnd
                self._notify_class = _NOTIFY_CLASS
                log.info("已注册锁屏/解锁会话通知")
            except Exception as exc:
                log.warning("初始化会话通知失败：%r", exc)
                self._notify_hwnd = None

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

    def _mode_now(self) -> str:
        """钩子线程读引擎状态：只读一个字符串属性，异常时按本机处理。"""
        try:
            mode = self.engine.mode
            return mode if isinstance(mode, str) else "local"
        except Exception:
            return "local"

    def _route_key(self, vk, scan, is_up, extended, injected) -> None:
        """纯逻辑分流：决定这条键盘事件要不要交给热键观察者。"""
        ob = self.key_observer
        if ob is None:
            return
        mode = self._mode_now()
        if mode != self._last_observe_mode:
            self._last_observe_mode = mode
            # 跨屏切换/链路断开会丢 keyup，上一台可能留着「按住」或半次连击。
            # 不清的话切回来第一次双击容易被吞掉。
            reset = getattr(ob, "reset", None)
            if callable(reset):
                try:
                    reset()
                except Exception:
                    pass
        if observe_key(injected, mode):
            # 这个回调必须 O(1) 返回（只做入队），否则会被 Windows 摘掉钩子。
            try:
                ob(vk, scan, is_up, extended)
            except Exception:
                pass

    def _on_key(self, code, wparam, lparam):
        try:
            if code < 0:
                return W.user32.CallNextHookEx(None, code, wparam, lparam)
            info = ctypes.cast(lparam, ctypes.POINTER(W.KBDLLHOOKSTRUCT)).contents
            # 注入闸：注入的按键绝不能进 engine.on_key。之前没有这道闸，
            # remote_in 下每注入一个键，自己的钩子又收到一次、再注入一次
            # —— 无限自激，键打不出来、链路也被拖断。这道闸保持不变；
            # 变的只是注入键现在可以交给「纯观察」回调数连击（它不注入）。
            marked = bool(info.flags & W.LLKHF_INJECTED)
            engine_skip = W.is_injecting() or marked
            # 观察者用更窄的判定：只在「键盘」注入期间才算注入。光标守护
            # 注入鼠标移动时若用进程级 is_injecting()，会误吞用户在 local
            # 模式下真按的那两下 Ctrl。
            observed_injected = marked or W.is_injecting_key()
            # 只有 KEYUP / SYSKEYUP 才算"抬起"；此前把 KEYDOWN 也算成抬起，
            # 导致远控时只发抬起、对端打不出字。
            is_up = int(wparam) in (W.WM_KEYUP, W.WM_SYSKEYUP)
            extended = bool(info.flags & 0x01)
            vk, scan = int(info.vkCode), int(info.scanCode)
            self._route_key(vk, scan, is_up, extended, observed_injected)
            if engine_skip:
                return W.user32.CallNextHookEx(None, code, wparam, lparam)
            if self.engine.on_key(vk, scan, is_up, extended):
                return 1
            return W.user32.CallNextHookEx(None, code, wparam, lparam)
        except Exception:
            return W.user32.CallNextHookEx(None, code, wparam, lparam)
