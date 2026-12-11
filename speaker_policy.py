"""Independent opt-in text-broadcast policy, with no command forwarding."""
from __future__ import annotations

import re
from typing import Any

SPEAKER_MODEL = "xiaomi.wifispeaker.oh2p"
MAX_BROADCAST_LENGTH = 500
MAX_BROADCAST_DEVICES = 128
BROADCAST_COOLDOWN = 10.0
_DID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def speaker_settings(config: Any) -> dict:
    raw = config.get("speaker_tool", {})
    if not isinstance(raw, dict):
        raw = {}
    allowed = raw.get("allowed_devices", [])
    if not isinstance(allowed, list):
        allowed = []
    allowed = list(dict.fromkeys(
        did for did in allowed if isinstance(did, str) and _DID.fullmatch(did)
    ))[:MAX_BROADCAST_DEVICES]
    account = raw.get("account")
    if not isinstance(account, str) or not re.fullmatch(r"[0-9a-f]{64}", account):
        account = ""
    return {"enable": raw.get("enable") is True, "allowed_devices": allowed, "account": account}


def speaker_allowed(config: Any, did: str, model: str, account: str) -> bool:
    settings = speaker_settings(config)
    return (bool(account) and account == settings["account"]
            and settings["enable"] and model == SPEAKER_MODEL
            and did in settings["allowed_devices"])


def validate_broadcast(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("播报内容必须是文本")
    value = value.strip()
    if not value or len(value) > MAX_BROADCAST_LENGTH or _CONTROL.search(value):
        raise ValueError("播报内容须为 1–500 字的单行纯文本")
    return value


def broadcast_failure(reason: str) -> tuple[int, str]:
    if reason == "device_rejected" or reason.startswith("cloud_rejected:"):
        return 502, "米家云端或设备拒绝了播报请求。"
    return {
        "speaker_rate_limited": (429, "同一音箱至少间隔 10 秒。"),
        "speaker_schema_mismatch": (422, "音箱实时规格未通过校验，播报未下发。"),
        "speaker_unsupported_model": (422, "当前型号未适配独立播报，播报未下发。"),
        "control_permission_changed": (409, "播报授权或设备绑定已变更，播报未下发。"),
        "device_not_found": (404, "云端设备列表中未找到该音箱，播报未下发。"),
        "device_directory_error": (502, "云端设备列表读取失败，播报未下发。"),
    }.get(reason, (502, "播报结果未知，请先核对设备状态。"))
