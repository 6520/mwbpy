"""消息类型与打包规则。

线上每一帧 = 4 字节长度头（大端）+ 加密载荷；载荷解密后 = 1 字节类型 + 结构化字段。
鼠标位移这种高频消息用 struct 打包，不走 JSON。
"""

import json
import struct

# 类型定义
HELLO = 1
HELLO_ACK = 2
PING = 3
PONG = 4
MOVE = 5          # 相对位移
BUTTON = 6        # 按键
WHEEL = 7         # 滚轮
KEY = 8           # 键盘
CROSS = 9         # 请求接管对端
RETURN = 10       # 请求交还控制权
BYE = 11
INFO = 12         # 状态/诊断信息
RESUME = 13       # 请求对端重新接管本机（本机抢回控制权并空闲后自动交还）
SIDE = 14         # 运行中排列变更：对端按镜像更新自己的槽位

SIDE_LEFT, SIDE_RIGHT, SIDE_TOP, SIDE_BOTTOM = 0, 1, 2, 3
SIDE_NAMES = {SIDE_LEFT: "left", SIDE_RIGHT: "right", SIDE_TOP: "top", SIDE_BOTTOM: "bottom"}
SIDE_BY_NAME = {v: k for k, v in SIDE_NAMES.items()}

TYPE_NAMES = {
    HELLO: "HELLO", HELLO_ACK: "HELLO_ACK", PING: "PING", PONG: "PONG",
    MOVE: "MOVE", BUTTON: "BUTTON", WHEEL: "WHEEL", KEY: "KEY",
    CROSS: "CROSS", RETURN: "RETURN", BYE: "BYE", INFO: "INFO", RESUME: "RESUME",
    SIDE: "SIDE",
}

# 键盘标志位
KEY_UP = 0x01
KEY_EXTENDED = 0x02


def encode_hello(name: str, version: str, side: str, screen=None) -> bytes:
    # screen={"w":..,"h":..}：握手时交换各自物理分辨率，供对端按
    # "本机宽/对端宽"缩放位移，消除两台电脑 DPI/分辨率差异导致的
    # 鼠标速度不一致。旧版对端没有该字段时按 1:1 处理。
    body = json.dumps(
        {"name": name, "version": version, "side": side,
         "screen": screen or {"w": 0, "h": 0}}, ensure_ascii=False
    ).encode("utf-8")
    return bytes([HELLO]) + body


def encode_info(text: str) -> bytes:
    return bytes([INFO]) + json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")


def encode_hello_ack(name: str, version: str, screen=None, side: str = None) -> bytes:
    # side：本机排列（对端视角的 peer_side），供对端做排列镜像同步。
    # 旧版对端没有该字段时按 None 处理（不做同步）。
    body = json.dumps(
        {"name": name, "version": version,
         "screen": screen or {"w": 0, "h": 0},
         "side": side}, ensure_ascii=False
    ).encode("utf-8")
    return bytes([HELLO_ACK]) + body


def encode_move(dx: int, dy: int, src_dpi: int = 0) -> bytes:
    """相对位移消息。

    src_dpi：发送端「光标当前所在显示器」的 DPI（严谨版按屏取 DPI 用）。
    接收端据此算 scale = 源屏DPI ÷ 落点屏DPI，跨扩展屏/投影仪也精确。
    旧端不携带（src_dpi=0），接收端收到 0 即退回主屏/宽度比旧逻辑，向后兼容。
    """
    return bytes([MOVE]) + struct.pack("<hhH", _clamp16(dx), _clamp16(dy), int(src_dpi) & 0xFFFF)


def encode_button(idx: int, down: bool) -> bytes:
    return bytes([BUTTON]) + struct.pack("<BB", idx & 0xFF, 1 if down else 0)


def encode_wheel(delta: int) -> bytes:
    return bytes([WHEEL]) + struct.pack("<i", delta)


def encode_key(vk: int, scan: int, is_up: bool, extended: bool) -> bytes:
    flags = (KEY_UP if is_up else 0) | (KEY_EXTENDED if extended else 0)
    return bytes([KEY]) + struct.pack("<BBH", vk & 0xFF, flags, scan & 0xFFFF)


def encode_cross(side: str, y_norm: float) -> bytes:
    return bytes([CROSS]) + struct.pack("<Bf", SIDE_BY_NAME.get(side, SIDE_RIGHT), y_norm)


def encode_return(side: str) -> bytes:
    return bytes([RETURN]) + struct.pack("<B", SIDE_BY_NAME.get(side, SIDE_LEFT))


def encode_resume(side: str, y_norm: float) -> bytes:
    """请求对端重新接管：side=请求方屏幕被进入的边，y_norm=沿边相对位置。"""
    return bytes([RESUME]) + struct.pack("<Bf", SIDE_BY_NAME.get(side, SIDE_LEFT), y_norm)


def encode_side(side: str) -> bytes:
    """运行中排列变更：携带"对方在本机哪一侧"（对端收到后按镜像更新自己）。"""
    return bytes([SIDE]) + struct.pack("<B", SIDE_BY_NAME.get(side, SIDE_RIGHT))


def encode_simple(t: int) -> bytes:
    return bytes([t])


def _clamp16(v: int) -> int:
    return max(-32768, min(32767, int(v)))


def decode(msg: bytes):
    """返回 (type, dict)。"""
    if not msg:
        raise ValueError("空消息")
    t = msg[0]
    body = msg[1:]
    if t == HELLO or t == HELLO_ACK or t == INFO:
        return t, json.loads(body or b"{}")
    if t == MOVE:
        if len(body) >= 6:
            dx, dy, src_dpi = struct.unpack("<hhH", body[:6])
        else:
            dx, dy = struct.unpack("<hh", body[:4])
            src_dpi = 0
        return t, {"dx": dx, "dy": dy, "src_dpi": src_dpi}
    if t == BUTTON:
        idx, down = struct.unpack("<BB", body)
        return t, {"idx": idx, "down": bool(down)}
    if t == WHEEL:
        (delta,) = struct.unpack("<i", body)
        return t, {"delta": delta}
    if t == KEY:
        vk, flags, scan = struct.unpack("<BBH", body)
        return t, {"vk": vk, "up": bool(flags & KEY_UP), "extended": bool(flags & KEY_EXTENDED), "scan": scan}
    if t == CROSS:
        side, y_norm = struct.unpack("<Bf", body)
        return t, {"side": SIDE_NAMES.get(side, "right"), "y_norm": y_norm}
    if t == RETURN:
        (side,) = struct.unpack("<B", body)
        return t, {"side": SIDE_NAMES.get(side, "left")}
    if t == RESUME:
        side, y_norm = struct.unpack("<Bf", body)
        return t, {"side": SIDE_NAMES.get(side, "left"), "y_norm": y_norm}
    if t == SIDE:
        (side,) = struct.unpack("<B", body)
        return t, {"side": SIDE_NAMES.get(side, "right")}
    return t, {}
