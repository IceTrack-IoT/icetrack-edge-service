"""Peewee mapping for batches waiting to reach the cloud backend."""

from peewee import (
    BooleanField,
    CharField,
    DateTimeField,
    DoubleField,
    IntegerField,
    Model,
    TextField,
)

from shared.infrastructure.database import db


class TelemetrySyncBatchModel(Model):
    """Durable aggregation batch whose samples are awaiting cloud delivery."""

    batch_uid = CharField(primary_key=True, max_length=64)
    device_uid = CharField(max_length=64, index=True)
    sample_ids_json = TextField()
    min_temperature = DoubleField()
    max_temperature = DoubleField()
    avg_temperature = DoubleField()
    avg_humidity = DoubleField()
    sample_count = IntegerField()
    recorded_at = DateTimeField()
    raw_min_temperature = DoubleField(null=True)
    raw_max_temperature = DoubleField(null=True)
    raw_avg_temperature = DoubleField(null=True)
    light_level_max = DoubleField(null=True)
    presence_detected = BooleanField(null=True)
    applied_config_version = IntegerField(null=True)
    status = CharField(max_length=16, index=True)
    sync_attempts = IntegerField(default=0)
    last_sync_error = TextField(null=True)
    created_at = DateTimeField()
    last_attempted_at = DateTimeField(null=True)
    next_attempt_at = DateTimeField(null=True, index=True)
    synchronized_at = DateTimeField(null=True)

    class Meta:
        database = db
        table_name = "telemetry_sync_batches"


class EdgeConfigurationModel(Model):
    """Last cloud configuration successfully downloaded by this Edge gateway."""

    device_uid = CharField(primary_key=True, max_length=64)
    config_version = IntegerField()
    min_celsius = DoubleField()
    max_celsius = DoubleField()
    sustained_excursion_minutes = IntegerField()
    hysteresis_margin_celsius = DoubleField()
    missed_sync_windows_for_offline = IntegerField()
    grants_json = TextField(default="[]")
    door_open_light_threshold_percent = IntegerField(default=30)
    door_open_alert_minutes = IntegerField(default=3)
    light_debounce_seconds = IntegerField(default=5)
    calibration_offset_celsius = DoubleField(default=0.0)
    updated_at = DateTimeField()

    class Meta:
        database = db
        table_name = "edge_configurations"
