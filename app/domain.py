"""Pure domain helpers: validation, assist configuration, scores and overlap."""
from __future__ import annotations

from typing import Any, Iterable, Optional


class EventError(Exception):
    """An error that maps to a JSON API response."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def as_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}


def need(data: Optional[dict], field: str) -> Any:
    if not data or field not in data or data[field] is None:
        raise EventError("missing_field", "missing required field: " + field, 422)
    return data[field]


def as_int(value: Any, field: str, minimum: Optional[int] = None,
           maximum: Optional[int] = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EventError("invalid_field", field + " must be an integer", 422)
    if minimum is not None and value < minimum:
        raise EventError("invalid_field", field + " must be >= " + str(minimum), 422)
    if maximum is not None and value > maximum:
        raise EventError("invalid_field", field + " must be <= " + str(maximum), 422)
    return value


def as_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EventError("invalid_field", field + " must be a non-empty string", 422)
    return value.strip()


def as_config(value: Any, field: str = "required_config") -> frozenset:
    if not isinstance(value, list) or any(not isinstance(v, str) or not v for v in value):
        raise EventError("invalid_field", field + " must be a list of non-empty strings", 422)
    return frozenset(value)


def as_config_list(value: Any, field: str = "allowed_configs") -> list:
    if not isinstance(value, list):
        raise EventError("invalid_field", field + " must be a list", 422)
    result = []
    for item in value:
        if not isinstance(item, list) or any(not isinstance(v, str) or not v for v in item):
            raise EventError("invalid_field", field + " entries must be string lists", 422)
        result.append(frozenset(item))
    return result


def config_allowed(allowed: Iterable[frozenset], config: frozenset) -> bool:
    """True when `config` is exactly one of the pre-approved configurations."""
    return any(config == candidate for candidate in allowed)


def covers(required: frozenset, config: frozenset) -> bool:
    return required <= config


def pick_config(required: frozenset, allowed: Iterable[frozenset],
                capabilities: Iterable[str] | None = None) -> Optional[frozenset]:
    """Smallest approved configuration covering the needs and the station."""
    caps = None if capabilities is None else frozenset(capabilities)
    candidates = []
    for cfg in allowed:
        if not covers(required, cfg):
            continue
        if caps is not None and not (cfg <= caps):
            continue
        candidates.append(cfg)
    if not candidates:
        return None
    candidates.sort(key=lambda c: (len(c), tuple(sorted(c))))
    return candidates[0]


def intervals_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """Half-open interval test; touching endpoints do not overlap."""
    return a_start < b_end and b_start < a_end


def scope_of(item: dict) -> set:
    return set(item.get("scope", []))


def pick_variant(station: dict, scope: set, preferred: Optional[str] = None) -> Optional[str]:
    offered = set(station.get("variants", [])) & scope
    if not offered:
        return None
    if preferred is not None and preferred in offered:
        return preferred
    return sorted(offered)[0]


def travel_minutes(station: dict, zone: Optional[str]) -> Optional[int]:
    """Minutes from the participant's zone; an unknown zone is unreachable."""
    if zone is None:
        return 0
    value = station.get("travel_minutes", {}).get(zone)
    return value if isinstance(value, int) else None


def config_json(config: Iterable[str]) -> list:
    return sorted(config)
