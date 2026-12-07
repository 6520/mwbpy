"""离线自检：不接管真实输入，只验证算法、协议、状态机与重连守护。

运行：python selftest.py
"""

import hashlib
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mwbpy import backup as BK  # noqa: E402
from mwbpy import crypto, protocol as P  # noqa: E402
from mwbpy import share as SH  # noqa: E402
from mwbpy.config import Config  # noqa: E402
from mwbpy.link import Link  # noqa: E402

RESULTS = []


def check(name, fn):
    try:
        fn()
        RESULTS.append((name, True, ""))
        print(f"[PASS] {name}")
    except Exception as exc:
        RESULTS.append((name, False, repr(exc)))
        print(f"[FAIL] {name}: {exc!r}")
        traceback.print_exc()


# ---------- 1. ChaCha20 官方测试向量 ----------

def test_chacha_vector():
    key = bytes(range(32))
    nonce = bytes.fromhex("000000090000004a00000000")
    out = crypto.chacha20_block(key, 1, nonce)
    expect = bytes.fromhex(
        "10f1e7e4d13b5915500fdd1fa32071c4"
        "c7d1f4c733c068030422aa9ac3d46c4e"
        "d2826446079faa0914c2d705d98b02a2"
        "b5129cd1de164eb9cbd083e8a2503c4e"
    )
    assert out == expect, "ChaCha20 块函数与 RFC 8439 向量不一致"


def test_crypto_roundtrip():
    a = crypto.SessionCrypto("口令-A")
    b = crypto.SessionCrypto("口令-A")
    for i in range(50):
        msg = f"消息{i}".encode()
        assert b.open(a.seal(msg)) == msg

    # 篡改必须被发现
    a2 = crypto.SessionCrypto("口令-A")
    sealed = bytearray(a2.seal(b"hello"))
    sealed[-1] ^= 0xFF
    try:
        crypto.SessionCrypto("口令-A").open(bytes(sealed))
        raise AssertionError("篡改后的帧没有被拒绝")
    except ValueError as exc:
        assert "校验失败" in str(exc)

    # 密钥不一致必须握不上
    try:
        crypto.SessionCrypto("口令-B").open(crypto.SessionCrypto("口令-A").seal(b"x"))
        raise AssertionError("不同口令之间竟然解密成功")
    except ValueError:
        pass


# ---------- 2. 协议编解码 ----------

def test_protocol():
    cases = [
        (P.encode_move(120, -300), {"dx": 120, "dy": -300}),
        (P.encode_button(1, True), {"idx": 1, "down": True}),
        (P.encode_wheel(240), {"delta": 240}),
        (P.encode_key(0x41, 0x1E, True, False), {"vk": 0x41, "up": True, "scan": 0x1E}),
        (P.encode_cross("right", 0.25), {"side": "right"}),
        (P.encode_return("left"), {"side": "left"}),
    ]
    for raw, expect in cases:
        t, data = P.decode(raw)
        for k, v in expect.items():
            assert data[k] == v, f"{k} 不符：{data[k]} != {v}"

    # 位移越界要被夹住而不是溢出报错
    t, data = P.decode(P.encode_move(99999, -99999))
    assert (data["dx"], data["dy"]) == (32767, -32768)


# ---------- 3. 配置校验 ----------

def test_config():
    c = Config(role="connect", peer_host="", shared_key="k")
    try:
        c.normalized()
        raise AssertionError("connect 模式没填 IP 竟然通过校验")
    except ValueError as exc:
        assert "peer_host" in str(exc)

    c2 = Config(role="listen", shared_key="k").normalized()
    assert c2.name, "机器名没有自动补全"
    assert c2.log_dir, "日志目录没有自动补全"


def test_config_side():
    try:
        Config(role="listen", shared_key="k", peer_side="diagonal").normalized()
        raise AssertionError("非法方向没有被拒绝")
    except ValueError:
        pass


# ---------- 4. 状态机（用假链路，不碰真实输入）---------

class FakeLink:
    def __init__(self, connected=True):
        self.connected = connected
        self.sent = []

    def send(self, msg):
        self.sent.append(msg)
        return True


def test_engine_state_machine():
    from mwbpy import win32 as W
    from mwbpy.engine import Engine

    cfg = Config(role="listen", shared_key="k", peer_side="right", inject=False, hooks=False).normalized()
    link = FakeLink()
    eng = Engine(cfg, link)
    left, top, w, h = eng.geometry()
    right_edge = left + w - 1
    y = top + h // 2

    # 从屏幕中间往右边撞出去（必须"先离开边缘"才允许跨屏，模拟真实操作）
    eng.on_mouse_move(left + w // 2, y)
    swallow = eng.on_mouse_move(right_edge, y)
    assert swallow is True, "撞边的那一帧应该被吞掉"
    assert eng.mode == "remote_out", f"状态没切换：{eng.mode}"
    assert link.sent and link.sent[-1][0] == P.CROSS, "没有发出 CROSS"

    # remote_out 下钩子事件只吞不转发，位移来自 Raw Input 物理增量：
    # 往累加器塞一次 (5,3)，等合批线程取走并发出 MOVE 帧。
    n_before = len(link.sent)
    with W._raw_lock:
        W._raw_dx, W._raw_dy = 5, 3
    for _ in range(50):
        if any(m[0] == P.MOVE for m in link.sent[n_before:]):
            break
        time.sleep(0.01)
    moves = [m for m in link.sent[n_before:] if m[0] == P.MOVE]
    assert moves, "遥控状态下没有转发位移"
    dx, dy = P.decode(moves[-1])[1]["dx"], P.decode(moves[-1])[1]["dy"]
    assert (dx, dy) == (5, 3), f"位移算错了：{(dx, dy)}"

    # 键盘在遥控状态下应被吞掉并转发
    assert eng.on_key(0x41, 0x1E, False, False) is True
    assert any(m[0] == P.KEY for m in link.sent)

    # 对端说"我从左边出去了"，本机应在右边缘接住光标
    eng.on_message(P.CROSS, {"side": "left", "y_norm": 0.5})
    assert eng.mode == "remote_in"
    assert eng._vpos[0] >= left + w - 3, f"进入点应在右边缘：{eng._vpos}"

    # 对端把鼠标继续往右推，越界后应把控制权还回去
    for _ in range(60):
        eng.on_message(P.MOVE, {"dx": 40, "dy": 0})
        if eng.mode == "local":
            break
    assert eng.mode == "local", "光标退出边界后没有交还控制权"
    assert any(m[0] == P.RETURN for m in link.sent), "没有发出 RETURN"


def test_panic_hotkey():
    from mwbpy.engine import Engine
    cfg = Config(role="listen", shared_key="k", inject=False, hooks=False).normalized()
    link = FakeLink()
    eng = Engine(cfg, link)
    eng.mode = "remote_out"
    eng.on_key(0x11, 0x1D, False, False)   # Ctrl 按下
    eng.on_key(0x12, 0x38, False, False)   # Alt 按下
    eng.on_key(0x51, 0x10, False, False)   # Q 按下
    assert eng.mode == "local", "Ctrl+Alt+Q 没有收回控制权"


def test_disconnect_forces_local():
    from mwbpy.engine import Engine
    cfg = Config(role="listen", shared_key="k", inject=False, hooks=False).normalized()
    link = FakeLink()
    eng = Engine(cfg, link)
    eng.mode = "remote_out"
    link.connected = False
    eng.on_mouse_move(10, 10)
    assert eng.mode == "local", "断线后没有强制回到本机"


def test_in_scale_is_unity():
    """跨屏鼠标的位移缩放必须恒为 1.0（不按 DPI / 宽度比缩放）。

    推导：DPI 感知 Windows 下 1 逻辑像素物理尺寸恒定（=1/96 英寸），光标走逻辑像素，
    屏幕 DPI / 分辨率 / 扩展屏 / 投影仪都不影响手感；转发的是设备原生计数(mickey)，
    接收端按自己鼠标的 CPI+速度设置折算逻辑像素，与屏幕 DPI 无关。因此正确系数=1.0。
    之前按 DPI 比 / 宽度比缩放，是在错误轴上做过大修正，导致两方向互为倒数、永远顾一头。
    本护栏确保任何 DPI / 屏宽组合都返回 1.0；config.dpi_scale 手动逃生口才覆盖。
    """
    from mwbpy import win32 as W
    from mwbpy.engine import Engine

    cfg = Config(role="listen", shared_key="k", peer_side="right",
                 inject=False, hooks=False).normalized()
    link = FakeLink()
    eng = Engine(cfg, link)
    eng.mode = "remote_in"
    eng._vpos = (100, 100)
    old_dp = W.dpi_for_point
    old_sys = W.get_system_dpi
    try:
        # 各种 DPI / 屏宽组合都必须返回 1.0
        for (vs_w, vs_h, pw, ph, sd, ld) in [
            (1920, 1080, 2880, 1800, 192, 96),   # 100% 收 200%
            (2880, 1800, 1920, 1080, 96, 192),    # 200% 收 100%
            (1920, 1080, 1920, 1080, 96, 96),     # 同 DPI
            (1920, 1080, 2880, 1800, 144, 96),    # 混合 150%/100%
        ]:
            eng._vscreen = (0, 0, vs_w, vs_h)
            link.peer_screen = {"w": pw, "h": ph, "dpi": sd, "mspeed": 10}
            W.dpi_for_point = lambda x, y, _ld=ld: float(_ld)
            W.get_system_dpi = lambda _ld=ld: float(_ld)
            got = eng._in_scale(src_dpi=sd)
            assert abs(got - 1.0) < 1e-9, (vs_w, pw, got)
        # 异常握手（无 w / 无 dpi）也安全返回 1.0
        eng._vscreen = (0, 0, 1920, 1080)
        link.peer_screen = {}
        assert abs(eng._in_scale() - 1.0) < 1e-9, eng._in_scale()
    finally:
        W.dpi_for_point = old_dp
        W.get_system_dpi = old_sys


def test_in_scale_manual_override():
    """config.dpi_scale 仍作为手动逃生口：按机器名配置时覆盖 1.0。"""
    from mwbpy.engine import Engine

    cfg = Config(role="listen", shared_key="k", peer_side="right",
                 inject=False, hooks=False,
                 dpi_scale={"mydesktop": 1.5}).normalized()
    link = FakeLink()
    eng = Engine(cfg, link)
    eng.cfg.name = "mydesktop"   # 模拟本机名为配置里对应的键
    eng.mode = "remote_in"
    eng._vpos = (100, 100)
    link.peer_screen = {"w": 2880, "h": 1800, "dpi": 192, "mspeed": 10}
    assert abs(eng._in_scale(src_dpi=96) - 1.5) < 1e-9, eng._in_scale(src_dpi=96)


# ---------- 5. 真实 socket：握手 / 收发 / 断线自动重连 ----------

def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_link_handshake_and_reconnect():
    port = _free_port()
    got = []
    states = []

    srv_cfg = Config(role="listen", listen_port=port, shared_key="testkey", name="S1").normalized()
    cli_cfg = Config(role="connect", peer_host="127.0.0.1", peer_port=port, shared_key="testkey", name="C1").normalized()

    srv = Link(srv_cfg, lambda t, p: got.append((t, p)), lambda s, d: states.append(("S", s)))
    cli = Link(cli_cfg, lambda t, p: None, lambda s, d: states.append(("C", s)))
    srv.start()
    cli.start()
    try:
        deadline = time.time() + 10
        while time.time() < deadline and not (srv.connected and cli.connected):
            time.sleep(0.1)
        assert srv.connected and cli.connected, "两端未能建立连接"

        # 数据能通
        cli.send(P.encode_move(7, -9))
        deadline = time.time() + 3
        while time.time() < deadline and not got:
            time.sleep(0.05)
        assert got, "对端没收到 MOVE 帧"
        assert got[0][1].get("dx") == 7 and got[0][1].get("dy") == -9, got[0][1]

        # 粗暴掐断服务端这条 socket，模拟 MWB 那种"对端关掉"的情况
        srv._active_sock.close()
        # 先等"断线被上报"，再等重连回来：connected 标志在回调触发前还是 True，
        # 反过来的顺序会踩竞态（曾经因此误报"重连状态没有上报"）。
        deadline = time.time() + 20
        while time.time() < deadline and not any(x[1] == "reconnecting" for x in states):
            time.sleep(0.1)
        assert any(x[1] == "reconnecting" for x in states), "重连状态没有上报"
        deadline = time.time() + 20
        while time.time() < deadline and not (cli.connected and srv.connected):
            time.sleep(0.2)
        assert cli.connected, "客户端没有自动重连回来"
        assert srv.connected, "服务端没有接受重连"
    finally:
        cli.stop()
        srv.stop()


def test_key_not_starved_by_flood():
    """真实 socket 回归：先灌一屏鼠标位移，再按键，按键必须马上到。"""
    port = _free_port()
    order = []
    srv_cfg = Config(role="listen", listen_port=port, shared_key="k3", name="S3").normalized()
    cli_cfg = Config(role="connect", peer_host="127.0.0.1", peer_port=port, shared_key="k3", name="C3").normalized()
    srv = Link(srv_cfg, lambda t, p: order.append((t, time.time())), lambda s, d: None)
    cli = Link(cli_cfg, lambda t, p: None, lambda s, d: None)
    srv.start()
    cli.start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline and not (srv.connected and cli.connected):
            time.sleep(0.05)
        assert srv.connected and cli.connected, "两端未能建立连接"
        for _ in range(200):
            cli.send(P.encode_move(1, 0))          # 慢车道：位移
        t_key = time.time()
        cli.send_prio(P.encode_key(0x41, 0x1E, False, False))  # 快车道：按键
        deadline = time.time() + 3
        got_key = None
        while time.time() < deadline:
            got_key = next((ts for t, ts in order if t == P.KEY), None)
            if got_key:
                break
            time.sleep(0.01)
        assert got_key is not None, "按键在位移刷屏时丢掉了"
        lag = got_key - t_key
        assert lag < 0.3, f"按键被位移压在后面，延迟 {lag*1000:.0f} 毫秒"
    finally:
        cli.stop()
        srv.stop()


def test_wrong_key_rejected():
    port = _free_port()
    srv_cfg = Config(role="listen", listen_port=port, shared_key="key-A", name="S2").normalized()
    cli_cfg = Config(role="connect", peer_host="127.0.0.1", peer_port=port, shared_key="key-B", name="C2").normalized()
    connected_flags = []
    srv = Link(srv_cfg, lambda t, p: None, lambda s, d: connected_flags.append(("S", s)))
    cli = Link(cli_cfg, lambda t, p: None, lambda s, d: connected_flags.append(("C", s)))
    srv.start()
    cli.start()
    try:
        time.sleep(4)
        assert ("C", "connected") not in connected_flags, "口令不同竟然连上了"
        assert ("C", "reconnecting") in connected_flags, "口令错误后没有进入重连"
    finally:
        cli.stop()
        srv.stop()


# ---------- 本地备份（纯本地临时目录，不碰真实文件） ----------

_BK_T0 = 1_800_000_000.0   # 固定时间戳，测试结果不依赖当前时间


def _bk_read(path, binary=True):
    with open(path, "rb" if binary else "r", **({} if binary else {"encoding": "utf-8"})) as f:
        return f.read()


def _bk_cfg(root, **kw):
    src = os.path.join(root, "src")
    dst = os.path.join(root, "dst")
    index_dir = os.path.join(root, "index")
    os.makedirs(src, exist_ok=True)
    os.makedirs(index_dir, exist_ok=True)
    # 自检必须显式给临时索引目录：默认会落到项目根目录，污染工作区。
    params = dict(src=src, dst=dst, debounce=0.0, stability_checks=1,
                  index_dir=index_dir)
    params.update(kw)
    return BK.BackupConfig(**params)


def test_backup_paths_and_naming():
    with tempfile.TemporaryDirectory(prefix="mwbpy_bk_") as root:
        src = os.path.join(root, "src")
        dst = os.path.join(root, "dst")
        os.makedirs(src)
        assert BK.validate_paths("", dst), "空路径没被拒绝"
        assert BK.validate_paths(src, src), "源==目标没被拒绝"
        assert BK.validate_paths(src, os.path.join(src, "bak")), "目标在源内没被拒绝（会无限递归）"
        assert BK.validate_paths(os.path.join(dst, "s"), dst), "源在目标内没被拒绝"
        assert BK.validate_paths(src, dst) is None, "合法路径被误拒"
        ts = datetime(2026, 11, 9, 10, 45, 0).timestamp()
        assert BK.make_backup_name("报告.docx", ts) == "报告.20261109-104500.docx"
        assert BK.make_backup_name("报告.docx", ts, 1) == "报告.20261109-104500-001.docx"
        assert BK.make_backup_name("CON.txt", ts).startswith("_"), "保留设备名没处理"
        assert BK.make_backup_name("a<b.txt", ts).startswith("a_"), "非法字符没处理"


def _bk_make_legacy_index(path, rows=1):
    """模拟旧版本：把索引库直接建在备份目标目录里。"""
    con = sqlite3.connect(path)
    try:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS state (
                relpath TEXT PRIMARY KEY, sha256 TEXT NOT NULL DEFAULT '',
                size INTEGER NOT NULL DEFAULT 0, mtime_ns INTEGER NOT NULL DEFAULT 0,
                backup_name TEXT NOT NULL DEFAULT '', ts REAL NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS backups (
                id INTEGER PRIMARY KEY AUTOINCREMENT, relpath TEXT NOT NULL,
                backup_name TEXT NOT NULL, rel_target TEXT NOT NULL,
                sha256 TEXT NOT NULL, size INTEGER NOT NULL, ts REAL NOT NULL);
            """
        )
        for i in range(rows):
            con.execute(
                "INSERT INTO backups(relpath,backup_name,rel_target,sha256,size,ts)"
                " VALUES(?,?,?,?,?,?)",
                (f"doc{i}.txt", f"doc{i}.20261110-120000.txt",
                 f"doc{i}.20261110-120000.txt", "a" * 64, 12, 1762756800.0 + i))
        con.commit()
    finally:
        con.close()


def test_backup_index_moved_out_of_dst():
    """索引在程序所在目录，不在备份目标目录；旧账本自动迁移且历史不丢。"""
    with tempfile.TemporaryDirectory(prefix="mwbpy_bkidx_") as root:
        app = os.path.join(root, "app")
        src = os.path.join(root, "src")
        dst = os.path.join(root, "dst")
        for d in (app, src, dst):
            os.makedirs(d)
        legacy = os.path.join(dst, BK.INDEX_NAME)
        _bk_make_legacy_index(legacy, rows=2)
        with open(legacy + "-journal", "wb") as f:      # 旧版常留下的临时文件
            f.write(b"stale")

        orig_app_dir = BK.app_dir
        BK.app_dir = lambda: app                        # 模拟「程序所在目录」
        try:
            cfg = BK.BackupConfig(src=src, dst=dst)     # 留空 index_dir = 走默认
            idx = BK.index_path(cfg)
            assert os.path.dirname(idx) == app, f"索引没放程序目录：{idx}"
            assert not BK._is_within(idx, dst), "索引绝不能落在备份目标目录"
            assert not BK._is_within(idx, src), "索引不能被自己扫描到"

            w = BK.BackupWatcher(cfg)
            try:
                w.prepare()
                assert not os.path.exists(legacy), "旧索引没从备份目录移走"
                assert not os.path.exists(legacy + "-journal"), "journal 残留没清"
                assert os.path.isfile(idx), "新索引没建立"
                rows = w.recent(10)
                assert len(rows) == 2, f"历史账本丢了：{rows}"
                assert {r["relpath"] for r in rows} == {"doc0.txt", "doc1.txt"}
                leftover = [n for n in os.listdir(dst)
                            if n.startswith(BK.INDEX_NAME)]
                assert not leftover, f"备份目录仍有索引文件：{leftover}"
            finally:
                w.close()

            # 未启用 / 还没 prepare 时，只读 recent() 也要把旧账本接过来
            legacy2 = os.path.join(dst, BK.INDEX_NAME)
            _bk_make_legacy_index(legacy2, rows=1)
            os.remove(idx)
            rows = BK.BackupWatcher(cfg).recent(10)
            assert len(rows) == 1, f"recent 没触发迁移：{rows}"
            assert not os.path.exists(legacy2)

            # 显式把 index_dir 指到 dst 里也必须被拒绝（核心诉求）
            bad = BK.BackupConfig(src=src, dst=dst,
                                  index_dir=os.path.join(dst, "sub"))
            assert not BK._is_within(BK.index_path(bad), dst), \
                "把索引目录设进备份目标目录时应该自动降级"

            # 环境变量覆盖（GUI 保存 gui.json 不会把它抹掉）
            envdir = os.path.join(root, "envdir")
            os.environ[BK.INDEX_DIR_ENV] = envdir
            try:
                assert os.path.dirname(BK.index_path(cfg)) == envdir
            finally:
                os.environ.pop(BK.INDEX_DIR_ENV, None)

            # 配置读写往返要保留 index_dir
            c = BK.BackupConfig.from_dict({"index_dir": " D:\\idx "})
            assert c.index_dir == "D:\\idx"
            assert c.to_dict()["index_dir"] == "D:\\idx"
        finally:
            BK.app_dir = orig_app_dir


def test_backup_full_flow():
    with tempfile.TemporaryDirectory(prefix="mwbpy_bk_") as root:
        cfg = _bk_cfg(root)
        src, dst = cfg.src, cfg.dst
        events = []
        w = BK.BackupWatcher(cfg, lambda k, d: events.append((k, d)))
        try:
            w.prepare()                     # 基线扫描：已有文件不会在启动时全量备份
            p = os.path.join(src, "报告.docx")
            with open(p, "wb") as f:
                f.write(b"v1")
            w.tick(now=_BK_T0)
            files = sorted(x for x in os.listdir(dst) if x.endswith(".docx"))
            assert len(files) == 1, f"新建没有产生备份：{files}"
            assert _bk_read(os.path.join(dst, files[0])) == b"v1"

            with open(p, "wb") as f:
                f.write(b"v2")
            w.tick(now=_BK_T0 + 1)
            files = sorted(x for x in os.listdir(dst) if x.endswith(".docx"))
            assert len(files) == 2, f"改内容没有产生第二份：{files}"
            assert b"v2" in [_bk_read(os.path.join(dst, x)) for x in files]

            os.utime(p, None)               # 内容不变、只刷新时间戳 → 应去重
            w.tick(now=_BK_T0 + 2)
            assert len([x for x in os.listdir(dst) if x.endswith(".docx")]) == 2, "相同内容重复备份了"
            assert any(k == "dedup" for k, _ in events), "去重没有发事件"

            sub = os.path.join(src, "sub")
            os.makedirs(sub)
            with open(os.path.join(sub, "报告.docx"), "wb") as f:
                f.write(b"v3")
            w.tick(now=_BK_T0 + 3)
            assert os.path.isdir(os.path.join(dst, "sub")), "子目录没有镜像"
            assert os.listdir(os.path.join(dst, "sub")), "子目录同名文件没备份"

            # 默认排除规则：Office 锁文件 / tmp 不该被备份
            with open(os.path.join(src, "~$草稿.tmp"), "wb") as f:
                f.write(b"junk")
            before = len(w.recent(50))
            w.tick(now=_BK_T0 + 4)
            assert len(w.recent(50)) == before, "排除规则没生效"

            os.remove(p)                    # 删除：拿不到内容，只写墓碑
            w.tick(now=_BK_T0 + 5)
            tomb = os.path.join(dst, BK.TOMBSTONE_NAME)
            assert os.path.isfile(tomb), "删除没有写墓碑"
            assert "报告.docx" in _bk_read(tomb, binary=False)
            assert len([x for x in os.listdir(dst) if x.endswith(".docx")]) == 2, "删除误删了历史备份"
            assert any(k == "deleted" for k, _ in events), "删除没有发事件"
        finally:
            w.close()

        # 断电残留的半截 .part 必须被清走（移到 .trash），且重启不重复备份
        part = os.path.join(dst, "half.docx.part")
        with open(part, "wb") as f:
            f.write(b"broken")
        w2 = BK.BackupWatcher(_bk_cfg(root))
        try:
            w2.prepare()
            assert not os.path.exists(part), "半截 .part 没清理"
            assert os.path.isdir(os.path.join(dst, BK.TRASH_NAME)), "残留没进 .trash"
            w2.tick(now=_BK_T0 + 6)
            assert len([x for x in os.listdir(dst) if x.endswith(".docx")]) == 2, "重启后重复备份了未改动文件"
        finally:
            w2.close()


def test_backup_retention_uses_trash():
    with tempfile.TemporaryDirectory(prefix="mwbpy_bk_") as root:
        cfg = _bk_cfg(root, retention_enabled=True, retention_count=1)
        src, dst = cfg.src, cfg.dst
        p = os.path.join(src, "a.txt")
        w = BK.BackupWatcher(cfg)
        try:
            w.prepare()
            for i in range(3):
                with open(p, "wb") as f:
                    f.write(f"v{i}".encode())
                w.tick(now=_BK_T0 + i)
            assert len(w.recent(50)) == 3, "三次修改应产生三份"
        finally:
            w.close()
        w2 = BK.BackupWatcher(cfg)          # 重新启动时执行保留策略
        try:
            w2.prepare()
            assert len(w2.recent(50)) == 1, "每文件保留 1 份没生效"
            assert os.listdir(os.path.join(dst, BK.TRASH_NAME)), "清理没有走 .trash（可能直接删了）"
        finally:
            w2.close()


# ---------- 文件共享（本机 loopback 双实例，不碰真实端口） ----------

def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _wait_share(events, kinds=("done", "error"), timeout=15.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if any(k in kinds for k, _ in events):
            return True
        time.sleep(0.02)
    return False


def test_share_crypto_and_paths():
    a, b = SH.BulkCrypto("同一个口令"), SH.BulkCrypto("同一个口令")
    for n in (1, 32, 32768):
        data = os.urandom(n)
        assert b.open(a.seal(data)) == data, "bulk 帧加解密往返失败"
    tampered = bytearray(a.seal(b"hello"))
    tampered[-1] ^= 0xFF
    try:
        SH.BulkCrypto("同一个口令").open(bytes(tampered))
        raise AssertionError("篡改后的 bulk 帧没有被拒绝")
    except SH.ShareError:
        pass
    try:
        SH.BulkCrypto("别的口令").open(a.seal(b"hello"))
        raise AssertionError("共享口令不同竟然能解开")
    except SH.ShareError:
        pass
    assert SH._safe_component("..\\..\\evil.txt") == "evil.txt", "路径穿越没挡住"
    assert SH._safe_component("D:/x/a.txt") == "a.txt", "绝对路径没被压成 basename"
    assert SH._safe_component("CON.txt").startswith("_"), "保留设备名没处理"
    cfg = SH.ShareConfig.from_dict({"rate_mb": -5, "max_file_mb": "abc",
                                    "auto_receive": False})
    assert cfg.rate_mb == 0.0 and cfg.max_file_mb == 500 and not cfg.auto_receive


def test_share_loopback_transfer():
    with tempfile.TemporaryDirectory(prefix="mwbpy_share_") as root:
        pa, pb = _free_port(), _free_port()
        while pb == pa:
            pb = _free_port()
        ca = Config(role="listen", shared_key="selftest-key", name="A",
                    log_dir=os.path.join(root, "a")).normalized()
        cb = Config(role="connect", peer_host="127.0.0.1", shared_key="selftest-key",
                    name="B", log_dir=os.path.join(root, "b")).normalized()
        recv_a, recv_b = os.path.join(root, "recvA"), os.path.join(root, "recvB")
        ea, eb = [], []
        a = SH.ShareManager(ca, SH.ShareConfig(port=pa, recv_dir=recv_a, rate_mb=0),
                            lambda k, d: ea.append((k, d)),
                            lambda: "127.0.0.1", lambda: pb)
        b = SH.ShareManager(cb, SH.ShareConfig(port=pb, recv_dir=recv_b, rate_mb=0),
                            lambda k, d: eb.append((k, d)),
                            lambda: "127.0.0.1", lambda: pa)
        a.start()
        b.start()
        try:
            data = os.urandom(700 * 1024)
            src = os.path.join(root, "测试 文件.bin")
            with open(src, "wb") as f:
                f.write(data)
            assert a.send_paths([src]) == 1
            assert _wait_share(ea), "传输超时"
            got = [x for x in os.listdir(recv_b) if x.endswith(".bin")]
            assert len(got) == 1 and _bk_read(os.path.join(recv_b, got[0])) == data, \
                "收到的文件内容或 sha256 不一致"
            assert any(k == "received" for k, _ in eb), "接收端没有发落盘事件"

            ea.clear()
            a.send_paths([src])
            assert _wait_share(ea), "同名再发超时"
            assert len([x for x in os.listdir(recv_b) if x.endswith(".bin")]) == 2, \
                "同名文件没有自动加序号"

            # 断点续传：预置前 4096 字节的 .part 与元信息
            ea.clear()
            sha = hashlib.sha256(data).hexdigest()
            rd = os.path.join(recv_b, ".resume")
            with open(os.path.join(rd, sha + ".part"), "wb") as f:
                f.write(data[:4096])
            with open(os.path.join(rd, sha + ".json"), "w", encoding="utf-8") as f:
                json.dump({"sha": sha, "size": len(data), "name": "测试 文件.bin"}, f)
            a.send_paths([src])
            assert _wait_share(ea), "断点续传超时"
            assert not any(k == "error" for k, _ in ea), "断点续传报错"
            finals = [os.path.join(recv_b, x) for x in os.listdir(recv_b)
                      if x.endswith(".bin")]
            assert any(_bk_read(p) == data for p in finals), "续传后的文件不完整"

            # 暂停接收：程序自动拒绝，不弹窗、不落盘
            ea.clear()
            b.set_auto_receive(False)
            a.send_paths([src])
            assert _wait_share(ea), "暂停接收没有及时返回"
            assert any(k == "error" and "暂停接收" in str(d.get("message", ""))
                       for k, d in ea), "暂停接收没有自动拒绝"
            b.set_auto_receive(True)

            # 文件夹自动打包成 zip
            ea.clear()
            folder = os.path.join(root, "文件夹")
            os.makedirs(folder)
            with open(os.path.join(folder, "a.txt"), "w", encoding="utf-8") as f:
                f.write("inside")
            assert a.send_paths([folder]) == 1
            assert _wait_share(ea), "文件夹发送超时"
            zips = [x for x in os.listdir(recv_b) if x.endswith(".zip")]
            assert zips, "文件夹没有打包发送"
            import zipfile
            with zipfile.ZipFile(os.path.join(recv_b, zips[0])) as z:
                assert "文件夹/a.txt" in z.namelist(), "zip 内相对路径不对"
        finally:
            a.stop()
            b.stop()


def _link_stub():
    """不起网络，只拿 Link 的两条发送队列做断言。"""
    cfg = Config(role="listen", shared_key="k", name="Q").normalized()
    return Link(cfg, lambda t, p: None, lambda s, d: None)


def test_priority_lane():
    """回归：位移刷屏时，按键绝不能排在后面出不去（现场就是这样丢字的）。"""
    link = _link_stub()
    # 把慢车道塞满位移
    for _ in range(link._tx.maxsize):
        assert link.send(P.encode_move(1, 0)) is True
    assert link._tx.full(), "慢车道应该已满"
    # 满的时候再发位移：允许丢旧帧，不能让调用方阻塞
    assert link.send(P.encode_move(1, 0)) is False
    # 按键走快车道：必须进得去
    assert link.send_prio(P.encode_key(0x41, 0x1E, False, False)) is True
    assert link._prio.qsize() == 1, "按键没进快车道"


# ---------- P3：剪贴板格式 / 连击热键 / 统一通道 ----------

def test_clip_formats():
    """纯函数验证：不打开、不修改用户真实剪贴板。"""
    import struct
    import zlib
    from mwbpy import clip as CL

    w = h = 2
    hdr = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 32, 0, 8 * h, 0, 0, 0, 0)
    px = b"".join(struct.pack("<4B", 10, 20, 30, 0) * w for _ in range(h))
    ext, png = CL._dib_to_png(hdr + px)
    assert ext == ".png" and png.startswith(CL._PNG_SIG)
    pos, chunks = 8, {}
    while pos < len(png):
        n = struct.unpack_from(">I", png, pos)[0]
        tag = png[pos + 4:pos + 8]
        chunks[tag] = png[pos + 8:pos + 8 + n]
        pos += 12 + n
    assert struct.unpack(">IIBB", png[16:26]) == (w, h, 8, 6)
    raw = zlib.decompress(chunks[b"IDAT"])
    assert list(raw[1:5]) == [30, 20, 10, 255], "BGRA→RGBA 或全 0 alpha 处理不对"

    stride = ((w * 24 + 31) // 32) * 4
    hdr3 = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 24, 0, stride * h, 0, 0, 0, 0)
    px3 = b"".join(b"\x01\x02\x03" * w + b"\x00" * (stride - w * 3) for _ in range(h))
    assert CL._dib_to_png(hdr3 + px3)[0] == ".png", "顶向下 24bpp 应该也能转 PNG"
    hdr8 = (struct.pack("<IiiHHIIiiII", 40, w, h, 1, 8, 0, 4 * h, 0, 0, 256, 0)
            + b"\x00" * (256 * 4) + b"\x00" * (4 * h))
    ext8, bmp = CL._dib_to_png(hdr8)
    assert ext8 == ".bmp" and bmp[:2] == b"BM", "不认识的位图要原样回退成 BMP"

    with tempfile.TemporaryDirectory(prefix="mwbpy_clip_") as root:
        p1 = os.path.join(root, "带 空格.txt")
        p2 = os.path.join(root, "第二个.txt")
        for p in (p1, p2):
            with open(p, "w", encoding="utf-8") as f:
                f.write("x")
        names = (p1 + "\x00" + p2 + "\x00\x00").encode("utf-16-le")
        raw_hd = struct.pack("<IiiII", 20, 0, 0, 0, 1) + names
        assert CL._parse_hdrop(raw_hd) == [os.path.normpath(p1), os.path.normpath(p2)]
        # 压缩包/网页里复制出来的路径本机不存在，必须明确报错而不是发一个空文件
        bad = struct.pack("<IiiII", 20, 0, 0, 0, 1) + r"Z:\不存在.txt\x00\x00".encode("utf-16-le")
        try:
            CL._parse_hdrop(bad)
            raise AssertionError("不存在的路径应该被拒绝")
        except CL.ClipError:
            pass
    text = CL._parse_text("你好\r\nEmoji 😀\x00".encode("utf-16-le"))
    assert text.startswith(b"\xef\xbb\xbf") and "你好" in text.decode("utf-8-sig")


def test_clipboard_paste_payloads():
    """纯函数验证：收到的文件/图片能被构造成本模块自己能认回去的剪贴板数据。"""
    import struct
    from mwbpy import clip as CL

    # 1) HDROP 构造 -> 解析：往返一致（含中文/空格路径）
    with tempfile.TemporaryDirectory(prefix="mwbpy_hdrop_") as root:
        p1 = os.path.join(root, "中文 名字.txt")
        p2 = os.path.join(root, "b.png")
        for p in (p1, p2):
            with open(p, "w", encoding="utf-8") as f:
                f.write("x")
        blob = CL._build_hdrop([p1, p2])
        assert blob[:4] == struct.pack("<I", 20), "DROPFILES 偏移应为 20"
        assert CL._parse_hdrop(blob) == [os.path.normpath(p1), os.path.normpath(p2)]

    # 2) DIB -> PNG -> DIB 往返：尺寸与像素一致
    w, h = 3, 2
    hdr = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 32, 0, 4 * h * w, 0, 0, 0, 0)
    px = b"".join(struct.pack("<4B", r, g, b, 255) * w
                  for r, g, b in [(10, 20, 30), (40, 50, 60)])
    ext, png = CL._dib_to_png(hdr + px)
    assert ext == ".png"
    with tempfile.TemporaryDirectory(prefix="mwbpy_png_") as root:
        png_path = os.path.join(root, "t.png")
        with open(png_path, "wb") as f:
            f.write(png)
        dib2 = CL._png_to_dib(png_path)
        _, w2, h2, _, bpp2 = struct.unpack_from("<IiiHH", dib2, 0)
        assert (w2, h2, bpp2) == (w, h, 32), "PNG 解码出的位图尺寸/位数不对"
        ext3, png3 = CL._dib_to_png(dib2)
        assert ext3 == ".png", "DIB 再解码应仍是 PNG"

    # 3) BMP 文件 -> CF_DIB 可直接用的内存块（去掉 14 字节文件头）
    with tempfile.TemporaryDirectory(prefix="mwbpy_bmp_") as root:
        bmp_path = os.path.join(root, "t.bmp")
        with open(bmp_path, "wb") as f:
            f.write(b"BM" + struct.pack("<IHHI", 14 + len(hdr + px), 0, 0, 14) + (hdr + px))
        assert CL._bmp_to_dib(bmp_path) == hdr + px

    # 4) 真机最佳努力（默认跳过，以免清空用户剪贴板）：能拿到剪贴板就写一个文件，
    #    验证 CF_HDROP 真的挂上、且函数返回 bool 不抛异常。
    if os.environ.get("MWB_ALLOW_CLIPBOARD_TEST"):
        with tempfile.TemporaryDirectory(prefix="mwbpy_real_") as root:
            pf = os.path.join(root, "粘贴测试.txt")
            with open(pf, "w", encoding="utf-8") as f:
                f.write("x")
            ok = CL.set_clipboard_files([pf])
            assert isinstance(ok, bool)



def test_clip_png_row_filters_keep_rgb_order():
    """回归：CF_DIB 复制粘贴出现绿色/青色花屏。

    现场症状：F1 取景、工作台显示、保存 PNG 都正常，只有「复制」后粘贴出绿色
    横条；只在有文字的地方出现、纯色空白正常；其它截图工具无恙。
    根因是 _png_to_dib 把「RGB→BGR 交换之后」的行存成 prev，而 PNG 的
    Up / Average / Paeth 行滤波要求参考上一行原始 RGB 字节，于是 R/B 逐行
    互换、误差沿行累积成彩条；G 通道不受影响，纯灰行因 R==B 也看不出来。
    """
    import struct
    import zlib
    from PIL import Image, ImageDraw
    from mwbpy import clip as CL

    def paeth(a, b, c):
        p = a + b - c
        pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
        return a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)

    def make_png(im, ftype):
        w, h = im.size
        raw = bytearray()
        prev = bytes(w * 3)
        src = im.load()
        for y in range(h):
            cur = bytes(v for x in range(w) for v in src[x, y])
            line = bytearray(w * 3)
            for i in range(w * 3):
                a = cur[i - 3] if i >= 3 else 0
                b = prev[i]
                c = prev[i - 3] if i >= 3 else 0
                pred = (0, a, b, (a + b) // 2, paeth(a, b, c))[ftype]
                line[i] = (cur[i] - pred) & 0xFF
            raw.append(ftype)
            raw += line
            prev = cur

        def chunk(tag, data):
            return (struct.pack(">I", len(data)) + tag + data
                    + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

        return (CL._PNG_SIG
                + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
                + chunk(b"IEND", b""))

    def dib_to_rgb(dib):
        _, w, h, _, bpp = struct.unpack_from("<IiiHH", dib, 0)
        ch = bpp // 8
        stride = w * ch
        rowbytes = (stride + 3) & ~3     # DIB 每行必须 4 字节对齐、底向上
        rows = dib[40:]
        out = Image.new("RGB", (w, h))
        px = out.load()
        for y in range(h):
            seg = rows[(h - 1 - y) * rowbytes:(h - 1 - y) * rowbytes + stride]
            for x in range(w):
                i = x * ch
                px[x, y] = (seg[i + 2], seg[i + 1], seg[i])
        return out

    # 纯灰背景 + 彩色文字边缘（Windows ClearType 亚像素），正是现场触发条件
    im = Image.new("RGB", (160, 96), (240, 240, 240))
    draw = ImageDraw.Draw(im)
    for k in range(2):
        y = 20 + k * 40
        draw.text((8, y), "MWBpy 192.168.1.38", fill=(20, 30, 40))
        for x in range(8, 150, 3):
            im.putpixel((x, y + 2), (200, 60, 30))
            im.putpixel((x + 1, y + 3), (30, 60, 200))

    with tempfile.TemporaryDirectory(prefix="mwbpy_dib_") as root:
        for ftype in (0, 1, 2, 3, 4):
            path = os.path.join(root, "f%d.png" % ftype)
            with open(path, "wb") as f:
                f.write(make_png(im, ftype))
            out = dib_to_rgb(CL._png_to_dib(path))
            assert out.size == im.size
            # 修复前 filter 2/3/4 会有 60%~80% 像素被染成 R/B 互换的彩条
            assert list(out.getdata()) == list(im.getdata()), \
                "filter=%d 的 PNG 转 CF_DIB 后像素被改色" % ftype
            assert list(out.getchannel("G").getdata()) == \
                list(im.getchannel("G").getdata()), "G 通道必须逐像素保留"


def test_hotkey_tap_detector():
    """连击误触保护：夹其它键 / 超时 / 长按 / 左右 Ctrl / 测试模式。"""
    from mwbpy import hotkey as HK

    VK_CTRL, VK_RCTRL, VK_C = 0x11, 0xA3, 0x43

    def run(cfg, events):
        fired = []
        d = HK.TapDetector(cfg, lambda: fired.append("fire"),
                           lambda: fired.append("test"))
        base = time.monotonic()
        for t, vk, up, ext in events:
            scan = 0x1D if vk in (0x11, 0xA2, 0xA3) else 0x1E
            d._on_event(vk, scan, up, ext, base + t)
        time.sleep(max(t for t, *_ in events) + cfg.window_ms / 1000 + 0.05)
        d._check_expiry()
        return fired

    def taps(pairs, ext=False):
        out = []
        for t, vk in pairs:
            out += [(t, vk, False, ext), (t + 0.03, vk, True, ext)]
        return out

    cfg = HK.HotkeyConfig(taps=2, window_ms=250)
    du = taps([(0.00, VK_CTRL), (0.12, VK_CTRL)])
    assert run(cfg, du) == ["fire"], "正常两击没触发"
    cc = [(0.00, VK_CTRL, False, False), (0.01, VK_C, False, False),
          (0.03, VK_C, True, False), (0.05, VK_CTRL, True, False)]
    assert run(cfg, cc + taps([(0.30, VK_CTRL)])) == [], "Ctrl+C 后单按一次不该触发"
    assert run(cfg, taps([(0.00, VK_CTRL), (0.50, VK_CTRL)])) == [], "超出判定窗口不该触发"
    assert run(cfg, taps([(0.00, VK_CTRL), (0.08, VK_CTRL), (0.16, VK_CTRL)])) == ["fire"], \
        "三击应该只触发一次"
    assert run(cfg, [(0.00, VK_CTRL, False, False), (0.05, VK_CTRL, False, False),
                     (0.10, VK_CTRL, True, False)]) == [], "长按不该被算成连击"
    right = taps([(0.00, VK_RCTRL), (0.12, VK_RCTRL)], ext=True)
    # 默认改成「左右都认」：用户按右 Ctrl、或钩子把左 Ctrl 报成扩展键时
    # 也必须能触发，否则表现就是"双击 Ctrl 完全没反应"。
    assert HK.HotkeyConfig().ctrl_side == "any", "默认应左右 Ctrl 都认"
    assert HK.HotkeyConfig.from_dict({}).ctrl_side == "any"
    assert run(cfg, right) == ["fire"], "默认配置下右 Ctrl 连击也该触发"
    assert run(HK.HotkeyConfig(taps=2, window_ms=250, ctrl_side="left"), right) == [], \
        "显式限定左 Ctrl 时右 Ctrl 不该触发"
    assert run(HK.HotkeyConfig(taps=2, window_ms=250, ctrl_side="right"), right) == ["fire"]
    assert run(HK.HotkeyConfig(taps=3, window_ms=250), du) == [], "三击配置按两下不该触发"

    # 本机设置三段共存（backup / share / hotkey 不能互相覆盖）
    with tempfile.TemporaryDirectory(prefix="mwbpy_hk_") as root:
        cfg_file = type("C", (), {"log_dir": root})()
        path = os.path.join(root, "gui.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"backup": {"enabled": True}, "share": {"port": 12345}}, f)
        hc = HK.HotkeyConfig(taps=3, ctrl_side="right")
        HK.save_hotkey_config(cfg_file, hc)
        data = json.load(open(path, encoding="utf-8"))
        assert data["backup"] == {"enabled": True} and data["share"]["port"] == 12345
        got = HK.load_hotkey_config(cfg_file)
        assert (got.taps, got.ctrl_side) == (3, "right")


def test_hotkey_share_e2e():
    """连击 → 读一次剪贴板 → bulk 通道 → 对端自动落盘（文字/图片/文件）。"""
    from mwbpy import clip as CL
    from mwbpy import hotkey as HK

    def txt(s):
        return b"\xef\xbb\xbf" + s.encode("utf-8")

    def wait_file(folder, part, timeout=8.0):
        t0 = time.time()
        while time.time() - t0 < timeout:
            got = [x for x in os.listdir(folder) if part in x]
            if got:
                return os.path.join(folder, got[0])
            time.sleep(0.05)
        return ""

    with tempfile.TemporaryDirectory(prefix="mwbpy_p3_") as root:
        pa, pb = _free_port(), _free_port()
        while pb == pa:
            pb = _free_port()
        ca = Config(role="listen", shared_key="p3-key", name="A",
                    log_dir=os.path.join(root, "a")).normalized()
        cb = Config(role="connect", peer_host="127.0.0.1", shared_key="p3-key",
                    name="B", log_dir=os.path.join(root, "b")).normalized()
        recv_b = os.path.join(root, "recvB")
        a = SH.ShareManager(ca, SH.ShareConfig(port=pa, recv_dir=os.path.join(root, "recvA"),
                                               rate_mb=0),
                            lambda k, d: None, lambda: "127.0.0.1", lambda: pb)
        b = SH.ShareManager(cb, SH.ShareConfig(port=pb, recv_dir=recv_b, rate_mb=0),
                            lambda k, d: None, lambda: "127.0.0.1", lambda: pa)
        a.start()
        b.start()
        events = []
        trigger = HK.ShareTrigger(lambda: a, lambda k, d: events.append((k, d)),
                                  HK.HotkeyConfig(taps=2, window_ms=250))
        trigger.start()
        old_read, old_write = CL.read_clipboard, CL.set_clipboard_text
        try:
            # 1) 真实走一次连击判定（不吞键那部分已由钩子用例覆盖）
            CL.read_clipboard = lambda: CL.ClipItem(
                "text", "文字_自检.txt", txt("跨机文字 中文 😀"), detail="文字 27 字节")
            base = time.monotonic()
            for t, up in ((0, False), (0.03, True), (0.12, False), (0.15, True)):
                time.sleep(max(0, t - (time.monotonic() - base)))
                trigger.observe(0x11, 0x1D, up, False)
            p = wait_file(recv_b, "文字_自检")
            assert p and open(p, encoding="utf-8-sig").read() == "跨机文字 中文 😀"
            assert any(k == "hotkey" and d.get("ok") for k, d in events), "热键没回报成功"

            # 2) 图片（PNG 字节）与 3) 剪贴板里的文件列表，走同一条通道
            png = CL._encode_png(2, 1, 3, [b"\x01\x02\x03\x04\x05\x06"])
            CL.read_clipboard = lambda: CL.ClipItem("image", "截图_自检.png", png,
                                                    detail="图片 1 KiB")
            trigger.fire()
            p = wait_file(recv_b, "截图_自检")
            assert p and _bk_read(p) == png
            src = os.path.join(root, "复制的文件.bin")
            with open(src, "wb") as f:
                f.write(b"from clipboard")
            CL.read_clipboard = lambda: CL.ClipItem("paths", "", paths=(src,),
                                                    detail="1 个文件")
            trigger.fire()
            p = wait_file(recv_b, "复制的文件")
            assert p and _bk_read(p) == b"from clipboard"

            # 4) 默认开启的「收到文字自动写回本机剪贴板」
            echoes = []
            CL.set_clipboard_text = lambda s: echoes.append(s) or True
            assert b.scfg.clipboard_echo is True
            CL.read_clipboard = lambda: CL.ClipItem(
                "text", "文字_回写.txt", txt("回写内容"), detail="文字")
            trigger.fire()
            t0 = time.time()
            while time.time() - t0 < 6 and not echoes:
                time.sleep(0.05)
            assert echoes == ["回写内容"]
        finally:
            CL.read_clipboard, CL.set_clipboard_text = old_read, old_write
            trigger.stop()
            a.stop()
            b.stop()


# ---------- 回归：代码复查发现的边界缺陷 ----------

def test_clip_utf16_boundaries():
    """UTF-16 中间的 00 00 不是字符串结尾；HDROP 双 NUL 之后的内容不是路径。"""
    import struct
    from mwbpy import clip as CL

    # "A\u0100B" 的字节是 41 00 00 01 42 00，中间那对 00 00 曾被
    # raw.split(b"\x00\x00") 当成结尾，整段文字被截成一个替换字符。
    s = "A\u0100B\u4e2d\u6587\U0001f600"
    text = CL._parse_text((s + "\x00").encode("utf-16-le")).decode("utf-8-sig")
    assert text == s, f"UTF-16 文字被中途截断：{text!r}"
    assert CL._utf16_nul(b"\x41\x00") == 2

    with tempfile.TemporaryDirectory(prefix="mwbpy_clip2_") as root:
        good = os.path.join(root, "a.txt")
        ghost = os.path.join(root, "ghost.txt")
        for p in (good, ghost):
            with open(p, "w", encoding="utf-8") as f:
                f.write("x")
        # 双 NUL 结尾后面还跟着一段真实存在的路径（模拟 GlobalSize 尾部垃圾）。
        # 不截断的话它会变成第二个"要传送的文件"。
        names = (good + "\x00\x00" + ghost).encode("utf-16-le")
        raw_hd = struct.pack("<IiiII", 20, 0, 0, 0, 1) + names
        assert CL._parse_hdrop(raw_hd) == [os.path.normpath(good)], \
            "双 NUL 之后的残留数据被当成了路径"


def test_share_rejects_unsafe_sha():
    """sha 会被拼成 .resume/<sha>.part；非 hex 的 sha 必须在任何写文件之前被拒。"""
    with tempfile.TemporaryDirectory(prefix="mwbpy_sha_") as root:
        cfg = Config(role="listen", shared_key="sha-key", name="A",
                     log_dir=os.path.join(root, "log")).normalized()
        recv = os.path.join(root, "recv")
        errors = []
        m = SH.ShareManager(cfg, SH.ShareConfig(recv_dir=recv, rate_mb=0),
                            lambda k, d: errors.append((k, d)))
        cli, srv = socket.socketpair()
        cr = SH.BulkCrypto(cfg.shared_key)
        prefix = "..\\..\\outside"
        bad_sha = prefix + "a" * (64 - len(prefix))
        try:
            SH._send_frame(cli, cr, SH.K_HELLO,
                           SH._dump({"v": SH.PROTO_VERSION, "name": "X"}))
            SH._send_frame(cli, cr, SH.K_OFFER, SH._dump({
                "id": "t1", "name": "evil.txt", "size": 4,
                "sha": bad_sha, "kind": "file"}))
            m._handle_conn(srv, ("127.0.0.1", 1234))
        finally:
            cli.close()
            srv.close()
        assert any(k == "error" and "OFFER 缺少有效" in str(d.get("message", ""))
                   for k, d in errors), f"没有拒绝非法 sha：{errors}"
        assert not [x for x in os.listdir(root) if x.startswith("outside")], \
            "校验之前就已经在接收目录外面创建了文件"
        rd = os.path.join(recv, ".resume")
        assert not os.path.isdir(rd) or not os.listdir(rd), \
            "非法 sha 不该留下 .part"


def test_share_concurrent_same_sha():
    """同一文件同时发两次：两个接收线程不能交错 append 同一个 .part。"""
    with tempfile.TemporaryDirectory(prefix="mwbpy_conc_") as root:
        pb = _free_port()
        cb = Config(role="connect", peer_host="127.0.0.1", shared_key="c-key",
                    name="B", log_dir=os.path.join(root, "b")).normalized()
        ca = Config(role="listen", shared_key="c-key", name="A",
                    log_dir=os.path.join(root, "a")).normalized()
        recv = os.path.join(root, "recv")
        b = SH.ShareManager(cb, SH.ShareConfig(port=pb, recv_dir=recv, rate_mb=0),
                            lambda k, d: None)
        a = SH.ShareManager(ca, SH.ShareConfig(port=_free_port(), recv_dir=recv,
                                               rate_mb=0),
                            lambda k, d: None, lambda: "127.0.0.1", lambda: pb)
        b.start()
        try:
            data = os.urandom(400 * 1024)
            src = os.path.join(root, "same.bin")
            with open(src, "wb") as f:
                f.write(data)
            item = {"path": src, "name": "same.bin", "size": len(data),
                    "kind": "file", "tmp": False}
            errs = []

            def go():
                try:
                    a._send_one(dict(item))
                except Exception as exc:
                    errs.append(exc)

            barrier = threading.Barrier(2)

            def sync_go():
                barrier.wait()
                go()

            ts = [threading.Thread(target=sync_go) for _ in range(2)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(15)
            assert not any(t.is_alive() for t in ts), "并发发送卡住了"
            assert not errs, f"并发传送报错：{errs}"
            files = [os.path.join(recv, x) for x in os.listdir(recv)
                     if x.endswith(".bin")]
            assert len(files) == 2 and all(_bk_read(p) == data for p in files), \
                f"两份文件都应完整落盘，实际 {len(files)} 份"
        finally:
            b.stop()


def test_backup_nested_exclude_and_walk_error():
    """嵌套 .git 要排除；os.walk 子目录出错时整轮作废，不能误判删除。"""
    with tempfile.TemporaryDirectory(prefix="mwbpy_bk2_") as root:
        cfg = _bk_cfg(root, exclude=(".git", "__pycache__", "*.tmp"))
        nested = os.path.join(cfg.src, "sub", ".git")
        os.makedirs(nested)
        with open(os.path.join(nested, "config"), "w", encoding="utf-8") as f:
            f.write("x")
        with open(os.path.join(cfg.src, "sub", "a.txt"), "w", encoding="utf-8") as f:
            f.write("1")
        w = BK.BackupWatcher(cfg)
        w.prepare()
        try:
            assert not any(".git" in r for r in w._snap), "嵌套 .git 目录没被排除"
            original_walk = os.walk

            def bad_walk(path, onerror=None):
                if onerror is not None:
                    onerror(OSError("模拟子目录权限错误"))
                return original_walk(path)

            os.walk = bad_walk
            try:
                w.tick(now=time.time())
            finally:
                os.walk = original_walk
            assert not os.path.exists(os.path.join(cfg.dst, BK.TOMBSTONE_NAME)), \
                "子目录读失败被误判成整批删除"
            assert "sub/a.txt" in w._snap, "出错那一轮不该改动快照"
        finally:
            w.close()


def test_hotkey_combo_and_stale_state():
    """组合键命中；丢 keyup 后状态能自愈，不会再幽灵触发。"""
    from mwbpy import hotkey as HK

    fired = []
    cfg = HK.HotkeyConfig(mode="combo", combo_vk=0x7B)
    d = HK.TapDetector(cfg, lambda: fired.append("fire"))
    base = time.monotonic()
    d._on_event(0x11, 0x1D, False, False, base)          # Ctrl down
    d._on_event(0x12, 0x38, False, False, base + 0.01)   # Alt down
    d._on_event(0x7B, 0x58, False, False, base + 0.02)   # F12 down
    assert fired == ["fire"], "Ctrl+Alt+F12 没触发"
    d._on_event(0x7B, 0x58, True, False, base + 0.03)    # 只有 F12 抬起

    # 模拟切焦点：Ctrl / Alt 的 keyup 永远没来。把按下时刻推到 6 秒前，
    # 工作线程的 _check_expiry 必须把残留状态清掉。
    fired.clear()
    with d._lock:
        for k in list(d._held_at):
            d._held_at[k] = base - 6.0
        d._last_fire = base - 10.0
    d._check_expiry()
    assert not d._held and not d._ctrl_down and not d._alt_down, \
        "丢掉的 keyup 没有被自愈"
    d._on_event(0x7B, 0x58, False, False, base + 0.1)
    assert fired == [], "Ctrl/Alt 都已不在，单按 F12 不该触发组合键"


def test_gui_state_atomic_write():
    """gui.json 三段设置共存且原子落盘（无 tkinter 的环境跳过）。"""
    try:
        from mwbpy import gui
    except Exception:
        return
    with tempfile.TemporaryDirectory(prefix="mwbpy_gui_") as root:
        cfg = Config(role="listen", shared_key="k", name="G",
                     log_dir=root).normalized()
        gui.save_gui_state(cfg, {"backup": {"enabled": True}})
        from mwbpy.hotkey import HotkeyConfig, save_hotkey_config
        save_hotkey_config(cfg, HotkeyConfig(taps=3, ctrl_side="right"))
        from mwbpy.share import ShareConfig, save_share_config
        save_share_config(cfg, ShareConfig(port=26001))
        data = gui.load_gui_state(cfg)
        assert data["backup"]["enabled"] is True
        assert data["hotkey"]["taps"] == 3
        assert data["share"]["port"] == 26001
        assert not os.path.exists(gui.gui_state_path(cfg) + ".tmp"), \
            "原子替换后不该留下 .tmp"


def test_context_menu_verb_and_queue_claim():
    """回归：Win11 右键必须用 %1；--send 空参数要留痕；队列任务只消费一次。"""
    from mwbpy import share as SH
    from mwbpy import config as C

    cmd = SH.verb_command()
    assert '"%1"' in cmd and "%*" not in cmd, f"右键命令仍用 %*：{cmd}"

    with tempfile.TemporaryDirectory(prefix="mwbpy_verb_") as root:
        cfg = C.Config(log_dir=root).normalized()
        assert SH.cmd_send([], cfg) == 1, "空参数应明确失败并写日志"
        src = os.path.join(root, "a.txt")
        with open(src, "w", encoding="utf-8") as f:
            f.write("hello")
        assert SH.cmd_send([src], cfg) == 0
        qdir = os.path.join(root, SH.QUEUE_DIR)
        assert len([n for n in os.listdir(qdir) if n.endswith(".json")]) == 1

        class _Stop:
            def __init__(self):
                self.n = 0

            def wait(self, _t):
                self.n += 1
                return self.n > 1

        sent = []

        def fake_manager():
            m = SH.ShareManager.__new__(SH.ShareManager)
            m.qdir, m._stop = qdir, _Stop()
            m.send_paths = lambda paths: sent.append(list(paths))
            return m

        fake_manager()._queue_loop()
        assert len(sent) == 1, "任务没被消费"
        assert not [n for n in os.listdir(qdir) if n.endswith((".json", ".doing"))], \
            "处理完还留着队列文件"
        fake_manager()._queue_loop()
        assert len(sent) == 1, "同一个任务被重复发送"


def test_backup_ignores_sync_noise():
    """回归：同步盘上传占位文件与打包产物不能把「最近备份」刷屏。"""
    from mwbpy import backup as BK

    assert "*.baiduyun.uploading.cfg" in BK.DEFAULT_EXCLUDES
    old = BK.BackupWatcher.__new__(BK.BackupWatcher)
    old.cfg = BK.BackupConfig(exclude=("*.tmp",))   # 旧版本 gui.json 存的规则
    assert old._excluded("build/mwbpy/PYZ-00.toc.baiduyun.uploading.cfg"), \
        "旧配置也必须挡掉同步盘占位文件"
    assert not old._excluded("docs/note.txt")
    fresh = BK.BackupWatcher.__new__(BK.BackupWatcher)
    fresh.cfg = BK.BackupConfig()
    assert fresh._excluded("build/mwbpy/PYZ-00.pyz")
    assert fresh._excluded("logs/DESKTOP-99LFME0/gui.json")


def test_share_clipboard_echo_defaults():
    """老 gui.json 里存着 clipboard_echo:false，新版必须自动升级为开启。"""
    old = SH.ShareConfig.from_dict({"enabled": True, "clipboard_echo": False})
    assert old.clipboard_echo is True, "旧配置没升级，对面电脑还是贴不出文字"
    assert SH.ShareConfig().clipboard_echo is True
    off = SH.ShareConfig(clipboard_echo=False).to_dict()
    assert off["auto_paste"] is False and off["clipboard_echo"] is False
    assert SH.ShareConfig.from_dict(off).clipboard_echo is False, "用户主动关掉没被尊重"
    assert SH.ShareConfig.from_dict({"auto_paste": True,
                                     "clipboard_echo": False}).clipboard_echo is True


def test_share_clipboard_echo_route():
    """文字/图片都走主线程回调（payload 形式）/ 关闭不写 / 写入失败必须留痕。"""
    from mwbpy import clip as CL

    with tempfile.TemporaryDirectory(prefix="mwbpy_echo_") as root:
        cfg = Config(role="listen", shared_key="echo-key", name="A",
                     log_dir=os.path.join(root, "log")).normalized()
        p = os.path.join(root, "t.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write("\ufeff回写内容")

        delivered, events = [], []
        m = SH.ShareManager(cfg, SH.ShareConfig(enabled=False, recv_dir=root),
                            lambda k, d: events.append((k, d)),
                            clipboard_fn=lambda payload, meta: delivered.append((payload, meta)))
        m._echo_clipboard(p, "tid1", "文字.txt", "text")
        assert delivered[-1] == ({"kind": "text", "text": "回写内容"},
                                 {"id": "tid1", "name": "文字.txt", "kind": "text"}), \
            "文字没投递到主线程，或 BOM 没被 utf-8-sig 去掉"
        m._echo_clipboard(p, "tid2", "截图.png", "image")
        m.set_clipboard_echo(False)
        m._echo_clipboard(p, "tid3", "文字.txt", "text")
        assert len(delivered) == 2, "关闭开关后仍写了剪贴板，或图片没走剪贴板投递"
        assert delivered[1][0] == {"kind": "image", "path": p}, "图片应带路径投递"

        # 无 GUI 兜底：set_clipboard_text 返回 False 时不能假装成功
        m2 = SH.ShareManager(cfg, SH.ShareConfig(enabled=False, recv_dir=root),
                             lambda k, d: events.append((k, d)))
        old = CL.set_clipboard_text
        CL.set_clipboard_text = lambda text: False
        try:
            m2._echo_clipboard(p, "tid4", "文字.txt", "text")
        finally:
            CL.set_clipboard_text = old
        assert any(k == "clipboard" and d.get("ok") is False and "仅存盘" in d.get("text", "")
                   for k, d in events), "写剪贴板失败被静默吞掉"


def test_set_clipboard_text_uses_window_owner():
    """写剪贴板要带有效窗口句柄，且 OpenClipboard 全失败时必须返回 False。"""
    import ctypes
    from mwbpy import clip as CL

    buf = ctypes.create_string_buffer(4096)
    ptr = ctypes.cast(buf, ctypes.c_void_p).value

    class FakeU:
        def __init__(self):
            self.owners, self.allow = [], True

        def OpenClipboard(self, owner):
            self.owners.append(owner)
            return 1 if self.allow else 0

        def EmptyClipboard(self):
            return 1

        def SetClipboardData(self, fmt, handle):
            return handle

        def CloseClipboard(self):
            return 1

    class FakeK:
        def GlobalAlloc(self, flags, size):
            return 7

        def GlobalLock(self, handle):
            return ptr

        def GlobalUnlock(self, handle):
            return 1

        def GlobalFree(self, handle):
            pass

    fake_u, fake_k = FakeU(), FakeK()
    old_libs, old_get = CL._libs, CL.get_clipboard_text
    CL._libs = lambda: (fake_u, fake_k)
    CL.get_clipboard_text = lambda: "测试文字"
    try:
        assert CL.set_clipboard_text("测试文字", hwnd=12345) is True
        assert fake_u.owners == [12345], "没有用有效窗口做剪贴板 owner"
        CL.get_clipboard_text = lambda: "别的内容"
        assert CL.set_clipboard_text("测试文字", hwnd=12345) is False, \
            "读回对不上却报成功，界面会显示假的『可粘贴』"
        CL.get_clipboard_text = lambda: "测试文字"
        fake_u.allow = False
        assert CL.set_clipboard_text("测试文字") is False, \
            "OpenClipboard 失败却报成功"
    finally:
        CL._libs, CL.get_clipboard_text = old_libs, old_get


def test_hotkey_follows_focus():
    """一套键鼠：焦点在哪台就由哪台数连击，且每种按键恰好被观察一次。"""
    import time
    from mwbpy import hooks as HO
    from mwbpy import hotkey as HK

    # 1) 分流矩阵：local 看物理 / remote_out 都不看 / remote_in 只看注入
    assert HO.observe_key(False, "local") is True
    assert HO.observe_key(True, "local") is False
    assert HO.observe_key(False, "remote_out") is False
    assert HO.observe_key(True, "remote_out") is False
    assert HO.observe_key(False, "remote_in") is False
    assert HO.observe_key(True, "remote_in") is True

    class Engine:
        def __init__(self, mode):
            self.mode = mode

    class Obs:
        def __init__(self):
            self.seen = []
            self.resets = 0

        def __call__(self, *args):
            self.seen.append(args)

        def reset(self):
            self.resets += 1

    def feed(mode, injected):
        hm = HO.HookManager(Engine(mode))
        ob = Obs()
        hm.key_observer = ob
        for i in range(4):
            hm._route_key(0x11, 0x1D, i % 2 == 1, False, injected)
        return ob

    # 本机控制：物理键全收（两击的 down/up），注入键一个都不收
    ob = feed("local", False)
    assert ob.seen == [(0x11, 0x1D, False, False), (0x11, 0x1D, True, False)] * 2
    assert feed("local", True).seen == []
    # 本机正在控制对面：物理键全被吞掉转发，本机不能也发一份
    assert feed("remote_out", False).seen == []
    assert feed("remote_out", True).seen == []
    # 本机被对面控制：转发来的是注入键，只认这一份；
    # 本机物理键 engine 原本就会再注入一份，若两份都数会双计误触发。
    assert len(feed("remote_in", True).seen) == 4
    assert feed("remote_in", False).seen == []

    # 同一模式只重置一次；切模式才再清一次残留
    hm = HO.HookManager(Engine("local"))
    ob = Obs()
    hm.key_observer = ob
    hm._route_key(0x11, 0, False, False, False)
    hm._route_key(0x11, 0, True, False, False)
    assert ob.resets == 1, "同一模式内不该反复重置"
    hm.engine.mode = "remote_out"
    hm._route_key(0x11, 0, False, False, False)
    assert ob.resets == 2, "跨屏切换应清掉上一台残留的连击/按住状态"

    # 2) 真检测器：两击能触发；切换时的异步重置能挡住半次连击凑数
    def two_taps(d, base):
        d._on_event(0x11, 0x1D, False, False, base)
        d._on_event(0x11, 0x1D, True, False, base + 0.03)
        d._on_event(0x11, 0x1D, False, False, base + 0.10)
        d._on_event(0x11, 0x1D, True, False, base + 0.13)

    fired = []
    d = HK.TapDetector(HK.HotkeyConfig(taps=2, window_ms=250),
                       lambda: fired.append("fire"))
    two_taps(d, time.monotonic())
    time.sleep(0.5)
    d._check_expiry()
    assert fired == ["fire"], "注入/物理的两击都应能触发"

    fired2 = []
    d2 = HK.TapDetector(HK.HotkeyConfig(taps=2, window_ms=250),
                        lambda: fired2.append("fire"))
    base = time.monotonic()
    d2._on_event(0x11, 0x1D, False, False, base)
    d2._on_event(0x11, 0x1D, True, False, base + 0.03)
    d2.request_reset()
    assert d2._reset_pending is True
    d2._reset_pending = False
    d2.reset()                      # 模拟工作线程消费重置请求
    d2._on_event(0x11, 0x1D, False, False, base + 0.10)
    d2._on_event(0x11, 0x1D, True, False, base + 0.13)
    time.sleep(0.5)
    d2._check_expiry()
    assert fired2 == [], "切换前残留的半次连击不该凑成一次触发"
    assert hasattr(HK.ShareTrigger, "reset"), "ShareTrigger 需暴露 reset 给钩子"

    # 3) 光标守护注入鼠标时，不能把用户真按的键盘事件误判成注入键
    from mwbpy import win32 as W
    old_send, seen = W.user32.SendInput, []

    def fake_send(*_args):
        seen.append((W.is_injecting(), W.is_injecting_key()))
        return 1

    W.user32.SendInput = fake_send
    try:
        W._send_input(W.INPUT(type=W.INPUT_MOUSE))
        W._send_input(W.INPUT(type=W.INPUT_KEYBOARD))
    finally:
        W.user32.SendInput = old_send
    assert seen == [(True, False), (True, True)], seen
    assert not W.is_injecting() and not W.is_injecting_key(), "注入计数没归零"


# ---------- 精简后的设置页 ----------

class _FakeVar:
    """不建 Tk 窗口也能测读配置：只实现 get/set。"""

    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def test_slim_ui_fixed_defaults():
    """界面删掉的开关仍按定稿全开；热键固定双击任意 Ctrl，旧配置不拖后腿。"""
    from mwbpy import gui
    from mwbpy.hotkey import HotkeyConfig, save_hotkey_config

    app = gui.App.__new__(gui.App)
    app._sh_enabled = _FakeVar(True)
    app._sh_recv = _FakeVar("D:\\recv")
    app._sh_port = _FakeVar("25901")
    app._sh_rate = _FakeVar("4")
    app._sh_max = _FakeVar("500")
    app._hk_mode = _FakeVar("tap")

    scfg = app._share_read_cfg()
    assert (scfg.auto_receive, scfg.context_menu, scfg.clipboard_echo) == \
        (True, True, True), "删掉开关后定稿行为没保住"
    assert scfg.port == 25901 and scfg.recv_dir == "D:\\recv", scfg
    h = app._hk_read_cfg()
    assert (h.enabled, h.mode, h.taps, h.window_ms, h.ctrl_side) == \
        (True, "tap", 2, 400, "any"), h
    app._hk_mode.set("off")
    assert app._hk_read_cfg().enabled is False, "热键开关关不掉"

    with tempfile.TemporaryDirectory(prefix="mwbpy_ui_") as root:
        cfg = Config(role="listen", shared_key="k", name="G",
                     log_dir=root).normalized()
        save_hotkey_config(cfg, HotkeyConfig(mode="combo", taps=3,
                                             ctrl_side="right"))
        app.cfg = cfg
        app._share_load_vars(SH.ShareConfig())
        assert app._hk_mode.get() == "tap", "旧组合键配置没被界面归一"
        h = app._hk_read_cfg()
        assert (h.mode, h.taps, h.ctrl_side) == ("tap", 2, "any"), h


def test_slim_ui_layout():
    """两页只留必要控件，长篇说明与高级参数不再出现（无显示环境跳过）。"""
    try:
        import tkinter as tk
        from tkinter import ttk
        from mwbpy import gui
    except Exception:
        return
    try:
        root = tk.Tk()
    except Exception:
        return
    root.withdraw()
    try:
        with tempfile.TemporaryDirectory(prefix="mwbpy_ui_") as logdir:
            cfg = Config(role="listen", shared_key="k", name="G",
                         log_dir=logdir).normalized()
            nb = ttk.Notebook(root)
            nb.pack()
            app = gui.App.__new__(gui.App)
            app.root, app.cfg, app._trigger = root, cfg, None
            app._bk_row_target = {}
            app._build_backup_tab(nb)
            app._build_share_tab(nb)
            root.update_idletasks()

            def collect(page):
                out = []

                def walk(w):
                    for c in w.winfo_children():
                        try:
                            t = str(c.cget("text"))
                            if t:
                                out.append(t)
                        except Exception:
                            pass
                        walk(c)
                        out.append(c)
                walk(page)
                return out

            bk = collect(nb.nametowidget(nb.tabs()[0]))
            sh = collect(nb.nametowidget(nb.tabs()[1]))
            bk_text = [x for x in bk if isinstance(x, str)]
            sh_text = [x for x in sh if isinstance(x, str)]
            for word in ("选项", "扫描间隔", "去抖", "排除规则", "保留策略",
                         "子目录按原结构镜像", "保存并应用", "立即全量备份"):
                assert not any(word in t for t in bk_text), (word, bk_text)
            for word in ("通道参数", "限速", "启用右键菜单", "自动接收", "保存热键",
                         "击数", "判定窗口", "按两下试试", "改三击", "两个入口"):
                assert not any(word in t for t in sh_text), (word, sh_text)
            for word in ("启用", "立即备份", "监视文件夹", "备份到", "最近备份"):
                assert any(word in t for t in bk_text), (word, bk_text)
            for word in ("启用", "接收文件夹", "连击 Ctrl 传送", "传输记录"):
                assert any(word in t for t in sh_text), (word, sh_text)

            # 开关用 StringVar + onvalue/offvalue，必须真能切成 off / tap
            cb = next(w for w in sh if isinstance(w, ttk.Checkbutton)
                      and "连击" in str(w.cget("text")))
            cb.invoke()
            assert app._hk_mode.get() == "off", app._hk_mode.get()
            cb.invoke()
            assert app._hk_mode.get() == "tap", app._hk_mode.get()
    finally:
        root.destroy()


def test_share_txt_cleanup():
    """文本复制的「文字_*.txt」超期（按小时）自动删，其余文件/图片（含用户主动传的 .txt）一动不动。"""
    from mwbpy import config as C
    from mwbpy.share import ShareManager, ShareConfig, TXT_PREFIX

    rd = tempfile.mkdtemp(prefix="mwbpy_txtcln_")
    now = time.time()
    old = now - 10 * 86400.0
    cases = {
        f"{TXT_PREFIX}old.txt": (old, True),        # 文本·远超 1h → 删
        f"{TXT_PREFIX}2h.txt": (now - 2 * 3600.0, True),   # 文本·2 小时前 → 删
        f"{TXT_PREFIX}30m.txt": (now - 30 * 60.0, True),   # 文本·30 分钟前 → 留
        f"{TXT_PREFIX}new.txt": (now, True),         # 文本·刚刚 → 留
        "readme.txt": (old, True),                  # 用户主动传的 .txt·旧 → 留（前缀不符）
        f"{TXT_PREFIX}old.bmp": (old, False),       # 同名前缀但非 .txt → 留
        "截图_old.png": (old, False),               # 图片·旧 → 留（用户自己删）
        "a (1).txt": (old, False),                  # 同名加序号·旧 → 留（不是文本复制）
    }
    for name, (mtime, is_file) in cases.items():
        p = os.path.join(rd, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write("x")
        os.utime(p, (mtime, mtime))

    cfg = C.Config(role="listen", shared_key="k", name="T",
                   log_dir=tempfile.mkdtemp(prefix="mwbpy_txtcln_log_")).normalized()
    mgr = ShareManager(cfg, ShareConfig(recv_dir=rd, txt_keep_hours=1, enabled=True))

    mgr._cleanup_text_txt()
    for name in (f"{TXT_PREFIX}old.txt", f"{TXT_PREFIX}2h.txt"):
        assert not os.path.exists(os.path.join(rd, name)), f"过期文本未被清理：{name}"
    for name in (f"{TXT_PREFIX}30m.txt", f"{TXT_PREFIX}new.txt",
                 "readme.txt", f"{TXT_PREFIX}old.bmp", "截图_old.png", "a (1).txt"):
        assert os.path.exists(os.path.join(rd, name)), f"误删了不该删的：{name}"

    # keep_hours=0 关掉清理：即便有极老文本也保留
    p = os.path.join(rd, f"{TXT_PREFIX}old2.txt")
    with open(p, "w", encoding="utf-8") as f:
        f.write("x")
    os.utime(p, (old, old))
    mgr.scfg.txt_keep_hours = 0
    mgr._cleanup_text_txt()
    assert os.path.exists(os.path.join(rd, f"{TXT_PREFIX}old2.txt")), "keep_hours=0 不该清理"


def test_gui_tabs_build():
    """真实构建截图页：曾因把 wraplength 误传给 .pack() 抛 TclError，
    导致 App.__init__ 失败、程序在真机上一启动就退出，而 CLI 自检完全测不到。"""
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError:
        return                                   # 无 tkinter 的解释器跳过
    try:
        root = tk.Tk()
    except Exception:
        return                                   # 无显示环境（headless）跳过
    try:
        root.withdraw()
        from mwbpy.gui import App
        nb = ttk.Notebook(root)
        stub = App.__new__(App)                   # 不跑 __init__，不启核心/端口/钩子
        stub._snap = None
        stub._build_snap_tab(nb)
        root.update()
        assert len(nb.tabs()) == 1, "截图页未加入 Notebook"
    finally:
        root.destroy()


def test_snap_tab_minimal_help_text():
    """设置页只留一句简短说明；大段教程一律交给图标悬停提示，别再堆回来。"""
    import os
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError:
        return
    try:
        root = tk.Tk()
    except Exception:
        return
    try:
        root.withdraw()
        from mwbpy.gui import App
        nb = ttk.Notebook(root)
        stub = App.__new__(App)
        stub._snap = None
        stub._build_snap_tab(nb)
        root.update()
        page = nb.winfo_children()[0]
        helps, controls = [], []

        def walk(w):
            for c in w.winfo_children():
                try:
                    t = str(c.cget("text"))
                except Exception:
                    t = ""
                if isinstance(c, ttk.Label) and t and len(t) > 12:
                    helps.append(t)            # 排除空状态行
                controls.append((type(c).__name__, t))
                walk(c)

        walk(page)
        assert len(helps) == 1, f"设置页说明又变多了：{helps}"
        assert len(helps[0]) <= 30, f"说明太长：{helps[0]}"
        assert "F1" in helps[0] and "悬停" in helps[0], helps[0]
        # 「立即截图」按钮和「F1 后先框选区域」开关已删除，不许再回来
        all_text = " ".join(t for _, t in controls)
        assert "立即截图" not in all_text, all_text
        assert "F1 后先框选区域" not in all_text, all_text
        assert not any(k == "Button" for k, _ in controls), \
            f"截图页不该再有按钮：{controls}"
        checks = [t for k, t in controls if k == "Checkbutton"]
        assert checks == ["启用截图（F1）"], checks
        here = os.path.dirname(os.path.abspath(__file__))
        src = open(os.path.join(here, "mwbpy", "gui.py"), encoding="utf-8").read()
        for gone in ("默认「移动」模式", "选框下方只有一排", "可反复按 F1 多次截图",
                     "标注固定红色", "100% 与 200%", "跨机时同样按",
                     "立即截图", "F1 后先框选区域", "_snap_region", "_snap_now"):
            assert gone not in src, f"旧说明/旧控件又回来了：{gone}"
    finally:
        root.destroy()


def main():
    print("=== MWBpy 自检（不会接管你的鼠标键盘）===\n")
    check("ChaCha20 符合 RFC 8439 测试向量", test_chacha_vector)
    check("加密帧往返 / 篡改拒绝 / 口令不一致拒绝", test_crypto_roundtrip)
    check("协议编解码", test_protocol)
    check("配置校验：connect 缺 IP 被拒", test_config)
    check("配置校验：非法跨屏方向被拒", test_config_side)
    check("状态机：跨出 / 转发 / 收回", test_engine_state_machine)
    check("状态机：Ctrl+Alt+Q 紧急收回", test_panic_hotkey)
    check("状态机：断线强制回本机", test_disconnect_forces_local)
    check("链路：位移刷屏时按键仍能发出去", test_priority_lane)
    check("链路：位移刷屏后按键不被压延迟", test_key_not_starved_by_flood)
    check("链路：握手 + 收发 + 掐断后自动重连", test_link_handshake_and_reconnect)
    check("链路：口令不一致拒绝连接", test_wrong_key_rejected)
    check("本地备份：路径安全校验与时间戳命名", test_backup_paths_and_naming)
    check("本地备份：索引移出备份目录 / 旧账本自动迁移 / 历史不丢", test_backup_index_moved_out_of_dst)
    check("本地备份：新建/改内容/去重/子目录/排除/删除/断电残留/重启", test_backup_full_flow)
    check("本地备份：保留策略清理走 .trash", test_backup_retention_uses_trash)
    check("文件共享：bulk 帧加密/篡改拒绝/路径安全", test_share_crypto_and_paths)
    check("文件共享：双实例传输/sha256/同名/续传/暂停接收/文件夹", test_share_loopback_transfer)
    check("剪贴板：DIB→PNG/BMP 回退、HDROP 多选、文字编码", test_clip_formats)
    check("传送热键：连击误触保护 / 左右 Ctrl / 设置共存", test_hotkey_tap_detector)
    check("传送热键：连击→剪贴板→通道→对端落盘（文字/图片/文件）", test_hotkey_share_e2e)
    check("回归：UTF-16 文字不被中途截断 / HDROP 尾部垃圾不入列", test_clip_utf16_boundaries)
    check("回归：非法 sha 的 OFFER 在任何写盘之前被拒", test_share_rejects_unsafe_sha)
    check("回归：同一文件并发传送两份都完整落盘", test_share_concurrent_same_sha)
    check("回归：嵌套目录排除 / 扫描出错不误判删除", test_backup_nested_exclude_and_walk_error)
    check("回归：组合键命中与丢 keyup 自愈", test_hotkey_combo_and_stale_state)
    check("回归：gui.json 三段共存与原子落盘", test_gui_state_atomic_write)
    check("回归：右键 verb 用 %1 / 队列任务只消费一次", test_context_menu_verb_and_queue_claim)
    check("回归：同步盘占位文件与打包产物不进最近备份", test_backup_ignores_sync_noise)
    check("回归：旧配置自动开启文字回写 / 用户关闭后保持", test_share_clipboard_echo_defaults)
    check("回归：文字回写投递主线程 / 失败不留哑巴成功", test_share_clipboard_echo_route)
    check("回归：写剪贴板带窗口 owner / 打开失败返回 False", test_set_clipboard_text_uses_window_owner)
    check("焦点跟随：一套键鼠双向连击 / 每种按键只观察一次 / 切换清残留", test_hotkey_follows_focus)
    check("精简界面：删掉的开关仍按定稿全开 / 热键固定双击任意 Ctrl", test_slim_ui_fixed_defaults)
    check("精简界面：两页只剩必要控件 / 开切确实生效", test_slim_ui_layout)
    check("文件共享：文本 .txt 超期自动清理 / 其余文件图片不动 / 可关闭", test_share_txt_cleanup)
    check("截图模块：配置读写 / 抓取 / 编辑器可构造", test_snap_config_and_capture)
    check("截图回归：通道错位花屏自检 / 灰度修复 / GDI 抓屏颜色与尺寸", test_snap_capture_color_integrity)
    check("GUI 页签：截图页可真实构建（pack 参数合法）", test_gui_tabs_build)
    check("一体化工作台：单窗口选区→标注→钉屏 / 工具条齐全 / 坐标平移", test_snap_workbench_single_window)
    check("截图回归：工作台入口兜底修复花屏 / 成品 PNG 绝不花屏", test_snap_workbench_repairs_broken_input)
    check("截图回归：复制粘贴 CF_DIB 行滤波不串 R/B（不再出现绿色花屏）", test_clip_png_row_filters_keep_rgb_order)
    check("工作台：默认移动模式 / 删重做 / 单排工具条 / 小屏自适应不拥挤", test_snap_toolbar_single_row_adaptive)
    check("工作台：全图标按钮 / 零文字标签 / 悬停说明气泡", test_snap_toolbar_icons_and_tooltips)
    check("工作台：文字输入框更高 / 悬浮提示放大 / 均为像素字号", test_snap_text_entry_and_tooltip_sizes)
    check("工作台：100% 大屏按 DPI 缩小 UI / 200% 高分屏保持原设计", test_snap_ui_dpi_scaling)
    check("钉屏：选区附近偏移显示 / Esc 删除 / 下次截图可拼进已有钉图", test_pin_origin_esc_and_recapture)
    check("钉屏：偏移小而可见 / 多张级联封顶 / 贴屏幕边缘自动翻向", test_pin_offset_cascade_and_edges)
    check("钩子：会话窗口 thunk 常驻 / teardown 不碰原生窗口（防访问违规崩溃）", test_hooks_session_window_crash_guard)
    check("跨机截图：F1 按鼠标所在屏幕决定由哪台截（不再跳过被控）", test_snap_f1_follows_cursor_across_machines)
    check("设置页：只留一句简短说明 / 大段教程不再堆回来", test_snap_tab_minimal_help_text)
    check("跨机鼠标：缩放系数恒为 1.0（DPI/分辨率/扩展屏/投影仪均不影响手感，撤销错误轴上的缩放）", test_in_scale_is_unity)
    check("跨机鼠标：config.dpi_scale 仍作手动逃生口、按机器名覆盖 1.0", test_in_scale_manual_override)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n=== 结果：{passed}/{len(RESULTS)} 通过 ===")
    for name, ok, err in RESULTS:
        if not ok:
            print(f"  未通过：{name} -> {err}")
    return 0 if passed == len(RESULTS) else 1


# ---------- 截图模块（独立新增，尽量不依赖真实显示） ----------

def test_snap_config_and_capture():
    import tempfile
    import types
    from mwbpy import snap as SN
    from mwbpy.config import Config
    # 默认配置：F1 后一律先框选区域
    assert SN.SnapConfig().enabled is True
    assert SN.SnapConfig().region_select is True
    # 配置读写往返：enabled 照常持久化；region_select 已无开关，
    # 旧 gui.json 里存过 false 的用户升级后也必须被拉回 True。
    cfg = Config(name="t", shared_key="k")
    cfg.log_dir = tempfile.mkdtemp(prefix="mwbsnap-")
    sc = SN.load_snap_config(cfg)
    assert sc.enabled is True and sc.region_select is True
    sc.enabled = False
    sc.region_select = False
    SN.save_snap_config(cfg, sc)
    back = SN.load_snap_config(cfg)
    assert back.enabled is False and back.region_select is True

    # 冻结屏框选：类可导入；_resize 是纯计算，无需建窗口即可验证不越界/不反转
    try:
        import tkinter  # noqa: F401
        from mwbpy.snap_gui import Editor, PinWindow, RegionSelector
    except Exception:
        pass                       # 无 tkinter / 无显示：跳过 GUI 相关检查
    else:
        assert callable(Editor) and callable(PinWindow) and callable(RegionSelector)
        stub = types.SimpleNamespace(
            MIN_SIZE=RegionSelector.MIN_SIZE,
            _img=types.SimpleNamespace(width=1920, height=1080))
        # 右下角往外拽到屏幕外 → 必须被夹在图片边界内
        r = RegionSelector._resize(stub, [100, 100, 300, 300], "se", 9000, 9000)
        assert r == [100, 100, 1920, 1080], r
        # 左上角往外拽到负坐标 → 必须被夹在 0，且右下角不动
        r = RegionSelector._resize(stub, [100, 100, 300, 300], "nw", -500, -500)
        assert r == [0, 0, 300, 300], r

    # 抓取：有显示则应当返回 (PIL Image, 显示器矩形)；无显示环境允许跳过
    try:
        img, rect = SN.capture_cursor_monitor_ex()
    except Exception:
        return
    assert hasattr(img, "size") and img.size[0] > 0 and img.size[1] > 0
    assert isinstance(rect, tuple) and len(rect) == 4
    assert rect[2] > rect[0] and rect[3] > rect[1]
    # 兼容旧接口
    assert SN.capture_cursor_monitor().size[0] > 0


def test_snap_capture_color_integrity():
    """绿色花屏回归：通道错位自检、灰度修复、GDI 主路径抓屏尺寸与颜色。"""
    from PIL import Image
    from mwbpy import snap as SN

    # 1) 复刻现场花屏：白底上有逐行 R/B 互换、G=255 的亮绿横条
    bad = Image.new("RGB", (200, 120), (255, 255, 255))
    px = bad.load()
    for y in range(20, 100):
        for x in range(20, 180):
            px[x, y] = (101, 255, 5) if y % 2 else (5, 255, 101)
    b, p = SN.channel_noise(bad)
    assert b > 0.06 and p > 0.012, (b, p)
    assert SN._is_channel_broken(bad), "花屏必须被自检识别"
    fixed = SN.repair_channel_noise(bad)
    assert not SN._is_channel_broken(fixed), "修复后不该再有绿色伪影"
    assert fixed.getpixel((5, 5)) == (255, 255, 255), "正常白区必须逐字节保留"

    # 2) 现场第二种花屏：青 / 黄 / 紫 / 蓝互换色，不只亮绿。修复必须全覆盖。
    mix = Image.new("RGB", (200, 120), (255, 255, 255))
    mpx = mix.load()
    cols = [(1, 255, 253), (72, 255, 255), (255, 255, 72),
            (73, 0, 203), (203, 0, 73), (140, 240, 9), (9, 240, 140)]
    for y in range(20, 100):
        for x in range(20, 180):
            mpx[x, y] = cols[(y // 2) % len(cols)]
    assert SN._is_channel_broken(mix), "全色错位也必须被自检识别"
    fixed_mix = SN.repair_channel_noise(mix)
    assert not SN._is_channel_broken(fixed_mix), "青/黄/紫伪影也必须被清掉"
    assert fixed_mix.getpixel((5, 5)) == (255, 255, 255), "白区必须逐字节保留"

    # 3) 正常画面不能被误判 / 误修复
    clean = Image.new("RGB", (200, 120), (245, 245, 245))
    assert not SN._is_channel_broken(clean)

    # 4) 真实抓屏：主路径 GDI 32bpp 按 BGRX 解码，颜色正常且尺寸严格等于目标屏
    try:
        img, rect = SN.capture_cursor_monitor_ex()
    except Exception:
        return                                   # 无显示环境跳过
    assert img.mode == "RGB", img.mode
    assert not SN._is_channel_broken(img), "真实抓屏不该出现绿色花屏"
    assert img.size == (rect[2] - rect[0], rect[3] - rect[1]), (img.size, rect)
    im24 = SN._gdi_grab((rect[0] + 5, rect[1] + 5, rect[0] + 105, rect[1] + 65), 24)
    assert im24.size == (100, 60) and not SN._is_channel_broken(im24), "24bpp 备用抓法可用"

    # 5) 模拟故障电脑：32bpp GDI 与 Pillow 全部返回通道错位花屏，
    #    必须继续换到 24bpp 的干净结果（而不是靠灰度修复硬扛）。
    from PIL import ImageChops
    broken = Image.new("RGB", img.size, (255, 255, 255))
    bpx = broken.load()
    for y in range(0, broken.height, 4):
        for x in range(0, broken.width, 4):
            bpx[x, y] = (101, 255, 5)
            if y + 1 < broken.height:
                bpx[x, y + 1] = (5, 255, 101)
    assert SN._is_channel_broken(broken), "模拟样本必须能被识别为花屏"
    old_gdi, old_grab = SN._gdi_grab, SN.ImageGrab.grab

    def fake_gdi(box, bpp=32):
        return broken.copy() if bpp == 32 else old_gdi(box, bpp)

    SN._gdi_grab = fake_gdi
    SN.ImageGrab.grab = lambda *a, **kw: broken.copy()
    try:
        img2, _ = SN.capture_cursor_monitor_ex()
    finally:
        SN._gdi_grab, SN.ImageGrab.grab = old_gdi, old_grab
    assert not SN._is_channel_broken(img2), "32bpp 花屏时必须切到 24bpp 干净图"
    assert ImageChops.difference(img2, SN.repair_channel_noise(broken)).getbbox() \
        is not None, "应该是换抓法拿到真实画面，不该只是灰度修复"


def test_snap_workbench_single_window():
    """一体化工作台：一个窗口内完成 选区 → 标注 → 钉屏，不再弹第二个编辑器。"""
    import io
    import types
    try:
        import tkinter as tk
        from PIL import Image
        from mwbpy import snap_gui as SG
    except ImportError:
        return
    try:
        root = tk.Tk()
    except Exception:
        return                                   # 无显示环境（headless）跳过
    try:
        root.withdraw()
        # 1) 公共导出：裁剪到选区后，标注坐标必须跟着平移
        im = Image.new("RGB", (100, 80), (255, 255, 255))
        shapes = [{"type": "rect", "x1": 30, "y1": 20, "x2": 60, "y2": 50,
                   "color": "#ff0000", "w": 1}]
        out = Image.open(io.BytesIO(SG.render_annotated_png(
            im, shapes, box=(20, 10, 80, 70)))).convert("RGB")
        assert out.size == (60, 60), out.size
        assert out.getpixel((10, 10)) == (255, 0, 0), out.getpixel((10, 10))

        # 2) 工作台：所有功能都在选区框下方的工具条上
        got = []
        sel = SG.RegionSelector(root, Image.new("RGB", (1280, 800), (255, 255, 255)),
                                (0, 0, 1280, 800),
                                on_done=lambda a, p, o=None: got.append((a, p)))
        acts = {b[4] for b in sel._buttons}
        for need in ("t:select", "t:arrow", "t:rect", "t:text", "t:pen", "undo",
                     "copy", "pin_local", "pin_peer", "save", "close"):
            assert need in acts, f"工具条缺按钮 {need}: {sorted(acts)}"
        # 按用户要求：删掉重做按钮；确定/整屏/重选/取消、调色与色板也全部去掉
        for gone in ("redo", "ok", "full", "reset", "cancel", "color"):
            assert gone not in acts, f"不该再出现按钮 {gone}"
        # 所有按钮只排一排，互不重叠、留有间距、不超出屏幕
        assert len({b[1] for b in sel._buttons}) == 1, "工具条只能有一排"
        xs = sorted((b[0], b[2]) for b in sel._buttons)
        for (_a1, a2), (b1, _b2) in zip(xs, xs[1:]):
            assert b1 - a2 >= 4, "按钮之间不能挤在一起"
        assert xs[0][0] >= 0 and xs[-1][1] <= 1280, "工具条不能超出屏幕"
        assert not any(a.startswith("sw") for a in acts), "不该再出现色板"
        # 回归护栏：Canvas 上任何图层都不允许用 stipple（Windows 下会渲染成绿色花屏）
        for it in sel.canvas.find_all():
            try:
                assert not sel.canvas.itemcget(it, "stipple"), \
                    f"图层 {it} 仍在用 stipple，会产生绿色伪影"
            except tk.TclError:
                pass

        def ev(x, y, t=0):
            # state=8 (Mod1) 是实测 Windows <ButtonPress-1> 的真实值。用旧代码
            # 「ev.state & 0x2000C 判 Alt」时，这一下会被误判成移动选区，
            # 标注工具全失效——整个工作台测试都在这个真实条件下跑，守住回归。
            return types.SimpleNamespace(x=x, y=y, time=t, state=8)

        # 3) 拖出选区：松手「不锁定」，边框/手柄常驻，默认是「移动」模式
        sel._down(ev(40, 40, 100))
        sel._move(ev(400, 300, 110))
        sel._up(ev(400, 300, 120))
        assert sel._sel == [40, 40, 400, 300], sel._sel
        assert not sel._closed
        assert sel.tool.get() == "select", "默认应是正常鼠标（移动）模式"
        acts = {b[4] for b in sel._buttons}
        assert "back" not in acts, "「改选区」按钮应已去掉"
        assert not hasattr(sel, "phase"), "不该再有「锁定/改选区」阶段"
        # 8 个白色手柄在松手后必须仍然画在画布上
        handles = 0
        for it in sel.canvas.find_all():
            try:
                if (sel.canvas.type(it) == "rectangle"
                        and sel.canvas.itemcget(it, "fill") == "#ffffff"):
                    handles += 1
            except tk.TclError:
                pass
        assert handles >= 8, f"松手后手柄应仍可见，实际 {handles} 个"

        # 不用任何按钮：直接拖右下角白点就能改选区（用户要求的「默认可调整」）
        sel._down(ev(400, 300, 1000))
        sel._move(ev(450, 340, 1010))
        sel._up(ev(450, 340, 1020))
        assert sel._sel == [40, 40, 450, 340], sel._sel
        # 拖回原尺寸，保证后面成品尺寸断言仍是 360×260
        sel._down(ev(450, 340, 1030))
        sel._move(ev(400, 300, 1040))
        sel._up(ev(400, 300, 1050))
        assert sel._sel == [40, 40, 400, 300], sel._sel

        # 工具切换仍走真实按钮命中路径
        def click(act, t=1000):
            for x1, y1, x2, y2, a in sel._buttons:
                if a == act:
                    sel._down(ev((x1 + x2) // 2, (y1 + y2) // 2, t))
                    return
            raise AssertionError("工具条缺按钮 " + act)
        click("t:rect")
        assert sel.tool.get() == "rect"
        click("t:arrow")
        assert sel.tool.get() == "arrow"

        # 3.5) 默认「移动」模式：框内拖拽整体移动选区，不产生任何标注
        click("t:select")
        assert sel.tool.get() == "select"
        sel._down(ev(100, 100, 1100))
        sel._move(ev(140, 130, 1110))
        sel._up(ev(140, 130, 1120))
        assert sel._sel == [80, 70, 440, 330], sel._sel
        assert len(sel.shapes) == 0, "默认模式框内拖拽不能画标注"
        sel._sel = [40, 40, 400, 300]      # 复位，后续成品尺寸断言仍为 360×260
        # 点了工具按钮之后，框内拖拽才画标注
        click("t:arrow")
        assert sel.tool.get() == "arrow"

        # 4) 标注 + 撤销（界面已无重做按钮，Ctrl+Y 快捷键仍可用）
        sel._down(ev(60, 60, 200))
        sel._move(ev(300, 200, 210))
        sel._up(ev(300, 200, 220))
        assert len(sel.shapes) == 1, sel.shapes
        assert sel._sel == [40, 40, 400, 300], "框内拖拽必须是标注，不能整体移动选区"
        sel._undo()
        assert len(sel.shapes) == 0
        sel._redo()
        assert len(sel.shapes) == 1

        # 4.5) 文字：直接在冻结画面上开内嵌输入框，不弹独立对话窗口
        sel.tool.set("text")
        sel._annot_down(ev(80, 90, 300))
        assert isinstance(sel._text_entry, tk.Entry), "文字应在画面内嵌输入框"
        root.update()                       # 让 after_idle 的 focus_force 生效
        fg = root.focus_get()
        if fg is not None:                  # 无显示环境可能拿不到焦点
            assert fg is sel._text_entry, "内嵌输入框必须拿到键盘焦点"
        assert sel._text_entry.bind("<Return>"), "回车绑定必须存在"
        sel._text_entry.insert(0, "测试文字")
        sel._on_return()                    # 窗口级回车兜底（焦点异常时也能提交）
        assert sel._text_entry is None
        assert len(sel.shapes) == 2 and sel.shapes[-1]["type"] == "text"
        assert sel.shapes[-1]["text"] == "测试文字"
        # Esc 在输入框激活时只取消输入，不能把整张图关掉
        sel._add_text(90, 100)
        sel._on_escape()
        assert sel._text_entry is None and not sel._closed
        sel.tool.set("arrow")

        # 5) 框外拖拽 = 重选范围，已画标注不能丢（标注存的是冻结全屏坐标）
        sel._down(ev(700, 600, 400))
        sel._move(ev(800, 700, 410))
        sel._up(ev(800, 700, 420))
        assert sel._sel == [700, 600, 800, 700], sel._sel
        assert len(sel.shapes) == 2, "重选不能丢标注"
        sel._sel = [40, 40, 400, 300]

        # 6) 直接钉本机：回调 (action, png)；成品尺寸 = 选区，标注已烧进图
        sel._finish("pin_local")
        assert len(got) == 1 and got[0][0] == "pin_local", got
        out2 = Image.open(io.BytesIO(got[0][1])).convert("RGB")
        assert out2.size == (360, 260), out2.size
        # 压暗只用于「显示」，成品必须是未压暗的原图
        assert out2.getpixel((0, 0)) == (255, 255, 255), "压暗被烧进成品图了"
        assert sel._closed
        assert any(out2.getpixel((x, y))[0] > 200 and out2.getpixel((x, y))[1] < 80
                   for x in range(18, 32) for y in range(18, 32)), "标注未烧进成品"
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_snap_toolbar_single_row_adaptive():
    """回归：默认移动模式 / 删重做 / 工具条只一排 / 小屏按钮不拥挤。

    旧实现按固定像素宽度逐个累加再折行，屏幕一窄就在 300~420px 里挤成两行；
    现在按钮按屏幕可用宽度等比铺开，字号/间距/高度同步自适应。
    """
    import types
    try:
        import tkinter as tk
        from PIL import Image
        from mwbpy import snap_gui as SG
    except Exception:
        return

    R = SG.RegionSelector
    prev_total = 0
    for w in (640, 800, 1024, 1366, 1920, 2880):
        # 按 200% 设计基准（ui=1.0）验证布局；100% 屏的缩小版另测
        p1 = lambda v: max(1, int(round(v)))
        stub = types.SimpleNamespace(
            _img=types.SimpleNamespace(width=w, height=800),
            _toolbar_items=lambda: R._toolbar_items(None),
            ui=1.0,
            ui_margin=p1(R.TOOLBAR_MARGIN), ui_max_w=p1(R.TOOLBAR_MAX_W),
            ui_btn_min=p1(R.BTN_MIN), ui_btn_max=p1(R.BTN_MAX),
            ui_gap=8, ui_gap_small=6, ui_gap_tiny=4, ui_btn_floor=24,
            TOOLBAR_MARGIN=R.TOOLBAR_MARGIN,
            TOOLBAR_MAX_W=R.TOOLBAR_MAX_W,
            BTN_MIN=R.BTN_MIN, BTN_MAX=R.BTN_MAX)
        items, widths, gap, bh, font = R._toolbar_layout(stub)
        acts = {it[1] for it in items}
        assert "t:select" in acts and "redo" not in acts, "默认移动在、重做已删"
        assert len(items) == len(widths) == 11
        total = sum(widths) + gap * (len(items) - 1)
        assert total <= w - 2 * R.TOOLBAR_MARGIN, (w, total)
        assert total <= R.TOOLBAR_MAX_W, "大屏不应把按钮无限拉宽"
        assert min(widths) >= 20 and gap >= 4 and 10 <= font <= 16, \
            (w, min(widths), gap, font)
        # 图标按钮：等边方形，且明显比旧的 24~28px 文字按钮大
        assert len(set(widths)) == 1 and widths[0] == bh, "图标按钮应是等边方形"
        assert widths[0] >= 40 and bh >= 40, "图标按钮整体不该太小"
        assert total >= prev_total - 1, f"屏越宽工具条不该越窄：{w}"
        prev_total = total

    try:
        root = tk.Tk()
    except Exception:
        return                                   # 无显示环境跳过真实窗口部分
    try:
        root.withdraw()
        for w, h in ((640, 480), (1280, 800)):
            sel = R(root, Image.new("RGB", (w, h), (255, 255, 255)),
                    (0, 0, w, h), on_done=lambda a, p, o=None: None)
            try:
                assert len(sel._buttons) == 11
                assert len({b[1] for b in sel._buttons}) == 1, f"w={w} 按钮不止一排"
                assert sel.tool.get() == "select", "默认必须是正常鼠标（移动）模式"
                # 护栏：所有画布文字必须用「像素字号」（Tk 负号 size）。
                # 用正点数字号时，系统 200% 缩放会把 9pt 放大成 24px，中文
                # 直接撑破固定像素宽度的按钮、彼此粘连（小屏拥挤的另一半根因）。
                fonts = [sel.canvas.itemcget(it, "font")
                         for it in sel.canvas.find_all()
                         if sel.canvas.type(it) == "text"]
                # 顶部提示条已按用户要求移除，此时画布上可以一个文字都没有；
                # 但只要还有文字（尺寸标签 / 悬停气泡），就必须是像素字号。
                for f in fonts:
                    assert f.rsplit(" ", 1)[-1].startswith("-"), \
                        f"字号必须用像素（负号 size），实际 {f}"
                xs = sorted((b[0], b[2]) for b in sel._buttons)
                for (_a1, a2), (b1, _b2) in zip(xs, xs[1:]):
                    assert b1 - a2 >= 4, f"w={w} 按钮挤在一起"
                assert xs[0][0] >= 0 and xs[-1][1] <= w, f"w={w} 工具条超出屏幕"
            finally:
                sel.destroy()
                root.update()
    finally:
        root.destroy()


def test_snap_toolbar_icons_and_tooltips():
    """回归：按钮上零中文标签、纯 Canvas 矢量图标、悬停给名称/用途气泡。

    用户反馈「文字占用地方、整体太小」，因此按钮改成大号方形 + 白色线框图标；
    去掉标签后必须靠悬停气泡 / 顶部提示条说明每个图标是什么，否则没法用。
    """
    import types
    try:
        import tkinter as tk
        from PIL import Image
        from mwbpy import snap_gui as SG
    except Exception:
        return

    R = SG.RegionSelector
    acts = [it[1] for it in R._toolbar_items(None)]
    assert len(acts) == 11 and len(set(acts)) == 11
    for a in acts:
        assert a in R.TIPS, f"图标 {a} 缺悬停说明"
        name, tip = R.TIPS[a]
        assert name and tip

    try:
        root = tk.Tk()
    except Exception:
        return                                   # 无显示环境跳过真实窗口部分
    try:
        root.withdraw()
        for w, h in ((640, 480), (1280, 800)):
            sel = R(root, Image.new("RGB", (w, h), (255, 255, 255)),
                    (0, 0, w, h), on_done=lambda a, p, o=None: None)
            try:
                bs = sel._buttons
                assert len(bs) == 11
                assert len({b[1] for b in bs}) == 1, f"w={w} 按钮不止一排"
                # 1) 按钮内绝不出现任何文字（中文标签已全部换成图标）
                for it in sel.canvas.find_all():
                    if sel.canvas.type(it) != "text":
                        continue
                    x, y = sel.canvas.coords(it)[:2]
                    assert not any(b[0] <= x <= b[2] and b[1] <= y <= b[3]
                                   for b in bs), "按钮上不该再有文字标签"
                # 2) 每个按钮里确实画了图标图元，且尺寸够大、不超出屏幕
                #    （阈值按 DPI 缩放：100% 屏上按钮本来就应更小）
                min_btn = max(24, int(40 * sel.ui))
                for b in bs:
                    ids = set(sel.canvas.find_enclosed(b[0], b[1], b[2], b[3]))
                    assert ids - {sel._btn_items[b[4]]}, f"{b[4]} 没画图标"
                    assert b[2] - b[0] >= min_btn and b[3] - b[1] >= min_btn, \
                        f"图标按钮太小（ui={sel.ui}）"
                xs = sorted((b[0], b[2]) for b in bs)
                for (_a1, a2), (b1, _b2) in zip(xs, xs[1:]):
                    assert b1 - a2 >= 4, f"w={w} 按钮挤在一起"
                assert xs[0][0] >= 0 and xs[-1][1] <= w
                # 3) 悬停：高亮描边 + 气泡 + 顶部提示条联动
                target = next(b for b in bs if b[4] == "pin_peer")
                sel._on_hover(types.SimpleNamespace(
                    x=(target[0] + target[2]) // 2,
                    y=(target[1] + target[3]) // 2))
                assert sel._hover_act == "pin_peer"
                assert len(sel._tip_items) == 2
                name, tip = R.TIPS["pin_peer"]
                tip_text = sel.canvas.itemcget(sel._tip_items[-1], "text")
                assert name in tip_text and tip in tip_text
                # 3.5) 悬浮提示字号放大且仍按像素给；气泡完整留在画面内
                tip_font = sel.canvas.itemcget(sel._tip_items[-1], "font")
                tip_px = int(tip_font.rsplit(" ", 1)[-1])
                assert tip_px <= -sel.ui_tip_font, f"悬浮提示字号太小：{tip_font}"
                tb = sel.canvas.coords(sel._tip_items[0])
                assert tb[2] - tb[0] >= int(150 * sel.ui) \
                    and tb[3] - tb[1] >= int(30 * sel.ui), \
                    f"悬浮提示气泡太小：{tb}"
                assert 0 <= tb[0] and 0 <= tb[1] and tb[2] <= w and tb[3] <= h, \
                    f"悬浮提示气泡越界：{tb} / {(w, h)}"
                # 图标气泡是唯一提示：屏幕顶部不该再有一条重复的提示条
                assert not hasattr(sel, "_hint_id")
                for it in sel.canvas.find_all():
                    if sel.canvas.type(it) != "rectangle":
                        continue
                    bb = sel.canvas.coords(it)
                    if len(bb) == 4 and bb[0] <= 0 and bb[1] <= 0 \
                            and bb[2] >= w and 30 <= bb[3] <= 45:
                        assert sel.canvas.itemcget(it, "fill") != "#101010", \
                            "顶部提示条应已删除"
                assert sel.canvas.itemcget(
                    sel._btn_items["pin_peer"], "outline") == "#ffffff"
                # 重绘（切工具 / 拖选区）后悬停状态仍要自洽，气泡不能被清掉
                sel._draw()
                assert len(sel._tip_items) == 2 and sel._hover_act == "pin_peer"
                # 4) 移开：气泡消失、描边恢复、提示条回到默认短文案
                sel._on_hover(types.SimpleNamespace(x=2, y=2))
                assert sel._hover_act is None and not sel._tip_items
                assert sel.canvas.itemcget(
                    sel._btn_items["pin_peer"], "outline") == "#888888"
                # 5) 所有画布文字仍必须用像素字号（Tk 点数字号会被 DPI 放大）
                for it in sel.canvas.find_all():
                    if sel.canvas.type(it) == "text":
                        f = sel.canvas.itemcget(it, "font")
                        assert f.rsplit(" ", 1)[-1].startswith("-"), f
            finally:
                sel.destroy()
                root.update()
    finally:
        root.destroy()


def test_pin_origin_esc_and_recapture():
    """回归：钉图钉在选区附近（略微偏移）/ Esc 删除 / 抓屏保留钉图（拼图）。"""
    import io
    try:
        import tkinter as tk
        from PIL import Image
        from mwbpy import snap as SN, snap_gui as SG
    except Exception:
        return

    # 1) on_done 第三个参数 = 选区左上角对应的虚拟屏坐标
    got = []
    try:
        root = tk.Tk()
    except Exception:
        return                                   # 无显示环境跳过
    try:
        root.withdraw()
        rect = (120, 80, 1120, 680)              # 显示器原点在虚拟屏中的偏移
        sel = SG.RegionSelector(
            root, Image.new("RGB", (1000, 600), (255, 255, 255)), rect,
            on_done=lambda a, p, o=None: got.append((a, p, o)))
        sel._sel = [30, 40, 330, 240]
        sel._finish("pin_local")
        assert got and got[0][0] == "pin_local"
        assert got[0][2] == (150, 120), got[0][2]

        # 2) 浮窗：钉在选区「附近」（略微偏移才看得出钉成功）、Esc 绑定、
        #    滚轮缩放不回弹、close 能销毁
        buf = io.BytesIO()
        Image.new("RGB", (200, 120), (240, 240, 240)).save(buf, format="PNG")
        pin = SG.PinWindow(root, buf.getvalue(), pos=(150, 120))
        root.update()
        assert pin._pos == (150, 120), "原始选区坐标要保留"
        ox, oy = pin._pin_offset
        assert 0 < ox <= 40 and 0 < oy <= 40, "偏移要小而可见，不能跑很远"
        assert pin._place == (150 + ox, 120 + oy)
        place = (pin.winfo_x(), pin.winfo_y())
        assert place == (150 + ox, 120 + oy), (place, pin._place)
        assert pin.bind("<Escape>"), "浮窗必须绑定 Esc 关闭"
        pin.scale = 1.5
        pin._render()
        root.update()
        assert (pin.winfo_x(), pin.winfo_y()) == place, \
            "滚轮缩放不该把浮窗拉回最初位置"
        pin.close()
        root.update()
        assert not pin.winfo_exists()

        # 2.5) 自定义偏移（多张级联 / 贴屏幕边缘翻转）也要真正落到窗口位置上
        pin2 = SG.PinWindow(root, buf.getvalue(), pos=(150, 120), offset=(-8, 24))
        root.update()
        assert pin2._place == (142, 144)
        assert (pin2.winfo_x(), pin2.winfo_y()) == (142, 144)
        pin2.close()
        root.update()
    finally:
        root.destroy()

    class FakeWin:
        def __init__(self, x=10, y=10, w=100, h=80):
            self.x, self.y, self.w, self.h = x, y, w, h
            self.withdrawn = self.lifted = self.deiconified = self.closed = False
            self.attrs = None

        def winfo_exists(self): return 1
        def winfo_rootx(self): return self.x
        def winfo_rooty(self): return self.y
        def winfo_width(self): return self.w
        def winfo_height(self): return self.h
        def deiconify(self): self.deiconified = True
        def withdraw(self): self.withdrawn = True
        def lift(self): self.lifted = True
        def attributes(self, *a): self.attrs = a
        def close(self): self.closed = True
        def destroy(self): self.closed = True

    # 3) 抓屏前：只隐藏编辑器；钉屏浮窗必须可见并置顶，才能被截进新图
    sm = object.__new__(SN.SnapManager)
    pin_a, pin_b, ed = FakeWin(10, 10, 100, 80), FakeWin(300, 300, 100, 80), FakeWin()
    sm._pins = {pin_a, pin_b}
    sm._editors = {ed}
    sm._selector = None
    hidden = sm._prepare_capture()
    assert ed in hidden and ed.withdrawn
    for p in (pin_a, pin_b):
        assert not p.withdrawn, "钉屏浮窗必须留在屏幕上，才能被截进新图"
        assert p.lifted and p.deiconified and p.attrs and "-topmost" in p.attrs
    assert pin_a not in hidden and pin_b not in hidden

    # 4) Esc 删除：鼠标所在那张优先；只有一张时无条件删（刚钉完按 Esc）
    old_cursor = SN.W.get_cursor_pos
    try:
        SN.W.get_cursor_pos = lambda: (320, 320)      # 落在 pin_b 上
        sm._close_pin_at_cursor([pin_a, pin_b])
        assert pin_b.closed and not pin_a.closed
        SN.W.get_cursor_pos = lambda: (0, 0)          # 多张且鼠标不在浮窗上 → 不删
        pin_b2 = FakeWin(300, 300, 100, 80)
        sm._close_pin_at_cursor([pin_a, pin_b2])
        assert not pin_a.closed and not pin_b2.closed
        only = FakeWin()
        sm._close_pin_at_cursor([only])
        assert only.closed, "只有一张钉图时按 Esc 应无条件删除"
    finally:
        SN.W.get_cursor_pos = old_cursor


def test_snap_text_entry_and_tooltip_sizes():
    """回归：文字输入框更高更大 / 悬浮提示更大，且都用物理像素字号。

    200% DPI 下 Tk 的「正数点数字号」会被放大一倍，旧版 30px 高输入框配 14pt
    字会被挤成一条线；悬浮提示 13px 字也太小看不清。现在统一负号像素字号，
    并把输入框 / 气泡都夹在冻结画面内。
    """
    import types
    try:
        import tkinter as tk
        from PIL import Image
        from mwbpy import snap_gui as SG
    except Exception:
        return
    try:
        root = tk.Tk()
    except Exception:
        return
    try:
        root.withdraw()
        w, h = 800, 600
        sel = SG.RegionSelector(root, Image.new("RGB", (w, h), "white"),
                                (0, 0, w, h),
                                on_done=lambda a, p, o=None: None)
        try:
            # 1) 内嵌输入框：高度 / 宽度够大，字号按像素（负数）
            sel._add_text(120, 200)
            e = sel._text_entry
            assert isinstance(e, tk.Entry)
            root.update()
            info = e.place_info()
            # 阈值按当前屏幕 DPI 缩放：100% 屏上输入框本来就应更小
            assert int(info["height"]) >= int(SG.RegionSelector.TEXT_ENTRY_H * sel.ui) - 2, info
            assert int(info["width"]) >= int(SG.RegionSelector.TEXT_ENTRY_W * sel.ui) - 2, info
            entry_font = str(e.cget("font"))
            assert int(entry_font.rsplit(" ", 1)[-1]) <= -sel.ui_text_font, \
                f"输入框字号必须按像素给：{entry_font}"
            # 贴着画面右下角点文字：输入框必须被夹回画面内，不能被切掉
            sel._add_text(w - 10, h - 5)
            info = sel._text_entry.place_info()
            assert int(info["x"]) + int(info["width"]) <= w, info
            assert int(info["y"]) + int(info["height"]) <= h, info
            sel._close_text_entry(False)

            # 2) 悬停气泡：字号放大、气泡完整留在画面内
            target = next(b for b in sel._buttons if b[4] == "undo")
            sel._on_hover(types.SimpleNamespace(
                x=(target[0] + target[2]) // 2,
                y=(target[1] + target[3]) // 2))
            assert len(sel._tip_items) == 2
            tf = sel.canvas.itemcget(sel._tip_items[-1], "font")
            assert int(tf.rsplit(" ", 1)[-1]) <= -sel.ui_tip_font, tf
            x1, y1, x2, y2 = sel.canvas.coords(sel._tip_items[0])
            assert (x2 - x1) >= int(150 * sel.ui) \
                and (y2 - y1) >= int(30 * sel.ui), (x1, y1, x2, y2)
            assert 0 <= x1 and 0 <= y1 and x2 <= w and y2 <= h
        finally:
            sel.destroy()
            root.update()
    finally:
        root.destroy()


def test_snap_ui_dpi_scaling():
    """回归：100% 大屏按 DPI 缩小 UI，200% 高分屏保持原设计尺寸。

    程序是 DPI-aware 的，Tk 用物理像素：固定 56px 按钮在 1920×1080 的
    100% 屏上比在 2880×1800 的 200% 屏上大得多。以 192dpi 为 1.0 基准
    线性缩放，100% 屏取下限 0.7。
    """
    try:
        import tkinter as tk
        from PIL import Image
        from mwbpy import snap_gui as SG
        from mwbpy import win32 as W
    except Exception:
        return

    old_dpi = W.get_system_dpi
    try:
        W.get_system_dpi = lambda: 96.0
        assert abs(SG.ui_scale() - 0.7) < 1e-6, SG.ui_scale()
        W.get_system_dpi = lambda: 144.0
        assert abs(SG.ui_scale() - 0.75) < 1e-6, SG.ui_scale()
        W.get_system_dpi = lambda: 192.0
        assert abs(SG.ui_scale() - 1.0) < 1e-6, SG.ui_scale()
        W.get_system_dpi = lambda: 0.0
        assert SG.ui_scale() == 1.0, "取不到 DPI 时要安全回退到 1.0"
    finally:
        W.get_system_dpi = old_dpi

    try:
        root = tk.Tk()
    except Exception:
        return
    try:
        root.withdraw()
        old_scale = SG.ui_scale
        measured = {}
        try:
            for s in (1.0, 0.7):
                SG.ui_scale = lambda v=s: v
                sel = SG.RegionSelector(root, Image.new("RGB", (900, 600), "white"),
                                        (0, 0, 900, 600),
                                        on_done=lambda a, p, o=None: None)
                try:
                    b = sel._buttons[0]
                    measured[s] = (b[2] - b[0], sel.ui_text_h, sel.ui_text_w,
                                   sel.ui_tip_font, sel.ui_text_font)
                    # 预览的文字标注也必须是负号像素字号，不能比成品大好几倍
                    before = set(sel.canvas.find_all())
                    SG.draw_canvas_shape(sel.canvas, {
                        "type": "text", "x": 10, "y": 10, "text": "测试",
                        "size": 18, "color": "#ff3b30"})
                    new = set(sel.canvas.find_all()) - before
                    assert new, "文字标注预览没画出来"
                    f = sel.canvas.itemcget(list(new)[-1], "font")
                    assert f.rsplit(" ", 1)[-1].startswith("-"), f
                finally:
                    sel.destroy()
                    root.update()
        finally:
            SG.ui_scale = old_scale
        hi, lo = measured[1.0], measured[0.7]
        assert hi[0] == 56 and lo[0] <= 40, (hi, lo)
        assert all(l < h for l, h in zip(lo, hi)), \
            f"100% 屏所有 UI 元素都应更小：{hi} / {lo}"
        assert lo[1] >= 24 and lo[3] >= 11, "缩小后仍要看得清、点得到"
    finally:
        root.destroy()


def test_pin_offset_cascade_and_edges():
    """回归：钉屏偏移小而可见 / 多张小幅级联有上限 / 贴虚拟屏边缘自动翻向。"""
    import io
    try:
        from PIL import Image
        from mwbpy import snap as SN, snap_gui as SG
    except Exception:
        return

    buf = io.BytesIO()
    Image.new("RGB", (200, 120), (255, 255, 255)).save(buf, format="PNG")
    data = buf.getvalue()
    sm = object.__new__(SN.SnapManager)
    old_vs = SN.W.virtual_screen
    try:
        SN.W.virtual_screen = lambda: (0, 0, 1920, 1080)
        sm._pins = set()
        base = sm._pin_offset_for((300, 200), data)
        assert base == tuple(SG.PinWindow.PIN_OFFSET), base
        assert 0 < base[0] <= 40 and 0 < base[1] <= 40
        # 没传 origin 也不能崩，仍给出同样的基础偏移
        assert sm._pin_offset_for(None, data) == base
        # 已经钉了 3 张：新的一张再错开一点，别完全盖住上一张
        sm._pins = {object() for _ in range(3)}
        more = sm._pin_offset_for((300, 200), data)
        assert more[0] > base[0] and more[1] > base[1], more
        # 级联封顶：钉再多张也只是「稍微」偏一点
        sm._pins = {object() for _ in range(50)}
        capped = sm._pin_offset_for((300, 200), data)
        assert capped[0] <= base[0] + 4 * SG.PinWindow.PIN_CASCADE
        # 选区贴虚拟屏右下角：偏移翻向左 / 上，整张钉图仍在屏幕内
        sm._pins = set()
        edge = sm._pin_offset_for((1720, 960), data)   # 1920-200, 1080-120
        assert edge[0] < 0 and edge[1] < 0, edge
        assert 1720 + edge[0] + 200 <= 1920
        assert 960 + edge[1] + 120 <= 1080
    finally:
        SN.W.virtual_screen = old_vs


def test_hooks_session_window_crash_guard():
    """回归：钩子消息泵的窗口过程 thunk 常驻，teardown 不再碰原生窗口。

    fault.log 里两次「Windows fatal exception: access violation」都落在钩子线程
    _install_and_pump 的消息泵；根因是窗口类只在首次 RegisterClassExW 记一次
    WNDPROC 地址，而 thunk 挂在 HookManager 实例上，实例被回收后窗口类指向野指针。
    """
    import inspect
    import types
    try:
        from mwbpy import hooks as HK
        from mwbpy import win32 as W
    except Exception:
        return

    # 1) thunk 必须是模块级全局，与任何实例生命周期解耦
    assert HK._SESSION_WNDPROC is not None
    h1, h2 = HK.HookManager(object()), HK.HookManager(object())
    assert not hasattr(h1, "_wndproc_ref") and not hasattr(h2, "_wndproc_ref"), \
        "WNDPROC thunk 不能再挂在实例上"
    assert HK._NOTIFY_CLASS and isinstance(HK._NOTIFY_CLASS, str)

    # 2) 锁屏/解锁在 Python 泵里分发，不再进原生窗口过程
    pump = inspect.getsource(HK.HookManager._install_and_pump)
    assert "WM_WTSSESSION_CHANGE" in pump and "_on_session_change" in pump, \
        "会话消息必须在 Python 泵里直接处理"
    assert "self._wnd_proc" not in inspect.getsource(HK.HookManager), \
        "实例级窗口过程应已删除"

    class Eng:
        def __init__(self):
            self.locks = self.unlocks = 0

        def on_session_lock(self): self.locks += 1
        def on_session_unlock(self): self.unlocks += 1

    e = Eng()
    h = HK.HookManager(e)
    h._on_session_change(W.WTS_SESSION_LOCK)
    h._on_session_change(W.WTS_SESSION_UNLOCK)
    h._on_session_change(W.WTS_SESSION_LOGON)
    assert e.locks == 1 and e.unlocks == 2, (e.locks, e.unlocks)

    # 3) teardown 只卸低级钩子，绝不注销/销毁/隐藏通知窗口
    src = inspect.getsource(HK.HookManager._teardown_hooks)
    for bad in ("DestroyWindow", "WTSUnRegisterSessionNotification", "ShowWindow"):
        assert bad not in src, f"teardown 不该再碰 {bad}（历史上触发访问违规）"
    touched = []
    old = (W.user32.ShowWindow, W.user32.DestroyWindow,
           W.user32.UnhookWindowsHookEx)
    try:
        W.user32.ShowWindow = lambda *a: touched.append("ShowWindow")
        W.user32.DestroyWindow = lambda *a: touched.append("DestroyWindow")
        W.user32.UnhookWindowsHookEx = lambda *a: 1
        h._h_mouse, h._h_key, h._notify_hwnd = 11, 22, 33
        h._teardown_hooks()
        assert touched == [], f"teardown 碰了窗口：{touched}"
        assert h._h_mouse is None and h._h_key is None and h._notify_hwnd is None
    finally:
        (W.user32.ShowWindow, W.user32.DestroyWindow,
         W.user32.UnhookWindowsHookEx) = old

    # 4) 同线程重装钩子时复用已有通知窗口，不再重复 CreateWindowExW
    if W.wtsapi32 is not None:
        saved = (HK._NOTIFY_HWND, HK._NOTIFY_TID, HK._CLASS_REGISTERED,
                 W.user32.IsWindow, W.user32.CreateWindowExW,
                 W.kernel32.GetCurrentThreadId)
        try:
            HK._NOTIFY_HWND, HK._NOTIFY_TID, HK._CLASS_REGISTERED = 0x1234, 777, True
            W.kernel32.GetCurrentThreadId = lambda: 777
            W.user32.IsWindow = lambda hwnd: True

            def boom(*a, **kw):
                raise AssertionError("复用时不应再新建窗口")

            W.user32.CreateWindowExW = boom
            h3 = HK.HookManager(object())
            h3._setup_session_notify(0)
            assert h3._notify_hwnd == 0x1234, "同线程应复用已有通知窗口"
        finally:
            (HK._NOTIFY_HWND, HK._NOTIFY_TID, HK._CLASS_REGISTERED,
             W.user32.IsWindow, W.user32.CreateWindowExW,
             W.kernel32.GetCurrentThreadId) = saved


def test_snap_f1_follows_cursor_across_machines():
    """回归：F1 只按「鼠标在哪台屏幕」决定由谁截图，不再一刀切跳过控制/被控。

    local / remote_in（本机被控，但鼠标仍在本机屏幕）→ 本机抓鼠标所在显示器；
    remote_out（鼠标已经切到对端屏幕）→ 本台不弹窗，交给对端截它自己的屏；
    capture_now() 手动入口是明确的本机操作，任何模式下都照截本机。
    """
    import os
    from PIL import Image
    from mwbpy import snap as SN

    # 源码级护栏：不许再把「控制/被控中，已跳过截图」这类一刀切逻辑加回来
    here = os.path.dirname(os.path.abspath(__file__))
    src = open(os.path.join(here, "mwbpy", "snap.py"), encoding="utf-8").read()
    assert "已跳过截图" not in src, "又出现了一刀切跳过截图"
    assert 'mode != "local"' not in src, "又出现了 mode != local 的一刀切判断"
    gui_src = open(os.path.join(here, "mwbpy", "gui.py"), encoding="utf-8").read()
    assert "F1 截鼠标所在屏幕" in gui_src, "设置页缺少最简 F1 说明"

    orig_grab = SN.capture_cursor_monitor_ex
    try:
        SN.capture_cursor_monitor_ex = lambda: (
            Image.new("RGB", (8, 8), (10, 20, 30)), (0, 0, 8, 8))
        cases = (
            ("local", "hotkey", True),
            ("remote_in", "hotkey", True),
            ("remote_out", "hotkey", False),
            ("remote_out", "manual", True),
            ("local", "manual", True),
            ("", "hotkey", True),                 # get_mode 返回空值也要当 local
        )
        for mode, source, expect_grab in cases:
            mgr = object.__new__(SN.SnapManager)
            mgr._capturing = False
            mgr._selector = None
            mgr.get_mode = lambda m=mode: m
            mgr.scfg = SN.SnapConfig(region_select=True)
            mgr.root = None
            statuses, opened = [], []
            mgr.on_status = statuses.append
            mgr._prepare_capture = lambda: []
            mgr._restore_overlays = lambda hidden: None
            mgr._open_selector = lambda img, rect, initial_full=False: \
                opened.append((img.size, rect, initial_full))
            mgr._trigger_capture(source)
            assert bool(opened) == expect_grab, (mode, source, opened, statuses)
            if expect_grab:
                assert opened[0][1] == (0, 0, 8, 8), "必须用抓屏返回的显示器矩形"
                assert opened[0][2] is False, "F1 后一律先框选，不能默认整屏"
            else:
                assert statuses and "对端" in statuses[-1], statuses
                assert all("跳过" not in s for s in statuses), statuses
            assert mgr._capturing is False, "抓屏标志必须复位"
    finally:
        SN.capture_cursor_monitor_ex = orig_grab


def test_snap_workbench_repairs_broken_input():
    """最后一道防线：上层漏判时，工作台入口也要把花屏图修干净再显示 / 导出。"""
    import io
    try:
        import tkinter as tk
        from PIL import Image
        from mwbpy import snap as SN, snap_gui as SG
    except ImportError:
        return
    try:
        root = tk.Tk()
    except Exception:
        return
    try:
        root.withdraw()
        bad = Image.new("RGB", (300, 200), (255, 255, 255))
        px = bad.load()
        for y in range(20, 180):
            for x in range(20, 280):
                px[x, y] = (140, 240, 9) if y % 2 else (9, 240, 140)
        assert SN._is_channel_broken(bad), "样本必须是花屏"
        got = []
        sel = SG.RegionSelector(root, bad, (0, 0, 300, 200),
                                on_done=lambda a, p, o=None: got.append((a, p)))
        assert not SN._is_channel_broken(sel._img), "工作台入口必须修掉花屏"
        sel._sel = [20, 20, 280, 180]
        sel._finish("copy")
        out = Image.open(io.BytesIO(got[0][1])).convert("RGB")
        assert out.size == (260, 160), out.size
        assert not SN._is_channel_broken(out), "成品 PNG 绝不能花屏"
    finally:
        try:
            root.destroy()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
