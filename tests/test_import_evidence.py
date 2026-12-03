"""Tests for bounded partial-import evidence."""

from __future__ import annotations

import unittest

from custom_components.beestat_statistics import import_evidence


class SkippedWindowEvidenceTest(unittest.TestCase):
    """Validate bounded counts and identifier-free source examples."""

    def test_counts_every_window_and_retains_first_three_distinct_examples(
        self,
    ) -> None:
        evidence = import_evidence.SkippedWindowEvidence()
        resources = (
            "runtime_sensor",
            "runtime_thermostat",
            "runtime_sensor",
            "runtime_sensor",
            "runtime_thermostat",
        )
        examples = tuple(
            {
                "resource": resource,
                "start": f"2026-08-{day:02d} 00:00:00",
                "end": f"2026-08-{day + 1:02d} 00:00:00",
            }
            for day, resource in enumerate(resources, 1)
        )
        for index in (0, 0, 0, 0, 1, 2, 3, 4):
            evidence.record(**examples[index])

        self.assertEqual(evidence.total_count, 8)
        self.assertEqual(evidence.runtime_sensor_count, 6)
        self.assertEqual(evidence.runtime_thermostat_count, 2)
        self.assertEqual(evidence.examples, examples[:3])
