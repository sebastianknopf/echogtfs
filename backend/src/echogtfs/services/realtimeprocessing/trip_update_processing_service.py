from __future__ import annotations

from datetime import datetime
import logging
import uuid
from typing import Any

from echogtfs.enum.gtfsrt import AssignmentType
from echogtfs.enum.system import IncorrectStopIdHandling, InvalidReferencePolicy
from echogtfs.services.database.intf_gtfs_repository import GtfsRepositoryInterface
from echogtfs.services.database.intf_realtime_repository import RealtimeRepositoryInterface
from echogtfs.services.database.intf_system_repository import SystemRepositoryInterface
from echogtfs.services.matching.matching_service import MatchingService

logger = logging.getLogger("uvicorn")

from .base import RealtimeProcessingServiceBase
from .stop_event_propagation_service import StopEventPropagationService


class TripUpdateProcessingService(RealtimeProcessingServiceBase):
    MAX_INTERMEDIATE_STOP_SAMPLE_SIZE = 3

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._stop_event_propagation_service = StopEventPropagationService()

    async def _delete_flagged_trips(
        self,
        realtime_repository: RealtimeRepositoryInterface,
        source_id: int,
        source_name: str,
        deleted_records: list[dict[str, Any]],
    ) -> set[uuid.UUID]:
        """Delete trips of records flagged with is_deleted; missing trips are ignored."""
        trip_references = {str(record["trip_id"]) for record in deleted_records if record.get("trip_id")}
        existing_by_reference = (
            await realtime_repository.list_trips_by_trip_ids(list(trip_references))
            if trip_references
            else []
        )

        def resolve_ids(record: dict[str, Any]) -> list[uuid.UUID]:
            try:
                return [self._record_uuid(record, source_name, fallback_key="trip_id", kind="Trip-update")]
            except ValueError:
                return []

        trip_uuids = await self._delete_flagged_records(
            deleted_records,
            resolve_ids=resolve_ids,
            delete_by_ids=lambda ids: realtime_repository.delete_trips_for_data_source_by_ids(source_id, ids),
            extra_ids=(trip.id for trip in existing_by_reference),
        )

        for trip in existing_by_reference:
            if trip.data_source_id == source_id and getattr(trip, "original_trip_id", None):
                await self._pop_trip_id_if_unreferenced(realtime_repository, trip.original_trip_id)

        return trip_uuids


    async def sync_records(
        self,
        repository: SystemRepositoryInterface,
        realtime_repository: RealtimeRepositoryInterface,
        gtfs_repository: GtfsRepositoryInterface,
        source_id: int,
        source_name: str,
        records: list[dict[str, Any]],
    ) -> dict[str, int]:
        """Synchronize trip-update records into the database."""
        policy = await repository.get_data_source_invalid_reference_policy(source_id)
        if isinstance(policy, str):
            policy = InvalidReferencePolicy(policy)

        is_differential_updates = await repository.get_data_source_is_differential_updates(source_id)

        logger.info(
            f"[{self.get_adapter_type()}] Synchronizing trip-update records from '{source_name}' "
            f"(policy: {policy.value})"
        )

        await self._identifier_mapping_service.initialize(repository, source_id)

        mapping_count = self._identifier_mapping_service.get_loaded_mapping_count()
        if mapping_count > 0:
            logger.info(
                f"[{self.get_adapter_type()}] Loaded {mapping_count} mapping entries"
            )

        treat_unexpected_stop_as_added_stop = bool(
            self.config.get("treat_unexpected_stop_as_added_stop", False)
        )
        
        treat_missing_stop_as_canceled_stop = bool(
            self.config.get("treat_missing_stop_as_canceled_stop", False)
        )

        incorrect_stop_id_handling = IncorrectStopIdHandling(
            str(
                self.config.get(
                    "incorrect_stop_id_handling",
                    IncorrectStopIdHandling.IGNORE.value,
                )
            )
        )

        total_fetched = len(records)
        records, deleted_records = self._split_deleted_records(records)

        gtfs_id_validator = self._create_gtfs_id_validator(gtfs_repository)
        await gtfs_id_validator.prefetch(
            "route",
            (
                self._identifier_mapping_service.apply_mapping({"route_id": record.get("route_id")}).get("route_id")
                for record in records
            ),
        )
        await gtfs_id_validator.prefetch(
            "stop",
            (
                self._identifier_mapping_service.apply_mapping({"stop_id": event.get("stop_id")}).get("stop_id")
                for record in records
                for event in record.get("stop_events", [])
            ),
        )
        await gtfs_id_validator.prefetch("trip", (record.get("trip_id") for record in records))
        gtfs_entities = gtfs_id_validator.valid_ids()
        if self._matching_service is None:
            self._matching_service = MatchingService(gtfs_repository, self._caching_service)

        existing_trips = {
            trip.id: trip
            for trip in await realtime_repository.list_trips_for_data_source(source_id)
        }

        existing_trip_ids = set(existing_trips.keys())

        incoming_trip_reference_ids = {
            str(record.get("trip_id") or "")
            for record in records
            if record.get("trip_id")
        }

        existing_trip_uuid_by_trip_id = {
            str(trip.trip_id): trip.id
            for trip in await realtime_repository.list_trips_by_trip_ids(
                list(incoming_trip_reference_ids)
            )
        }

        incoming_trip_ids = {
            existing_trip_uuid_by_trip_id.get(
                str(record.get("trip_id") or ""),
                self._record_uuid(record, source_name, fallback_key="trip_id", kind="Trip-update"),
            )
            for record in records
        }

        existing_trip_ids.update(existing_trip_uuid_by_trip_id.values())

        if incoming_trip_ids:
            trips_by_id = {
                trip.id: trip
                for trip in await realtime_repository.list_trips_by_ids(list(incoming_trip_ids))
            }

            for trip_id, trip in trips_by_id.items():
                if trip_id not in existing_trips:
                    existing_trips[trip_id] = trip
                    existing_trip_ids.add(trip_id)

        stats_created = 0
        stats_updated = 0
        stats_deleted = 0
        policy_based_deletes: set[uuid.UUID] = set()
        processed_trip_uuids: set[uuid.UUID] = set()

        explicitly_deleted_trip_uuids = await self._delete_flagged_trips(
            realtime_repository,
            source_id,
            source_name,
            deleted_records,
        )
        stats_deleted += sum(
            1
            for trip_uuid in explicitly_deleted_trip_uuids
            if trip_uuid in existing_trips and existing_trips[trip_uuid].data_source_id == source_id
        )

        for record in records:
            is_complete_stop_sequence = bool(record.get("is_complete_stop_sequence", True))
            schedule_relationship = str(record.get("schedule_relationship", "SCHEDULED") or "SCHEDULED").upper()

            previous_uuid = existing_trip_uuid_by_trip_id.get(str(record.get("trip_id") or ""))
            if previous_uuid is not None and previous_uuid in processed_trip_uuids:
                refreshed_trips = await realtime_repository.list_trips_by_ids([previous_uuid])
                if not refreshed_trips:
                    raise RuntimeError(f"Previously synchronized trip {previous_uuid} could not be found")
                
                existing_trips[previous_uuid] = refreshed_trips[0]

            original_route_id = str(record.get("route_id") or "")
            mapped_trip = self._identifier_mapping_service.apply_mapping(
                {
                    "route_id": record.get("route_id"),
                }
            )
            
            mapped_route_id = str(mapped_trip.get("route_id") or "")
            route_is_valid = bool(mapped_route_id) and mapped_route_id in gtfs_entities.get("route", set())
            is_new_trip = schedule_relationship == "NEW"

            stop_events = []
            has_invalid_stop_reference = False
            for event in record.get("stop_events", []):
                mapped_event = dict(event)
                raw_stop_id = mapped_event.get("stop_id")
                mapped_stop = self._identifier_mapping_service.apply_mapping(
                    {
                        "stop_id": raw_stop_id,
                    }
                )

                mapped_event["stop_id"] = mapped_stop.get("stop_id")
                mapped_event["original_stop_id"] = raw_stop_id
                mapped_event["mapped_stop_id"] = mapped_event.get("stop_id")
                mapped_stop_id = str(mapped_event.get("stop_id") or "")
                stop_is_valid = bool(mapped_stop_id) and mapped_stop_id in gtfs_entities.get("stop", set())
                if not stop_is_valid:
                    has_invalid_stop_reference = True

                mapped_event["is_valid"] = bool(mapped_event.get("is_valid", True)) and stop_is_valid
                mapped_event["is_implied_schedule_relationship"] = False

                stop_events.append(mapped_event)

            derived_trip_id = str(record["trip_id"])
            original_trip_id = derived_trip_id
            mapped_trip_id = derived_trip_id
            resolved_trip_id = derived_trip_id
            assignment_type = AssignmentType.DIRECT_BY_ID.value
            trip_reference_is_valid = True if is_new_trip else derived_trip_id in gtfs_entities["trip"]
            matched_trip_id: str | None = None
            matched_assignment_type: AssignmentType | None = None

            match_inputs = self._map_scheduled_match_inputs(record)
            scheduled_start_time = match_inputs["scheduled_start_time"]
            scheduled_end_time = match_inputs["scheduled_end_time"]
            scheduled_start_stop_id = match_inputs["scheduled_start_stop_id"]
            scheduled_end_stop_id = match_inputs["scheduled_end_stop_id"]

            if not is_new_trip and not trip_reference_is_valid:
                previous_trip = existing_trips.get(existing_trip_uuid_by_trip_id.get(original_trip_id))
                use_cache = not (
                    previous_trip is not None
                    and previous_trip.data_source_id == source_id
                    and getattr(previous_trip, "assignment_type", None) == AssignmentType.NO_MATCH_GENERAL.value
                    and previous_trip.trip_id == original_trip_id
                )
                
                matched_trip_id, matched_assignment_type = await self._matching_service.match(
                    trip_id=derived_trip_id,
                    route_id=str(mapped_trip.get("route_id") or "") or None,
                    operation_day_date=self._parse_operation_day(record.get("start_date")),
                    **match_inputs,
                    is_complete_stop_sequence=is_complete_stop_sequence,
                    intermediate_stop_sample_size=self.MAX_INTERMEDIATE_STOP_SAMPLE_SIZE,
                    use_cache=use_cache,
                )

                if matched_trip_id is not None:
                    resolved_trip_id = matched_trip_id
                    assignment_type = matched_assignment_type.value

                    trip_reference_is_valid = True
                else:
                    assignment_type = matched_assignment_type.value

            persisted_trip_uuid = existing_trip_uuid_by_trip_id.get(str(resolved_trip_id))
            if persisted_trip_uuid is None and matched_trip_id is not None:
                for stored_trip in await realtime_repository.list_trips_by_trip_ids([str(resolved_trip_id)]):
                    persisted_trip_uuid = stored_trip.id
                    existing_trip_uuid_by_trip_id[str(stored_trip.trip_id)] = stored_trip.id
                    existing_trips.setdefault(stored_trip.id, stored_trip)
                    existing_trip_ids.add(stored_trip.id)
            if matched_trip_id is not None:
                unmatched_trip_uuid = existing_trip_uuid_by_trip_id.get(original_trip_id)
                unmatched_trip = existing_trips.get(unmatched_trip_uuid)
                can_reuse_unmatched = (
                    unmatched_trip is not None
                    and unmatched_trip.data_source_id == source_id
                    and unmatched_trip.trip_id == original_trip_id
                )

                if persisted_trip_uuid is None and can_reuse_unmatched:
                    persisted_trip_uuid = unmatched_trip_uuid
                elif (
                    unmatched_trip is not None
                    and unmatched_trip.trip_id == original_trip_id
                    and persisted_trip_uuid != unmatched_trip_uuid
                ):
                    raise ValueError(
                        f"Cannot match trip {original_trip_id!r} to {resolved_trip_id!r}: "
                        "both trip updates already exist"
                    )

            if persisted_trip_uuid is None:
                persisted_trip_uuid = self._make_unique_id(resolved_trip_id, source_name)

            existing_trip = persisted_trip_uuid in existing_trip_ids
            existing_trip_model = existing_trips.get(persisted_trip_uuid)
            persist_is_complete_stop_sequence = is_complete_stop_sequence

            if not is_new_trip:
                if is_complete_stop_sequence:
                    nominal_trip = await gtfs_repository.get_gtfs_trip_with_stop_times(resolved_trip_id)
                    nominal_stop_times = list(nominal_trip.stop_times) if nominal_trip is not None else []
                    stop_events = self._stop_event_propagation_service._propagate_trip_update_stop_events(
                        stop_events,
                        nominal_stop_times,
                        treat_unexpected_stop_as_added_stop=treat_unexpected_stop_as_added_stop,
                        treat_missing_stop_as_canceled_stop=treat_missing_stop_as_canceled_stop,
                        is_complete_stop_sequence=is_complete_stop_sequence,
                        incorrect_stop_id_handling=incorrect_stop_id_handling,
                    )

                    for idx, event in enumerate(stop_events, start=1):
                        event["stop_sequence"] = str(idx)
                elif existing_trip_model is not None and existing_trip_model.is_complete_stop_sequence:
                    # Incremental update on top of an already-complete sequence: merge instead of replacing.
                    existing_stop_events = await realtime_repository.list_stop_events_for_trip(
                        existing_trip_model.trip_id
                    )
                    
                    stop_events = self._stop_event_propagation_service._merge_incremental_stop_events(
                        [self._stop_event_propagation_service._stop_event_to_dict(event) for event in existing_stop_events],
                        stop_events,
                    )
                    
                    persist_is_complete_stop_sequence = True

                    for idx, event in enumerate(stop_events, start=1):
                        event["stop_sequence"] = str(idx)
                else:
                    # No prior complete sequence exists yet: a stop's true position within the
                    # full trip is unknown, so stop_sequence is intentionally left blank.
                    for event in stop_events:
                        event["stop_sequence"] = ""

            # An incremental update only carries partial stop data and must never overwrite the
            # trip's known scheduled start/end anchors; keep them for an already-complete trip,
            # or leave them unset when the trip has never had a complete stop sequence.
            if is_complete_stop_sequence:
                persist_scheduled_start_time = scheduled_start_time
                persist_scheduled_end_time = scheduled_end_time
                persist_scheduled_start_stop_id = scheduled_start_stop_id
                persist_scheduled_end_stop_id = scheduled_end_stop_id
            elif existing_trip_model is not None and existing_trip_model.is_complete_stop_sequence:
                persist_scheduled_start_time = existing_trip_model.scheduled_start_time
                persist_scheduled_end_time = existing_trip_model.scheduled_end_time
                persist_scheduled_start_stop_id = existing_trip_model.scheduled_start_stop_id
                persist_scheduled_end_stop_id = existing_trip_model.scheduled_end_stop_id
            else:
                persist_scheduled_start_time = None
                persist_scheduled_end_time = None
                persist_scheduled_start_stop_id = None
                persist_scheduled_end_stop_id = None

            # start_time is derived from the first stop of a full update; an incremental update's
            # first delivered stop is not necessarily the trip's actual start, so it must not
            # overwrite an already-known start_time, and stays unset for a brand-new trip.
            if is_complete_stop_sequence:
                persist_start_time = str(record["start_time"])
            elif existing_trip_model is not None:
                persist_start_time = existing_trip_model.start_time
            else:
                persist_start_time = None

            has_invalid_stop_reference = any(not bool(event.get("is_valid", True)) for event in stop_events)

            has_invalid_reference = (not route_is_valid) or has_invalid_stop_reference or (not trip_reference_is_valid)

            should_skip_trip = False
            should_deactivate_trip = False
            stop_events_to_persist = stop_events
            route_id_to_persist = mapped_route_id

            if has_invalid_reference:
                if policy == InvalidReferencePolicy.DISCARD_ENTIRE_OBJECT:
                    should_skip_trip = True
                    if persisted_trip_uuid in existing_trip_ids:
                        policy_based_deletes.add(persisted_trip_uuid)

                elif policy in (
                    InvalidReferencePolicy.DISCARD_INVALID,
                    InvalidReferencePolicy.DISCARD_INVALID_ELEMENTS,
                ):
                    stop_events_to_persist = [event for event in stop_events if bool(event.get("is_valid"))]
                    if not route_is_valid:
                        route_id_to_persist = ""

                    has_any_valid_reference = (
                        trip_reference_is_valid
                        or bool(route_id_to_persist)
                        or bool(stop_events_to_persist)
                    )
                    if (
                        not existing_trip
                        and ((not trip_reference_is_valid) or (not has_any_valid_reference))
                    ):
                        should_deactivate_trip = True

                elif policy == InvalidReferencePolicy.KEEP_OBJECT_DISABLED:
                    should_deactivate_trip = not existing_trip

            if should_skip_trip:
                continue

            is_intermediate_upgrade = (
                existing_trip_model is not None
                and existing_trip_model.data_source_id == source_id
                and getattr(existing_trip_model, "trip_id", None) == original_trip_id
                and getattr(existing_trip_model, "assignment_type", None) == AssignmentType.NO_MATCH_GENERAL.value
                and matched_assignment_type == AssignmentType.MATCHED_BY_INTERMEDIATE_STOPS
                and matched_trip_id is not None
            )
            
            activate_on_match = (
                is_intermediate_upgrade
                and route_is_valid
                and not has_invalid_stop_reference
            )
            
            if is_intermediate_upgrade and not activate_on_match:
                resolved_trip_id = original_trip_id
                assignment_type = AssignmentType.NO_MATCH_GENERAL.value
                trip_reference_is_valid = False
                matched_trip_id = None

            if existing_trip:
                is_active_on_create = bool(existing_trips[persisted_trip_uuid].is_active)
            else:
                is_active_on_create = bool(record.get("is_active", True))
                if should_deactivate_trip:
                    is_active_on_create = False

            trip_is_trip_valid = trip_reference_is_valid
            trip_is_route_valid = route_is_valid

            if existing_trip:
                stats_updated += 1
            else:
                stats_created += 1
                existing_trip_ids.add(persisted_trip_uuid)

            existing_trip_uuid_by_trip_id[str(resolved_trip_id)] = persisted_trip_uuid
            existing_trip_uuid_by_trip_id[original_trip_id] = persisted_trip_uuid
            processed_trip_uuids.add(persisted_trip_uuid)

            await realtime_repository.update_trip_update_from_sync(
                trip_uuid=persisted_trip_uuid,
                source_id=source_id,
                trip_id=resolved_trip_id,
                mapped_trip_id=mapped_trip_id,
                original_trip_id=original_trip_id,
                start_time=persist_start_time,
                start_date=str(record["start_date"]),
                route_id=route_id_to_persist,
                mapped_route_id=mapped_route_id,
                original_route_id=original_route_id,
                schedule_relationship=str(record.get("schedule_relationship", "SCHEDULED")),
                assignment_type=assignment_type,
                is_active_on_create=is_active_on_create,
                is_trip_valid=trip_is_trip_valid,
                is_route_valid=trip_is_route_valid,
                stop_events=stop_events_to_persist,
                scheduled_start_stop_id=(
                    str(persist_scheduled_start_stop_id)
                    if persist_scheduled_start_stop_id is not None
                    else None
                ),
                scheduled_end_stop_id=(
                    str(persist_scheduled_end_stop_id)
                    if persist_scheduled_end_stop_id is not None
                    else None
                ),
                scheduled_start_time=persist_scheduled_start_time,
                scheduled_end_time=persist_scheduled_end_time,
                is_complete_stop_sequence=persist_is_complete_stop_sequence,
                activate_on_match=activate_on_match,
            )

            if (
                matched_trip_id is not None
                and matched_assignment_type in (
                    AssignmentType.MATCHED_BY_START_STOP,
                    AssignmentType.MATCHED_BY_INTERMEDIATE_STOPS,
                )
            ):
                await self._caching_service.put_trip_id(derived_trip_id, matched_trip_id)

        trips_to_delete = {
            trip_id: trip
            for trip_id, trip in existing_trips.items()
            if trip.data_source_id == source_id
            and trip_id not in processed_trip_uuids
            and trip_id not in policy_based_deletes
            and trip_id not in explicitly_deleted_trip_uuids
        } if not is_differential_updates else {}

        if trips_to_delete:
            await realtime_repository.delete_trips_for_data_source_by_ids(
                source_id,
                list(trips_to_delete.keys()),
            )

            for id, trip in trips_to_delete.items():
                await self._pop_trip_id_if_unreferenced(realtime_repository, trip.original_trip_id)

            stats_deleted += len(trips_to_delete)

        if policy_based_deletes:
            await realtime_repository.delete_trips_for_data_source_by_ids(
                source_id,
                list(policy_based_deletes),
            )

            for trip_id in policy_based_deletes:
                policy_trip = existing_trips.get(trip_id)
                await self._pop_trip_id_if_unreferenced(
                    realtime_repository,
                    getattr(policy_trip, "original_trip_id", None),
                )

            stats_deleted += len(policy_based_deletes)

        logger.info(
            f"[{self.get_adapter_type()}] Trip-update import completed for '{source_name}': "
            f"fetched={total_fetched}, created={stats_created}, updated={stats_updated}, deleted={stats_deleted}"
        )

        return {
            "added": stats_created,
            "updated": stats_updated,
            "deleted": stats_deleted,
        }
