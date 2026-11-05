"""钩子闭环探针：装钩子 → 自己注入 5 像素位移 → 看钩子能不能收到。

同时验证两件事：全局钩子在这个进程/会话里有效，SendInput 注入也有效。
只会把光标移动几像素并立即还原，不影响正常使用。
"""

import ctypes
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mwbpy import win32 as W  # noqa: E402
from mwbpy.hooks import HookManager  # noqa: E402
from mwbpy.logbook import get_logger, setup  # noqa: E402


class Probe:
    def __init__(self):
        self.moves = []
        self.keys = 0
        self.injected_seen = 0

    def on_mouse_move(self, x, y):
        self.moves.append((x, y))
        if len(self.moves) > 50:
            self.moves.pop(0)
        return False

    def on_mouse_button(self, msg, data):
        return False

    def on_wheel(self, delta, horizontal=False):
        return False

    def on_key(self, vk, scan, is_up, ext):
        self.keys += 1
        return False


def main():
    setup("INFO")
    log = get_logger()
    W.enable_dpi_awareness()

    start = W.get_cursor_pos()
    log.info("起点光标：%s", start)

    probe = Probe()
    hm = HookManager(probe)
    if not hm.start():
        log.error("钩子安装失败：%s", hm.errors)
        return 1

    time.sleep(0.3)
    # 用 SendInput 注入一次相对位移，钩子必然会看到这次事件
    moved = W.inject_relative_move(5, 0)
    log.info("注入 5 像素位移：%s", "成功" if moved else "失败")
    time.sleep(0.4)
    W.set_cursor_pos(*start)  # 立刻还原
    time.sleep(0.2)
    hm.stop()

    log.info("钩子共收到 %d 次鼠标移动，键盘 %d 次", len(probe.moves), probe.keys)
    if probe.moves:
        log.info("最近坐标样本：%s", probe.moves[-3:])
    ok = len(probe.moves) > 0
    log.info("结论：%s", "钩子可用，注入可用" if ok else "钩子收不到注入事件，需排查会话或权限")
    return 0 if ok else 3


if __name__ == "__main__":
    sys.exit(main())
