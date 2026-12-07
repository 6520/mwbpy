# -*- coding: utf-8 -*-
"""传送热键：连击 / 组合键的纯观察式检测 + 剪贴板一次性传送。

设计约束（和定稿一致，也是最容易被写错的地方）：

1. **绝不吞键**。低级钩子回调里只把按键事件丢进队列就返回，按键照常放行或
   被 engine 转发到对端；连击判定在独立工作线程里做，因此不需要"扣住按键
   等确认再补发"，键鼠主链路一行不改。
2. **注入的键不参与计数**。hooks._on_key 里已有 LLKHF_INJECTED / is_injecting()
   放行闸，注入事件根本到不了这里，所以对端不会跟着触发一次。
3. **不监听剪贴板**。只有命中热键时才读一次；Ctrl+C / Ctrl+V 的行为完全不变，
   不写回、不自动同步、无回环。
4. 命中后必须"等窗口走完"才触发，否则 3 击会被误判成两次 2 击。代价是
   比组合键慢半拍（默认 400 ms），这是连击方案固有的取舍。

默认双击左 Ctrl；Ctrl 单独连按几乎无副作用（Alt 会激活菜单、Shift 有系统
粘滞键、Win 会开开始菜单，都不适合）。PowerToys「查找我的鼠标」也用双击
左 Ctrl，设置页可一键换成右 Ctrl 三击。
"""

import json
import os
import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from .logbook import get_logger

VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_MENU = 0x12
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_SHIFT = 0x10
CTRL_SCAN = 0x1D

DEFAULT_COMBO_VK = 0x7B          # F12
COOLDOWN = 1.5                   # 触发后的冷却，避免连按 4 下触发两次
MAX_QUEUE = 256


@dataclass
class HotkeyConfig:
    enabled: bool = True
    mode: str = "tap"            # tap | combo | off
    taps: int = 2                # 2~4 击
    window_ms: int = 400         # 250~600
    ctrl_side: str = "any"       # left | right | any；默认左右都认，避免用户按右 Ctrl 或
                                 # 钩子把左 Ctrl 报成扩展键时"怎么按都没反应"
    combo_vk: int = DEFAULT_COMBO_VK

    @classmethod
    def from_dict(cls, data) -> "HotkeyConfig":
        d = data if isinstance(data, dict) else {}

        def _i(key, default, lo, hi):
            try:
                return min(max(int(d.get(key, default)), lo), hi)
            except (TypeError, ValueError):
                return default

        mode = str(d.get("mode", "tap"))
        if mode not in ("tap", "combo", "off"):
            mode = "tap"
        side = str(d.get("ctrl_side", "any"))
        if side not in ("left", "right", "any"):
            side = "left"
        return cls(
            enabled=bool(d.get("enabled", True)),
            mode=mode,
            taps=_i("taps", 2, 2, 4),
            window_ms=_i("window_ms", 400, 250, 600),
            ctrl_side=side,
            combo_vk=_i("combo_vk", DEFAULT_COMBO_VK, 0x08, 0xFE),
        )

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled, "mode": self.mode, "taps": self.taps,
            "window_ms": self.window_ms, "ctrl_side": self.ctrl_side,
            "combo_vk": self.combo_vk,
        }

    def describe(self) -> str:
        if not self.enabled or self.mode == "off":
            return "已关闭"
        if self.mode == "combo":
            return f"Ctrl+Alt+VK{self.combo_vk:02X}（组合键，不吞键）"
        side = {"left": "左", "right": "右", "any": "任意"}[self.ctrl_side]
        return f"{self.taps} 击{side} Ctrl（{self.window_ms} ms 内）"


def _state_path(cfg) -> str:
    return os.path.join(cfg.log_dir, "gui.json")


def load_hotkey_config(cfg) -> HotkeyConfig:
    try:
        with open(_state_path(cfg), "r", encoding="utf-8") as f:
            data = json.load(f)
        return HotkeyConfig.from_dict((data or {}).get("hotkey"))
    except Exception:
        return HotkeyConfig()


def save_hotkey_config(cfg, hcfg: HotkeyConfig) -> None:
    """只改 gui.json 的 hotkey 段，保留 backup / share 等其它本机设置。"""
    try:
        os.makedirs(cfg.log_dir, exist_ok=True)
        try:
            with open(_state_path(cfg), "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        data["hotkey"] = hcfg.to_dict()
        tmp = _state_path(cfg) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=2))
        os.replace(tmp, _state_path(cfg))
    except Exception as exc:
        get_logger().warning("保存传送热键设置失败：%r", exc)


def is_ctrl(vk: int, scan: int, extended: bool) -> bool:
    # 低级钩子里 Ctrl 的 vkCode 只会是这三个。不要用 scanCode 单独兜底：
    # 一旦设备/测试给的 scan 异常，别的键会被误当成 Ctrl 凑成一击。
    return vk in (VK_CONTROL, VK_LCONTROL, VK_RCONTROL)


def ctrl_is_right(vk: int, scan: int, extended: bool) -> bool:
    # 右 Ctrl 通常报 0xA3 + 扩展位；左 Ctrl 通常报 0x11（非扩展）
    return vk == VK_RCONTROL or (vk == VK_CONTROL and extended)


def is_alt(vk: int) -> bool:
    return vk in (VK_MENU, VK_LMENU, VK_RMENU)


class TapDetector:
    """把按键事件流变成一次 on_fire 回调；可在运行时改配置。"""

    def __init__(self, config: HotkeyConfig,
                 on_fire: Callable[[], None],
                 on_test: Optional[Callable[[], None]] = None):
        self.config = config
        self.on_fire = on_fire
        self.on_test = on_test
        self._q: "queue.Queue" = queue.Queue(maxsize=MAX_QUEUE)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._count = 0
        self._last_tap = 0.0
        self._armed_at = 0.0          # 达到击数后，等窗口走完的时间点
        self._held = set()
        self._held_at = {}           # key -> 按下时刻，用于"keyup 丢失"自愈
        self._ctrl_down = False
        self._alt_down = False
        self._last_fire = 0.0
        self._test_until = 0.0
        self._reset_pending = False     # 钩子线程只置位，重置在工作线程做

    # ---- 生命周期 ----

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="share-hotkey", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t, self._thread = self._thread, None
        if t is not None:
            t.join(timeout=1.0)

    def set_config(self, config: HotkeyConfig) -> None:
        with self._lock:
            self.config = config
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._count = 0
            self._armed_at = 0.0
            self._last_tap = 0.0
            self._held.clear()
            self._held_at.clear()
            self._ctrl_down = self._alt_down = False

    def request_reset(self) -> None:
        """钩子线程调用：只置一个标志，绝不拿锁、绝不阻塞低级钩子回调。"""
        self._reset_pending = True

    def begin_test(self, seconds: float = 10.0) -> None:
        """测试接口：命中只反馈、不真的发送（界面已不暴露该按钮）。"""
        self._test_until = time.monotonic() + seconds
        self.reset()

    # ---- 钩子线程只调用这里：O(1)，不阻塞、不打日志 ----

    def observe(self, vk: int, scan: int, is_up: bool, extended: bool,
                ts: Optional[float] = None) -> None:
        try:
            self._q.put_nowait((int(vk), int(scan), bool(is_up), bool(extended),
                                time.monotonic() if ts is None else float(ts)))
        except queue.Full:
            pass

    # ---- 工作线程 ----

    def _run(self) -> None:
        while not self._stop.is_set():
            if self._reset_pending:
                self._reset_pending = False
                self.reset()
            with self._lock:
                armed = self._armed_at
            timeout = 0.2
            if armed:
                timeout = max(0.005, min(timeout, armed - time.monotonic()))
            try:
                ev = self._q.get(timeout=timeout)
            except queue.Empty:
                ev = None
            if ev is not None:
                try:
                    self._on_event(*ev)
                except Exception:
                    pass
            self._check_expiry()

    def _on_event(self, vk, scan, is_up, extended, ts) -> None:
        fire_now = None                       # None=不触发；True=测试；False=真发送
        with self._lock:
            cfg, held = self.config, self._held
            key = (vk, extended)
            if is_up:
                held.discard(key)
                self._held_at.pop(key, None)
                if is_alt(vk):
                    self._alt_down = False
                if is_ctrl(vk, scan, extended):
                    self._ctrl_down = False
                elif self._count or self._armed_at:
                    # 连击期间夹了别的键（哪怕只看到抬起，例如切焦点前按下、
                    # 切回来才松开）就作废，避免把一串组合操作误判成连击。
                    self._count = 0
                    self._armed_at = 0.0
                return
            if key in held:
                # 长按产生的重复 KEYDOWN 不计数。若超过 1 秒还没等到 keyup
                # （切焦点导致 keyup 丢失），把残留状态清掉，避免热键永久失灵；
                # 这一次 keydown 仍然丢弃，所以长按不会累积成连击。
                if ts - self._held_at.get(key, 0) >= 1.0:
                    held.discard(key)
                    self._held_at.pop(key, None)
                return
            held.add(key)
            self._held_at[key] = ts
            if is_alt(vk):
                self._alt_down = True
            if is_ctrl(vk, scan, extended):
                self._ctrl_down = True

            if not cfg.enabled or cfg.mode == "off":
                return
            if cfg.mode == "combo":
                # 纯观察、不吞键：命中即时触发，那一下按键照常给当前程序和对端。
                # 直接看当前按住的键集合，比单个布尔精确：同时按住左右 Ctrl、
                # 松开其中一个时，布尔会被清成 False，实际仍有 Ctrl 按着。
                ctrl_held = any(is_ctrl(v, 0, e) for (v, e) in held)
                alt_held = any(is_alt(v) for (v, e) in held)
                if vk == cfg.combo_vk and ctrl_held and alt_held \
                        and ts - self._last_fire >= COOLDOWN:
                    self._last_fire = ts
                    fire_now = ts < self._test_until
            else:
                # --- 连击模式 ---
                right = ctrl_is_right(vk, scan, extended)
                target = is_ctrl(vk, scan, extended) and (
                    cfg.ctrl_side == "any" or
                    (cfg.ctrl_side == "right" and right) or
                    (cfg.ctrl_side == "left" and not right))
                if not target:
                    # 期间夹了任何其它键（Ctrl+C、按住 Ctrl 多选、Alt+Tab）→ 作废
                    self._count = 0
                    self._armed_at = 0.0
                    return
                window = cfg.window_ms / 1000.0
                if self._armed_at:
                    # 已经够数、正在等窗口走完；额外同键点击不重复触发
                    return
                if ts - self._last_tap > window:
                    self._count = 0
                self._count += 1
                self._last_tap = ts
                if self._count >= cfg.taps:
                    self._armed_at = ts + window
        if fire_now is not None:
            self._dispatch(fire_now)

    def _check_expiry(self) -> None:
        now = time.monotonic()
        with self._lock:
            # 切焦点 / 锁屏 / 远控切换会丢 keyup。残留的「按住」状态既让
            # 连击判定失灵，也会让组合键以为 Ctrl/Alt 还按着而幽灵触发。
            # 5 秒没有任何该键的事件就自愈；长按的自动重复不会在 400ms
            # 窗口内凑够两击，所以不会因此误触发。
            stale = [k for k, t in self._held_at.items() if now - t > 5.0]
            for k in stale:
                self._held.discard(k)
                self._held_at.pop(k, None)
            if not self._held:
                self._ctrl_down = self._alt_down = False
            if not self._armed_at or now < self._armed_at:
                return
            self._armed_at = 0.0
            self._count = 0
            ts = now
            if ts - self._last_fire < COOLDOWN:
                return
            test = ts < self._test_until
            if not test:
                self._last_fire = ts
        self._dispatch(test)

    def _dispatch(self, test: bool) -> None:
        """在锁外调用回调：读剪贴板可能花几十毫秒，不能占着 detector 的锁。"""
        fn = self.on_test if test else self.on_fire
        if fn is None:
            return
        try:
            fn()
        except Exception as exc:
            get_logger().warning("传送热键执行失败：%r", exc)


class ShareTrigger:
    """把「连击命中」接到「读一次剪贴板 → 走 bulk 通道发出去」。

    get_share 是取当前 ShareManager 的函数（不是对象）：文件共享页保存设置时
    会重建通道，用函数才能自动跟随，不用重启热键线程。
    """

    def __init__(self, get_share: Callable[[], object],
                 on_event: Optional[Callable[[str, dict], None]] = None,
                 config: Optional[HotkeyConfig] = None):
        self.get_share = get_share
        self.on_event = on_event
        test_cb = lambda: self._emit("hotkey", {  # noqa: E731
            "ok": True, "message": "识别成功（测试模式，未发送）", "test": True})
        self.detector = TapDetector(config or HotkeyConfig(), self.fire, test_cb)
        self._manual_lock = threading.Lock()

    def start(self) -> None:
        self.detector.start()

    def stop(self) -> None:
        self.detector.stop()

    def set_config(self, config: HotkeyConfig) -> None:
        self.detector.set_config(config)

    def observe(self, vk, scan, is_up, extended, ts=None) -> None:
        """直接传给 hooks.HookManager.key_observer。"""
        self.detector.observe(vk, scan, is_up, extended, ts)

    def reset(self) -> None:
        """跨屏切换时由钩子线程调用：清残留，不阻塞。"""
        self.detector.request_reset()

    def begin_test(self) -> None:
        self.detector.begin_test()

    def _emit(self, kind, data) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(kind, data)
        except Exception:
            pass

    def fire(self) -> None:
        """工作线程里执行：读剪贴板、入队发送。全程不阻塞钩子线程。"""
        from .clip import ClipError, read_clipboard

        # 命中也记一笔：以前只有"已传送 xx"会进日志，没触发、剪贴板为空、
        # 共享没启用这几种情况在日志里完全无痕，用户只能说"双击没反应"。
        get_logger().info("[传送热键] 连击已命中，读取剪贴板…")
        share = self.get_share()
        if share is None:
            msg = "文件共享未启用，无法传送"
            get_logger().warning("[传送热键] %s", msg)
            self._emit("hotkey", {"ok": False, "message": msg})
            return
        try:
            item = read_clipboard()
        except ClipError as exc:
            get_logger().warning("[传送热键] 读取剪贴板失败：%s", exc)
            self._emit("hotkey", {"ok": False, "message": str(exc)})
            return
        try:
            if item.kind == "paths":
                n = share.send_paths(list(item.paths))
                msg = f"已传送 {n} 个文件" if n else "没有可传送的文件"
                ok = n > 0
            else:
                ok = share.send_bytes(item.name, item.data, item.kind)
                msg = (f"已传送 {item.name}（{item.detail}）" if ok and item.detail
                       else f"已传送 {item.name}" if ok else "发送队列已满，请稍后再试")
            get_logger().info("[传送热键] %s", msg)
            self._emit("hotkey", {"ok": ok, "message": msg, "name": item.name})
        except Exception as exc:
            get_logger().warning("[传送热键] 传送失败：%r", exc)
            self._emit("hotkey", {"ok": False, "message": f"传送失败：{exc}"})

    def send_now(self) -> None:
        """设置页手动按钮 / 零键盘兜底：跳过连击，立即送一次当前剪贴板。"""
        if not self._manual_lock.acquire(blocking=False):
            return                     # 上一次还没读完剪贴板，忽略连点

        def _go():
            try:
                self.fire()
            finally:
                self._manual_lock.release()
        threading.Thread(target=_go, name="share-hotkey-manual", daemon=True).start()
