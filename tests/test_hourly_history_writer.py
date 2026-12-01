"""V3 adoption, bounded effects and exact-intent recovery on the shared writer."""

from __future__ import annotations

import asyncio
import json
import types
import unittest
import unittest.mock
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from custom_components.beestat_statistics import config_model as model
from custom_components.beestat_statistics import (
    hourly_history_contract as history_contract,
)
from custom_components.beestat_statistics import hourly_history_delta as delta_builder
from custom_components.beestat_statistics import hourly_history_io as history_io
from custom_components.beestat_statistics import hourly_history_legacy as legacy_module
from custom_components.beestat_statistics import hourly_history_planning as planning
from custom_components.beestat_statistics import hourly_history_root as history_root
from custom_components.beestat_statistics import (
    hourly_history_source_view as source_view,
)
from custom_components.beestat_statistics import (
    hourly_history_values as representation,
)
from custom_components.beestat_statistics import hourly_history_writer as writer
from custom_components.beestat_statistics import hourly_import as manager
from custom_components.beestat_statistics import hourly_import_core as core
from custom_components.beestat_statistics import hourly_sources as sources
from custom_components.beestat_statistics.hourly_history_query import history_response
from custom_components.beestat_statistics.hourly_rows import (
    HourlyStatisticRow,
    RecorderSnapshot,
)
from tests import history_contract as contract
from tests.history_support import Recorder as FixtureRecorder
from tests.history_support import Store as FixtureStore
from tests.history_support import identity, source
from tests.real_time_wait import wait_within

HOUR = timedelta(hours=1)
START = datetime(2026, 1, 31, 23, tzinfo=UTC)
KEY = "thermostat:1:fan_runtime_hours"
NATIVE = "beestat:zone_fan_runtime_rate_hourly_v3"


class Store(FixtureStore):
    def __init__(self):
        super().__init__()
        self.objects = {}
        self.fail_object_kind = None
        self.fail_read_kind = None

    async def async_write_object(self, kind, content):
        if kind == self.fail_object_kind:
            raise OSError("object persistence failed")
        reference = sha256(content).hexdigest()
        self.objects[kind, reference] = content
        return reference

    async def async_read_object(self, kind, reference):
        if kind == self.fail_read_kind:
            raise OSError("object readback failed")
        try:
            return self.objects[kind, reference]
        except KeyError as err:
            raise FileNotFoundError(reference) from err

    async def async_process_source_job(self, function, *args):
        return await asyncio.to_thread(function, *args)


class Recorder(FixtureRecorder):
    def __init__(self):
        super().__init__()
        self.reads = []
        self.on_read = None

    async def async_snapshot_range(self, statistic_id, start, end):
        self.reads.append((statistic_id, start, end))
        if self.on_read:
            self.on_read()
        self.assert_bounded(start, end)
        return RecorderSnapshot(
            tuple(
                row
                for stamp, row in sorted(self.rows.get(statistic_id, {}).items())
                if start <= stamp < end
            ),
            deepcopy(self.metadata.get(statistic_id)),
            True,
        )

    def assert_bounded(self, start, end):
        if not 0 < (end - start) / HOUR <= 744:
            raise AssertionError("unbounded native read")


class HistoryWriterTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store, self.recorder = Store(), Recorder()
        self.entry = types.SimpleNamespace(entry_id="test-entry", data={})
        self.tasks = []
        self.hass = types.SimpleNamespace(
            data={},
            async_create_task=self.create_task,
            config_entries=types.SimpleNamespace(
                async_update_entry=lambda entry, data: setattr(entry, "data", data)
            ),
        )
        self.writer = self.fresh()
        self.current = True
        descriptors = representation.build_history_series((source(),), identity())
        self.context = {
            "identity": identity(),
            "config_revision": "c" * 64,
            "timezone": "America/New_York",
            "evaluated_at": (START + 4 * HOUR).isoformat(),
            "check_current": self.guard,
            "config": model.BeestatConfig(
                thermostats=(
                    model.ConfiguredThermostat(
                        thermostat_id=1, slug="zone", name="Zone"
                    ),
                ),
                sensors=(),
            ),
            "descriptors": [item.descriptor for item in descriptors],
        }

    def create_task(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task

    def fresh(self):
        return manager.HourlyImportManager(
            self.hass, self.entry, store=self.store, recorder=self.recorder
        )

    def guard(self):
        if not self.current:
            raise core.HourlyImportError("context changed")

    async def asyncTearDown(self):
        if self.store.gate is not None:
            self.store.gate.set()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def stage(
        self,
        *,
        start=START,
        hours=2,
        fan=150,
        acquisition="read-one",
        empty=False,
        horizon=None,
    ):
        rows = (
            []
            if empty
            else [
                {
                    "thermostat_id": 1,
                    "timestamp": (start + timedelta(minutes=index * 5)).isoformat(),
                    "fan": fan,
                }
                for index in range(hours * 12)
            ]
        )
        if horizon is not None:
            rows = [
                row
                for row in rows
                if datetime.fromisoformat(row["timestamp"]) <= horizon
            ]
        content = json.dumps(rows).encode()
        declaration = {
            "contract_version": 3,
            "config_entry_id": self.entry.entry_id,
            "api_base": identity()["api_base"],
            "account_anchors": identity()["account_anchors"],
            "resource": "runtime_thermostat",
            "resource_id": 1,
            "thermostat_id": 1,
            "source_kind": "provider",
            "acquisition_id": acquisition,
            "chunk_index": 0,
            "chunk_count": 1,
            "format": "json",
            "start": start.isoformat(),
            "end": min(
                start + hours * HOUR,
                datetime.fromisoformat(self.context["evaluated_at"]),
            ).isoformat(),
            "acquired_at": self.context["evaluated_at"],
            "source_end": (
                horizon or start + hours * HOUR - timedelta(minutes=5)
            ).isoformat(),
            "unit_contract": "beestat_points_v1",
            "original_sha256": sha256(content).hexdigest(),
            "original_byte_count": len(content),
            "chunk_byte_offset": 0,
        }
        receipt = await sources.async_stage_source(
            self.store, content, declaration, sha256(content).hexdigest(), identity()
        )
        return receipt["source_id"]

    async def request(self, **changes):
        return {
            "config_entry_id": self.entry.entry_id,
            "source_ids": [await self.stage()],
            "quantity_ids": [KEY],
            "start": START.isoformat(),
            "end": (START + 2 * HOUR).isoformat(),
            "archive_policy": "reject",
            "daily_policy": history_contract.DAILY_POLICY,
            "operation_id": "initial-adoption",
            "expected_revision": 0,
            "consumer_contract": {
                "contract_version": 3,
                "consumers": [
                    {
                        "consumer_id": "fixture",
                        "version": "1",
                        "history_contract": 3,
                        "daily_policy": history_contract.DAILY_POLICY,
                    }
                ],
            },
            "recovery_reference": "consistent-recovery-fixture",
            **changes,
        }

    async def accept(self, request=None):
        plan = await self.writer.async_plan_history(
            request or await self.request(), context=self.context
        )
        self.assertEqual(plan["status"], "planned", plan)
        apply = {**plan["request"], "plan_digest": plan["plan_digest"]}
        result = await self.writer.async_accept_history(apply, context=self.context)
        return result, apply

    async def complete(self):
        while self.writer.has_pending_history:
            await self.writer.async_advance_history(context=self.context)

    async def delta_request(
        self, *, fan=300, acquisition="routine-delta", offsetless=False
    ):
        request = {"start": START.isoformat(), "end": (START + 2 * HOUR).isoformat()}
        baseline = await self.writer.async_history_source_points(
            request, context=self.context
        )
        original_id = await self.stage(fan=fan, acquisition=acquisition)
        original = (
            await sources.async_load_source_bundle(
                self.store, [original_id], self.context["identity"]
            )
        )[0]
        raw = await self.store.async_read_object("source", original["sha256"])
        manifest = original["manifest"]
        if offsetless:
            rows = json.loads(raw)
            for row in rows:
                row["timestamp"] = row["timestamp"].removesuffix("+00:00")
            raw = json.dumps(rows).encode()
            manifest = {
                **manifest,
                "original_sha256": sha256(raw).hexdigest(),
                "original_byte_count": len(raw),
            }
        prepared = delta_builder.prepare_history_delta(
            [{"manifest": manifest, "original_bytes": raw}],
            baseline,
            identity=self.context["identity"],
            start=request["start"],
            end=request["end"],
            evaluated_at=self.context["evaluated_at"],
            acquisition_id=acquisition,
        )
        if prepared is None:
            return {**request, "source_ids": []}
        ids = []
        for chunk in prepared["chunks"]:
            receipt = await sources.async_stage_source(
                self.store,
                chunk["content"],
                chunk["manifest"],
                chunk["sha256"],
                self.context["identity"],
            )
            ids.append(receipt["source_id"])
        return {**request, "source_ids": ids}

    async def test_41st_adoption_preserves_existing_quantities_and_routine_refresh(
        self,
    ):
        bases = list(identity()["resources"]) + [
            f"beestat:zone_{index}_fan_runtime_hours_hourly_v2"
            for index in range(2, 42)
        ]
        self.context["identity"] = {
            **identity(),
            "resources": {
                base: {
                    "thermostat_id": index,
                    "sensor_id": None,
                    "quantity": "fan_runtime_hours",
                }
                for index, base in enumerate(bases, 1)
            },
        }
        self.context["config"] = model.BeestatConfig(
            thermostats=tuple(
                model.ConfiguredThermostat(
                    thermostat_id=index,
                    slug="zone" if index == 1 else f"zone_{index}",
                    name=f"Zone {index}",
                )
                for index in range(1, 42)
            ),
            sensors=(),
        )
        self.context["descriptors"] = [
            item.descriptor
            for item in representation.build_history_series(
                tuple(source(statistic_id=base) for base in bases),
                self.context["identity"],
            )
        ]
        quantities = [item["quantity_id"] for item in self.context["descriptors"]]
        first_source = await self.stage()
        original_source = (
            await sources.async_load_source_bundle(
                self.store, [first_source], self.context["identity"]
            )
        )[0]
        original_rows = json.loads(
            await self.store.async_read_object("source", original_source["sha256"])
        )
        source_ids = [first_source]
        for index in range(2, 42):
            content = json.dumps(
                [{**row, "thermostat_id": index} for row in original_rows]
            ).encode()
            declaration = {
                **original_source["manifest"],
                "resource_id": index,
                "thermostat_id": index,
                "acquisition_id": f"read-zone-{index}",
                "original_sha256": sha256(content).hexdigest(),
                "original_byte_count": len(content),
            }
            receipt = await sources.async_stage_source(
                self.store,
                content,
                declaration,
                sha256(content).hexdigest(),
                self.context["identity"],
            )
            source_ids.append(receipt["source_id"])
        await self.accept(
            await self.request(quantity_ids=quantities[:40], source_ids=source_ids)
        )
        await self.complete()
        original = deepcopy(self.store.value["history"]["selections"])
        await self.accept(
            await self.request(
                quantity_ids=quantities[40:],
                source_ids=source_ids,
                operation_id="additional-adoption",
                expected_revision=self.store.value["revision"],
            )
        )
        await self.complete()
        selections = self.store.value["history"]["selections"]
        self.assertEqual(len(selections), 41)
        self.assertEqual({key: selections[key] for key in original}, original)
        refresh = await self.delta_request()
        accepted = await self.writer.async_refresh_history(
            refresh, context=self.context
        )
        self.assertEqual(accepted["status"], "accepted", accepted)
        await self.complete()
        operation = json.loads(
            self.store.objects["operation", self.store.value["operation"]["object"]]
        )
        self.assertEqual(set(operation["request"]["quantity_ids"]), set(quantities))
        self.assertEqual(len(self.store.value["history"]["selections"]), 41)
        self.assertEqual(
            [row.mean for row in self.recorder.rows[NATIVE].values()], [100, 100]
        )

    async def test_plan_blocks_adoption_beyond_quantity_limit(self):
        second = "beestat:zone_cool_runtime_hours_hourly_v2"
        resources = {
            **identity()["resources"],
            second: {
                "thermostat_id": 1,
                "sensor_id": None,
                "quantity": "cool_runtime_hours",
            },
        }
        self.context["identity"] = {**identity(), "resources": resources}
        self.context["descriptors"] = [
            item.descriptor
            for item in representation.build_history_series(
                (source(), source(statistic_id=second)), self.context["identity"]
            )
        ]
        await self.accept()
        await self.complete()
        request = await self.request(
            quantity_ids=["thermostat:1:cool_runtime_hours"],
            operation_id="second-adoption",
            expected_revision=self.writer._state["revision"],
        )
        with unittest.mock.patch.object(planning, "MAX_QUANTITIES", 1):
            plan = await self.writer.async_plan_history(request, context=self.context)
        self.assertEqual(plan["status"], "blocked", plan)
        self.assertEqual(
            plan["blocking_reasons"], ["history_routine_quantities_exceeded"]
        )
        with unittest.mock.patch.object(planning, "MAX_QUANTITIES", 2):
            plan = await self.writer.async_plan_history(request, context=self.context)
        self.assertEqual(plan["status"], "planned", plan)

    async def test_plan_ignores_selections_of_disabled_resources_for_limit(self):
        second = "beestat:zone_cool_runtime_hours_hourly_v2"
        resources = {
            **identity()["resources"],
            second: {
                "thermostat_id": 1,
                "sensor_id": None,
                "quantity": "cool_runtime_hours",
            },
        }
        self.context["identity"] = {**identity(), "resources": resources}
        self.context["descriptors"] = [
            item.descriptor
            for item in representation.build_history_series(
                (source(), source(statistic_id=second)), self.context["identity"]
            )
        ]
        await self.accept()
        await self.complete()
        # KEY stays adopted in storage but is no longer an enabled resource.
        only_second = {second: resources[second]}
        self.context["identity"] = {**identity(), "resources": only_second}
        self.context["descriptors"] = [
            item.descriptor
            for item in representation.build_history_series(
                (source(statistic_id=second),), self.context["identity"]
            )
        ]
        self.assertIn(KEY, self.writer._state["history"]["selections"])
        request = await self.request(
            quantity_ids=["thermostat:1:cool_runtime_hours"],
            operation_id="second-adoption",
            expected_revision=self.writer._state["revision"],
        )
        with unittest.mock.patch.object(planning, "MAX_QUANTITIES", 1):
            plan = await self.writer.async_plan_history(request, context=self.context)
        self.assertEqual(plan["status"], "planned", plan)

    async def test_plan_is_readonly_and_detail_paging_keeps_digest(self):
        request = await self.request()
        plan = await self.writer.async_plan_history(request, context=self.context)
        second = await self.writer.async_plan_history(
            {**plan["request"], "detail_offset": 1, "detail_limit": 1},
            context=self.context,
        )
        self.assertEqual(plan["plan_digest"], second["plan_digest"])
        self.assertEqual(len(plan["batches"]), 2)
        self.assertEqual(second["request"]["config_entry_id"], self.entry.entry_id)
        self.assertEqual(self.store.calls, 0)
        self.assertEqual(self.entry.data, {})
        self.assertEqual(self.recorder.submissions, [])
        self.assertEqual(
            {kind for kind, _ in self.store.objects}, {"source", "manifest"}
        )

    async def test_accept_returns_before_effect_and_commits_months_independently(self):
        accepted, _ = await self.accept()
        self.assertEqual(accepted["status"], "accepted")
        self.assertEqual(self.recorder.submissions, [])
        self.assertEqual(self.entry.data[core.MARKER]["version"], 3)
        first = await self.writer.async_advance_history(context=self.context)
        self.assertEqual((first["status"], first["cursor"]), ("in_progress", 1))
        await self.complete()
        self.assertEqual(self.writer.history_status()["status"], "completed")
        self.assertEqual(
            [row.mean for row in self.recorder.rows[NATIVE].values()], [50, 50]
        )
        self.assertFalse(self.recorder.metadata[NATIVE]["has_sum"])
        self.assertIsNone(self.store.value["pending"])
        self.assertEqual(
            len(self.store.value["history"]["selections"][KEY]["proofs"]), 2
        )

    async def test_restart_at_lower_revision_keeps_operation_refresh_and_ownership(
        self,
    ):
        # The process-local revision is not part of the persisted binding.
        await self.accept()
        self.writer = self.fresh()
        restarted = {**self.context, "timezone_revision": 0}
        self.assertNotIn(
            "timezone_revision", writer.HistoryWriter(self.writer).binding(restarted)
        )
        await self.writer.async_advance_history(context=restarted)
        await self.complete()
        self.assertEqual(self.writer.history_status()["status"], "completed")
        selection = self.store.value["history"]["selections"][KEY]
        self.assertNotIn("timezone_revision", selection)
        self.assertTrue(legacy_module._calendar_owned(selection, restarted))
        refresh = await self.delta_request()
        accepted = await self.writer.async_refresh_history(refresh, context=restarted)
        self.assertEqual(accepted["status"], "accepted")

    async def test_real_zone_change_still_rejects_advance(self):
        await self.accept()
        changed = {**self.context, "timezone": "America/Chicago"}
        with self.assertRaisesRegex(
            core.HourlyImportError, "history_operation_context_changed"
        ):
            await self.writer.async_advance_history(context=changed)

    async def test_real_zone_change_still_rejects_refresh_and_ownership(self):
        await self.accept()
        await self.complete()
        refresh = await self.delta_request()
        changed = {**self.context, "timezone": "America/Chicago"}
        with self.assertRaisesRegex(
            core.HourlyImportError, "history_routine_context_changed"
        ):
            await self.writer.async_refresh_history(refresh, context=changed)
        self.assertFalse(
            legacy_module._calendar_owned(
                self.store.value["history"]["selections"][KEY], changed
            )
        )

    async def test_records_persisted_with_old_revision_field_are_still_accepted(self):
        original = writer.HistoryWriter.binding

        def old_binding(owner, context):
            return {**original(owner, context), "timezone_revision": 1}

        with unittest.mock.patch.object(writer.HistoryWriter, "binding", old_binding):
            _, apply = await self.accept()
        manifest = next(
            json.loads(content)
            for (kind, _), content in self.store.objects.items()
            if kind == "operation" and b"timezone_revision" in content
        )
        self.assertEqual(manifest["binding"]["timezone_revision"], 1)
        self.store.value["history"]["selections"][KEY]["timezone_revision"] = 1
        self.store.value = history_root.sealed(self.store.value)
        self.writer = self.fresh()
        restarted = {**self.context, "timezone_revision": 0}
        replay = await self.writer.async_accept_history(apply, context=restarted)
        self.assertEqual(replay["status"], "accepted")
        self.assertEqual(replay["cursor"], 0)
        await self.writer.async_advance_history(context=restarted)
        await self.complete()
        self.assertEqual(self.writer.history_status()["status"], "completed")
        self.assertTrue(
            legacy_module._calendar_owned(
                self.store.value["history"]["selections"][KEY], restarted
            )
        )
        refreshed = await self.writer.async_refresh_history(
            await self.delta_request(), context=restarted
        )
        self.assertEqual(refreshed["status"], "accepted", refreshed)

    async def test_replay_observes_progress_and_conflicting_digest_is_rejected(self):
        _, apply = await self.accept()
        await self.writer.async_advance_history(context=self.context)
        before = len(self.recorder.submissions)
        self.assertEqual(
            (await self.writer.async_accept_history(apply, context=self.context))[
                "cursor"
            ],
            1,
        )
        self.assertEqual(len(self.recorder.submissions), before)
        with self.assertRaisesRegex(core.HourlyImportError, "operation_id_conflict"):
            await self.writer.async_accept_history(
                {**apply, "plan_digest": "a" * 64}, context=self.context
            )

    async def test_pending_mixture_restarts_exact_saved_intent(self):
        request = await self.request(
            start=(START - HOUR).isoformat(), end=START.isoformat()
        )
        request["source_ids"] = [
            await self.stage(start=START - HOUR, acquisition="same-month")
        ]
        request["end"] = (START + HOUR).isoformat()
        _, apply = await self.accept(request)
        self.recorder.partial = 1
        with self.assertRaisesRegex(RuntimeError, "partial"):
            await self.writer.async_advance_history(context=self.context)
        self.assertEqual(self.store.value["operation"]["status"], "blocked")
        self.assertIsNotNone(self.store.value["pending"])
        self.writer = self.fresh()
        await self.writer.async_accept_history(apply, context=self.context)
        await self.complete()
        self.assertEqual(self.writer.history_status()["status"], "completed")
        self.assertEqual(len(self.recorder.rows[NATIVE]), 2)

    async def blocked_operation(self):
        request = await self.request(
            start=(START - HOUR).isoformat(), end=START.isoformat()
        )
        request["source_ids"] = [
            await self.stage(start=START - HOUR, acquisition="same-month")
        ]
        request["end"] = (START + HOUR).isoformat()
        _, apply = await self.accept(request)
        self.recorder.partial = 1
        with self.assertRaisesRegex(RuntimeError, "partial"):
            await self.writer.async_advance_history(context=self.context)
        self.assertEqual(self.store.value["operation"]["status"], "blocked")
        self.writer = self.fresh()
        return apply

    def configured(self, **changes):
        thermostat = self.context["config"].thermostats[0]
        return {
            **self.context,
            "config_revision": "e" * 64,
            "config": model.BeestatConfig(
                thermostats=(replace(thermostat, **changes),), sensors=()
            ),
        }

    async def test_blocked_operation_replays_after_unrelated_configuration_change(
        self,
    ):
        apply = await self.blocked_operation()
        changed = self.configured(
            temperature_entity_id="sensor.moved", filter_max_age_days=7
        )
        await self.writer.async_accept_history(apply, context=changed)
        while self.writer.has_pending_history:
            await self.writer.async_advance_history(context=changed)
        self.assertEqual(self.writer.history_status()["status"], "completed")

    async def test_blocked_operation_refuses_replay_after_effective_change(self):
        apply = await self.blocked_operation()
        with self.assertRaisesRegex(
            core.HourlyImportError, "history_operation_replay_changed"
        ):
            await self.writer.async_accept_history(
                apply, context=self.configured(name="Renamed")
            )

    def with_sensor(self, thermostat=None, **changes):
        sensor = model.ConfiguredSensor(
            sensor_id=7,
            slug="den",
            name="Den",
            thermostat_id=1,
            thermostat_slug="zone",
            include_temperature=True,
            include_air_quality=False,
            include_co2=False,
            include_voc=False,
            occupancy_entity_id="binary_sensor.den",
        )
        config = self.context["config"]
        return {
            **self.context,
            "config_revision": "e" * 64,
            "config": replace(
                config,
                thermostats=(replace(config.thermostats[0], **(thermostat or {})),),
                sensors=(replace(sensor, **changes),),
            ),
        }

    async def test_sensor_spec_changes_refuse_replay_unrelated_ones_do_not(self):
        self.context = self.with_sensor()
        apply = await self.blocked_operation()
        for changes in (
            {"occupancy_entity_id": None},
            {"include_temperature": False},
            {"include_co2": True},
            {"name": "Study"},
            {"thermostat_id": 2},
            {"thermostat": {"slug": "zone_two"}},
        ):
            with (
                self.subTest(changes),
                self.assertRaisesRegex(
                    core.HourlyImportError, "history_operation_replay_changed"
                ),
            ):
                await self.writer.async_accept_history(
                    apply, context=self.with_sensor(**changes)
                )
        await self.writer.async_accept_history(
            apply, context=self.with_sensor(motion_entity_id="binary_sensor.moved")
        )

    def test_config_digest_is_pinned(self):
        digest = history_io._config_digest(self.with_sensor()["config"])
        self.assertEqual(
            digest,
            "a41556f1894a11758ac4d2ab51161397c05cfef8aae316354279c9f7360c4ee8",
            "A change here alters the sealed binding of in-flight operations "
            "and needs a deliberate compatibility decision.",
        )

    async def test_old_binding_ignores_timezone_revision_only_difference(self):
        original = writer.HistoryWriter.binding

        def old_binding(owner, context):
            result = original(owner, context)
            del result["config_digest"]
            return {
                **result,
                "config_revision": context["config_revision"],
                "timezone_revision": 1,
            }

        with unittest.mock.patch.object(writer.HistoryWriter, "binding", old_binding):
            _, apply = await self.accept()
        restarted = {**self.context, "timezone_revision": 0}
        self.writer = self.fresh()
        replay = await self.writer.async_accept_history(apply, context=restarted)
        self.assertEqual(replay["status"], "accepted")

    async def test_old_binding_keeps_whole_configuration_comparison(self):
        original = writer.HistoryWriter.binding

        def old_binding(owner, context):
            result = original(owner, context)
            del result["config_digest"]
            return {**result, "config_revision": context["config_revision"]}

        with unittest.mock.patch.object(writer.HistoryWriter, "binding", old_binding):
            apply = await self.blocked_operation()
        manifest = next(
            json.loads(content)
            for (kind, _), content in self.store.objects.items()
            if kind == "operation" and b"config_revision" in content
        )
        self.assertNotIn("config_digest", manifest["binding"])
        with self.assertRaisesRegex(
            core.HourlyImportError, "history_operation_replay_changed"
        ):
            await self.writer.async_accept_history(
                apply, context=self.configured(temperature_entity_id="sensor.moved")
            )
        await self.writer.async_accept_history(apply, context=self.context)
        await self.complete()
        self.assertEqual(self.writer.history_status()["status"], "completed")

    async def test_third_native_state_holds_without_replacing_intent(self):
        _, apply = await self.accept()
        self.store.fail_read_kind = "proof"
        with self.assertRaises(OSError):
            await self.writer.async_advance_history(context=self.context)
        pending = deepcopy(self.store.value["pending"])
        self.store.fail_read_kind = None
        self.recorder.rows[NATIVE][START] = HourlyStatisticRow(START, mean=99)
        before = len(self.recorder.submissions)
        await self.writer.async_accept_history(apply, context=self.context)
        with self.assertRaisesRegex(core.HourlyReconciliationError, "third_state"):
            await self.writer.async_advance_history(context=self.context)
        self.assertEqual(len(self.recorder.submissions), before)
        self.assertEqual(self.store.value["pending"], pending)

    async def test_cancellation_before_durable_intent_has_no_native_submission(self):
        await self.accept()
        self.store.gate = asyncio.Event()
        self.store.gate_call = self.store.calls + 1
        task = self.create_task(self.writer.async_advance_history(context=self.context))
        await wait_within(self.store.gate_entered.wait(), 3)
        self.assertIsNotNone(self.writer._state["pending"])
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.recorder.submissions, [])
        self.writer.close()
        replacement = self.fresh()
        recovery = self.create_task(replacement._load())
        await asyncio.sleep(0)
        self.assertFalse(recovery.done())
        self.store.gate.set()
        await asyncio.gather(*(task for task in self.tasks if not task.cancelled()))
        self.writer = replacement
        await recovery
        await self.complete()
        self.assertEqual(len(self.recorder.rows[NATIVE]), 2)

    async def test_context_change_after_await_blocks_plan_and_effects(self):
        request = await self.request()
        self.recorder.on_read = lambda: setattr(self, "current", False)
        result = await self.writer.async_plan_history(request, context=self.context)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.store.calls, 0)
        self.assertEqual(self.recorder.submissions, [])

    async def test_cold_adopted_marker_never_reports_unselected_ownership(self):
        self.assertEqual(self.writer.history_status()["status"], "unselected")
        await self.accept()
        self.store.value = None
        other = self.fresh()
        status = other.history_status()
        self.assertEqual(
            (status["status"], status["root_revision"], status["has_pending"]),
            ("blocked", 0, False),
        )
        self.assertEqual(other.history_configuration(self.context)["quantities"], [])
        with self.assertRaises(core.HourlyImportError):
            await other.async_writer_partition(identity())
        self.assertEqual(other.history_status()["status"], "blocked")
        self.assertEqual(self.recorder.submissions, [])

    async def test_query_is_readonly_and_pending_suppresses_exact_window(self):
        await self.accept()
        self.store.fail_read_kind = "proof"
        with self.assertRaises(OSError):
            await self.writer.async_advance_history(context=self.context)
        before = (self.store.calls, len(self.recorder.submissions))
        material = await self.writer.async_history_material(
            {
                "quantity_ids": [KEY],
                "start": START.isoformat(),
                "end": (START + 2 * HOUR).isoformat(),
            },
            context=self.context,
        )
        self.assertEqual(
            material["pending_affected"][KEY],
            [
                [START.isoformat(), (START + HOUR).isoformat()],
                [(START + HOUR).isoformat(), (START + 2 * HOUR).isoformat()],
            ],
        )
        self.assertEqual(material["hours"][KEY], [])
        self.assertEqual((self.store.calls, len(self.recorder.submissions)), before)

    async def test_accepted_correction_suppresses_all_unfinished_months(self):
        await self.accept()
        await self.complete()
        correction = await self.delta_request()
        accepted = await self.writer.async_refresh_history(
            correction, context=self.context
        )
        self.assertEqual((accepted["status"], accepted["batch_count"]), ("accepted", 2))
        request = {**correction, "contract_version": 3, "quantity_ids": [KEY]}
        for cursor in range(3):
            with self.subTest(cursor=cursor):
                # A cold reader must derive the fence from durable intent, even
                # before any batch has a pending record or between commits.
                self.writer = self.fresh()
                self.assertIsNone(self.store.value["pending"])
                before = (self.store.calls, len(self.recorder.submissions))
                material = await self.writer.async_history_material(
                    request, context=self.context
                )
                response = history_response(request, material, self.context)
                buckets = response["series"][0]["buckets"]
                self.assertEqual(
                    [bucket["value"] for bucket in buckets],
                    [1.0] * cursor + [None] * (2 - cursor),
                )
                self.assertEqual(
                    [bool(bucket["eligible_intervals"]) for bucket in buckets],
                    [True] * cursor + [False] * (2 - cursor),
                )
                self.assertEqual(
                    len(material["pending_affected"].get(KEY, [])), 2 - cursor
                )
                self.assertEqual(
                    (self.store.calls, len(self.recorder.submissions)), before
                )
                if cursor < 2:
                    await self.writer.async_advance_history(context=self.context)

    async def test_blocked_before_pending_suppresses_old_proof_until_recovery(self):
        await self.accept()
        await self.complete()
        correction = await self.delta_request()
        await self.writer.async_refresh_history(correction, context=self.context)
        original = self.recorder.on_read

        def failed_read():
            raise OSError("snapshot unavailable before pending intent")

        self.recorder.on_read = failed_read
        with self.assertRaisesRegex(OSError, "snapshot unavailable"):
            await self.writer.async_advance_history(context=self.context)
        self.recorder.on_read = original
        self.assertIsNone(self.store.value["pending"])
        self.assertEqual(self.store.value["operation"]["status"], "blocked")
        self.writer = self.fresh()
        request = {**correction, "contract_version": 3, "quantity_ids": [KEY]}
        material = await self.writer.async_history_material(
            request, context=self.context
        )
        response = history_response(request, material, self.context)
        self.assertTrue(
            all(bucket["value"] is None for bucket in response["series"][0]["buckets"])
        )
        self.assertEqual(response["series"][0]["summary"]["eligible_hours"], 0)
        self.assertEqual(
            [row.mean for row in self.recorder.rows[NATIVE].values()], [50, 50]
        )
        operation = json.loads(
            await self.store.async_read_object(
                "operation", self.store.value["operation"]["object"]
            )
        )
        await self.writer.async_accept_history(
            {
                **operation["request"],
                "plan_digest": self.store.value["operation"]["plan_digest"],
            },
            context=self.context,
        )
        await self.complete()
        material = await self.writer.async_history_material(
            request, context=self.context
        )
        response = history_response(request, material, self.context)
        self.assertEqual(
            [bucket["value"] for bucket in response["series"][0]["buckets"]], [1.0, 1.0]
        )

    async def test_only_daily_queries_read_the_legacy_source(self):
        await self.accept()
        await self.complete()
        for period in (None, "hour", "day"):
            with self.subTest(period=period):
                self.recorder.reads.clear()
                request = {
                    "quantity_ids": [KEY],
                    "start": (START - timedelta(days=2)).isoformat(),
                    "end": (START + 2 * HOUR).isoformat(),
                }
                if period is not None:
                    request["period"] = period
                await self.writer.async_history_material(request, context=self.context)
                read_ids = {item[0] for item in self.recorder.reads}
                self.assertIn(NATIVE, read_ids)
                self.assertEqual(
                    "beestat:zone_fan_runtime_hours" in read_ids, period == "day"
                )

    async def test_query_response_key_sets_are_a_consumer_contract(self):
        # This lives with the writer tests because only here are operation
        # and descriptors real writer output rather than fixtures. The
        # measurement and legacy-day shapes are pinned in
        # tests/test_hourly_history_query.py, every kind's descriptor in
        # tests/test_hourly_history_values.py.
        await self.accept()
        await self.complete()
        responses = {}
        for period, start, page_size in (
            ("hour", START, 1),
            ("day", START - timedelta(days=2), 4096),
        ):
            request = {
                "contract_version": 3,
                "quantity_ids": [KEY],
                "start": start.isoformat(),
                "end": (START + 2 * HOUR).isoformat(),
                "period": period,
                "page_size": page_size,
            }
            material = await self.writer.async_history_material(
                request, context=self.context
            )
            responses[period] = history_response(request, material, self.context)
        response = responses["hour"]
        series = [*response["series"], *responses["day"]["series"]]
        # Check parents first so a dropped parent key reports the contract
        # message before the nested lookups below raise KeyError.
        contract.assert_key_sets(
            self,
            (
                ("response", [response], contract.RESPONSE),
                ("operation", [response["operation"]], contract.OPERATION),
                (
                    "unselected operation",
                    [history_root.status(None)],
                    contract.UNSELECTED_OPERATION,
                ),
                ("pagination", [response["pagination"]], contract.PAGINATION),
                ("series", series, contract.SERIES),
            ),
        )
        contract.assert_key_sets(
            self,
            (
                (
                    "descriptor",
                    [item["descriptor"] for item in series],
                    contract.DESCRIPTOR,
                ),
                (
                    "representation",
                    [item["descriptor"]["representation"] for item in series],
                    contract.REPRESENTATION,
                ),
                (
                    "amount summary",
                    [item["summary"] for item in series],
                    contract.AMOUNT_SUMMARY,
                ),
                (
                    "hour bucket",
                    response["series"][0]["buckets"],
                    contract.BUCKET,
                ),
                (
                    "day bucket",
                    responses["day"]["series"][0]["buckets"],
                    contract.DAY_BUCKET,
                ),
            ),
        )

    async def test_query_guard_accepts_cold_cache_and_rejects_durable_change(self):
        await self.accept()
        cold = self.fresh()
        material = await cold.async_history_material(
            {
                "quantity_ids": [KEY],
                "start": START.isoformat(),
                "end": (START + 2 * HOUR).isoformat(),
            },
            context=self.context,
        )
        self.assertIsNone(cold._state)
        self.assertGreater(material["root_revision"], 0)
        await cold.async_check_history_material(material, context=self.context)
        await self.writer.async_advance_history(context=self.context)
        with self.assertRaisesRegex(
            core.HourlyImportError, "history_query_root_changed"
        ):
            await cold.async_check_history_material(material, context=self.context)

    async def test_query_guard_rejects_writer_intent_during_root_fence_read(self):
        await self.accept()
        cold = self.fresh()
        material = await cold.async_history_material(
            {
                "quantity_ids": [KEY],
                "start": START.isoformat(),
                "end": (START + 2 * HOUR).isoformat(),
            },
            context=self.context,
        )
        reached, release = asyncio.Event(), asyncio.Event()
        check_fence = cold._check_history_root_fence

        async def pause_first_fence(state):
            if not reached.is_set():
                reached.set()
                await release.wait()
            await check_fence(state)

        cold._check_history_root_fence = pause_first_fence
        task = self.create_task(
            cold.async_check_history_material(material, context=self.context)
        )
        try:
            await reached.wait()
            await cold.async_advance_history(context=self.context)
        finally:
            release.set()
        with self.assertRaisesRegex(
            core.HourlyImportError, "history_query_root_changed"
        ):
            await task

    async def test_query_guard_rejects_completed_fence_during_negative_read(self):
        await self.accept()
        await self.complete()
        cold = self.fresh()
        material = await cold.async_history_material(
            {
                "quantity_ids": [KEY],
                "start": START.isoformat(),
                "end": (START + HOUR).isoformat(),
            },
            context=self.context,
        )
        root_before, entry_before = (
            deepcopy(self.store.value),
            deepcopy(self.entry.data),
        )
        reached, release = asyncio.Event(), asyncio.Event()
        read = self.store.async_read_object

        async def pause_negative_read(kind, reference):
            try:
                return await read(kind, reference)
            except FileNotFoundError:
                if kind == "operation" and not reached.is_set():
                    reached.set()
                    await release.wait()
                raise

        self.store.async_read_object = pause_negative_read
        task = self.create_task(
            cold.async_check_history_material(material, context=self.context)
        )
        try:
            await wait_within(reached.wait(), 3)
            await self.writer._invalidate_history_root(root_before["token"])
            self.assertFalse(self.writer.has_pending_store_save())
            self.assertEqual(self.store.value, root_before)
            self.assertEqual(self.entry.data, entry_before)
            self.assertIsNone(cold._state)
        finally:
            release.set()
        with self.assertRaisesRegex(core.HourlyImportError, "root_changed"):
            await wait_within(task, 3)

    async def test_plan_blocks_with_the_reason_when_saved_descriptor_drifted(self):
        await self.accept()
        await self.complete()
        request = await self.request(
            operation_id="after-drift",
            expected_revision=self.writer._state["revision"],
        )
        with unittest.mock.patch.object(representation, "METHOD_VERSION", "drifted"):
            plan = await self.writer.async_plan_history(request, context=self.context)
        self.assertEqual(plan["status"], "blocked", plan)
        self.assertEqual(
            plan["blocking_reasons"], ["history_saved_quantity_contract_changed"]
        )

    async def test_initial_native_identity_collision_blocks_without_saves(self):
        self.recorder.metadata[NATIVE] = {"statistic_id": NATIVE}
        plan = await self.writer.async_plan_history(
            await self.request(), context=self.context
        )
        self.assertEqual(plan["status"], "blocked")
        self.assertEqual(self.store.calls, 0)

    async def test_gap_policy_survives_replay_and_routine_refresh(self):
        request = await self.request(archive_policy="provider_gaps")
        _, apply = await self.accept(request)
        self.assertEqual(
            (await self.writer.async_accept_history(apply, context=self.context))[
                "status"
            ],
            "accepted",
        )
        await self.complete()
        old_sources = set(self.store.value["history"]["source_ids"])
        empty = await self.stage(acquisition="empty-gap-policy", empty=True)
        await self.writer.async_refresh_history(
            {
                "source_ids": [empty],
                "start": START.isoformat(),
                "end": (START + 2 * HOUR).isoformat(),
            },
            context=self.context,
        )
        await self.complete()
        self.assertTrue(old_sources <= set(self.store.value["history"]["source_ids"]))
        operation = json.loads(
            await self.store.async_read_object(
                "operation", self.store.value["operation"]["object"]
            )
        )
        self.assertEqual(operation["request"]["archive_policy"], "provider_gaps")

    async def test_empty_routine_window_preserves_admitted_values_and_source_ids(self):
        await self.accept()
        await self.complete()
        old_sources = set(self.store.value["history"]["source_ids"])
        empty = await self.stage(acquisition="empty-later", empty=True)
        result = await self.writer.async_refresh_history(
            {
                "source_ids": [empty],
                "start": START.isoformat(),
                "end": (START + 2 * HOUR).isoformat(),
            },
            context=self.context,
        )
        # Nothing to rewrite: the source is admitted without a native batch.
        self.assertEqual((result["status"], result["batch_count"]), ("completed", 0))
        self.assertEqual(
            [row.mean for row in self.recorder.rows[NATIVE].values()], [50, 50]
        )
        self.assertTrue(old_sources < set(self.store.value["history"]["source_ids"]))

    async def test_interrupted_batchless_accept_resumes_and_keeps_adoption(self):
        await self.accept()
        await self.complete()
        empty = await self.stage(acquisition="empty-later", empty=True)
        original = self.store.async_save

        async def interrupted(value):
            if value["phase"] == "hourly" and value["operation"]["batch_count"] == 0:
                raise OSError("synthetic restart before the marker step")
            await original(value)

        self.store.async_save = interrupted
        with self.assertRaises(OSError):
            await self.writer.async_refresh_history(
                {
                    "source_ids": [empty],
                    "start": START.isoformat(),
                    "end": (START + 2 * HOUR).isoformat(),
                },
                context=self.context,
            )
        self.store.async_save = original
        saved = self.store.value
        self.assertEqual(
            (saved["phase"], saved["operation"]["status"]), ("prepared", "completed")
        )
        # The entry worker starts on has_pending and owns the marker step.
        self.assertTrue(history_root.status(saved)["has_pending"])
        self.writer = self.fresh()
        result = await self.writer.async_advance_history(context=self.context)
        self.assertEqual(result["status"], "completed")
        saved = self.store.value
        self.assertEqual(saved["phase"], "hourly")
        self.assertFalse(self.writer.has_pending_history)
        self.assertEqual(
            saved["history"]["selections"][KEY]["descriptor"]["writer_status"],
            "adopted",
        )

    async def test_plan_conflict_is_readonly_but_routine_conflict_durably_holds(self):
        await self.accept()
        await self.complete()
        incoming = await self.stage(acquisition="disputed", fan=300)
        before = (self.store.calls, len(self.recorder.submissions))
        request = await self.request(
            source_ids=[incoming],
            expected_revision=self.store.value["revision"],
            operation_id="inspect-dispute",
        )
        plan = await self.writer.async_plan_history(request, context=self.context)
        self.assertEqual(plan["status"], "planned")
        self.assertEqual((self.store.calls, len(self.recorder.submissions)), before)
        self.assertNotIn("source_holds", self.store.value["history"])
        coverage = self.store.value["history"]["coverage_revision"]
        result = await self.writer.async_refresh_history(
            {
                "source_ids": [incoming],
                "start": request["start"],
                "end": request["end"],
            },
            context=self.context,
        )
        self.assertEqual(result["error"], "source_conflict")
        self.assertEqual(self.store.value["history"]["coverage_revision"], coverage)
        self.assertIsNone(self.store.value["pending"])
        self.assertEqual(len(self.recorder.submissions), before[1])
        self.writer = self.fresh()
        material = await self.writer.async_history_material(
            request, context=self.context
        )
        self.assertEqual(len(material["source_holds"][KEY]), 2)
        self.assertEqual(material["source_holds"][KEY][0]["source_ids"], [incoming])
        # A reviewed quarantining operation clears only its committed hold batch.
        request["expected_revision"] = self.store.value["revision"]
        await self.accept(request)
        await self.writer.async_advance_history(context=self.context)
        material = await self.writer.async_history_material(
            request, context=self.context
        )
        self.assertEqual(len(material["source_holds"][KEY]), 1)
        self.assertIsNone(self.recorder.rows[NATIVE][START].mean)
        await self.complete()
        self.assertFalse(self.store.value["history"]["source_holds"])

    async def test_retained_refresh_does_not_clear_a_held_conflict(self):
        first = await self.stage(horizon=START + timedelta(minutes=55))
        await self.accept(await self.request(source_ids=[first]))
        await self.complete()
        # The disputed source contradicts hour 0 and alone makes hour 1 ready.
        incoming = await self.stage(acquisition="disputed", fan=300)
        window = {
            "start": START.isoformat(),
            "end": (START + 2 * HOUR).isoformat(),
        }
        held = await self.writer.async_refresh_history(
            {"source_ids": [incoming], **window}, context=self.context
        )
        self.assertEqual(held["error"], "source_conflict")
        holds = deepcopy(self.store.value["history"]["source_holds"])
        submissions = len(self.recorder.submissions)
        result = await self.writer.async_refresh_history(
            {"source_ids": [], **window}, context=self.context
        )
        self.assertEqual(result["error"], "source_conflict", result)
        self.assertFalse(result["has_pending"])
        self.assertEqual(self.store.value["history"]["source_holds"], holds)
        self.assertEqual(len(self.recorder.submissions), submissions)
        self.assertIsNotNone(self.recorder.rows[NATIVE][START].mean)

    async def test_failed_hold_save_blocks_old_verified_view_after_restart(self):
        await self.accept()
        await self.complete()
        incoming = await self.stage(acquisition="disputed", fan=300)
        request = {
            "source_ids": [incoming],
            "quantity_ids": [KEY],
            "start": START.isoformat(),
            "end": (START + 2 * HOUR).isoformat(),
        }
        old_token = self.store.value["token"]
        old_entry = deepcopy(self.entry.data)
        self.store.fail = self.store.calls + 1
        with self.assertRaises(OSError):
            await self.writer.async_refresh_history(request, context=self.context)
        self.assertEqual(self.store.value["token"], old_token)
        self.assertNotEqual(self.entry.data[core.MARKER]["token"], old_token)
        # A Core crash may lose the delayed config-entry marker update.
        self.entry.data = old_entry
        self.writer = self.fresh()
        with self.assertRaisesRegex(core.HourlyImportError, "root_invalidated"):
            await self.writer.async_history_material(request, context=self.context)
        with self.assertRaises(core.HourlyImportError):
            await self.writer.async_writer_partition(identity())

    async def test_cancelled_fence_write_blocks_concurrent_admission_until_same_write_settles(
        self,
    ):
        await self.accept()
        await self.complete()
        original = self.store.async_write_object
        entered, release = asyncio.Event(), asyncio.Event()

        async def gated(kind, content):
            if (
                kind == "operation"
                and json.loads(content).get("kind") == "history_invalidated_root"
            ):
                entered.set()
                await release.wait()
            return await original(kind, content)

        self.store.async_write_object = gated
        token = self.store.value["token"]
        task = self.create_task(self.writer._invalidate_history_root(token))
        await wait_within(entered.wait(), 3)
        self.assertEqual(self.writer.history_status()["status"], "blocked")
        request = {
            "quantity_ids": [KEY],
            "start": START.isoformat(),
            "end": (START + HOUR).isoformat(),
        }
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.writer.has_pending_store_save())
        other = self.fresh()
        with self.assertRaisesRegex(core.HourlyImportError, "write_pending"):
            await other.async_history_material(request, context=self.context)
        takeover = self.create_task(other.async_writer_partition(identity()))
        await asyncio.sleep(0)
        self.assertFalse(takeover.done())
        release.set()
        await asyncio.gather(
            *(
                pending
                for pending in self.tasks
                if not pending.cancelled() and pending is not takeover
            )
        )
        with self.assertRaises(core.HourlyImportError):
            await takeover
        with self.assertRaisesRegex(core.HourlyImportError, "root_invalidated"):
            await other.async_history_material(request, context=self.context)

    async def test_fence_is_idempotent_and_corrupt_or_unreadable_is_never_absence(self):
        await self.accept()
        await self.complete()
        token = self.store.value["token"]
        reference = await self.writer._invalidate_history_root(token)
        before = len(self.store.objects)
        self.assertEqual(await self.writer._invalidate_history_root(token), reference)
        self.assertEqual(len(self.store.objects), before)
        self.hass.data.clear()
        self.store.objects["operation", reference] = b"corrupt"
        other = self.fresh()
        request = {
            "quantity_ids": [KEY],
            "start": START.isoformat(),
            "end": (START + HOUR).isoformat(),
        }
        with self.assertRaisesRegex(core.HourlyImportError, "fence_corrupt"):
            await other.async_history_material(request, context=self.context)
        original = self.store.async_read_object

        async def unreadable(kind, digest):
            if kind == "operation" and digest == reference:
                raise PermissionError("fence unreadable")
            return await original(kind, digest)

        self.store.async_read_object = unreadable
        with self.assertRaisesRegex(core.HourlyImportError, "fence_unreadable"):
            await self.fresh().async_history_material(request, context=self.context)

    async def test_root_only_rollback_remains_fenced_but_consistent_restore_matches(
        self,
    ):
        await self.accept()
        await self.complete()
        old_root, old_entry, old_objects = (
            deepcopy(self.store.value),
            deepcopy(self.entry.data),
            deepcopy(self.store.objects),
        )
        incoming = await self.stage(acquisition="disputed", fan=300)
        request = {
            "source_ids": [incoming],
            "quantity_ids": [KEY],
            "start": START.isoformat(),
            "end": (START + 2 * HOUR).isoformat(),
        }
        await self.writer.async_refresh_history(request, context=self.context)
        successor = await self.writer.async_history_material(
            request, context=self.context
        )
        self.assertEqual(len(successor["source_holds"][KEY]), 2)
        self.assertTrue(self.store.value["history"]["invalidation_fences"])
        self.store.value, self.entry.data = old_root, old_entry
        self.hass.data.clear()
        with self.assertRaisesRegex(core.HourlyImportError, "root_invalidated"):
            await self.fresh().async_history_material(request, context=self.context)
        self.store.objects = old_objects
        restored = await self.fresh().async_history_material(
            request, context=self.context
        )
        self.assertFalse(restored["source_holds"][KEY])
        self.assertEqual(len(restored["hours"][KEY]), 2)

    async def test_failed_fence_write_has_no_success_claim_or_native_effect(self):
        await self.accept()
        await self.complete()
        before = (
            deepcopy(self.store.value),
            deepcopy(self.entry.data),
            len(self.recorder.submissions),
        )
        self.store.fail_object_kind = "operation"
        with self.assertRaises(OSError):
            await self.writer._invalidate_history_root(self.store.value["token"])
        self.assertEqual(self.writer.history_status()["status"], "blocked")
        self.assertEqual(
            (self.store.value, self.entry.data, len(self.recorder.submissions)), before
        )

    async def test_failed_seal_leaves_the_root_and_recorder_untouched(self):
        plan = await self.writer.async_plan_history(
            await self.request(), context=self.context
        )
        apply = {**plan["request"], "plan_digest": plan["plan_digest"]}
        before = deepcopy(self.store.value)
        # A batch names a proof only once it is written; an orphan proof is inert.
        for kind in ("proof", "operation"):
            self.store.fail_object_kind = kind
            with self.assertRaises(OSError):
                await self.writer.async_accept_history(apply, context=self.context)
            self.assertEqual(self.store.value, before)
            self.assertFalse(
                [key for key in self.store.objects if key[0] == "operation"]
            )
        self.assertTrue([key for key in self.store.objects if key[0] == "proof"])
        self.assertEqual(self.recorder.submissions, [])
        self.store.fail_object_kind = None
        await self.writer.async_accept_history(apply, context=self.context)
        await self.complete()
        self.assertEqual(self.writer.history_status()["status"], "completed")

    async def test_baseline_is_window_bounded_and_empty_refresh_has_no_effect(self):
        await self.accept()
        await self.complete()
        request = {"start": START.isoformat(), "end": (START + HOUR).isoformat()}
        baseline = await self.writer.async_history_source_points(
            request, context=self.context
        )
        resource = baseline["resources"]["runtime_thermostat:1"]
        self.assertEqual(len(resource["rows"]), 12)
        self.assertEqual(len(resource["slots"]), 12)
        self.assertEqual(
            baseline["baseline_digest"],
            history_contract.digest(
                {
                    key: value
                    for key, value in baseline.items()
                    if key != "baseline_digest"
                }
            ),
        )
        before = (
            self.store.calls,
            len(self.store.objects),
            len(self.recorder.submissions),
        )
        await self.writer.async_refresh_history(
            {**request, "source_ids": []}, context=self.context
        )
        self.assertEqual(
            (self.store.calls, len(self.store.objects), len(self.recorder.submissions)),
            before,
        )

    async def test_oversized_month_catalog_selects_bounded_window_without_public_cap_relaxation(
        self,
    ):
        # This isolated catalog check needs the real size limit and parsers,
        # but not thousands of thread handoffs from the in-memory store.
        # Native service/runtime tests separately verify executor placement.
        async def process_source_job(function, *args):
            return function(*args)

        self.store.async_process_source_job = process_source_job
        await self.accept()
        await self.complete()
        root = deepcopy(self.store.value)
        history = root["history"]
        month = START.strftime("%Y-%m")
        catalog = json.loads(
            await self.store.async_read_object(
                "operation", history["source_catalog"][month]
            )
        )
        old_start = START - timedelta(days=10)
        older_ids = [
            await self.stage(
                start=old_start, hours=1, acquisition=f"catalog-retained-{index}"
            )
            for index in range(history_contract.MAX_SOURCE_CHUNKS)
        ]
        catalog["source_ids"] = sorted(set(catalog["source_ids"]) | set(older_ids))
        self.assertEqual(
            len(catalog["source_ids"]), history_contract.MAX_SOURCE_CHUNKS + 1
        )
        history["source_catalog"][month] = await self.store.async_write_object(
            "operation", history_contract.canonical_json(catalog)
        )
        history["first_provider"]["runtime_thermostat:1"] = old_start.isoformat()
        history["source_revision"] = history_contract.digest(
            {
                "catalog": history["source_catalog"],
                "first_provider": history["first_provider"],
                "provider_order": history["provider_order"],
                "provider_supersedes": history["provider_supersedes"],
            }
        )
        root["revision"] += 1
        self.store.value = history_root.sealed(root)
        self.writer = self.fresh()
        reads = []
        original_read = self.store.async_read_object

        async def traced(kind, reference):
            if kind == "source":
                reads.append(reference)
            return await original_read(kind, reference)

        self.store.async_read_object = traced
        old_seal = json.loads(await original_read("manifest", older_ids[0]))
        request = {
            "start": START.isoformat(),
            "end": (START + 2 * HOUR).isoformat(),
            "source_ids": [],
        }
        baseline = await self.writer.async_history_source_points(
            request, context=self.context
        )
        self.assertEqual(len(baseline["resources"]["runtime_thermostat:1"]["rows"]), 24)
        self.assertEqual(
            baseline["first_provider"]["runtime_thermostat:1"], old_start.isoformat()
        )
        self.assertNotIn(old_seal["sha256"], reads)
        saved, object_count = deepcopy(self.store.value), len(self.store.objects)
        self.assertEqual(
            await self.writer.async_refresh_history(request, context=self.context),
            {"status": "unchanged", "changed_rows": 0},
        )
        self.assertEqual(self.store.value, saved)
        self.assertEqual(len(self.store.objects), object_count)
        operation = json.loads(
            await original_read("operation", root["operation"]["object"])
        )
        with self.assertRaisesRegex(core.HourlyImportError, "sources_invalid"):
            self.writer._history_writer().request(
                {**operation["request"], "source_ids": catalog["source_ids"]},
                self.context,
            )

    async def test_delta_corrections_keep_lineage_after_benign_configuration_revision(
        self,
    ):
        await self.accept()
        await self.complete()
        self.context["config_revision"] = "d" * 64
        request = await self.delta_request()
        result = await self.writer.async_refresh_history(request, context=self.context)
        self.assertEqual(result["status"], "accepted")
        await self.complete()
        self.assertEqual(
            [row.mean for row in self.recorder.rows[NATIVE].values()], [100, 100]
        )
        self.assertEqual(
            self.store.value["history"]["provider_supersedes"]["runtime_thermostat:1"][
                "routine-delta"
            ],
            ["read-one"],
        )
        invalid = await self.delta_request(fan=None, acquisition="invalid-later")
        await self.writer.async_refresh_history(invalid, context=self.context)
        await self.complete()
        self.assertTrue(
            all(row.mean is None for row in self.recorder.rows[NATIVE].values())
        )
        material = await self.writer.async_history_material(
            {**invalid, "quantity_ids": [KEY]}, context=self.context
        )
        self.assertTrue(
            all(row["status"] == "invalid_slots" for row in material["hours"][KEY])
        )

    async def test_stale_delta_baseline_cannot_create_a_new_operation(self):
        await self.accept()
        await self.complete()
        stale = await self.delta_request(acquisition="stale")
        current = await self.delta_request(fan=75, acquisition="accepted-first")
        await self.writer.async_refresh_history(current, context=self.context)
        await self.complete()
        before = deepcopy(self.store.value)
        with self.assertRaisesRegex(core.HourlyImportError, "delta_baseline_changed"):
            await self.writer.async_refresh_history(stale, context=self.context)
        self.assertEqual(self.store.value, before)

    async def test_offsetless_semantically_equal_provider_rows_do_not_make_delta(self):
        await self.accept()
        await self.complete()
        request = await self.delta_request(fan=150, offsetless=True)
        self.assertEqual(request["source_ids"], [])

    async def test_retained_complete_provisional_hour_closes_only_through_journal(self):
        self.context["evaluated_at"] = (
            START + HOUR + timedelta(minutes=57)
        ).isoformat()
        await self.accept()
        await self.complete()
        self.assertNotIn(START + HOUR, self.recorder.rows[NATIVE])
        sources_before = {
            key for key in self.store.objects if key[0] in {"source", "manifest"}
        }
        self.context["evaluated_at"] = (START + 3 * HOUR).isoformat()
        request = {
            "start": START.isoformat(),
            "end": (START + 2 * HOUR).isoformat(),
            "source_ids": [],
        }
        before = self.store.value["history"]["coverage_revision"]
        accepted = await self.writer.async_refresh_history(
            request, context=self.context
        )
        self.assertEqual(accepted["status"], "accepted")
        self.assertEqual(self.store.value["history"]["coverage_revision"], before)
        self.assertNotIn(START + HOUR, self.recorder.rows[NATIVE])
        await self.complete()
        self.assertEqual(self.recorder.rows[NATIVE][START + HOUR].mean, 50)
        self.assertEqual(
            {key for key in self.store.objects if key[0] in {"source", "manifest"}},
            sources_before,
        )
        saved = deepcopy(self.store.value)
        objects = len(self.store.objects)
        self.assertEqual(
            await self.writer.async_refresh_history(request, context=self.context),
            {"status": "unchanged", "changed_rows": 0},
        )
        self.assertEqual(self.store.value, saved)
        self.assertEqual(len(self.store.objects), objects)

    async def test_newly_closed_batch_cannot_bypass_later_native_drift(self):
        self.context["evaluated_at"] = (
            START + HOUR + timedelta(minutes=57)
        ).isoformat()
        await self.accept()
        await self.complete()
        self.context["evaluated_at"] = (START + 3 * HOUR).isoformat()
        self.recorder.rows[NATIVE][START] = HourlyStatisticRow(START, mean=99)
        saved = deepcopy(self.store.value)
        before = (len(self.store.objects), len(self.recorder.submissions))
        original_plan = writer.HistoryWriter.plan

        async def newly_closed_month_first(owner, *args, **kwargs):
            manifest, batches, state = await original_plan(owner, *args, **kwargs)
            # Validation must protect all months regardless of batch order.
            return manifest, list(reversed(batches)), state

        with (
            unittest.mock.patch.object(
                writer.HistoryWriter, "plan", newly_closed_month_first
            ),
            self.assertRaisesRegex(
                core.HourlyImportError, "history_routine_native_row_changed"
            ),
        ):
            await self.writer.async_refresh_history(
                {
                    "start": START.isoformat(),
                    "end": (START + 2 * HOUR).isoformat(),
                    "source_ids": [],
                },
                context=self.context,
            )
        self.assertEqual(self.store.value, saved)
        self.assertEqual(
            (len(self.store.objects), len(self.recorder.submissions)), before
        )
        self.assertEqual(self.recorder.rows[NATIVE][START].mean, 99)
        self.assertNotIn(START + HOUR, self.recorder.rows[NATIVE])

    async def test_routine_refresh_reports_changed_or_missing_native_row(self):
        await self.accept()
        await self.complete()
        request = {
            "start": START.isoformat(),
            "end": (START + 2 * HOUR).isoformat(),
            "source_ids": [],
        }
        correction = await self.delta_request()
        original = self.recorder.rows[NATIVE][START]
        saved = deepcopy(self.store.value)
        before = (len(self.store.objects), len(self.recorder.submissions))
        for replacement in (HourlyStatisticRow(START, mean=99), None):
            with self.subTest(replacement=replacement):
                if replacement is None:
                    del self.recorder.rows[NATIVE][START]
                else:
                    self.recorder.rows[NATIVE][START] = replacement
                for refresh in (request, correction):
                    with self.assertRaisesRegex(
                        core.HourlyImportError, "history_routine_native_row_changed"
                    ):
                        await self.writer.async_refresh_history(
                            refresh, context=self.context
                        )
                self.assertEqual(self.store.value, saved)
                self.assertEqual(
                    (len(self.store.objects), len(self.recorder.submissions)), before
                )
                self.assertEqual(self.recorder.rows[NATIVE].get(START), replacement)
                self.recorder.rows[NATIVE][START] = original
        self.assertEqual(
            await self.writer.async_refresh_history(request, context=self.context),
            {"status": "unchanged", "changed_rows": 0},
        )

    async def test_retained_rows_without_adequate_source_horizon_never_gain_credit(
        self,
    ):
        source_id = await self.stage(horizon=START + HOUR + timedelta(minutes=50))
        request = await self.request(source_ids=[source_id])
        await self.accept(request)
        await self.complete()
        saved = deepcopy(self.store.value)
        self.context["evaluated_at"] = (START + 5 * HOUR).isoformat()
        result = await self.writer.async_refresh_history(
            {"source_ids": [], "start": request["start"], "end": request["end"]},
            context=self.context,
        )
        self.assertEqual(result, {"status": "unchanged", "changed_rows": 0})
        self.assertEqual(self.store.value, saved)
        self.assertNotIn(START + HOUR, self.recorder.rows[NATIVE])

    async def test_adopted_v3_status_uses_its_root_and_rejects_retired_writers(self):
        await self.accept()
        await self.complete()
        self.assertEqual(self.writer.status()["mode"], "history")
        self.assertEqual(self.writer.status()["revision"], self.store.value["revision"])
        self.assertFalse(self.writer.status()["pending"])
        saved = deepcopy(self.store.value)
        for change in (
            {"version": 1},
            {"legacy_v2": {"series": {}}},
            {"pending": {"generation": 2, "intent": {}}},
        ):
            with self.subTest(change=change):
                self.store.value = history_root.sealed({**saved, **change})
                with self.assertRaises(core.HourlyImportError):
                    await self.fresh().async_writer_partition(identity())
        self.store.value = saved
        self.assertEqual(
            (
                await self.fresh().async_writer_partition(identity())
            ).legacy_statistic_ids,
            frozenset(),
        )

    async def test_unselected_entry_keeps_daily_writer_but_missing_adopted_root_blocks(
        self,
    ):
        partition = await self.writer.async_writer_partition(identity())
        self.assertFalse(partition.has_hourly)
        self.assertEqual(
            partition.legacy_statistic_ids, {"beestat:zone_fan_runtime_hours"}
        )
        self.entry.data[core.MARKER] = {"version": 3, "token": "a" * 64}
        with self.assertRaises(core.HourlyImportError):
            await self.fresh().async_writer_partition(identity())
        self.assertFalse(self.recorder.submissions)

    async def test_legacy_partition_freezes_only_adopted_physical_quantity(self):
        await self.accept()
        current = identity()
        current["resources"]["beestat:zone_cool_runtime_hours_hourly_v2"] = {
            "thermostat_id": 1,
            "sensor_id": None,
            "quantity": "cool_runtime_hours",
        }
        partition = await self.writer.async_writer_partition(current)
        self.assertEqual(
            partition.legacy_statistic_ids, {"beestat:zone_cool_runtime_hours"}
        )
        self.assertTrue(partition.has_hourly)

    async def test_cold_partition_preserves_daily_voc_and_unmapped_sensors_after_rename_or_disable(
        self,
    ):
        await self.accept()
        await self.complete()
        bound = identity()
        original = next(iter(bound["resources"]))
        voc = "beestat:room_voc_concentration_hourly_v2"
        orphan = "beestat:unmapped_temperature_hourly_v2"
        bound["resources"][voc] = {
            "thermostat_id": 1,
            "sensor_id": 10,
            "quantity": "voc_concentration",
        }
        bound["resources"][orphan] = {
            "thermostat_id": None,
            "sensor_id": 11,
            "quantity": "temperature",
        }
        renamed = deepcopy(bound)
        renamed["resources"]["beestat:renamed_fan_runtime_hours_hourly_v2"] = renamed[
            "resources"
        ].pop(original)
        disabled = deepcopy(bound)
        disabled["resources"].pop(original)
        empty = {**bound, "resources": {}}
        saved, saves, reads = (
            deepcopy(self.store.value),
            self.store.calls,
            list(self.recorder.reads),
        )
        for current in (bound, renamed, disabled, empty):
            with self.subTest(resources=current["resources"]):
                result = await self.fresh().async_writer_partition(current)
                self.assertTrue(result.has_hourly)
                expected = (
                    {voc.removesuffix("_hourly_v2"), orphan.removesuffix("_hourly_v2")}
                    if current["resources"]
                    else set()
                )
                self.assertEqual(result.legacy_statistic_ids, expected)
        self.assertEqual(self.store.value, saved)
        self.assertEqual(self.store.calls, saves)
        self.assertEqual(self.recorder.reads, reads)

    async def test_voc_admission_writes_and_freezes_only_selected_daily_series(self):
        voc_id = "beestat:room_voc_concentration_hourly_v2"
        key = "sensor:10:voc_concentration"
        bound = identity()
        bound["resources"][voc_id] = {
            "thermostat_id": 1,
            "sensor_id": 10,
            "quantity": "voc_concentration",
        }
        self.context["identity"] = bound
        self.context["config"] = replace(
            self.context["config"],
            sensors=(
                model.ConfiguredSensor(
                    sensor_id=10,
                    slug="room",
                    name="Room",
                    thermostat_id=1,
                    thermostat_slug="zone",
                    include_temperature=False,
                    include_air_quality=False,
                    include_co2=False,
                    include_voc=True,
                ),
            ),
        )
        item = source((75, 85), start=START, cumulative=False, statistic_id=voc_id)
        item.metadata.update(unit_of_measurement="ppb", unit_class=None)
        descriptors = representation.build_history_series((item,), bound)
        self.context["descriptors"].extend(x.descriptor for x in descriptors)
        partition = await self.writer.async_writer_partition(bound)
        self.assertIn("beestat:room_voc_concentration", partition.legacy_statistic_ids)
        rows = [
            {
                "sensor_id": 10,
                "timestamp": (START + i * timedelta(minutes=5)).isoformat(),
                "voc_concentration": 75 + i // 12 * 10,
            }
            for i in range(24)
        ]
        content = json.dumps(rows).encode()
        declaration = {
            "contract_version": 3,
            "config_entry_id": self.entry.entry_id,
            "api_base": bound["api_base"],
            "account_anchors": bound["account_anchors"],
            "resource": "runtime_sensor",
            "resource_id": 10,
            "thermostat_id": 1,
            "source_kind": "provider",
            "acquisition_id": "voc-read",
            "chunk_index": 0,
            "chunk_count": 1,
            "format": "json",
            "start": START.isoformat(),
            "end": (START + 2 * HOUR).isoformat(),
            "acquired_at": self.context["evaluated_at"],
            "source_end": (START + 2 * HOUR - timedelta(minutes=5)).isoformat(),
            "unit_contract": "beestat_points_v1",
            "original_sha256": sha256(content).hexdigest(),
            "original_byte_count": len(content),
            "chunk_byte_offset": 0,
        }
        receipt = await sources.async_stage_source(
            self.store, content, declaration, sha256(content).hexdigest(), bound
        )
        request = await self.request(
            source_ids=[receipt["source_id"]], quantity_ids=[key]
        )
        await self.accept(request)
        await self.complete()
        self.writer = self.fresh()
        partition = await self.writer.async_writer_partition(bound)
        self.assertNotIn(
            "beestat:room_voc_concentration", partition.legacy_statistic_ids
        )
        self.assertIn("beestat:zone_fan_runtime_hours", partition.legacy_statistic_ids)
        request.update(contract_version=3)
        material = await self.writer.async_history_material(
            request, context=self.context
        )
        response = history_response(request, material, self.context)
        self.assertEqual(
            [b["value"] for b in response["series"][0]["buckets"]], [75, 85]
        )

    async def test_partition_rejects_rebound_alias_account_and_marker_without_effects(
        self,
    ):
        await self.accept()
        await self.complete()
        saved = deepcopy(self.store.value)
        submissions = deepcopy(self.recorder.submissions)
        original_marker = deepcopy(self.entry.data[core.MARKER])
        rebound = identity()
        next(iter(rebound["resources"].values()))["thermostat_id"] = 2
        other_account = {**identity(), "account_anchors": ["different-account"]}
        for current in (rebound, other_account):
            with (
                self.subTest(identity=current),
                self.assertRaises(core.HourlyImportError),
            ):
                await self.fresh().async_writer_partition(current)
        for marker in (None, {"version": 3, "token": "a" * 64}):
            self.entry.data[core.MARKER] = marker
            with (
                self.subTest(marker=marker),
                self.assertRaises(core.HourlyImportError),
            ):
                await self.fresh().async_writer_partition(identity())
        self.entry.data[core.MARKER] = original_marker
        self.assertEqual(self.store.value, saved)
        self.assertEqual(self.recorder.submissions, submissions)

    async def test_blocked_history_preserves_unrelated_daily_writer(
        self,
    ):
        await self.accept()
        self.store.fail_read_kind = "proof"
        with self.assertRaises(OSError):
            await self.writer.async_advance_history(context=self.context)
        current = identity()
        current["resources"]["beestat:zone_cool_runtime_hours_hourly_v2"] = {
            "thermostat_id": 1,
            "sensor_id": None,
            "quantity": "cool_runtime_hours",
        }
        partition = await self.writer.async_writer_partition(current)
        self.assertEqual(partition.hourly_blocked_reason, "history_operation_pending")
        self.assertEqual(
            partition.legacy_statistic_ids, {"beestat:zone_cool_runtime_hours"}
        )


class SupersessionContractionTest(unittest.TestCase):
    def test_retired_acquisitions_leave_the_closure_among_the_rest(self):
        resource = "runtime_thermostat:1"
        relation = {
            resource: {"b": ["a"], "c": ["b"], "d": ["c"], "e": ["b"]},
            "runtime_sensor:2": {"y": ["x"]},
        }
        retired = {resource: ["b", "c"], "runtime_sensor:2": ["x"]}
        result = source_view._contract(relation, retired)
        self.assertEqual(result, {resource: {"d": ["a"], "e": ["a"]}})
        self.assertEqual(relation[resource]["c"], ["b"])
        roots = {resource: {"a", "d", "e"}}
        kept = {
            name: older - {"b", "c"}
            for name, older in sources._provider_precedence(
                {}, relation, {resource: {"a", "b", "c", "d", "e"}}
            )[resource].items()
            if name in roots[resource]
        }
        self.assertEqual(
            sources._provider_precedence({}, result, roots)[resource], kept
        )
