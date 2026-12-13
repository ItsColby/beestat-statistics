"""Expected key sets shared by the hourly history response and guide tests."""

REQUEST_KEYS = frozenset(
    {
        "config_entry_id",
        "contract_version",
        "quantity_ids",
        "start",
        "end",
        "period",
        "daily_policy",
    }
)
RESPONSE_KEYS = frozenset(
    {
        "contract_version",
        "identity",
        "method_version",
        "daily_policy",
        "start",
        "end",
        "period",
        "timezone",
        "series",
    }
)
SERIES_KEYS = frozenset({"descriptor", "buckets", "summary"})
DESCRIPTOR_KEYS = frozenset(
    {
        "quantity_id",
        "thermostat_id",
        "sensor_id",
        "quantity",
        "kind",
        "logical_unit",
        "method_version",
        "statistic_id",
        "legacy_statistic_ids",
        "representation",
    }
)
REPRESENTATION_KEYS = frozenset(
    {
        "kind",
        "native_field",
        "unit_of_measurement",
        "unit_class",
        "logical_multiplier",
        "v2_statistic_id",
    }
)
BUCKET_KEYS = frozenset(
    {
        "start",
        "end",
        "value",
        "min",
        "max",
        "reason",
        "verified_hours",
        "expected_hours",
        "closed_hours",
        "observed_amount",
        "complete_total",
        "source_basis",
        "method_basis",
        "eligible_intervals",
    }
)
DAY_BUCKET_KEYS = BUCKET_KEYS | {
    "calendar_start",
    "calendar_end",
    "calendar_hours",
    "point_observed_amount",
    "observed_intervals",
    "coverage_reasons",
}
SUMMARY_KEYS = frozenset(
    {
        "scope",
        "start",
        "end",
        "verified_hours",
        "expected_hours",
        "closed_hours",
        "eligible_hours",
        "eligible_buckets",
        "legacy_days",
        "coverage_reasons",
    }
)
AMOUNT_SUMMARY_KEYS = SUMMARY_KEYS | {
    "observed_amount",
    "complete_total",
    "eligible_amount",
}
MEASUREMENT_SUMMARY_KEYS = SUMMARY_KEYS | {
    "observed_mean",
    "observed_min",
    "observed_max",
    "summary_basis",
}
