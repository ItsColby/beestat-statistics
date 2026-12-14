"""Expected key sets for the hourly history response, read from the guide.

The field tables in docs/hourly-history.md own the response contract.
"""

from __future__ import annotations

import re
from pathlib import Path

DOC = Path(__file__).parents[1] / "docs" / "hourly-history.md"


def documented_fields() -> dict[str, frozenset[str]]:
    """Return the field names in each section's table of the guide."""
    fields: dict[str, set[str]] = {}
    section: str | None = None
    for line in DOC.read_text(encoding="utf-8").splitlines():
        if heading := re.match(r"#{2,3} (.+)", line):
            section = heading.group(1)
        elif section and (cell := re.match(r"\| `([a-z_0-9]+)` \|", line)):
            fields.setdefault(section, set()).add(cell.group(1))
    return {name: frozenset(keys) for name, keys in fields.items()}


_FIELDS = documented_fields()

RESPONSE_KEYS = _FIELDS["Response"]
SERIES_KEYS = _FIELDS["Series"]
DESCRIPTOR_KEYS = _FIELDS["Descriptor"]
REPRESENTATION_KEYS = _FIELDS["Representation"]
BUCKET_KEYS = _FIELDS["Hour bucket"]
DAY_BUCKET_KEYS = BUCKET_KEYS | _FIELDS["Day bucket additions"]
SUMMARY_KEYS = _FIELDS["Summary"]
AMOUNT_SUMMARY_KEYS = SUMMARY_KEYS | _FIELDS["Amount summary additions"]
MEASUREMENT_SUMMARY_KEYS = SUMMARY_KEYS | _FIELDS["Measurement summary additions"]
REQUEST_KEYS = _FIELDS["Request"]
