# -*- coding: utf-8 -*-
import base64
import re
import os
import sys
import asyncio
import json
import math
import functools
import hashlib
import inspect
import subprocess
import tempfile
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, Callable, Awaitable, Union, Any, Optional, List
from urllib import parse

import requests

from astrbot.api import logger

try:
    from mijiaAPI import (
        mijiaAPI,
        LoginError,
        DeviceNotFoundError,
        DeviceSetError,
        DeviceGetError,
        DeviceActionError,
        APIError,
    )
    from mijiaAPI.devices import (
        DevAction,
        DevProp,
    )
except (ImportError, OSError) as exc:
    if "ARC4" in str(exc).upper():
        raise RuntimeError(
            "pycryptodome 的 ARC4 原生模块加载失败。"
            "请在 AstrBot 使用的 Python 环境中重新安装 pycryptodome==3.23.0。"
        ) from exc
    raise

from .property_review import review_states
from .activity import Activity, health_fields, health_result
from ._upstream_logs import call_private
from ._auth_storage import is_link_or_reparse_point, save_auth_data

try:
    from requests.exceptions import (
        RequestException,
        SSLError,
        Timeout as RequestsTimeout,
    )
except ImportError:
    class RequestException(Exception):
        pass

    class SSLError(Exception):
        pass

    class RequestsTimeout(RequestException):
        pass

from .data_manager import MiHomeDataManager  # noqa: E402
from .device_profiles import CAMERA_HLS_MODEL, get_model_profile  # noqa: E402
from .speaker_policy import SPEAKER_MODEL, BROADCAST_COOLDOWN, validate_broadcast  # noqa: E402
from .statistics_policy import (  # noqa: E402
    LOCAL_METRICS, LOCAL_DAYS, CLOUD_DAYS, CLOUD_ENERGY_MODEL,
    CLOUD_ENERGY_METHOD, MAX_HISTORY_POINTS, parse_cloud_statistics,
)
from ._miot_spec_v2 import (  # noqa: E402
    SpecError, cache_filename as miot_cache_filename, service_qualified_aliases, validate_urn,
    denied_action_name, integer_bounds, primary_power_property, validate_spec,
    verified_legacy_properties,
)

LOGIN_IDLE = "idle"
LOGIN_RUNNING = "running"
HTTP_REQUEST_TIMEOUT = (8.0, 20.0)
DIRECTORY_REQUEST_BUDGET = 30.0
_DIRECTORY_DEADLINE: ContextVar[float | None] = ContextVar("mihome_directory_deadline", default=None)
LOGIN_PROCESS_STOP_TIMEOUT = 5.0
SPEC_FETCH_TIMEOUT = 25.0
SPEC_V2_CACHE_TTL = 7 * 24 * 3600
SPEC_V2_MAX_CACHE_BYTES = 8 * 1024 * 1024
SPEC_MEMORY_BYTES = 6 * 1024 * 1024
SPEC_DISK_BYTES = 64 * 1024 * 1024
SPEC_DISK_ENTRIES = 128
SPEC_RETRY_DELAY = 15.0
SPEC_CACHE_ACCESS_ERROR = "设备规格缓存路径无法访问，请检查插件数据目录权限"
PREPARED_DEVICE_CACHE_MAX_SIZE = 64
DEVICE_DIRECTORY_TTL = 300.0
MAX_CACHED_DIRECTORY_ROWS = 2048
MAX_DIRECTORY_ROWS = 8192
STATUS_SNAPSHOT_TTL = 24 * 3600
MAX_STATUS_SNAPSHOTS = 128
WORKER_QR_PAYLOAD_START = "[WORKER_QR_LOGIN_URL]"
WORKER_QR_PAYLOAD_END = "[/WORKER_QR_LOGIN_URL]"
MAX_LOGIN_URL_LENGTH = 8192
DEVICE_SYNC_ERROR_PREFIXES = (
    "拉取云端设备列表超时",
    "鉴权失效",
    "SSL 通信异常",
    "网络异常:",
    "云端接口异常",
    "系统级同步异常:",
)
CAMERA_HLS_HOST = "livestreaming.io.mi.com"
MAX_HLS_URL_LENGTH = 8192


class MiHomeClientError(Exception):
    pass


class MiHomeDeviceDirectoryError(MiHomeClientError):
    """米家设备目录无法可靠读取，不能据此判定设备不存在。"""


class MiHomeSpecError(MiHomeClientError):
    """A public device specification could not be used."""


class MiHomeAuthError(MiHomeClientError):
    pass


class MiHomeCredentialStorageError(MiHomeClientError):
    """The local credential path could not be inspected or cleared."""


class MiHomeControlError(MiHomeClientError):
    pass


class MiHomeSceneError(MiHomeClientError):
    pass


class ControlOutcome(StrEnum):
    CONFIRMED = "cloud_confirmed"
    ACCEPTED = "gateway_accepted"
    UNKNOWN = "unknown"

    def __bool__(self) -> bool:
        return self is ControlOutcome.CONFIRMED


@dataclass(frozen=True, slots=True)
class PreparedProperty:
    api: Any
    generation: int
    spec: dict | None
    request: dict
    receipt: dict = field(default_factory=dict, compare=False, repr=False)


class MiHomeClient:
    def __init__(self, data_manager: MiHomeDataManager):
        self.data_manager = data_manager
        self.api = None
        self._api_lock = asyncio.Lock()
        self._login_status = LOGIN_IDLE
        self._login_process: Optional[asyncio.subprocess.Process] = None
        self._login_generation = 0
        self._pending_login_state: Optional[Dict[str, Any]] = None
        self._pending_login_state_baseline: Optional[Dict[str, Any]] = None
        self._prepared_device_cache = OrderedDict()
        self._worker_script = os.path.join(os.path.dirname(__file__), "_login_worker.py")
        if not self.data_manager.auth_storage_is_secure():
            self.data_manager.update_state(
                last_login_error=(
                    "登录凭证存储路径安全检查失败，请检查数据目录权限"
                ),
            )
            return
        try:
            self._initialize_api()
        except MiHomeClientError as exc:
            logger.error(
                f"[MiHome] 登录凭证存储检查失败: {type(exc).__name__}"
            )
            self.data_manager.update_state(last_login_error=str(exc))
        except (
            json.JSONDecodeError,
            UnicodeDecodeError,
            OSError,
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            logger.error(
                f"[MiHome] 登录凭证初始化失败: {type(exc).__name__}"
            )
            self.data_manager.update_state(
                last_login_error=(
                    "登录凭证文件无法读取，请在米家管理中退出登录后重新授权"
                ),
            )

    @property
    def activity(self) -> Activity:
        if not hasattr(self, "_activity"):
            self._activity = Activity()
        return self._activity

    def _initialize_api(self) -> None:
        self._activity = Activity()
        self._clear_prepared_device_cache()
        self._status_snapshots = OrderedDict()
        self._observed_history = OrderedDict()
        self._broadcast_cooldowns = {}
        previous_api, self.api = getattr(self, "api", None), None
        self._close_session(getattr(previous_api, "session", None))
        if not self.data_manager.auth_storage_is_secure():
            raise MiHomeClientError(
                "登录凭证存储路径安全检查失败，请检查数据目录权限"
            )
        api = call_private(mijiaAPI, self.data_manager.get_auth_path())
        self._configure_api_instance(api)
        self.api = api

    @staticmethod
    def _close_session(session: Any) -> None:
        close = getattr(session, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:
                logger.debug(f"[MiHome] 关闭云端会话失败: {type(exc).__name__}")

    def _clear_prepared_device_cache(self) -> None:
        cache = getattr(self, "_prepared_device_cache", None)
        if cache is not None:
            cache.clear()
        self._directory_cache = {}

    def _remember_device_directory(self, key: str, rows: list) -> float:
        now = time.monotonic()
        cache = getattr(self, "_directory_cache", None)
        if cache is None:
            cache = self._directory_cache = {}
        # Avoid retaining any unrelated cloud response fields or large directories.
        if len(rows) > MAX_CACHED_DIRECTORY_ROWS:
            cache.pop(key, None)
            return now
        cache[key] = (now, self.api, rows)
        return now

    def _get_device_directory(self, key: str, getter, label: str) -> tuple[list, float, bool]:
        cache = getattr(self, "_directory_cache", {})
        entry = cache.get(key)
        if entry is not None:
            stamp, api, rows = entry
            if api is self.api and 0 <= time.monotonic() - stamp < DEVICE_DIRECTORY_TTL:
                return rows, stamp, True
            cache.pop(key, None)
        rows = self._read_device_directory(getter, label)
        return rows, self._remember_device_directory(key, rows), False

    def _find_device_row(self, did: str) -> tuple[dict, float]:
        sources = [("own", self.api.get_devices_list, "自有设备列表")]
        get_shared = getattr(self.api, "get_shared_devices_list", None)
        if callable(get_shared):
            sources.append(("shared", get_shared, "共享设备列表"))

        # Refresh only directories that produced a cached miss, once, before dispatch.
        for _ in range(2):
            cached_misses = []
            for key, getter, label in sources:
                rows, stamp, cached = self._get_device_directory(key, getter, label)
                matches = [row for row in rows if row["did"] == did]
                if len(matches) > 1:
                    raise MiHomeDeviceDirectoryError("设备 DID 重复，无法可靠识别目标")
                if matches:
                    return matches[0], stamp
                if cached:
                    cached_misses.append((key, getter, label))
            if not cached_misses:
                break
            self._get_prepared_device_cache().clear()
            for key, _, _ in cached_misses:
                self._directory_cache.pop(key, None)
            sources = cached_misses
        raise DeviceNotFoundError(did)

    def _get_prepared_device_cache(self) -> OrderedDict:
        cache = getattr(self, "_prepared_device_cache", None)
        if cache is None:
            cache = OrderedDict()
            self._prepared_device_cache = cache
        return cache

    def _configure_api_session(self, api: Any = None) -> None:
        """为上游同步 Session 设置默认连接与读取超时。"""

        target_api = api if api is not None else self.api
        session = getattr(target_api, "session", None)
        request = getattr(session, "request", None)
        if (
            session is None
            or not callable(request)
            or getattr(session, "_astrbot_timeout_configured", False)
        ):
            return
        @functools.wraps(request)
        def timed_request(*args: Any, **kwargs: Any) -> Any:
            kwargs["timeout"] = self._network_timeout(kwargs.get("timeout") or HTTP_REQUEST_TIMEOUT)
            return request(*args, **kwargs)

        session.request = timed_request
        session._astrbot_timeout_configured = True

    @staticmethod
    def _network_timeout(timeout: float | tuple[float, float]) -> float | tuple[float, float]:
        deadline = _DIRECTORY_DEADLINE.get()
        if deadline is None:
            return timeout
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RequestsTimeout("device directory time budget exhausted")
        if isinstance(timeout, tuple):
            return min(timeout[0], remaining), min(timeout[1], remaining)
        return min(timeout, remaining)

    @staticmethod
    def _get_location_with_timeout(api: Any) -> Dict[str, Any]:
        """按上游 5.0.0 语义刷新位置票据，并为两次请求设置上限。"""

        headers = {
            "User-Agent": api.user_agent,
            "Connection": "keep-alive",
            "Accept-Encoding": "gzip",
            "Content-Type": "application/x-www-form-urlencoded",
            "Cookie": (
                f"deviceId={api.deviceId};"
                f"pass_o={api.pass_o};"
                f"passToken={api.auth_data.get('passToken', '')};"
                f"userId={api.auth_data.get('userId', '')};"
                f"cUserId={api.auth_data.get('cUserId', '')};"
                f"uLocale={api.locale};"
            ),
        }
        with requests.Session() as service_session:
            service_ret = service_session.get(
                api.service_login_url,
                headers=headers,
                timeout=MiHomeClient._network_timeout(HTTP_REQUEST_TIMEOUT),
            )
        service_data = api._handle_ret(service_ret, verify_code=False)
        location = service_data["location"]
        if service_data["code"] == 0:
            ret = api.session.get(
                location,
                timeout=HTTP_REQUEST_TIMEOUT,
            )
            if ret.status_code == 200 and ret.text == "ok":
                api.auth_data.update(api.session.cookies.get_dict())
                api.auth_data["ssecurity"] = service_data["ssecurity"]
                return {"code": 0, "message": "刷新Token成功"}
        location_data = parse.parse_qs(parse.urlparse(location).query)
        return {key: value[0] for key, value in location_data.items()}

    def _configure_api_instance(self, api: Any) -> None:
        """仅适配当前上游实例，避免修改进程级 requests 行为。"""

        init_session = getattr(api, "_init_session", None)
        if callable(init_session) and not getattr(
            api,
            "_astrbot_init_session_wrapped",
            False,
        ):
            original_init_session = init_session

            def init_session_with_timeout(*args: Any, **kwargs: Any) -> Any:
                previous = getattr(api, "session", None)
                result = original_init_session(*args, **kwargs)
                if getattr(api, "session", None) is not previous:
                    self._close_session(previous)
                self._configure_api_session(api)
                return result

            api._init_session = init_session_with_timeout
            api._astrbot_init_session_wrapped = True

        get_location = getattr(api, "_get_location", None)
        if callable(get_location) and not getattr(
            api,
            "_astrbot_get_location_wrapped",
            False,
        ):
            api._get_location = functools.partial(
                self._get_location_with_timeout,
                api,
            )
            api._astrbot_get_location_wrapped = True

        self._configure_api_session(api)
        if callable(getattr(api, "_save_auth_data", None)):
            api._save_auth_data = functools.partial(save_auth_data, api)

    async def _run_sync_call(
        self,
        func: Callable[..., Any],
        *args: Any,
        warn_after: float,
        operation: str,
        **kwargs: Any,
    ) -> Any:
        """等待同步调用真正结束，避免超时后后台线程继续操作设备。"""

        task = asyncio.create_task(
            asyncio.to_thread(call_private, func, *args, **kwargs),
        )
        try:
            try:
                return await asyncio.wait_for(
                    asyncio.shield(task),
                    timeout=warn_after,
                )
            except asyncio.TimeoutError:
                if task.done():
                    return task.result()
                logger.warning(
                    f"[MiHome] {operation} 响应较慢，将保持串行等待以避免重复操作。"
                )
                return await asyncio.shield(task)
        except asyncio.CancelledError:
            logger.warning(
                f"[MiHome] {operation} 等待被取消，将先回收正在运行的同步调用。"
            )
            # A second cancellation must not let a live worker escape the
            # caller's API lock. Shield and drain it before propagating cancel.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                try:
                    task.result()
                except Exception as exc:
                    logger.debug(
                        f"[MiHome] {operation} 取消后回收异常: {type(exc).__name__}"
                    )
            raise

    async def _stop_login_process_locked(
        self,
        process: Optional[asyncio.subprocess.Process] = None,
    ) -> bool:
        """终止并确认登录子进程退出；调用方必须持有 ``_api_lock``。"""

        target = process or self._login_process
        if target is None:
            return True

        if target.returncode is None:
            try:
                target.kill()
            except ProcessLookupError:
                pass
            except Exception as exc:
                logger.warning(
                    f"[MiHome] 中止登录进程失败: {type(exc).__name__}"
                )

            try:
                await asyncio.wait_for(
                    asyncio.shield(target.wait()),
                    timeout=LOGIN_PROCESS_STOP_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.error("[MiHome] 登录进程在终止后仍未退出")
            except Exception as exc:
                logger.warning(
                    f"[MiHome] 等待登录进程退出失败: {type(exc).__name__}"
                )

        stopped = target.returncode is not None
        if stopped and self._login_process is target:
            self._login_process = None
        return stopped

    def _finalize_login_generation_locked(
        self,
        process: Optional[asyncio.subprocess.Process],
        generation: int,
    ) -> None:
        """仅允许当前登录轮次收尾全局状态；调用方必须持有 ``_api_lock``。"""

        if generation != getattr(self, "_login_generation", generation):
            return
        process_alive = bool(
            process is not None and process.returncode is None
        )
        if self._login_process is process and not process_alive:
            self._login_process = None
        self._login_status = (
            LOGIN_RUNNING if process_alive else LOGIN_IDLE
        )

    def _cleanup_new_login_auth(self, auth_existed_before: bool) -> bool:
        """只回滚当前登录尝试新建的凭证，不触碰进入本轮前已有的文件。"""

        if auth_existed_before:
            return True
        return self.data_manager.clear_auth_file()

    async def _abort_login_attempt(
        self,
        process: Optional[asyncio.subprocess.Process],
        generation: int,
        auth_existed_before: bool,
    ) -> tuple[bool, bool]:
        """停止本轮 worker；确认退出后再回滚本轮新建的凭证。"""

        async with self._api_lock:
            if generation != self._login_generation:
                return True, True
            stopped = (
                True
                if process is None
                else await self._stop_login_process_locked(process)
            )
            cleanup_ok = True
            if (
                stopped
                and generation == getattr(
                    self,
                    "_login_generation",
                    generation,
                )
            ):
                cleanup_ok = self._cleanup_new_login_auth(
                    auth_existed_before
                )
            return stopped, cleanup_ok

    async def _finish_login_attempt(
        self, process: Optional[asyncio.subprocess.Process], generation: int,
    ) -> None:
        async with self._api_lock:
            self._finalize_login_generation_locked(process, generation)

    @staticmethod
    async def _complete_login_step(step: Awaitable[Any]) -> Any:
        """完成子进程启停和状态清理后再传递取消。"""
        task = asyncio.ensure_future(step)
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        result = task.result()
        if cancelled:
            raise asyncio.CancelledError
        return result

    def _check_idle(self):
        if self._login_status != LOGIN_IDLE:
            raise MiHomeClientError("登录沙盒正在运行中。")

    def _auth_exists(self) -> bool:
        try:
            return self.data_manager.auth_exists()
        except OSError as exc:
            raise MiHomeCredentialStorageError(
                "登录凭证路径无法访问，请检查插件数据目录权限"
            ) from exc

    def _check_api(self):
        auth_exists = self._auth_exists()
        if not self.api:
            raise MiHomeClientError(
                "米家登录凭证当前不可用，请在米家管理中退出登录后重新授权。"
            )
        if not auth_exists:
            raise MiHomeAuthError("login_required")

    def account_fingerprint(self) -> str:
        auth = getattr(self.api, "auth_data", {})
        user = auth.get("userId") if isinstance(auth, dict) else None
        if type(user) not in (str, int) or not str(user).strip():
            return ""
        return hashlib.sha256(f"mihome-speaker:{user}".encode("utf-8")).hexdigest()

    @asynccontextmanager
    async def _api_operation(self):
        generation = getattr(self, "_login_generation", 0)
        api = self.api
        async with self._api_lock:
            if self.api is not api or getattr(self, "_login_generation", 0) != generation:
                raise MiHomeAuthError("session_changed")
            self._check_idle()
            self._check_api()
            yield

    def _normalize_key(self, key: str) -> str:
        return str(key).strip().lower().replace("-", "_")

    @staticmethod
    def _parse_rw_field(rw: Any) -> tuple[bool, bool]:
        """兼容 mijiaAPI 不同版本的读写权限表示。"""

        if isinstance(rw, str):
            token = rw.strip().lower()
            if token in {"r", "read"}:
                return True, False
            if token in {"w", "write"}:
                return False, True
            if token in {"rw", "wr", "readwrite", "read_write", "read-write"}:
                return True, True
            return False, False

        if isinstance(rw, (list, tuple, set)):
            tokens = {str(item).strip().lower() for item in rw}
            readable = bool(tokens & {"r", "read"})
            writable = bool(tokens & {"w", "write"})
            return readable, writable

        return False, False

    @staticmethod
    def _matches_control_target(item: dict, method: dict) -> bool:
        for key in ("did", "siid", "piid", "aiid"):
            if key not in item:
                continue
            echoed = item[key]
            if key == "did" and type(echoed) in (str, int):
                echoed = str(echoed)
            expected = method.get(key)
            if expected is None or type(echoed) is not type(expected) or echoed != expected:
                return False
        return True

    @staticmethod
    def _response_code(item: dict) -> int | None:
        code = item.get("code")
        if type(code) is int:
            return code
        if isinstance(code, str) and re.fullmatch(r"-?[0-9]{1,12}", code):
            return int(code)
        return None

    @staticmethod
    def _control_outcome(response: Any, method: dict) -> ControlOutcome:
        """Check a single result and any target identifiers returned by the SDK."""
        envelope_code = None
        if isinstance(response, dict) and "result" in response:
            if not MiHomeClient._matches_control_target(response, method):
                return ControlOutcome.UNKNOWN
            envelope_code = MiHomeClient._response_code(response)
            if "code" in response and envelope_code is None:
                return ControlOutcome.UNKNOWN
            if envelope_code not in (None, 0, 1):
                raise MiHomeControlError(f"cloud_rejected:{envelope_code}")
            response = response["result"]
        if isinstance(response, list):
            response = response[0] if len(response) == 1 else None
        if not isinstance(response, dict) or not MiHomeClient._matches_control_target(response, method):
            return ControlOutcome.UNKNOWN
        code = MiHomeClient._response_code(response)
        if code is None:
            return ControlOutcome.UNKNOWN
        if code not in (0, 1):
            raise MiHomeControlError(f"cloud_rejected:{code}")
        return ControlOutcome.ACCEPTED if code == 1 or envelope_code == 1 else ControlOutcome.CONFIRMED

    def _record_control(self, device_name: str, outcome: str, error: str = "") -> None:
        self.data_manager.update_state(
            last_control_error=error, last_control_device=device_name, last_control_status=str(outcome),
        )

    async def _persist_control_result(self, device_name: str, outcome: str) -> None:
        await self._run_sync_call(
            self._record_control, device_name, outcome,
            warn_after=5.0, operation="保存米家控制状态",
        )

    async def _send_control(self, handler, method: dict, device_name: str, operation: str,
                            *, receipt=None) -> tuple[ControlOutcome, Any]:
        label = device_name if device_name != method.get("did") else "未命名设备"
        with self.activity.dispatch(label, operation, receipt=receipt) as entry:
            outcome, response = await self._dispatch_control(handler, method, device_name, operation)
            entry["status"] = str(outcome)
            return outcome, response

    async def _dispatch_control(self, handler, method, device_name, operation):
        try:
            response = await self._run_sync_call(handler, method, warn_after=15.0, operation=operation)
        except DeviceNotFoundError:
            self._clear_prepared_device_cache()
            raise
        except asyncio.CancelledError:
            await self._persist_control_result(device_name, ControlOutcome.UNKNOWN)
            raise
        except (asyncio.TimeoutError, RequestException, ValueError, TypeError, KeyError, AttributeError) as exc:
            await self._persist_control_result(device_name, ControlOutcome.UNKNOWN)
            raise MiHomeControlError("operation_outcome_unknown") from exc
        outcome = self._control_outcome(response, method)
        await self._persist_control_result(device_name, outcome)
        return outcome, response

    @staticmethod
    def _action_definition(device: Any, method: dict) -> dict | None:
        identity = {"siid": method["siid"], "aiid": method["aiid"]}
        return next((row for row in getattr(device, "_miot_spec_metadata", {}).get("actions", [])
                     if row["method"] == identity), None)

    @staticmethod
    def _build_action_method(
        device: Any,
        did: str,
        action: str,
    ) -> Dict[str, Any]:
        action_list = getattr(device, "action_list", {})
        if not isinstance(action_list, dict):
            raise MiHomeControlError(f"action_not_found:{action}")
        resolved = (action_list.get(action) or action_list.get(action.replace("_", "-"))
                    or action_list.get(action.replace("-", "_")))
        if resolved is None:
            raise MiHomeControlError(f"action_not_found:{action}")
        method = dict(getattr(resolved, "method", {}) or {})
        if set(method) != {"siid", "aiid"} or any(type(v) is not int or v <= 0 for v in method.values()):
            raise MiHomeControlError(f"action_schema_missing:{action}")
        row = MiHomeClient._action_definition(device, method)
        if denied_action_name(action) or (row and denied_action_name(row.get("short_name"))):
            raise MiHomeControlError("cross_device_action_denied")
        method["did"] = did
        return method

    @staticmethod
    def _read_camera_hls_url(response: Dict[str, Any]) -> str:
        outputs = response.get("out")
        if not isinstance(outputs, list) or len(outputs) != 1:
            raise MiHomeControlError("camera_stream_invalid_url")
        value = outputs[0]
        if (
            not isinstance(value, str)
            or not value
            or len(value) > MAX_HLS_URL_LENGTH
            or re.search(r"[\s\x00-\x1f\x7f\\]", value)
        ):
            raise MiHomeControlError("camera_stream_invalid_url")

        try:
            url = parse.urlsplit(value)
            host = url.hostname or ""
            valid = (
                url.scheme == "https"
                and (host == CAMERA_HLS_HOST or host.endswith(f".{CAMERA_HLS_HOST}"))
                and url.username is None
                and url.port in {None, 443}
                and url.path.endswith(".m3u8")
                and not url.fragment
            )
        except ValueError:
            valid = False
        if not valid:
            raise MiHomeControlError("camera_stream_invalid_url")
        return value

    def _build_property_method(
        self,
        device: Any,
        did: str,
        prop: str,
        value: Any,
    ) -> Dict[str, Any]:
        """按 mijiaAPI 5.0.0 的 DevProp 规则校验并构造属性请求。"""

        prop_list = getattr(device, "prop_list", {})
        if not isinstance(prop_list, dict) or prop not in prop_list:
            raise ValueError("属性不在设备运行时规格中")
        prop_info = prop_list[prop]
        _readable, writable = self._parse_rw_field(
            getattr(prop_info, "rw", None)
        )
        if not writable:
            raise ValueError("属性不可写")
        value = self._coerce_property_value(prop_info, value)
        method = dict(getattr(prop_info, "method", {}) or {})
        if set(method) != {"siid", "piid"} or any(type(v) is not int or v <= 0 for v in method.values()):
            raise ValueError("设备规格缺少属性调用方法")
        return {**method, "did": did, "value": value}

    @staticmethod
    def _coerce_property_value(prop_info: Any, value: Any) -> Any:
        value_type = str(getattr(prop_info, "type", "") or "").lower()
        if value_type == "bool":
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in {"true", "1"}:
                    value = True
                elif lowered in {"false", "0"}:
                    value = False
                else:
                    raise ValueError("布尔值格式无效")
            elif isinstance(value, int) and not isinstance(value, bool):
                if value not in {0, 1}:
                    raise ValueError("布尔值格式无效")
                value = bool(value)
            elif not isinstance(value, bool):
                raise ValueError("布尔值格式无效")
        elif value_type in {"int", "uint"}:
            if isinstance(value, bool):
                raise ValueError("整数属性不能使用布尔值")
            if isinstance(value, str):
                raw_value = value.strip()
                if not re.fullmatch(r"[+-]?\d+", raw_value):
                    raise ValueError("整数属性必须使用完整整数")
                value = int(raw_value)
            elif isinstance(value, float):
                if not math.isfinite(value) or not value.is_integer():
                    raise ValueError("整数属性必须使用完整整数")
                value = int(value)
            elif not isinstance(value, int):
                try:
                    converted = int(value)
                    is_exact = value == converted
                except (TypeError, ValueError, OverflowError):
                    raise ValueError("整数属性必须使用完整整数") from None
                if not is_exact:
                    raise ValueError("整数属性必须使用完整整数")
                value = converted
            if value_type == "uint" and value < 0:
                raise ValueError("无符号整数不能为负数")
            bounds = integer_bounds(getattr(prop_info, "format", value_type))
            if bounds is not None and not bounds[0] <= value <= bounds[1]:
                raise ValueError("整数属性超出规格位宽")
        elif value_type == "float":
            if isinstance(value, bool):
                raise ValueError("浮点属性不能使用布尔值")
            value = float(value)
            if not math.isfinite(value):
                raise ValueError("浮点属性必须是有限数值")
        elif value_type == "string":
            if not isinstance(value, str):
                raise ValueError("字符串属性必须使用字符串值")
        else:
            raise ValueError("设备规格包含不支持的属性类型")

        range_info = getattr(prop_info, "range", None) or []
        if value_type in {"int", "uint", "float"} and len(range_info) >= 2:
            minimum, maximum = range_info[0], range_info[1]
            if value < minimum or value > maximum:
                raise ValueError("属性值超出设备规格范围")
            if len(range_info) >= 3 and range_info[2]:
                step = range_info[2]
                if all(type(number) is int for number in (value, minimum, step)):
                    on_step = (value - minimum) % step == 0
                else:
                    quotient = (value - minimum) / step
                    on_step = math.isclose(quotient, round(quotient), rel_tol=0.0, abs_tol=1e-9)
                if not on_step:
                    raise ValueError("属性值不符合设备规格步长")

        value_list = getattr(prop_info, "value_list", None) or []
        if value_list:
            allowed_values = [
                item.get("value")
                for item in value_list
                if isinstance(item, dict) and "value" in item
            ]
            if value not in allowed_values:
                raise ValueError("属性值不在设备规格枚举中")

        return value

    def _unit_suffix(self, unit: Any) -> str:
        mapping = {
            "percentage": "%",
            "celsius": "°C",
            "lux": " lux",
            "rpm": " rpm",
            "watt": " W",
            "kelvin": " K",
            "arcdegrees": "°",
            "minutes": " 分钟",
            "days": " 天",
            "hours": " 小时",
            "seconds": " 秒",
            "μg/m3": " μg/m3",
            "ug/m3": " μg/m3",
        }
        if unit in mapping:
            return mapping[unit]
        if unit in ("none", "", None):
            return ""
        return f" {unit}"

    def _format_readable_value(
        self, device: Any, key: str, prop_info: Any, value: Any,
    ) -> str:
        """统一格式化状态；仅精确型号画像可以覆盖单位与数值比例。"""

        profile = get_model_profile(getattr(device, "model", ""))
        value_format = profile.get("readable_value_formats", {}).get(key)
        if value_format:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("状态值不是有效数值")
            scaled = value * value_format["scale"]
            if not math.isfinite(scaled):
                raise ValueError("状态值不是有限数值")
            # Fixed precision avoids scientific notation and centi-unit errors.
            number = f"{scaled:.2f}".rstrip("0").rstrip(".")
            return f"{number}{value_format['suffix']}"
        if isinstance(value, float):
            value = round(value, 2)
        return f"{value}{self._unit_suffix(getattr(prop_info, 'unit', ''))}"

    @staticmethod
    def _check_spec_cache_path(path: Path, *, directory: bool = False) -> None:
        try:
            invalid = is_link_or_reparse_point(path)
            if not invalid:
                invalid = not path.is_dir() if directory else path.exists() and not path.is_file()
        except OSError as exc:
            raise MiHomeSpecError(SPEC_CACHE_ACCESS_ERROR) from exc
        if invalid:
            label = "目录" if directory else "路径"
            raise MiHomeSpecError(f"设备规格缓存{label}类型异常")

    @staticmethod
    def _read_spec_v2_cache(path: Path, urn: str) -> Optional[Dict[str, Any]]:
        MiHomeClient._check_spec_cache_path(path)
        try:
            stat = path.stat()
            age = time.time() - stat.st_mtime
            if stat.st_size > SPEC_V2_MAX_CACHE_BYTES or not 0 <= age <= SPEC_V2_CACHE_TTL:
                return None
            with path.open("r", encoding="utf-8") as file:
                spec = json.load(file)
            validate_spec(spec, urn)
        except PermissionError as exc:
            raise MiHomeSpecError(SPEC_CACHE_ACCESS_ERROR) from exc
        except (OSError, ValueError, OverflowError, RecursionError):
            return None
        return spec

    @staticmethod
    def _prune_spec_cache(directory: Path, current: Path) -> None:
        if is_link_or_reparse_point(directory):
            return
        entries = []
        for path in directory.glob("miot-v2-*.json"):
            if re.fullmatch(r"miot-v2-[0-9a-f]{64}\.json", path.name) is None:
                continue
            try:
                if not is_link_or_reparse_point(path) and path.is_file():
                    stat = path.stat()
                    entries.append((path, stat.st_mtime, stat.st_size))
            except OSError:
                continue
        entries.sort(key=lambda entry: (entry[0] != current, -entry[1]))
        now = time.time()
        retained_size = 0
        retained_count = 0
        for path, modified_at, size in entries:
            if (path == current or (0 <= now - modified_at <= SPEC_V2_CACHE_TTL
                    and retained_size + size <= SPEC_DISK_BYTES
                    and retained_count < SPEC_DISK_ENTRIES)):
                retained_size += size
                retained_count += 1
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.debug("[MiHome] 无法回收一份过期规格缓存。")

    def _load_or_fetch_device_spec_v2(self, urn: str, *, force: bool = False) -> Dict[str, Any]:
        try:
            urn = validate_urn(urn)
        except SpecError as exc:
            raise MiHomeSpecError("设备规格 URN 无效，请重新同步云端设备") from exc
        cache_dir = Path(self.data_manager.get_auth_path()).parent
        self._check_spec_cache_path(cache_dir, directory=True)
        filename = miot_cache_filename(urn)
        cache_path = cache_dir / filename
        self._check_spec_cache_path(cache_path)

        memory = getattr(self, "_spec_memory", None)
        if memory is None:
            memory = self._spec_memory = OrderedDict()
        failures = getattr(self, "_spec_failures", None)
        if failures is None:
            failures = self._spec_failures = OrderedDict()
        if not force:
            cached = memory.pop(urn, None)
            if cached is not None:
                try:
                    stat = cache_path.stat()
                except OSError:
                    stat = None
                if (stat is not None and cached[:2] == (stat.st_mtime_ns, stat.st_size)
                        and 0 <= time.time() - stat.st_mtime <= SPEC_V2_CACHE_TTL):
                    memory[urn] = cached
                    return cached[2]
            spec = self._read_spec_v2_cache(cache_path, urn)
            if spec is None and (failure := failures.get(urn)):
                attempted_at, message = failure
                if time.monotonic() - attempted_at < SPEC_RETRY_DELAY:
                    raise MiHomeSpecError(message)
        else:
            spec = None

        if spec is None:
            worker = Path(__file__).with_name("_spec_worker_v2.py")
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            try:
                with tempfile.TemporaryDirectory(prefix=".miot-v2-", dir=cache_dir) as temp_dir:
                    completed = subprocess.run(
                        [sys.executable, "-u", str(worker), urn, temp_dir],
                        capture_output=True, text=True, encoding="utf-8", errors="replace",
                        timeout=SPEC_FETCH_TIMEOUT, check=False, creationflags=creation_flags,
                    )
                    if completed.returncode != 0:
                        if "(SpecError)" in completed.stdout:
                            raise MiHomeSpecError("官方设备规格结构异常，请核对型号与规格版本")
                        raise MiHomeSpecError("无法获取官方设备规格，请检查网络或稍后刷新")
                    candidate = Path(temp_dir) / filename
                    spec = self._read_spec_v2_cache(candidate, urn)
                    if spec is None:
                        raise MiHomeSpecError("设备规格返回内容无效")
                    os.replace(candidate, cache_path)
                self._prune_spec_cache(cache_dir, cache_path)
            except (MiHomeSpecError, subprocess.TimeoutExpired, OSError) as exc:
                if isinstance(exc, subprocess.TimeoutExpired):
                    message = "设备规格获取超时，请稍后刷新"
                elif isinstance(exc, OSError):
                    message = "设备规格缓存写入失败"
                else:
                    message = str(exc)
                failures[urn] = (time.monotonic(), message)
                failures.move_to_end(urn)
                while len(failures) > PREPARED_DEVICE_CACHE_MAX_SIZE:
                    failures.popitem(last=False)
                raise MiHomeSpecError(message) from exc
        failures.pop(urn, None)
        try:
            stat = cache_path.stat()
        except OSError:
            return spec
        if stat.st_size <= SPEC_MEMORY_BYTES:
            memory[urn] = (stat.st_mtime_ns, stat.st_size, spec)
            memory.move_to_end(urn)
            while (len(memory) > PREPARED_DEVICE_CACHE_MAX_SIZE
                   or sum(entry[1] for entry in memory.values()) > SPEC_MEMORY_BYTES):
                memory.popitem(last=False)
        return spec

    @staticmethod
    def _read_device_directory(
        getter: Callable[[], Any],
        source_label: str,
    ) -> List[Dict[str, Any]]:
        """读取设备目录；结构异常不能降级为 DeviceNotFoundError。"""

        deadline = _DIRECTORY_DEADLINE.set(time.monotonic() + DIRECTORY_REQUEST_BUDGET)
        try:
            rows = getter()
        except KeyError as exc:
            logger.warning(
                f"[MiHome] {source_label}响应结构异常: {type(exc).__name__}"
            )
            raise MiHomeDeviceDirectoryError(
                f"{source_label}响应结构异常，请稍后重新同步"
            ) from exc
        finally:
            _DIRECTORY_DEADLINE.reset(deadline)
        if not isinstance(rows, list):
            logger.warning(f"[MiHome] {source_label}返回类型异常")
            raise MiHomeDeviceDirectoryError(
                f"{source_label}响应结构异常，请稍后重新同步"
            )
        if len(rows) > MAX_DIRECTORY_ROWS:
            raise MiHomeDeviceDirectoryError(f"{source_label}超过单次可处理的设备数量")
        devices = []
        for row in rows:
            if not isinstance(row, dict) or type(row.get("did")) not in (str, int):
                continue
            did = str(row["did"]).strip()
            if not did or len(did) > 128:
                continue
            name, model, urn = (row.get(field) for field in ("name", "model", "spec_type"))
            online = row.get("isOnline")
            shared = row.get("isShared", row.get("is_shared", row.get("shared")))
            devices.append({
                "did": did, "name": name[:256] if isinstance(name, str) else "",
                "model": model.strip() if isinstance(model, str) and len(model) <= 160 else "",
                "spec_type": urn if isinstance(urn, str) and len(urn) <= 512 else None,
                "isOnline": online if isinstance(online, bool) else None,
                "isShared": shared if isinstance(shared, bool) else (True if row.get("home_id") == "shared" else None),
            })
        return devices

    def _prepare_device_sync(self, did: str, *, refresh_spec: bool = False):
        # 业务请求前不能调用 login()；凭证失效时，上游 login() 可能进入
        # 120 秒扫码长轮询。这里只使用有界的设备列表请求和规格子进程。
        target_did = str(did).strip()
        cache = self._get_prepared_device_cache()
        cached = cache.get(target_did)
        if cached is not None and not refresh_spec:
            cached_at, cached_api, cached_device = cached
            if (
                cached_api is self.api
                and 0 <= time.monotonic() - cached_at < DEVICE_DIRECTORY_TTL
            ):
                cache.move_to_end(target_did)
                return cached_device
            cache.pop(target_did, None)

        device_row, directory_stamp = self._find_device_row(target_did)
        model = str(device_row.get("model", "")).strip()
        raw_urn = device_row.get("spec_type")
        # Never guess a missing URN or use a model-only cache for a write.
        # The cloud directory is the authority for specification identity.
        if raw_urn is None or raw_urn == "":
            raise MiHomeSpecError("云端设备缺少规格 URN，请重新同步设备")
        for records in (getattr(self, "_status_snapshots", {}), getattr(self, "_observed_history", {})):
            record = records.get(target_did)
            if record and (record["model"], record["spec_type"]) != (model, raw_urn):
                records.pop(target_did, None)
        spec = (self._load_or_fetch_device_spec_v2(raw_urn, force=True)
                if refresh_spec else self._load_or_fetch_device_spec_v2(raw_urn))

        device = SimpleNamespace(
            did=target_did, model=model, spec_type=spec.get("spec_type", raw_urn),
            name=str(device_row.get("name") or spec.get("name") or "").strip(),
            _miot_spec_metadata=spec,
        )
        for field, member_class, target in (
            ("properties", DevProp, "prop_list"), ("actions", DevAction, "action_list"),
        ):
            rows = spec[field]
            lookup = {}
            for row in rows:
                try:
                    member = member_class(row)
                except (KeyError, TypeError, ValueError):
                    logger.debug(f"[MiHome] 已忽略一个 SDK 不支持的规格成员，model={model}")
                    continue
                key = row["name"]
                lookup[key] = member
                if field == "properties":
                    member.unit = row.get("unit")
                    member.format = row.get("format", row["type"])
                    member.short_name = row.get("short_name", key)
                    lookup[self._normalize_key(key)] = member
            identified = [row for row in rows if "short_name" in row and "service" in row]
            aliases = service_qualified_aliases(identified)
            if field == "properties":
                aliases.update(verified_legacy_properties(model, device.spec_type, identified))
            for alias, canonical in aliases.items():
                keys = (alias, self._normalize_key(alias)) if field == "properties" else (alias,)
                for key in keys:
                    if canonical in lookup:
                        lookup[key] = lookup[canonical]
                    else:
                        lookup.pop(key, None)
            setattr(device, target, lookup)

        # A prepared object cannot outlive the source directory identity.
        cache[target_did] = (min(directory_stamp, time.monotonic()), self.api, device)
        cache.move_to_end(target_did)
        while len(cache) > PREPARED_DEVICE_CACHE_MAX_SIZE:
            cache.popitem(last=False)
        return device

    def _normalize_scene_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        scene_id = str(
            item.get("scene_id")
            or item.get("id")
            or item.get("sceneId")
            or item.get("sceneid")
            or ""
        ).strip()

        scene_name = str(
            item.get("name")
            or item.get("scene_name")
            or item.get("sceneName")
            or item.get("title")
            or ""
        ).strip()

        home_id = str(
            item.get("home_id")
            or item.get("homeId")
            or item.get("homeid")
            or item.get("home")
            or ""
        ).strip()

        home_name = str(
            item.get("home_name")
            or item.get("homeName")
            or item.get("home_name_cn")
            or item.get("family_name")
            or item.get("familyName")
            or ""
        ).strip()

        return {
            "scene_id": scene_id,
            "scene_name": scene_name,
            "home_id": home_id,
            "home_name": home_name,
        }

    def _save_scene_cache(self, scenes: List[Dict[str, Any]]) -> None:
        saved = self.data_manager.update_state(
            scenes=scenes,
            scene_cache_updated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            last_scene_error="",
        )
        if saved is False:
            raise MiHomeClientError("场景缓存保存失败，请检查插件数据目录")

    def _extract_qr_url_from_buffer(self, buffer_text: str) -> str:
        """
        从登录沙盒的结构化 stdout 消息中提取真正的二维码载荷。

        上游 ``loginUrl`` 是应编码进二维码的登录地址；``qr`` 只是已经
        生成好的二维码图片地址。只接受 worker 明确标记的 ``loginUrl``，
        避免再次把图片地址编码成二维码。
        """
        if not buffer_text:
            return ""

        compact = buffer_text.replace("\r", "").replace("\n", "")
        match = re.search(
            re.escape(WORKER_QR_PAYLOAD_START)
            + r"([A-Za-z0-9_-]{1,12288}={0,2})"
            + re.escape(WORKER_QR_PAYLOAD_END),
            compact,
        )
        if not match:
            return ""

        try:
            decoded = base64.urlsafe_b64decode(
                match.group(1).encode("ascii")
            ).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return ""
        login_url = decoded.strip()
        if (
            not login_url
            or len(login_url) > MAX_LOGIN_URL_LENGTH
            or any(char in login_url for char in "\r\n\x00")
        ):
            return ""
        try:
            parsed = parse.urlparse(login_url)
            hostname = (parsed.hostname or "").lower()
            port = parsed.port
        except ValueError:
            return ""
        if (
            parsed.scheme.lower() != "https"
            or not (
                hostname == "account.xiaomi.com"
                or hostname.endswith(".account.xiaomi.com")
            )
            or port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path != "/longPolling/login"
            or not parsed.query
            or parsed.fragment
        ):
            return ""
        return login_url

    def _clear_pending_login_state(self) -> None:
        self._pending_login_state = None
        self._pending_login_state_baseline = None

    def _retry_pending_login_state(
        self,
        state: Dict[str, Any],
    ) -> tuple[Dict[str, Any], str, bool]:
        pending = getattr(self, "_pending_login_state", None)
        baseline = getattr(self, "_pending_login_state_baseline", None)
        if not isinstance(pending, dict) or not isinstance(baseline, dict):
            return state, "", False
        if state != baseline:
            self._clear_pending_login_state()
            return state, "", False

        target_state = dict(baseline)
        target_state.update(pending)
        result, observed_state = self.data_manager.compare_and_update_state(
            baseline,
            **pending,
        )
        if result == "saved":
            self._clear_pending_login_state()
            return observed_state, "", True
        if result == "changed":
            self._clear_pending_login_state()
            return observed_state, "", observed_state == target_state

        if observed_state not in (baseline, target_state):
            self._clear_pending_login_state()
            return observed_state, "", False
        self._pending_login_state_baseline = observed_state
        return (
            observed_state,
            "登录凭证已保存，但插件状态记录保存失败，请检查数据目录权限",
            False,
        )

    async def get_login_status(
        self,
        state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if state is None:
            state = self.data_manager.load_state()
        (
            state,
            credential_storage_error,
            login_state_recovered,
        ) = self._retry_pending_login_state(dict(state))
        try:
            auth_exists = self._auth_exists()
        except MiHomeCredentialStorageError as exc:
            auth_exists = None
            credential_storage_error = str(exc)
            login_state_recovered = False
        return {
            "auth_exists": auth_exists,
            "login_in_progress": self._login_status != LOGIN_IDLE,
            "last_login_at": state.get("last_login_at", ""),
            "last_login_error": state.get("last_login_error", ""),
            "credential_storage_error": credential_storage_error,
            "login_state_recovered": login_state_recovered,
            "last_shared_error": state.get("last_shared_error", ""),
            "last_control_error": state.get("last_control_error", ""),
            "last_control_device": state.get("last_control_device", ""),
            "last_control_status": state.get("last_control_status") or (
                "failed" if state.get("last_control_error") else "unknown"
            ),
            "last_scene_error": state.get("last_scene_error", ""),
            "last_scene_name": state.get("last_scene_name", ""),
            "scene_cache_updated_at": state.get("scene_cache_updated_at", ""),
        }

    async def logout(self) -> bool:
        async with self._api_lock:
            if not await self._stop_login_process_locked():
                self._login_status = LOGIN_RUNNING
                self.data_manager.update_state(
                    last_login_error="登录进程仍在运行，本地凭证尚未清理",
                )
                raise MiHomeClientError(
                    "登录进程未能安全停止，请稍后重试登出"
                )

            self._login_generation = getattr(self, "_login_generation", 0) + 1
            self._login_status = LOGIN_IDLE
            ok = self.data_manager.clear_auth_file()
            if not ok:
                self.data_manager.update_state(
                    last_login_error="本地登录凭证移除失败，请检查文件权限",
                )
                raise MiHomeCredentialStorageError(
                    "本地登录凭证移除失败，请检查文件权限后重试"
                )
            self._clear_pending_login_state()
            self._initialize_api()

            state_cleared = self.data_manager.update_state(
                home_subscription={},
                last_login_at="",
                last_login_error="",
                last_shared_error="",
                last_control_error="",
                last_control_device="",
                last_control_status="",
                last_scene_error="",
                last_scene_name="",
                scenes=[],
                scene_cache_updated_at="",
                did_to_name={},
                did_to_model={},
                did_to_spec_type={},
            )
            if state_cleared is False:
                raise MiHomeClientError(
                    "登录凭证已移除，但本地账号缓存清理失败，"
                    "请检查插件数据目录权限"
                )
            if self.data_manager.clear_state_backups() is False:
                raise MiHomeClientError(
                    "登录凭证已移除，但旧账号状态备份清理失败，"
                    "请检查插件数据目录权限"
                )
            return ok

    async def login(
        self,
        qr_callback: Union[Callable[[str], Awaitable[None]], Callable[[str], None]],
    ) -> Dict[str, Any]:
        login_generation = None
        auth_existed_before = False
        qr_found = False
        full_buffer = ""
        proc: Optional[asyncio.subprocess.Process] = None

        async def start_worker() -> None:
            nonlocal proc
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-u",
                self._worker_script,
                self.data_manager.get_auth_path(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            self._login_process = proc

        try:
            async with self._api_lock:
                if self._login_status != LOGIN_IDLE:
                    return {"status": "in_progress"}
                if not self.data_manager.auth_storage_is_secure():
                    message = "登录凭证存储路径安全检查失败，请检查数据目录权限"
                    self.data_manager.update_state(last_login_error=message)
                    return {"status": "error", "message": message}
                auth_existed_before = self._auth_exists()
                self._clear_pending_login_state()
                self._login_generation = getattr(self, "_login_generation", 0) + 1
                login_generation = self._login_generation
                self._login_status = LOGIN_RUNNING
                logger.info("[MiHome] 启动登录沙盒进程")
                await self._complete_login_step(start_worker())
                if proc is None or proc.stdout is None:
                    raise MiHomeClientError("Stdout 管道损坏")

            async def read_stdout():
                nonlocal qr_found, full_buffer
                while True:
                    chunk = await proc.stdout.read(256)
                    if not chunk:
                        break

                    text = chunk.decode("utf-8", errors="replace")
                    full_buffer = (full_buffer + text)[-16384:]

                    if text.strip():
                        # 登录输出可能在任意字节边界拆分二维码票据。即使逐行
                        # 脱敏也有跨 chunk 泄露风险，因此日志只记录固定进度。
                        logger.debug(
                            "[Sandbox] 登录子进程有新输出，内容已隐藏。"
                        )

                    if not qr_found:
                        url = self._extract_qr_url_from_buffer(full_buffer)
                        if url:
                            qr_found = True
                            logger.info("[MiHome] 成功提取登录二维码载荷。")
                            callback_result = qr_callback(url)
                            if inspect.isawaitable(callback_result):
                                await callback_result

            try:
                await asyncio.wait_for(
                    asyncio.gather(proc.wait(), read_stdout()),
                    timeout=120.0,
                )
            except asyncio.TimeoutError:
                stopped, cleanup_ok = await self._abort_login_attempt(
                    proc,
                    login_generation,
                    auth_existed_before,
                )
                if login_generation != self._login_generation:
                    return {"status": "error", "message": "本次登录已结束，请重新发起授权。"}
                if not stopped:
                    msg = "登录进程未能安全停止，请在米家管理中重试登出"
                    self.data_manager.update_state(last_login_error=msg)
                    return {"status": "error", "message": msg}
                if not cleanup_ok:
                    msg = "授权已超时，但临时凭证清理失败，请检查文件权限"
                    self.data_manager.update_state(last_login_error=msg)
                    return {"status": "error", "message": msg}
                msg = "授权确认已超时 (120秒)" if qr_found else "超时未能提取登录链接"
                self.data_manager.update_state(last_login_error=msg)
                return {"status": "timeout" if qr_found else "qrcode_not_found"}

            async with self._api_lock:
                if login_generation != self._login_generation:
                    return {"status": "error", "message": "本次登录已结束，请重新发起授权。"}
                if proc.returncode == 0:
                    if not self.data_manager.harden_auth_file():
                        cleanup_ok = self._cleanup_new_login_auth(
                            auth_existed_before
                        )
                        message = (
                            "登录凭证文件安全检查失败，请检查数据目录权限"
                            if cleanup_ok
                            else "登录凭证安全检查与临时文件清理均失败，"
                            "请检查数据目录权限"
                        )
                        self.data_manager.update_state(last_login_error=message)
                        return {"status": "error", "message": message}
                    login_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    pending_state = {
                        "last_login_at": login_at,
                        "last_login_error": "",
                    }
                    state_saved = self.data_manager.update_state(
                        **pending_state,
                    )
                    self._initialize_api()
                    if state_saved is False:
                        self._pending_login_state = pending_state
                        self._pending_login_state_baseline = (
                            self.data_manager.load_state()
                        )
                        message = (
                            "登录凭证已保存，但插件状态记录保存失败，"
                            "请检查数据目录权限"
                        )
                        return {"status": "error", "message": message}
                    self._clear_pending_login_state()
                    return {"status": "success" if qr_found else "already_logged_in"}
                else:
                    cleanup_ok = self._cleanup_new_login_auth(
                        auth_existed_before
                    )
                    err = "登录子进程未能完成授权，请重试。[米家登录输出已隐藏]"
                    if not cleanup_ok:
                        err = "登录失败，且临时凭证清理失败，请检查文件权限"
                    logger.error(f"[MiHome] 沙盒异常退出: {err}")
                    self.data_manager.update_state(last_login_error=err)
                    return {"status": "error", "message": err}
        except asyncio.CancelledError:
            if login_generation is not None:
                stopped, cleanup_ok = await self._complete_login_step(
                    self._abort_login_attempt(proc, login_generation, auth_existed_before),
                )
                if login_generation == self._login_generation:
                    if not stopped:
                        self.data_manager.update_state(
                            last_login_error="登录任务已取消，但登录进程仍在运行",
                        )
                    elif not cleanup_ok:
                        self.data_manager.update_state(
                            last_login_error="登录任务已取消，但临时凭证清理失败",
                        )
            raise
        except Exception as e:
            stopped, cleanup_ok = True, True
            if login_generation is not None:
                stopped, cleanup_ok = await self._complete_login_step(
                    self._abort_login_attempt(proc, login_generation, auth_existed_before),
                )
                if login_generation != self._login_generation:
                    return {"status": "error", "message": "本次登录已结束，请重新发起授权。"}
            if not stopped:
                safe_error = "登录失败，且登录进程未能安全停止"
            elif not cleanup_ok:
                safe_error = "登录失败，且临时凭证清理失败，请检查文件权限"
            elif isinstance(e, MiHomeCredentialStorageError):
                safe_error = str(e)
            else:
                safe_error = f"登录流程失败: {type(e).__name__}"
            self.data_manager.update_state(last_login_error=safe_error)
            return {"status": "error", "message": safe_error}
        finally:
            if login_generation is not None:
                await self._complete_login_step(
                    self._finish_login_attempt(proc, login_generation),
                )

    async def read_presence(self, dids: set[str]) -> dict:
        """Reuse account-bound directory snapshots without overwriting user mappings."""
        async with self._api_operation():
            found = {}
            try:
                for key, getter, label in (
                    ("own", self.api.get_devices_list, "自有设备列表"),
                    ("shared", getattr(self.api, "get_shared_devices_list", None), "共享设备列表"),
                ):
                    if not callable(getter) or (key == "shared" and dids <= found.keys()):
                        continue
                    rows, _, _ = await self._run_sync_call(
                        self._get_device_directory, key, getter, label,
                        warn_after=20.0, operation="检查在线状态",
                    )
                    for row in rows:
                        if row["did"] in dids:
                            found.setdefault(row["did"], row["isOnline"])
            except LoginError as exc:
                raise MiHomeAuthError("login_expired") from exc
            return found

    async def read_health(self, did: str) -> dict:
        """Probe diagnostic scalars without modifying user read/write permissions."""
        async with self._api_operation():
            try:
                device = await self._run_sync_call(
                    self._prepare_device_sync, did, warn_after=15.0, operation="准备异常检查",
                )
                self.activity.observe(did, device)
                fields = health_fields(device)
                response = []
                if fields:
                    response = await self._run_sync_call(
                        self.api.get_devices_prop, [method for _, method in fields],
                        warn_after=15.0, operation="检查电量与故障",
                    )
                return health_result(fields, response, self._response_code)
            except LoginError as exc:
                raise MiHomeAuthError("login_expired") from exc

    async def get_devices(self) -> List[Dict[str, Any]]:
        self._check_idle()
        self._check_api()
        try:
            async with self._api_operation():
                self._clear_prepared_device_cache()
                own = await self._run_sync_call(
                    self._read_device_directory,
                    self.api.get_devices_list,
                    "自有设备列表",
                    warn_after=20.0,
                    operation="同步设备列表",
                )
                shared = []
                shared_error = ""
                if hasattr(self.api, "get_shared_devices_list"):
                    try:
                        shared = await self._run_sync_call(
                            self._read_device_directory,
                            self.api.get_shared_devices_list,
                            "共享设备列表",
                            warn_after=20.0,
                            operation="同步共享设备列表",
                        )
                    except Exception as e:
                        shared_error = f"共享列表获取异常: {type(e).__name__}"
                        logger.warning(f"[MiHome] {shared_error}")

                previous_state = self.data_manager.load_state()
                merged = {}
                # A partial sync cannot prove cached shared devices disappeared.
                previous_names = previous_state.get("did_to_name", {})
                previous_models = previous_state.get("did_to_model", {})
                previous_specs = previous_state.get("did_to_spec_type", {})
                did_to_name = (
                    dict(previous_names)
                    if shared_error and isinstance(previous_names, dict) else {}
                )
                did_to_model = (
                    dict(previous_models)
                    if shared_error and isinstance(previous_models, dict) else {}
                )
                did_to_spec_type = (
                    dict(previous_specs)
                    if shared_error and isinstance(previous_specs, dict) else {}
                )
                for d in (own + shared):
                    if isinstance(d, dict) and d.get("did"):
                        did_str = str(d["did"]).strip()
                        if did_str in merged:
                            continue  # Same precedence as device preparation: own before shared.
                        merged[did_str] = d
                        did_to_name[did_str] = str(d.get("name", "未知设备")).strip() or "未知设备"
                        did_to_model[did_str] = str(d.get("model", "")).strip()
                        # A live row without a valid URN must not inherit an old identity.
                        try:
                            did_to_spec_type[did_str] = validate_urn(d.get("spec_type"))
                        except SpecError:
                            did_to_spec_type.pop(did_str, None)

                state_updates = dict(
                    last_shared_error=shared_error,
                    did_to_name=did_to_name,
                    did_to_model=did_to_model,
                    did_to_spec_type=did_to_spec_type,
                )
                previous_login_error = str(
                    previous_state.get(
                        "last_login_error",
                        "",
                    )
                    or ""
                ).strip()
                if previous_login_error.startswith(
                    DEVICE_SYNC_ERROR_PREFIXES
                ):
                    state_updates["last_login_error"] = ""

                saved = self.data_manager.update_state(**state_updates)
                if saved is False:
                    raise MiHomeClientError(
                        "设备缓存保存失败，请检查插件数据目录"
                    )
                self._remember_device_directory("own", own)
                if not shared_error:
                    self._remember_device_directory("shared", shared)
                for cache_name in ("_status_snapshots", "_observed_history"):
                    cache = getattr(self, cache_name, {})
                    for did, record in list(cache.items()):
                        if (did in merged and (
                                record["model"] != did_to_model.get(did)
                                or record["spec_type"] != did_to_spec_type.get(did)
                            )) or (did not in merged and not shared_error):
                            cache.pop(did, None)
                return list(merged.values())
        except asyncio.TimeoutError as e:
            self.data_manager.update_state(last_login_error="拉取云端设备列表超时")
            raise MiHomeClientError("同步设备列表超时，请检查网络") from e
        except LoginError as e:
            self.data_manager.update_state(last_login_error="鉴权失效")
            raise MiHomeAuthError("login_expired") from e
        except SSLError as e:
            self.data_manager.update_state(last_login_error="SSL 通信异常")
            raise MiHomeClientError("ssl_error") from e
        except RequestException as e:
            self.data_manager.update_state(last_login_error=f"网络异常: {type(e).__name__}")
            raise MiHomeClientError("network_error") from e
        except APIError as e:
            self.data_manager.update_state(last_login_error="云端接口异常")
            raise MiHomeClientError("cloud_api_error") from e
        except MiHomeDeviceDirectoryError:
            self.data_manager.update_state(last_login_error="云端接口异常：设备列表响应结构异常")
            raise
        except MiHomeClientError:
            raise
        except Exception as e:
            self.data_manager.update_state(
                last_login_error=f"系统级同步异常: {type(e).__name__}"
            )
            raise MiHomeClientError("device_sync_error") from e

    async def get_scenes(self) -> List[Dict[str, Any]]:
        """读取云端场景列表，并在同步调用真实结束后更新缓存。"""
        self._check_idle()
        self._check_api()

        async def _fetch_once(timeout_sec: float) -> List[Dict[str, Any]]:
            async with self._api_operation():
                scenes = await self._run_sync_call(
                    self.api.get_scenes_list,
                    warn_after=timeout_sec,
                    operation="同步场景列表",
                )

            if not isinstance(scenes, list):
                message = "场景列表响应结构异常，请稍后重新同步"
                self.data_manager.update_state(last_scene_error=message)
                raise MiHomeClientError(message)

            normalized = []
            for item in scenes:
                if isinstance(item, dict):
                    normalized.append(self._normalize_scene_item(item))
            return normalized

        try:
            normalized = await _fetch_once(30.0)
            self._save_scene_cache(normalized)
            return normalized

        except asyncio.TimeoutError as e:
            self.data_manager.update_state(last_scene_error="获取场景列表超时")
            raise MiHomeClientError("获取场景列表超时，请检查网络") from e
        except LoginError as e:
            self.data_manager.update_state(last_scene_error="鉴权失效")
            raise MiHomeAuthError("login_expired") from e
        except SSLError as e:
            self.data_manager.update_state(last_scene_error="SSL 通信异常")
            raise MiHomeClientError("ssl_error") from e
        except RequestException as e:
            self.data_manager.update_state(last_scene_error=f"网络异常: {type(e).__name__}")
            raise MiHomeClientError("network_error") from e
        except APIError as e:
            self.data_manager.update_state(last_scene_error="云端接口异常")
            raise MiHomeClientError("cloud_api_error") from e
        except MiHomeClientError:
            raise
        except Exception as e:
            self.data_manager.update_state(
                last_scene_error=f"场景获取异常: {type(e).__name__}"
            )
            raise MiHomeClientError("scene_sync_error") from e

    async def run_scene(self, scene_id: str, home_id: str = "", scene_name: str = "",
                        *, authorization_guard=None) -> None:
        self._check_idle()
        self._check_api()
        scene_id = str(scene_id or "").strip()
        home_id = str(home_id or "").strip()

        if not scene_id:
            raise MiHomeSceneError("scene_id 不能为空")
        if not home_id:
            self.data_manager.update_state(
                last_scene_error="场景缓存缺少家庭 ID",
                last_scene_name=scene_name or scene_id,
            )
            raise MiHomeSceneError("scene_home_missing")

        try:
            async with self._api_operation():
                if authorization_guard is not None and not authorization_guard():
                    raise MiHomeSceneError("scene_permission_changed")
                logger.info(
                    f"[MiHome] 执行场景: {scene_name or '未命名场景'}"
                )
                with self.activity.dispatch(scene_name or "未命名场景", "执行场景") as entry:
                    try:
                        result = await self._run_sync_call(
                            self.api.run_scene,
                            scene_id=scene_id,
                            home_id=home_id,
                            warn_after=20.0,
                            operation="执行场景",
                        )
                    except (asyncio.CancelledError, asyncio.TimeoutError, RequestException, json.JSONDecodeError) as exc:
                        await self._persist_control_result(f"scene:{scene_name or scene_id}", ControlOutcome.UNKNOWN)
                        if isinstance(exc, asyncio.CancelledError):
                            raise
                        raise MiHomeSceneError("scene_unconfirmed") from exc
                    if result is not True:
                        await self._persist_control_result(f"scene:{scene_name or scene_id}", ControlOutcome.UNKNOWN)
                        raise MiHomeSceneError("scene_unconfirmed")
                    entry["status"] = str(ControlOutcome.CONFIRMED)
                await self._run_sync_call(
                    self.data_manager.update_state,
                    warn_after=5.0, operation="保存米家场景状态",
                    last_scene_error="",
                    last_scene_name=scene_name or scene_id,
                    last_control_error="",
                    last_control_device=f"scene:{scene_name or scene_id}",
                    last_control_status=ControlOutcome.CONFIRMED,
                )
        except Exception as e:
            self._handle_scene_exception(e, scene_name or scene_id)

    @staticmethod
    def _canonical_members(device: Any, field: str, lookup: dict):
        rows = getattr(device, "_miot_spec_metadata", {}).get(field)
        if rows is None:
            yield from lookup.items()
            return
        for row in rows:
            member = lookup.get(row["name"])
            if member is not None and member.method == row["method"]:
                yield row["name"], member

    async def get_device_capabilities(
        self, did: str, *, include_metadata: bool = False, refresh: bool = False,
        include_action_aliases: bool = False,
    ) -> Dict[str, Any]:
        self._check_idle()
        self._check_api()
        try:
            async with self._api_operation():
                if refresh:
                    self._clear_prepared_device_cache()
                device = await self._run_sync_call(
                    self._prepare_device_sync,
                    did,
                    warn_after=15.0,
                    operation="读取设备能力",
                    **({"refresh_spec": True} if refresh else {}),
                )

                try:
                    prop_list = getattr(device, "prop_list", {})
                    if not isinstance(prop_list, dict):
                        prop_list = {}
                except Exception as e:
                    logger.debug(
                        f"[MiHome] 读取 prop_list 失败: {type(e).__name__}"
                    )
                    prop_list = {}

                try:
                    action_list = getattr(device, "action_list", {})
                    if not isinstance(action_list, dict):
                        action_list = {}
                except Exception as e:
                    logger.debug(
                        f"[MiHome] 读取 action_list 失败: {type(e).__name__}"
                    )
                    action_list = {}

                all_props = []
                writable = []
                readable = []
                actions = []

                for raw_k, p_info in self._canonical_members(device, "properties", prop_list):
                    norm_k = self._normalize_key(raw_k)
                    if norm_k not in all_props:
                        all_props.append(norm_k)

                    is_readable, is_writable = self._parse_rw_field(
                        getattr(p_info, "rw", None)
                    )
                    if is_writable and norm_k not in writable:
                        writable.append(norm_k)
                    if is_readable and norm_k not in readable:
                        readable.append(norm_k)

                action_members = (action_list.items() if include_action_aliases
                                  else self._canonical_members(device, "actions", action_list))
                for raw_k, _ in action_members:
                    raw_action = str(raw_k).strip()
                    if raw_action and raw_action not in actions:
                        actions.append(raw_action)

                all_props.sort()
                writable.sort()
                readable.sort()
                actions.sort()

                result = {
                    "all_props": all_props,
                    "writable": writable,
                    "readable": readable,
                    "actions": actions,
                }
                self.activity.observe(did, device)
                if include_metadata:
                    result["metadata"] = self._public_capability_metadata(device)
                return result

        except (asyncio.TimeoutError, RequestsTimeout):
            return {"__error__": "请求超时 (设备离线或深度休眠)"}
        except DeviceNotFoundError:
            return {
                "__error__": (
                    "云端设备列表中未找到该设备，请重新同步设备并检查别名或 DID"
                )
            }
        except MiHomeDeviceDirectoryError as exc:
            return {"__error__": str(exc)}
        except MiHomeSpecError as exc:
            return {"__error__": str(exc)}
        except DeviceGetError:
            return {"__error__": "设备拒绝读取能力菜单"}
        except LoginError:
            return {"__error__": "鉴权失效"}
        except json.JSONDecodeError:
            return {"__error__": "米家云端没有返回有效数据，请稍后重试"}
        except RequestException:
            return {"__error__": "网络异常，请稍后重试"}
        except APIError:
            return {"__error__": "米家云端接口异常，请稍后重试"}
        except KeyError:
            return {"__error__": "云端响应结构异常，请稍后重试"}
        except Exception as e:
            return {"__error__": f"接口异常:{type(e).__name__}"}

    @staticmethod
    def _public_capability_metadata(device: Any) -> dict:
        """Bounded public schema for the authenticated dashboard, not an LLM prompt."""
        spec = getattr(device, "_miot_spec_metadata", {})
        def bounded(value: Any, size: int = 160) -> str:
            return str(value or "")[:size]
        def scalar(value: Any) -> bool:
            return type(value) in (bool, int, float) and (
                type(value) is not float or math.isfinite(value)
            )
        properties = []
        actions = []
        for prop in spec.get("properties", [])[:150]:
            values = prop.get("value-list") or []
            properties.append({
                "name": bounded(prop["name"]), "service": bounded(prop.get("service")),
                "description": bounded(prop.get("description")),
                "type": bounded(prop.get("format", prop.get("type"))), "access": bounded(prop.get("rw")),
                "unit": bounded(prop.get("unit"), 32),
                "range": [v for v in (prop.get("range") or [])[:3] if scalar(v)],
                "enum": [{"value": v["value"], "label": bounded(v.get("desc_zh_cn") or v.get("description"), 80)}
                         for v in values[:30] if scalar(v.get("value")) or isinstance(v.get("value"), str)],
                "enum_truncated": len(values) > 30,
                "siid": prop["method"]["siid"], "piid": prop["method"]["piid"],
            })
        for action in spec.get("actions", [])[:100]:
            actions.append({
                "name": bounded(action["name"]), "service": bounded(action.get("service")),
                "description": bounded(action.get("description")),
                "siid": action["method"]["siid"], "aiid": action["method"]["aiid"],
                "in": list(action.get("in", []))[:16], "out": list(action.get("out", []))[:16],
                "parameters_truncated": any(len(action.get(key, [])) > 16 for key in ("in", "out")),
            })
        return {"spec_type": bounded(spec.get("spec_type"), 512),
                "properties": properties, "actions": actions,
                "truncated": len(spec.get("properties", [])) > 150 or len(spec.get("actions", [])) > 100}

    @classmethod
    def _dynamic_safe_read_keys(cls, device: Any) -> list[str]:
        spec = getattr(device, "_miot_spec_metadata", {})
        keys = []
        for prop in spec.get("properties", []):
            short = str(prop.get("short_name", "")).replace("-", "_")
            name = str(prop.get("name", "")).replace("-", "_")
            if (cls._snapshot_key_safe(short) and prop.get("type") in ("bool", "uint", "int", "float")
                    and "r" in prop.get("rw", "") and name not in keys):
                keys.append(name)
            if len(keys) >= 24:
                break
        return keys

    @staticmethod
    def _snapshot_key_safe(key: str) -> bool:
        # Only ordinary environmental/operational scalars; never cache arbitrary
        # strings, camera URLs, account data or vendor diagnostic properties.
        return key in {
            "on", "temperature", "target_temperature", "relative_humidity",
            "humidity", "pm2.5_density", "pm25_density", "co2_density",
            "electric_power", "power_consumption", "battery_level",
            "brightness", "color_temperature", "fan_level", "mode",
            "filter_life_level", "filter_left_time", "filter_used_time",
            "water_level", "cleaning_area", "cleaning_time",
        }

    def _remember_status(self, did: str, device: Any, values: dict, metrics: dict) -> None:
        if not values:
            return
        model = getattr(device, "model", "")
        urn = getattr(device, "spec_type", "")
        if not isinstance(model, str) or not model:
            return
        try:
            urn = validate_urn(urn)
        except SpecError:
            return
        snapshots = getattr(self, "_status_snapshots", None)
        if snapshots is None:
            snapshots = self._status_snapshots = OrderedDict()
        snapshots[did] = {
            "api": self.api, "model": model, "spec_type": urn,
            "captured_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "monotonic": time.monotonic(), "values": dict(values),
        }
        snapshots.move_to_end(did)
        while len(snapshots) > MAX_STATUS_SNAPSHOTS:
            snapshots.popitem(last=False)
        if not metrics:
            return
        history = getattr(self, "_observed_history", None)
        if history is None:
            history = self._observed_history = OrderedDict()
        record = history.get(did)
        if (record is None or record["api"] is not self.api
                or record["model"] != model or record["spec_type"] != urn):
            record = {"api": self.api, "model": model, "spec_type": urn, "points": []}
            history[did] = record
        now = int(time.time())
        points = record["points"]
        points[:] = [row for row in points if now - 30 * 86400 <= row["timestamp"] <= now]
        # Coalesce repeated reads within one minute; do not synthesize data.
        if (points and now // 60 == points[-1]["timestamp"] // 60
                and points[-1]["values"].keys() == metrics.keys()):
            points.pop()
        points.append({"timestamp": now, "values": metrics})
        del points[:-MAX_HISTORY_POINTS]
        history.move_to_end(did)
        while len(history) > 64:
            history.popitem(last=False)

    async def get_observed_history(self, did: str, days: int) -> Dict[str, Any]:
        if type(days) is not int or days not in LOCAL_DAYS:
            raise ValueError("本地历史时间范围无效")
        self._check_idle()
        self._check_api()
        async with self._api_operation():
            record = getattr(self, "_observed_history", {}).get(did)
            if record is None or record["api"] is not self.api:
                return {"source": "observed", "points": [], "metrics": []}
            end = int(time.time())
            points = [{"timestamp": row["timestamp"], "values": dict(row["values"])}
                      for row in record["points"] if end - days * 86400 <= row["timestamp"] <= end]
            return {"source": "observed", "points": points,
                    "metrics": sorted({key for row in points for key in row["values"]})}

    async def get_cloud_energy_history(self, did: str, days: int) -> Dict[str, Any]:
        if type(days) is not int or days not in CLOUD_DAYS:
            raise ValueError("云端历史时间范围无效")
        self._check_idle()
        self._check_api()
        try:
            async with self._api_operation():
                device = await self._run_sync_call(
                    self._prepare_device_sync, did, warn_after=15.0, operation="准备云端统计",
                )
                if getattr(device, "model", "") != CLOUD_ENERGY_MODEL:
                    raise MiHomeControlError("statistics_unsupported")
                spec = getattr(device, "_miot_spec_metadata", {})
                matches = [
                    row for row in spec.get("properties", [])
                    if row.get("short_name") == "power-consumption"
                    and row.get("method") == CLOUD_ENERGY_METHOD
                    and "r" in row.get("rw", "")
                ]
                if len(matches) != 1:
                    raise MiHomeControlError("statistics_schema_mismatch")
                end = int(time.time())
                start = end - days * 86400
                response = await self._run_sync_call(
                    self.api.get_statistics,
                    {"did": did, "key": "7.1", "data_type": "stat_month_v3",
                     "limit": min(8, days // 30 + 2), "time_start": start, "time_end": end},
                    warn_after=15.0, operation="读取云端月度耗电统计",
                )
                try:
                    points = parse_cloud_statistics(response, start, end)
                except ValueError as exc:
                    raise MiHomeControlError("statistics_response_invalid") from exc
                # The documented upstream example doesn't establish the statistic
                # unit or scaling. Preserve the cloud value, not a guessed kWh.
                return {"source": "cloud", "metric": "power_consumption",
                        "granularity": "month", "points": points,
                        "unit": "", "notice": "云端统计原始值；统计单位及倍率尚需实机与米家 App 核对。"}
        except LoginError as exc:
            raise MiHomeAuthError("login_expired") from exc
        except DeviceNotFoundError as exc:
            raise MiHomeControlError("device_not_found") from exc
        except (APIError, RequestException, asyncio.TimeoutError, json.JSONDecodeError) as exc:
            raise MiHomeControlError("statistics_request_failed") from exc

    async def get_status_snapshot(self, did: str) -> Optional[Dict[str, Any]]:
        """Admin-facing, in-memory last observation; never a live LLM result."""
        self._check_idle()
        self._check_api()
        async with self._api_operation():
            snapshots = getattr(self, "_status_snapshots", {})
            snapshot = snapshots.get(did)
            if not snapshot or snapshot["api"] is not self.api:
                return None
            if not 0 <= time.monotonic() - snapshot["monotonic"] <= STATUS_SNAPSHOT_TTL:
                snapshots.pop(did, None)
                return None
            return {"captured_at": snapshot["captured_at"],
                    "states": dict(snapshot["values"]), "is_snapshot": True}

    async def get_device_props(
        self,
        did: str,
        readable_keys: Optional[List[str]] = None,
        *,
        raise_auth_errors: bool = False,
        dynamic_safe: bool = False,
    ) -> Dict[str, Any]:
        self._check_idle()
        self._check_api()
        try:
            async with self._api_operation():
                device = await self._run_sync_call(
                    self._prepare_device_sync,
                    did,
                    warn_after=15.0,
                    operation="准备设备状态读取",
                )

                try:
                    prop_list = getattr(device, "prop_list", {})
                    if not isinstance(prop_list, dict):
                        prop_list = {}
                except Exception as e:
                    logger.debug(
                        f"[MiHome] 读取 prop_list 失败: {type(e).__name__}"
                    )
                    prop_list = {}

                result = {
                    "writable": [],
                    "readable": {},
                    "readable_keys": [],
                }

                exclude_kws = [
                    "fault",
                    "dbg",
                    "heartbeat",
                    "moto",
                    "motor",
                    "crc32",
                    "brand_id",
                    "remote_id",
                    "match_state",
                    "library",
                    "ac_type",
                    "mac",
                    "ip",
                    "user_device_info",
                ]

                seen_writable = set()
                for raw_k, p_info in self._canonical_members(device, "properties", prop_list):
                    norm_k = self._normalize_key(raw_k)
                    if any(bw in norm_k for bw in exclude_kws):
                        continue
                    if norm_k in seen_writable:
                        continue

                    _is_readable, is_writable = self._parse_rw_field(
                        getattr(p_info, "rw", None)
                    )

                    if is_writable:
                        seen_writable.add(norm_k)
                        result["writable"].append(norm_k)

                if dynamic_safe:
                    readable_keys = self._dynamic_safe_read_keys(device)
                if readable_keys:
                    snapshot_values = {}
                    metrics = {}
                    normalized_targets = list(
                        dict.fromkeys(self._normalize_key(k) for k in readable_keys if k)
                    )
                    requests = []
                    request_meta = []
                    for norm_k in normalized_targets:
                        prop_info = prop_list.get(norm_k)
                        if prop_info is None:
                            prop_info = prop_list.get(norm_k.replace("_", "-"))

                        is_readable, _is_writable = self._parse_rw_field(
                            getattr(prop_info, "rw", None)
                        )
                        method = dict(getattr(prop_info, "method", {}) or {})
                        if (
                            not is_readable
                            or "siid" not in method
                            or "piid" not in method
                        ):
                            result["readable_keys"].append(norm_k)
                            continue

                        method["did"] = did
                        requests.append(method)
                        request_meta.append((norm_k, prop_info, method))

                    if requests:
                        response = await self._run_sync_call(
                            self.api.get_devices_prop,
                            requests,
                            warn_after=15.0,
                            operation="批量读取设备状态",
                        )
                        response_items = (
                            response if isinstance(response, list) else [response]
                        )
                        response_map = {
                            (
                                str(item.get("did", did)),
                                item.get("siid"),
                                item.get("piid"),
                            ): item
                            for item in response_items
                            if isinstance(item, dict)
                        }

                        for norm_k, prop_info, method in request_meta:
                            item = response_map.get(
                                (
                                    str(method["did"]),
                                    method["siid"],
                                    method["piid"],
                                )
                            )
                            if (
                                not isinstance(item, dict)
                                or self._response_code(item) != 0
                                or item.get("value") is None
                            ):
                                result["readable_keys"].append(norm_k)
                                continue

                            if dynamic_safe and (
                                type(item["value"]) not in (bool, int, float)
                                or (type(item["value"]) is float and not math.isfinite(item["value"]))
                            ):
                                result["readable_keys"].append(norm_k)
                                continue

                            try:
                                result["readable"][norm_k] = self._format_readable_value(
                                    device, norm_k, prop_info, item["value"],
                                )
                                raw_value = item["value"]
                                short_name = self._normalize_key(getattr(prop_info, "short_name", norm_k))
                                if (self._snapshot_key_safe(short_name)
                                        and type(raw_value) in (bool, int, float)
                                        and (type(raw_value) is not float or math.isfinite(raw_value))):
                                    snapshot_values[norm_k] = result["readable"][norm_k]
                                    if short_name in LOCAL_METRICS:
                                        metrics[norm_k] = result["readable"][norm_k]
                            except (TypeError, ValueError, OverflowError):
                                result["readable_keys"].append(norm_k)

                    self._remember_status(did, device, snapshot_values, metrics)
                    return result

                return result

        except (asyncio.TimeoutError, RequestsTimeout):
            return {"__error__": "请求超时 (设备离线或深度休眠)"}
        except DeviceNotFoundError:
            return {
                "__error__": (
                    "云端设备列表中未找到该设备，请重新同步设备并检查别名或 DID"
                )
            }
        except MiHomeDeviceDirectoryError as exc:
            return {"__error__": str(exc)}
        except MiHomeSpecError as exc:
            return {"__error__": str(exc)}
        except DeviceGetError:
            return {"__error__": "设备拒绝读取状态"}
        except (LoginError, MiHomeAuthError) as exc:
            if raise_auth_errors:
                if isinstance(exc, MiHomeAuthError):
                    raise
                raise MiHomeAuthError("login_expired") from exc
            return {"__error__": "鉴权失效"}
        except json.JSONDecodeError:
            return {"__error__": "米家云端没有返回有效数据，请稍后重试"}
        except RequestException:
            return {"__error__": "网络异常，请稍后重试"}
        except APIError:
            return {"__error__": "米家云端接口异常，请稍后重试"}
        except KeyError:
            return {"__error__": "云端响应结构异常，请稍后重试"}
        except Exception as e:
            return {"__error__": f"接口异常:{type(e).__name__}"}

    async def control_power(
        self,
        did: str,
        is_on: bool,
        device_name: str = "",
    ) -> ControlOutcome:
        return await self.set_property(did, None, is_on, device_name)

    @staticmethod
    def _check_expected_device(device: Any, expected_model: str | None) -> None:
        if expected_model is not None and (
            not expected_model or getattr(device, "model", None) != expected_model
        ):
            raise MiHomeControlError("device_model_changed")

    async def preflight_properties(self, did: str, operations: list[dict], *,
                                   expected_model: str) -> list[PreparedProperty]:
        """Validate the entire batch against the live schema before any write."""
        self._check_idle()
        self._check_api()
        async with self._api_operation():
            device = await self._run_sync_call(self._prepare_device_sync, did,
                                               warn_after=15.0, operation="校验控制批次")
            self._check_expected_device(device, expected_model)
            seen = set()
            plans = []
            for item in operations:
                method = self._build_property_method(device, did, item["property"], item["value"])
                identity = (method["siid"], method["piid"])
                if identity in seen:
                    raise MiHomeControlError("duplicate_property_identity")
                seen.add(identity)
                plans.append(PreparedProperty(
                    self.api, getattr(self, "_login_generation", 0),
                    getattr(device, "_miot_spec_metadata", None), method,
                ))
            return plans

    def _verified_property_method(self, device: Any, did: str, prop: str, value: Any,
                                  plan: PreparedProperty | None) -> dict:
        if plan is not None and (
            plan.api is not self.api
            or plan.generation != getattr(self, "_login_generation", 0)
            or plan.spec is not getattr(device, "_miot_spec_metadata", None)
        ):
            raise MiHomeControlError("control_target_changed")
        method = self._build_property_method(device, did, prop, value)
        if plan is not None and plan.request != method:
            raise MiHomeControlError("control_target_changed")
        return method

    async def verify_property_state(self, did: str, prop: str, value: Any, *, expected_model: str,
                                    prepared: PreparedProperty | None = None, authorization_guard=None) -> str:
        results = await self.verify_property_states(
            did, [(prop, value, prepared)], expected_model=expected_model,
            authorization_guard=authorization_guard,
        )
        return results[0]

    async def verify_property_states(
        self, did: str, properties: list[tuple[str, Any, PreparedProperty | None]],
        *, expected_model: str | None, authorization_guard=None,
    ) -> list[str]:
        """Read the final state of a batch without retrying writes or disclosing values."""
        results = ["unavailable"] * len(properties)
        self._check_idle()
        self._check_api()
        async with self._api_operation():
            if authorization_guard is not None and not authorization_guard():
                return results
            device = await self._run_sync_call(self._prepare_device_sync, did,
                                               warn_after=15.0, operation="准备状态复核")
            self._check_expected_device(device, expected_model)
            checks = []
            for index, (prop, value, prepared) in enumerate(properties):
                method = self._verified_property_method(device, did, prop, value, prepared)
                readable, _ = self._parse_rw_field(getattr(device.prop_list[prop], "rw", None))
                if readable:
                    expected = method.pop("value")
                    checks.append((index, method, expected))
            if not checks or (authorization_guard is not None and not authorization_guard()):
                return results
            response = await self._run_sync_call(
                self.api.get_devices_prop, [method for _, method, _ in checks],
                warn_after=15.0, operation="复核属性状态",
            )
            if authorization_guard is not None and not authorization_guard():
                return results
            items = response if isinstance(response, list) else [response]
            for index, method, expected in checks:
                matches = [item for item in items if isinstance(item, dict)
                           and self._response_code(item) == 0
                           and method.keys() <= item.keys() and self._matches_control_target(item, method)]
                if len(matches) != 1 or matches[0].get("value") is None:
                    continue
                actual = matches[0]["value"]
                if type(expected) is bool or type(actual) is bool:
                    same = type(actual) is type(expected) and actual == expected
                else:
                    same = actual == expected
                results[index] = "matched" if same else "different"
            return results

    async def set_property(
        self,
        did: str,
        prop: str | None,
        value: Any,
        device_name: str = "",
        *, expected_model: str | None = None, authorization_guard=None,
        prepared: PreparedProperty | None = None,
    ) -> ControlOutcome:
        outcome, _, _ = await self._write_property(
            did, prop, value, device_name, expected_model=expected_model,
            authorization_guard=authorization_guard, prepared=prepared,
        )
        return outcome

    async def set_property_reviewed(
        self, did: str, prop: str | None, value: Any, device_name: str, *,
        expected_model: str | None, authorization_guard: Callable[[], bool],
    ) -> tuple[ControlOutcome, str]:
        """Chat controls resolve primary power once, then check that exact target."""
        outcome, resolved, plan = await self._write_property(
            did, prop, value, device_name, expected_model=expected_model,
            authorization_guard=authorization_guard, prepared=None, review_unknown=True,
        )
        [state] = await review_states(
            self, did, [(resolved, value, plan)], expected_model=expected_model,
            authorized=authorization_guard,
        )
        return outcome, state

    async def _write_property(
        self, did: str, prop: str | None, value: Any, device_name: str, *,
        expected_model: str | None, authorization_guard, prepared: PreparedProperty | None,
        review_unknown: bool = False,
    ) -> tuple[ControlOutcome, str, PreparedProperty]:
        """Write a verified property, or resolve the main power property inside the API lock."""
        self._check_idle()
        self._check_api()
        try:
            async with self._api_operation():
                logger.info(
                    f"[MiHome] 执行属性控制: {device_name or '未命名设备'}"
                    f" -> property={prop or '主电源'}"
                )
                device = await self._run_sync_call(
                    self._prepare_device_sync,
                    did,
                    warn_after=15.0,
                    operation="准备属性控制",
                )
                self._check_expected_device(device, expected_model)
                if prop is None:
                    spec = device._miot_spec_metadata
                    prop = primary_power_property(device.model, device.spec_type, spec["properties"])
                    if prop is None or prop not in device.prop_list:
                        raise MiHomeControlError("power_property_unavailable")
                method = self._verified_property_method(
                    device,
                    did,
                    prop,
                    value,
                    prepared,
                )
                if authorization_guard is not None and not authorization_guard():
                    raise MiHomeControlError("control_permission_changed")
                plan = prepared or PreparedProperty(
                    self.api, getattr(self, "_login_generation", 0),
                    getattr(device, "_miot_spec_metadata", None), dict(method),
                )
                try:
                    outcome, _ = await self._send_control(
                        self.api.set_devices_prop, method, device_name or did, f"属性 · {prop}",
                        receipt=plan.receipt,
                    )
                except MiHomeControlError as exc:
                    if not review_unknown or str(exc) != "operation_outcome_unknown":
                        raise
                    outcome = ControlOutcome.UNKNOWN
                return outcome, prop, plan
        except Exception as e:
            self._handle_control_exception(e, device_name or did)

    async def run_action(
        self,
        did: str,
        action: str,
        device_name: str = "",
        *, expected_model: str | None = None, authorization_guard=None,
    ) -> ControlOutcome:
        self._check_idle()
        self._check_api()
        try:
            async with self._api_operation():
                logger.info(
                    f"[MiHome] 执行动作控制: {device_name or '未命名设备'}"
                    f" -> action={action}"
                )
                device = await self._run_sync_call(
                    self._prepare_device_sync,
                    did,
                    warn_after=15.0,
                    operation="准备动作控制",
                )
                self._check_expected_device(device, expected_model)
                method = self._build_action_method(device, did, action)
                definition = self._action_definition(device, method)
                if definition and definition.get("in"):
                    raise MiHomeControlError("action_requires_parameters")
                if authorization_guard is not None and not authorization_guard():
                    raise MiHomeControlError("control_permission_changed")
                outcome, _ = await self._send_control(
                    self.api.run_action, method, device_name or did, f"动作 · {action}",
                )
                return outcome
        except Exception as e:
            self._handle_control_exception(e, device_name or did)

    async def run_action_with_in(
        self,
        did: str,
        action: str,
        in_params: List[Dict[str, Any]],
        device_name: str = "",
        *, expected_model: str | None = None, authorization_guard=None,
    ) -> ControlOutcome:
        """按 MIoT ``in`` 数组执行已验证过参数结构的动作。"""

        self._check_idle()
        self._check_api()
        try:
            async with self._api_operation():
                logger.info(
                    f"[MiHome] 执行带参动作: {device_name or '未命名设备'}"
                    f" -> action={action}, parameter_count={len(in_params)}"
                )
                device = await self._run_sync_call(
                    self._prepare_device_sync,
                    did,
                    warn_after=15.0,
                    operation="准备带参动作",
                )
                self._check_expected_device(device, expected_model)
                method = self._build_action_method(device, did, action)
                if authorization_guard is not None and not authorization_guard():
                    raise MiHomeControlError("control_permission_changed")
                # Normalize the existing Tool's legacy PIID/value argument to v5's
                # documented single-text input; also identify qualified aliases.
                definition = self._action_definition(device, method)
                is_broadcast = action == "play-text" or (
                    definition and definition.get("short_name") == "play-text"
                )
                if is_broadcast:
                    verified = self._verified_broadcast_method(device, did)
                    if (method != verified or len(in_params) != 1
                            or not isinstance(in_params[0], dict) or set(in_params[0]) != {"piid", "value"}
                            or type(in_params[0]["piid"]) is not int or in_params[0]["piid"] != 1):
                        raise MiHomeControlError("speaker_schema_mismatch")
                    message = validate_broadcast(in_params[0].get("value"))
                    self._reserve_broadcast(did)
                    method["in"] = [message]
                else:
                    expected = definition.get("in", []) if definition else []
                    if (not isinstance(in_params, list) or len(in_params) != len(expected)
                            or any(not isinstance(item, dict) or set(item) != {"piid", "value"}
                                   or type(item["piid"]) is not int or item["piid"] != piid
                                   for piid, item in zip(expected, in_params))):
                        raise MiHomeControlError("action_signature_mismatch")
                    inputs = {prop.method["piid"]: prop for prop in device.prop_list.values()
                              if prop.method["siid"] == method["siid"]}
                    if any(piid not in inputs for piid in expected):
                        raise MiHomeControlError("action_signature_mismatch")
                    # The SDK forwards the MIoT request. The input spec gives the positional order.
                    method["in"] = [
                        self._coerce_property_value(inputs[item["piid"]], item["value"])
                        for item in in_params
                    ]
                outcome, _ = await self._send_control(
                    self.api.run_action, method, device_name or did, f"动作 · {action}",
                )
                return outcome
        except Exception as e:
            self._handle_control_exception(e, device_name or did)

    @staticmethod
    def _verified_broadcast_method(device: Any, did: str) -> dict:
        if getattr(device, "model", None) != SPEAKER_MODEL:
            raise MiHomeControlError("speaker_unsupported_model")
        spec = getattr(device, "_miot_spec_metadata", {})
        actions = [row for row in spec.get("actions", []) if row.get("short_name") == "play-text"]
        if len(actions) != 1:
            raise MiHomeControlError("speaker_schema_mismatch")
        action = actions[0]
        method = action.get("method", {})
        if (action.get("in") != [1] or action.get("service") != "intelligent-speaker"
                or method != {"siid": 7, "aiid": 3}):
            raise MiHomeControlError("speaker_schema_mismatch")
        properties = [
            prop for prop in spec.get("properties", [])
            if prop.get("method") == {"siid": method.get("siid"), "piid": 1}
            and prop.get("type") == "string" and prop.get("short_name") == "text-content"
            and prop.get("service") == "intelligent-speaker"
        ]
        if len(properties) != 1:
            raise MiHomeControlError("speaker_schema_mismatch")
        return {"did": did, "siid": method["siid"], "aiid": method["aiid"]}

    def _reserve_broadcast(self, did: str) -> None:
        now = time.monotonic()
        cooldowns = getattr(self, "_broadcast_cooldowns", None)
        if cooldowns is None:
            cooldowns = self._broadcast_cooldowns = {}
        for key, stamp in list(cooldowns.items()):
            if now - stamp >= BROADCAST_COOLDOWN:
                cooldowns.pop(key, None)
        if did in cooldowns or len(cooldowns) >= 128:
            raise MiHomeControlError("speaker_rate_limited")
        cooldowns[did] = now

    async def broadcast_text(self, did: str, text: str, device_name: str = "", *,
                             authorization_guard=None) -> ControlOutcome:
        """Only the verified play-text action, never execute-text-directive."""
        text = validate_broadcast(text)
        self._check_idle()
        self._check_api()
        try:
            async with self._api_operation():
                device = await self._run_sync_call(
                    self._prepare_device_sync, did, warn_after=15.0, operation="准备文本播报",
                )
                method = self._verified_broadcast_method(device, did)
                if authorization_guard is not None and not authorization_guard():
                    raise MiHomeControlError("control_permission_changed")
                self._reserve_broadcast(did)
                # Upstream v5 speaker_play uses a plain single string in MIoT in.
                method["in"] = [text]
                outcome, _ = await self._send_control(
                    self.api.run_action, method, device_name or did, "文本播报",
                )
                return outcome
        except Exception as exc:
            self._handle_control_exception(exc, device_name or did)

    async def set_camera_hls_stream(
        self,
        did: str,
        start: bool,
        device_name: str,
    ) -> Optional[str]:
        """管理已适配摄像头的 HLS 流，启动时返回临时播放地址。"""

        self._check_idle()
        self._check_api()
        try:
            async with self._api_operation():
                device = await self._run_sync_call(
                    self._prepare_device_sync,
                    did,
                    warn_after=15.0,
                    operation="准备摄像头取流",
                )
                if getattr(device, "model", None) != CAMERA_HLS_MODEL:
                    raise MiHomeControlError("camera_stream_unsupported_model")

                action = (
                    "start-hls-stream"
                    if start
                    else "camera-stream-for-google-home-stop-stream"
                )
                try:
                    method = self._build_action_method(device, did, action)
                except MiHomeControlError as exc:
                    raise MiHomeControlError("camera_stream_schema_mismatch") from exc
                if (method.get("siid"), method.get("aiid")) != (4, 1 if start else 2):
                    raise MiHomeControlError("camera_stream_schema_mismatch")
                definition = self._action_definition(device, method)
                if definition is not None and definition.get("in") != ([2] if start else []):
                    raise MiHomeControlError("camera_stream_schema_mismatch")
                if start:
                    method["in"] = [1]
                outcome, response = await self._send_control(
                    self.api.run_action, method, device_name, "启动取流" if start else "停止取流",
                )
                if not isinstance(response, dict) or not outcome:
                    raise MiHomeControlError("camera_stream_unconfirmed")
                return self._read_camera_hls_url(response) if start else None
        except Exception as e:
            self._handle_control_exception(e, device_name)

    def _handle_scene_exception(self, e: Exception, scene_name: str):
        if isinstance(e, (MiHomeAuthError, MiHomeCredentialStorageError)):
            raise e
        if isinstance(e, asyncio.TimeoutError):
            self.data_manager.update_state(last_scene_error="场景执行超时", last_scene_name=scene_name)
            raise MiHomeClientError("执行场景超时，请检查网络") from e
        elif isinstance(e, json.JSONDecodeError):
            self.data_manager.update_state(
                last_scene_error="米家云端返回的数据无效",
                last_scene_name=scene_name,
            )
            raise MiHomeSceneError("cloud_no_response") from e
        elif isinstance(e, LoginError):
            self.data_manager.update_state(last_scene_error="鉴权过期", last_scene_name=scene_name)
            raise MiHomeAuthError("login_expired") from e
        elif isinstance(e, APIError):
            self.data_manager.update_state(last_scene_error="云端拒绝", last_scene_name=scene_name)
            raise MiHomeClientError("cloud_api_error") from e
        elif isinstance(e, SSLError):
            self.data_manager.update_state(last_scene_error="SSL 通信异常", last_scene_name=scene_name)
            raise MiHomeClientError("ssl_error") from e
        elif isinstance(e, RequestException):
            self.data_manager.update_state(last_scene_error=f"网络异常: {type(e).__name__}", last_scene_name=scene_name)
            raise MiHomeClientError(f"网络请求失败: {type(e).__name__}") from e
        elif isinstance(e, MiHomeSceneError):
            self.data_manager.update_state(
                last_scene_error=str(e),
                last_scene_name=scene_name,
            )
            raise
        else:
            logger.error(f"[MiHome] 场景异常: type={type(e).__name__}")
            self.data_manager.update_state(
                last_scene_error=f"内部错误: {type(e).__name__}",
                last_scene_name=scene_name,
            )
            raise MiHomeSceneError("internal_error") from e

    def _handle_control_exception(self, error: Exception, device_name: str):
        if isinstance(error, (MiHomeAuthError, MiHomeCredentialStorageError)):
            raise error
        if isinstance(error, MiHomeControlError):
            reason = str(error)
            if reason in {"operation_outcome_unknown", "camera_stream_unconfirmed"}:
                # The request already recorded its uncertain outcome.
                raise error
            if reason == "camera_stream_invalid_url":
                self._record_control(device_name, ControlOutcome.CONFIRMED, reason)
                raise error
            self._record_control(device_name, "failed", reason)
            raise error
        if isinstance(error, MiHomeSpecError):
            self._record_control(device_name, "failed", str(error))
            raise error
        if isinstance(error, LoginError):
            message, public_error = "鉴权过期", MiHomeAuthError("login_expired")
        elif isinstance(error, DeviceNotFoundError):
            message, public_error = "DID 不存在", MiHomeControlError("device_not_found")
        elif isinstance(error, MiHomeDeviceDirectoryError):
            message, public_error = "设备目录响应异常", MiHomeControlError("device_directory_error")
        elif isinstance(error, (DeviceSetError, DeviceActionError)):
            message, public_error = "设备拒绝", MiHomeControlError("device_rejected")
        elif isinstance(error, APIError):
            message, public_error = "云端拒绝", MiHomeClientError("cloud_api_error")
        elif isinstance(error, asyncio.TimeoutError):
            message = "准备控制请求超时"
            public_error = MiHomeClientError(message)
        elif isinstance(error, RequestException):
            message = f"网络请求失败: {type(error).__name__}"
            public_error = MiHomeClientError(message)
        elif isinstance(error, json.JSONDecodeError):
            message, public_error = "米家云端返回的数据无效", MiHomeControlError("cloud_no_response")
        elif isinstance(error, ValueError):
            message, public_error = "参数或设备能力不匹配", MiHomeControlError("invalid_value_or_capability")
        else:
            logger.error(f"[MiHome] 控制异常: type={type(error).__name__}")
            message, public_error = "内部错误", MiHomeControlError("internal_error")
        self._record_control(device_name, "failed", message)
        raise public_error from error

    async def terminate(self):
        async with self._api_lock:
            stopped = await self._stop_login_process_locked()
            if not stopped:
                self._login_status = LOGIN_RUNNING
                logger.error("[MiHome] 插件终止时登录进程仍在运行")
                return
            self._login_generation = getattr(self, "_login_generation", 0) + 1
            self._login_status = LOGIN_IDLE
            self._close_session(getattr(self.api, "session", None))
            self._clear_prepared_device_cache()
            self._status_snapshots = OrderedDict()
            self._observed_history = OrderedDict()
            self._broadcast_cooldowns = {}
            self.api = None
            self._activity = Activity()
