"""离线自检：不接管真实输入，只验证算法、协议、状态机与重连守护。

运行：python selftest.py
"""

import os
import socket
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mwbpy import crypto, protocol as P  # noqa: E402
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

    # 在遥控状态下继续移动，位移应变成 MOVE 帧
    n_before = len(link.sent)
    eng.on_mouse_move(right_edge + 5, y + 3)
    eng._flush_pending()  # 位移是合批发送的，测试里手动刷一次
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
        assert got[0][1] == {"dx": 7, "dy": -9}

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

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n=== 结果：{passed}/{len(RESULTS)} 通过 ===")
    for name, ok, err in RESULTS:
        if not ok:
            print(f"  未通过：{name} -> {err}")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
