"""仅在本插件的同步 SDK 调用内屏蔽可能含凭证、设备参数的原文日志。"""

import sys
import threading
from contextlib import contextmanager


class _SilentUpstreamLogger:
    @staticmethod
    def _discard(*_args, **_kwargs) -> None:
        pass

    debug = info = warning = error = exception = critical = log = _discard


_SILENT = _SilentUpstreamLogger()


def _modules():
    # 5.0.0 的 apis / devices 各自持有 from-import 的引用。
    for name in ("mijiaAPI.logger", "mijiaAPI.apis", "mijiaAPI.devices"):
        module = sys.modules.get(name)
        if module is not None and "logger" in vars(module):
            yield module


def silence_mijiaapi_logs() -> None:
    """仅供独立登录子进程使用。"""
    for module in _modules():
        module.logger = _SILENT


class _ScopedLogger:
    """其他线程（包括持有代理引用的第三方插件）仍交由原日志器处理。"""

    def __init__(self, original):
        self.original = original
        self.local = threading.local()
        self.users = 0

    def __getattr__(self, name):
        target = _SILENT if getattr(self.local, "depth", 0) else self.original
        return getattr(target, name)


@contextmanager
def private_sdk_logs():
    # 不在网络 I/O 期间持锁。模块字典上的小型锁让热重载的两代插件
    # 也能共享计数，最后一次调用退出时恢复原对象，不覆盖外部主动替换。
    leases = []
    try:
        for module in _modules():
            lock = vars(module).setdefault("_astrbot_mihome_log_lock", threading.RLock())
            with lock:
                entry = vars(module).get("_astrbot_mihome_log_proxy")
                if entry is None or module.logger is not entry:
                    entry = _ScopedLogger(module.logger)
                    vars(module)["_astrbot_mihome_log_proxy"] = entry
                    module.logger = entry
                entry.users += 1
                entry.local.depth = getattr(entry.local, "depth", 0) + 1
                leases.append((module, lock, entry))
        yield
    finally:
        for module, lock, entry in reversed(leases):
            with lock:
                entry.local.depth -= 1
                entry.users -= 1
                if entry.users == 0 and vars(module).get("_astrbot_mihome_log_proxy") is entry:
                    if module.logger is entry:
                        module.logger = entry.original
                    del vars(module)["_astrbot_mihome_log_proxy"]


def call_private(func, /, *args, **kwargs):
    with private_sdk_logs():
        return func(*args, **kwargs)
