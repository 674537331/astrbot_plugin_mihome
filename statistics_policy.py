"""Bounded, explicit statistics contracts; no evaluation of cloud strings."""
from __future__ import annotations

import json
import math
from typing import Any

LOCAL_METRICS = frozenset({
    "temperature", "relative_humidity", "humidity", "electric_power",
    "power_consumption", "battery_level", "pm2.5_density", "pm25_density", "co2_density",
})
LOCAL_DAYS = frozenset({1, 7, 30})
CLOUD_DAYS = frozenset({30, 90, 180})
# Documented by mijiaAPI 5.0.0 get_statistics example. This is not a claim
# that every other device with a power-consumption property supports history.
CLOUD_ENERGY_MODEL = "lumi.acpartner.mcn04"
CLOUD_ENERGY_METHOD = {"siid": 7, "piid": 1}
MAX_HISTORY_POINTS = 128


def parse_cloud_statistics(rows: Any, start: int, end: int) -> list[dict]:
    if not isinstance(rows, list):
        raise ValueError("Invalid statistics response")
    result = {}
    for row in rows[:MAX_HISTORY_POINTS]:
        if not isinstance(row, dict):
            continue
        stamp = row.get("time")
        value = row.get("value")
        if type(stamp) is not int or not start <= stamp <= end:
            continue
        if isinstance(value, str):
            if len(value) > 128:
                continue
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                continue
        if isinstance(value, list) and len(value) == 1:
            value = value[0]
        if type(value) not in (int, float):
            continue
        try:
            if not math.isfinite(value):
                continue
        except OverflowError:
            continue
        # Duplicate timestamps with differing values are ambiguous.
        if stamp in result and result[stamp] != value:
            raise ValueError("Conflicting statistic rows")
        result[stamp] = value
    return [{"timestamp": stamp, "value": result[stamp]} for stamp in sorted(result)]
