"""SQLite persistence adapters for local refrigeration evaluation state and events."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from random import SystemRandom
from uuid import uuid4

from telemetry.infrastructure.models import (
    EdgeActionReceiptModel,
    EdgeButtonActivationModel,
    EdgeEventOutboxModel,
    EdgeRuntimeStateModel,
)


PENDING = "PENDING"
FAILED = "FAILED"
SYNCHRONIZED = "SYNCHRONIZED"
_RETRY_RANDOM = SystemRandom()
_MAX_RETRY_SECONDS = 300


@dataclass(frozen=True)
class EdgeRuntimeState:
    """The persisted state from which ESP32 directives are built."""

    device_uid: str
    config_version: int | None = None
    excursion_active: bool = False
    excursion_started_at: datetime | None = None
    peak_temperature: float | None = None
    outside_started_at: datetime | None = None
    recovery_started_at: datetime | None = None
    maintenance_active: bool = False
    maintenance_origin: str | None = None
    maintenance_expires_at: datetime | None = None
    buzzer_muted: bool = False
    signal_test_pending: bool = False


@dataclass(frozen=True)
class EdgeEvent:
    """Cloud event payload held in the local outbox until delivery succeeds."""

    event_uid: str
    device_uid: str
    event_type: str
    occurred_at: datetime
    temperature_celsius: float | None = None
    peak_temperature_celsius: float | None = None
    origin: str | None = None
    closure_reason: str | None = None


@dataclass(frozen=True)
class ActionReceipt:
    """Stored result for a side-effecting local command."""

    action_uid: str
    device_uid: str
    action_type: str
    request: dict[str, object]
    response: dict[str, object]


class EdgeControlRepository:
    """Repository for local runtime state, button quota and event outbox."""

    def migrate_schema(self) -> None:
        """Add retry scheduling to installations created before retry backoff existed."""
        database = EdgeEventOutboxModel._meta.database
        columns = {column.name for column in database.get_columns("edge_event_outbox")}
        if "next_attempt_at" not in columns:
            database.execute_sql(
                'ALTER TABLE "edge_event_outbox" ADD COLUMN "next_attempt_at" DATETIME NULL'
            )

    @property
    def database(self):
        return EdgeEventOutboxModel._meta.database

    def get_state(self, device_uid: str) -> EdgeRuntimeState:
        row = EdgeRuntimeStateModel.get_or_none(
            EdgeRuntimeStateModel.device_uid == device_uid
        )
        return self._to_state(row) if row is not None else EdgeRuntimeState(device_uid)

    def save_state(self, state: EdgeRuntimeState) -> EdgeRuntimeState:
        now = datetime.now(UTC)
        values = {
            "config_version": state.config_version,
            "excursion_active": state.excursion_active,
            "excursion_started_at": state.excursion_started_at,
            "peak_temperature": state.peak_temperature,
            "outside_started_at": state.outside_started_at,
            "recovery_started_at": state.recovery_started_at,
            "maintenance_active": state.maintenance_active,
            "maintenance_origin": state.maintenance_origin,
            "maintenance_expires_at": state.maintenance_expires_at,
            "buzzer_muted": state.buzzer_muted,
            "signal_test_pending": state.signal_test_pending,
            "updated_at": now,
        }
        EdgeRuntimeStateModel.insert(device_uid=state.device_uid, **values).on_conflict(
            conflict_target=[EdgeRuntimeStateModel.device_uid], update=values
        ).execute()
        return state

    def register_button_activation(self, device_uid: str, activated_at: datetime) -> None:
        EdgeButtonActivationModel.create(device_uid=device_uid, activated_at=activated_at)

    def get_action_receipt(self, action_uid: str) -> ActionReceipt | None:
        row = EdgeActionReceiptModel.get_or_none(
            EdgeActionReceiptModel.action_uid == action_uid
        )
        if row is None:
            return None
        return ActionReceipt(
            action_uid=row.action_uid,
            device_uid=row.device_uid,
            action_type=row.action_type,
            request=json.loads(row.request_json),
            response=json.loads(row.response_json),
        )

    def save_action_receipt(
        self,
        action_uid: str,
        device_uid: str,
        action_type: str,
        request: dict[str, object],
        response: dict[str, object],
    ) -> ActionReceipt:
        """Persist the successful result so a network retry cannot repeat it."""
        receipt = ActionReceipt(
            action_uid=action_uid,
            device_uid=device_uid,
            action_type=action_type,
            request=request,
            response=response,
        )
        EdgeActionReceiptModel.create(
            action_uid=receipt.action_uid,
            device_uid=receipt.device_uid,
            action_type=receipt.action_type,
            request_json=json.dumps(receipt.request, sort_keys=True, separators=(",", ":")),
            response_json=json.dumps(receipt.response, sort_keys=True, separators=(",", ":")),
            created_at=datetime.now(UTC),
        )
        return receipt

    def button_activations_last_day(self, device_uid: str, now: datetime) -> int:
        return (
            EdgeButtonActivationModel.select()
            .where(
                (EdgeButtonActivationModel.device_uid == device_uid)
                & (EdgeButtonActivationModel.activated_at >= now - timedelta(hours=24))
            )
            .count()
        )

    def enqueue_event(
        self,
        device_uid: str,
        event_type: str,
        occurred_at: datetime,
        temperature_celsius: float | None = None,
        peak_temperature_celsius: float | None = None,
        origin: str | None = None,
        closure_reason: str | None = None,
    ) -> EdgeEvent:
        event = EdgeEvent(
            event_uid=str(uuid4()),
            device_uid=device_uid,
            event_type=event_type,
            occurred_at=occurred_at,
            temperature_celsius=temperature_celsius,
            peak_temperature_celsius=peak_temperature_celsius,
            origin=origin,
            closure_reason=closure_reason,
        )
        EdgeEventOutboxModel.create(
            event_uid=event.event_uid,
            device_uid=event.device_uid,
            event_type=event.event_type,
            occurred_at=event.occurred_at,
            temperature_celsius=event.temperature_celsius,
            peak_temperature_celsius=event.peak_temperature_celsius,
            origin=event.origin,
            closure_reason=event.closure_reason,
            status=PENDING,
            created_at=datetime.now(UTC),
        )
        return event

    def next_deliverable_event(self) -> EdgeEvent | None:
        now = datetime.now(UTC)
        row = (
            EdgeEventOutboxModel.select()
            .where(
                (EdgeEventOutboxModel.status == PENDING)
                | (
                    (EdgeEventOutboxModel.status == FAILED)
                    & (
                        EdgeEventOutboxModel.next_attempt_at.is_null(True)
                        | (EdgeEventOutboxModel.next_attempt_at <= now)
                    )
                )
            )
            .order_by(EdgeEventOutboxModel.created_at)
            .first()
        )
        return self._to_event(row) if row is not None else None

    def mark_event_synchronized(self, event_uid: str) -> None:
        EdgeEventOutboxModel.update(
            status=SYNCHRONIZED,
            synchronized_at=datetime.now(UTC),
            last_sync_error=None,
            next_attempt_at=None,
        ).where(EdgeEventOutboxModel.event_uid == event_uid).execute()

    def mark_event_failed(self, event_uid: str, error: str) -> None:
        row = EdgeEventOutboxModel.get_or_none(
            EdgeEventOutboxModel.event_uid == event_uid
        )
        attempts = (row.sync_attempts if row is not None else 0) + 1
        EdgeEventOutboxModel.update(
            status=FAILED,
            sync_attempts=attempts,
            last_sync_error=(error or "Unknown synchronization error")[:500],
            next_attempt_at=_next_retry_at(attempts),
        ).where(EdgeEventOutboxModel.event_uid == event_uid).execute()

    def status_counts(self) -> dict[str, int]:
        return {
            "pending_events": EdgeEventOutboxModel.select()
            .where(EdgeEventOutboxModel.status == PENDING)
            .count(),
            "failed_events": EdgeEventOutboxModel.select()
            .where(EdgeEventOutboxModel.status == FAILED)
            .count(),
            "synchronized_events": EdgeEventOutboxModel.select()
            .where(EdgeEventOutboxModel.status == SYNCHRONIZED)
            .count(),
        }

    @staticmethod
    def _to_state(row: EdgeRuntimeStateModel) -> EdgeRuntimeState:
        return EdgeRuntimeState(
            device_uid=row.device_uid,
            config_version=row.config_version,
            excursion_active=row.excursion_active,
            excursion_started_at=row.excursion_started_at,
            peak_temperature=row.peak_temperature,
            outside_started_at=row.outside_started_at,
            recovery_started_at=row.recovery_started_at,
            maintenance_active=row.maintenance_active,
            maintenance_origin=row.maintenance_origin,
            maintenance_expires_at=row.maintenance_expires_at,
            buzzer_muted=row.buzzer_muted,
            signal_test_pending=row.signal_test_pending,
        )

    @staticmethod
    def _to_event(row: EdgeEventOutboxModel) -> EdgeEvent:
        return EdgeEvent(
            event_uid=row.event_uid,
            device_uid=row.device_uid,
            event_type=row.event_type,
            occurred_at=row.occurred_at,
            temperature_celsius=row.temperature_celsius,
            peak_temperature_celsius=row.peak_temperature_celsius,
            origin=row.origin,
            closure_reason=row.closure_reason,
        )


def _next_retry_at(attempts: int) -> datetime:
    """Use bounded exponential backoff plus jitter to avoid retry storms."""
    base_seconds = min(_MAX_RETRY_SECONDS, 5 * (2 ** min(attempts - 1, 6)))
    jitter_seconds = _RETRY_RANDOM.uniform(0, min(5, base_seconds * 0.2))
    return datetime.now(UTC) + timedelta(seconds=base_seconds + jitter_seconds)
