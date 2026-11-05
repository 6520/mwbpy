"""探针：装低级鼠标钩子，滚一下滚轮，打印 mouseData 原始值。

用法：python probe_wheel.py
运行后 5 秒内随便滚几下滚轮，看打印的 mouseData / delta 值。
"""
import ctypes
import time
from ctypes import wintypes as w

user32 = ctypes.WinDLL("user32", use_last_error=True")
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True")

WM_MOUSEWHEEL = 0x020A
WH_MOUSE_LL = 14
WM_QUIT = 0x0012
PM_REMOVE = 0x0001


class POINT(ctypes.Structure):
    _fields_ = [("x", w.LONG), ("y", w.LONG)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", POINT),
        ("mouseData", w.DWORD),
        ("flags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hWnd", w.HWND),
        ("message", w.UINT),
        ("wParam", w.WPARAM),
        ("lParam", w.LPARAM),
        ("time", w.DWORD),
        ("pt", POINT),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, w.WPARAM, w.LPARAM)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, w.HINSTANCE, w.DWORD]
user32.SetWindowsHookExW.restype = w.HHANDLE
user32.UnhookWindowsHookEx.argtypes = [w.HHANDLE]
user32.CallNextHookEx.argtypes = [w.HHANDLE, ctypes.c_int, w.WPARAM, w.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.PeekMessageW.argtypes = [ctypes.POINTER(MSG), w.HWND, w.UINT, w.UINT, w.UINT]


def on_mouse(code, wparam, lparam):
    if code >= 0 and wparam == WM_MOUSEWHEEL:
        info = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
        md = info.mouseData
        hi = (md >> 16) & 0xFFFF
        delta_signed = ctypes.c_short(hi).value
        print(f"  mouseData=0x{md:08x}  hi16=0x{hi:04x} ({hi})  signed={delta_signed}  "
              f"*120={delta_signed*120}")
    return user32.CallNextHookEx(None, code, wparam, lparam)


proc = HOOKPROC(on_mouse)
hmod = kernel32.GetModuleHandleW(None)
h = user32.SetWindowsHookExW(WH_MOUSE_LL, proc, hmod, 0)
if not h:
    raise SystemExit(f"钩子安装失败 err={ctypes.get_last_error()}")

print("钩子已挂，5 秒内滚几下滚轮……")
msg = MSG()
t0 = time.time()
while time.time() - t0 < 5:
    while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
        pass
    time.sleep(0.002)
user32.UnhookWindowsHookEx(h)
print("探针结束。")
