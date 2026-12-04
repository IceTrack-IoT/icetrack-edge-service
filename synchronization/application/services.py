"""Use case that polls Device Management and delivers durable telemetry batches."""

import json
from dataclasses import dataclass

from synchronization.infrastructure.cloud_gateway import (
    CloudRequestError,
    IceTrackCloudGateway,
)
from synchronization.infrastructure.repositories import (
    SynchronizationRepository,
    EdgeConfiguration,
    EdgeConfigurationRepository,
    TelemetrySyncBatch,
)
from telemetry.infrastructure.control_repository import EdgeControlRepository


@dataclass(frozen=True)
class SynchronizationResult:
    """Outcome of one explicit synchronization attempt."""

    outcome: str
    batch_uid: str | None = None
    sample_count: int = 0
    error: str | None = None


class TelemetrySynchronizationService:
    """Build and deliver batches while preserving a retryable local outbox."""

    def __init__(
        self,
        repository: SynchronizationRepository,
        configuration_repository: EdgeConfigurationRepository,
        control_repository: EdgeControlRepository,
        cloud_gateway: IceTrackCloudGateway,
        batch_size: int,
        sync_enabled: bool,
        device_uid: str,
    ):
        self._repository = repository
        self._configuration_repository = configuration_repository
        self._control_repository = control_repository
        self._cloud_gateway = cloud_gateway
        self._batch_size = batch_size
        self._sync_enabled = sync_enabled
        self._device_uid = device_uid

    def synchronize_once(self) -> SynchronizationResult:
        """Attempt delivery of one pending batch, keeping failures durable."""
        if not self._sync_enabled:
            return SynchronizationResult(
                outcome="disabled",
                error="Cloud synchronization is disabled",
            )
        if not self._cloud_gateway.is_configured:
            return SynchronizationResult(
                outcome="not_configured",
                error="Cloud synchronization is not configured",
            )
        configuration, configuration_error = self._refresh_configuration()
        if configuration is None:
            return SynchronizationResult(
                outcome="failed",
                error=configuration_error or "No cached cloud configuration is available",
            )
        event = self._control_repository.next_deliverable_event()
        if event is not None:
            return self._deliver_event(event)
        batch = self._repository.next_deliverable_batch(
            self._batch_size, configuration.config_version
        )
        if batch is None:
            return SynchronizationResult(outcome="idle")
        return self._deliver(batch)

    def refresh_configuration(self) -> SynchronizationResult:
        """Poll only the cloud configuration, so a new threshold reaches the Edge between deliveries."""
        if not self._sync_enabled:
            return SynchronizationResult(
                outcome="disabled",
                error="Cloud synchronization is disabled",
            )
        if not self._cloud_gateway.is_configured:
            return SynchronizationResult(
                outcome="not_configured",
                error="Cloud synchronization is not configured",
            )
        configuration, error = self._refresh_configuration()
        if error is not None or configuration is None:
            return SynchronizationResult(
                outcome="failed",
                error=error or "No cached cloud configuration is available",
            )
        return SynchronizationResult(outcome="configuration_refreshed")

    def synchronize_available(self, maximum_batches: int = 5) -> list[SynchronizationResult]:
        """Deliver a bounded number of queued batches during one worker cycle."""
        results: list[SynchronizationResult] = []
        for _ in range(maximum_batches):
            result = self.synchronize_once()
            results.append(result)
            if result.outcome != "synchronized":
                break
        return results

    def status_counts(self) -> dict[str, int]:
        """Expose local queue health without exposing stored telemetry values."""
        return {
            **self._repository.status_counts(),
            **self._control_repository.status_counts(),
        }

    def _deliver(self, batch: TelemetrySyncBatch) -> SynchronizationResult:
        try:
            self._cloud_gateway.submit_batch(batch)
        except CloudRequestError as error:
            self._repository.mark_failed(batch.batch_uid, str(error))
            return SynchronizationResult(
                outcome="failed",
                batch_uid=batch.batch_uid,
                sample_count=batch.sample_count,
                error=str(error),
            )
        self._repository.mark_synchronized(batch.batch_uid)
        return SynchronizationResult(
            outcome="synchronized",
            batch_uid=batch.batch_uid,
            sample_count=batch.sample_count,
        )

    def _deliver_event(self, event) -> SynchronizationResult:
        try:
            self._cloud_gateway.submit_event(event)
        except CloudRequestError as error:
            self._control_repository.mark_event_failed(event.event_uid, str(error))
            return SynchronizationResult(
                outcome="failed", batch_uid=event.event_uid, error=str(error)
            )
        self._control_repository.mark_event_synchronized(event.event_uid)
        return SynchronizationResult(outcome="synchronized", batch_uid=event.event_uid)

    def _refresh_configuration(self) -> tuple[EdgeConfiguration | None, str | None]:
        """Refresh the cache, retaining its last valid value while the WAN is unavailable."""
        cached = self._configuration_repository.get(self._device_uid)
        etag = f'"{cached.config_version}"' if cached is not None else None
        try:
            result = self._cloud_gateway.fetch_configuration(etag)
        except CloudRequestError as error:
            return cached, str(error)
        if result.unchanged:
            return cached, None
        if result.configuration is None:
            return cached, "Cloud configuration response is incomplete"
        cloud_configuration = result.configuration
        return self._configuration_repository.save(
            EdgeConfiguration(
                device_uid=self._device_uid,
                config_version=cloud_configuration.config_version,
                min_celsius=cloud_configuration.min_celsius,
                max_celsius=cloud_configuration.max_celsius,
                sustained_excursion_minutes=cloud_configuration.sustained_excursion_minutes,
                hysteresis_margin_celsius=cloud_configuration.hysteresis_margin_celsius,
                missed_sync_windows_for_offline=cloud_configuration.missed_sync_windows_for_offline,
                grants_json=json.dumps(cloud_configuration.grants, separators=(",", ":")),
                door_open_light_threshold_percent=cloud_configuration.door_open_light_threshold_percent,
                door_open_alert_minutes=cloud_configuration.door_open_alert_minutes,
                light_debounce_seconds=cloud_configuration.light_debounce_seconds,
                calibration_offset_celsius=cloud_configuration.calibration_offset_celsius,
            )
        ), None
