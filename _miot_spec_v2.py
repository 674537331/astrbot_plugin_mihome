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

# Cache schema version. The upstream protocol remains MIoT v2.
SPEC_VERSION = 3
SPEC_URL = "https://miot-spec.org/miot-spec-v2/instance"
_URN = re.compile(
    r"urn:miot-spec-v2:device:[a-zA-Z0-9][a-zA-Z0-9-]*:"
    r"[0-9a-fA-F]{8}:[a-zA-Z0-9][a-zA-Z0-9._-]*:[0-9]+"
    r"(?::[a-zA-Z0-9][a-zA-Z0-9._-]*)*"
)
_SHORT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
_MEMBER_NAMESPACE = re.compile(r"(?:miot-spec-v2|[a-zA-Z0-9][a-zA-Z0-9._-]*-spec)")
_TYPE_ID = re.compile(r"[0-9a-fA-F]{8}")
_NUMERIC = re.compile(r"(u?int)(8|16|32|64)?")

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
    # The official API also returns manufacturer members inside standard devices.
    if not isinstance(value, str) or len(value) > 512:
        raise SpecError("Invalid specification member type")
    parts = value.split(":")
    if (len(parts) < 5 or parts[0] != "urn" or parts[2] != kind
            or not _MEMBER_NAMESPACE.fullmatch(parts[1])
            or not _SHORT.fullmatch(parts[3]) or not _TYPE_ID.fullmatch(parts[4])
            or any(not _SHORT.fullmatch(part) for part in parts[5:])):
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
    if len({_key(row["name"]) for row in rows}) != len(rows):
        raise SpecError("Ambiguous specification member names")


def _key(name: str) -> str:
    return name.lower().replace("_", "-")


def property_type(fmt: str) -> str:
    numeric = _NUMERIC.fullmatch(fmt)
    return numeric.group(1) if numeric else fmt


def integer_bounds(fmt: str) -> tuple[int, int] | None:
    match = _NUMERIC.fullmatch(fmt)
    if match is None or match[2] is None:
        return None
    signed = match[1] == "int"
    bits = int(match[2])
    return (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)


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
                "type_urn": prop["type"], "service_urn": service["type"],
                "description": _description(prop), "type": property_type(fmt), "format": fmt,
                "access": access,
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
                "type_urn": action["type"], "service_urn": service["type"],
                "description": _description(action), "in": inputs, "out": outputs,
                "method": {"siid": siid, "aiid": aiid},
            })
    _name_members(properties, "piid")
    _name_members(actions, "aiid")
    spec = {"version": SPEC_VERSION, "spec_type": urn,
            "name": _description(document), "properties": properties, "actions": actions}
    validate_spec(spec, urn)
    return spec


def validate_spec(spec: Any, urn: str) -> None:
    """Apply the same identity and shape checks to new and cached specifications."""
    if (not isinstance(spec, dict) or spec.get("version") != SPEC_VERSION
            or spec.get("spec_type") != validate_urn(urn)
            or not isinstance(spec.get("name"), str)):
        raise SpecError("Invalid normalized specification identity")
    prop_ids: dict[int, set[int]] = {}
    services: dict[int, str] = {}
    for field, kind, iid_key in (("properties", "property", "piid"), ("actions", "action", "aiid")):
        names: set[str] = set()
        ids: set[tuple[int, int]] = set()
        for row in _rows(spec, field):
            name = row.get("name")
            method = row.get("method")
            if (not isinstance(name, str) or not _SHORT.fullmatch(name) or _key(name) in names
                    or not isinstance(row.get("description"), str)
                    or row.get("short_name") != _short(row.get("type_urn"), kind)
                    or row.get("service") != _short(row.get("service_urn"), "service")
                    or not isinstance(method, dict) or set(method) != {"siid", iid_key}):
                raise SpecError("Invalid normalized specification member")
            siid, iid = _iid(method["siid"]), _iid(method[iid_key])
            if (siid, iid) in ids or services.setdefault(siid, row["service_urn"]) != row["service_urn"]:
                raise SpecError("Conflicting specification member ID")
            names.add(_key(name))
            ids.add((siid, iid))
            if kind == "property":
                fmt = row.get("format")
                access = row.get("access")
                if (not isinstance(fmt, str) or row.get("type") != property_type(fmt)
                        or not isinstance(access, list) or any(not isinstance(value, str) for value in access)
                        or row.get("rw") != ("r" if "read" in access else "") + ("w" if "write" in access else "")
                        or not valid_property_metadata(row)):
                    raise SpecError("Invalid property metadata")
                prop_ids.setdefault(siid, set()).add(iid)
            else:
                for direction in ("in", "out"):
                    refs = row.get(direction)
                    if (not isinstance(refs, list) or any(type(ref) is not int for ref in refs)
                            or len(refs) != len(set(refs)) or not set(refs) <= prop_ids.get(siid, set())):
                        raise SpecError("Invalid action property reference")


def resolve_member(rows: list[dict], name: str, *, expected_method: dict | None = None) -> dict:
    """Resolve a canonical or service-qualified name, never guess an ambiguous one.

    An existing trusted profile may supply an expected method for a legacy short
    name. A name and expected method must both match; IDs alone are insufficient.
    """
    key = _key(name)
    matches = [
        row for row in rows
        if key in {_key(row["name"]), _key(row["short_name"]), _key(f"{row['service']}-{row['short_name']}")}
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
    reserved = {_key(row[name]) for row in rows for name in ("name", "short_name")}
    qualified = Counter(_key(f"{row['service']}-{row['short_name']}") for row in rows)
    return {
        key: row["name"]
        for row in rows
        if (key := _key(f"{row['service']}-{row['short_name']}")) not in reserved
        and qualified[key] == 1
    }


def denied_action_name(action: Any) -> bool:
    """Deny cross-device actions, including v2 qualified and disambiguated aliases."""
    name = str(action or "").strip().lower().replace("_", "-")
    return re.search(r"(?:^|-)(?:execute-text-directive|tv-switchon)(?:-\d+){0,2}$", name) is not None


# v8.2.1 keys whose unqualified names must not follow the server's member order.
# A revision may reuse a binding only within the same device type and model,
# with the same service, property, IDs, format and required access.
_LEGACY_PROPERTIES = {
    "cuco.plug.v3": ("outlet:0000A002:cuco-v3", (
        ("on", "switch", "on", 2, 1, "bool", "rw"),
    )),
    "viomi.aircondition.y71": ("air-conditioner:0000A004:viomi-y71", (
        ("on", "air-conditioner", "on", 2, 1, "bool", "rw"),
    )),
    "xiaomi.router.r4av2": ("router:0000A036:xiaomi-r4av2", (
        ("wifi-ssid", "wifi", "wifi-ssid", 3, 1, "string", "r"),
        ("encrypted-strength", "wifi", "encrypted-strength", 3, 5, "uint8", "r"),
        ("signal-strength", "wifi", "signal-strength", 3, 6, "uint8", "r"),
        ("wifi-channel", "wifi", "wifi-channel", 3, 7, "uint8", "r"),
        ("wifi-bandwidth", "wifi", "wifi-bandwidth", 3, 8, "uint8", "r"),
    )),
    "xiaomi.vacuum.ov21cn": ("vacuum:0000A006:xiaomi-ov21cn", (
        ("detergent-self-delivery", "vacuum", "detergent-self-delivery", 2, 59, "bool", "rw"),
        ("brush-life-level", "brush-cleaner", "brush-life-level", 12, 1, "uint8", "r"),
        ("brush-left-time", "brush-cleaner", "brush-left-time", 12, 2, "uint16", "r"),
    )),
    "xiaomi.wifispeaker.oh2p": ("speaker:0000A015:xiaomi-oh2p", (
        ("mute", "speaker", "mute", 2, 2, "bool", "rw"),
        ("microphone-mute", "microphone", "mute", 4, 1, "bool", "rw"),
    )),
}


def verified_legacy_properties(model: str, urn: str, rows: list[dict]) -> dict[str, str | None]:
    """Return the verified canonical key, or block a reserved alias on mismatch."""
    profile = _LEGACY_PROPERTIES.get(model)
    if profile is None:
        return {}
    device_urn, bindings = profile
    supported = urn.startswith(f"urn:miot-spec-v2:device:{device_urn}:")
    aliases: dict[str, str | None] = {}
    for alias, service, short, siid, piid, fmt, access in bindings:
        aliases[alias] = None
        if not supported:
            continue
        try:
            row = resolve_member(rows, f"{service}-{short}", expected_method={"siid": siid, "piid": piid})
        except SpecError:
            continue
        if (row["service"] == service and row["short_name"] == short
                and row["format"] == fmt and all(mode in row["rw"] for mode in access)):
            aliases[alias] = row["name"]
    return aliases


def primary_power_property(model: str, urn: str, rows: list[dict]) -> str | None:
    """Find one standard main power switch for the administrator's shortcut."""
    legacy = verified_legacy_properties(model, urn, rows)
    if "on" in legacy:
        return legacy["on"]

    kind = device_type(urn)
    main_services = {
        "outlet": {"outlet", "switch"},
        "air-condition-outlet": {"air-conditioner"},
        "camera": {"camera-control"},
    }.get(kind, {kind})
    candidates = [
        row["name"] for row in rows
        if row["service"] in main_services
        and row["service_urn"].startswith("urn:miot-spec-v2:service:")
        and row["type_urn"].split(":")[1:5] == ["miot-spec-v2", "property", "on", "00000006"]
        and row["format"] == "bool" and "w" in row["rw"]
    ]
    return candidates[0] if len(candidates) == 1 else None
