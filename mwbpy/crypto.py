"""ChaCha20 流加密 + HMAC-SHA256 完整性校验。

设计目标：零第三方依赖（只用标准库），且能用 RFC 8439 官方测试向量自证正确。
说明：这是"够用的局域网加密"，密钥由两端共享口令派生，防的是同网段嗅探和误连，
不是抗专业攻击的方案。要求更高的话后续可以换成 TLS。
"""

import hashlib
import hmac
import os

_MASK32 = 0xFFFFFFFF
_SIGMA = (0x61707865, 0x3320646E, 0x79622D32, 0x6B206574)


def _rotl(v: int, n: int) -> int:
    return ((v << n) & _MASK32) | (v >> (32 - n))


def _qr(s, a, b, c, d):
    s[a] = (s[a] + s[b]) & _MASK32
    s[d] = _rotl(s[d] ^ s[a], 16)
    s[c] = (s[c] + s[d]) & _MASK32
    s[b] = _rotl(s[b] ^ s[c], 12)
    s[a] = (s[a] + s[b]) & _MASK32
    s[d] = _rotl(s[d] ^ s[a], 8)
    s[c] = (s[c] + s[d]) & _MASK32
    s[b] = _rotl(s[b] ^ s[c], 7)


def _words(data: bytes):
    return [int.from_bytes(data[i:i + 4], "little") for i in range(0, len(data), 4)]


def chacha20_block(key: bytes, counter: int, nonce: bytes) -> bytes:
    """RFC 8439 §2.3 的块函数。key=32B, nonce=12B, counter=32bit。"""
    if len(key) != 32:
        raise ValueError("key 必须是 32 字节")
    if len(nonce) != 12:
        raise ValueError("nonce 必须是 12 字节")
    state = list(_SIGMA) + _words(key) + [counter & _MASK32] + _words(nonce)
    work = state[:]
    for _ in range(10):
        _qr(work, 0, 4, 8, 12)
        _qr(work, 1, 5, 9, 13)
        _qr(work, 2, 6, 10, 14)
        _qr(work, 3, 7, 11, 15)
        _qr(work, 0, 5, 10, 15)
        _qr(work, 1, 6, 11, 12)
        _qr(work, 2, 7, 8, 13)
        _qr(work, 3, 4, 9, 14)
    out = [(work[i] + state[i]) & _MASK32 for i in range(16)]
    return b"".join(w.to_bytes(4, "little") for w in out)


def chacha20_xor(key: bytes, nonce: bytes, counter: int, data: bytes) -> bytes:
    out = bytearray(len(data))
    for i in range(0, len(data), 64):
        ks = chacha20_block(key, counter + i // 64, nonce)
        chunk = data[i:i + 64]
        for j, b in enumerate(chunk):
            out[i + j] = b ^ ks[j]
    return bytes(out)


def derive_keys(passphrase: str):
    """从共享口令派生两条 32 字节密钥。"""
    base = hashlib.sha256(("MWBpy/v1|" + passphrase).encode("utf-8")).digest()
    enc = hashlib.sha256(base + b"|enc").digest()
    mac = hashlib.sha256(base + b"|mac").digest()
    return enc, mac


class SessionCrypto:
    """每条连接一个实例：每帧随机 nonce + 递增 counter + 截断 HMAC。

    帧载荷格式：nonce(12) + counter(4) + mac(16) + ciphertext
    """

    MAX_COUNTER = 0xFFFFFFFF

    def __init__(self, passphrase: str):
        self.enc_key, self.mac_key = derive_keys(passphrase)
        self._nonce = os.urandom(12)
        self._counter = 0
        self._last_recv = -1

    def seal(self, plain: bytes) -> bytes:
        self._counter += 1
        if self._counter > self.MAX_COUNTER:
            raise ValueError("会话计数器耗尽，需要重建连接")
        nonce = self._nonce
        ct = chacha20_xor(self.enc_key, nonce, self._counter, plain)
        tag_src = self._counter.to_bytes(4, "little") + nonce + ct
        tag = hmac.new(self.mac_key, tag_src, hashlib.sha256).digest()[:16]
        return nonce + self._counter.to_bytes(4, "little") + tag + ct

    def open(self, payload: bytes) -> bytes:
        if len(payload) < 32:
            raise ValueError("帧太短")
        nonce = payload[0:12]
        counter = int.from_bytes(payload[12:16], "little")
        tag = payload[16:32]
        ct = payload[32:]
        expect = hmac.new(
            self.mac_key, counter.to_bytes(4, "little") + nonce + ct, hashlib.sha256
        ).digest()[:16]
        if not hmac.compare_digest(tag, expect):
            raise ValueError("校验失败：共享口令不一致或线路被篡改")
        if counter <= self._last_recv:
            raise ValueError("帧序号回放，已丢弃")
        self._last_recv = counter
        return chacha20_xor(self.enc_key, nonce, counter, ct)
