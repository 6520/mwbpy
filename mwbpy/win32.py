"""Win32 底层封装：全局钩子、输入注入、光标与显示器几何。

全部用标准库 ctypes 实现，不依赖 pywin32。
"""

import ctypes
from ctypes import wintypes as w
import os
import faulthandler
import threading

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:
    shcore = ctypes.WinDLL("shcore", use_last_error=True)
except OSError:  # 老系统没有
    shcore = None

ULONG_PTR = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t


def enable_fault_log(log_dir: str) -> None:
    """安装【非致命】的崩溃日志：未捕获异常写到 logs/crash.log，但【不终止进程】。

    早期版本曾用 faulthandler.enable() 把 C 级访问冲突落盘。但 faulthandler 的 C 级
    异常处理器会抢在 Python try 之前拦截访问冲突，打印后**直接退出进程**——
    这把钩子线程"偶发原生异常 → try 捕获 → 自愈重装"的机制彻底架空，导致锁屏 /
    退出时一次无伤大雅的访问冲突（窗口句柄在桌面切换期间失效）被升级成"进程硬崩"。

    现改为 sys/threading excepthook：既保留诊断（crash.log 仍可定位），又让钩子
    线程的 try 自愈重新生效——原生异常不再击垮整个进程。
    """
    try:
        import sys as _sys
        import traceback as _tb
        import time as _time
        os.makedirs(log_dir, exist_ok=True)
        path = os.path.join(log_dir, "crash.log")
        _fh = open(path, "a", encoding="utf-8", buffering=1)

        def _write(exc_type, exc_val, exc_tb):
            try:
                _fh.write("\n--- %s ---\n" % _time.strftime("%Y-%m-%d %H:%M:%S"))
                _tb.print_exception(exc_type, exc_val, exc_tb, file=_fh)
                _fh.flush()
            except Exception:
                pass

        _sys.excepthook = _write
        try:
            import threading as _th
            _th.excepthook = lambda args: _write(
                args.exc_type, args.exc_value, args.exc_traceback)
        except Exception:
            pass
    except Exception:
        pass


# 消息专用窗口：替代顶层窗口收 WTS 通知。它属于本线程桌面、永不显示，
# 不会在锁屏（切到 Winlogon 安全桌面）时变成跨桌面野指针，从而避免
# DestroyWindow / PeekMessage 触发访问冲突。
HWND_MESSAGE = -3


def _lazy_desktop_apis():
    """声明锁屏检测所需的 user32 函数签名（懒初始化，失败不影响其它功能）。"""
    try:
        user32.OpenInputDesktop.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        user32.OpenInputDesktop.restype = w.HANDLE
        user32.CloseDesktop.argtypes = [w.HANDLE]
        user32.CloseDesktop.restype = w.BOOL
        user32.GetUserObjectInformationW.argtypes = [
            w.HANDLE, w.INT, w.LPVOID, w.DWORD,
            ctypes.POINTER(w.DWORD)]
        user32.GetUserObjectInformationW.restype = w.BOOL
    except Exception:
        pass


def is_session_locked() -> bool:
    """当前是否处于锁屏安全桌面（Winlogon）。

    用 OpenInputDesktop 取得输入桌面名：Default=未锁屏，Winlogon=已锁屏。
    作为锁屏检测的兜底（WTS 通知窗口是主路径）。保守策略：只有能确认识别出
    Winlogon 桌面才判定锁屏，其余一律视为未锁，避免误判把控制权踢回本地。
    """
    try:
        _lazy_desktop_apis()
        h = user32.OpenInputDesktop(0, False, 0x0001)  # dwFlags=0, DESKTOP_READ
        if not h or h == 0:
            return False
        try:
            buf = ctypes.create_unicode_buffer(256)
            needed = w.DWORD()
            if user32.GetUserObjectInformationW(
                    h, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
                name = (buf.value or "").lower()
            else:
                name = ""
        finally:
            try:
                user32.CloseDesktop(h)
            except Exception:
                pass
        # 只有明确定为 Winlogon 才判锁屏；Default/未知一律未锁（保守，避免误判）
        return name == "winlogon"
    except Exception:
        return False

# 钩子类型
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14

# 窗口消息
WM_QUIT = 0x0012
PM_REMOVE = 0x0001

# 窗口样式（用于会话通知窗口：隐藏顶层窗口，能收到 WM_WTSSESSION_CHANGE）
WS_POPUP = 0x80000000
WS_EX_TOOLWINDOW = 0x00000080
# 控制台事件：关窗口 / Ctrl+C / Ctrl+Break / 注销 / 关机
CTRL_C_EVENT = 0
CTRL_BREAK_EVENT = 1
CTRL_CLOSE_EVENT = 2
CTRL_LOGOFF_EVENT = 5
CTRL_SHUTDOWN_EVENT = 6
# 钩子结构里的 flags 位：用来识别"这条事件是自己注入的"
LLMHF_INJECTED = 0x00000001
LLKHF_INJECTED = 0x00000010
LLKHF_EXTENDED = 0x00000001
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_XBUTTONDOWN = 0x020B
WM_XBUTTONUP = 0x020C
WM_MOUSEHWHEEL = 0x020E

# 系统度量
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# 注入标志
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008

XBUTTON1 = 0x0001
XBUTTON2 = 0x0002


class POINT(ctypes.Structure):
    _fields_ = [("x", w.LONG), ("y", w.LONG)]#屏幕绝对坐标


class RECT(ctypes.Structure):
    _fields_ = [("left", w.LONG), ("top", w.LONG), ("right", w.LONG), ("bottom", w.LONG)]
    #上下左右边界

class MSG(ctypes.Structure):
    _fields_ = [
        ("hWnd", w.HWND),       #接受消息
        ("message", w.UINT),    #消息标识
        ("wParam", w.WPARAM),   #消息附加信息
        ("lParam", w.LPARAM),   
        ("time", w.DWORD),  #消息发生时间
        ("pt", POINT),      #消息发生时的光标坐标
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", POINT),              #光标屏幕坐标
        ("mouseData", w.DWORD),     #鼠标按钮状态
        ("flags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", w.DWORD),
        ("scanCode", w.DWORD),
        ("flags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", w.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", w.DWORD),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", w.LONG),
        ("dy", w.LONG),
        ("mouseData", w.DWORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", w.WORD),
        ("wScan", w.WORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", w.DWORD), ("wParamL", w.WORD), ("wParamH", w.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", w.DWORD), ("u", _INPUTUNION)]


HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, w.WPARAM, w.LPARAM)
MONITORENUMPROC = ctypes.WINFUNCTYPE(w.BOOL, w.HANDLE, w.HANDLE, ctypes.POINTER(RECT), w.LPARAM)
# 控制台事件回调：Ctrl+C / Ctrl+Break / 点窗口 X / 注销 / 关机
PHANDLER_ROUTINE = ctypes.WINFUNCTYPE(w.BOOL, w.DWORD)

# 函数签名
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, w.HINSTANCE, w.DWORD]
user32.SetWindowsHookExW.restype = w.HANDLE
user32.UnhookWindowsHookEx.argtypes = [w.HANDLE]
user32.UnhookWindowsHookEx.restype = w.BOOL
user32.CallNextHookEx.argtypes = [w.HANDLE, ctypes.c_int, w.WPARAM, w.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), w.HWND, w.UINT, w.UINT]
user32.GetMessageW.restype = w.INT
user32.PeekMessageW.argtypes = [ctypes.POINTER(MSG), w.HWND, w.UINT, w.UINT, w.UINT]
user32.PeekMessageW.restype = w.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.PostThreadMessageW.argtypes = [w.DWORD, w.UINT, w.WPARAM, w.LPARAM]
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SendInput.argtypes = [w.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = w.UINT
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
# 钩子线程复用会话通知窗口前要判断句柄是否仍有效。不显式声明时 ctypes 会把
# HWND 当 32 位 int 传，64 位下高位被截断 → 永远判成无效、每轮重装都新建窗口。
user32.IsWindow.argtypes = [w.HWND]
user32.IsWindow.restype = w.BOOL
user32.EnumDisplayMonitors.argtypes = [w.HDC, ctypes.POINTER(RECT), MONITORENUMPROC, w.LPARAM]
user32.EnumDisplayMonitors.restype = w.BOOL
user32.GetMonitorInfoW.argtypes = [w.HANDLE, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = w.BOOL
user32.MonitorFromPoint.argtypes = [POINT, w.DWORD]
user32.MonitorFromPoint.restype = w.HANDLE
if shcore is not None:
    shcore.GetDpiForMonitor.argtypes = [w.HANDLE, ctypes.c_int,
                                        ctypes.POINTER(ctypes.c_uint),
                                        ctypes.POINTER(ctypes.c_uint)]
    shcore.GetDpiForMonitor.restype = ctypes.c_long
user32.MapVirtualKeyW.argtypes = [w.UINT, w.UINT]
user32.MapVirtualKeyW.restype = w.UINT
kernel32.GetCurrentThreadId.restype = w.DWORD
kernel32.GetModuleHandleW.argtypes = [w.LPCWSTR]
kernel32.GetModuleHandleW.restype = w.HMODULE
kernel32.SetConsoleCtrlHandler.argtypes = [PHANDLER_ROUTINE, w.BOOL]
kernel32.SetConsoleCtrlHandler.restype = w.BOOL


def enable_dpi_awareness() -> bool:
    """让坐标与物理像素一致，避免缩放后边缘判定偏移。"""
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == -4
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return True
    except AttributeError:
        pass
    try:
        if shcore is not None and shcore.SetProcessDpiAwareness(2) == 0:
            return True
    except Exception:
        pass
    return False


def get_system_dpi() -> float:
    """系统主显示器 DPI（GUI 用于设置 tk scaling，高分屏下控件不显小）。"""
    try:
        dpi = user32.GetDpiForSystem()
        if dpi:
            return float(dpi)
    except AttributeError:
        pass
    try:
        hdc = user32.GetDC(0)
        try:
            return float(user32.GetDeviceCaps(hdc, 88))  # LOGPIXELSX
        finally:
            user32.ReleaseDC(0, hdc)
    except Exception:
        return 96.0
    return 96.0


def get_mouse_speed() -> int:
    """当前系统「鼠标速度」档位（SPI_GETMOUSESPEED，1-20，默认 10）。

    跨机转发位移时，对端按它自己的档位换算位移；两台档位不同会导致手感差异，
    因此握手时把本机档位带给对端、在缩放系数里再除回来。默认都为 10 → 比值为 1.0。
    """
    try:
        user32.SystemParametersInfoW.argtypes = [w.UINT, w.UINT, ctypes.POINTER(w.DWORD), w.UINT]
        user32.SystemParametersInfoW.restype = w.BOOL
        val = w.DWORD()
        if user32.SystemParametersInfoW(0x0070, 0, ctypes.byref(val), 0):  # SPI_GETMOUSESPEED
            return int(val.value)
    except Exception:
        pass
    return 10


def raise_timer_resolution():
    """把系统定时器分辨率提到 1ms。

    Windows 默认定时器颗粒度是 ~15.6ms，time.sleep(0.004) 会被取整成 15~16ms；
    位移合批如果按这个节奏发，对面光标就是 ~16ms 一跳，看起来"一顿一顿"。
    调成 1ms 后 sleep(0.004) 才是真的 4ms（某些程序已经提过分辨率时，此调用无副作用）。
    """
    try:
        winmm = ctypes.WinDLL("winmm", use_last_error=True)
        winmm.timeBeginPeriod.argtypes = [w.UINT]
        winmm.timeBeginPeriod.restype = w.UINT
        # 成功返回 TIMERR_NOERROR=0，失败返回 TIMERR_NOCANDO=97
        return winmm.timeBeginPeriod(1) == 0
    except Exception:
        return False


def hide_console():
    """隐藏自己的控制台窗口（GUI 模式用）。非控制台程序或无窗口时无副作用。"""
    try:
        hwnd = kernel32.GetConsoleWindow()
        if hwnd:
            user32.ShowWindow(hwnd, 0)  # SW_HIDE
    except Exception:
        pass


_SINGLE_INSTANCE_HANDLE = None
_ERROR_ALREADY_EXISTS = 183


def acquire_single_instance(name):
    """创建命名互斥体实现单实例。

    返回 True=本实例拿到锁、可继续运行；False=已有实例持有同名互斥体、
    本实例应直接退出。句柄在进程存活期间保持，进程退出后由系统自动释放，
    不依赖文件或同步盘，判活即时可靠。
    """
    global _SINGLE_INSTANCE_HANDLE
    try:
        kernel32.CreateMutexW.restype = w.HANDLE
        kernel32.CreateMutexW.argtypes = [w.LPCVOID, w.BOOL, w.LPCWSTR]
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            # 极端情况下拿不到句柄：不阻断启动，避免把程序彻底锁死
            return True
        _SINGLE_INSTANCE_HANDLE = handle
        return ctypes.get_last_error() != _ERROR_ALREADY_EXISTS
    except Exception:
        return True


def bring_window_to_front(title):
    """按标题找到窗口并恢复、前置（含最小化到托盘的隐藏窗口）。找不到返回 False。"""
    try:
        user32.FindWindowW.restype = w.HWND
        user32.FindWindowW.argtypes = [w.LPCWSTR, w.LPCWSTR]
        hwnd = user32.FindWindowW(None, title)
        if not hwnd:
            return False
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def get_local_ips():
    """本机 IPv4 列表：UDP 探路法取默认出口 IP + 主机名解析兜底，去重排序。"""
    import ipaddress

    ips, seen = [], set()

    def add(ip):
        try:
            ip = ipaddress.ip_address(ip.strip())
        except ValueError:
            return
        if ip.version != 4 or ip.is_loopback or ip.is_link_local:
            return
        key = str(ip)
        if key not in seen:
            seen.add(key)
            ips.append(key)

    try:  # 默认出口 IP（不真正发包）
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            add(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass
    try:
        import socket
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            add(ip)
    except Exception:
        pass

    def rank(ip):
        return 0 if ip.startswith(("192.168.", "10.", "172.")) else 1

    return sorted(ips, key=lambda ip: (rank(ip), ip))


def get_cursor_pos():
    p = POINT()
    if not user32.GetCursorPos(ctypes.byref(p)):
        return None
    return (p.x, p.y)


def set_cursor_pos(x: int, y: int) -> bool:
    return bool(user32.SetCursorPos(int(x), int(y)))


def virtual_screen():
    """返回 (left, top, width, height)。"""
    return (
        user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CYVIRTUALSCREEN),
    )


def list_monitors():
    out = []

    def _cb(hmon, hdc, lprc, data):
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            out.append((r.left, r.top, r.right, r.bottom))
        return True

    proc = MONITORENUMPROC(_cb)
    user32.EnumDisplayMonitors(None, None, proc, 0)
    return out


def enum_key_name(vk: int) -> str:
    return f"VK_{vk:#04x}"


# ------- 输入注入 -------

# 注入期间置位：钩子看到这个标记就直接放行。
# 系统给的 LLKHF_INJECTED / LLMHF_INJECTED 偶尔不可靠，这里是最后一道闸，
# 防止"自己注入 → 自己钩子收到 → 再注入"的无限自激。
_INJECT_DEPTH = [0]
_INJECT_KEY_DEPTH = [0]      # 只数键盘注入，鼠标注入不该污染键盘事件判定


def is_injecting() -> bool:
    return _INJECT_DEPTH[0] > 0


def is_injecting_key() -> bool:
    """当前是否正在注入键盘事件。

    光标守护会周期性注入一次鼠标移动；若用进程级的 is_injecting() 判断
    键盘事件，恰好撞上那几毫秒就会把用户自己按的 Ctrl 当成注入键丢掉。
    """
    return _INJECT_KEY_DEPTH[0] > 0


def _send_input(inp) -> bool:
    _INJECT_DEPTH[0] += 1
    is_key = (getattr(inp, "type", INPUT_MOUSE) == INPUT_KEYBOARD)
    if is_key:
        _INJECT_KEY_DEPTH[0] += 1
    try:
        return user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)) == 1
    finally:
        _INJECT_DEPTH[0] -= 1
        if is_key:
            _INJECT_KEY_DEPTH[0] -= 1

_BUTTON_FLAGS = {
    1: (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    2: (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    3: (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    4: (MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP),
    5: (MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP),
}

_XBUTTON_DATA = {4: XBUTTON1, 5: XBUTTON2}


def inject_button(idx: int, down: bool) -> bool:
    flags = _BUTTON_FLAGS.get(idx)
    if not flags:
        return False
    f = flags[0] if down else flags[1]
    data = _XBUTTON_DATA.get(idx, 0) if idx >= 4 else 0
    inp = INPUT(type=INPUT_MOUSE)
    inp.u.mi = MOUSEINPUT(0, 0, data, f, 0, 0)
    return _send_input(inp)


def inject_wheel(delta: int, horizontal: bool = False) -> bool:
    inp = INPUT(type=INPUT_MOUSE)
    flags = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
    inp.u.mi = MOUSEINPUT(0, 0, delta & 0xFFFFFFFF, flags, 0, 0)
    return _send_input(inp)


def inject_relative_move(dx: int, dy: int) -> bool:
    inp = INPUT(type=INPUT_MOUSE)
    inp.u.mi = MOUSEINPUT(int(dx), int(dy), 0, MOUSEEVENTF_MOVE, 0, 0)
    return _send_input(inp)


def inject_key(scan: int, vk: int, is_up: bool, extended: bool) -> bool:
    flags = 0
    if is_up:
        flags |= KEYEVENTF_KEYUP
    if extended:
        flags |= KEYEVENTF_EXTENDEDKEY
    # 右Shift(0xA1)：扫描码0x36注入在部分系统下被误判为扩展键而整个失效，
    # 改用虚拟键码注入并清掉扩展标志；左Shift正常，保持原路径不动
    if vk == 0xA1:
        flags &= ~KEYEVENTF_EXTENDEDKEY
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.u.ki = KEYBDINPUT(0xA1, 0, flags, 0, 0)
        return _send_input(inp)
    # 有硬件扫描码就按扫描码注入（最贴近真实按键）；没有就退回虚拟键码，
    # 否则 wScan=0 等于什么都没注入（对端自然打不出字）。
    if scan:
        flags |= KEYEVENTF_SCANCODE
        wvk = 0
    else:
        wvk = int(vk)
    inp = INPUT(type=INPUT_KEYBOARD)
    inp.u.ki = KEYBDINPUT(wvk, int(scan), flags, 0, 0)
    return _send_input(inp)


_MUTEX_HANDLE = None


def single_instance(name: str = "Local\\MWBpy_single_instance") -> bool:
    """防止同一台机器同时跑两个实例（第二个会抢端口、抢钩子，现象就是"连上又断"）。"""
    global _MUTEX_HANDLE
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    h = kernel32.CreateMutexW(None, False, name)
    err = ctypes.get_last_error()
    _MUTEX_HANDLE = h
    if err == 183:  # ERROR_ALREADY_EXISTS
        return False
    return True


def is_elevated() -> bool:
    """当前进程是否以管理员（高完整性级别）运行。"""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def shell_runas(file: str, params: str = "") -> bool:
    """以管理员身份启动程序（弹一次 UAC 确认）。返回是否成功发起。

    用户在 UAC 框点"否"时返回 False；成功仅代表系统受理了启动请求。
    """
    try:
        r = ctypes.windll.shell32.ShellExecuteW(None, "runas", file, params, None, 0)
        return int(r) > 32
    except Exception:
        return False


def wait_pid_exit(pid: int, timeout: float = 8.0) -> bool:
    """阻塞等待指定进程退出（最多 timeout 秒）。进程已不存在视为已退出。

    返回 True=已退出（或等到超时前退出），False=超时仍在运行。
    管理员模式重启用：新实例先等旧实例退出，再占单实例互斥体。
    """
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    SYNCHRONIZE = 0x00100000
    h = k32.OpenProcess(SYNCHRONIZE, False, int(pid))
    if not h:
        return True
    try:
        k32.WaitForSingleObject.restype = ctypes.c_uint32
        # WAIT_OBJECT_0(0)=已退出；WAIT_TIMEOUT(0x102)=超时仍活着
        return k32.WaitForSingleObject(ctypes.c_void_p(h), int(timeout * 1000)) == 0
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


# ------- 光标可见性 & 会话锁定/解锁通知 -------
# 关键事实（本机实测过）：ShowCursor 的内部显示计数是「每线程一份」的。
#   A 线程 ShowCursor(FALSE) -> -1，B 线程 ShowCursor(TRUE) -> 1，
#   两者互不影响，系统 GetCursorInfo 的 flags 全程没变。
# 而且它只影响调用线程创建的窗口，所以在钩子/网络线程里循环
# ShowCursor(TRUE) 根本补不回"锁屏后隐形的系统光标"。
#
# 锁屏/开机后光标停在不绘制状态，Windows 要等一次真正经过输入栈的鼠标事件
# 才解除抑制 / 触发 WM_SETCURSOR 重画箭头。remote_in 全程只用 SetCursorPos
# 改坐标（不产生输入事件），所以光标会一直隐形，直到有人动一下本机物理鼠标。
# 正确做法：用 GetCursorInfo 读系统真实状态，必要时注入一次 1 像素往返移动。

user32.ShowCursor.argtypes = [w.BOOL]
user32.ShowCursor.restype = ctypes.c_int

CURSOR_SHOWING = 0x00000001
CURSOR_SUPPRESSED = 0x00000002  # Win8+：系统认为当前是触摸/笔输入，主动不画光标


class CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", w.DWORD),
        ("flags", w.DWORD),
        ("hCursor", w.HANDLE),
        ("ptScreenPos", POINT),
    ]


user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
user32.GetCursorInfo.restype = w.BOOL


def cursor_state():
    """返回 (visible, flags)；visible=None 表示查询失败。

    flags & CURSOR_SHOWING 才是系统当前是否真的在画光标（全局状态）。
    """
    ci = CURSORINFO()
    ci.cbSize = ctypes.sizeof(CURSORINFO)
    if not user32.GetCursorInfo(ctypes.byref(ci)):
        return None, 0
    return bool(ci.flags & CURSOR_SHOWING), int(ci.flags)


def show_cursor(show: bool) -> int:
    """显示/隐藏光标（增减**本线程**的显示计数），返回调用后的计数值。

    只用于本线程自己隐藏/显示光标；不要拿它修系统级的光标隐形。
    """
    return int(user32.ShowCursor(bool(show)))


def wake_cursor() -> bool:
    """注入一次真实的鼠标移动，把系统光标唤醒，并把坐标放回原处。

    注入事件带 LLMHF_INJECTED，钩子会直接放行，不会进入引擎的抢回判定；
    相对位移会经过鼠标加速，所以最后用 SetCursorPos 显式复位。
    """
    p = POINT()
    if not user32.GetCursorPos(ctypes.byref(p)):
        return False
    for dx, dy in ((1, 0), (-1, 0)):
        inp = INPUT(type=INPUT_MOUSE)
        inp.u.mi = MOUSEINPUT(dx, dy, 0, MOUSEEVENTF_MOVE, 0, 0)
        _send_input(inp)
    user32.SetCursorPos(p.x, p.y)
    return True


# WM_WTSSESSION_CHANGE：锁屏/解锁/登录时由系统发到注册过的窗口
WM_WTSSESSION_CHANGE = 0x02B1
WTS_SESSION_LOGON = 0x5
WTS_SESSION_LOCK = 0x7
WTS_SESSION_UNLOCK = 0x8
NOTIFY_FOR_THIS_SESSION = 0

# message-only 窗口父句柄：不占任务栏、不可见、不接收用户输入
HWND_MESSAGE = ctypes.c_void_p(-3).value

# 动态加载 wtsapi32（Vista+ 都有）
try:
    wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
    wtsapi32.WTSRegisterSessionNotification.argtypes = [w.HWND, w.DWORD]
    wtsapi32.WTSRegisterSessionNotification.restype = w.BOOL
    wtsapi32.WTSUnRegisterSessionNotification.argtypes = [w.HWND]
    wtsapi32.WTSUnRegisterSessionNotification.restype = w.BOOL
except OSError:
    wtsapi32 = None

# 窗口过程类型（message-only 窗口用）
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", w.UINT),
        ("style", w.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", w.INT),
        ("cbWndExtra", w.INT),
        ("hInstance", w.HINSTANCE),
        ("hIcon", w.HICON),
        ("hCursor", w.HANDLE),
        ("hbrBackground", w.HANDLE),
        ("lpszMenuName", w.LPCWSTR),
        ("lpszClassName", w.LPCWSTR),
        ("hIconSm", w.HICON),
    ]


user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = w.ATOM
user32.CreateWindowExW.argtypes = [
    w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
    w.INT, w.INT, w.INT, w.INT,
    w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID,
]
user32.CreateWindowExW.restype = w.HWND
user32.DefWindowProcW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.DestroyWindow.argtypes = [w.HWND]
user32.DestroyWindow.restype = w.BOOL

# ========== Raw Input：物理鼠标增量（解决光标被屏幕边缘夹住时拿不到位移） ==========
_RID_INPUT = 0x10000003
_WM_INPUT = 0x00FF
_RIM_TYPEMOUSE = 0

_raw_lock = threading.Lock()
_raw_dx = 0
_raw_dy = 0
# 独立的「只累加、从不清零」总量计数器：诊断用。
# 引擎用 take_raw_delta 取走消费，若诊断也用同一累加器就会互相抢数据
# （这就是旧版诊断 K_real 虚增 10~20 倍的根因：引擎转发线程把微动抢走了大半）。
# _raw_tot_all  含注入事件；_raw_tot_phys 只数物理设备（hDevice != 0，SendInput 注入为 0）。
_raw_tot_all = [0, 0]
_raw_tot_phys = [0, 0]
_raw_dev_stats = {}   # hDevice -> [事件数, 微动合计, 物理事件数]（诊断用）


class _RAWMOUSE_FLAGS(ctypes.Structure):
    """usButtonFlags + usButtonData 与 ulButtons 共享同一 4 字节（匿名联合）。"""
    _fields_ = [
        ("usButtonFlags", w.USHORT),
        ("usButtonData", w.USHORT),
    ]


class _RAWMOUSE_BUTTONS(ctypes.Union):
    _fields_ = [
        ("ulButtons", w.ULONG),
        ("flags", _RAWMOUSE_FLAGS),
    ]


class RAWMOUSE(ctypes.Structure):
    _fields_ = [
        ("usFlags", w.USHORT),
        ("u", _RAWMOUSE_BUTTONS),      # 对齐 4，usFlags 后自动补 2 字节，与 Windows 布局一致
        ("ulRawButtons", w.ULONG),
        ("lLastX", ctypes.c_long),
        ("lLastY", ctypes.c_long),
        ("ulExtraInformation", w.ULONG),
    ]


class RAWHID(ctypes.Structure):
    _fields_ = [
        ("dwSizeHid", w.ULONG),
        ("dwCount", w.ULONG),
        ("bRawData", ctypes.c_ubyte * 1),
    ]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", w.USHORT),
        ("usUsage", w.USHORT),
        ("dwFlags", w.ULONG),
        ("hwndTarget", w.HWND),
    ]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", w.ULONG),
        ("dwSize", w.ULONG),
        ("hDevice", w.HANDLE),
        ("wParam", w.WPARAM),
    ]


class _RAWUNION(ctypes.Union):
    _fields_ = [
        ("mouse", RAWMOUSE),
        ("hid", RAWHID),
    ]


class RAWINPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("header", RAWINPUTHEADER),
        ("u", _RAWUNION),
    ]


def _raw_wndproc(hwnd, msg, wp, lp):
    """隐藏窗口的消息回调：WM_INPUT 时把物理鼠标增量累加进全局变量。

    热路径优化（事件速率瞬时可达数千/秒，泵线程一旦处理不及时，
    消息队列积压溢出就会丢微动——这是"跨机快速移动偏慢"的根源）：
      - 预分配缓冲 + 单次 GetRawInputData（旧版每事件两次调用 + 每次新建缓冲）；
      - 回调内只做整型累加，任何异常吞掉，绝不让泵线程卡住。
    """
    if msg != _WM_INPUT:
        return user32.DefWindowProcW(hwnd, msg, wp, lp)
    global _raw_dx, _raw_dy
    try:
        got = w.UINT(_RAW_BUF_SIZE)
        n = user32.GetRawInputData(lp, _RID_INPUT, _RAW_BUF, ctypes.byref(got),
                                   ctypes.sizeof(RAWINPUTHEADER))
        # 成功时返回拷贝字节数（= header.dwSize）；失败/缓冲不够返回 (UINT)-1。
        # 注意 pcbSize 保持传入值不变（实测 48 与 256），不能拿它当拷贝字节数比较。
        if n and n != 0xFFFFFFFF and n >= ctypes.sizeof(RAWINPUT):
            raw = ctypes.cast(_RAW_BUF, ctypes.POINTER(RAWINPUT)).contents
            if raw.header.dwType == _RIM_TYPEMOUSE:
                mx = raw.mouse.lLastX
                my = raw.mouse.lLastY
                with _raw_lock:
                    _raw_dx += mx
                    _raw_dy += my
                    _raw_tot_all[0] += mx
                    _raw_tot_all[1] += my
                    if raw.header.hDevice:  # hDevice==0 视为注入/软件来源，不计入物理
                        _raw_tot_phys[0] += mx
                        _raw_tot_phys[1] += my
                    # 按设备句柄统计（诊断用）：暴露多设备 / hDevice 异常
                    key = raw.header.hDevice or 0
                    st = _raw_dev_stats.get(key)
                    if st is None:
                        st = _raw_dev_stats[key] = [0, 0, 0]
                    st[0] += 1              # WM_INPUT 事件数
                    st[1] += abs(mx) + abs(my)  # 微动合计
                    if raw.header.hDevice:
                        st[2] += 1          # 物理设备事件数
    except Exception:
        pass
    return user32.DefWindowProcW(hwnd, msg, wp, lp)
_RAW_WNDPROC_CB = WNDPROC(_raw_wndproc)

# 预分配的 Raw Input 读取缓冲：鼠标 RAWINPUT 固定 48 字节(x64)，256 足够
_RAW_BUF_SIZE = 256
_RAW_BUF = ctypes.create_string_buffer(_RAW_BUF_SIZE)


def start_raw_input():
    """注册 Raw Input（后台接收）并启动隐藏窗口消息循环，累计物理鼠标增量。

    窗口必须在线程内创建、同线程跑消息循环：WM_INPUT 投递到创建窗口的
    线程的消息队列，跨线程跑循环永远收不到消息。
    """

    def _worker():
        # 泵线程提到时间关键优先级：快速移动时事件率可达每秒数千，
        # 普通优先级下被引擎其他线程（钩子/界面/网络）抢占就会积压丢微动。
        # 实测（f_scan 独立进程 vs 托盘诊断同进程）：同进程竞争时快速档丢 ~2/3。
        try:
            kernel32.SetThreadPriority(kernel32.GetCurrentThread(), 15)
            # 15 = THREAD_PRIORITY_TIME_CRITICAL
        except Exception:
            pass
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = _RAW_WNDPROC_CB
        wc.lpszClassName = "MWBPyRawInputWnd"
        wc.hInstance = hinst
        if not user32.RegisterClassExW(ctypes.byref(wc)):
            return
        hwnd = user32.CreateWindowExW(0, "MWBPyRawInputWnd", "MWBPyRawInputWnd", 0,
                                      0, 0, 0, 0, None, None, hinst, None)
        if not hwnd:
            return
        rid = RAWINPUTDEVICE()
        rid.usUsagePage = 0x01          # Generic Desktop
        rid.usUsage = 0x02              # Mouse
        rid.dwFlags = 0x00000100        # RIDEV_INPUTSINK：窗口不聚焦也能收
        rid.hwndTarget = hwnd
        user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE))
        msg = MSG()
        while user32.GetMessageW(msg, None, 0, 0) > 0:
            user32.TranslateMessage(msg)
            user32.DispatchMessageW(msg)

    threading.Thread(target=_worker, name="raw-input", daemon=True).start()


def raw_devices():
    """读按设备句柄的原始输入统计快照（诊断专用）。

    返回 [(hDevice, 事件数, 微动合计, 物理事件数), ...]；hDevice=0 为注入/软件来源。
    """
    with _raw_lock:
        return [(k, v[0], v[1], v[2]) for k, v in _raw_dev_stats.items()]


def take_raw_delta():
    """取走累计的物理鼠标增量并清零（供 remote_out 合批发送）。"""
    global _raw_dx, _raw_dy
    with _raw_lock:
        dx, dy = _raw_dx, _raw_dy
        _raw_dx = _raw_dy = 0
    return dx, dy  # 结构体修复后实测：dx 右正左负、dy 上负下正，恰好是对端坐标所需符号


def peek_raw_delta():
    """查看累计的物理鼠标增量但不清零（供本机 local 模式校准鼠标灵敏度用）。"""
    global _raw_dx, _raw_dy
    with _raw_lock:
        return _raw_dx, _raw_dy


def raw_total():
    """读「只累加、从不清零」的原始微动总量（诊断专用，不影响转发）。

    返回 (all_x, all_y, phys_x, phys_y)：
      all*  含注入事件（SendInput 注入也会产生 WM_INPUT）；
      phys* 只数物理设备（hDevice != 0）。测量真实鼠标手感请用 phys。
    """
    with _raw_lock:
        return (_raw_tot_all[0], _raw_tot_all[1],
                _raw_tot_phys[0], _raw_tot_phys[1])


def dpi_for_point(x: int, y: int) -> float:
    """取坐标所在显示器的 DPI（PER_MONITOR_AWARE_V2 下各屏可能不同）。

    跨屏钉图时按「本机显示器 DPI ÷ 源 DPI」缩放，抵消两台机器分辨率 / 缩放
    不同导致的放大缩小。取不到时退回系统 DPI，再不行退回 96。
    """
    try:
        p = POINT()
        p.x = int(x)
        p.y = int(y)
        hmon = user32.MonitorFromPoint(p, 2)  # MONITOR_DEFAULTTONEAREST
        if hmon:
            d = ctypes.c_uint(0)
            rd = ctypes.c_uint(0)
            if shcore is not None and shcore.GetDpiForMonitor(
                    hmon, 0, ctypes.byref(d), ctypes.byref(rd)) == 0:
                if d.value:
                    return float(d.value)
    except Exception:
        pass
    return get_system_dpi()


