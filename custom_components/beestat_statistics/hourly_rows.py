"""Detached native Recorder rows and bounded snapshots."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Any


def finite_number(value: object) -> float | None:
    """Accept only finite numeric fields from Recorder or history evidence."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if isfinite(number) else None


@dataclass(frozen=True, slots=True)
class HourlyStatisticRow:
    """A detached normalized row; timestamps are aware whole UTC hours."""

    start: datetime
    mean: float | None = None
    min: float | None = None
    max: float | None = None
    state: float | None = None
    sum: float | None = None


@dataclass(frozen=True, slots=True)
class RecorderSnapshot:
    """Native metadata and every stored row in the requested range.

    ``newest`` is the start of the statistic's latest stored row anywhere, or None
    when it has none. The native adapter raises rather than return a partial
    snapshot; unsupported fields are None.
    """

    rows: tuple[HourlyStatisticRow, ...] = ()
    metadata: Mapping[str, Any] | None = None
    newest: datetime | None = None
