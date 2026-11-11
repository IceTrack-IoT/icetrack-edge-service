"""Application use case for accepting refrigeration telemetry."""

from datetime import datetime

from telemetry.application.errors import DeviceAuthenticationFailed
from telemetry.domain.entities import TelemetrySample
from telemetry.domain.repositories import TelemetryRepository, TelemetrySaveResult
from telemetry.infrastructure.repositories import TelemetryRepository as TelemetryRepositoryImpl
from telemetry.integration.iam_anti_corruption_layer import IamAntiCorruptionLayer


class TelemetryApplicationService:
    """Authenticate, validate and persist one ESP32 measurement."""

    def __init__(
        self,
        iam_anti_corruption_layer: IamAntiCorruptionLayer,
        telemetry_repository: TelemetryRepository | None = None,
    ):
        self._telemetry_repository = telemetry_repository or TelemetryRepositoryImpl()
        self._iam_anti_corruption_layer = iam_anti_corruption_layer

    def record_sample(
        self,
        device_uid: str,
        event_id: str,
        firmware_version: str,
        temperature: float,
        humidity: float,
        light_level: int | None,
        presence: bool | None,
        presence_available: bool,
        sensor_valid: bool,
        sensor_failures: int,
        sequence: int,
        uptime_ms: int,
        captured_epoch: int,
        recorded_at: datetime | None,
        api_key: str,
    ) -> TelemetrySaveResult:
        """Accept one authenticated measurement through the domain aggregate."""
        device = self._iam_anti_corruption_layer.authenticated_submitting_device(
            device_uid, api_key
        )
        if device is None:
            raise DeviceAuthenticationFailed
        sample = TelemetrySample.record(
            device,
            event_id,
            firmware_version,
            temperature,
            humidity,
            light_level,
            presence,
            presence_available,
            sensor_valid,
            sensor_failures,
            sequence,
            uptime_ms,
            captured_epoch,
            recorded_at,
        )
        return self._telemetry_repository.save_idempotently(sample)

    def is_authenticated(self, device_uid: str, api_key: str) -> bool:
        """Check a local device credential for non-telemetry Edge endpoints."""
        return self._iam_anti_corruption_layer.authenticated_submitting_device(
            device_uid, api_key
        ) is not None
