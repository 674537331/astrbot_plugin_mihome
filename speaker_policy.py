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
