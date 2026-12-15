# Matching Service

## Purpose

The matching service resolves an external realtime `trip_id` to one unique nominal GTFS trip ID. It returns `None` when it cannot establish a unique match.

## Public Contract

The service method is asynchronous:

```python
match(
    *,
    trip_id: str,
    route_id: str | None = None,
    operation_day_date: date | None = None,
    scheduled_start_time: datetime | None = None,
    scheduled_end_time: datetime | None = None,
    scheduled_start_stop_id: str | None = None,
    scheduled_end_stop_id: str | None = None,
    scheduled_intermediate_stops: list[tuple[str, datetime]] | None = None,
    is_complete_stop_sequence: bool = True,
    intermediate_stop_sample_size: int = 3,
    use_cache: bool = True,
) -> tuple[str | None, AssignmentType]:
```

The result is one GTFS trip ID when exactly one valid match is found. Cache hits are returned immediately unless `use_cache` is false. No exception is raised for missing, invalid, or ambiguous matches.

The `AssignentType` is returned for a technical description of the matching result.

## Matching Pipeline

After the cache lookup and route precondition, matching proceeds in this order:

1. Start/end anchor matching.
2. Intermediate-stop fallback, when anchor matching was skipped or did not return exactly one trip.

The service caches a result only after either matching stage returns exactly one trip ID.

## Cache Lookup and Preconditions

Unless `use_cache` is false, the cache is queried first with the external `trip_id`. A cache hit returns the cached GTFS trip ID without a repository query. Trip-update late matching bypasses the cache when the assignment method must be established; see [differential-incremental.md](differential-incremental.md).

After a cache miss, `route_id` is required. If it is `None`, matching returns `None` without querying the repository.

## ID Normalization

Before start/end matching, present `scheduled_start_stop_id` and `scheduled_end_stop_id` values are reduced with `GlobalId.level(..., 3)`.

Before intermediate-stop matching, each anchor is validated and normalized:

- Empty stop IDs are discarded.
- Entries whose time is not a `datetime` are discarded.
- Remaining stop IDs are reduced with `GlobalId.level(..., 3)`.

If all supplied intermediate anchors are discarded, fallback matching is not attempted. If more anchors remain than `intermediate_stop_sample_size` (default 3), that many are drawn at random with `random.sample(...)`, then reordered to preserve their original input order; otherwise all remaining anchors are used. `TripUpdateProcessingService.MAX_INTERMEDIATE_STOP_SAMPLE_SIZE` (3) defines the limit for trip updates.

## Start/End Anchor Matching

This stage runs only when `scheduled_start_time` is not `None`. It calls `find_trip_ids_by_match_properties(...)` with:

- `route_id`
- `operation_day_date`
- `scheduled_start_time`
- `scheduled_end_time`
- normalized start and end stop IDs

When `operation_day_date` is `None`, the service uses `scheduled_start_time.date()` for this repository call. The repository determines which trips satisfy the supplied match properties, including any time matching rules.

The stage succeeds only when the repository returns exactly one trip ID. On success, the service caches the mapping from the external `trip_id` to that GTFS trip ID. Otherwise, it proceeds to the fallback checks.

## Intermediate-Stop Fallback

Fallback matching runs when start/end matching was skipped or failed and at least one intermediate anchor remains after normalization.

The service first requests route-scoped candidate IDs with `find_trip_ids_by_match_properties(...)`, passing `route_id` and the supplied `operation_day_date`. If no candidates are returned, fallback fails.

For each candidate, the service loads the trip and its stop times with `get_gtfs_trip_with_stop_times(...)`. A candidate matches only when every sampled intermediate anchor (at most three) matches in the same sequence order as provided to the matching service:

1. The trip must have a non-empty `stop_times` list.
2. The stop time must have a string `stop_id` and a non-null `departure_time`.
3. The candidate stop ID must start with the normalized anchor stop ID (matching based on station level).
4. Both departure and scheduled times must be datetimes whose UTC values differ by no more than **120 seconds**.

Matching is sequential: after one anchor matches at index `i` in `stop_times`, the next anchor is searched only in entries after `i`. If any anchor has no matching stop time in that forward-only search, the candidate is rejected. Fallback succeeds only when exactly one candidate remains. That result is then cached.

## Datetime Handling

The fallback comparison converts datetimes with `_to_utc(value)`:

- Non-datetime values produce `None`.
- Naive datetimes are interpreted as UTC.
- Aware datetimes are converted to UTC.

An anchor cannot match when either time cannot be converted to UTC.

## Determinism and Caching

Only one unique candidate is accepted. Zero candidates and ambiguous results return `None`. In any case, the `AssignmentType` is returned in order to store it on each trip object.

The cache key is the external realtime `trip_id`. No cache write occurs when matching fails, is ambiguous, or stops at a precondition or normalization check.

A cache entry is evicted (`pop_trip_id`) only after the trip update or vehicle position was deleted and `RealtimeRepository.is_trip_referenced_by_any_object(trip_id)` reports that no trip update, vehicle position or service alert informed entity still references the trip ID (matched or original). Otherwise the entry is kept.
