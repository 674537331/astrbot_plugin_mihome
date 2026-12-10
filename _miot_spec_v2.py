"""MIoT v2 public-spec adapter.

Independent of authentication and physical control. This module deliberately
does not grant permissions or infer a missing device URN from a short model.
"""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from typing import Any

SPEC_VERSION = 2
SPEC_URL = "https://miot-spec.org/miot-spec-v2/instance"
_URN = re.compile(
    r"urn:miot-spec-v2:device:[a-zA-Z0-9][a-zA-Z0-9-]*:"
    r"[0-9a-fA-F]{8}:[a-zA-Z0-9][a-zA-Z0-9._-]*:[0-9]+"
    r"(?::[a-zA-Z0-9][a-zA-Z0-9._-]*)*"
)
_SHORT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]*")
_NUMERIC = re.compile(r"(u?int)(?:8|16|32|64)?")

class SpecError(ValueError):
    """A missing, mismatched or malformed public specification."""


def validate_urn(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 512 or not _URN.fullmatch(value):
        raise SpecError("Invalid device specification URN")
    return value


def cache_filename(urn: str) -> str:
    """Bounded, collision-resistant filename; separate from model caches."""
    return "miot-v2-" + hashlib.sha256(validate_urn(urn).encode("utf-8")).hexdigest() + ".json"


def device_type(urn: str) -> str:
    return validate_urn(urn).split(":")[3]


def _short(value: Any, kind: str) -> str:
    if not isinstance(value, str):
        raise SpecError("Invalid specification member type")
    parts = value.split(":")
    if (len(parts) < 5 or parts[:3] != ["urn", "miot-spec-v2", kind]
            or not _SHORT.fullmatch(parts[3])):
        raise SpecError("Invalid specification member type")
    return parts[3]


def _iid(value: Any) -> int:
    if type(value) is not int or value <= 0:
        raise SpecError("Invalid specification member ID")
    return value


def _rows(container: dict, key: str) -> list[dict]:
    rows = container.get(key, [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise SpecError("Invalid specification member list")
    return rows


def _description(row: dict) -> str:
    parts = [row.get("description"), row.get("comment")]
    return " / ".join(str(x).strip() for x in parts if isinstance(x, str) and x.strip())


def _name_members(rows: list[dict], iid_key: str) -> None:
    """Stable names; duplicate short names never silently pick the first."""
    counts = Counter(row["short_name"] for row in rows)
    for row in rows:
        name = row["short_name"]
        if counts[name] > 1:
            name = f"{name}-{row['method']['siid']}"
        row["name"] = name
    counts = Counter(row["name"] for row in rows)
    for row in rows:
        if counts[row["name"]] > 1:
            row["name"] = f"{row['name']}-{row['method'][iid_key]}"
    # Literal short names can collide with generated names.
    if len({row["name"] for row in rows}) != len(rows):
        raise SpecError("Ambiguous specification member names")


def valid_property_metadata(row: dict) -> bool:
    """Validate metadata from both official JSON and persisted normalized caches."""
    range_ = row.get("range")
    if range_ is not None:
        if (not isinstance(range_, list) or len(range_) not in (2, 3)
                or any(type(x) not in (int, float) or not math.isfinite(x) for x in range_)
                or range_[0] > range_[1] or (len(range_) == 3 and range_[2] < 0)):
            return False
    unit = row.get("unit")
    if unit is not None and (not isinstance(unit, str) or len(unit) > 64 or any(ord(x) < 32 for x in unit)):
        return False
    values = row.get("value-list")
    if values is not None:
        if not isinstance(values, list):
            return False
        for item in values:
            if not isinstance(item, dict) or "value" not in item:
                return False
            value = item["value"]
            if type(value) not in (bool, int, float, str) or (type(value) is float and not math.isfinite(value)):
                return False
            if isinstance(value, str) and len(value) > 512:
                return False
    return True


def normalize_spec(urn: str, document: Any) -> dict:
    """Normalize an official JSON response while retaining action and unit metadata.

    Only exact response identity is accepted. No device writes occur here.
    """
    urn = validate_urn(urn)
    if not isinstance(document, dict) or document.get("type") != urn:
        raise SpecError("Specification identity mismatch")
    if not isinstance(document.get("services"), list):
        raise SpecError("Missing specification services")
    properties: list[dict] = []
    actions: list[dict] = []
    seen_services: set[int] = set()
    for service in _rows(document, "services"):
        siid = _iid(service.get("iid"))
        if siid in seen_services:
            raise SpecError("Duplicate service ID")
        seen_services.add(siid)
        service_name = _short(service.get("type"), "service")
        if service_name == "device-information":
            continue
        seen_props: set[int] = set()
        for prop in _rows(service, "properties"):
            piid = _iid(prop.get("iid"))
            if piid in seen_props:
                raise SpecError("Duplicate property ID")
            seen_props.add(piid)
            short = _short(prop.get("type"), "property")
            fmt = prop.get("format")
            if not isinstance(fmt, str):
                raise SpecError("Invalid property format")
            numeric = _NUMERIC.fullmatch(fmt)
            prop_type = numeric.group(1) if numeric else fmt
            access = prop.get("access", [])
            if not isinstance(access, list) or any(not isinstance(x, str) for x in access):
                raise SpecError("Invalid property access")
            values = _rows(prop, "value-list")
            if any("value" not in x for x in values):
                raise SpecError("Invalid property enum")
            value_list = [
                {"value": x["value"], "description": str(x.get("description", "")),
                 **({"desc_zh_cn": x["comment"]} if isinstance(x.get("comment"), str) else {})}
                for x in values
            ]
            properties.append({
                "name": short, "short_name": short, "service": service_name,
                "description": _description(prop), "type": prop_type,
                "rw": ("r" if "read" in access else "") + ("w" if "write" in access else ""),
                "range": prop.get("value-range"), "value-list": value_list or None,
                "unit": prop.get("unit"), "method": {"siid": siid, "piid": piid},
            })
        seen_actions: set[int] = set()
        for action in _rows(service, "actions"):
            aiid = _iid(action.get("iid"))
            if aiid in seen_actions:
                raise SpecError("Duplicate action ID")
            seen_actions.add(aiid)
            short = _short(action.get("type"), "action")
            inputs, outputs = action.get("in", []), action.get("out", [])
            if (not isinstance(inputs, list) or not isinstance(outputs, list)
                    or any(type(x) is not int or x <= 0 for x in inputs + outputs)):
                raise SpecError("Invalid action signature")
            actions.append({
                "name": short, "short_name": short, "service": service_name,
                "description": _description(action), "in": inputs, "out": outputs,
                "method": {"siid": siid, "aiid": aiid},
            })
    if any(not valid_property_metadata(row) for row in properties):
        raise SpecError("Invalid property metadata")
    _name_members(properties, "piid")
    _name_members(actions, "aiid")
    return {"version": SPEC_VERSION, "spec_type": urn,
            "name": _description(document), "properties": properties, "actions": actions}


def resolve_member(rows: list[dict], name: str, *, expected_method: dict | None = None) -> dict:
    """Resolve a canonical or service-qualified name, never guess an ambiguous one.

    An existing trusted profile may supply an expected method for a legacy short
    name. A name and expected method must both match; IDs alone are insufficient.
    """
    key = name.replace("_", "-")
    matches = [
        row for row in rows
        if key in (row["name"], row["short_name"], f"{row['service']}-{row['short_name']}")
        and (expected_method is None or row["method"] == expected_method)
    ]
    if len(matches) != 1:
        raise SpecError("Missing or ambiguous specification member")
    return matches[0]


def service_qualified_aliases(rows: list[dict]) -> dict[str, str]:
    """Recover legacy service-prefixed names only when uniquely resolvable.

    The ambiguous bare short name stays unavailable. Never overwrite a
    canonical key, including a real short name that happens to look prefixed.
    """
    canonical = {row["name"] for row in rows}
    qualified = Counter(f"{row['service']}-{row['short_name']}" for row in rows)
    return {
        key: row["name"]
        for row in rows
        if (key := f"{row['service']}-{row['short_name']}") not in canonical
        and qualified[key] == 1
    }


def denied_action_name(action: Any) -> bool:
    """Deny cross-device actions, including v2 qualified and disambiguated aliases."""
    name = str(action or "").strip().lower().replace("_", "-")
    return re.search(r"(?:^|-)(?:execute-text-directive|tv-switchon)(?:-\d+){0,2}$", name) is not None


def verified_legacy_properties(model: str, rows: list[dict]) -> dict[str, str]:
    """Known OH2P identities from the public model specification, never first-match."""
    if model != "xiaomi.wifispeaker.oh2p":
        return {}
    result = {}
    for alias, service, siid, piid in (
        ("mute", "speaker", 2, 2),
        ("microphone-mute", "microphone", 4, 1),
    ):
        matches = [row for row in rows if row.get("short_name") == "mute"
                   and row.get("service") == service and row.get("type") == "bool"
                   and row.get("method") == {"siid": siid, "piid": piid}]
        if len(matches) == 1:
            result[alias] = matches[0]["name"]
    return result
