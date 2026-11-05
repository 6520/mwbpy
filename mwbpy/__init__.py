"""mwbpy —— 用 Python 自己实现的跨机键鼠共享（面向办公场景）。

模块划分：
  crypto     ChaCha20 + HMAC 帧加密
  protocol   消息类型与打包
  win32      Win32 底层（钩子、注入、光标、显示器）
  hooks      全局键鼠钩子线程
  link       TCP 链路、握手、心跳、无限重连
  engine     控制权状态机
"""

__version__ = "0.1.0"
