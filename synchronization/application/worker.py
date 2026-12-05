"""Background worker that polls the cloud, applies remote commands and drains the outbox."""

import logging
from threading import Event, Thread
from time import monotonic

from shared.infrastructure.database import connect_database, db
from synchronization.application.services import (
    EdgeSupervisionService,
    TelemetrySynchronizationService,
)


logger = logging.getLogger(__name__)


class SynchronizationWorker:
    """Run the cloud work of one Edge process on a single thread, with two schedules.

    Every ``interval_seconds`` a bounded synchronization cycle delivers queued telemetry and
    events (and refreshes the configuration first). In between, the configuration alone is
    polled every ``config_poll_interval_seconds``, so a threshold the owner changes reaches the
    Edge sooner without sending telemetry more often.

    On every tick, before either, the supervision service applies the commands the apps gave
    through the cloud and reports a board that went quiet, so its event leaves in the same tick.
    """

    def __init__(
        self,
        synchronization_service: TelemetrySynchronizationService,
        interval_seconds: int,
        config_poll_interval_seconds: int | None = None,
        supervision_service: EdgeSupervisionService | None = None,
    ):
        self._synchronization_service = synchronization_service
        self._supervision_service = supervision_service
        self._interval_seconds = interval_seconds
        self._config_poll_interval_seconds = min(
            config_poll_interval_seconds or interval_seconds, interval_seconds
        )
        self._stop_event = Event()
        self._thread: Thread | None = None

    def start(self) -> None:
        """Start the daemon only once; no worker is created while sync is disabled."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = Thread(
            target=self._run,
            name="icetrack-telemetry-synchronization",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Request worker shutdown without blocking Flask process termination."""
        self._stop_event.set()

    def _run(self) -> None:
        next_synchronization = monotonic()
        while not self._stop_event.is_set():
            synchronize = monotonic() >= next_synchronization
            try:
                connect_database()
                self._supervise()
                if synchronize:
                    self._synchronize()
                else:
                    self._poll_configuration()
            except Exception:
                logger.exception("Unexpected synchronization worker failure")
            finally:
                if not db.is_closed():
                    db.close()
            if synchronize:
                next_synchronization = monotonic() + self._interval_seconds
            self._stop_event.wait(
                max(0.0, min(self._config_poll_interval_seconds, next_synchronization - monotonic()))
            )

    def _supervise(self) -> None:
        if self._supervision_service is None:
            return
        if self._supervision_service.report_silent_board():
            logger.warning("The board stopped delivering readings; DEVICE_LINK_LOST queued")
        for result in self._supervision_service.process_remote_commands():
            if result.outcome == "failed":
                logger.warning("Remote command %s not completed: %s", result.batch_uid, result.error)
            else:
                logger.info("Remote command %s %s", result.batch_uid, result.outcome)

    def _synchronize(self) -> None:
        for result in self._synchronization_service.synchronize_available():
            if result.outcome == "failed":
                logger.warning(
                    "Telemetry batch %s remains queued: %s",
                    result.batch_uid,
                    result.error,
                )

    def _poll_configuration(self) -> None:
        result = self._synchronization_service.refresh_configuration()
        if result.outcome == "failed":
            logger.warning("Cloud configuration not refreshed: %s", result.error)
