"""日志：控制台 + 文件，同时记录连接状态变化（这是 MWB 最缺的东西）。"""

import logging
import os
import sys
import threading
import time
from datetime import datetime

_LOGGER = None
_LOCK = threading.Lock()

_FMT = "%(asctime)s %(levelname)-7s %(message)s"


def _attach_console(log: logging.Logger) -> None:
    if getattr(log, "_mwbpy_console", False):
        return
    if sys.stdout is None:  # GUI/窗口化程序没有控制台流
        return
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(logging.Formatter(_FMT, "%H:%M:%S"))
    log.addHandler(sh)
    log._mwbpy_console = True


def _open_handler(log_dir: str):
    """打开日志文件，返回 (FileHandler, 路径)。

    旧实例关闭后句柄可能还没释放、或同步盘短暂独占，主文件名会被占用，
    因此先重试；仍失败就改用带进程号的备用文件。任何情况下都不抛异常，
    绝不让日志问题导致整个程序无法启动。
    """
    os.makedirs(log_dir, exist_ok=True)
    primary = os.path.join(log_dir, f"mwbpy-{datetime.now():%Y%m%d}.log")
    for _ in range(6):
        try:
            return logging.FileHandler(primary, encoding="utf-8"), primary
        except PermissionError:
            time.sleep(0.2)
    fallback = os.path.join(
        log_dir, f"mwbpy-{datetime.now():%Y%m%d}-pid{os.getpid()}.log"
    )
    try:
        return logging.FileHandler(fallback, encoding="utf-8"), fallback
    except OSError:
        return None, None


def _attach_file(log: logging.Logger, log_dir: str) -> None:
    if getattr(log, "_mwbpy_file", False):
        return
    fh, path = _open_handler(log_dir)
    if fh is None:
        # 备用文件也打不开：只保留控制台日志，程序继续运行
        return
    fh.setFormatter(logging.Formatter(_FMT, "%H:%M:%S"))
    log.addHandler(fh)
    log._mwbpy_file = True
    log.info("日志文件：%s", path)


def setup(level: str = "INFO", log_dir: str = "") -> logging.Logger:
    """初始化日志。

    可重复调用：先前若只挂了控制台（某些模块导入时就取了 logger），
    后面再带着 log_dir 调用一次，仍然会把文件日志补上。
    """
    global _LOGGER
    log = logging.getLogger("mwbpy")
    with _LOCK:
        log.setLevel(getattr(logging, level.upper(), logging.INFO))
        _attach_console(log)
        if log_dir:
            _attach_file(log, log_dir)
        _LOGGER = log
        return log


def get_logger() -> logging.Logger:
    global _LOGGER
    if _LOGGER is None:
        return setup()
    return _LOGGER
