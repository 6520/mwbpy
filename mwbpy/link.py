"""TCP 链路：握手、心跳、以及"永远会重连"的守护循环。

这是相对原版 MWB 的核心改进点：断线后按 1/2/4/8/15/30 秒退避**无限重试**，
每次状态变化都写日志，不会像 MWB 那样静默放弃。
"""

import queue
import socket
import threading
import time

from . import crypto
from . import protocol as P
from . import win32 as W
from .logbook import get_logger

log = get_logger()

BACKOFF = [1, 2, 4, 8, 15, 30]
MAX_FRAME = 1 << 20


class Link:
    def __init__(self, cfg, on_message, on_state, on_peer_side=None):
        self.cfg = cfg
        self.on_message = on_message
        self.on_state = on_state
        self.on_peer_side = on_peer_side  # 握手后回调：对端报来的排列（链路线程）
        # 两条队列：位移走慢车道（允许丢旧帧），心跳/按键/点击走快车道。
        # 原来只有一条 4096 的队列，鼠标刷屏时排满就相当于 8 秒延迟，
        # 按键排在几千个位移后面出不去 —— 现场日志里"keys_out=12、keys_in=0"就是这么来的。
        self._tx = queue.Queue(maxsize=256)
        self._prio = queue.Queue(maxsize=4096)
        self._stop = threading.Event()
        self._sock = None
        self._crypto = None
        self._connected = False
        self._last_rx = 0.0
        self._thread = None
        self._active_sock = None
        self._peer_name = "对方"
        self._peer_addr = ""
        self._peer_screen = None  # 握手时对端报来的物理分辨率 {"w":..,"h":..}
        self._peer_side = None    # 握手时对端报来的排列（对端视角的 peer_side）
        self.stats = {
            "frames_in": 0,
            "frames_out": 0,
            "attempts": 0,
            "backoff_events": 0,
            "dropped": 0,
            "connected_since": None,
        }

    # ---- 对外接口 ----

    @property
    def connected(self) -> bool:
        return self._connected

    def start(self):
        self._thread = threading.Thread(target=self._supervisor, name="mwb-link", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._close_socket()

    def send(self, msg: bytes, priority: bool = False) -> bool:
        """非阻塞。priority=True 走快车道（按键、点击、跨屏指令、心跳），永不被位移淹没。

        慢车道满时丢最旧的位移帧：位移是连续量，丢一帧用户察觉不到；
        而按键丢一次就是漏一个字。
        """
        q = self._prio if priority else self._tx
        try:
            q.put_nowait(msg)
            return True
        except queue.Full:
            try:
                q.get_nowait()
                q.put_nowait(msg)
            except queue.Empty:
                pass
            self.stats["dropped"] += 1
            return False

    def send_prio(self, msg: bytes) -> bool:
        return self.send(msg, priority=True)

    def send_side(self, side: str) -> bool:
        """运行中排列变更：把"对方在本机哪一侧"实时发给对端（对端按镜像更新）。"""
        try:
            return self.send(P.encode_side(side))
        except Exception:
            return False

    # ---- 守护循环 ----

    def _supervisor(self):
        attempt = 0
        while not self._stop.is_set():
            reason = ""
            try:
                self.stats["attempts"] += 1
                sock = self._open()
                self._handshake(sock)
                attempt = 0
                self._session(sock)
                reason = "对端正常关闭"
            except Exception as exc:
                reason = str(exc) or exc.__class__.__name__
            finally:
                self._close_socket()
            if self._stop.is_set():
                break

            if self.cfg.role == "listen":
                delay = 0.5
                self._state("waiting", f"{reason}；已在端口 {self.cfg.listen_port} 等待对方重新连入")
            else:
                attempt += 1
                self.stats["backoff_events"] += 1
                delay = BACKOFF[min(attempt - 1, len(BACKOFF) - 1)]
                self._state(
                    "reconnecting",
                    f"{reason}；{delay} 秒后第 {attempt} 次重连 {self.cfg.peer_host}:{self.cfg.peer_port}",
                )
            self._stop.wait(delay)

    def _open(self):
        if self._stop.is_set():
            raise ConnectionError("已停止")
        if self.cfg.role == "connect":
            s = socket.create_connection((self.cfg.peer_host, self.cfg.peer_port), timeout=5.0)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._active_sock = s
            return s
        # listen
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind(("0.0.0.0", self.cfg.listen_port))
            srv.listen(1)
            srv.settimeout(0.5)
            self._state("waiting", f"监听 0.0.0.0:{self.cfg.listen_port}，等待对方连入")
            while not self._stop.is_set():
                try:
                    conn, addr = srv.accept()
                except TimeoutError:
                    continue
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._peer_addr = f"{addr[0]}:{addr[1]}"
                self._active_sock = conn
                return conn
            raise ConnectionError("已停止")
        finally:
            srv.close()

    def _handshake(self, sock):
        self._crypto = crypto.SessionCrypto(self.cfg.shared_key)
        sock.settimeout(6.0)
        # 把本机物理分辨率 / DPI / 鼠标速度档随 HELLO 带给对端：
        # - w/h：旧版对端也能用「物理宽比」缩放，向后兼容；
        # - dpi：新对端按「DPI 比」缩放（方向：本机DPI/对端DPI），跨不同缩放屏时
        #   让对端光标在本机的物理速度与其在自己机器上一致；
        # - mspeed：本机「鼠标速度」档位（SPI_GETMOUSESPEED），两台档位不同时再修正。
        try:
            _l, _t, _w, _h = W.virtual_screen()
        except Exception:
            _w = _h = 0
        _scr = {"w": _w, "h": _h} if (_w > 0 and _h > 0) else None
        if _scr:
            try:
                _scr["dpi"] = int(W.get_system_dpi() or 0)
            except Exception:
                _scr["dpi"] = 0
            try:
                _scr["mspeed"] = int(W.get_mouse_speed() or 10)
            except Exception:
                _scr["mspeed"] = 10
        if self.cfg.role == "connect":
            self._write(sock, P.encode_hello(self.cfg.name, "1.0", self.cfg.peer_side, _scr))
            t, payload = self._read(sock)
            if t != P.HELLO_ACK:
                raise ConnectionError(f"握手失败：期望 HELLO_ACK，收到 {P.TYPE_NAMES.get(t, t)}")
            peer = payload.get("name", "?")
            self._peer_name = peer
        else:
            t, payload = self._read(sock)
            if t != P.HELLO:
                raise ConnectionError(f"握手失败：期望 HELLO，收到 {P.TYPE_NAMES.get(t, t)}")
            self._peer_name = payload.get("name", "?")
            # 先按对端 HELLO 对齐本机排列，再带"改后"的值回 ACK：
            # 若 ACK 带改前值，connect 方会被旧值带偏，导致两端同侧（不镜像）。
            self._peer_side = payload.get("side") or None
            self._notify_peer_side()
            self._write(sock, P.encode_hello_ack(self.cfg.name, "1.0", _scr, self.cfg.peer_side))
        ps = payload.get("screen") or {}
        self._peer_screen = ps if (ps.get("w") and ps.get("h")) else None
        self._peer_side = payload.get("side") or None  # connect 分支=ACK 的 side；listen 幂等
        self._last_rx = time.time()
        self._connected = True
        self.stats["connected_since"] = time.time()
        # 会话期收包超时压到 10ms：发送和接收共用这一个循环，
        # 超时太长（0.2s）时，对端发来的位移帧要在发送队列里等完整个
        # recv 阻塞周期才被 drain 出去——每帧最多白等 200ms，光标
        # "慢半拍、一顿一顿"。10ms 超时下每帧最多等 ~10ms。
        sock.settimeout(0.01)
        self._notify_peer_side()
        self._state("connected", f"已与 {self._peer_name} 建立加密连接")

    def _session(self, sock):
        buf = bytearray()
        last_ping = 0.0
        while not self._stop.is_set():
            # 1) 快车道：心跳 / 按键 / 点击 / 跨屏指令，先发完
            for _ in range(64):
                try:
                    msg = self._prio.get_nowait()
                except queue.Empty:
                    break
                self._write(sock, msg)

            # 2) 慢车道：位移每次最多发 32 帧就回去收数据，
            #    否则鼠标刷屏时发送循环会把接收和心跳饿死（现象就是"用着用着就断"）。
            for _ in range(32):
                try:
                    msg = self._tx.get_nowait()
                except queue.Empty:
                    break
                self._write(sock, msg)

            # 3) 收数据
            try:
                chunk = sock.recv(65536)
                if not chunk:
                    raise ConnectionError("对端关闭了 socket")
                buf += chunk
                while len(buf) >= 4:
                    ln = int.from_bytes(buf[:4], "big")
                    if ln <= 0 or ln > MAX_FRAME:
                        raise ConnectionError(f"帧长度异常：{ln}")
                    if len(buf) < 4 + ln:
                        break
                    payload = bytes(buf[4:4 + ln])
                    del buf[:4 + ln]
                    plain = self._crypto.open(payload)
                    self._last_rx = time.time()
                    self.stats["frames_in"] += 1
                    self._dispatch(plain)
            except TimeoutError:
                pass

            # 4) 心跳与判死
            now = time.time()
            if now - last_ping >= self.cfg.heartbeat:
                last_ping = now
                try:
                    self._write(sock, P.encode_simple(P.PING))
                except OSError as exc:
                    raise ConnectionError(f"心跳发送失败：{exc}")
            if now - self._last_rx > self.cfg.dead_after:
                raise ConnectionError(f"心跳超时：{self.cfg.dead_after:.0f} 秒没有收到对端任何数据")

    def _dispatch(self, plain: bytes):
        t, payload = P.decode(plain)
        if t == P.PING:
            self.send(P.encode_simple(P.PONG), priority=True)
            return
        if t == P.PONG:
            return
        if t == P.SIDE:
            # 运行中排列变更：对端改排列，按镜像同步本机（复用握手对齐逻辑）
            side = payload.get("side")
            if side and self.on_peer_side:
                try:
                    self.on_peer_side(side)
                except Exception as exc:
                    log.warning("处理对端排列变更出错：%r", exc)
            return
        try:
            self.on_message(t, payload)
        except Exception as exc:
            log.warning("处理消息 %s 出错：%r", P.TYPE_NAMES.get(t, t), exc)

    # ---- 底层读写 ----

    def _write(self, sock, msg: bytes):
        payload = self._crypto.seal(msg)
        sock.sendall(len(payload).to_bytes(4, "big") + payload)
        self.stats["frames_out"] += 1

    def _read(self, sock):
        head = self._recv_exact(sock, 4)
        ln = int.from_bytes(head, "big")
        if ln <= 0 or ln > MAX_FRAME:
            raise ConnectionError(f"帧长度异常：{ln}")
        payload = self._recv_exact(sock, ln)
        return P.decode(self._crypto.open(payload))

    @staticmethod
    def _recv_exact(sock, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("连接在握手阶段被关闭")
            buf += chunk
        return bytes(buf)

    @property
    def peer_screen(self):
        """对端报来的物理分辨率；未握手或旧版对端时为 None。"""
        return self._peer_screen

    @property
    def peer_side(self):
        """对端报来的排列（对端视角的 peer_side）；未握手或旧版对端时为 None。"""
        return self._peer_side

    def _notify_peer_side(self):
        """握手完成后把对端排列交给引擎做镜像同步（旧版对端没有 side 字段则跳过）。"""
        if self.on_peer_side and self._peer_side:
            try:
                self.on_peer_side(self._peer_side)
            except Exception as exc:
                log.warning("排列同步回调出错：%r", exc)

    def _close_socket(self):
        self._connected = False
        self._peer_screen = None
        self._peer_side = None
        s = self._sock
        if s is None:
            s = getattr(self, "_active_sock", None)
        if s is not None:
            try:
                s.close()
            except OSError:
                pass
        self._active_sock = None
        self._sock = None

    def _state(self, state, detail):
        if state != "connected":
            self.stats["connected_since"] = None
        try:
            self.on_state(state, detail)
        except Exception as exc:
            log.warning("状态回调出错：%r", exc)
