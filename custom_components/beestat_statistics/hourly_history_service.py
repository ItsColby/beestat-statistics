"""Native action schemas for the hourly history contract."""

from __future__ import annotations

import probatio
from homeassistant.helpers import config_validation as cv

from .hourly_history_contract import DAILY_POLICY, MAX_QUANTITIES


def distinct(values: list[str]) -> list[str]:
    if len(set(values)) != len(values):
        raise probatio.Invalid("Values must be distinct")
    return values


_QUANTITIES = probatio.All(
    [cv.string], probatio.Length(min=1, max=MAX_QUANTITIES), distinct
)

# The contract version is checked by the action so that an older consumer gets
# an error naming the supported contract instead of a schema mismatch.
COVERAGE_HISTORY_SCHEMA = probatio.Schema(
    {
        probatio.Required("config_entry_id"): cv.string,
        probatio.Required("contract_version"): int,
        probatio.Required("quantity_ids"): _QUANTITIES,
        probatio.Required("start"): cv.datetime,
        probatio.Required("end"): cv.datetime,
        probatio.Optional("period", default="hour"): probatio.In(("hour", "day")),
        probatio.Optional("daily_policy", default=DAILY_POLICY): DAILY_POLICY,
    }
)

IMPORT_POINTS_SCHEMA = probatio.Schema(
    {
        probatio.Required("config_entry_id"): cv.string,
        probatio.Required("file_id"): probatio.All(
            cv.string, probatio.Length(min=1, max=128)
        ),
        probatio.Required("sha256"): probatio.All(
            cv.string, probatio.Match(r"^[0-9a-fA-F]{64}$")
        ),
        probatio.Required("quantity_ids"): _QUANTITIES,
        probatio.Required("start"): cv.datetime,
        probatio.Required("end"): cv.datetime,
    }
)
