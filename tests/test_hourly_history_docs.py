"""The hourly history guide names exactly the fields the contract module defines."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from custom_components.beestat_statistics import hourly_history_contract as contract

DOC = Path(__file__).parents[1] / "docs" / "hourly-history.md"

SECTIONS = {
    "Descriptor": contract.DESCRIPTOR_KEYS,
    "Representation": contract.REPRESENTATION_KEYS,
    "Request": contract.REQUEST_KEYS,
    "Response": contract.RESPONSE_KEYS,
    "Series": contract.SERIES_KEYS,
    "Hour bucket": contract.BUCKET_KEYS,
    "Day bucket additions": contract.DAY_BUCKET_KEYS - contract.BUCKET_KEYS,
    "Summary": contract.SUMMARY_KEYS,
    "Amount summary additions": (contract.AMOUNT_SUMMARY_KEYS - contract.SUMMARY_KEYS),
    "Measurement summary additions": (
        contract.MEASUREMENT_SUMMARY_KEYS - contract.SUMMARY_KEYS
    ),
}


def _documented_fields() -> dict[str, set[str]]:
    fields: dict[str, set[str]] = {}
    section: str | None = None
    for line in DOC.read_text(encoding="utf-8").splitlines():
        if heading := re.match(r"#{2,3} (.+)", line):
            section = heading.group(1)
        elif section and (cell := re.match(r"\| `([a-z_0-9]+)` \|", line)):
            fields.setdefault(section, set()).add(cell.group(1))
    return fields


@pytest.mark.parametrize(("section", "expected"), SECTIONS.items())
def test_guide_table_names_exactly_the_contract_fields(
    section: str, expected: frozenset[str]
) -> None:
    assert _documented_fields().get(section) == set(expected)
