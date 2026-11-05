"""Win32 底层封装：全局钩子、输入注入、光标与显示器几何。

全部用标准库 ctypes 实现，不依赖 pywin32。
"""

import ctypes
from ctypes import wintypes as w

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:
    shcore = ctypes.WinDLL("shcore", use_last_error=True)
except OSError:  # 老系统没有
    shcore = None

ULONG_PTR = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t

# 钩子类型
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14

# 窗口消息
WM_QUIT = 0x0012
PM_REMOVE = 0x0001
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
    _fields_ = [("x", w.LONG), ("y", w.LONG)]


class RECT(ctypes.Structure):
    _fields_ = [("left", w.LONG), ("top", w.LONG), ("right", w.LONG), ("bottom", w.LONG)]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hWnd", w.HWND),
        ("message", w.UINT),
        ("wParam", w.WPARAM),
        ("lParam", w.LPARAM),
        ("time", w.DWORD),
        ("pt", POINT),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", POINT),
        ("mouseData", w.DWORD),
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
user32.EnumDisplayMonitors.argtypes = [w.HDC, ctypes.POINTER(RECT), MONITORENUMPROC, w.LPARAM]
user32.EnumDisplayMonitors.restype = w.BOOL
user32.GetMonitorInfoW.argtypes = [w.HANDLE, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = w.BOOL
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


def is_injecting() -> bool:
    return _INJECT_DEPTH[0] > 0


def _send_input(inp) -> bool:
    _INJECT_DEPTH[0] += 1
    try:
        return user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)) == 1
    finally:
        _INJECT_DEPTH[0] -= 1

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


# ------- 光标可见性 & 会话锁定/解锁通知 -------
# 锁屏切到 Winlogon 安全桌面再切回默认桌面时，Windows 内部的 ShowCursor
# 引用计数可能停在 ≤0（光标画不出来，但 SetCursorPos 仍在动坐标），
# 表现就是"鼠标能动但看不见箭头"。需要在解锁时主动 ShowCursor(TRUE) 补正。

user32.ShowCursor.argtypes = [w.BOOL]
user32.ShowCursor.restype = ctypes.c_int


def show_cursor(show: bool) -> int:
    """显示/隐藏光标（ShowCursor 增减内部引用计数），返回调用后的计数值。

    解锁后通常连续调用 2~4 次 show_cursor(True) 把计数补回正数。
    """
    return int(user32.ShowCursor(bool(show)))


# WM_WTSSESSION_CHANGE：锁屏/解锁时由系统发到注册过的窗口
WM_WTSSESSION_CHANGE = 0x02B1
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
