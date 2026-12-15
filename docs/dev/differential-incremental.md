# Differential and incremental Updates Implementation

## Runtime Flags and their Meaning

### Data Source Flag

- `is_differential_updates = false`: absence-based deletion is enabled for sync runs.
- `is_differential_updates = true`: absence-based deletion is disabled for sync runs.

### Trip Flag

- `is_complete_stop_sequence = true`: the record is treated as a full stop sequence and is eligible for full nominal propagation.
- `is_complete_stop_sequence = false`: the record is treated as partial/incremental and merged carefully with persisted state.

## Trip Update Synchronization Flow

`TripUpdateProcessingService.sync_records` executes this order:

1. Read invalid-reference policy and `is_differential_updates` from the data source row.
2. Initialize identifier mapping and prefetch the nominal GTFS IDs of the incoming records from the Redis cache (see [gtfs-id-cache.md](gtfs-id-cache.md)).
3. Resolve existing realtime trips for this source and incoming trip UUIDs.
4. For each incoming trip-update record:
   - Map route and stop IDs.
   - Build stop-event validity from mapped stop IDs.
   - Resolve nominal trip matching if `trip_id` is not directly nominal.
   - Apply complete-sequence or incremental merge behavior.
   - Apply invalid-reference policy outcomes.
   - Upsert trip and replace stop events in one repository call.
5. After processing all records, optionally delete stale trips only when `is_differential_updates` is false.

## Complete Sequence Behavior

When `is_complete_stop_sequence` is true:

1. Nominal stop times are loaded by trip ID.
2. `_propagate_trip_update_stop_events` projects missing nominal stops and applies per-source behavior toggles:
   - `treat_unexpected_stop_as_added_stop`
   - `treat_missing_stop_as_canceled_stop`
3. Final stop events are renumbered in sequence order (`1..N`).
4. Scheduled anchors are persisted from the incoming record (`scheduled_start_*`, `scheduled_end_*`).
5. `start_time` is persisted from the incoming record.

## Incremental Sequence Behavior

When `is_complete_stop_sequence` is false, behavior depends on baseline availability:

1. If an existing persisted trip is complete (`existing_trip_model.is_complete_stop_sequence`):
   - persisted stop events are loaded,
   - `_merge_incremental_stop_events` merges incoming partial events into the existing full sequence,
   - `_propagate_incremental_delay` recomputes downstream arrival/departure estimates segment-by-segment,
   - merged result is renumbered (`1..N`),
   - persisted `is_complete_stop_sequence` remains `true`.
2. If no complete baseline exists:
   - incoming events are kept as partial,
   - `stop_sequence` is intentionally blank (`""`) for each stop event,
   - persisted `is_complete_stop_sequence` remains `false`.

For incremental updates, scheduled trip anchors and `start_time` are protected:

- complete baseline exists: keep existing `scheduled_start_*`, `scheduled_end_*`, and `start_time`.
- no complete baseline: keep anchors and `start_time` as `NULL` until a complete update arrives.

## Incremental Delay Propagation Details

`_propagate_incremental_delay` propagates timing from each explicitly matched stop to the next matched stop (or trip end):

1. Determine the reference delay from explicit departure, otherwise explicit arrival.
2. Propagate the delay to each intermediate stop arrival.
3. Compute departure from propagated delay.
4. At a timepoint (`scheduled_departure_time > scheduled_arrival_time`), early-running departures are clamped back to scheduled departure.
5. Late-running delays are never clamped and keep propagating.

This keeps incremental prognosis consistent with each stop's own `scheduled_*` values while allowing convergence at timepoints.

## Transformer Requirements For Incremental Support

`SiriEtTripUpdatesTransformer` provides the key signals used by sync logic:

1. `is_complete_stop_sequence` from `IsCompleteStopSequence`.
2. Scheduled anchors (`scheduled_start_*`, `scheduled_end_*`) only for complete sequences.
3. `start_time = None` for incomplete sequences.
4. `scheduled_intermediate_stops` extraction:
   - complete sequence: exclude first/last call (used as strong anchors),
   - incomplete sequence: include all delivered calls as fallback anchors.
5. Trip-window filter behavior:
   - complete sequence: reject trips where latest event is fully in the past,
   - incomplete sequence: allow records even if first delivered stop is in the recent past.

## Repository Persistence Semantics

`RealtimeRepository.update_trip_update_from_sync` persists trip updates as replace-on-write for stop events:

1. Queue one upsert of the trip update document, keyed by the document ID (`_id` is the trip UUID). It includes `is_complete_stop_sequence` and the nullable `start_time`.
2. The embedded `stop_events` array is replaced as a whole with the provided stop events, using normalized defaults (`original_stop_id`, `is_implied_schedule_relationship`). `stop_event_count` and `flags` are recomputed.
3. `created_at` is written only on insert. `is_active` is written on insert or on an eligible late match. A cached-ID assignment (`MATCHED_BY_CACHED_ID`) never overwrites the assignment type of an existing document.

The upsert is buffered in the current transaction and becomes visible with its commit, see [realtime-storage.md](realtime-storage.md).

The merge and delay-propagation logic lives in `StopEventPropagationService`, orchestrated by `TripUpdateProcessingService`; the repository persists the already-resolved stop-event list in the same document write.

## Late Matching of Unmatched Trips

A trip that could not be matched is stored with `trip_id == original_trip_id` and `is_trip_valid = false`. If a later run matches it to a nominal trip, `TripUpdateProcessingService` reuses the stored document of the same data source: the document keeps its `_id`, `trip_id` changes to the matched ID, and `is_trip_valid` becomes true. An incremental update is merged into a complete baseline before the change; a complete update replaces the stop sequence.

For a `NO_MATCH_GENERAL` to `MATCHED_BY_INTERMEDIATE_STOPS` transition, matching bypasses the ID cache to establish the assignment type. If the route and all merged stop events are valid, the existing document is activated and the external-to-nominal ID mapping is cached. Warnings do not prevent activation. If the route or a stop event is invalid, this transition is deferred and the original trip ID and assignment type are retained. The invalid-reference policy still applies. Other updates preserve the existing activation status.

If documents with both the original and matched `trip_id` already exist, sync raises an error instead of deleting either document. The matched ID has a unique index, so the collision must be resolved before retrying.

## Differential Deletion Semantics

Absence-based deletion of previously synced rows is disabled when a source is configured for differential updates.

Applied during realtime processing:

- Service alerts: `alerts_to_delete` is empty when `is_differential_updates` is true.
- Trip updates: `trips_to_delete` is empty when `is_differential_updates` is true.
- Vehicle positions: `vehicles_to_delete` is empty when `is_differential_updates` is true.

Policy-based explicit deletions (invalid-reference policy outcomes) still execute independently from differential mode.

## Explicit Deletion via `is_deleted`

Differential sources never signal a removal by absence, so a transformer can mark a record as removed with `is_deleted = true`. The field contract is defined in [transformation.md](transformation.md).

Processing is identical in `ServiceAlertProcessingService`, `TripUpdateProcessingService` and `VehiclePositionProcessingService`:

1. Records with `is_deleted = true` are split off before validation, matching and enrichment. Only their identity is used.
2. The matching entities of the current data source are deleted by ID inside the transaction of the run, together with the regular upserts.
3. The outcome is ignored. A missing entity (already removed by cleanup, or never stored because a transformer filter rejected it) is not an error and does not abort the run.
4. Explicit deletions run independently from `is_differential_updates`. Entities deleted this way are excluded from the absence-based deletion, so they are not deleted twice or counted twice.
5. Trip updates and vehicle positions are additionally looked up by their trip reference, since the stored ID may stem from the matched trip.

Deletions are scoped to the data source, so one source cannot remove entities of another.

The split of flagged records and the delete-by-ID step (deduplicated IDs, result ignored) are implemented once in `RealtimeProcessingServiceBase` (`_split_deleted_records`, `_delete_flagged_records`). Each processing service only supplies how a record resolves to entity IDs and which data-source-scoped repository delete to call.