"""Peewee outbox repository for durable telemetry synchronization batches."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from random import SystemRandom
from uuid import uuid4

from synchronization.infrastructure.models import (
    EdgeConfigurationModel,
    TelemetrySyncBatchModel,
)
from telemetry.infrastructure.models import TelemetrySampleModel


PENDING = "PENDING"
FAILED = "FAILED"
SYNCHRONIZED = "SYNCHRONIZED"
_RETRY_RANDOM = SystemRandom()
_MAX_RETRY_SECONDS = 300


@dataclass(frozen=True)
class TelemetrySyncBatch:
    """Cloud-ready aggregation of one or more local telemetry samples."""

    batch_uid: str
    device_uid: str
    sample_ids: tuple[int, ...]
    min_temperature: float
    max_temperature: float
    avg_temperature: float
    avg_humidity: float
    sample_count: int
    recorded_at: datetime
    raw_min_temperature: float
    raw_max_temperature: float
    raw_avg_temperature: float
    light_level_max: float | None
    presence_detected: bool | None
    applied_config_version: int
    status: str
    sync_attempts: int


class SynchronizationRepository:
    """Build, retrieve and update the durable local synchronization outbox."""

    def migrate_schema(self) -> None:
        """Upgrade the outbox tables without deleting unsynchronized telemetry."""
        database = TelemetrySampleModel._meta.database
        columns = {
            column.name for column in database.get_columns("telemetry_samples")
        }
        if "sync_batch_uid" not in columns:
            database.execute_sql(
                'ALTER TABLE "telemetry_samples" ADD COLUMN "sync_batch_uid" VARCHAR(64) NULL'
            )
            database.execute_sql(
                'CREATE INDEX IF NOT EXISTS "telemetry_samples_sync_batch_uid" '
                'ON "telemetry_samples" ("sync_batch_uid")'
            )

        batch_columns = {
            column.name for column in database.get_columns("telemetry_sync_batches")
        }
        batch_additions = {
            "raw_min_temperature": "REAL NULL",
            "raw_max_temperature": "REAL NULL",
            "raw_avg_temperature": "REAL NULL",
            "light_level_max": "REAL NULL",
            "presence_detected": "BOOLEAN NULL",
            "applied_config_version": "INTEGER NULL",
            "next_attempt_at": "DATETIME NULL",
        }
        with database.atomic():
            for column, definition in batch_additions.items():
                if column not in batch_columns:
                    database.execute_sql(
                        f'ALTER TABLE "telemetry_sync_batches" ADD COLUMN "{column}" {definition}'
                    )

        configuration_columns = {
            column.name for column in database.get_columns("edge_configurations")
        }
        configuration_additions = {
            "door_open_light_threshold_percent": "INTEGER NOT NULL DEFAULT 30",
            "door_open_alert_minutes": "INTEGER NOT NULL DEFAULT 3",
            "light_debounce_seconds": "INTEGER NOT NULL DEFAULT 5",
            "calibration_offset_celsius": "REAL NOT NULL DEFAULT 0",
        }
        with database.atomic():
            for column, definition in configuration_additions.items():
                if column not in configuration_columns:
                    database.execute_sql(
                        f'ALTER TABLE "edge_configurations" ADD COLUMN "{column}" {definition}'
                    )

    def next_deliverable_batch(
        self, batch_size: int, applied_config_version: int
    ) -> TelemetrySyncBatch | None:
        """Return an existing retry first, or create one from unbatched samples."""
        now = datetime.now(UTC)
        row = (
            TelemetrySyncBatchModel.select()
            .where(
                (TelemetrySyncBatchModel.status == PENDING)
                | (
                    (TelemetrySyncBatchModel.status == FAILED)
                    & (
                        TelemetrySyncBatchModel.next_attempt_at.is_null(True)
                        | (TelemetrySyncBatchModel.next_attempt_at <= now)
                    )
                )
            )
            .order_by(TelemetrySyncBatchModel.created_at)
            .first()
        )
        if row is not None:
            return self._to_batch(row)
        return self._create_next_batch(batch_size, applied_config_version)

    def mark_synchronized(self, batch_uid: str) -> None:
        """Mark a delivered batch as complete without deleting its audit trail."""
        TelemetrySyncBatchModel.update(
            status=SYNCHRONIZED,
            synchronized_at=datetime.now(UTC),
            last_sync_error=None,
            next_attempt_at=None,
        ).where(TelemetrySyncBatchModel.batch_uid == batch_uid).execute()

    def mark_failed(self, batch_uid: str, error: str) -> None:
        """Record a retryable cloud-delivery failure."""
        safe_error = error[:500] if error else "Unknown synchronization error"
        row = TelemetrySyncBatchModel.get_or_none(
            TelemetrySyncBatchModel.batch_uid == batch_uid
        )
        attempts = (row.sync_attempts if row is not None else 0) + 1
        TelemetrySyncBatchModel.update(
            status=FAILED,
            sync_attempts=attempts,
            last_sync_error=safe_error,
            last_attempted_at=datetime.now(UTC),
            next_attempt_at=_next_retry_at(attempts),
        ).where(TelemetrySyncBatchModel.batch_uid == batch_uid).execute()

    def pending_sample_count(self, device_uid: str) -> int:
        """Count the readings of one device that have not reached the cloud yet."""
        unbatched = (
            TelemetrySampleModel.select()
            .where(
                (TelemetrySampleModel.device_uid == device_uid)
                & TelemetrySampleModel.sync_batch_uid.is_null(True)
            )
            .count()
        )
        batched = sum(
            row.sample_count
            for row in TelemetrySyncBatchModel.select(TelemetrySyncBatchModel.sample_count).where(
                (TelemetrySyncBatchModel.device_uid == device_uid)
                & (TelemetrySyncBatchModel.status != SYNCHRONIZED)
            )
        )
        return unbatched + batched

    def status_counts(self) -> dict[str, int]:
        """Return a compact view of local synchronization backlog health."""
        return {
            "unbatched_samples": TelemetrySampleModel.select()
            .where(TelemetrySampleModel.sync_batch_uid.is_null(True))
            .count(),
            "pending_batches": TelemetrySyncBatchModel.select()
            .where(TelemetrySyncBatchModel.status == PENDING)
            .count(),
            "failed_batches": TelemetrySyncBatchModel.select()
            .where(TelemetrySyncBatchModel.status == FAILED)
            .count(),
            "synchronized_batches": TelemetrySyncBatchModel.select()
            .where(TelemetrySyncBatchModel.status == SYNCHRONIZED)
            .count(),
        }

    def _create_next_batch(
        self, batch_size: int, applied_config_version: int
    ) -> TelemetrySyncBatch | None:
        samples = list(
            TelemetrySampleModel.select()
            .where(TelemetrySampleModel.sync_batch_uid.is_null(True))
            .order_by(TelemetrySampleModel.id)
            .limit(batch_size)
        )
        if not samples:
            return None

        device_uid = samples[0].device_uid
        same_device_samples = [
            sample for sample in samples if sample.device_uid == device_uid
        ]
        batch_uid = str(uuid4())
        # Readings flagged invalid by the probe carry stale values; aggregate them only
        # when the whole batch is invalid, so the batch still has a temperature.
        valid_samples = [
            sample for sample in same_device_samples if sample.sensor_valid is not False
        ] or same_device_samples
        raw_temperatures = [_raw_temperature(sample) for sample in valid_samples]
        temperatures = [
            sample.calibrated_temperature
            if sample.calibrated_temperature is not None
            else _raw_temperature(sample)
            for sample in valid_samples
        ]
        humidities = [
            sample.humidity
            if sample.humidity is not None
            else sample.ambient_humidity
            for sample in valid_samples
        ]
        light_levels = [
            sample.light_level
            for sample in same_device_samples
            if sample.light_level is not None
        ]
        presence_values = [
            sample.presence
            for sample in same_device_samples
            if sample.presence_available and sample.presence is not None
        ]
        with TelemetrySyncBatchModel._meta.database.atomic():
            row = TelemetrySyncBatchModel.create(
                batch_uid=batch_uid,
                device_uid=device_uid,
                sample_ids_json=json.dumps([sample.id for sample in same_device_samples]),
                min_temperature=min(temperatures),
                max_temperature=max(temperatures),
                avg_temperature=sum(temperatures) / len(temperatures),
                avg_humidity=sum(humidities) / len(humidities),
                sample_count=len(same_device_samples),
                recorded_at=max(sample.recorded_at for sample in same_device_samples),
                raw_min_temperature=min(raw_temperatures),
                raw_max_temperature=max(raw_temperatures),
                raw_avg_temperature=sum(raw_temperatures) / len(raw_temperatures),
                light_level_max=max(light_levels) if light_levels else None,
                presence_detected=any(presence_values) if presence_values else None,
                applied_config_version=applied_config_version,
                status=PENDING,
                created_at=datetime.now(UTC),
            )
            TelemetrySampleModel.update(sync_batch_uid=batch_uid).where(
                TelemetrySampleModel.id.in_(
                    [sample.id for sample in same_device_samples]
                )
            ).execute()
        return self._to_batch(row)

    @staticmethod
    def _to_batch(row: TelemetrySyncBatchModel) -> TelemetrySyncBatch:
        return TelemetrySyncBatch(
            batch_uid=row.batch_uid,
            device_uid=row.device_uid,
            sample_ids=tuple(json.loads(row.sample_ids_json)),
            min_temperature=row.min_temperature,
            max_temperature=row.max_temperature,
            avg_temperature=row.avg_temperature,
            avg_humidity=row.avg_humidity,
            sample_count=row.sample_count,
            recorded_at=row.recorded_at,
            raw_min_temperature=row.raw_min_temperature if row.raw_min_temperature is not None else row.min_temperature,
            raw_max_temperature=row.raw_max_temperature if row.raw_max_temperature is not None else row.max_temperature,
            raw_avg_temperature=row.raw_avg_temperature if row.raw_avg_temperature is not None else row.avg_temperature,
            light_level_max=row.light_level_max,
            presence_detected=row.presence_detected,
            applied_config_version=row.applied_config_version or 0,
            status=row.status,
            sync_attempts=row.sync_attempts,
        )


def _raw_temperature(sample: TelemetrySampleModel) -> float:
    """Return the probe temperature, falling back to the legacy column."""
    return sample.temperature if sample.temperature is not None else sample.freezer_temperature


def _next_retry_at(attempts: int) -> datetime:
    """Persist bounded exponential backoff with jitter across worker restarts."""
    base_seconds = min(_MAX_RETRY_SECONDS, 5 * (2 ** min(attempts - 1, 6)))
    jitter_seconds = _RETRY_RANDOM.uniform(0, min(5, base_seconds * 0.2))
    return datetime.now(UTC) + timedelta(seconds=base_seconds + jitter_seconds)


@dataclass(frozen=True)
class EdgeConfiguration:
    """Cached cloud configuration that remains usable during WAN outages."""

    device_uid: str
    config_version: int
    min_celsius: float
    max_celsius: float
    sustained_excursion_minutes: int
    hysteresis_margin_celsius: float
    missed_sync_windows_for_offline: int
    grants_json: str
    door_open_light_threshold_percent: int = 30
    door_open_alert_minutes: int = 3
    light_debounce_seconds: int = 5
    calibration_offset_celsius: float = 0.0


class EdgeConfigurationRepository:
    """Persistence adapter for the last successful Device Management configuration poll."""

    def get(self, device_uid: str) -> EdgeConfiguration | None:
        row = EdgeConfigurationModel.get_or_none(
            EdgeConfigurationModel.device_uid == device_uid
        )
        return self._to_configuration(row) if row is not None else None

    def all(self) -> list[EdgeConfiguration]:
        """Return the cached configuration of every device served by this Edge."""
        return [
            self._to_configuration(row)
            for row in EdgeConfigurationModel.select().order_by(EdgeConfigurationModel.device_uid)
        ]

    def save(self, configuration: EdgeConfiguration) -> EdgeConfiguration:
        values = {
            "config_version": configuration.config_version,
            "min_celsius": configuration.min_celsius,
            "max_celsius": configuration.max_celsius,
            "sustained_excursion_minutes": configuration.sustained_excursion_minutes,
            "hysteresis_margin_celsius": configuration.hysteresis_margin_celsius,
            "missed_sync_windows_for_offline": configuration.missed_sync_windows_for_offline,
            "grants_json": configuration.grants_json,
            "door_open_light_threshold_percent": configuration.door_open_light_threshold_percent,
            "door_open_alert_minutes": configuration.door_open_alert_minutes,
            "light_debounce_seconds": configuration.light_debounce_seconds,
            "calibration_offset_celsius": configuration.calibration_offset_celsius,
            "updated_at": datetime.now(UTC),
        }
        EdgeConfigurationModel.insert(device_uid=configuration.device_uid, **values).on_conflict(
            conflict_target=[EdgeConfigurationModel.device_uid],
            update=values,
        ).execute()
        return configuration

    @staticmethod
    def _to_configuration(row: EdgeConfigurationModel) -> EdgeConfiguration:
        return EdgeConfiguration(
            device_uid=row.device_uid,
            config_version=row.config_version,
            min_celsius=row.min_celsius,
            max_celsius=row.max_celsius,
            sustained_excursion_minutes=row.sustained_excursion_minutes,
            hysteresis_margin_celsius=row.hysteresis_margin_celsius,
            missed_sync_windows_for_offline=row.missed_sync_windows_for_offline,
            grants_json=row.grants_json,
            door_open_light_threshold_percent=row.door_open_light_threshold_percent,
            door_open_alert_minutes=row.door_open_alert_minutes,
            light_debounce_seconds=row.light_debounce_seconds,
            calibration_offset_celsius=row.calibration_offset_celsius,
        )
