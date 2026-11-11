"""Telemetry aggregate and local device concept."""

from dataclasses import dataclass
from datetime import UTC, datetime

from telemetry.domain.value_objects import RecordedAt, TelemetryEventId


@dataclass(frozen=True)
class SubmittingDevice:
    """Telemetry's local representation of an authenticated ESP32."""

    device_uid: str

    def __post_init__(self) -> None:
        if not isinstance(self.device_uid, str) or not self.device_uid.strip():
            raise ValueError("Submitting device UID cannot be empty")
        object.__setattr__(self, "device_uid", self.device_uid.strip())


@dataclass(frozen=True)
class TelemetrySample:
    """One authenticated refrigeration measurement accepted by the Edge."""

    id: int | None
    submitting_device: SubmittingDevice
    event_id: TelemetryEventId
    firmware_version: str
    temperature: float
    humidity: float
    light_level: int | None
    presence: bool | None
    presence_available: bool
    sensor_valid: bool
    sensor_failures: int
    sequence: int
    uptime_ms: int
    captured_epoch: int
    recorded_at: RecordedAt
    received_at: datetime

    def __post_init__(self) -> None:
        if self.id is not None and (not isinstance(self.id, int) or self.id <= 0):
            raise ValueError("Telemetry sample ID must be a positive integer")
        if not isinstance(self.submitting_device, SubmittingDevice):
            raise TypeError("Telemetry sample requires an authenticated device")
        if not isinstance(self.event_id, TelemetryEventId):
            raise TypeError("Telemetry sample requires an event ID")
        if not isinstance(self.firmware_version, str) or not self.firmware_version.strip():
            raise ValueError("Firmware version cannot be empty")
        if len(self.firmware_version.strip()) > 30:
            raise ValueError("Firmware version cannot exceed 30 characters")
        _validate_number("Temperature", self.temperature, 0.0, 50.0)
        _validate_number("Humidity", self.humidity, 20.0, 90.0)
        if self.light_level is not None:
            if isinstance(self.light_level, bool) or not isinstance(self.light_level, int):
                raise TypeError("Light level must be an integer")
            if not 0 <= self.light_level <= 100:
                raise ValueError("Light level must be between 0 and 100")
        if self.presence is not None and not isinstance(self.presence, bool):
            raise TypeError("Presence must be boolean when available")
        for label, value in (
            ("Presence-available flag", self.presence_available),
            ("Sensor-valid flag", self.sensor_valid),
        ):
            if not isinstance(value, bool):
                raise TypeError(f"{label} must be boolean")
        for label, value in (
            ("Sensor failures", self.sensor_failures),
            ("Sequence", self.sequence),
            ("Uptime", self.uptime_ms),
            ("Captured epoch", self.captured_epoch),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{label} must be a non-negative integer")
        if not isinstance(self.recorded_at, RecordedAt):
            raise TypeError("Telemetry sample requires a recorded timestamp")
        if not isinstance(self.received_at, datetime):
            raise TypeError("Received time must be a datetime")
        if self.received_at.tzinfo is None or self.received_at.utcoffset() is None:
            raise ValueError("Received time must include a timezone")
        object.__setattr__(self, "received_at", self.received_at.astimezone(UTC))

    @classmethod
    def record(
        cls,
        submitting_device: SubmittingDevice,
        event_id: str,
        firmware_version: str,
        temperature: float,
        humidity: float,
        light_level: int | None,
        presence: bool | None,
        presence_available: bool,
        sensor_valid: bool,
        sensor_failures: int,
        sequence: int,
        uptime_ms: int,
        captured_epoch: int,
        recorded_at: datetime | None,
    ) -> "TelemetrySample":
        """Create a valid local sample, assigning Edge UTC time when absent."""
        observed_at = recorded_at or datetime.now(UTC)
        return cls(
            id=None,
            submitting_device=submitting_device,
            event_id=TelemetryEventId(event_id),
            firmware_version=firmware_version,
            temperature=float(temperature),
            humidity=float(humidity),
            light_level=light_level,
            presence=presence,
            presence_available=presence_available,
            sensor_valid=sensor_valid,
            sensor_failures=sensor_failures,
            sequence=sequence,
            uptime_ms=uptime_ms,
            captured_epoch=captured_epoch,
            recorded_at=RecordedAt(observed_at),
            received_at=datetime.now(UTC),
        )

    def has_same_payload(self, other: "TelemetrySample") -> bool:
        """Return whether a retry carries the exact original measurement."""
        return (
            self.submitting_device == other.submitting_device
            and self.event_id == other.event_id
            and self.firmware_version == other.firmware_version
            and self.temperature == other.temperature
            and self.humidity == other.humidity
            and self.light_level == other.light_level
            and self.presence == other.presence
            and self.presence_available == other.presence_available
            and self.sensor_valid == other.sensor_valid
            and self.sensor_failures == other.sensor_failures
            and self.sequence == other.sequence
            and self.uptime_ms == other.uptime_ms
            and self.captured_epoch == other.captured_epoch
            and self.recorded_at == other.recorded_at
        )


def _validate_number(label: str, value: float, lower: float, upper: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} must be numeric")
    if value != value or value in {float("inf"), float("-inf")}:
        raise ValueError(f"{label} must be finite")
    if not lower <= float(value) <= upper:
        raise ValueError(f"{label} must be between {lower} and {upper}")
