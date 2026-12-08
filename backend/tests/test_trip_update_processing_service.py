from __future__ import annotations

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _service_test_bootstrap  # noqa: F401

from datetime import datetime, timezone
import unittest
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from echogtfs.enum.gtfsrt import AssignmentType
from echogtfs.enum.system import IncorrectStopIdHandling, InvalidReferencePolicy
from _realtimeprocessing_test_support import _SystemRepositoryStub, _RealtimeRepositoryStub, _GtfsRepositoryStub, make_processor
from echogtfs.services.realtimeprocessing.trip_update_processing_service import TripUpdateProcessingService

class TestTripUpdateProcessingService(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _upgrade_case() -> tuple[
        _SystemRepositoryStub, _RealtimeRepositoryStub, _GtfsRepositoryStub,
        TripUpdateProcessingService, SimpleNamespace, dict[str, Any]
    ]:
        repository = _SystemRepositoryStub()
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        gtfs_repository.list_gtfs_entity_ids = AsyncMock(
            return_value={"agency": set(), "route": {"r1"}, "stop": {"s1", "s2"}, "trip": {"nominal"}}
        )
        scheduled = datetime(2026, 8, 1, 8, 0, tzinfo=timezone.utc)
        trip = SimpleNamespace(
            id=uuid.uuid4(), data_source_id=2, trip_id="external", original_trip_id="external",
            assignment_type=AssignmentType.NO_MATCH_GENERAL.value, is_active=False,
            is_complete_stop_sequence=True, start_time="08:00:00",
            scheduled_start_time=scheduled, scheduled_end_time=scheduled,
            scheduled_start_stop_id="s1", scheduled_end_stop_id="s2",
        )
        realtime_repository.list_trips_for_data_source = AsyncMock(return_value=[trip])
        realtime_repository.list_trips_by_ids = AsyncMock(return_value=[trip])

        async def list_by_trip_ids(trip_ids: list[str]) -> list[SimpleNamespace]:
            return [trip] if "external" in trip_ids else []

        realtime_repository.list_trips_by_trip_ids = AsyncMock(side_effect=list_by_trip_ids)
        realtime_repository.list_stop_events_for_trip = AsyncMock(return_value=[
            SimpleNamespace(
                stop_id=stop_id, mapped_stop_id="mapped-s1" if index == 1 else stop_id,
                original_stop_id=stop_id,
                stop_sequence=str(index), arrival_time=scheduled, departure_time=scheduled,
                scheduled_arrival_time=scheduled, scheduled_departure_time=scheduled,
                schedule_relationship="ADDED" if index == 1 else "SCHEDULED",
                is_implied_schedule_relationship=index == 1, is_valid=True,
            )
            for index, stop_id in enumerate(("s1", "s2"), 1)
        ])
        processor = make_processor(TripUpdateProcessingService, {})
        processor._caching_service = SimpleNamespace(put_trip_id=AsyncMock(), pop_trip_id=AsyncMock())
        processor._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=("nominal", AssignmentType.MATCHED_BY_INTERMEDIATE_STOPS))
        )
        processor._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(), get_loaded_mapping_count=lambda: 0, apply_mapping=lambda entity: entity,
        )
        record = {
            "trip_id": "external", "start_time": None, "start_date": "20260801",
            "route_id": "r1", "is_complete_stop_sequence": False,
            "stop_events": [{
                "stop_id": "s2", "stop_sequence": "2",
                "arrival_time": scheduled, "departure_time": scheduled,
            }],
        }
        return repository, realtime_repository, gtfs_repository, processor, trip, record

    async def test_incremental_intermediate_match_upgrades_existing_complete_trip(self) -> None:
        repository, realtime, gtfs, processor, trip, record = self._upgrade_case()
        result = await processor.sync_records(repository, realtime, gtfs, 2, "Demo", [record])

        self.assertEqual(result, {"added": 0, "updated": 1, "deleted": 0})
        kwargs = realtime.update_trip_update_from_sync.await_args.kwargs
        self.assertEqual(kwargs["trip_uuid"], trip.id)
        self.assertEqual(kwargs["trip_id"], "nominal")
        self.assertEqual(kwargs["original_trip_id"], "external")
        self.assertEqual(kwargs["assignment_type"], AssignmentType.MATCHED_BY_INTERMEDIATE_STOPS.value)
        self.assertTrue(kwargs["activate_on_match"])
        self.assertTrue(kwargs["is_complete_stop_sequence"])
        self.assertEqual(kwargs["scheduled_start_time"], trip.scheduled_start_time)
        self.assertEqual(kwargs["start_time"], trip.start_time)
        self.assertEqual([event["stop_id"] for event in kwargs["stop_events"]], ["s1", "s2"])
        self.assertTrue(kwargs["stop_events"][0]["is_implied_schedule_relationship"])
        self.assertEqual(kwargs["stop_events"][0]["mapped_stop_id"], "mapped-s1")
        realtime.list_stop_events_for_trip.assert_awaited_once_with("external")
        realtime.delete_trips_by_trip_ids.assert_not_awaited()
        processor._caching_service.put_trip_id.assert_awaited_once_with("external", "nominal")
        self.assertFalse(processor._matching_service.match.await_args.kwargs["use_cache"])

    async def test_full_intermediate_match_replaces_stop_sequence_without_recreating_trip(self) -> None:
        repository, realtime, gtfs, processor, trip, record = self._upgrade_case()
        record["is_complete_stop_sequence"] = True
        record["start_time"] = "09:00:00"
        await processor.sync_records(repository, realtime, gtfs, 2, "Demo", [record])
        kwargs = realtime.update_trip_update_from_sync.await_args.kwargs
        self.assertEqual(kwargs["trip_uuid"], trip.id)
        self.assertEqual([event["stop_id"] for event in kwargs["stop_events"]], ["s2"])
        self.assertEqual(kwargs["start_time"], "09:00:00")
        self.assertTrue(kwargs["activate_on_match"])
        realtime.list_stop_events_for_trip.assert_not_awaited()

    async def test_other_matches_do_not_activate_existing_trips(self) -> None:
        for old_type, new_type in (
            (AssignmentType.NO_MATCH_GENERAL, AssignmentType.MATCHED_BY_START_STOP),
            (AssignmentType.NO_MATCH_AMBIGUOUS_TRIP, AssignmentType.MATCHED_BY_INTERMEDIATE_STOPS),
        ):
            with self.subTest(old_type=old_type, new_type=new_type):
                repository, realtime, gtfs, processor, trip, record = self._upgrade_case()
                trip.assignment_type = old_type.value
                processor._matching_service.match = AsyncMock(return_value=("nominal", new_type))
                await processor.sync_records(repository, realtime, gtfs, 2, "Demo", [record])
                self.assertFalse(realtime.update_trip_update_from_sync.await_args.kwargs["activate_on_match"])

    async def test_invalid_result_defers_intermediate_upgrade(self) -> None:
        for invalid in ("route", "incoming_stop", "retained_stop", "discarded_stop"):
            with self.subTest(invalid=invalid):
                repository, realtime, gtfs, processor, trip, record = self._upgrade_case()
                repository.get_data_source_invalid_reference_policy = AsyncMock(
                    return_value=InvalidReferencePolicy.KEEP_OBJECT_DISABLED
                )
                if invalid == "route":
                    record["route_id"] = "invalid"
                elif invalid in ("incoming_stop", "discarded_stop"):
                    record["stop_events"][0]["stop_id"] = "invalid"
                    if invalid == "discarded_stop":
                        repository.get_data_source_invalid_reference_policy = AsyncMock(
                            return_value=InvalidReferencePolicy.DISCARD_INVALID
                        )
                else:
                    realtime.list_stop_events_for_trip.return_value[0].is_valid = False
                await processor.sync_records(repository, realtime, gtfs, 2, "Demo", [record])
                kwargs = realtime.update_trip_update_from_sync.await_args.kwargs
                self.assertEqual(kwargs["trip_uuid"], trip.id)
                self.assertEqual(kwargs["trip_id"], "external")
                self.assertEqual(kwargs["assignment_type"], AssignmentType.NO_MATCH_GENERAL.value)
                self.assertFalse(kwargs["activate_on_match"])
                self.assertFalse(kwargs["is_trip_valid"])
                processor._caching_service.put_trip_id.assert_not_awaited()

    async def test_match_collision_fails_without_deleting_either_trip(self) -> None:
        repository, realtime, gtfs, processor, trip, record = self._upgrade_case()
        target = SimpleNamespace(id=uuid.uuid4(), trip_id="nominal", data_source_id=3)

        async def list_by_trip_ids(trip_ids: list[str]) -> list[SimpleNamespace]:
            return [trip] if "external" in trip_ids else [target]

        realtime.list_trips_by_trip_ids = AsyncMock(side_effect=list_by_trip_ids)
        with self.assertRaisesRegex(ValueError, "both trip updates already exist"):
            await processor.sync_records(repository, realtime, gtfs, 2, "Demo", [record])
        realtime.delete_trips_by_trip_ids.assert_not_awaited()
        realtime.update_trip_update_from_sync.assert_not_awaited()

    async def test_full_then_incremental_match_in_one_batch_uses_saved_baseline(self) -> None:
        repository, realtime, gtfs, processor, _, record = self._upgrade_case()
        realtime.list_trips_for_data_source = AsyncMock(return_value=[])
        state: dict[str, Any] = {}

        async def list_by_ids(ids: list[uuid.UUID]) -> list[SimpleNamespace]:
            trip = state.get("trip")
            return [trip] if trip is not None and trip.id in ids else []

        async def list_by_trip_ids(ids: list[str]) -> list[SimpleNamespace]:
            trip = state.get("trip")
            return [trip] if trip is not None and trip.trip_id in ids else []

        async def write_trip(**kwargs: Any) -> None:
            if "trip" not in state:
                state["trip"] = SimpleNamespace(
                    id=kwargs["trip_uuid"], data_source_id=kwargs["source_id"],
                    trip_id=kwargs["trip_id"], original_trip_id=kwargs["original_trip_id"],
                    assignment_type=kwargs["assignment_type"], is_active=kwargs["is_active_on_create"],
                    is_complete_stop_sequence=kwargs["is_complete_stop_sequence"],
                    start_time=kwargs["start_time"],
                    scheduled_start_time=kwargs["scheduled_start_time"],
                    scheduled_end_time=kwargs["scheduled_end_time"],
                    scheduled_start_stop_id=kwargs["scheduled_start_stop_id"],
                    scheduled_end_stop_id=kwargs["scheduled_end_stop_id"],
                )
                state["events"] = [
                    SimpleNamespace(
                        stop_id=event["stop_id"], mapped_stop_id=event["mapped_stop_id"],
                        original_stop_id=event["original_stop_id"], stop_sequence=event["stop_sequence"],
                        arrival_time=event.get("arrival_time"), departure_time=event.get("departure_time"),
                        scheduled_arrival_time=event.get("scheduled_arrival_time"),
                        scheduled_departure_time=event.get("scheduled_departure_time"),
                        schedule_relationship=event.get("schedule_relationship", "SCHEDULED"),
                        is_implied_schedule_relationship=event["is_implied_schedule_relationship"],
                        is_valid=event["is_valid"],
                    )
                    for event in kwargs["stop_events"]
                ]

        realtime.list_trips_by_ids = AsyncMock(side_effect=list_by_ids)
        realtime.list_trips_by_trip_ids = AsyncMock(side_effect=list_by_trip_ids)
        realtime.list_stop_events_for_trip = AsyncMock(side_effect=lambda _: state["events"])
        realtime.update_trip_update_from_sync = AsyncMock(side_effect=write_trip)
        processor._matching_service.match = AsyncMock(side_effect=[
            (None, AssignmentType.NO_MATCH_GENERAL),
            ("nominal", AssignmentType.MATCHED_BY_INTERMEDIATE_STOPS),
        ])
        full = {**record, "is_complete_stop_sequence": True, "start_time": "08:00:00",
                "stop_events": [{"stop_id": "s1"}, {"stop_id": "s2"}]}
        result = await processor.sync_records(repository, realtime, gtfs, 2, "Demo", [full, record])
        self.assertEqual(result, {"added": 1, "updated": 1, "deleted": 0})
        kwargs = realtime.update_trip_update_from_sync.await_args.kwargs
        self.assertEqual(kwargs["trip_uuid"], state["trip"].id)
        self.assertEqual([event["stop_id"] for event in kwargs["stop_events"]], ["s1", "s2"])
        self.assertTrue(kwargs["is_complete_stop_sequence"])
        self.assertTrue(kwargs["activate_on_match"])

    async def test_repeated_newly_matched_trip_reloads_original_id_alias(self) -> None:
        repository, realtime, gtfs, processor, _, record = self._upgrade_case()
        realtime.list_trips_for_data_source = AsyncMock(return_value=[])
        realtime.list_trips_by_trip_ids = AsyncMock(return_value=[])
        state: dict[str, Any] = {}

        async def list_by_ids(ids: list[uuid.UUID]) -> list[SimpleNamespace]:
            trip = state.get("trip")
            return [trip] if trip is not None and trip.id in ids else []

        async def write_trip(**kwargs: Any) -> None:
            if "trip" not in state:
                state["trip"] = SimpleNamespace(
                    id=kwargs["trip_uuid"], data_source_id=kwargs["source_id"],
                    trip_id=kwargs["trip_id"], original_trip_id=kwargs["original_trip_id"],
                    assignment_type=kwargs["assignment_type"], is_active=kwargs["is_active_on_create"],
                    is_complete_stop_sequence=kwargs["is_complete_stop_sequence"],
                    start_time=kwargs["start_time"],
                )

        realtime.list_trips_by_ids = AsyncMock(side_effect=list_by_ids)
        realtime.update_trip_update_from_sync = AsyncMock(side_effect=write_trip)
        processor._matching_service.match = AsyncMock(side_effect=[
            ("nominal", AssignmentType.MATCHED_BY_INTERMEDIATE_STOPS),
            ("nominal", AssignmentType.MATCHED_BY_CACHED_ID),
        ])
        full = {**record, "is_complete_stop_sequence": True, "start_time": "08:00:00"}
        result = await processor.sync_records(repository, realtime, gtfs, 2, "Demo", [full, full])
        self.assertEqual(result, {"added": 1, "updated": 1, "deleted": 0})
        self.assertEqual(realtime.update_trip_update_from_sync.await_args.kwargs["trip_uuid"], state["trip"].id)
        self.assertFalse(realtime.update_trip_update_from_sync.await_args.kwargs["activate_on_match"])

    async def test_sync_trip_update_records_upserts_trip_updates(self):
        repository = _SystemRepositoryStub()
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        gtfs_repository.list_gtfs_entity_ids = AsyncMock(
            return_value={
                "agency": {"a1"},
                "route": {"r1", "mapped-route"},
                "stop": {"s1", "mapped-stop"},
                "trip": {"trip-1"},
            }
        )
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 2,
            apply_mapping=lambda entity: {
                **entity,
                "route_id": "mapped-route" if entity.get("route_id") == "r1" else entity.get("route_id"),
                "stop_id": "mapped-stop" if entity.get("stop_id") == "stop-1" else entity.get("stop_id"),
            },
        )

        records = [
            {
                "id": "trip-upd-1",
                "trip_id": "trip-1",
                "scheduled_start_stop_id": "stop-1",
                "scheduled_end_stop_id": "stop-2",
                "scheduled_start_time": datetime(2026, 8, 1, 8, 0, 0, tzinfo=timezone.utc),
                "scheduled_end_time": datetime(2026, 8, 1, 9, 0, 0, tzinfo=timezone.utc),
                "start_time": "08:00:00",
                "start_date": "20260801",
                "route_id": "r1",
                "schedule_relationship": "SCHEDULED",
                "assignment_type": "ASSIGNED",
                "is_active": True,
                "is_valid": True,
                "stop_events": [
                    {
                        "stop_id": "stop-1",
                        "stop_sequence": "1",
                        "arrival_time": "2026-08-01T08:00:00Z",
                        "departure_time": "2026-08-01T08:01:00Z",
                        "schedule_relationship": "SCHEDULED",
                        "is_valid": True,
                    }
                ],
            }
        ]

        result = await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        self.assertEqual(result, {"added": 1, "updated": 0, "deleted": 0})
        realtime_repository.update_trip_update_from_sync.assert_awaited_once()
        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        self.assertEqual(kwargs["trip_id"], "trip-1")
        self.assertEqual(kwargs["original_trip_id"], "trip-1")
        self.assertEqual(kwargs["scheduled_start_stop_id"], "mapped-stop")
        self.assertEqual(kwargs["scheduled_end_stop_id"], "stop-2")
        self.assertEqual(kwargs["scheduled_start_time"], datetime(2026, 8, 1, 8, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(kwargs["scheduled_end_time"], datetime(2026, 8, 1, 9, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(kwargs["route_id"], "mapped-route")
        self.assertEqual(kwargs["stop_events"][0]["stop_id"], "mapped-stop")
        self.assertEqual(kwargs["assignment_type"], "DIRECT_BY_ID")
        self.assertTrue(kwargs["is_active_on_create"])
        datasource._matching_service.match.assert_not_awaited()

        self.assertEqual(kwargs["mapped_trip_id"], "trip-1")
        self.assertEqual(kwargs["original_route_id"], "r1")
        self.assertEqual(kwargs["mapped_route_id"], "mapped-route")
        self.assertEqual(kwargs["stop_events"][0]["original_stop_id"], "stop-1")
        self.assertEqual(kwargs["stop_events"][0]["mapped_stop_id"], "mapped-stop")
    async def test_sync_trip_update_records_calls_matching_for_non_nominal_trip(self):
        repository = _SystemRepositoryStub()
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        gtfs_repository.list_gtfs_entity_ids = AsyncMock(
            return_value={"agency": {"a1"}, "route": {"r1"}, "stop": {"s1"}, "trip": {"nominal-trip"}}
        )
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._caching_service = SimpleNamespace(
            put_trip_id=AsyncMock(),
            pop_trip_id=AsyncMock(),
        )
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=("matched-trip-1", AssignmentType.MATCHED_BY_START_STOP))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        records = [
            {
                "id": "trip-upd-1",
                "trip_id": "external-trip-1",
                "start_time": "08:00:00",
                "start_date": "20260801",
                "route_id": "r1",
                "stop_events": [],
            }
        ]

        result = await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        self.assertEqual(result, {"added": 1, "updated": 0, "deleted": 0})
        datasource._matching_service.match.assert_awaited_once()
        self.assertEqual(
            datasource._matching_service.match.await_args.kwargs["intermediate_stop_sample_size"],
            TripUpdateProcessingService.MAX_INTERMEDIATE_STOP_SAMPLE_SIZE,
        )
        self.assertEqual(TripUpdateProcessingService.MAX_INTERMEDIATE_STOP_SAMPLE_SIZE, 3)
        realtime_repository.delete_trips_by_trip_ids.assert_not_awaited()
        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        self.assertEqual(kwargs["trip_id"], "matched-trip-1")
        self.assertEqual(kwargs["assignment_type"], "MATCHED_BY_START_STOP")
        datasource._caching_service.put_trip_id.assert_awaited_once_with(
            "external-trip-1",
            "matched-trip-1",
        )

    async def test_sync_trip_update_records_updates_unmatched_trip_in_place_when_matched_later(self):
        repository = _SystemRepositoryStub()
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        gtfs_repository.list_gtfs_entity_ids = AsyncMock(
            return_value={"agency": {"a1"}, "route": {"r1"}, "stop": {"s1"}, "trip": {"nominal-trip"}}
        )
        unmatched_trip = SimpleNamespace(
            id=uuid.uuid4(),
            data_source_id=2,
            trip_id="external-trip-1",
            original_trip_id="external-trip-1",
            is_active=True,
            is_complete_stop_sequence=True,
            start_time=None,
            scheduled_start_time=None,
            scheduled_end_time=None,
            scheduled_start_stop_id=None,
            scheduled_end_stop_id=None,
        )
        realtime_repository.list_trips_for_data_source = AsyncMock(return_value=[unmatched_trip])
        realtime_repository.list_trips_by_trip_ids = AsyncMock(return_value=[unmatched_trip])
        realtime_repository.list_trips_by_ids = AsyncMock(return_value=[unmatched_trip])
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._caching_service = SimpleNamespace(put_trip_id=AsyncMock(), pop_trip_id=AsyncMock())
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=("nominal-trip", AssignmentType.MATCHED_BY_START_STOP))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        result = await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=[
                {
                    "id": "trip-upd-1",
                    "trip_id": "external-trip-1",
                    "start_time": "08:00:00",
                    "start_date": "20260801",
                    "route_id": "r1",
                    "stop_events": [],
                }
            ],
        )

        self.assertEqual(result, {"added": 0, "updated": 1, "deleted": 0})
        realtime_repository.delete_trips_by_trip_ids.assert_not_awaited()
        realtime_repository.delete_trips_for_data_source_by_ids.assert_not_awaited()
        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        self.assertEqual(kwargs["trip_uuid"], unmatched_trip.id)
        self.assertEqual(kwargs["trip_id"], "nominal-trip")
        self.assertEqual(kwargs["original_trip_id"], "external-trip-1")
        self.assertTrue(kwargs["is_trip_valid"])
    async def test_sync_trip_update_records_sets_invalid_and_deactivates_when_trip_unmatched(self):
        repository = _SystemRepositoryStub()
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        gtfs_repository.list_gtfs_entity_ids = AsyncMock(
            return_value={
                "agency": {"a1"},
                "route": {"r1"},
                "stop": {"s1"},
                "trip": {"nominal-trip"},
            }
        )
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        records = [
            {
                "id": "trip-upd-1",
                "trip_id": "external-trip-1",
                "start_time": "08:00:00",
                "start_date": "20260801",
                "route_id": "r1",
                "is_active": True,
                "is_valid": True,
                "stop_events": [],
            }
        ]

        await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        self.assertFalse(kwargs["is_trip_valid"])
        self.assertTrue(kwargs["is_route_valid"])
        self.assertFalse(kwargs["is_active_on_create"])
        self.assertEqual(kwargs["assignment_type"], "NO_MATCH_GENERAL")
    async def test_sync_trip_update_records_discards_entire_object_and_deletes_existing_when_policy_requires(self):
        repository = _SystemRepositoryStub()
        repository.get_data_source_invalid_reference_policy = AsyncMock(
            return_value=InvalidReferencePolicy.DISCARD_ENTIRE_OBJECT
        )
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        trip_uuid = datasource._make_unique_id("trip-1", "Demo")
        realtime_repository.list_trips_for_data_source = AsyncMock(
            return_value=[SimpleNamespace(id=trip_uuid, data_source_id=2)]
        )

        records = [
            {
                "id": "trip-upd-1",
                "trip_id": "trip-1",
                "start_time": "08:00:00",
                "start_date": "20260801",
                "route_id": "invalid-route",
                "stop_events": [],
            }
        ]

        result = await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        self.assertEqual(result, {"added": 0, "updated": 0, "deleted": 1})
        realtime_repository.update_trip_update_from_sync.assert_not_awaited()
        realtime_repository.delete_trips_for_data_source_by_ids.assert_awaited()
    async def test_sync_trip_update_records_keeps_matched_trip_from_previous_run(self):
        repository = _SystemRepositoryStub()
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._caching_service = SimpleNamespace(
            put_trip_id=AsyncMock(),
            pop_trip_id=AsyncMock(),
        )
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=("trip-1", AssignmentType.MATCHED_BY_START_STOP))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        matched_trip_uuid = datasource._make_unique_id("trip-1", "Demo")
        realtime_repository.list_trips_for_data_source = AsyncMock(
            return_value=[
                SimpleNamespace(id=matched_trip_uuid, data_source_id=2, is_active=True)
            ]
        )

        records = [
            {
                "id": "external-trip-1",
                "trip_id": "external-trip-1",
                "start_time": "08:00:00",
                "start_date": "20260801",
                "route_id": "r1",
                "stop_events": [],
            }
        ]

        result = await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        self.assertEqual(result["deleted"], 0)
        realtime_repository.delete_trips_for_data_source_by_ids.assert_not_awaited()

        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        self.assertEqual(kwargs["trip_uuid"], matched_trip_uuid)
        self.assertEqual(kwargs["trip_id"], "trip-1")
        self.assertEqual(kwargs["assignment_type"], AssignmentType.MATCHED_BY_START_STOP.value)
        datasource._caching_service.put_trip_id.assert_awaited_once_with(
            "external-trip-1",
            "trip-1",
        )
    async def test_sync_trip_update_records_preserves_existing_trip_activation_for_invalid_stop(self):
        repository = _SystemRepositoryStub()
        repository.get_data_source_invalid_reference_policy = AsyncMock(
            return_value=InvalidReferencePolicy.KEEP_OBJECT_DISABLED
        )
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        trip_uuid = datasource._make_unique_id("trip-1", "Demo")
        existing_trip = SimpleNamespace(
            id=trip_uuid,
            trip_id="trip-1",
            data_source_id=2,
            is_active=True,
        )
        realtime_repository.list_trips_for_data_source = AsyncMock(return_value=[existing_trip])
        realtime_repository.list_trips_by_trip_ids = AsyncMock(return_value=[existing_trip])

        await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=[
                {
                    "id": "trip-upd-1",
                    "trip_id": "trip-1",
                    "start_time": "08:00:00",
                    "start_date": "20260801",
                    "route_id": "r1",
                    "stop_events": [
                        {
                            "stop_id": "invalid-stop",
                            "stop_sequence": "1",
                            "arrival_time": None,
                            "departure_time": None,
                            "schedule_relationship": "SCHEDULED",
                        }
                    ],
                }
            ],
        )

        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        self.assertTrue(existing_trip.is_active)
        self.assertTrue(kwargs["is_active_on_create"])
    async def test_sync_trip_update_records_preserves_existing_inactive_trip_for_invalid_stop(self):
        repository = _SystemRepositoryStub()
        repository.get_data_source_invalid_reference_policy = AsyncMock(
            return_value=InvalidReferencePolicy.KEEP_OBJECT_DISABLED
        )
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        trip_uuid = datasource._make_unique_id("trip-1", "Demo")
        existing_trip = SimpleNamespace(
            id=trip_uuid,
            trip_id="trip-1",
            data_source_id=2,
            is_active=False,
        )
        realtime_repository.list_trips_for_data_source = AsyncMock(return_value=[existing_trip])
        realtime_repository.list_trips_by_trip_ids = AsyncMock(return_value=[existing_trip])

        await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=[
                {
                    "id": "trip-upd-1",
                    "trip_id": "trip-1",
                    "start_time": "08:00:00",
                    "start_date": "20260801",
                    "route_id": "r1",
                    "stop_events": [
                        {
                            "stop_id": "invalid-stop",
                            "stop_sequence": "1",
                            "arrival_time": None,
                            "departure_time": None,
                            "schedule_relationship": "SCHEDULED",
                        }
                    ],
                }
            ],
        )

        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        self.assertFalse(existing_trip.is_active)
        self.assertFalse(kwargs["is_active_on_create"])
    async def test_sync_trip_update_records_marks_unexpected_as_added_when_enabled(self):
        repository = _SystemRepositoryStub()
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        gtfs_repository.list_gtfs_entity_ids = AsyncMock(
            return_value={
                "agency": {"a1"},
                "route": {"r1"},
                "stop": {"s1", "s-extra"},
                "trip": {"trip-1"},
            }
        )
        datasource = make_processor(TripUpdateProcessingService, {"treat_unexpected_stop_as_added_stop": True})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        gtfs_repository.get_gtfs_trip_with_stop_times = AsyncMock(
            return_value=SimpleNamespace(
                gtfs_id="trip-1",
                stop_times=[SimpleNamespace(stop_id="s1", stop_sequence=1, arrival_time=None, departure_time=None)],
            )
        )

        records = [
            {
                "id": "trip-upd-1",
                "trip_id": "trip-1",
                "start_time": "08:00:00",
                "start_date": "20260801",
                "route_id": "r1",
                "stop_events": [
                    {
                        "stop_id": "s-extra",
                        "stop_sequence": "1",
                        "arrival_time": "2026-08-01T08:00:00Z",
                        "departure_time": "2026-08-01T08:01:00Z",
                        "is_valid": True,
                    }
                ],
            }
        ]

        await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        added_events = [
            event for event in kwargs["stop_events"]
            if event.get("schedule_relationship") == "ADDED"
        ]
        self.assertEqual(len(added_events), 1)
        self.assertEqual(added_events[0]["stop_id"], "s-extra")
    async def test_sync_trip_update_records_adds_missing_as_skipped_when_enabled(self):
        repository = _SystemRepositoryStub()
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        datasource = make_processor(TripUpdateProcessingService, {"treat_missing_stop_as_canceled_stop": True})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        nominal_stop_1 = SimpleNamespace(
            stop_id="s1",
            stop_sequence=1,
            arrival_time=datetime(2026, 8, 1, 8, 0, tzinfo=timezone.utc),
            departure_time=datetime(2026, 8, 1, 8, 1, tzinfo=timezone.utc),
        )
        nominal_stop_2 = SimpleNamespace(
            stop_id="s2",
            stop_sequence=2,
            arrival_time=datetime(2026, 8, 1, 8, 10, tzinfo=timezone.utc),
            departure_time=datetime(2026, 8, 1, 8, 11, tzinfo=timezone.utc),
        )
        gtfs_repository.get_gtfs_trip_with_stop_times = AsyncMock(
            return_value=SimpleNamespace(gtfs_id="trip-1", stop_times=[nominal_stop_1, nominal_stop_2])
        )

        records = [
            {
                "id": "trip-upd-1",
                "trip_id": "trip-1",
                "start_time": "08:00:00",
                "start_date": "20260801",
                "route_id": "r1",
                "stop_events": [
                    {
                        "stop_id": "s1",
                        "stop_sequence": "1",
                        "arrival_time": "2026-08-01T08:00:00Z",
                        "departure_time": "2026-08-01T08:01:00Z",
                        "is_valid": True,
                    }
                ],
            }
        ]

        await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        skipped_events = [e for e in kwargs["stop_events"] if e.get("schedule_relationship") == "SKIPPED"]
        self.assertEqual(len(skipped_events), 1)
        self.assertEqual(skipped_events[0]["stop_id"], "s2")
    async def test_sync_trip_update_records_discards_unexpected_stops_when_flag_disabled(self):
        repository = _SystemRepositoryStub()
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        nominal_stop_1 = SimpleNamespace(
            stop_id="s1",
            stop_sequence=1,
            arrival_time=datetime(2026, 8, 1, 8, 0, tzinfo=timezone.utc),
            departure_time=datetime(2026, 8, 1, 8, 1, tzinfo=timezone.utc),
        )
        gtfs_repository.get_gtfs_trip_with_stop_times = AsyncMock(
            return_value=SimpleNamespace(gtfs_id="trip-1", stop_times=[nominal_stop_1])
        )

        records = [
            {
                "id": "trip-upd-1",
                "trip_id": "trip-1",
                "start_time": "08:00:00",
                "start_date": "20260801",
                "route_id": "r1",
                "is_complete_stop_sequence": True,
                "stop_events": [
                    {
                        "stop_id": "s-extra",
                        "stop_sequence": "99",
                        "arrival_time": "2026-08-01T08:00:00Z",
                        "departure_time": "2026-08-01T08:01:00Z",
                        "is_valid": True,
                    }
                ],
            }
        ]

        await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        self.assertEqual(len(kwargs["stop_events"]), 1)
        self.assertEqual(kwargs["stop_events"][0]["stop_id"], "s1")
        self.assertEqual(kwargs["stop_events"][0]["schedule_relationship"], "NO_DATA")
    async def test_sync_trip_update_records_merges_complete_sequence_order(self):
        repository = _SystemRepositoryStub()
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        datasource = make_processor(TripUpdateProcessingService, {"treat_missing_stop_as_canceled_stop": True})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        nominal_stop_1 = SimpleNamespace(
            stop_id="s1",
            stop_sequence=1,
            arrival_time=datetime(2026, 8, 1, 8, 0, tzinfo=timezone.utc),
            departure_time=datetime(2026, 8, 1, 8, 1, tzinfo=timezone.utc),
        )
        nominal_stop_2 = SimpleNamespace(
            stop_id="s2",
            stop_sequence=2,
            arrival_time=datetime(2026, 8, 1, 8, 10, tzinfo=timezone.utc),
            departure_time=datetime(2026, 8, 1, 8, 11, tzinfo=timezone.utc),
        )
        gtfs_repository.get_gtfs_trip_with_stop_times = AsyncMock(
            return_value=SimpleNamespace(gtfs_id="trip-1", stop_times=[nominal_stop_1, nominal_stop_2])
        )

        records = [
            {
                "id": "trip-upd-1",
                "trip_id": "trip-1",
                "start_time": "08:00:00",
                "start_date": "20260801",
                "route_id": "r1",
                "is_complete_stop_sequence": True,
                "stop_events": [
                    {
                        "stop_id": "s1",
                        "stop_sequence": "8",
                        "arrival_time": "2026-08-01T08:00:00Z",
                        "departure_time": "2026-08-01T08:01:00Z",
                        "is_valid": True,
                    }
                ],
            }
        ]

        await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        self.assertEqual([e["stop_id"] for e in kwargs["stop_events"]], ["s1", "s2"])
        self.assertEqual([e["stop_sequence"] for e in kwargs["stop_events"]], ["1", "2"])
    async def test_sync_trip_update_records_merges_incremental_into_existing_complete_trip(self):
        repository = _SystemRepositoryStub()
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )
        gtfs_repository.list_gtfs_entity_ids = AsyncMock(
            return_value={"agency": {"a1"}, "route": {"r1"}, "stop": {"s1", "s2", "s3"}, "trip": {"trip-1"}}
        )

        trip_uuid = datasource._make_unique_id("trip-1", "Demo")
        scheduled_start = datetime(2026, 8, 1, 8, 0, tzinfo=timezone.utc)
        scheduled_end = datetime(2026, 8, 1, 9, 0, tzinfo=timezone.utc)
        existing_trip = SimpleNamespace(
            id=trip_uuid,
            trip_id="trip-1",
            data_source_id=2,
            is_active=True,
            is_complete_stop_sequence=True,
            scheduled_start_time=scheduled_start,
            scheduled_end_time=scheduled_end,
            scheduled_start_stop_id="s1",
            scheduled_end_stop_id="s3",
            start_time="08:00:00",
        )
        realtime_repository.list_trips_for_data_source = AsyncMock(return_value=[existing_trip])
        realtime_repository.list_trips_by_trip_ids = AsyncMock(return_value=[existing_trip])

        existing_stop_event = SimpleNamespace(
            stop_id="s2",
            original_stop_id="s2",
            stop_sequence="2",
            arrival_time=datetime(2026, 8, 1, 8, 10, tzinfo=timezone.utc),
            departure_time=datetime(2026, 8, 1, 8, 11, tzinfo=timezone.utc),
            scheduled_arrival_time=datetime(2026, 8, 1, 8, 10, tzinfo=timezone.utc),
            scheduled_departure_time=datetime(2026, 8, 1, 8, 11, tzinfo=timezone.utc),
            schedule_relationship="SCHEDULED",
            is_implied_schedule_relationship=False,
            is_valid=True,
        )
        realtime_repository.list_stop_events_for_trip = AsyncMock(return_value=[existing_stop_event])

        records = [
            {
                "id": "trip-upd-1",
                "trip_id": "trip-1",
                "start_time": None,
                "start_date": "20260801",
                "route_id": "r1",
                "is_complete_stop_sequence": False,
                "stop_events": [
                    {
                        "stop_id": "s2",
                        "stop_sequence": "2",
                        "arrival_time": datetime(2026, 8, 1, 8, 15, tzinfo=timezone.utc),
                        "departure_time": datetime(2026, 8, 1, 8, 16, tzinfo=timezone.utc),
                        "scheduled_arrival_time": datetime(2026, 8, 1, 8, 10, tzinfo=timezone.utc),
                        "scheduled_departure_time": datetime(2026, 8, 1, 8, 11, tzinfo=timezone.utc),
                        "is_valid": True,
                    }
                ],
            }
        ]

        await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        realtime_repository.list_stop_events_for_trip.assert_awaited_once()
        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        self.assertTrue(kwargs["is_complete_stop_sequence"])
        self.assertEqual(kwargs["scheduled_start_time"], scheduled_start)
        self.assertEqual(kwargs["scheduled_end_time"], scheduled_end)
        self.assertEqual(kwargs["scheduled_start_stop_id"], "s1")
        self.assertEqual(kwargs["scheduled_end_stop_id"], "s3")
        self.assertEqual(kwargs["start_time"], "08:00:00")
        self.assertEqual(len(kwargs["stop_events"]), 1)
        self.assertEqual(
            kwargs["stop_events"][0]["arrival_time"],
            datetime(2026, 8, 1, 8, 15, tzinfo=timezone.utc),
        )
    async def test_sync_trip_update_records_incomplete_without_existing_baseline_stores_as_is(self):
        repository = _SystemRepositoryStub()
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        records = [
            {
                "id": "trip-upd-1",
                "trip_id": "trip-1",
                "start_time": None,
                "start_date": "20260801",
                "route_id": "r1",
                "is_complete_stop_sequence": False,
                "stop_events": [
                    {
                        "stop_id": "s1",
                        "stop_sequence": "5",
                        "arrival_time": datetime(2026, 8, 1, 8, 15, tzinfo=timezone.utc),
                        "departure_time": datetime(2026, 8, 1, 8, 16, tzinfo=timezone.utc),
                        "is_valid": True,
                    }
                ],
            }
        ]

        await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        realtime_repository.list_stop_events_for_trip.assert_not_awaited()
        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        self.assertFalse(kwargs["is_complete_stop_sequence"])
        self.assertIsNone(kwargs["scheduled_start_time"])
        self.assertIsNone(kwargs["scheduled_end_time"])
        self.assertIsNone(kwargs["scheduled_start_stop_id"])
        self.assertIsNone(kwargs["scheduled_end_stop_id"])
        self.assertIsNone(kwargs["start_time"])
        self.assertEqual(kwargs["stop_events"][0]["stop_sequence"], "")
    async def test_sync_trip_update_records_incomplete_with_existing_incomplete_trip_does_not_merge(self):
        repository = _SystemRepositoryStub()
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        trip_uuid = datasource._make_unique_id("trip-1", "Demo")
        existing_trip = SimpleNamespace(
            id=trip_uuid,
            trip_id="trip-1",
            data_source_id=2,
            is_active=True,
            is_complete_stop_sequence=False,
            scheduled_start_time=None,
            scheduled_end_time=None,
            scheduled_start_stop_id=None,
            scheduled_end_stop_id=None,
            start_time=None,
        )
        realtime_repository.list_trips_for_data_source = AsyncMock(return_value=[existing_trip])
        realtime_repository.list_trips_by_trip_ids = AsyncMock(return_value=[existing_trip])

        records = [
            {
                "id": "trip-upd-1",
                "trip_id": "trip-1",
                "start_time": None,
                "start_date": "20260801",
                "route_id": "r1",
                "is_complete_stop_sequence": False,
                "stop_events": [
                    {
                        "stop_id": "s1",
                        "stop_sequence": "5",
                        "arrival_time": datetime(2026, 8, 1, 8, 15, tzinfo=timezone.utc),
                        "departure_time": datetime(2026, 8, 1, 8, 16, tzinfo=timezone.utc),
                        "is_valid": True,
                    }
                ],
            }
        ]

        await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        realtime_repository.list_stop_events_for_trip.assert_not_awaited()
        kwargs = realtime_repository.update_trip_update_from_sync.await_args.kwargs
        self.assertFalse(kwargs["is_complete_stop_sequence"])
        self.assertEqual(kwargs["stop_events"][0]["stop_sequence"], "")
    async def test_sync_trip_update_records_is_differential_updates_keeps_untouched_trips(self):
        repository = _SystemRepositoryStub()
        repository.get_data_source_is_differential_updates = AsyncMock(return_value=True)
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        untouched_trip_uuid = datasource._make_unique_id("trip-old", "Demo")
        untouched_trip = SimpleNamespace(
            id=untouched_trip_uuid,
            trip_id="trip-old",
            data_source_id=2,
            is_active=True,
            is_complete_stop_sequence=True,
            original_trip_id="trip-old",
        )
        realtime_repository.list_trips_for_data_source = AsyncMock(return_value=[untouched_trip])
        realtime_repository.list_trips_by_trip_ids = AsyncMock(return_value=[])

        records: list[dict] = []

        await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        realtime_repository.delete_trips_for_data_source_by_ids.assert_not_awaited()
    async def test_sync_trip_update_records_deletes_untouched_trips_when_not_differential(self):
        repository = _SystemRepositoryStub()
        repository.get_data_source_is_differential_updates = AsyncMock(return_value=False)
        realtime_repository = _RealtimeRepositoryStub()
        gtfs_repository = _GtfsRepositoryStub()
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )

        untouched_trip_uuid = datasource._make_unique_id("trip-old", "Demo")
        untouched_trip = SimpleNamespace(
            id=untouched_trip_uuid,
            trip_id="trip-old",
            data_source_id=2,
            is_active=True,
            is_complete_stop_sequence=True,
            original_trip_id="trip-old",
        )
        realtime_repository.list_trips_for_data_source = AsyncMock(return_value=[untouched_trip])
        realtime_repository.list_trips_by_trip_ids = AsyncMock(return_value=[])

        records: list[dict] = []

        await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=gtfs_repository,
            source_id=2,
            source_name="Demo",
            records=records,
        )

        realtime_repository.delete_trips_for_data_source_by_ids.assert_awaited_once_with(
            2, [untouched_trip_uuid]
        )

    @staticmethod
    def _deletion_processor():
        datasource = make_processor(TripUpdateProcessingService, {})
        datasource._caching_service = SimpleNamespace(put_trip_id=AsyncMock(), pop_trip_id=AsyncMock())
        datasource._matching_service = SimpleNamespace(
            match=AsyncMock(return_value=(None, AssignmentType.NO_MATCH_GENERAL))
        )
        datasource._identifier_mapping_service = SimpleNamespace(
            initialize=AsyncMock(),
            get_loaded_mapping_count=lambda: 0,
            apply_mapping=lambda entity: entity,
        )
        return datasource

    @staticmethod
    def _trip_record(record_id, **overrides):
        record = {
            "id": record_id,
            "trip_id": "trip-1",
            "start_time": "08:00:00",
            "start_date": "20260801",
            "route_id": "r1",
            "schedule_relationship": "SCHEDULED",
            "stop_events": [],
        }
        record.update(overrides)
        return record

    async def _sync_records(self, datasource, realtime_repository, records, is_differential=False):
        repository = _SystemRepositoryStub()
        repository.get_data_source_is_differential_updates = AsyncMock(return_value=is_differential)
        return await datasource.sync_records(
            repository=repository,
            realtime_repository=realtime_repository,
            gtfs_repository=_GtfsRepositoryStub(),
            source_id=2,
            source_name="Demo",
            records=records,
        )

    async def test_flagged_trip_is_deleted_by_id_and_not_persisted(self):
        datasource = self._deletion_processor()
        realtime_repository = _RealtimeRepositoryStub()

        await self._sync_records(
            datasource, realtime_repository, [self._trip_record("trip-upd-1", is_deleted=True)]
        )

        realtime_repository.delete_trips_for_data_source_by_ids.assert_awaited_once_with(
            2, [datasource._make_unique_id("trip-upd-1", "Demo")]
        )
        realtime_repository.update_trip_update_from_sync.assert_not_awaited()

    async def test_flagged_trip_without_payload_is_still_deleted(self):
        datasource = self._deletion_processor()
        realtime_repository = _RealtimeRepositoryStub()

        await self._sync_records(
            datasource, realtime_repository, [{"id": "trip-upd-1", "is_deleted": True}]
        )

        realtime_repository.delete_trips_for_data_source_by_ids.assert_awaited_once_with(
            2, [datasource._make_unique_id("trip-upd-1", "Demo")]
        )

    async def test_flagged_trip_also_deletes_trip_found_by_trip_reference(self):
        datasource = self._deletion_processor()
        realtime_repository = _RealtimeRepositoryStub()
        stored_uuid = datasource._make_unique_id("stored", "Demo")
        stored_trip = SimpleNamespace(
            id=stored_uuid, trip_id="trip-1", data_source_id=2, original_trip_id="orig-trip"
        )
        realtime_repository.list_trips_by_trip_ids = AsyncMock(return_value=[stored_trip])

        await self._sync_records(
            datasource, realtime_repository, [self._trip_record("trip-upd-1", is_deleted=True)]
        )

        deleted_ids = realtime_repository.delete_trips_for_data_source_by_ids.await_args.args[1]
        self.assertEqual(
            set(deleted_ids),
            {datasource._make_unique_id("trip-upd-1", "Demo"), stored_uuid},
        )
        datasource._caching_service.pop_trip_id.assert_awaited_once_with("orig-trip")

    async def test_flagged_trip_keeps_cached_trip_id_while_still_referenced(self):
        datasource = self._deletion_processor()
        realtime_repository = _RealtimeRepositoryStub()
        realtime_repository.is_trip_referenced_by_any_object = AsyncMock(return_value=True)
        stored_uuid = datasource._make_unique_id("stored", "Demo")
        stored_trip = SimpleNamespace(
            id=stored_uuid, trip_id="trip-1", data_source_id=2, original_trip_id="orig-trip"
        )
        realtime_repository.list_trips_by_trip_ids = AsyncMock(return_value=[stored_trip])

        await self._sync_records(
            datasource, realtime_repository, [self._trip_record("trip-upd-1", is_deleted=True)]
        )

        realtime_repository.is_trip_referenced_by_any_object.assert_awaited_once_with("orig-trip")
        datasource._caching_service.pop_trip_id.assert_not_awaited()

    async def test_missing_flagged_trip_is_ignored_and_other_records_are_processed(self):
        datasource = self._deletion_processor()
        realtime_repository = _RealtimeRepositoryStub()
        realtime_repository.delete_trips_for_data_source_by_ids = AsyncMock(return_value=0)

        result = await self._sync_records(
            datasource,
            realtime_repository,
            [
                self._trip_record("gone", trip_id="trip-gone", is_deleted=True),
                self._trip_record("trip-upd-2", trip_id="trip-1"),
            ],
        )

        realtime_repository.update_trip_update_from_sync.assert_awaited_once()
        self.assertEqual(result, {"added": 1, "updated": 0, "deleted": 0})

    async def test_existing_flagged_trip_is_deleted_once_and_counted(self):
        datasource = self._deletion_processor()
        realtime_repository = _RealtimeRepositoryStub()
        trip_uuid = datasource._make_unique_id("trip-upd-1", "Demo")
        existing_trip = SimpleNamespace(
            id=trip_uuid,
            trip_id="trip-1",
            data_source_id=2,
            is_active=True,
            is_complete_stop_sequence=True,
            original_trip_id="trip-1",
        )
        realtime_repository.list_trips_for_data_source = AsyncMock(return_value=[existing_trip])
        realtime_repository.list_trips_by_trip_ids = AsyncMock(return_value=[existing_trip])

        result = await self._sync_records(
            datasource, realtime_repository, [self._trip_record("trip-upd-1", is_deleted=True)]
        )

        realtime_repository.delete_trips_for_data_source_by_ids.assert_awaited_once_with(2, [trip_uuid])
        self.assertEqual(result["deleted"], 1)

    async def test_trip_without_flag_is_not_deleted(self):
        for overrides in ({}, {"is_deleted": False}):
            with self.subTest(overrides=overrides):
                datasource = self._deletion_processor()
                realtime_repository = _RealtimeRepositoryStub()

                await self._sync_records(
                    datasource, realtime_repository, [self._trip_record("trip-upd-1", **overrides)]
                )

                realtime_repository.delete_trips_for_data_source_by_ids.assert_not_awaited()
                realtime_repository.update_trip_update_from_sync.assert_awaited_once()

    async def test_flagged_trip_does_not_delete_other_trips_in_differential_mode(self):
        datasource = self._deletion_processor()
        realtime_repository = _RealtimeRepositoryStub()
        other_uuid = datasource._make_unique_id("other", "Demo")
        realtime_repository.list_trips_for_data_source = AsyncMock(
            return_value=[
                SimpleNamespace(
                    id=other_uuid,
                    trip_id="trip-9",
                    data_source_id=2,
                    is_active=True,
                    is_complete_stop_sequence=True,
                    original_trip_id="trip-9",
                )
            ]
        )

        await self._sync_records(
            datasource,
            realtime_repository,
            [self._trip_record("trip-upd-1", is_deleted=True)],
            is_differential=True,
        )

        realtime_repository.delete_trips_for_data_source_by_ids.assert_awaited_once_with(
            2, [datasource._make_unique_id("trip-upd-1", "Demo")]
        )