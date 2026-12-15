from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any
import uuid

from echogtfs.services.database.realtime_models import (
    ServiceAlert,
    ServiceAlertInformedEntity,
    StopEvent,
    TripUpdate,
    VehiclePosition,
)


class RealtimeRepositoryInterface(ABC):
    """Interface for realtime object data access."""

    @abstractmethod
    async def initialize(self) -> None:
        """Initialize repository resources and validate connectivity."""
        raise NotImplementedError

    @abstractmethod
    async def close(self) -> None:
        """Close repository resources."""
        raise NotImplementedError

    @abstractmethod
    def transaction(self, *, isolation_level: str | None = None) -> AbstractAsyncContextManager[Any]:
        """Run all repository writes inside the context as one atomic unit that becomes visible on commit."""
        raise NotImplementedError

    @abstractmethod
    async def count_service_alerts_by_active(self) -> tuple[int, int]:
        """Return the number of active and inactive service alerts."""
        raise NotImplementedError

    @abstractmethod
    async def count_trip_updates_by_status(self) -> tuple[int, int, int]:
        """Return the number of active (realtime), monitored and inactive trip updates."""
        raise NotImplementedError

    @abstractmethod
    async def count_vehicle_positions_by_active(self) -> tuple[int, int]:
        """Return the number of active and inactive vehicle positions."""
        raise NotImplementedError

    @abstractmethod
    async def delete_alerts_for_data_source(self, source_id: int) -> int:
        """Delete all alerts for one data source and return deleted row count."""
        raise NotImplementedError

    @abstractmethod
    async def get_realtime_service_alerts(self) -> list[ServiceAlert]:
        """Return active realtime service alerts with all required relationships."""
        raise NotImplementedError

    @abstractmethod
    async def list_expired_alert_ids(
        self,
        current_timestamp: int,
        *,
        only_active: bool,
        differential_source_ids: list[int] | None = None,
    ) -> list[uuid.UUID]:
        """Return expired alert IDs, optionally limited to internal and differential-source alerts."""
        raise NotImplementedError

    @abstractmethod
    async def list_alert_ids_expired_before(
        self,
        cutoff_timestamp: int,
        *,
        differential_source_ids: list[int],
    ) -> list[uuid.UUID]:
        """Return internal and differential-source alert IDs expired before the cutoff."""
        raise NotImplementedError

    @abstractmethod
    async def deactivate_service_alerts(self, alert_ids: list[uuid.UUID]) -> int:
        """Set is_active=False for the provided alert ids and return affected row count."""
        raise NotImplementedError

    @abstractmethod
    async def delete_service_alerts_by_ids(self, alert_ids: list[uuid.UUID]) -> int:
        """Delete service alerts by ids and return affected row count."""
        raise NotImplementedError

    @abstractmethod
    async def list_service_alerts_for_data_source(self, source_id: int) -> list[ServiceAlert]:
        """Return all service alerts currently linked to one data source."""
        raise NotImplementedError

    @abstractmethod
    async def list_service_alerts_paginated(
        self,
        *,
        page: int,
        limit: int,
        sort: str,
        search: str,
        is_active: bool | None,
        has_data_source: bool | None,
    ) -> tuple[list[ServiceAlert], int]:
        """Return paginated service alerts with total count and required relationships loaded."""
        raise NotImplementedError

    @abstractmethod
    async def get_service_alert_by_id_with_relations(self, alert_id: uuid.UUID) -> ServiceAlert | None:
        """Return one service alert by id with all required relationships, or None when not found."""
        raise NotImplementedError

    @abstractmethod
    async def create_service_alert(
        self,
        *,
        cause: str,
        effect: str,
        severity_level: str,
        is_active: bool,
        translations: list[dict[str, Any]],
        active_periods: list[dict[str, Any]],
        informed_entities: list[dict[str, Any]],
    ) -> ServiceAlert:
        """Create one service alert including child records and return it with relationships loaded."""
        raise NotImplementedError

    @abstractmethod
    async def update_service_alert(
        self,
        alert_id: uuid.UUID,
        *,
        cause: str | None = None,
        effect: str | None = None,
        severity_level: str | None = None,
        is_active: bool | None = None,
        translations: list[dict[str, Any]] | None = None,
        active_periods: list[dict[str, Any]] | None = None,
        informed_entities: list[dict[str, Any]] | None = None,
    ) -> ServiceAlert | None:
        """Update one service alert and optionally replace child records. Returns None when not found."""
        raise NotImplementedError

    @abstractmethod
    async def toggle_service_alert_active(self, alert_id: uuid.UUID) -> ServiceAlert | None:
        """Toggle the is_active flag for one service alert and return updated model, or None when not found."""
        raise NotImplementedError

    @abstractmethod
    async def list_service_alerts_by_ids(self, alert_ids: list[uuid.UUID]) -> list[ServiceAlert]:
        """Return service alerts by ids."""
        raise NotImplementedError

    @abstractmethod
    async def delete_service_alerts_for_data_source_by_ids(
        self,
        source_id: int,
        alert_ids: list[uuid.UUID],
    ) -> int:
        """Delete service alerts by ids only when they belong to a specific data source."""
        raise NotImplementedError

    @abstractmethod
    async def upsert_service_alert_from_sync(
        self,
        *,
        alert_id: uuid.UUID,
        source_id: int,
        cause: str,
        effect: str,
        severity_level: str,
        is_active_on_create: bool,
        translations: list[dict[str, Any]],
        active_periods: list[dict[str, Any]],
        informed_entities: list[dict[str, Any]],
    ) -> str:
        """Create or update one synchronized alert and replace child records."""
        raise NotImplementedError

    @abstractmethod
    async def get_realtime_trips(self) -> list[TripUpdate]:
        """Return active realtime trips with stop events and vehicle relations loaded."""
        raise NotImplementedError

    @abstractmethod
    async def list_trips_paginated(
        self,
        *,
        page: int,
        limit: int,
        sort: str,
        search: str,
        is_active: bool | None,
    ) -> tuple[list[TripUpdate], int]:
        """Return paginated realtime trips with total count and required relationships loaded."""
        raise NotImplementedError

    @abstractmethod
    async def list_trip_ids_with_invalid_stop_events(self, trip_ids: list[str]) -> set[str]:
        """Return trip ids where at least one stop event has is_valid=False."""
        raise NotImplementedError

    @abstractmethod
    async def is_trip_referenced_by_any_object(self, trip_id: str) -> bool:
        """Return True if any trip update, vehicle position or service alert references the trip id (matched or original)."""
        raise NotImplementedError

    @abstractmethod
    async def toggle_trip_active(self, trip_uuid: uuid.UUID) -> TripUpdate | None:
        """Toggle the is_active flag for one realtime trip and return updated model."""
        raise NotImplementedError

    @abstractmethod
    async def delete_trips_for_data_source(self, source_id: int) -> int:
        """Delete all realtime trips for one data source and return deleted row count."""
        raise NotImplementedError

    @abstractmethod
    async def list_trips_for_data_source(self, source_id: int) -> list[TripUpdate]:
        """Return all realtime trips currently linked to one data source."""
        raise NotImplementedError

    @abstractmethod
    async def list_trips_by_ids(self, trip_ids: list[uuid.UUID]) -> list[TripUpdate]:
        """Return realtime trips by ids."""
        raise NotImplementedError

    @abstractmethod
    async def list_trips_by_trip_ids(self, trip_ids: list[str]) -> list[TripUpdate]:
        """Return realtime trips by trip_id values."""
        raise NotImplementedError

    @abstractmethod
    async def list_stop_events_for_trip(self, trip_id: str) -> list[StopEvent]:
        """Return persisted stop events for one trip_id, ordered by stop_sequence."""
        raise NotImplementedError

    @abstractmethod
    async def list_trip_ids_ended_before(self, cutoff: datetime) -> list[str]:
        """Return trip_id values for all realtime trips whose last stop event ended before cutoff, regardless of data source.

        The end is the departure (else arrival) of the last stop event, preferring realtime over nominal times.
        """
        raise NotImplementedError

    @abstractmethod
    async def delete_trips_by_trip_ids(self, trip_ids: list[str]) -> int:
        """Delete realtime trip rows by trip_id and return the deleted row count."""
        raise NotImplementedError

    @abstractmethod
    async def delete_trips_for_data_source_by_ids(
        self,
        source_id: int,
        trip_ids: list[uuid.UUID],
    ) -> int:
        """Delete realtime trips by ids only when they belong to a specific data source."""
        raise NotImplementedError

    @abstractmethod
    async def update_trip_update_from_sync(
        self,
        *,
        trip_uuid: uuid.UUID,
        source_id: int,
        trip_id: str,
        mapped_trip_id: str | None = None,
        original_trip_id: str | None = None,
        start_time: str | None,
        start_date: str,
        route_id: str,
        mapped_route_id: str | None = None,
        original_route_id: str | None = None,
        schedule_relationship: str,
        assignment_type: str,
        is_active_on_create: bool,
        is_trip_valid: bool,
        is_route_valid: bool,
        stop_events: list[dict[str, Any]],
        scheduled_start_stop_id: str | None = None,
        scheduled_end_stop_id: str | None = None,
        scheduled_start_time: datetime | None = None,
        scheduled_end_time: datetime | None = None,
        is_complete_stop_sequence: bool = True,
        activate_on_match: bool = False,
    ) -> str:
        """Create or update a trip, optionally activating an unmatched trip during matching."""
        raise NotImplementedError

    @abstractmethod
    async def get_realtime_vehicles(self) -> list[VehiclePosition]:
        """Return active realtime vehicle positions with trip relations loaded."""
        raise NotImplementedError

    @abstractmethod
    async def list_vehicles_paginated(
        self,
        *,
        page: int,
        limit: int,
        search: str,
        is_active: bool | None,
    ) -> tuple[list[VehiclePosition], int]:
        """Return paginated realtime vehicles with total count and required relationships loaded."""
        raise NotImplementedError    

    @abstractmethod
    async def toggle_vehicle_active(self, vehicle_uuid: uuid.UUID) -> VehiclePosition | None:
        """Toggle the is_active flag for one realtime vehicle and return updated model."""
        raise NotImplementedError

    @abstractmethod
    async def delete_vehicles_for_data_source(self, source_id: int) -> int:
        """Delete all realtime vehicles for one data source and return deleted row count."""
        raise NotImplementedError

    @abstractmethod
    async def list_vehicles_for_data_source(self, source_id: int) -> list[VehiclePosition]:
        """Return all realtime vehicles currently linked to one data source."""
        raise NotImplementedError

    @abstractmethod
    async def list_vehicles_by_ids(self, vehicle_ids: list[uuid.UUID]) -> list[VehiclePosition]:
        """Return realtime vehicles by ids."""
        raise NotImplementedError

    @abstractmethod
    async def list_vehicles_updated_before(self, cutoff: datetime) -> list[VehiclePosition]:
        """Return all realtime vehicles last updated before cutoff, regardless of data source."""
        raise NotImplementedError

    @abstractmethod
    async def delete_vehicles_by_ids(self, vehicle_ids: list[uuid.UUID]) -> int:
        """Delete realtime vehicles by ids, regardless of data source, and return deleted row count."""
        raise NotImplementedError

    @abstractmethod
    async def delete_vehicles_for_data_source_by_ids(
        self,
        source_id: int,
        vehicle_ids: list[uuid.UUID],
    ) -> int:
        """Delete realtime vehicles by ids only when they belong to a specific data source."""
        raise NotImplementedError

    @abstractmethod
    async def update_vehicle_position_from_sync(
        self,
        *,
        vehicle_uuid: uuid.UUID,
        source_id: int,
        trip_id: str,
        trip_mapped_trip_id: str | None,
        trip_original_trip_id: str | None,
        trip_start_time: str,
        trip_start_date: str,
        trip_route_id: str,
        trip_mapped_route_id: str | None,
        trip_original_route_id: str | None,
        trip_schedule_relationship: str,
        trip_assignment_type: str,
        trip_is_trip_valid: bool,
        trip_is_route_valid: bool,
        trip_scheduled_start_stop_id: str | None,
        trip_scheduled_end_stop_id: str | None,
        trip_scheduled_start_time: datetime | None,
        trip_scheduled_end_time: datetime | None,
        vehicle_id: str,
        vehicle_label: str | None,
        vehicle_license_plate: str | None,
        vehicle_wheelchair_accessible: str,
        timestamp: Any,
        latitude: float,
        longitude: float,
        stop_id: str | None,
        mapped_stop_id: str | None,
        original_stop_id: str | None,
        is_stop_valid: bool,
        current_status: str,
        congestion_level: str,
        is_active_on_create: bool,
    ) -> str:
        """Create or update one synchronized vehicle position including its embedded trip descriptor."""
        raise NotImplementedError

    @abstractmethod
    async def list_realtime_object_statistics(self, route_ids: list[str]) -> dict[str, Any]:
        """Return active alert count plus route-based trip and vehicle statistics."""
        raise NotImplementedError

    @abstractmethod
    async def list_informed_entities_with_invalid_references(self) -> list[ServiceAlertInformedEntity]:
        """Return informed entities with invalid references and required alert relations loaded."""
        raise NotImplementedError

    @abstractmethod
    async def list_stop_events_with_invalid_references(self) -> list[StopEvent]:
        """Return stop events with invalid references and required trip relations loaded."""
        raise NotImplementedError

    @abstractmethod
    async def list_trips_with_invalid_references(self) -> list[TripUpdate]:
        """Return trips with invalid route or trip references and required relations loaded."""
        raise NotImplementedError

    @abstractmethod
    async def list_vehicles_with_invalid_references(self) -> list[VehiclePosition]:
        """Return vehicle positions with invalid trip, route or stop references."""
        raise NotImplementedError

    @abstractmethod
    async def list_vehicles_with_non_global_ids(self, pattern: str) -> list[VehiclePosition]:
        """Return vehicle positions with stop, route or trip IDs that do not match the global-ID pattern."""
        raise NotImplementedError

    @abstractmethod
    async def list_stop_events_with_implied_deviation_schedule_relationships(self) -> list[StopEvent]:
        """Return implied deviation stop events with required trip relations loaded."""
        raise NotImplementedError

    @abstractmethod
    async def list_stop_events_with_changed_stop_id(self) -> list[StopEvent]:
        """Return stop events where stop_id differs from original_stop_id."""
        raise NotImplementedError

    @abstractmethod
    async def list_informed_entities_with_non_global_ids(self, pattern: str) -> list[ServiceAlertInformedEntity]:
        """Return informed entities where agency, route, stop, or trip ids do not match global-id pattern."""
        raise NotImplementedError

    @abstractmethod
    async def list_stop_events_with_non_global_ids(self, pattern: str) -> list[StopEvent]:
        """Return stop events whose stop_id does not match the provided global-id pattern."""
        raise NotImplementedError

    @abstractmethod
    async def list_trips_with_non_global_ids(self, pattern: str) -> list[TripUpdate]:
        """Return trips where route_id or trip_id does not match the provided global-id pattern."""
        raise NotImplementedError

    @abstractmethod
    async def list_stop_events_with_departure_before_arrival(self) -> list[StopEvent]:
        """Return stop events where departure_time is earlier than arrival_time."""
        raise NotImplementedError
