"""Event matching for rules (spec §5.4): every key/value pair must equal the event field exactly."""

from __future__ import annotations

from typing import Any

from ..config.rules import RuleConfig

_MISSING = object()


def json_equal(left: Any, right: Any) -> bool:
    """Exact JSON equality: booleans are not numbers; ints and floats compare numerically."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(json_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, dict):
        return set(left) == set(right) and all(json_equal(left[key], right[key]) for key in left)
    return left == right


def rule_matches(rule: RuleConfig, event_type: str, payload: dict[str, Any]) -> bool:
    if rule.when.event != event_type:
        return False
    for key, expected in rule.when.match.items():
        actual = payload.get(key, _MISSING)
        if actual is _MISSING or not json_equal(expected, actual):
            return False
    return True
