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
        temperatures = [
            sample.temperature
            if sample.temperature is not None
            else sample.freezer_temperature
            for sample in same_device_samples
        ]
        humidities = [
            sample.humidity
            if sample.humidity is not None
            else sample.ambient_humidity
            for sample in same_device_samples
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
                raw_min_temperature=min(temperatures),
                raw_max_temperature=max(temperatures),
                raw_avg_temperature=sum(temperatures) / len(temperatures),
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


class EdgeConfigurationRepository:
    """Persistence adapter for the last successful Device Management configuration poll."""

    def get(self, device_uid: str) -> EdgeConfiguration | None:
        row = EdgeConfigurationModel.get_or_none(
            EdgeConfigurationModel.device_uid == device_uid
        )
        return self._to_configuration(row) if row is not None else None

    def save(self, configuration: EdgeConfiguration) -> EdgeConfiguration:
        EdgeConfigurationModel.insert(
            device_uid=configuration.device_uid,
            config_version=configuration.config_version,
            min_celsius=configuration.min_celsius,
            max_celsius=configuration.max_celsius,
            sustained_excursion_minutes=configuration.sustained_excursion_minutes,
            hysteresis_margin_celsius=configuration.hysteresis_margin_celsius,
            missed_sync_windows_for_offline=configuration.missed_sync_windows_for_offline,
            grants_json=configuration.grants_json,
            updated_at=datetime.now(UTC),
        ).on_conflict(
            conflict_target=[EdgeConfigurationModel.device_uid],
            update={
                EdgeConfigurationModel.config_version: configuration.config_version,
                EdgeConfigurationModel.min_celsius: configuration.min_celsius,
                EdgeConfigurationModel.max_celsius: configuration.max_celsius,
                EdgeConfigurationModel.sustained_excursion_minutes: configuration.sustained_excursion_minutes,
                EdgeConfigurationModel.hysteresis_margin_celsius: configuration.hysteresis_margin_celsius,
                EdgeConfigurationModel.missed_sync_windows_for_offline: configuration.missed_sync_windows_for_offline,
                EdgeConfigurationModel.grants_json: configuration.grants_json,
                EdgeConfigurationModel.updated_at: datetime.now(UTC),
            },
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
        )
