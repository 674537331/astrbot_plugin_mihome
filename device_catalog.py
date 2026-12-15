"""Read-only device and alias information from the existing config and state."""

import json
from collections.abc import Callable, Mapping
from functools import cached_property
from typing import Any, NamedTuple

from ._miot_spec_v2 import SpecError, device_type
from .device_profiles import CATEGORY_NONE, normalize_category, resolve_effective_category


def _read_mapping(config: Mapping[str, Any], key: str) -> tuple[dict[str, str], str]:
    raw = config.get(key, "{}")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(parsed, dict):
            return {}, f"{key} 必须是 JSON 对象"
        values = {}
        for alias, value in parsed.items():
            alias = str(alias).strip()
            if alias and value is not None:
                values[alias] = str(value).strip()
    except (TypeError, ValueError, RecursionError):
        return {}, f"{key} 不是合法 JSON"
    if key == "device_map":
        # An empty value on a later spelling of the same alias clears its DID.
        values = {alias: did for alias, did in values.items() if did}
    return values, ""


def read_device_mappings(
    config: Mapping[str, Any],
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    devices, device_error = _read_mapping(config, "device_map")
    categories, category_error = _read_mapping(config, "device_category_map")
    return devices, categories, [error for error in (device_error, category_error) if error]


class DeviceIdentity(NamedTuple):
    did: str
    name: str
    model: str
    spec_type: str

    @property
    def miot_type(self) -> str:
        if not self.spec_type:
            return ""
        try:
            return device_type(self.spec_type)
        except SpecError:
            return ""


class DeviceBinding(NamedTuple):
    alias: str
    device: DeviceIdentity
    configured_category: str
    effective_category: str


class DeviceCatalog:
    """One request's view. Permissions and dispatch-time validation stay with callers."""

    def __init__(
        self,
        config: Mapping[str, Any],
        load_state: Callable[[], dict[str, Any]],
        *,
        state: dict[str, Any] | None = None,
    ):
        self.device_map, self.category_map, self.mapping_errors = read_device_mappings(config)
        self._load_state = load_state
        self._state = state
        self._devices: dict[str, DeviceIdentity] = {}

    @cached_property
    def _metadata(self) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        state = self._load_state() if self._state is None else self._state

        def table(key: str) -> dict[str, Any]:
            value = state.get(key)
            return value if isinstance(value, dict) else {}

        return table("did_to_name"), table("did_to_model"), table("did_to_spec_type")

    def synced_dids(self) -> set[str]:
        names, models, _ = self._metadata
        return {did for did in names.keys() | models.keys() if did}

    def aliases_by_did(self) -> dict[str, list[str]]:
        aliases: dict[str, list[str]] = {}
        for alias, did in self.device_map.items():
            aliases.setdefault(did, []).append(alias)
        return aliases

    def device(self, did: str) -> DeviceIdentity:
        device = self._devices.get(did)
        if device is None:
            names, models, spec_types = self._metadata
            spec_type = spec_types.get(did)
            device = DeviceIdentity(
                did=did,
                name=str(names.get(did) or "").strip(),
                model=str(models.get(did) or "").strip(),
                spec_type=spec_type if isinstance(spec_type, str) else "",
            )
            self._devices[did] = device
        return device

    def binding(self, alias: str) -> DeviceBinding:
        device = self.device(self.device_map[alias])
        configured = self.configured_category(alias)
        return DeviceBinding(
            alias=alias, device=device, configured_category=configured,
            effective_category=resolve_effective_category(model=device.model, category=configured),
        )

    def configured_category(self, alias: str) -> str:
        return normalize_category(self.category_map.get(alias, CATEGORY_NONE))


def _search_key(value: str) -> str:
    """只用于发现候选。禁止把搜索结果作为控制授权或自动选中的写入目标。"""
    import re
    import unicodedata

    text = unicodedata.normalize("NFKC", value).casefold()
    text = re.sub(r"[\s的]+", "", text)
    text = re.sub(r"^(?:请|帮我|查一下|看看|查询|家里|所有|全部)+", "", text)
    text = re.sub(r"(?:当前状态|状态|怎么样|情况|类别|[？?。])+$", "", text)
    return re.sub(r"(?:主灯|顶灯|吊灯|吸顶灯|灯具|电灯)", "灯", text)


def find_aliases(catalog: DeviceCatalog, query: str, *, allowed=None) -> list[str]:
    """Search mapped aliases, their cloud labels and categories within one permission scope."""
    pool = catalog.device_map if allowed is None else allowed
    if not query.strip() or query.strip() in ("全部", "所有"):
        return list(pool)
    key = _search_key(query)
    hits = []
    for alias in pool:
        if query.strip().casefold() in alias.casefold():
            hits.append(alias)
        elif key and alias in catalog.device_map:
            binding = catalog.binding(alias)
            if any(key in _search_key(field) for field in (
                alias, binding.device.name, binding.effective_category,
            )):
                hits.append(alias)
    return hits
