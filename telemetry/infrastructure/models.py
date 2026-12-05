"""Peewee mapping for locally accepted refrigeration telemetry."""

from peewee import (
    AutoField,
    BooleanField,
    CharField,
    CompositeKey,
    DateTimeField,
    DoubleField,
    IntegerField,
    Model,
    TextField,
)

from shared.infrastructure.database import db


class TelemetrySampleModel(Model):
    """SQLite row for one sample awaiting later cloud synchronization."""

    id = AutoField()
    device_uid = CharField(max_length=64)
    event_id = CharField(max_length=128)
    freezer_temperature = DoubleField()
    ambient_temperature = DoubleField()
    ambient_humidity = DoubleField()
    interior_light_lux = DoubleField()
    door_open = BooleanField()
    humidity_critical = BooleanField()
    general_alert = BooleanField()
    recorded_at = DateTimeField()
    received_at = DateTimeField()
    sync_batch_uid = CharField(max_length=64, null=True, index=True)
    firmware_version = CharField(max_length=30, null=True)
    temperature = DoubleField(null=True)
    humidity = DoubleField(null=True)
    light_level = IntegerField(null=True)
    presence = BooleanField(null=True)
    presence_available = BooleanField(null=True)
    sensor_valid = BooleanField(null=True)
    sensor_failures = IntegerField(null=True)
    sequence = IntegerField(null=True)
    uptime_ms = IntegerField(null=True)
    captured_epoch = IntegerField(null=True)
    calibrated_temperature = DoubleField(null=True)
    under_maintenance = BooleanField(null=True)
    applied_config_version = IntegerField(null=True)

    class Meta:
        database = db
        table_name = "telemetry_samples"
        indexes = ((("device_uid", "event_id"), True),)


class EdgeRuntimeStateModel(Model):
    """Durable local evaluation and hardware-directive state for one ESP32."""

    device_uid = CharField(primary_key=True, max_length=64)
    config_version = IntegerField(null=True)
    excursion_active = BooleanField(default=False)
    excursion_started_at = DateTimeField(null=True)
    peak_temperature = DoubleField(null=True)
    outside_started_at = DateTimeField(null=True)
    recovery_started_at = DateTimeField(null=True)
    maintenance_active = BooleanField(default=False)
    maintenance_origin = CharField(max_length=12, null=True)
    maintenance_expires_at = DateTimeField(null=True)
    buzzer_muted = BooleanField(default=False)
    signal_test_pending = BooleanField(default=False)
    invalid_reading_streak = IntegerField(default=0)
    valid_reading_streak = IntegerField(default=0)
    sensor_fault_active = BooleanField(default=False)
    sensor_fault_reason = CharField(max_length=24, null=True)
    sensor_fault_value_changed = BooleanField(default=False)
    frozen_reading_streak = IntegerField(default=0)
    frozen_context_changed = BooleanField(default=False)
    last_valid_temperature = DoubleField(null=True)
    last_valid_humidity = DoubleField(null=True)
    last_light_level = IntegerField(null=True)
    last_presence = BooleanField(null=True)
    light_above_since = DateTimeField(null=True)
    door_open = BooleanField(default=False)
    door_opened_at = DateTimeField(null=True)
    door_presence_detected = BooleanField(null=True)
    door_alert_raised = BooleanField(default=False)
    evaluated_min_celsius = DoubleField(null=True)
    evaluated_max_celsius = DoubleField(null=True)
    last_reading_at = DateTimeField(null=True)
    link_lost = BooleanField(default=False)
    maintenance_baseline_distance = DoubleField(null=True)
    updated_at = DateTimeField()

    class Meta:
        database = db
        table_name = "edge_runtime_states"


class EdgeButtonActivationModel(Model):
    """Button-origin activation audit used to enforce the rolling daily limit."""

    id = AutoField()
    device_uid = CharField(max_length=64, index=True)
    activated_at = DateTimeField(index=True)

    class Meta:
        database = db
        table_name = "edge_button_activations"


class EdgeActionReceiptModel(Model):
    """Idempotency receipt for a physical button event or technician command."""

    action_uid = CharField(primary_key=True, max_length=128)
    device_uid = CharField(max_length=64, index=True)
    action_type = CharField(max_length=48)
    request_json = TextField()
    response_json = TextField()
    created_at = DateTimeField()

    class Meta:
        database = db
        table_name = "edge_action_receipts"


class EdgeEventOutboxModel(Model):
    """Local edge events waiting for idempotent delivery to Monitoring."""

    event_uid = CharField(primary_key=True, max_length=64)
    device_uid = CharField(max_length=64, index=True)
    event_type = CharField(max_length=48)
    occurred_at = DateTimeField()
    temperature_celsius = DoubleField(null=True)
    peak_temperature_celsius = DoubleField(null=True)
    origin = CharField(max_length=12, null=True)
    closure_reason = CharField(max_length=32, null=True)
    reason = CharField(max_length=32, null=True)
    duration_seconds = IntegerField(null=True)
    presence_detected = BooleanField(null=True)
    during_maintenance = BooleanField(null=True)
    status = CharField(max_length=16, index=True)
    sync_attempts = IntegerField(default=0)
    last_sync_error = CharField(max_length=500, null=True)
    created_at = DateTimeField()
    next_attempt_at = DateTimeField(null=True, index=True)
    synchronized_at = DateTimeField(null=True)

    class Meta:
        database = db
        table_name = "edge_event_outbox"
