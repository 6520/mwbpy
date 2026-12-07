"""命令行入口。

常用：
    python -m mwbpy --config config.json          # 按配置文件跑
    python -m mwbpy --side right --key 口令         # 监听端（等对方连入）
    python -m mwbpy --peer 192.168.1.35 --key 口令  # 连接端（主动连对方）
    python -m mwbpy --selfcheck                    # 只测钩子，3 秒后自动退出
"""

import argparse
import json
import os
import signal
import sys
import threading
import time
from datetime import datetime

from . import config as C
from . import win32 as W
from .engine import Engine
from .hooks import HookManager
from .link import Link
from .logbook import get_logger, setup


def _other_instance_alive(log_dir):
    """另一个实例是否真的还在干活：status.json 在 15 秒内更新过、且没写 exited。"""
    try:
        path = os.path.join(log_dir, "status.json")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("exited"):
            return False
        ts = data.get("updated")
        if not ts:
            return False
        t = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        return (datetime.now() - t).total_seconds() < 15
    except Exception:
        return False


def build_parser():
    p = argparse.ArgumentParser(prog="mwbpy", description="自己实现的跨机键鼠共享（工作场景）")
    p.add_argument("--config", help="配置文件路径（JSON）")
    p.add_argument("--role", choices=["listen", "connect"], help="listen=等对方连入，connect=主动连对方")
    p.add_argument("--listen-port", type=int, dest="listen_port", help="监听端口，默认 25900")
    p.add_argument("--peer", help="对方地址，形如 192.168.1.35:25900（填了就是 connect 模式）")
    p.add_argument("--key", help="共享口令，两端必须一致")
    p.add_argument("--side", choices=["left", "right", "top", "bottom"], help="鼠标从哪条边出去到对端")
    p.add_argument("--no-inject", action="store_true", help="只跑网络与状态机，不注入真实输入（测试用）")
    p.add_argument("--no-hooks", action="store_true", help="不装全局钩子（测试用）")
    p.add_argument("--log-level", dest="log_level", help="DEBUG/INFO/WARNING")
    p.add_argument("--selfcheck", action="store_true", help="自检：装钩子 3 秒统计事件后退出，不做任何注入")
    p.add_argument("--status", action="store_true", help="每 10 秒打印一行状态")
    p.add_argument("--quit", action="store_true", help="强制结束本机正在运行的 MWBpy（含挂住的残留）")
    p.add_argument("--gui", action="store_true", help="以图形界面方式运行（显示本机IP/输入对方IP连接/开机自启）")
    p.add_argument("--start-hidden", dest="start_hidden", action="store_true",
                   help="启动后隐藏到系统托盘、不弹主窗口（供开机自启使用）")
    p.add_argument("--wait-exit", dest="wait_exit", type=int, default=0,
                   help="（管理员模式重启内部使用）等待指定 PID 的旧实例退出后再继续")
    p.add_argument("--send", nargs="*", metavar="PATH",
                   help="（右键菜单内部使用）把若干文件/文件夹投进发送队列后立刻退出")
    return p


def _self_and_ancestors():
    """返回当前进程及其全部祖先的 pid 集合。

    PyInstaller 单文件 exe 是"父引导 + 子进程"两层。强制结束时若把自己的
    父引导当成目标，taskkill /T 会顺着进程树把退出进程自己也杀掉，导致补写
    全部丢失。因此枚举目标前先算出自己的整条祖先链，一并排除。
    """
    safe = {os.getpid()}
    try:
        import ctypes
        from ctypes import wintypes

        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            raise OSError("CreateToolhelp32Snapshot failed")
        parent_of = {}
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            parent_of[entry.th32ProcessID] = entry.th32ParentProcessID
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
        k32.CloseHandle(snap)

        cur = os.getpid()
        for _ in range(64):  # 向上遍历，加一个深度上限防止环
            par = parent_of.get(cur)
            if not par or par in safe:
                break
            safe.add(par)
            cur = par
    except Exception:
        # 兜底：快照失败时，至少保证父进程（PyInstaller 父引导）被排除
        try:
            safe.add(os.getppid())
        except Exception:
            pass
    return safe


def cmd_force_quit():
    """强制结束本机正在运行的 MWBpy，包括挂住的残留和 PyInstaller 父进程。"""
    import subprocess
    import traceback
    my_pid = os.getpid()
    safe_pids = _self_and_ancestors()
    targets = []
    dbg = []

    def log_dbg(msg):
        dbg.append(str(msg))

    # 1) 路径计算
    is_frozen = getattr(sys, "frozen", False)
    if is_frozen:
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    host = os.environ.get("COMPUTERNAME", "unknown")
    status_path = os.path.join(base, "logs", host, "status.json")
    log_dbg(f"frozen={is_frozen} base={base} host={host}")
    log_dbg(f"status_path={status_path} exists={os.path.exists(status_path)}")
    try:
        with open(status_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        pid = int(data.get("pid", 0))
        log_dbg(f"initial read pid={pid} safe={sorted(safe_pids)}")
        if pid and pid not in safe_pids:
            targets.append(pid)
    except Exception:
        log_dbg("initial read failed:\n" + traceback.format_exc())

    # 2) 兜底：枚举所有 mwbpy.exe，排除自己和自己的祖先（否则会误杀自己）
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq mwbpy.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=5,
        )
        log_dbg("tasklist rc=" + str(r.returncode) + " out=" + r.stdout.strip())
        for line in r.stdout.splitlines():
            parts = line.strip().strip('"').split('","')
            if len(parts) >= 2:
                try:
                    pid = int(parts[1])
                except ValueError:
                    continue
                if pid not in safe_pids and pid not in targets:
                    targets.append(pid)
    except Exception:
        log_dbg("tasklist failed:\n" + traceback.format_exc())

    log_dbg("targets=" + str(targets))
    if not targets:
        print("没有发现正在运行的 MWBpy。")
        _write_quit_debug(base, dbg)
        return 0

    killed = []
    for pid in targets:
        r = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, text=True, timeout=5)
        log_dbg(f"taskkill {pid} rc={r.returncode} out={r.stdout.strip()} err={r.stderr.strip()}")
        err = (r.stderr or "") + (r.stdout or "")
        if r.returncode == 0 or "not found" in err.lower() or "找不到" in err:
            killed.append(pid)
    print(f"已结束 {len(killed)} 个进程：{', '.join(map(str, killed))}")

    time.sleep(0.8)

    for attempt in range(3):
        try:
            with open(status_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            data["exited"] = "强制结束"
            body = json.dumps(data, ensure_ascii=False, indent=2)
            try:
                with open(status_path, "w", encoding="utf-8") as f:
                    f.write(body)
                log_dbg(f"attempt {attempt}: direct write ok")
            except OSError:
                log_dbg(f"attempt {attempt}: direct write failed, trying replace\n" + traceback.format_exc())
                tmp = status_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(body)
                os.replace(tmp, status_path)
            time.sleep(0.2)
            with open(status_path, "r", encoding="utf-8") as f:
                verify = json.load(f).get("exited")
            log_dbg(f"attempt {attempt}: verify exited={verify}")
            if verify:
                break
        except Exception:
            log_dbg(f"attempt {attempt} failed:\n" + traceback.format_exc())
            time.sleep(0.3)
    _write_quit_debug(base, dbg)
    return 0


def _write_quit_debug(base, dbg):
    """把强制结束的执行明细落盘，便于日后排障（exe 的控制台输出可能被吞）。"""
    try:
        os.makedirs(os.path.join(base, "logs"), exist_ok=True)
        p = os.path.join(base, "logs", "quit_debug.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write("\n".join(dbg))
    except Exception:
        pass



def cmd_selfcheck(duration=3.0):
    """只装钩子、不改任何输入，用于确认本机环境可用。"""
    setup("INFO")
    log = get_logger()
    W.enable_dpi_awareness()
    counts = {"move": 0, "button": 0, "wheel": 0, "key": 0}
    last = [0, 0]

    class Probe:
        def on_mouse_move(self, x, y):
            counts["move"] += 1
            last[0], last[1] = x, y
            return False

        def on_mouse_button(self, msg, data):
            counts["button"] += 1
            return False

        def on_wheel(self, delta, horizontal=False):
            counts["wheel"] += 1
            return False

        def on_key(self, vk, scan, is_up, ext):
            counts["key"] += 1
            return False

    hm = HookManager(Probe())
    ok = hm.start()
    log.info("钩子安装结果：%s", "成功" if ok else "失败")
    for e in hm.errors:
        log.error(e)
    if not ok:
        return 1
    log.info("请在 %d 秒内随便动一下鼠标、滚一下滚轮、敲几个键……", duration)
    t0 = time.time()
    while time.time() - t0 < duration:
        time.sleep(0.2)
    hm.stop()
    log.info("采集结束：移动 %d 次 / 按键 %d 次 / 滚轮 %d 次 / 键盘 %d 次，最后坐标 %s",
             counts["move"], counts["button"], counts["wheel"], counts["key"], tuple(last))
    ok_all = counts["move"] > 0 and counts["key"] > 0
    log.info("自检结论：%s", "通过" if ok_all else "未采集到完整输入，请检查是否有其他程序占用了钩子")
    # 界面构建自检：CLI 自检原本完全不碰 tkinter，曾漏掉 _build_snap_tab 把
    # wraplength 误传 .pack() 的启动期 TclError（真机一启动就退出、界面根本出不来）。
    # 这里在冻结环境里真实构建一次页签，把「界面能起来」也纳入自检。
    try:
        import tkinter as tk
        from tkinter import ttk
        from .gui import App
        root = tk.Tk()
        root.withdraw()
        try:
            nb = ttk.Notebook(root)
            stub = App.__new__(App)      # 不跑 __init__，不启核心/端口/钩子
            stub._snap = None
            stub._build_snap_tab(nb)
            root.update()
        finally:
            root.destroy()
        log.info("界面构建自检：通过（截图页可正常创建）")
    except Exception as exc:
        log.error("界面构建自检失败：%r", exc)
        return 3
    # 抓屏链路自检：把「是否出现通道错位绿色花屏」明确写进日志。换一台电脑
    # 若再出现花屏，跑一次 --selfcheck 就能看到抓屏方式 / 颜色噪声 / 是否修复。
    try:
        from . import snap as SN
        im, _rc = SN.capture_cursor_monitor_ex()
        bad, paired = SN.channel_noise(im)
        log.info("抓屏自检：build=%s 尺寸=%s 颜色噪声=%.4f/%.4f 异常=%s",
                 SN.BUILD_TAG, im.size, bad, paired, SN._is_channel_broken(im))
    except Exception as exc:
        log.warning("抓屏自检未完成（不影响其它自检结论）：%r", exc)
    # 备份索引位置自检：必须在程序所在目录，绝不能回落到备份目标目录
    # （目标常被网盘同步，长期占用的 sqlite 会一直同步失败）。
    try:
        import tempfile
        from . import backup as BK
        probe_dst = os.path.join(tempfile.gettempdir(), "mwbpy_selfcheck_dst")
        bcfg = BK.BackupConfig(src=tempfile.gettempdir(), dst=probe_dst)
        bpath = BK.index_path(bcfg)
        assert not BK._is_within(bpath, os.path.abspath(probe_dst)), \
            "索引又落回备份目标目录了"
        log.info("备份索引自检：%s（不在备份目录内）", bpath)
    except Exception as exc:
        log.error("备份索引自检失败：%r", exc)
        return 4
    return 0 if ok_all else 2


def _ensure_stream_encoding():
    """输出被重定向到文件时用 UTF-8，直接挂控制台时保留系统编码（中文才不乱码）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8")
        except Exception:
            pass


def main(argv=None):
    _ensure_stream_encoding()
    # 缩短 GIL 切换间隔（默认 5ms）：本进程的 Raw Input 泵线程是实时关键路径，
    # 快速移动时事件率可达每秒数千；默认间隔下泵线程会被钩子/界面/网络线程
    # 饿到吞吐减半，积压超出系统缓冲即丢微动（表现为跨机快速移动偏慢）。
    # 受控实验：3 个忙线程下注入流 45.7s -> 6.6s。对吞吐的总体代价可忽略。
    sys.setswitchinterval(0.0005)
    args = build_parser().parse_args(argv)

    # 打包后的 exe 被直接双击、没有带任何参数时，默认进入图形界面，
    # 不再需要靠 bat 额外带 --gui；无控制台打包也不会有黑窗。
    if getattr(sys, "frozen", False) and len(sys.argv) == 1 and not args.gui:
        args.gui = True

    if args.quit:
        return cmd_force_quit()

    if args.selfcheck:
        return cmd_selfcheck()

    cfg = C.Config()
    if not args.config:
        # 没写 --config 时默认找程序旁边的 config.json：否则直接双击 exe 会
        # 因为口令为空抛一堆 Python 栈，看起来像"程序坏了"。
        # 单文件 exe 解压到 %TEMP%\_MEIxxxx，sys.executable 指向临时目录，
        # 因此必须用 sys.argv[0] 的实际 exe 目录（C.app_dir）去找 config.json。
        _app = C.app_dir()
        _searched = [
            os.path.join(_app, "config.json"),
            os.path.join(os.getcwd(), "config.json"),
            "config.json",
        ]
        for cand in _searched:
            if os.path.exists(cand):
                args.config = os.path.abspath(cand)
                break
    if args.config:
        if not os.path.exists(args.config):
            print(f"配置文件不存在：{args.config}", file=sys.stderr)
            return 1
        cfg = C.Config.load(args.config)
    try:
        cfg = C.merge_args(cfg, args)
    except ValueError as exc:
        print(f"配置有问题：{exc}", file=sys.stderr)
        return 1

    setup(cfg.log_level, cfg.log_dir)
    log = get_logger()
    # 明确告知配置到底从哪来的：之前单文件 exe 解压到临时目录后，用
    # sys.executable 找 config.json 永远找不到，导致 dpi_scale 不生效而不知情。
    if cfg.loaded_from:
        log.info("[配置] 已加载配置文件: %s", cfg.loaded_from)
        if cfg.dpi_scale:
            log.info("[配置] dpi_scale = %s", cfg.dpi_scale)
    else:
        log.info("[配置] 未加载外部 config.json（使用内置默认；如需自定义请把 config.json 放在 exe 旁边）")
    # 致命崩溃把 C 级栈落盘：exe 控制台隐藏，控制台看不到崩溃原因，
    # 下次若再现“程序自己退出”，把 logs/fault.log 一并发来即可定位。
    W.enable_fault_log(cfg.log_dir)

    # 资源管理器右键「传送到对面电脑」会为每次点击启动一个一次性进程。
    # 在任何核心启动之前拦截：只把路径写进 sendqueue，由常驻实例扫描发送。
    # 日志必须先 setup：这个进程无控制台，print 用户看不到，只有写进日志文件
    # 才能判断"到底点没点到、路径有没有传进来"。
    if args.send is not None:
        from .share import cmd_send
        return cmd_send(args.send, cfg)

    # 图形界面：显示本机IP / 输入对方IP连接 / 开机自启（它自己会做单实例检查）
    if args.gui:
        from .gui import run_gui
        return run_gui(cfg, start_hidden=getattr(args, "start_hidden", False),
                       wait_exit=int(getattr(args, "wait_exit", 0) or 0))

    # 单实例判活：看另一个实例的 status.json 是否还在持续更新（每 5 秒一次）。
    # 这样"上次没退干净、进程杀不掉但已经不干活"的残留不会挡路；
    # 旧的互斥锁方案会被这种残留一直占住，导致新实例永远启动不了。
    if _other_instance_alive(cfg.log_dir):
        log.error("已经有一个 MWBpy 在运行，请先关掉那个黑窗口（或按 Ctrl+Alt+Q）再启动这个。")
        print("已经有一个 MWBpy 在运行，请先关掉那个黑窗口（或按 Ctrl+Alt+Q）再启动这个。", file=sys.stderr)
        return 1
    W.enable_dpi_awareness()
    # 合批线程 sleep(0.004) 依赖 1ms 定时器分辨率：不提的话 Windows 按 15.6ms
    # 取整，鼠标位移变成 ~64Hz 一跳，对面看着就是"一顿一顿"的。
    W.raise_timer_resolution()

    left, top, w, h = W.virtual_screen()
    log.info("虚拟桌面：%dx%d @ (%d,%d)，显示器 %d 块", w, h, left, top, len(W.list_monitors()))
    log.info("角色=%s 本方=%s 口令长度=%d 跨屏方向=%s 注入=%s 钩子=%s",
             cfg.role, cfg.name, len(cfg.shared_key), cfg.peer_side, cfg.inject, cfg.hooks)

    engine = Engine(cfg, None)

    def on_state(state, detail):
        try:
            engine.on_link_state(state, detail)
        except Exception:
            pass
        if state == "connected":
            log.info("[链路] 已连接：%s", detail)
        elif state in ("waiting", "reconnecting"):
            log.warning("[链路] %s：%s", "等待" if state == "waiting" else "重连中", detail)
        else:
            log.info("[链路] %s：%s", state, detail)

    link = Link(cfg, engine.on_message, on_state, on_peer_side=engine.on_peer_side)
    engine.link = link

    hooks = None
    if cfg.hooks:
        hooks = HookManager(engine)
        if not hooks.start():
            log.error("钩子安装失败，程序无法工作：%s", "; ".join(hooks.errors) or "未知原因")
            return 3

    link.start()

    # 文件共享：独立端口 + 独立线程。起不来（端口被占/目录不可写）也绝不影响键鼠共享。
    share = None
    try:
        from .share import ShareManager, load_share_config
        scfg = load_share_config(cfg)
        if scfg.enabled:
            def _share_peer_ip():
                if not link.connected:
                    return ""
                if cfg.role == "connect":
                    return cfg.peer_host
                return (getattr(link, "_peer_addr", "") or "").split(":")[0]

            share = ShareManager(cfg, scfg, peer_ip_fn=_share_peer_ip)
            share.start()
    except Exception as exc:
        log.warning("文件共享通道启动失败（键鼠共享不受影响）：%r", exc)
        share = None

    # 传送热键：纯观察式，钩子已经起来了，动态挂上观察回调即可，不用重启钩子。
    trigger = None
    try:
        from .hotkey import ShareTrigger, load_hotkey_config

        def _hotkey_event(kind, data):
            if kind == "hotkey":
                log.info("[传送热键] %s", data.get("message", ""))

        trigger = ShareTrigger(lambda: share, _hotkey_event,
                               load_hotkey_config(cfg))
        trigger.start()
        if hooks is not None:
            hooks.key_observer = trigger.observe
    except Exception as exc:
        log.warning("传送热键启动失败（键鼠共享不受影响）：%r", exc)
        trigger = None

    stop = threading.Event()
    done = threading.Event()

    def _geometry_loop():
        # 显示器配置只在这里刷新，钩子线程只读缓存（避免在输入锁内枚举显示器）
        while not stop.wait(5):
            engine.refresh_geometry()

    threading.Thread(target=_geometry_loop, name="geometry", daemon=True).start()

    def _shutdown(*_):
        stop.set()

    try:
        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)
    except (ValueError, OSError):
        pass

    # 点窗口右上角 X 时，Python 的 signal 收不到（那是 CTRL_CLOSE_EVENT），
    # 必须用 SetConsoleCtrlHandler 接住：否则钩子线程还在跑，窗口挂住关不掉。
    def _on_console(ctrl_type):
        try:
            log.info("收到控制台事件（类型 %s），准备退出", ctrl_type)
        except Exception:
            pass
        stop.set()
        # 等主线程把钩子卸载、链路断开；超时也返回，让系统继续走强制结束
        done.wait(2.5)
        return True

    console_cb = W.PHANDLER_ROUTINE(_on_console)
    W.kernel32.SetConsoleCtrlHandler(console_cb, True)

    # 退出时务必把控制权还给本机，否则用户会"鼠标被锁在角落"
    status_path = os.path.join(cfg.log_dir, "status.json")

    def write_status(exit_reason=None):
        try:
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
            if exit_reason:
                data["exited"] = exit_reason
            body = json.dumps(data, ensure_ascii=False, indent=2)
            # 同步盘上 os.replace 会随机失败（错误被吞会导致退出标记丢失、
            # 再启动被误判为"已有实例"）。优先直接覆盖写，失败再走临时文件替换。
            try:
                with open(status_path, "w", encoding="utf-8") as f:
                    f.write(body)
            except OSError:
                tmp = status_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(body)
                os.replace(tmp, status_path)
        except Exception:
            pass

    try:
        write_status()
        while not stop.is_set():
            stop.wait(5)
            write_status()
            if args.status:
                log.info("[状态] %s", engine.status_line())
    finally:
        if trigger is not None:
            try:
                trigger.stop()
            except Exception:
                pass
        if share is not None:
            try:
                share.stop()
            except Exception:
                pass
        write_status("进程退出")
        log.info("正在退出：收回控制权、卸载钩子、断开连接")
        try:
            engine._to_local("程序退出")
        except Exception:
            pass
        if hooks:
            hooks.stop()
        link.stop()
        log.info("已退出")
        done.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
