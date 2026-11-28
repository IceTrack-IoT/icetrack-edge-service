"""Local device status for the technician mobile application."""

from datetime import UTC, datetime

from synchronization.infrastructure.repositories import (
    EdgeConfigurationRepository,
    SynchronizationRepository,
)
from telemetry.application.technician_services import (
    EdgeGrantDenied,
    TechnicianCommandService,
)
from telemetry.infrastructure.control_repository import EdgeControlRepository
from telemetry.infrastructure.repositories import TelemetryRepository


class DeviceStatusService:
    """Report what the Edge knows about its devices, without needing the WAN."""

    def __init__(
        self,
        configuration_repository: EdgeConfigurationRepository,
        control_repository: EdgeControlRepository,
        telemetry_repository: TelemetryRepository,
        synchronization_repository: SynchronizationRepository,
        technician_service: TechnicianCommandService,
        sync_enabled: bool,
    ):
        self._configuration_repository = configuration_repository
        self._control_repository = control_repository
        self._telemetry_repository = telemetry_repository
        self._synchronization_repository = synchronization_repository
        self._technician_service = technician_service
        self._sync_enabled = sync_enabled

    def status_for_grant(self, grant: str, device_uid: str | None = None) -> dict[str, object]:
        """Return the status of the devices the technician grant covers.

        Raises EdgeGrantDenied for an unknown or expired grant and EdgeGrantForbidden
        when a specific device is requested with a grant of another equipment.
        """
        if device_uid is not None:
            self._technician_service.authorize_device(device_uid, grant)
            device_uids = [device_uid]
        else:
            device_uids = self._technician_service.authorized_devices(grant)
            if not device_uids:
                raise EdgeGrantDenied("The technician grant is invalid or expired")

        devices = [self._device_status(uid) for uid in device_uids]
        pending = sum(device["pendingRecords"] for device in devices)
        return {
            "cloudSyncStatus": "SYNCHRONIZED" if self._sync_enabled and pending == 0 else "PENDING",
            "devices": devices,
        }

    def _device_status(self, device_uid: str) -> dict[str, object]:
        now = datetime.now(UTC)
        configuration = self._configuration_repository.get(device_uid)
        state = self._control_repository.get_state(device_uid)
        row = self._telemetry_repository.latest_sample_row(device_uid)

        maintenance_active = state.maintenance_active and (
            state.maintenance_expires_at is None or state.maintenance_expires_at > now
        )
        maintenance: dict[str, object] = {"active": maintenance_active}
        if maintenance_active:
            maintenance["origin"] = state.maintenance_origin
            if state.maintenance_expires_at is not None:
                maintenance["expiresAt"] = _iso(state.maintenance_expires_at)

        last_reading = None
        if row is not None:
            last_reading = {
                "readingUid": row.event_id,
                "temperature": row.temperature,
                "calibratedTemperature": row.calibrated_temperature,
                "humidity": row.humidity,
                "lightLevel": row.light_level,
                "presence": row.presence if row.presence_available else None,
                "sensorValid": row.sensor_valid,
                "underMaintenance": row.under_maintenance,
            }

        return {
            "deviceId": device_uid,
            "lastReading": last_reading,
            "receivedAt": _iso(row.received_at) if row is not None else None,
            "localExcursionOpen": state.excursion_active,
            "pendingRecords": self._synchronization_repository.pending_sample_count(device_uid)
            + self._control_repository.pending_event_count(device_uid),
            "appliedConfigVersion": configuration.config_version if configuration is not None else None,
            "maintenanceMode": maintenance,
            "sensorFault": {
                "active": state.sensor_fault_active,
                "reason": state.sensor_fault_reason,
            },
            "door": {
                "open": state.door_open,
                "openedAt": _iso(state.door_opened_at) if state.door_opened_at is not None else None,
            },
        }


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
