# -*- coding: utf-8 -*-
"""跨机文件共享：独立的 bulk 长连接通道，键鼠主链路一行都不改。

为什么不是「同端口第二条连接」：现有 Link._open() 在 accept 到主链路后立刻
close 了监听 socket，会话期间那个端口根本没在监听；要复用它就得改主链路的
accept 生命周期与帧分派，风险远大于收益。这里改成两端各自常驻监听
``listen_port + 1``（默认 25901），于是：

- 主链路（link / protocol / crypto / engine / hooks）完全零改动；
- 双向对称，不受 role=listen/connect 影响，两端都能发也能收；
- 收发、加密、限速全在独立线程，传大文件不会拖住心跳；
- 控制消息也放进 bulk 首包（OFFER 自带文件名/大小/sha256/版本），不再借道
  主链路，因此不需要 seq 与超时重发：TCP 本身就是可靠有序的。

帧格式：4 字节长度 + 16 字节 nonce + 密文 + 16 字节 HMAC 标签；
明文 = 1 字节类型 + body。加密用标准库 C 级原语（shake_256 流 + 大整数异或
+ HMAC-SHA256），密钥由 shared_key 派生，不引入第三方依赖。
"""

import hashlib
import hmac
import json
import os
import queue
import shutil
import socket
import sys
import tempfile
import threading
import time
import uuid
import winreg
import zipfile
from dataclasses import dataclass
from typing import Callable, List, Optional

from .logbook import get_logger

BULK_PORT_OFFSET = 1
PROTO_VERSION = 1
CHUNK_SIZE = 32 * 1024
WINDOW_CHUNKS = 32              # 每 1 MiB 一个 ACK（停等窗口，局域网 RTT 可忽略）
MAX_WIRE = 256 * 1024
SOCKET_TIMEOUT = 30.0
QUEUE_DIR = "sendqueue"

K_HELLO = 0x01
K_HELLO_ACK = 0x02
K_OFFER = 0x03
K_OFFER_ACK = 0x04
K_REJECT = 0x05
K_CHUNK = 0x10
K_ACK = 0x11
K_DONE = 0x12
K_CANCEL = 0x13

DEFAULT_RECV_DIR = os.path.join(os.path.expanduser("~"), "Documents", "MWBpy-Received")
VERB_KEY = "MWBpySend"
VERB_TITLE = "传送到对面电脑"
VERB_ROOTS = (r"Software\Classes\*\shell", r"Software\Classes\Directory\shell")

# 文本复制生成的文件统一以这个前缀命名（见 clip.py），清理时只认这个前缀，
# 绝不会误删用户主动传来的 .txt / 图片 / 文件夹。
TXT_PREFIX = "文字_"
# 文本 .txt 自动清理的扫描间隔（秒）；设为 0 即关掉周期清理（仅启动时清一次）。
TXT_CLEANUP_INTERVAL = 30 * 60

_BAD_CHARS = '<>:"/\\|?*\x00'
_HEX = frozenset("0123456789abcdef")
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)
}


class ShareError(Exception):
    """配置、连接或传输失败。"""


class PeerUnavailable(ShareError):
    """主链路还没连上，暂时拿不到对端 IP；发送任务应当留着稍后重试。"""


def _safe_component(name: str) -> str:
    """只取 basename，并挡住路径穿越、非法字符与 Windows 保留设备名。"""
    name = os.path.basename(name.replace("\\", "/").replace("\x00", ""))
    if name in (".", "..") or not name:
        raise ShareError("非法文件名")
    out = "".join("_" if (c in _BAD_CHARS or ord(c) < 32) else c for c in name)
    out = out.rstrip(" .") or "_"
    if out.split(".")[0].upper() in _RESERVED:
        out = "_" + out
    return out


def human_size(n: int) -> str:
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GiB"


def normalize_paths(tokens) -> List[str]:
    """还原资源管理器传来的路径列表。

    ``%*`` 在多数情况下会把带空格的路径加好引号；万一没加，argv 里就会被
    拆成几段，这里把能和前一段拼回一个真实路径的片段合并回去。
    """
    out: List[str] = []
    for raw in tokens or []:
        tok = str(raw).strip().strip('"')
        if not tok:
            continue
        if os.path.exists(tok):
            out.append(os.path.abspath(tok))
            continue
        if out:
            merged = out[-1] + " " + tok
            if os.path.exists(merged):
                out[-1] = os.path.abspath(merged)
                continue
        out.append(os.path.abspath(tok))
    seen, result = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            result.append(p)
    return result


def _unlink_quiet(path: str) -> None:
    """临时文件清理：失败也不能影响主流程。"""
    try:
        os.remove(path)
    except OSError:
        pass


# ---- Shell 通知：让 Explorer 立刻重取刚落盘文件的图标 ----
# Windows 的 IconCache 按「完整路径」索引，而 os.replace / os.rename 是纯文件
# API，不会发 Shell 变更通知。覆盖同名 exe 后 Explorer 会一直沿用旧路径缓存的
# 图标（例如旧版 PyInstaller 的默认图标），用户必须改名或重建缓存才看得到新图。
# 落盘后主动通知 Shell 即可根治，键鼠主链路与传输协议都不受影响。
_SHCNE_UPDATEITEM = 0x00002000
_SHCNE_ASSOCCHANGED = 0x08000000
_SHCNF_IDLIST = 0x0000
_SHCNF_PATHW = 0x0005
_SHCNF_FLUSHNOWAIT = 0x2000     # 投递即可返回，不阻塞接收线程等 Shell 处理完
# 只有自带图标的可执行/图标类文件才需要重建全局图标缓存；普通 txt/png 只发
# 路径级 UPDATEITEM，不会让桌面图标反复重绘。
_ICON_CACHE_EXTS = frozenset((".exe", ".ico", ".lnk", ".scr", ".cpl", ".dll", ".msi"))


def _notify_shell_refresh(path: str) -> None:
    """通知 Explorer 刷新该项图标；任何失败都只记 debug，绝不影响传输主流程。"""
    try:
        import ctypes
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SHChangeNotify.argtypes = [ctypes.c_int, ctypes.c_uint,
                                           ctypes.c_wchar_p, ctypes.c_wchar_p]
        shell32.SHChangeNotify.restype = None
        shell32.SHChangeNotify(_SHCNE_UPDATEITEM,
                               _SHCNF_PATHW | _SHCNF_FLUSHNOWAIT,
                               os.path.abspath(path), None)
        if os.path.splitext(path)[1].lower() in _ICON_CACHE_EXTS:
            # 图标缓存条目不会因为覆盖而失效，需一次全局关联变更强制重建。
            shell32.SHChangeNotify(_SHCNE_ASSOCCHANGED, _SHCNF_IDLIST, None, None)
    except Exception as exc:
        get_logger().debug("[文件共享] Shell 图标刷新通知失败（不影响文件）：%r", exc)


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _zip_folder(path: str) -> str:
    """右键选中文件夹 → 打包成 zip 再发（避免递归几 GB 把通道堵死）。"""
    fd, tmp = tempfile.mkstemp(prefix="mwbpy-share-", suffix=".zip")
    os.close(fd)
    base = os.path.dirname(path.rstrip("\\/"))
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            for root, _dirs, files in os.walk(path):
                for fn in files:
                    full = os.path.join(root, fn)
                    if os.path.isfile(full):
                        z.write(full, os.path.relpath(full, base))
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return tmp


# ---------- 加密（标准库 C 级原语） ----------

class BulkCrypto:
    def __init__(self, shared_key: str):
        self.key = hashlib.sha256(b"MWBpy-share-v1\x00" + shared_key.encode("utf-8")).digest()

    def seal(self, plain: bytes) -> bytes:
        nonce = os.urandom(16)
        ks = hashlib.shake_256(self.key + nonce).digest(len(plain))
        ct = (int.from_bytes(plain, "big") ^ int.from_bytes(ks, "big")).to_bytes(len(plain), "big")
        tag = hmac.new(self.key, nonce + ct, hashlib.sha256).digest()[:16]
        return nonce + ct + tag

    def open(self, frame: bytes) -> bytes:
        if len(frame) < 33:
            raise ShareError("帧过短")
        nonce, ct, tag = frame[:16], frame[16:-16], frame[-16:]
        want = hmac.new(self.key, nonce + ct, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(tag, want):
            raise ShareError("校验失败：共享口令不一致或数据被篡改")
        ks = hashlib.shake_256(self.key + nonce).digest(len(ct))
        return (int.from_bytes(ct, "big") ^ int.from_bytes(ks, "big")).to_bytes(len(ct), "big")


def _recv_exact(sock, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ShareError("连接已断开")
        buf += chunk
    return bytes(buf)


def _send_frame(sock, cr: BulkCrypto, kind: int, body: bytes = b"") -> None:
    wire = cr.seal(bytes([kind]) + body)
    sock.sendall(len(wire).to_bytes(4, "big") + wire)


def _recv_frame(sock, cr: BulkCrypto):
    head = _recv_exact(sock, 4)
    ln = int.from_bytes(head, "big")
    if ln <= 0 or ln > MAX_WIRE:
        raise ShareError(f"帧长度异常：{ln}")
    plain = cr.open(_recv_exact(sock, ln))
    return plain[0], plain[1:]


def _json(body: bytes) -> dict:
    try:
        d = json.loads(body or b"{}")
        return d if isinstance(d, dict) else {}
    except (ValueError, UnicodeDecodeError) as exc:
        raise ShareError(f"控制帧格式错误：{exc}")


def _dump(d: dict) -> bytes:
    return json.dumps(d, ensure_ascii=False).encode("utf-8")


# ---------- 本机独有设置（logs/<机器名>/gui.json 的 share 段） ----------

@dataclass
class ShareConfig:
    enabled: bool = True
    auto_receive: bool = True    # 用户已拍板：接收全自动，无确认弹窗
    port: int = 0                # 0 = cfg.listen_port + BULK_PORT_OFFSET
    recv_dir: str = DEFAULT_RECV_DIR
    rate_mb: float = 0.0         # 0 = 不限速（默认跑满带宽）
    max_file_mb: int = 500
    context_menu: bool = False
    clipboard_echo: bool = True   # 收到文字后自动放进本机剪贴板，可直接 Ctrl+V
    # 文本复制生成的「文字_*.txt」自动清理：保留小时数，0 = 不自动清理。
    # 只清这一类文件，用户主动传的文件/图片由用户自己删。默认 1 小时。
    txt_keep_hours: float = 1.0

    @classmethod
    def from_dict(cls, data) -> "ShareConfig":
        d = data if isinstance(data, dict) else {}

        def _f(key, default, lo, hi):
            try:
                return min(max(float(d.get(key, default)), lo), hi)
            except (TypeError, ValueError):
                return default

        def _i(key, default, lo, hi):
            try:
                return min(max(int(d.get(key, default)), lo), hi)
            except (TypeError, ValueError):
                return default

        return cls(
            enabled=bool(d.get("enabled", True)),
            auto_receive=bool(d.get("auto_receive", True)),
            port=_i("port", 0, 0, 65535),
            recv_dir=str(d.get("recv_dir") or DEFAULT_RECV_DIR),
            rate_mb=_f("rate_mb", 0.0, 0.0, 1024.0),
            max_file_mb=_i("max_file_mb", 500, 1, 1024 * 1024),
            context_menu=bool(d.get("context_menu", False)),
            # 老版本这个开关默认关，很多台机器的 gui.json 里都存着 false，
            # 结果"文字传过去了却在对面贴不出来"。改用新键 auto_paste：老配置
            # 没有这个键就按 True 自动升级；用户主动关掉后保存的才是 false。
            # 旧键 clipboard_echo 不再读取，但照样写出以便和新旧版本共存。
            clipboard_echo=bool(d.get("auto_paste", True)),
            txt_keep_hours=_f("txt_keep_hours", 1.0, 0.0, 8760.0),
        )

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled, "auto_receive": self.auto_receive,
            "port": self.port, "recv_dir": self.recv_dir, "rate_mb": self.rate_mb,
            "max_file_mb": self.max_file_mb, "context_menu": self.context_menu,
            "auto_paste": self.clipboard_echo,
            "clipboard_echo": self.clipboard_echo,
            "txt_keep_hours": self.txt_keep_hours,
        }


def _state_path(cfg) -> str:
    return os.path.join(cfg.log_dir, "gui.json")


def load_share_config(cfg) -> ShareConfig:
    try:
        with open(_state_path(cfg), "r", encoding="utf-8") as f:
            data = json.load(f)
        scfg = ShareConfig.from_dict((data or {}).get("share"))
    except Exception:
        scfg = ShareConfig()
    # 已确定默认取消传输限速：无论旧 gui.json 里是否残留 4.0 之类的上限，
    # 一律按不限速（0 = 跑满带宽）。速率是隐藏技术参数，用户无需手动调。
    scfg.rate_mb = 0.0
    return scfg


def save_share_config(cfg, scfg: ShareConfig) -> None:
    try:
        os.makedirs(cfg.log_dir, exist_ok=True)
        try:
            with open(_state_path(cfg), "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        data["share"] = scfg.to_dict()
        body = json.dumps(data, ensure_ascii=False, indent=2)
        tmp = _state_path(cfg) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, _state_path(cfg))
    except Exception as exc:
        get_logger().warning("保存文件共享设置失败：%r", exc)


# ---------- 资源管理器右键菜单（HKCU，不需要管理员） ----------

def verb_command() -> str:
    """右键项要执行的命令。打包后指向 exe，源码模式指向 python + run.py。

    必须用 ``"%1"`` 而不是 ``%*``：后者是"所有参数"，在 Win11 的旧版右键
    （显示更多选项）以及单选文件时经常展开成空串，于是 --send 收到零个路径、
    直接退出，用户看到的就是"点了没反应、日志里什么都没有"。``%1`` 是 shell
    verb 的标准单文件占位符；配合 MultiSelectModel=Player，多选时 Windows
    会为每个文件各启动一次，每个进程各投一个任务，多选照常可用。
    """
    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}" --send "%1"'
    py = os.path.abspath(sys.executable)
    runner = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "run.py")
    return f'"{py}" "{runner}" --send "%1"'


def _delete_key_tree(root, sub: str) -> None:
    try:
        h = winreg.OpenKey(root, sub, 0, winreg.KEY_ALL_ACCESS)
    except OSError:
        return
    try:
        while True:
            try:
                child = winreg.EnumKey(h, 0)
            except OSError:
                break
            _delete_key_tree(root, sub + "\\" + child)
        winreg.CloseKey(h)
        winreg.DeleteKey(root, sub)
    except OSError:
        pass


def set_context_menu(enabled: bool) -> None:
    """写/删 HKCU 的静态 verb；Win11 会收进「显示更多选项」，Shift+右键可直接展开。"""
    for root_path in VERB_ROOTS:
        path = root_path + "\\" + VERB_KEY
        try:
            _delete_key_tree(winreg.HKEY_CURRENT_USER, path)
        except OSError as exc:
            get_logger().warning("移除右键菜单失败 %s：%r", path, exc)
        if not enabled:
            continue
        h = winreg.CreateKey(winreg.HKEY_CURRENT_USER, path)
        winreg.SetValueEx(h, None, 0, winreg.REG_SZ, VERB_TITLE)
        winreg.SetValueEx(h, "MultiSelectModel", 0, winreg.REG_SZ, "Player")
        winreg.SetValueEx(h, "Position", 0, winreg.REG_SZ, "Top")
        if getattr(sys, "frozen", False):
            winreg.SetValueEx(h, "Icon", 0, winreg.REG_SZ, os.path.abspath(sys.executable))
        cmd = winreg.CreateKey(h, "command")
        winreg.SetValueEx(cmd, None, 0, winreg.REG_SZ, verb_command())
        winreg.CloseKey(cmd)
        winreg.CloseKey(h)
    get_logger().info("资源管理器右键菜单已%s：%s", "启用" if enabled else "移除", VERB_TITLE)


def context_menu_enabled() -> bool:
    try:
        h = winreg.OpenKey(winreg.HKEY_CURRENT_USER, VERB_ROOTS[0] + "\\" + VERB_KEY)
        winreg.CloseKey(h)
        return True
    except OSError:
        return False


def cmd_send(paths, cfg) -> int:
    """--send 一次性命令：只把路径投进 sendqueue，然后立刻退出。

    不启动核心、不弹窗口、不导入 GUI；常驻实例会扫到并真正发送。
    """
    real = normalize_paths(paths)
    if not real:
        # 无控制台 exe 里 print 到 stderr 用户永远看不到，必须写日志文件，
        # 否则"右键点了没反应"完全无法排查。
        get_logger().warning("[文件共享] 右键没有收到文件路径（--send 参数为空）")
        print("没有收到要发送的文件路径", file=sys.stderr)
        return 1
    qdir = os.path.join(cfg.log_dir, QUEUE_DIR)
    try:
        os.makedirs(qdir, exist_ok=True)
        body = json.dumps({"paths": real, "ts": time.time()}, ensure_ascii=False)
        name = uuid.uuid4().hex + ".json"
        tmp = os.path.join(qdir, name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, os.path.join(qdir, name))
        get_logger().info("[文件共享] 右键任务已入队：%d 个路径", len(real))
        return 0
    except OSError as exc:
        get_logger().warning("[文件共享] 写入发送队列失败：%r", exc)
        print(f"写入发送队列失败：{exc}", file=sys.stderr)
        return 1


# ---------- 通道管理 ----------

class ShareManager:
    """每台机器一个实例：常驻监听 + 发送队列 + sendqueue 扫描。

    peer_ip_fn 由调用方提供（GUI 从主链路的 _peer_addr / peer_host 取，
    命令行版同理）；拿不到就明确报错，不猜 IP。
    """

    def __init__(self, cfg, scfg: ShareConfig,
                 on_event: Optional[Callable[[str, dict], None]] = None,
                 peer_ip_fn: Optional[Callable[[], str]] = None,
                 peer_port_fn: Optional[Callable[[], int]] = None,
                 clipboard_fn: Optional[Callable[[dict, dict], None]] = None,
                 pin_fn: Optional[Callable[[dict, dict], None]] = None):
        self.cfg = cfg
        self.scfg = scfg
        self.on_event = on_event
        self.peer_ip_fn = peer_ip_fn
        self.peer_port_fn = peer_port_fn
        # GUI 注入：把写剪贴板投递到 Tk 主线程；不注入就退回当前线程（命令行版）。
        self.clipboard_fn = clipboard_fn
        # 钉屏回调：收到 kind="pin" 的图片时，把字节交给 GUI 开钉屏浮窗，
        # 而不是写剪贴板。不注入时该类型等同普通图片处理。
        self.pin_fn = pin_fn
        self.port = scfg.port or (int(cfg.listen_port) + BULK_PORT_OFFSET)
        self.qdir = os.path.join(cfg.log_dir, QUEUE_DIR)
        self._stop = threading.Event()
        self._server = None
        self._threads: List[threading.Thread] = []
        self._send_q: "queue.Queue" = queue.Queue(maxsize=256)
        self._active = 0
        self._lock = threading.Lock()
        # 同一个 sha 的两次传送（用户连点两下右键、或同一文件重复复制）会共用
        # 一个 .part 文件。不串行化的话两个线程同时 append，内容交错、两边都
        # 校验失败；_save_lock 再保证"取唯一文件名 + os.replace"是原子临界区。
        self._part_locks: dict = {}
        self._save_lock = threading.Lock()
        self._conns = set()              # 正在接收的连接，退出时要主动掐断
        self._last_error = ""
        self._done = 0
        self._emit("state", {"text": "未启动", "port": self.port})

    # ---- 生命周期 ----

    def start(self) -> None:
        if self._threads:
            return
        if not self.scfg.enabled:
            self._emit("state", {"text": "已停用", "port": self.port})
            return
        os.makedirs(self.scfg.recv_dir, exist_ok=True)
        os.makedirs(self.qdir, exist_ok=True)
        # 启动时先清一次过期的文本 .txt（其余文件/图片留给用户自己删）。
        self._cleanup_text_txt()
        # 上次进程在「已抢占、还没入队」时退出会留下 .doing，改回 .json 让任务不丢。
        try:
            for n in os.listdir(self.qdir):
                if n.endswith(".doing"):
                    src = os.path.join(self.qdir, n)
                    try:
                        os.replace(src, os.path.join(self.qdir, n[:-6] + ".json"))
                    except OSError:
                        _unlink_quiet(src)
        except OSError:
            pass
        srv = None
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("0.0.0.0", self.port))
            srv.listen(8)
            srv.settimeout(0.5)
            self._server = srv
            self._stop = threading.Event()
            for name, fn in (("share-server", self._server_loop),
                             ("share-sender", self._sender_loop),
                             ("share-queue", self._queue_loop),
                             ("share-cleanup", self._cleanup_loop)):
                t = threading.Thread(target=fn, name=name, daemon=True)
                t.start()
                self._threads.append(t)
        except Exception:
            # 端口被占 / 起线程失败时，不能把 bind 成功的 socket 泄漏掉，也不能
            # 把半初始化的对象留在 _server：否则下次「保存」会一直失败。
            self._stop.set()
            if srv is not None:
                try:
                    srv.close()
                except OSError:
                    pass
            self._server = None
            for t in self._threads:
                t.join(timeout=1.0)
            self._threads = []
            raise
        get_logger().info("文件共享通道已启动：监听 0.0.0.0:%d，接收目录 %s",
                          self.port, self.scfg.recv_dir)
        self._emit("state", {"text": "运行中", "port": self.port})

    def _cleanup_text_txt(self) -> None:
        """只删文本复制生成的「文字_*.txt」里过期（超过保留天数）的；其余文件/图片不动。"""
        keep = self.scfg.txt_keep_hours
        if keep <= 0:
            return
        rd = self.scfg.recv_dir
        try:
            names = os.listdir(rd)
        except OSError:
            return
        cutoff = time.time() - keep * 3600.0
        for n in names:
            if not (n.startswith(TXT_PREFIX) and n.endswith(".txt")):
                continue
            p = os.path.join(rd, n)
            try:
                if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                    os.remove(p)
                    get_logger().info("[文件共享] 已清理过期文本 %s", n)
            except OSError as exc:
                get_logger().warning("[文件共享] 清理文本失败 %s：%r", n, exc)

    def _cleanup_loop(self) -> None:
        # 周期兜底：即便长时间没有新接收，过期的文本 .txt 也会被清掉。
        while not self._stop.is_set():
            if self._stop.wait(TXT_CLEANUP_INTERVAL):
                break
            try:
                self._cleanup_text_txt()
            except Exception as exc:
                get_logger().warning("[文件共享] 文本清理异常：%r", exc)

    def stop(self) -> None:
        self._stop.set()
        s, self._server = self._server, None
        if s is not None:
            try:
                s.close()
            except OSError:
                pass
        # 接收线程是 accept 时临时起的，不在 _threads 里。不掐断 socket 的话
        # 它们会卡在 recv 上最多 30 秒，退出时还可能留下半截 .part。
        with self._lock:
            conns = list(self._conns)
        for c in conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                c.close()
            except OSError:
                pass
        for t in self._threads:
            # GUI 的「保存」在主线程里调 stop，等太久界面会像卡死一样
            t.join(timeout=0.5)
        self._threads = []
        self._part_locks.clear()
        self._emit("state", {"text": "已停止", "port": self.port})

    def stats(self) -> dict:
        with self._lock:
            return {"port": self.port, "active": self._active, "done": self._done,
                    "last_error": self._last_error, "queued": self._send_q.qsize(),
                    "auto_receive": self.scfg.auto_receive,
                    "enabled": self.scfg.enabled}

    def _emit(self, kind: str, data: dict) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(kind, data)
        except Exception:
            pass

    def _fail(self, message: str) -> None:
        with self._lock:
            self._last_error = message
        get_logger().warning("[文件共享] %s", message)
        self._emit("error", {"message": message})

    def set_auto_receive(self, enabled: bool) -> None:
        self.scfg.auto_receive = bool(enabled)
        self._emit("state", {"text": "运行中", "port": self.port,
                             "auto_receive": self.scfg.auto_receive})

    def set_clipboard_echo(self, enabled: bool) -> None:
        self.scfg.clipboard_echo = bool(enabled)

    def _echo_clipboard(self, path: str, tid: str, name: str, kind: str) -> None:
        """收到内容后写进本机剪贴板；成功失败都要在日志和传输记录里留痕。

        文字写 CF_UNICODETEXT；文件/文件夹写 CF_HDROP（资源管理器里可直接 Ctrl+V
        复制）；图片额外写 CF_PNG/CF_DIB，在 Paint/Word 里 Ctrl+V 直接贴出图片。
        """
        if not self.scfg.clipboard_echo:
            return                       # 关掉时保持"已保存"状态，不打扰用户
        meta = {"id": tid, "name": name, "kind": kind}
        if kind == "text":
            try:
                with open(path, "r", encoding="utf-8-sig") as f:
                    text = f.read()
            except OSError as exc:
                get_logger().warning("[文件共享] 读取 %s 准备写剪贴板失败：%r", name, exc)
                self._emit("clipboard", {"id": tid, "text": "仅存盘 · 读取失败", "ok": False})
                return
            payload = {"kind": "text", "text": text}
        elif kind == "image":
            payload = {"kind": "image", "path": path}
        else:                            # paths / 文件 / 文件夹
            payload = {"kind": "files", "paths": [path]}
        if self.clipboard_fn is not None:
            try:
                self.clipboard_fn(payload, meta)
                return
            except Exception as exc:
                get_logger().warning("[文件共享] 投递剪贴板写入失败：%r，改在当前线程重试", exc)
        self._write_clipboard(payload, meta)

    def _write_clipboard(self, payload: dict, meta: dict) -> None:
        """命令行版（无 GUI）兜底：当前线程写；不检查返回值是老版本的坑。"""
        from .clip import set_clipboard_text, set_clipboard_items

        tid, name = meta.get("id", ""), meta.get("name", "?")
        kind = payload.get("kind")
        try:
            if kind == "text":
                ok = set_clipboard_text(payload.get("text", ""))
            elif kind == "image":
                ok = set_clipboard_items(paths=[payload["path"]], image_path=payload["path"])
            else:
                ok = set_clipboard_items(paths=payload.get("paths", []))
        except Exception as exc:
            ok = False
            get_logger().warning("[文件共享] 写剪贴板异常：%r", exc)
        if ok:
            get_logger().info("[文件共享] %s 已放进本机剪贴板，可直接 Ctrl+V", name)
            self._emit("clipboard", {"id": tid, "text": "可粘贴 ✓", "ok": True})
        else:
            get_logger().warning("[文件共享] %s 写入剪贴板失败（可能被其它程序占用），"
                                 "请打开接收文件夹手动使用", name)
            self._emit("clipboard", {"id": tid, "text": "仅存盘 · 剪贴板忙", "ok": False})

    def _on_pin(self, path: str, tid: str, name: str) -> None:
        """收到 kind="pin" 的图片：读字节交 GUI 开钉屏浮窗，随后删除临时文件。

        不走剪贴板、也不留盘，避免钉屏图污染接收文件夹。文件已落盘于
        recv_dir/.resume 之外的 final，读完即可删。
        """
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            data = b""
        try:
            _unlink_quiet(path)
        except Exception:
            pass
        if not data:
            get_logger().warning("[文件共享] 钉屏图片读取为空，已跳过：%s", name)
            return
        get_logger().info("[文件共享] 收到钉屏图片 %s（%d 字节）", name, len(data))
        if self.pin_fn is not None:
            try:
                self.pin_fn({"kind": "image", "data": data},
                            {"id": tid, "name": name, "kind": "pin"})
            except Exception as exc:
                get_logger().warning("[文件共享] 钉屏回调失败：%r", exc)

    # ---- 发送侧 ----

    def send_paths(self, paths) -> int:
        """把若干文件/文件夹排进发送队列，返回成功入队的数量。"""
        count = 0
        for raw in normalize_paths(paths):
            if not os.path.exists(raw):
                self._fail(f"路径不存在：{raw}")
                continue
            is_tmp = os.path.isdir(raw)
            if is_tmp:
                try:
                    tmp = _zip_folder(raw)
                    name = os.path.basename(raw.rstrip("\\/")) + ".zip"
                except Exception as exc:
                    self._fail(f"打包文件夹失败 {raw}：{exc}")
                    continue
            else:
                tmp, name = raw, os.path.basename(raw)
            try:
                size = os.path.getsize(tmp)
            except OSError:
                size = 0
            limit = self.scfg.max_file_mb * 1024 * 1024
            if size > limit:
                self._fail(f"{name} 超过单文件上限 {self.scfg.max_file_mb} MiB，已跳过")
                if is_tmp:
                    _unlink_quiet(tmp)      # 打好的 zip 别留在临时目录
                continue
            try:
                self._send_q.put_nowait({"path": tmp, "name": name, "size": size,
                                         "kind": "file", "tmp": is_tmp})
                count += 1
            except queue.Full:
                self._fail("发送队列已满，请稍后再试")
                if is_tmp:
                    _unlink_quiet(tmp)
                break
        return count

    def send_bytes(self, name: str, data: bytes, kind: str = "text") -> bool:
        """剪贴板文字/图片走同一条通道；这里先把内容落成一个临时文件。"""
        fd, tmp = tempfile.mkstemp(prefix="mwbpy-share-", suffix=".bin")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            # put_nowait 成功时返回 None，不能拿它的返回值当"是否入队"；
            # 否则明明发出去了却报"队列已满"（P3 端到端测出来的）。
            self._send_q.put_nowait(
                {"path": tmp, "name": name, "size": len(data), "kind": kind, "tmp": True})
            return True
        except (OSError, queue.Full):
            _unlink_quiet(tmp)          # 入队失败不能把临时文件留在磁盘上
            return False

    def _queue_loop(self) -> None:
        """扫 --send 投递的一次性任务（右键菜单走这里）。"""
        while not self._stop.wait(0.3):
            try:
                names = [n for n in os.listdir(self.qdir) if n.endswith(".json")]
            except OSError:
                continue
            for name in names:
                full = os.path.join(self.qdir, name)
                doing = full + ".doing"
                # 原子抢占：同一份任务只能被一个线程/实例处理。以前停在 .json
                # 上先读后删，通道重启时新旧两个 queue 线程会同时读到同一个
                # 文件，把同一个文件发两遍。
                try:
                    os.replace(full, doing)
                except OSError:
                    continue
                try:
                    with open(doing, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except Exception:
                    _unlink_quiet(doing)    # 坏文件不能每 0.3 秒重试一次
                    continue
                try:
                    paths = data.get("paths") if isinstance(data, dict) else None
                    if paths:
                        self.send_paths(paths)
                finally:
                    # 必须等 send_paths 入队之后再删：中途退出/断电也不会把
                    # 这次右键传送弄丢（残留 .doing 会在下次 start 时恢复）。
                    _unlink_quiet(doing)

    def _sender_loop(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    item = self._send_q.get(timeout=0.3)
                except queue.Empty:
                    continue
                keep = False
                retry = False
                try:
                    self._send_one(item)
                except PeerUnavailable:
                    # 右键传送常常发生在开机刚连上之前。以前这里直接把任务丢掉，
                    # 用户看不到任何文件过去；改为留队等待，最多约 1 分钟。
                    waits = int(item.get("_waits", 0)) + 1
                    item["_waits"] = waits
                    if waits <= 60 and not self._stop.is_set():
                        try:
                            self._send_q.put_nowait(item)
                            keep = True
                        except queue.Full:
                            pass
                        retry = True
                    if not keep:
                        self._fail("一直没连上对面电脑，发送任务已放弃")
                except Exception as exc:
                    self._fail(f"发送失败 {item.get('name', '?')}：{exc}")
                finally:
                    if not keep and item.get("tmp"):
                        _unlink_quiet(item["path"])
                if retry:
                    self._stop.wait(1.0)
        finally:
            # 退出时队列里还没发出去的临时文件（剪贴板文字/截图、文件夹 zip）
            while True:
                try:
                    item = self._send_q.get_nowait()
                except queue.Empty:
                    break
                if item.get("tmp"):
                    _unlink_quiet(item["path"])

    def _peer_ip(self) -> str:
        ip = ""
        if self.peer_ip_fn is not None:
            try:
                ip = (self.peer_ip_fn() or "").strip()
            except Exception:
                ip = ""
        return ip

    def _peer_port(self) -> int:
        """两端共用一份 config 时端口相同；可注入以便 loopback 双实例测试。"""
        if self.peer_port_fn is not None:
            try:
                return int(self.peer_port_fn()) or self.port
            except Exception:
                pass
        return self.port

    def _send_one(self, item: dict) -> None:
        ip = self._peer_ip()
        port = self._peer_port()
        if not ip:
            raise PeerUnavailable("还没连上对面电脑（或拿不到对方 IP），暂时无法发送")
        name = _safe_component(item["name"])
        # 排队期间源文件可能被改大/改小：继续用入队时记的 size 会只发前半截，
        # 而 sha 又是按新内容算的，对端必然校验失败。以发送瞬间的实际大小为准，
        # 并要求读 hash 前后 stat 不变，避免把写了一半的文件发出去。
        try:
            st0 = os.stat(item["path"])
            size = int(st0.st_size)
            if size != int(item["size"]):
                get_logger().info("[文件共享] %s 在排队期间发生变化，按 %d 字节发送",
                                  name, size)
            sha = _sha256_file(item["path"])
            st1 = os.stat(item["path"])
        except OSError as exc:
            raise ShareError(f"源文件已不可读：{exc}")
        if (int(st1.st_size), int(st1.st_mtime_ns)) != (size, int(st0.st_mtime_ns)):
            raise ShareError("源文件在读取过程中又变了，请重新传送一次")
        tid = uuid.uuid4().hex
        with self._lock:
            self._active += 1
        try:
            sock = socket.create_connection((ip, port), timeout=5.0)
            sock.settimeout(SOCKET_TIMEOUT)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            cr = BulkCrypto(self.cfg.shared_key)
            try:
                _send_frame(sock, cr, K_HELLO, _dump({"v": PROTO_VERSION, "name": self.cfg.name}))
                kind, body = _recv_frame(sock, cr)
                if kind != K_HELLO_ACK:
                    raise ShareError(f"对端握手响应异常：{kind}")
                peer = _json(body)
                if int(peer.get("v", 0)) != PROTO_VERSION:
                    raise ShareError("对端文件共享协议版本不一致，请先升级两端程序")

                _send_frame(sock, cr, K_OFFER, _dump({
                    "id": tid, "name": name, "size": size, "sha": sha,
                    "kind": item.get("kind", "file"),
                }))
                kind, body = _recv_frame(sock, cr)
                if kind == K_REJECT:
                    raise ShareError("对端拒绝：" + str(_json(body).get("reason", "未知原因")))
                if kind != K_OFFER_ACK:
                    raise ShareError(f"对端未就绪：{kind}")
                resume = max(0, min(size, int(_json(body).get("resume_from", 0))))
                get_logger().info("[文件共享] 开始发送 %s（%s，从 %d 字节继续）",
                                  name, human_size(size), resume)
                self._emit("start", {"id": tid, "name": name, "size": size,
                                     "direction": "send"})

                rate = self.scfg.rate_mb * 1024 * 1024
                t0 = time.time()
                sent = resume
                with open(item["path"], "rb") as f:
                    f.seek(resume)
                    while sent < size:
                        if self._stop.is_set():
                            raise ShareError("已停止")
                        window = 0
                        while sent < size and window < WINDOW_CHUNKS:
                            data = f.read(min(CHUNK_SIZE, size - sent))
                            if not data:
                                raise ShareError("源文件在传输过程中变短了")
                            seq = sent // CHUNK_SIZE
                            _send_frame(sock, cr, K_CHUNK, seq.to_bytes(4, "big") + data)
                            sent += len(data)
                            window += 1
                            self._emit("progress", {"id": tid, "name": name,
                                                    "done": sent, "total": size,
                                                    "direction": "send"})
                            if rate > 0:
                                wait = sent / rate - (time.time() - t0)
                                if wait > 0:
                                    time.sleep(min(wait, 0.5))
                        kind, body = _recv_frame(sock, cr)
                        if kind == K_REJECT:
                            raise ShareError("对端中止：" + str(_json(body).get("reason", "")))
                        if kind != K_ACK:
                            raise ShareError(f"期望 ACK，收到 {kind}")
                        ack = int(_json(body).get("offset", 0))
                        if ack != sent:
                            raise ShareError(f"ACK 偏移不一致（{ack} != {sent}）")

                kind, body = _recv_frame(sock, cr)
                if kind != K_DONE:
                    raise ShareError(f"对端未完成接收：{kind}")
                done = _json(body)
                if not done.get("ok") or done.get("sha") != sha:
                    raise ShareError("对端校验失败，文件可能不完整")
                with self._lock:
                    self._done += 1
                get_logger().info("[文件共享] 发送完成 %s（%s）", name, human_size(size))
                self._emit("done", {"id": tid, "name": name, "size": size,
                                    "direction": "send", "sha": sha})
            finally:
                try:
                    sock.close()
                except OSError:
                    pass
        except (OSError, socket.timeout) as exc:
            raise ShareError(
                f"连不上对端的 {ip}:{port}（{exc}）。确认两端都升级到新版本、"
                f"都启用了文件共享，并放行了该端口")
        finally:
            with self._lock:
                self._active -= 1

    # ---- 接收侧 ----

    def _server_loop(self) -> None:
        srv = self._server
        while not self._stop.is_set() and srv is not None:
            try:
                conn, addr = srv.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                break
            if self._stop.is_set():
                try:
                    conn.close()
                except OSError:
                    pass
                break
            with self._lock:
                self._conns.add(conn)
            t = threading.Thread(target=self._handle_conn, args=(conn, addr),
                                 name="share-recv", daemon=True)
            t.start()

    def _handle_conn(self, sock, addr) -> None:
        cr = BulkCrypto(self.cfg.shared_key)
        try:
            sock.settimeout(SOCKET_TIMEOUT)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            kind, body = _recv_frame(sock, cr)
            if kind != K_HELLO:
                raise ShareError(f"期望 HELLO，收到 {kind}")
            _send_frame(sock, cr, K_HELLO_ACK, _dump({"v": PROTO_VERSION, "name": self.cfg.name,
                                                      "caps": ["file", "text", "image"]}))
            kind, body = _recv_frame(sock, cr)
            if kind != K_OFFER:
                raise ShareError(f"期望 OFFER，收到 {kind}")
            offer = _json(body)
            name = _safe_component(str(offer.get("name", "")))
            size = int(offer.get("size", 0))
            sha = str(offer.get("sha", ""))
            tid = str(offer.get("id", uuid.uuid4().hex))
            item_kind = str(offer.get("kind", "file"))
            # sha 会直接拼进 .resume/<sha>.part 当文件名。只校验「长度 64」不够：
            # 损坏或伪造的 OFFER 可以塞进 ..\ 之类字符，而 open(part,"ab") 发生
            # 在整体 sha256 校验之前，文件已经被写到接收目录外面去了。必须是
            # 严格的 64 位小写十六进制。
            if size < 0 or len(sha) != 64 or any(c not in _HEX for c in sha):
                raise ShareError("OFFER 缺少有效的大小或校验值")
            if not self.scfg.auto_receive:
                _send_frame(sock, cr, K_REJECT, _dump({"reason": "对端已暂停接收"}))
                get_logger().info("[文件共享] 已暂停接收，拒绝 %s", name)
                return
            limit = self.scfg.max_file_mb * 1024 * 1024
            if size > limit:
                _send_frame(sock, cr, K_REJECT,
                            _dump({"reason": f"超过单文件上限 {self.scfg.max_file_mb} MiB"}))
                return
            try:
                free = shutil.disk_usage(self.scfg.recv_dir).free
            except OSError:
                free = 0
            if free and free < size + 64 * 1024 * 1024:
                _send_frame(sock, cr, K_REJECT, _dump({"reason": "接收盘空间不足"}))
                return
            with self._part_lock(sha):
                self._receive_payload(sock, cr, name, size, sha, tid, item_kind, addr)
        except Exception as exc:
            self._fail(f"接收出错：{exc}")
        finally:
            with self._lock:
                self._conns.discard(sock)
            try:
                sock.close()
            except OSError:
                pass

    def _part_lock(self, sha: str):
        """按内容哈希串行化接收：同 sha 的两次传送不能同时 append 同一个 .part。"""
        with self._lock:
            lock = self._part_locks.get(sha)
            if lock is None:
                lock = threading.Lock()
                self._part_locks[sha] = lock
            return lock

    def _receive_payload(self, sock, cr, name, size, sha, tid, item_kind, addr):
        with self._lock:
            self._active += 1
        try:
            os.makedirs(self.scfg.recv_dir, exist_ok=True)
            resume_dir = os.path.join(self.scfg.recv_dir, ".resume")
            os.makedirs(resume_dir, exist_ok=True)
            part = os.path.join(resume_dir, sha + ".part")
            meta = os.path.join(resume_dir, sha + ".json")
            written = 0
            if os.path.isfile(part) and os.path.isfile(meta):
                try:
                    with open(meta, "r", encoding="utf-8") as f:
                        old = json.load(f)
                    if old.get("sha") == sha and old.get("size") == size \
                            and old.get("name") == name:
                        written = os.path.getsize(part)
                except Exception:
                    written = 0
            if written > size:
                written = 0
            with open(meta, "w", encoding="utf-8") as f:
                json.dump({"sha": sha, "size": size, "name": name, "ts": time.time()}, f)
            _send_frame(sock, cr, K_OFFER_ACK, _dump({"resume_from": written}))
            get_logger().info("[文件共享] 接收 %s（%s，来自 %s，从 %d 字节继续）",
                              name, human_size(size), addr[0], written)
            self._emit("start", {"id": tid, "name": name, "size": size,
                                 "direction": "recv", "kind": item_kind})

            fout = open(part, "ab" if written else "wb")
            try:
                since_ack = 0
                while written < size:
                    if self._stop.is_set():
                        raise ShareError("已停止")
                    k, b = _recv_frame(sock, cr)
                    if k == K_CANCEL:
                        raise ShareError("对端取消了传输")
                    if k != K_CHUNK or len(b) < 4:
                        raise ShareError(f"期望数据块，收到 {k}")
                    data = b[4:]
                    if not data or written + len(data) > size:
                        raise ShareError("数据块越界")
                    fout.write(data)
                    written += len(data)
                    since_ack += 1
                    self._emit("progress", {"id": tid, "name": name,
                                            "done": written, "total": size,
                                            "direction": "recv"})
                    if since_ack >= WINDOW_CHUNKS or written == size:
                        fout.flush()
                        os.fsync(fout.fileno())
                        _send_frame(sock, cr, K_ACK, _dump({"offset": written}))
                        since_ack = 0
                fout.flush()
                os.fsync(fout.fileno())
            finally:
                fout.close()

            if _sha256_file(part) != sha:
                # 保留 .part 供下次续传，但内容不对说明上次残留有问题，清掉重来
                try:
                    os.remove(part)
                    os.remove(meta)
                except OSError:
                    pass
                _send_frame(sock, cr, K_REJECT, _dump({"reason": "整体 sha256 校验失败"}))
                raise ShareError(f"接收 {name} 校验失败，已丢弃并保留重试能力")
            # 取名字和 os.replace 必须在同一把锁里：os.replace 会静默覆盖同名
            # 文件，两个连接若同时算到 "a (1).txt" 就会丢掉先落盘的那份。
            with self._save_lock:
                final = self._unique_path(name)
                os.replace(part, final)
            # os.replace 不走 Shell 通知；补一次变更通知，让 Explorer 立刻重取
            # 该路径的图标（覆盖同名 exe 时旧缓存条目才会失效）。
            _notify_shell_refresh(final)
            _unlink_quiet(meta)
            _send_frame(sock, cr, K_DONE, _dump({"ok": True, "sha": sha, "name": name}))
            with self._lock:
                self._done += 1
            get_logger().info("[文件共享] 已保存 %s（%s）→ %s", name, human_size(size), final)
            # 先发 received 再写剪贴板：GUI 是按队列顺序刷新记录的，反过来的话
            # "可粘贴"状态会被随后到达的"已保存"覆盖掉。
            self._emit("received", {"id": tid, "name": name, "size": size,
                                    "path": final, "sha": sha, "kind": item_kind})
            # 收到文字自动放进本机剪贴板（默认开），方便在对面直接 Ctrl+V。
            # 只做文字；图片需要再解码 PNG 回 DIB，一期不做。程序不监听剪贴板
            # 变化，因此不会产生"两边来回传"的回环。
            if item_kind == "pin":
                # 钉屏图片：直接交给 GUI 开置顶浮窗，不污染剪贴板、也不留文件。
                self._on_pin(final, tid, name)
            else:
                self._echo_clipboard(final, tid, name, item_kind)
            # 收完顺手清一次过期文本 .txt（其余文件/图片由用户自己删）。
            self._cleanup_text_txt()
        finally:
            with self._lock:
                self._active -= 1

    def _unique_path(self, name: str) -> str:
        base, ext = os.path.splitext(name)
        path = os.path.join(self.scfg.recv_dir, name)
        i = 1
        while os.path.exists(path):
            path = os.path.join(self.scfg.recv_dir, f"{base} ({i}){ext}")
            i += 1
        return path
