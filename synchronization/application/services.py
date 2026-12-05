"""Use case that polls Device Management and delivers durable telemetry batches."""

import json
from dataclasses import dataclass

from synchronization.infrastructure.cloud_gateway import (
    CloudRequestError,
    IceTrackCloudGateway,
)
from telemetry.application.control_services import EdgeControlService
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

class EdgeSupervisionService:
    """Work the Edge does for its board between telemetry deliveries.

    - Applies the commands the apps give through the cloud (maintenance, buzzer, signal test),
      so the technician and the owner need no access to the site network. Each command is
      applied once by its uid and answered; the board receives it with the response to its
      next reading.
    - Reports a board that stopped delivering readings, so the cloud marks the unit offline in
      about 30 s instead of waiting for its own silence window.
    """

    def __init__(
        self,
        cloud_gateway: IceTrackCloudGateway,
        control_service: EdgeControlService,
        sync_enabled: bool,
        device_uid: str,
    ):
        self._cloud_gateway = cloud_gateway
        self._control_service = control_service
        self._sync_enabled = sync_enabled
        self._device_uid = device_uid

    def process_remote_commands(self) -> list[SynchronizationResult]:
        """Collect, apply and answer the open commands of the board."""
        if not self._sync_enabled or not self._cloud_gateway.is_configured:
            return []
        try:
            commands = self._cloud_gateway.fetch_remote_commands()
        except CloudRequestError as error:
            return [SynchronizationResult(outcome="failed", error=str(error))]
        results: list[SynchronizationResult] = []
        for command in commands:
            try:
                result, _ = self._control_service.apply_remote_command(
                    self._device_uid, command.command_uid, command.command_type, command.active
                )
            except ValueError as error:
                results.append(
                    SynchronizationResult(
                        outcome="failed", batch_uid=command.command_uid, error=str(error)
                    )
                )
                continue
            try:
                # A lost answer is harmless: the cloud hands the command out again and the
                # stored outcome is replayed.
                self._cloud_gateway.submit_remote_command_result(
                    command.command_uid, result.as_response()
                )
            except CloudRequestError as error:
                results.append(
                    SynchronizationResult(
                        outcome="failed", batch_uid=command.command_uid, error=str(error)
                    )
                )
                continue
            results.append(
                SynchronizationResult(
                    outcome="applied" if result.applied else "rejected",
                    batch_uid=command.command_uid,
                )
            )
        return results

    def report_silent_board(self) -> bool:
        """Queue DEVICE_LINK_LOST once when the board stopped delivering readings."""
        return self._control_service.detect_link_lost(self._device_uid)
