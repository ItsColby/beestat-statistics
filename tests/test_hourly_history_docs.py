"""The hourly history guide's request table names the action's schema fields."""

from __future__ import annotations

from custom_components.beestat_statistics.hourly_history_service import (
    COVERAGE_HISTORY_SCHEMA,
)
from tests.hourly_history_keys import REQUEST_KEYS


def test_guide_request_table_names_exactly_the_schema_fields() -> None:
    assert REQUEST_KEYS == {str(key) for key in COVERAGE_HISTORY_SCHEMA.schema}
