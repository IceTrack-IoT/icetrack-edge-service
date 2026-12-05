"""SQLite persistence adapters for local refrigeration evaluation state and events."""

import json
from dataclasses import dataclass, fields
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
    invalid_reading_streak: int = 0
    valid_reading_streak: int = 0
    sensor_fault_active: bool = False
    sensor_fault_reason: str | None = None
    sensor_fault_value_changed: bool = False
    frozen_reading_streak: int = 0
    frozen_context_changed: bool = False
    last_valid_temperature: float | None = None
    last_valid_humidity: float | None = None
    last_light_level: int | None = None
    last_presence: bool | None = None
    light_above_since: datetime | None = None
    door_open: bool = False
    door_opened_at: datetime | None = None
    door_presence_detected: bool | None = None
    door_alert_raised: bool = False
    # Band the last valid reading was evaluated against, to tell a threshold change apart
    # from any other configuration change (grants, calibration, alert policy).
    evaluated_min_celsius: float | None = None
    evaluated_max_celsius: float | None = None
    # When the board last delivered a reading, and whether its silence was already reported.
    last_reading_at: datetime | None = None
    link_lost: bool = False
    # Distance from the band when a BUTTON window opened; the safety limit is measured from it.
    maintenance_baseline_distance: float | None = None


_STATE_FIELDS = tuple(field.name for field in fields(EdgeRuntimeState) if field.name != "device_uid")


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
    reason: str | None = None
    duration_seconds: int | None = None
    presence_detected: bool | None = None
    during_maintenance: bool | None = None


_EVENT_DETAIL_FIELDS = (
    "temperature_celsius",
    "peak_temperature_celsius",
    "origin",
    "closure_reason",
    "reason",
    "duration_seconds",
    "presence_detected",
    "during_maintenance",
)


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
        """Add the columns introduced after the first installations without losing data."""
        database = EdgeEventOutboxModel._meta.database
        outbox_additions = {
            "next_attempt_at": "DATETIME NULL",
            "reason": "VARCHAR(32) NULL",
            "duration_seconds": "INTEGER NULL",
            "presence_detected": "BOOLEAN NULL",
            "during_maintenance": "BOOLEAN NULL",
        }
        state_additions = {
            "invalid_reading_streak": "INTEGER NOT NULL DEFAULT 0",
            "valid_reading_streak": "INTEGER NOT NULL DEFAULT 0",
            "sensor_fault_active": "BOOLEAN NOT NULL DEFAULT 0",
            "sensor_fault_reason": "VARCHAR(24) NULL",
            "sensor_fault_value_changed": "BOOLEAN NOT NULL DEFAULT 0",
            "frozen_reading_streak": "INTEGER NOT NULL DEFAULT 0",
            "frozen_context_changed": "BOOLEAN NOT NULL DEFAULT 0",
            "last_valid_temperature": "REAL NULL",
            "last_valid_humidity": "REAL NULL",
            "last_light_level": "INTEGER NULL",
            "last_presence": "BOOLEAN NULL",
            "light_above_since": "DATETIME NULL",
            "door_open": "BOOLEAN NOT NULL DEFAULT 0",
            "door_opened_at": "DATETIME NULL",
            "door_presence_detected": "BOOLEAN NULL",
            "door_alert_raised": "BOOLEAN NOT NULL DEFAULT 0",
            "evaluated_min_celsius": "REAL NULL",
            "evaluated_max_celsius": "REAL NULL",
            "last_reading_at": "DATETIME NULL",
            "link_lost": "BOOLEAN NOT NULL DEFAULT 0",
            "maintenance_baseline_distance": "REAL NULL",
        }
        with database.atomic():
            for table, additions in (
                ("edge_event_outbox", outbox_additions),
                ("edge_runtime_states", state_additions),
            ):
                columns = {column.name for column in database.get_columns(table)}
                for column, definition in additions.items():
                    if column not in columns:
                        database.execute_sql(
                            f'ALTER TABLE "{table}" ADD COLUMN "{column}" {definition}'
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
        values = {name: getattr(state, name) for name in _STATE_FIELDS}
        values["updated_at"] = datetime.now(UTC)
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
        **details: object,
    ) -> EdgeEvent:
        """Store one cloud event; details are the optional EdgeEvent fields."""
        unknown = set(details) - set(_EVENT_DETAIL_FIELDS)
        if unknown:
            raise ValueError(f"Unknown event detail fields: {sorted(unknown)}")
        event = EdgeEvent(
            event_uid=str(uuid4()),
            device_uid=device_uid,
            event_type=event_type,
            occurred_at=occurred_at,
            **details,
        )
        EdgeEventOutboxModel.create(
            event_uid=event.event_uid,
            device_uid=event.device_uid,
            event_type=event.event_type,
            occurred_at=event.occurred_at,
            status=PENDING,
            created_at=datetime.now(UTC),
            **{name: getattr(event, name) for name in _EVENT_DETAIL_FIELDS},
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

    def pending_event_count(self, device_uid: str) -> int:
        """Count the events of one device that have not reached the cloud yet."""
        return (
            EdgeEventOutboxModel.select()
            .where(
                (EdgeEventOutboxModel.device_uid == device_uid)
                & (EdgeEventOutboxModel.status != SYNCHRONIZED)
            )
            .count()
        )

    def events_of_type(self, device_uid: str, event_type: str) -> list[EdgeEvent]:
        """Return the stored events of one type, oldest first."""
        return [
            self._to_event(row)
            for row in EdgeEventOutboxModel.select()
            .where(
                (EdgeEventOutboxModel.device_uid == device_uid)
                & (EdgeEventOutboxModel.event_type == event_type)
            )
            .order_by(EdgeEventOutboxModel.created_at)
        ]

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
            **{name: getattr(row, name) for name in _STATE_FIELDS},
        )

    @staticmethod
    def _to_event(row: EdgeEventOutboxModel) -> EdgeEvent:
        return EdgeEvent(
            event_uid=row.event_uid,
            device_uid=row.device_uid,
            event_type=row.event_type,
            occurred_at=row.occurred_at,
            **{name: getattr(row, name) for name in _EVENT_DETAIL_FIELDS},
        )


def _next_retry_at(attempts: int) -> datetime:
    """Use bounded exponential backoff plus jitter to avoid retry storms."""
    base_seconds = min(_MAX_RETRY_SECONDS, 5 * (2 ** min(attempts - 1, 6)))
    jitter_seconds = _RETRY_RANDOM.uniform(0, min(5, base_seconds * 0.2))
    return datetime.now(UTC) + timedelta(seconds=base_seconds + jitter_seconds)
