"""Bounded, session-local observations. Never authorize a control from these records."""

import asyncio
import hashlib
import json
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from datetime import datetime


def timestamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _capabilities(spec):
    """Compare canonical members, ignoring translations, row ordering and aliases."""
    result = {}
    for group, label in (("properties", "属性"), ("actions", "动作")):
        for row in spec.get(group, ()):
            if not isinstance(row, dict) or not row.get("name"):
                continue
            name = f"{label} {row['name']}"
            shape = {k: row.get(k) for k in (
                "service", "method", "format", "rw", "range", "unit", "in", "out",
            )}
            shape["values"] = sorted(repr(v["value"]) for v in row.get("value-list") or [])
            raw = json.dumps(shape, sort_keys=True, separators=(",", ":"))
            result[name] = hashlib.sha256(raw.encode()).digest()[:16]
    return result


class Activity:
    def __init__(self):
        self.records = deque(maxlen=100)
        self.changes = deque(maxlen=50)
        self.baselines = OrderedDict()
        self.sequence = 0

    @contextmanager
    def dispatch(self, name, operation, *, receipt=None):
        """Store only display label, operation, timing and normalized outcome."""
        entry = receipt if receipt is not None else {}
        entry.update(time=timestamp(), device=str(name or "未命名设备")[:80],
                     operation=operation[:100], status="unknown")
        started = time.monotonic()
        try:
            yield entry
        except asyncio.CancelledError:
            entry["status"] = "unknown"
            raise
        except Exception as exc:
            if str(exc) not in ("operation_outcome_unknown", "scene_unconfirmed"):
                entry["status"] = "failed"
            raise
        finally:
            entry["duration_ms"] = max(0, round((time.monotonic() - started) * 1000))
            self.records.appendleft(entry)

    def observe(self, did, device):
        spec = getattr(device, "_miot_spec_metadata", None)
        if not isinstance(spec, dict) or not spec.get("spec_type"):
            return
        current = _capabilities(spec)
        previous = self.baselines.pop(did, None)
        self.baselines[did] = current
        while len(self.baselines) > 128:
            self.baselines.popitem(last=False)
        if previous is None or previous == current:
            return
        changes = []
        for label, keys in (
            ("新增", current.keys() - previous.keys()),
            ("移除", previous.keys() - current.keys()),
            ("变更", {k for k in current.keys() & previous.keys() if current[k] != previous[k]}),
        ):
            if keys:
                changes.append(f"{label} {len(keys)} 项（{'、'.join(k[:64] for k in sorted(keys)[:3])}）")
        self.sequence += 1
        self.changes.appendleft((self.sequence, did, timestamp(), "，".join(changes)))

    def visible_changes(self, aliases):
        return [{"id": seq, "device": aliases[did], "time": when, "detail": text}
                for seq, did, when, text in self.changes if did in aliases]


def health_fields(device):
    """Read only numeric battery percentages and MIoT fault flags."""
    fields = []
    for row in device._miot_spec_metadata["properties"]:
        short = row["short_name"].replace("-", "_")
        if short not in ("battery_level", "fault") or "r" not in row["rw"]:
            continue
        if row["type"] not in ("int", "uint", "float", "bool"):
            continue
        if short == "battery_level" and row.get("unit") not in ("percentage", "%", None, ""):
            continue
        fields.append((short, {**row["method"], "did": device.did}))
    return fields[:8]


def health_result(fields, response, parse_code):
    """Require unique, correctly routed replies. Missing data never means healthy."""
    items = response if isinstance(response, list) else [response]
    issues = []
    count = 0
    for key, method in fields:
        rows = [row for row in items if isinstance(row, dict)
                and type(row.get("did")) in (str, int) and str(row["did"]) == method["did"]
                and all(type(row.get(k)) is int and row[k] == method[k] for k in ("siid", "piid"))]
        if len(rows) != 1 or parse_code(rows[0]) != 0:
            continue
        value = rows[0].get("value")
        if key == "battery_level" and type(value) in (int, float) and 0 <= value <= 100:
            if value <= 20:
                issues.append(f"低电量 {value:g}%")
        elif key == "fault" and type(value) in (bool, int):
            if value:
                issues.append(f"设备故障码 {int(value)}")
        else:
            continue
        count += 1
    return {"issues": list(dict.fromkeys(issues)), "checked": count, "supported": len(fields)}
