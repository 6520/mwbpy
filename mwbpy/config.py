"""配置读写与命令行覆盖。"""

import json
import os
import sys
from dataclasses import asdict, dataclass, field

DEFAULT_PORT = 25900
# 内置默认共享口令：单 exe 免配置文件时使用。两端运行同一个 exe，
# 内置口令天然一致，可直接握手；需要更高私密性时可用命令行 --key 覆盖。
# 必须与仓库根目录 config.json 的 shared_key 完全一致：一台带 config.json、
# 另一台只用单 exe（走内置默认值）时，两处差一个字符就会一直握手失败。
DEFAULT_SHARED_KEY = "8vRUlDIajXLd2ZUG"


def app_dir() -> str:
    """程序所在目录。

    单文件 exe 运行时会被 PyInstaller 解压到 %TEMP%\\_MEIxxxx\\，此时
    sys.executable 指向临时目录，用它定位「程序旁边的文件」(config.json、
    日志) 会失败。正确做法是取 sys.argv[0]——即用户实际双击的那个 exe 路径。
    """
    if getattr(sys, "frozen", False):
        p = sys.argv[0]
        if p:
            d = os.path.dirname(os.path.abspath(p))
            if d:
                return d
    # 开发态（python -m）或兜底
    return os.path.dirname(os.path.abspath(sys.executable))


@dataclass
class Config:
    role: str = "listen"            # listen=等待对方连入 / connect=主动连对方
    listen_port: int = DEFAULT_PORT
    peer_host: str = ""             # role=connect 时必填
    peer_port: int = DEFAULT_PORT
    shared_key: str = DEFAULT_SHARED_KEY  # 内置默认口令，两端一致；可被 --key/config.json 覆盖
    peer_side: str = "right"        # right/left/top/bottom：鼠标从这个边出去到对端
    name: str = ""                  # 显示用机器名，留空自动取主机名
    inject: bool = True             # False=只跑网络与状态机，不动真实输入（测试用）
    hooks: bool = True              # False=不装全局钩子（测试用）
    heartbeat: float = 2.0          # 心跳间隔（秒）
    dead_after: float = 8.0         # 多久收不到任何数据就判定断线
    log_level: str = "INFO"
    log_dir: str = ""
    # 对端鼠标进入本机时的位移缩放（按机器名区分；两端共享同一份 config）：
    # 留空或未配置该机器 → 自动按"本机物理宽度 / 对端物理宽度"缩放，
    # 消除两台电脑 DPI/分辨率差异。手动填值可覆盖自动值，如 {"DESKTOP-99LFME0": 1.5}。
    dpi_scale: dict = field(default_factory=dict)
    # config.json 实际加载路径（空=未从文件加载，用内置默认）。用于日志排查
    # "配置到底有没有生效"，避免单文件 exe 解压到临时目录后找不到旁边 config.json。
    loaded_from: str = ""
    # 被对端控制(remote_in)时，本机用户移动鼠标即可抢回控制权（防锁死安全网）；
    # 抢回后本机鼠标停止移动 grab_idle 秒，自动把控制权交还对端。
    grab: bool = True
    grab_at: int = 8        # 本机鼠标累计位移超过该像素数即抢回
    grab_idle: float = 3.0  # 抢回后本机鼠标停止移动多久（秒）就自动交还

    def normalized(self) -> "Config":
        if self.peer_side not in ("right", "left", "top", "bottom"):
            raise ValueError("peer_side 只能是 right / left / top / bottom")
        if self.role not in ("listen", "connect"):
            raise ValueError("role 只能是 listen 或 connect")
        if self.role == "connect" and not self.peer_host:
            raise ValueError("role=connect 时必须填写 peer_host（对方 IP）")
        if not self.shared_key:
            raise ValueError("shared_key 不能为空，两端必须一致")
        if not self.name:
            self.name = os.environ.get("COMPUTERNAME", "unknown")
        if not self.log_dir:
            # 日志放在程序旁边，但按"机器名"分子目录：这个项目文件夹会在两台电脑之间
            # 同步（百度网盘），共用一份 logs 会让 status.json 互相覆盖，连"是否已有
            # 实例在跑"的判断都会被对面那台的心跳骗成真的。
            if getattr(sys, "frozen", False):
                base = app_dir()
            else:
                base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            host = os.environ.get("COMPUTERNAME", "unknown")
            host = "".join(c if (c.isalnum() or c in "-_") else "_" for c in host)
            self.log_dir = os.path.join(base, "logs", host)
        self.listen_port = int(self.listen_port)
        self.peer_port = int(self.peer_port)
        return self

    @classmethod
    def load(cls, path: str) -> "Config":
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        cfg = cls(**known).normalized()
        cfg.loaded_from = path
        return cfg

    def save(self, path: str):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, ensure_ascii=False, indent=2)


def merge_args(cfg: Config, args) -> Config:
    """命令行参数优先于配置文件。"""
    if getattr(args, "role", None):
        cfg.role = args.role
    if getattr(args, "listen_port", None):
        cfg.listen_port = args.listen_port
    if getattr(args, "peer", None):
        host, _, port = args.peer.partition(":")
        cfg.peer_host = host
        if port:
            cfg.peer_port = int(port)
        cfg.role = "connect"
    if getattr(args, "key", None):
        cfg.shared_key = args.key
    if getattr(args, "side", None):
        cfg.peer_side = args.side
    if getattr(args, "no_inject", False):
        cfg.inject = False
    if getattr(args, "no_hooks", False):
        cfg.hooks = False
    if getattr(args, "log_level", None):
        cfg.log_level = args.log_level
    return cfg.normalized()
