"""Peewee repository implementation for idempotent telemetry persistence."""

import peewee

from telemetry.domain.entities import SubmittingDevice, TelemetrySample
from telemetry.domain.errors import TelemetryEventConflict
from telemetry.domain.repositories import TelemetrySaveResult
from telemetry.domain.value_objects import RecordedAt, TelemetryEventId
from telemetry.infrastructure.models import TelemetrySampleModel


class TelemetryRepository:
    """Store samples locally and enforce device-scoped event idempotency."""

    def migrate_schema(self) -> None:
        """Add firmware-v2 telemetry columns without discarding queued records."""
        database = TelemetrySampleModel._meta.database
        existing_columns = {
            column.name for column in database.get_columns("telemetry_samples")
        }
        additions = {
            "firmware_version": "VARCHAR(30) NULL",
            "temperature": "REAL NULL",
            "humidity": "REAL NULL",
            "light_level": "INTEGER NULL",
            "presence": "BOOLEAN NULL",
            "presence_available": "BOOLEAN NULL",
            "sensor_valid": "BOOLEAN NULL",
            "sensor_failures": "INTEGER NULL",
            "sequence": "INTEGER NULL",
            "uptime_ms": "INTEGER NULL",
            "captured_epoch": "INTEGER NULL",
            "calibrated_temperature": "REAL NULL",
            "under_maintenance": "BOOLEAN NULL",
            "applied_config_version": "INTEGER NULL",
        }
        with database.atomic():
            for column, definition in additions.items():
                if column not in existing_columns:
                    database.execute_sql(
                        f'ALTER TABLE "telemetry_samples" ADD COLUMN "{column}" {definition}'
                    )

    def annotate_evaluation(
        self,
        sample_id: int,
        calibrated_temperature: float | None,
        under_maintenance: bool,
        applied_config_version: int | None,
    ) -> None:
        """Keep the edge evaluation next to the original reading for auditing."""
        TelemetrySampleModel.update(
            calibrated_temperature=calibrated_temperature,
            under_maintenance=under_maintenance,
            applied_config_version=applied_config_version,
        ).where(TelemetrySampleModel.id == sample_id).execute()

    @staticmethod
    def latest_sample_row(device_uid: str) -> TelemetrySampleModel | None:
        """Return the most recent stored reading of a device."""
        return (
            TelemetrySampleModel.select()
            .where(TelemetrySampleModel.device_uid == device_uid)
            .order_by(TelemetrySampleModel.id.desc())
            .first()
        )

    def save_idempotently(self, sample: TelemetrySample) -> TelemetrySaveResult:
        """Insert a sample or resolve a semantically identical retry."""
        existing = self._find_by_event(sample.submitting_device.device_uid, sample.event_id.value)
        if existing is not None:
            if existing.has_same_payload(sample):
                return TelemetrySaveResult(existing, created=False)
            raise TelemetryEventConflict(
                "Telemetry event ID has already been used for different data"
            )

        try:
            with TelemetrySampleModel._meta.database.atomic():
                row = TelemetrySampleModel.create(
                    device_uid=sample.submitting_device.device_uid,
                    event_id=sample.event_id.value,
                    # Legacy columns remain populated until the cloud-outbox migration.
                    freezer_temperature=sample.temperature,
                    ambient_temperature=sample.temperature,
                    ambient_humidity=sample.humidity,
                    interior_light_lux=sample.light_level or 0,
                    door_open=False,
                    humidity_critical=False,
                    general_alert=False,
                    recorded_at=sample.recorded_at.value,
                    received_at=sample.received_at,
                    firmware_version=sample.firmware_version,
                    temperature=sample.temperature,
                    humidity=sample.humidity,
                    light_level=sample.light_level,
                    presence=sample.presence,
                    presence_available=sample.presence_available,
                    sensor_valid=sample.sensor_valid,
                    sensor_failures=sample.sensor_failures,
                    sequence=sample.sequence,
                    uptime_ms=sample.uptime_ms,
                    captured_epoch=sample.captured_epoch,
                )
        except peewee.IntegrityError:
            existing = self._find_by_event(
                sample.submitting_device.device_uid, sample.event_id.value
            )
            if existing is not None and existing.has_same_payload(sample):
                return TelemetrySaveResult(existing, created=False)
            raise TelemetryEventConflict(
                "Telemetry event ID has already been used for different data"
            )
        return TelemetrySaveResult(self._to_entity(row), created=True)

    @staticmethod
    def _find_by_event(device_uid: str, event_id: str) -> TelemetrySample | None:
        row = TelemetrySampleModel.get_or_none(
            (TelemetrySampleModel.device_uid == device_uid)
            & (TelemetrySampleModel.event_id == event_id)
        )
        return TelemetryRepository._to_entity(row) if row is not None else None

    @staticmethod
    def _to_entity(row: TelemetrySampleModel) -> TelemetrySample:
        return TelemetrySample(
            id=row.id,
            submitting_device=SubmittingDevice(row.device_uid),
            event_id=TelemetryEventId(row.event_id),
            firmware_version=row.firmware_version or "legacy",
            temperature=row.temperature if row.temperature is not None else row.freezer_temperature,
            humidity=row.humidity if row.humidity is not None else row.ambient_humidity,
            light_level=row.light_level,
            presence=row.presence,
            presence_available=bool(row.presence_available) if row.presence_available is not None else False,
            sensor_valid=bool(row.sensor_valid) if row.sensor_valid is not None else True,
            sensor_failures=row.sensor_failures or 0,
            sequence=row.sequence or 0,
            uptime_ms=row.uptime_ms or 0,
            captured_epoch=row.captured_epoch or 0,
            recorded_at=RecordedAt(row.recorded_at),
            received_at=row.received_at,
        )
