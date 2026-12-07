# -*- coding: utf-8 -*-
"""本地备份：盯住一个文件夹，任何改动都按「原名 + 时间戳」复制一份到另一个文件夹。

设计要点（与定稿方案一致）：

- 纯本地、纯标准库：不碰 link / engine / hooks，不起网络，不改键鼠主链路。
- 以「轮询快照」为主。监视目录很可能就是网盘同步目录，ReadDirectoryChangesW
  在这种目录上丢事件、乱序很常见；轮询在任何文件系统上都成立。
- 流水线：变更 → 去抖 → 稳定判定 → sha256 去重 → .part + os.replace 原子落盘
  → sqlite3 索引。
- 源目录只读，永不删改；拒绝「目标在源内」或「源在目标内」，否则会无限套娃。
- 删除时源文件已不存在、拿不到内容，只写 _deleted.jsonl 墓碑，历史备份全留。
- 保留策略默认关闭；开启后清理走目标目录下的 .trash，不直接删文件。
- 索引库放在「程序所在目录」而不是备份目标目录：目标常被网盘同步，一个被长期
  占用、反复写入的 sqlite 会一直同步失败；账本本机化也避免两台机器互相覆盖。

本模块可以在工作线程里跑（start/stop），也可以同步调用（prepare/tick/close），
后者供 selftest.py 做离线验证。所有 IO 都在调用方给的线程里完成，GUI 需要通过
队列把事件切回 UI 线程。
"""

import fnmatch
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple

from .logbook import get_logger

INDEX_NAME = "_backup_index.sqlite3"
# 想临时改索引位置时可设这个环境变量（GUI 保存设置不会覆盖它）。
INDEX_DIR_ENV = "MWBPY_BACKUP_INDEX_DIR"
INDEX_SIDECARS = ("-journal", "-wal", "-shm")
TOMBSTONE_NAME = "_deleted.jsonl"
TRASH_NAME = ".trash"
PART_SUFFIX = ".part"

# 默认排除：Office 锁文件、下载中的半截文件、版本库、系统缩略图、网盘冲突副本。
DEFAULT_EXCLUDES = (
    "~$*", "*.tmp", "*.part", "*.crdownload", "*.~lock*",
    ".git", "__pycache__", "desktop.ini", "Thumbs.db",
    "*冲突副本*", "*conflicted copy*",
    # 同步盘 / 打包产物：这些文件每次编译或同步都会成批出现又立刻消失，
    # 会把「最近备份」刷成几百行同秒记录（看起来像条目挤在一起）。
    "*.baiduyun.uploading.cfg", "*.pyc", "build", "dist", "logs",
)

_CHUNK = 1024 * 1024
_MAX_PER_TICK = 20          # 一次 tick 最多备份多少个文件，避免全量基线时长时间不响应 stop
_MAX_RETRY = 3              # 复制期间源文件一直变，最多重试几次后强制接受
_MIN_FREE_BYTES = 64 * 1024 * 1024   # 目标盘至少留 64 MiB

_BAD_CHARS = '<>:"/\\|?*\x00'
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)
}


class BackupError(Exception):
    """配置或落盘失败。"""


class SourceChanged(Exception):
    """复制期间源文件还在变，这一份作废、下次重来。"""


@dataclass
class BackupConfig:
    src: str = ""                       # 被监视的文件夹（源，只读）
    dst: str = ""                       # 备份存放文件夹（目标）
    enabled: bool = False
    mirror_dirs: bool = True            # True=按相对目录镜像；False=目录压成文件名前缀
    exclude: Tuple[str, ...] = DEFAULT_EXCLUDES
    scan_interval: float = 1.5          # 扫描间隔（秒）
    debounce: float = 0.8               # 去抖窗口（秒）
    stability_checks: int = 2           # 连续几次快照一致才认为写完了
    max_file_mb: int = 0                # 0=不限；单文件大小上限
    retention_enabled: bool = False     # 保留策略默认关闭
    retention_days: int = 30
    retention_count: int = 0            # 0=不限；每个文件保留最近几份
    retention_max_mb: int = 0           # 0=不限；备份总容量上限
    # 索引库目录。留空 = 程序所在目录（mwbpy.exe 同级），绝不放备份目标目录。
    # 也可以用环境变量 MWBPY_BACKUP_INDEX_DIR 覆盖；自检传临时目录用这个字段。
    index_dir: str = ""

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "BackupConfig":
        d = data if isinstance(data, dict) else {}
        raw = d.get("exclude")
        if isinstance(raw, str):
            exclude = tuple(x.strip() for x in raw.replace("\n", ",").split(",") if x.strip())
        elif isinstance(raw, (list, tuple)):
            exclude = tuple(str(x).strip() for x in raw if str(x).strip())
        else:
            exclude = DEFAULT_EXCLUDES

        def _f(key, default, lo, hi):
            try:
                v = float(d.get(key, default))
            except (TypeError, ValueError):
                return default
            return min(max(v, lo), hi)

        def _i(key, default, lo, hi):
            try:
                v = int(d.get(key, default))
            except (TypeError, ValueError):
                return default
            return min(max(v, lo), hi)

        return cls(
            src=str(d.get("src") or "").strip(),
            dst=str(d.get("dst") or "").strip(),
            enabled=bool(d.get("enabled", False)),
            mirror_dirs=bool(d.get("mirror_dirs", True)),
            exclude=exclude or DEFAULT_EXCLUDES,
            scan_interval=_f("scan_interval", 1.5, 0.2, 60.0),
            debounce=_f("debounce", 0.8, 0.0, 30.0),
            stability_checks=_i("stability_checks", 2, 1, 10),
            max_file_mb=_i("max_file_mb", 0, 0, 1024 * 1024),
            retention_enabled=bool(d.get("retention_enabled", False)),
            retention_days=_i("retention_days", 30, 1, 3650),
            retention_count=_i("retention_count", 0, 0, 10000),
            retention_max_mb=_i("retention_max_mb", 0, 0, 1024 * 1024),
            index_dir=str(d.get("index_dir") or "").strip(),
        )

    def to_dict(self) -> dict:
        return {
            "src": self.src, "dst": self.dst, "enabled": self.enabled,
            "mirror_dirs": self.mirror_dirs, "exclude": list(self.exclude),
            "scan_interval": self.scan_interval, "debounce": self.debounce,
            "stability_checks": self.stability_checks, "max_file_mb": self.max_file_mb,
            "retention_enabled": self.retention_enabled,
            "retention_days": self.retention_days,
            "retention_count": self.retention_count,
            "retention_max_mb": self.retention_max_mb,
            "index_dir": self.index_dir,
        }


@dataclass
class _Snap:
    size: int
    mtime_ns: int
    sha256: str = ""


@dataclass
class _Pending:
    snap: _Snap
    last_change: float
    stable: int = 0
    retries: int = 0


@dataclass
class _State:
    sha256: str
    size: int
    mtime_ns: int
    backup_name: str
    ts: float


def _lp(path: str) -> str:
    """Windows 超长路径前缀。只在确实超长时加，避免影响 sqlite / 普通文件操作。"""
    p = os.path.abspath(path)
    if os.name == "nt" and len(p) > 240 and not p.startswith("\\\\?\\"):
        return "\\\\?\\" + p.replace("/", "\\")
    return p


def _safe_component(name: str) -> str:
    """把相对路径的一段压成合法文件名（用于「目录压前缀」模式）。"""
    out = "".join("_" if (c in _BAD_CHARS or ord(c) < 32) else c for c in name)
    out = out.rstrip(" .") or "_"
    if out.split(".")[0].upper() in _RESERVED:
        out = "_" + out
    return out


def _is_within(child: str, parent: str) -> bool:
    """child 是否等于 parent 或位于 parent 之下（纯字符串判断，路径可以不存在）。"""
    try:
        return os.path.commonpath((os.path.abspath(child), os.path.abspath(parent))) \
            == os.path.abspath(parent)
    except (ValueError, OSError):
        return False


def validate_paths(src: str, dst: str) -> Optional[str]:
    """返回错误文字；None 表示可以用。启动前必须过这一关。"""
    if not src or not dst:
        return "请先选择被监视文件夹和备份文件夹"
    s, d = os.path.abspath(src), os.path.abspath(dst)
    if not os.path.isdir(s):
        return "被监视文件夹不存在或不是文件夹"
    if s == d:
        return "备份文件夹不能就是被监视文件夹"
    if _is_within(d, s):
        return "备份文件夹不能放在被监视文件夹里面（备份动作会再次触发备份，无限循环）"
    if _is_within(s, d):
        return "被监视文件夹不能放在备份文件夹里面（镜像目录时备份可能落回源目录）"
    return None


# ---------- 索引库位置 ----------

_INDEX_DIR_CACHE: Dict[str, str] = {}
_INDEX_DIR_LOCK = threading.Lock()


def app_dir() -> str:
    """程序所在目录：冻结后是 mwbpy.exe 同级；源码运行时是项目根目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _dir_writable(path: str) -> bool:
    """用真实探针文件确认可写，别只信 os.access（UAC / 只读属性会骗人）。"""
    try:
        os.makedirs(_lp(path), exist_ok=True)
        probe = os.path.join(path, ".mwbpy_write_probe")
        with open(_lp(probe), "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(_lp(probe))
        return True
    except Exception:
        return False


def _candidate_index_dirs(cfg: "BackupConfig"):
    # 环境变量优先于配置字段：GUI 每次保存 gui.json 时不会把它覆盖掉。
    explicit = os.environ.get(INDEX_DIR_ENV, "").strip() or (cfg.index_dir or "").strip()
    if explicit:
        yield os.path.abspath(explicit)
    yield app_dir()                        # 默认：程序所在目录
    local = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    yield os.path.join(local, "MWBpy")     # 程序目录只读（如装在 Program Files）时
    yield os.path.abspath(cfg.dst or ".")  # 最后兜底，保证备份功能不因权限失效


def resolve_index_dir(cfg: "BackupConfig") -> str:
    """挑一个可写、且既不在源目录也不在备份目标目录内的索引目录。

    备份目标常被网盘同步：一个被长期占用、反复写入的 sqlite 会一直同步失败；
    源目录里放索引则会被自己扫到、反复备份，形成循环。
    """
    src = os.path.abspath(cfg.src) if cfg.src else ""
    dst = os.path.abspath(cfg.dst) if cfg.dst else ""
    key = "|".join((cfg.index_dir or "", os.environ.get(INDEX_DIR_ENV, ""),
                    app_dir(), src, dst))
    with _INDEX_DIR_LOCK:
        hit = _INDEX_DIR_CACHE.get(key)
    if hit and os.path.isdir(hit):
        return hit
    chosen = ""
    for d in _candidate_index_dirs(cfg):
        chosen = d
        if src and _is_within(d, src):
            continue
        if dst and _is_within(d, dst):
            continue
        if _dir_writable(d):
            with _INDEX_DIR_LOCK:
                _INDEX_DIR_CACHE[key] = d
            return d
    # 极端情况（候选全被排除或都不可写）：退回最后一个候选，至少功能可用。
    get_logger().warning("本地备份：找不到合适的索引目录，临时退回 %s", chosen)
    with _INDEX_DIR_LOCK:
        _INDEX_DIR_CACHE[key] = chosen
    return chosen


def index_path(cfg: "BackupConfig") -> str:
    """当前配置下索引库的完整路径。"""
    return os.path.join(resolve_index_dir(cfg), INDEX_NAME)


def _valid_sqlite(path: str) -> bool:
    if not os.path.isfile(_lp(path)):
        return False
    try:
        con = sqlite3.connect(_lp(path))
        try:
            con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        finally:
            con.close()
        return True
    except Exception:
        return False


def _purge_sidecars(paths) -> None:
    for p in paths:
        try:
            if os.path.isfile(_lp(p)):
                os.remove(_lp(p))
        except OSError:
            pass


_MIGRATE_LOCK = threading.Lock()


def migrate_legacy_index(cfg: "BackupConfig", new_path: str) -> bool:
    """把历史上放在备份目标目录的索引搬出来（幂等，绝不丢账本）。

    旧版本把 ``_backup_index.sqlite3`` 写在 cfg.dst 根下。备份目录同步到网盘时，
    这个被长期占用、反复写入的 sqlite 会一直同步失败。启动时把它整体 move 到
    新位置（状态 / 去重 / 最近备份列表全部保留），并清掉 journal/wal 临时文件，
    让目标目录不再有活数据库。旧进程还占着文件时不动它，下次启动自动重试。
    """
    # GUI 线程的 recent() 和 worker 线程的 prepare() 可能同时想迁移，加把锁。
    with _MIGRATE_LOCK:
        return _migrate_legacy_index(cfg, new_path)


def _migrate_legacy_index(cfg: "BackupConfig", new_path: str) -> bool:
    old = os.path.join(cfg.dst, INDEX_NAME) if cfg.dst else ""
    if not old or os.path.abspath(old) == os.path.abspath(new_path):
        return False
    sidecars = [old + s for s in INDEX_SIDECARS]
    if not any(os.path.isfile(_lp(p)) for p in [old] + sidecars):
        return False
    log = get_logger()
    try:
        os.makedirs(_lp(os.path.dirname(new_path)), exist_ok=True)
        if not os.path.isfile(_lp(old)):
            _purge_sidecars(sidecars)      # 只剩临时文件残留
            return False
        if os.path.isfile(_lp(new_path)):
            # 新账本已在使用（例如上次升级时旧进程占着文件、只能新建空库）。
            # 旧副本也不删，带时间戳留成 .legacy 便于人工找回，但必须离开同步目录。
            keep = f"{new_path}.legacy-{time.strftime('%Y%m%d-%H%M%S')}"
            shutil.move(_lp(old), _lp(keep))
        elif not _valid_sqlite(old):
            log.warning("本地备份：旧索引已损坏，跳过迁移，将新建空账本：%s", old)
            return False
        else:
            shutil.move(_lp(old), _lp(new_path))
        _purge_sidecars(sidecars)
        log.info("本地备份：索引已迁出备份目录 → %s（历史账本保留）", new_path)
        return True
    except Exception as exc:
        log.warning("本地备份：旧索引迁移失败（下次启动会重试）：%r", exc)
        return False


def make_backup_name(base: str, ts: float, seq: int = 0) -> str:
    """报告.docx → 报告.20261109-104500.docx；同一秒再改加 -001。"""
    stem, ext = os.path.splitext(_safe_component(base))
    stamp = datetime.fromtimestamp(ts).strftime("%Y%m%d-%H%M%S")
    tail = "" if seq <= 0 else f"-{seq:03d}"
    return f"{stem}.{stamp}{tail}{ext}"


class BackupWatcher:
    """单线程轮询备份器。start()/stop() 给 GUI 用；prepare()/tick()/close() 给自检用。"""

    def __init__(self, cfg: BackupConfig,
                 on_event: Optional[Callable[[str, dict], None]] = None):
        self.cfg = cfg
        self.on_event = on_event
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._con: Optional[sqlite3.Connection] = None
        self._index_path = ""             # 首次用到时才解析，避免每次开窗口都探测磁盘
        self._snap: Dict[str, _Snap] = {}
        self._state: Dict[str, _State] = {}
        self._pending: Dict[str, _Pending] = {}
        self._first_scan = True
        self._baseline_requested = False
        self._last_error = ""
        self._last_backup_ts = 0.0
        self._total_backups = 0
        self._lock = threading.Lock()   # 保护 stats() 读取的计数
        self._ready = threading.Event()  # prepare() 完成（含基线扫描）后才放行 start()
        self._start_error = ""

    # ---------- 生命周期 ----------

    def index_path(self) -> str:
        """索引库路径：程序所在目录（不是备份目标目录），解析一次后缓存。"""
        if not self._index_path:
            self._index_path = index_path(self.cfg)
        return self._index_path

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        err = validate_paths(self.cfg.src, self.cfg.dst)
        if err:
            raise BackupError(err)
        os.makedirs(_lp(self.cfg.dst), exist_ok=True)
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._start_error = ""
        self._thread = threading.Thread(target=self._run, name="backup-worker", daemon=True)
        self._thread.start()
        # 必须等基线扫描做完再返回：否则「刚启用就存盘」的文件会被当成基线内容
        # 吞掉，永远不备份。等不到就把真实原因抛给调用方，不静默失败。
        if not self._ready.wait(timeout=30.0):
            # 不能只抛错就走：那样线程还在后台继续 prepare，用户以为没启用，
            # 实际上等会儿会突然开始写备份。先让它自己收尾退出。
            self._stop.set()
            raise BackupError("备份线程启动超时（源目录太大或磁盘无响应）")
        if self._start_error:
            raise BackupError(self._start_error)

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=timeout)
        # 超时说明还在复制大文件：保留线程引用，start() 就不会再起第二个写同一个索引
        if t is None or not t.is_alive():
            self._thread = None

    def _run(self) -> None:
        log = get_logger()
        try:
            self.prepare()
        except Exception as exc:
            self._start_error = f"初始化失败：{exc}"
            self._last_error = repr(exc)
            log.error("本地备份启动失败：%r", exc)
            self._emit("error", {"message": self._start_error})
            self._ready.set()
            self.close()
            return
        self._ready.set()
        log.info("本地备份已启动：%s → %s（间隔 %.1fs，去抖 %.1fs）",
                 self.cfg.src, self.cfg.dst,
                 self.cfg.scan_interval, self.cfg.debounce)
        self._emit("started", {"src": self.cfg.src, "dst": self.cfg.dst})
        try:
            # prepare() 里已经做过基线 tick，之后按间隔轮询
            while not self._stop.wait(self.cfg.scan_interval):
                self.tick()
        except Exception as exc:
            self._last_error = repr(exc)
            log.error("本地备份线程异常退出：%r", exc)
            self._emit("error", {"message": str(exc)})
        finally:
            self.close()
            log.info("本地备份已停止")
            self._emit("stopped", {})

    def prepare(self) -> None:
        """打开索引、恢复上次状态、清理半截 .part、执行基线扫描、应用保留策略。"""
        err = validate_paths(self.cfg.src, self.cfg.dst)
        if err:
            raise BackupError(err)
        os.makedirs(_lp(self.cfg.dst), exist_ok=True)
        # 索引在程序所在目录；老版本放在 cfg.dst 的那份，首次启动自动搬过来。
        idx = self.index_path()
        os.makedirs(_lp(os.path.dirname(idx)), exist_ok=True)
        migrate_legacy_index(self.cfg, idx)
        self._con = sqlite3.connect(_lp(idx))
        self._con.executescript(
            """
            CREATE TABLE IF NOT EXISTS state (
                relpath TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL DEFAULT '',
                size INTEGER NOT NULL DEFAULT 0,
                mtime_ns INTEGER NOT NULL DEFAULT 0,
                backup_name TEXT NOT NULL DEFAULT '',
                ts REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS backups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                relpath TEXT NOT NULL,
                backup_name TEXT NOT NULL,
                rel_target TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size INTEGER NOT NULL,
                ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_backups_ts ON backups(ts DESC);
            """
        )
        self._con.commit()
        self._load_state()
        self._cleanup_parts()
        if self.cfg.retention_enabled:
            self._apply_retention()
        # 第一次扫描只建立基线：已经存在的文件不会在开程序时被全量备份一遍，
        # 也让「程序重启」后未改动的文件不会被误判成新增。
        self.tick()

    def close(self) -> None:
        con, self._con = self._con, None
        if con is not None:
            try:
                con.commit()
                con.close()
            except Exception:
                pass

    def request_baseline(self) -> None:
        """一键补做全量基线：把当前所有文件都排进队列（内容相同的仍会被 sha256 去重）。"""
        self._baseline_requested = True

    # ---------- 每轮扫描 ----------

    def tick(self, now: Optional[float] = None) -> None:
        """扫一次、更新队列、处理已稳定的项。now 可注入，便于离线自检。"""
        now = time.time() if now is None else now
        log = get_logger()
        # 源目录可能是网盘同步目录 / U 盘：短暂掉线时 os.walk 会返回空，
        # 若照常比对就会把整批文件误判成「被删除」并清空索引。跳过本轮即可。
        if not os.path.isdir(self.cfg.src):
            if not getattr(self, "_src_gone", False):
                log.warning("本地备份：源目录暂时不可访问，跳过本轮（不判定删除）")
                self._src_gone = True
            return
        self._src_gone = False
        try:
            current = self._scan()
        except Exception as exc:
            self._last_error = repr(exc)
            # 掉线的网盘目录会连续几分钟每轮都报错，日志别把界面刷爆
            ts = time.time()
            if ts - getattr(self, "_scan_warn_ts", 0) >= 30:
                self._scan_warn_ts = ts
                log.warning("本地备份扫描失败，跳过本轮（不判定删除）：%r", exc)
                self._emit("error", {"message": f"扫描失败：{exc}"})
            return

        if self._first_scan:
            # 恢复索引里的 sha256 作为基线，重启后内容未变的文件不会重复备份
            for rel, st in current.items():
                known = self._state.get(rel)
                if known and known.size == st.size and known.mtime_ns == st.mtime_ns:
                    st.sha256 = known.sha256
            self._snap = current
            self._first_scan = False
            return

        if self._baseline_requested:
            self._baseline_requested = False
            for rel, st in current.items():
                self._mark_pending(rel, st, now)
        else:
            for rel in set(self._snap) - set(current):
                self._on_deleted(rel, now)
            for rel, st in current.items():
                old = self._snap.get(rel)
                if old is None or (old.size, old.mtime_ns) != (st.size, st.mtime_ns):
                    self._mark_pending(rel, st, now)

        # 稳定判定：每次 tick 都用最新 stat 推进，不依赖 _snap 是否已更新
        done = 0
        for rel, p in list(self._pending.items()):
            st = current.get(rel)
            if st is None:
                self._pending.pop(rel, None)
                continue
            if (st.size, st.mtime_ns) == (p.snap.size, p.snap.mtime_ns):
                p.stable += 1
            else:
                p.snap, p.stable, p.last_change = st, 1, now
            if now - p.last_change < self.cfg.debounce:
                continue
            if p.stable < self.cfg.stability_checks:
                continue
            if done >= _MAX_PER_TICK:
                continue
            done += 1
            try:
                self._backup_one(rel, p.snap, now)
                self._pending.pop(rel, None)
            except SourceChanged:
                if p.retries >= _MAX_RETRY:
                    log.warning("本地备份：%s 持续变化超过 %d 次，跳过本轮", rel, _MAX_RETRY)
                    self._pending.pop(rel, None)
                else:
                    p.retries += 1
                    p.stable, p.last_change = 0, now
            except Exception as exc:
                self._last_error = repr(exc)
                log.warning("本地备份失败 %s：%r", rel, exc)
                self._emit("error", {"message": f"{rel}：{exc}"})
                self._pending.pop(rel, None)

        self._snap = current

    def _mark_pending(self, rel: str, st: _Snap, now: float) -> None:
        p = self._pending.get(rel)
        if p is None or (p.snap.size, p.snap.mtime_ns) != (st.size, st.mtime_ns):
            self._pending[rel] = _Pending(snap=st, last_change=now)
        # 内容没变但 mtime 被刷新：保留原有去抖窗口，不重新开始计时

    # ---------- 扫描 ----------

    def _excluded(self, rel: str) -> bool:
        # 逐段匹配，而不是只比 basename：子目录里的 .git / __pycache__ 以前
        # 传进来是 "sub/.git"，和模式 ".git" 对不上，整棵目录树都被扫进来了。
        parts = [p.lower() for p in rel.split("/")]
        whole = rel.lower()
        # 旧版本保存的 gui.json 里没有这条排除规则，不会随程序升级自动更新；
        # 在这里无条件挡掉同步盘上传占位文件，否则「最近备份」会被成批的
        # 「已删除」记录刷屏，看起来就像条目互相挤压重叠。
        if whole.endswith(".baiduyun.uploading.cfg"):
            return True
        for pat in self.cfg.exclude:
            low = pat.lower()
            if any(fnmatch.fnmatch(p, low) for p in parts) or fnmatch.fnmatch(whole, low):
                return True
        return False

    def _scan(self) -> Dict[str, _Snap]:
        root = _lp(self.cfg.src)
        out: Dict[str, _Snap] = {}
        errors: List[OSError] = []
        # os.walk 默认静默吞掉「某个子目录打不开」的错误。网盘同步/U 盘掉线时
        # 会返回一份残缺快照，tick 会把它当成"整批文件被删除"，写墓碑并清索引。
        # 收集错误并整轮作废，宁可这一轮不备份，也不能误判删除。
        def _on_error(exc):
            errors.append(exc)

        for dirpath, dirnames, filenames in os.walk(root, onerror=_on_error):
            rel_dir = os.path.relpath(dirpath, root)
            rel_dir = "" if rel_dir == "." else rel_dir.replace("\\", "/")
            dirnames[:] = [
                d for d in dirnames
                if not self._excluded(d if not rel_dir else f"{rel_dir}/{d}")
            ]
            for fn in filenames:
                rel = fn if not rel_dir else f"{rel_dir}/{fn}"
                if self._excluded(rel):
                    continue
                try:
                    st = os.stat(os.path.join(dirpath, fn))
                except OSError:
                    # 文件正被别的程序独占/刚被替换：这一轮拿不到 stat。
                    # 保留上一轮快照，别把它当成「已删除」写墓碑、清索引。
                    prev = self._snap.get(rel)
                    if prev is not None:
                        out[rel] = prev
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                out[rel] = _Snap(int(st.st_size), int(st.st_mtime_ns))
        if errors:
            raise OSError(f"源目录有 {len(errors)} 个子目录读取失败：{errors[0]}")
        return out

    # ---------- 备份一个文件 ----------

    def _src_path(self, rel: str) -> str:
        return _lp(os.path.join(self.cfg.src, *rel.split("/")))

    def _outdir(self, rel: str) -> str:
        parts = rel.split("/")[:-1]
        if self.cfg.mirror_dirs and parts:
            return os.path.join(self.cfg.dst, *[_safe_component(p) for p in parts])
        return self.cfg.dst

    def _name(self, rel: str, ts: float, seq: int) -> str:
        parts = rel.split("/")
        if not self.cfg.mirror_dirs and len(parts) > 1:
            prefix = "_".join(_safe_component(p) for p in parts[:-1])
            return make_backup_name(f"{prefix}_{parts[-1]}", ts, seq)
        return make_backup_name(parts[-1], ts, seq)

    def _backup_one(self, rel: str, snap: _Snap, now: float) -> None:
        log = get_logger()
        # 先用不带 \\?\ 前缀的普通路径做边界校验：abspath 对带前缀的长路径
        # 不保证返回同一形式，超长路径会被误判成「源目录之外」而拒绝备份。
        plain = os.path.join(self.cfg.src, *rel.split("/"))
        if not _is_within(os.path.abspath(plain), os.path.abspath(self.cfg.src)):
            raise BackupError("拒绝备份源目录之外的路径")
        src = _lp(plain)
        st = os.stat(src)
        size, mtime_ns = int(st.st_size), int(st.st_mtime_ns)
        limit = self.cfg.max_file_mb * 1024 * 1024
        if limit and size > limit:
            log.info("本地备份跳过超大文件 %s（%d MiB > %d MiB）",
                     rel, size // (1024 * 1024), self.cfg.max_file_mb)
            return
        try:
            free = shutil.disk_usage(self.cfg.dst).free
        except OSError:
            free = 0
        if free and free < size + _MIN_FREE_BYTES:
            raise BackupError(f"备份盘剩余空间不足（需要 {size + _MIN_FREE_BYTES} 字节，可用 {free}）")

        outdir = self._outdir(rel)
        os.makedirs(_lp(outdir), exist_ok=True)
        seq = 0
        while True:
            final = os.path.join(outdir, self._name(rel, now, seq))
            if not os.path.exists(_lp(final)):
                break
            seq += 1
            if seq > 999:
                raise BackupError("同一秒备份次数过多")
        part = final + PART_SUFFIX

        digest = hashlib.sha256()
        try:
            # 边读边算 hash，只读一遍源文件
            with open(src, "rb") as fi, open(_lp(part), "wb") as fo:
                while True:
                    chunk = fi.read(_CHUNK)
                    if not chunk:
                        break
                    fo.write(chunk)
                    digest.update(chunk)
                fo.flush()
                os.fsync(fo.fileno())
            sha = digest.hexdigest()
            # 复制期间源文件又变了：这一份可能是半截文件，作废重来
            st2 = os.stat(src)
            if (int(st2.st_size), int(st2.st_mtime_ns)) != (size, mtime_ns):
                raise SourceChanged()
        except SourceChanged:
            self._remove(part)
            raise
        except Exception:
            self._remove(part)
            raise

        rel_target = os.path.relpath(final, self.cfg.dst).replace("\\", "/")
        last = self._state.get(rel)
        if last and last.sha256 == sha:
            # 内容没变（只是保存了一次 / 改了时间戳）：不产生新副本
            self._remove(part)
            self._upsert_state(rel, _State(sha, size, mtime_ns, last.backup_name, now))
            self._emit("dedup", {"relpath": rel})
            log.debug("本地备份去重：%s 内容未变", rel)
            return

        os.replace(_lp(part), _lp(final))
        self._upsert_state(rel, _State(sha, size, mtime_ns, os.path.basename(final), now))
        self._insert_backup(rel, os.path.basename(final), rel_target, sha, size, now)
        with self._lock:
            self._last_backup_ts = now
            self._total_backups += 1
        self._emit("backup", {
            "relpath": rel, "backup_name": os.path.basename(final),
            "rel_target": rel_target, "size": size, "ts": now, "dst": self.cfg.dst,
        })
        log.info("本地备份：%s → %s（%d 字节）", rel, os.path.basename(final), size)

    def _on_deleted(self, rel: str, now: float) -> None:
        last = self._state.pop(rel, None)
        self._pending.pop(rel, None)
        self._delete_state(rel)
        record = {
            "ts": now,
            "time": datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S"),
            "relpath": rel,
            "last_backup": last.backup_name if last else None,
        }
        try:
            with open(_lp(os.path.join(self.cfg.dst, TOMBSTONE_NAME)), "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            get_logger().warning("写删除墓碑失败：%r", exc)
        self._emit("deleted", record)
        get_logger().info("本地备份：%s 已删除，保留历史备份并写墓碑", rel)

    # ---------- 索引 ----------

    def _load_state(self) -> None:
        assert self._con is not None
        self._state = {}
        for rel, sha, size, mtime_ns, name, ts in self._con.execute(
                "SELECT relpath, sha256, size, mtime_ns, backup_name, ts FROM state"):
            self._state[rel] = _State(sha, size, mtime_ns, name, ts)
        row = self._con.execute("SELECT COUNT(*), COALESCE(MAX(ts), 0) FROM backups").fetchone()
        self._total_backups = int(row[0] or 0)
        self._last_backup_ts = float(row[1] or 0)

    def _upsert_state(self, rel: str, s: _State) -> None:
        assert self._con is not None
        self._state[rel] = s
        self._con.execute(
            "INSERT OR REPLACE INTO state(relpath, sha256, size, mtime_ns, backup_name, ts)"
            " VALUES (?,?,?,?,?,?)",
            (rel, s.sha256, s.size, s.mtime_ns, s.backup_name, s.ts))
        self._con.commit()

    def _delete_state(self, rel: str) -> None:
        if self._con is None:
            return
        self._con.execute("DELETE FROM state WHERE relpath=?", (rel,))
        self._con.commit()

    def _insert_backup(self, rel, name, rel_target, sha, size, ts) -> None:
        assert self._con is not None
        self._con.execute(
            "INSERT INTO backups(relpath, backup_name, rel_target, sha256, size, ts)"
            " VALUES (?,?,?,?,?,?)", (rel, name, rel_target, sha, size, ts))
        self._con.commit()

    # ---------- 启动清理 / 保留策略 ----------

    def _remove(self, path: str) -> None:
        try:
            os.remove(_lp(path))
        except OSError:
            pass

    def _to_trash(self, rel_path: str) -> None:
        """把目标目录下的一个相对路径移进 .trash，不直接删除。"""
        src = os.path.join(self.cfg.dst, *rel_path.split("/"))
        if not os.path.exists(_lp(src)):
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S%f")
        dst = os.path.join(self.cfg.dst, TRASH_NAME, stamp + "-" + os.path.basename(rel_path))
        os.makedirs(_lp(os.path.dirname(dst)), exist_ok=True)
        try:
            os.replace(_lp(src), _lp(dst))
        except OSError as exc:
            get_logger().warning("移动到 .trash 失败 %s：%r", rel_path, exc)

    def _cleanup_parts(self) -> None:
        """上次断电/崩溃留下的半截 .part 无法判定完整性，移到 .trash 而不是直接删。"""
        root = _lp(self.cfg.dst)
        n = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != TRASH_NAME]
            for fn in filenames:
                if not fn.endswith(PART_SUFFIX):
                    continue
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, root).replace("\\", "/")
                self._to_trash(rel)
                n += 1
        if n:
            get_logger().info("本地备份：清理 %d 个上次残留的半截文件（已移入 %s）", n, TRASH_NAME)

    def _apply_retention(self) -> None:
        """按天数 / 每文件份数 / 总容量清理；默认关闭，清理一律走 .trash。"""
        assert self._con is not None
        if not self.cfg.retention_enabled:
            return
        rows = self._con.execute(
            "SELECT id, relpath, rel_target, size, ts FROM backups ORDER BY ts DESC"
        ).fetchall()
        now = time.time()
        keep_ids = set()
        per_file: Dict[str, int] = {}
        total = 0
        max_bytes = self.cfg.retention_max_mb * 1024 * 1024
        cutoff = now - self.cfg.retention_days * 86400
        for bid, rel, rel_target, size, ts in rows:
            if ts < cutoff:
                continue
            if self.cfg.retention_count:
                per_file[rel] = per_file.get(rel, 0) + 1
                if per_file[rel] > self.cfg.retention_count:
                    continue
            if max_bytes and total + size > max_bytes:
                continue
            total += size
            keep_ids.add(bid)
        doomed = [r for r in rows if r[0] not in keep_ids]
        for bid, _rel, rel_target, _size, _ts in doomed:
            self._to_trash(rel_target)
            self._con.execute("DELETE FROM backups WHERE id=?", (bid,))
        if doomed:
            self._con.commit()
            get_logger().info("本地备份：保留策略清理 %d 份（已移入 %s）", len(doomed), TRASH_NAME)

    # ---------- 对外查询 ----------

    def recent(self, n: int = 30) -> List[dict]:
        """最近备份列表。用独立短连接只读，避免跨线程共用同一个 sqlite 连接。"""
        path = self.index_path()
        if not os.path.isfile(path):
            # 还没启动过 watcher（例如开机后直接看备份页）：这里也顺手做一次
            # 幂等的旧索引迁移，保证升级后历史记录不会突然变成空列表。
            migrate_legacy_index(self.cfg, path)
        if not os.path.isfile(path):
            return []
        try:
            con = sqlite3.connect(path)
            try:
                rows = con.execute(
                    "SELECT relpath, backup_name, rel_target, size, ts FROM backups"
                    " ORDER BY ts DESC LIMIT ?", (n,)).fetchall()
            finally:
                con.close()
            return [{
                "relpath": r[0], "backup_name": r[1], "rel_target": r[2],
                "size": r[3], "ts": r[4],
            } for r in rows]
        except sqlite3.Error:
            return []

    def stats(self) -> dict:
        with self._lock:
            total, last_ts = self._total_backups, self._last_backup_ts
        return {
            "running": bool(self._thread and self._thread.is_alive()),
            "pending": len(self._pending),
            "total": total,
            "last_ts": last_ts,
            "last_error": self._last_error,
            "src": self.cfg.src,
            "dst": self.cfg.dst,
        }

    def _emit(self, kind: str, data: dict) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(kind, data)
        except Exception:
            pass
