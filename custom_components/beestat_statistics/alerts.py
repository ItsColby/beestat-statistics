"""Shared Beestat/Ecobee alert classification helpers."""

from __future__ import annotations

from typing import Any

MAX_STATE_ALERT_EXAMPLES = 3
MAX_STATE_ALERT_VALUE_LENGTH = 96
_STATE_ALERT_FIELDS = ("code", "type", "severity", "timestamp")
# Ecobee API v1 Alert Object, Alert Numbers table.
_MAINTENANCE_ALERT_CODES = frozenset(
    {"3130", "3131", "3132", "3133", "3134", "3135", "3136", "3137", "3138", "3140"}
)
# Same table: 1028 "Remote sensor not communicating" is active sensor trouble;
# 1027 "Remote sensor detected" and 1029 "Remote sensor re-established" report
# a new or recovered sensor rather than a problem.
_SENSOR_ALERT_CODES = frozenset({"1028"})
# Same table: the 6000s here are demand-response, cost and network-join messages,
# the 7000s registration and web messages.
_INFO_ALERT_CODES = frozenset(
    {
        *("1027", "1029"),
        *("6000", "6001", "6002", "6003", "6004", "6005", "6100", "6101", "6102"),
        *("6200", "6201", "6300", "7000", "7001", "7002"),
    }
)
# Highest first: an equipment or unrecognized alert is never hidden by a
# remote-sensor, maintenance or informational one.
_CATEGORY_PRIORITY = ("equipment", "unknown", "sensor", "maintenance", "info")


def normalize_alert(alert: dict[str, Any]) -> dict[str, Any]:
    """Resolve source aliases consistently for display and action eligibility."""

    code = alert.get("code")
    if code is None or code == "":
        code = alert.get("alertNumber")
    return {
        **alert,
        "code": code,
        "type": alert.get("notificationType")
        or alert.get("type")
        or alert.get("source"),
    }


def active_alert_examples(
    alerts: tuple[dict[str, Any], ...],
) -> list[dict[str, str]]:
    """Return bounded, identifier-free examples of normalized active alerts."""

    examples: list[dict[str, str]] = []
    for alert in alerts[:MAX_STATE_ALERT_EXAMPLES]:
        example = {"category": _classify_alert(alert)}
        for field in _STATE_ALERT_FIELDS:
            if (value := _bounded_scalar(alert.get(field))) is not None:
                example[field] = value
        examples.append(example)
    return examples


def _bounded_scalar(value: Any) -> str | None:
    """Return one compact scalar without retaining arbitrary remote payloads."""

    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:MAX_STATE_ALERT_VALUE_LENGTH]


def classify_active_alerts(alerts: tuple[dict[str, Any], ...]) -> str:
    """Return a compact category for normalized active thermostat alerts."""

    if not alerts:
        return "none"
    categories = {_classify_alert(alert) for alert in alerts}
    for category in _CATEGORY_PRIORITY:
        if category in categories:
            return category
    return "unknown"


def is_filter_alert(alert: dict[str, Any]) -> bool:
    """Identify source alerts eligible for filter-change dismissal."""

    alert = normalize_alert(alert)
    code = str(alert.get("code") or "").strip().lower()
    if code in {"3137", "3138", "filter"}:
        return True
    text = " ".join(str(alert.get(field) or "").lower() for field in ("type", "text"))
    return "filter" in text and _classify_alert(alert) == "maintenance"


def _classify_alert(alert: dict[str, Any]) -> str:
    """Classify one normalized alert so a reminder cannot hide an unknown problem."""

    code = _bounded_scalar(alert.get("code"))
    if code in _MAINTENANCE_ALERT_CODES:
        return "maintenance"
    if code in _SENSOR_ALERT_CODES:
        return "sensor"
    if code in _INFO_ALERT_CODES:
        return "info"

    text = " ".join(
        str(alert.get(field) or "").lower()
        for field in ("code", "type", "severity", "text")
    )
    equipment_terms = (
        "compressor",
        "cooling",
        "furnace",
        "heating",
        "high temp",
        "low temp",
        "system fault",
        "temperature alert",
    )
    maintenance_terms = (
        "clean",
        "filter",
        "inspect",
        "maintenance",
        "replace",
        "service",
        "tune",
    )
    if any(term in text for term in equipment_terms):
        return "equipment"
    if code is not None and code.isdecimal():
        return "unknown"
    if any(term in text for term in maintenance_terms):
        return "maintenance"
    return "unknown"
