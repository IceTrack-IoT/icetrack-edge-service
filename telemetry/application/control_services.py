"""Local, offline-capable refrigeration evaluation and maintenance use cases."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from synchronization.infrastructure.repositories import (
    EdgeConfiguration,
    EdgeConfigurationRepository,
)
from telemetry.domain.entities import TelemetrySample
from telemetry.infrastructure.control_repository import (
    EdgeControlRepository,
    EdgeRuntimeState,
)
from telemetry.infrastructure.repositories import TelemetryRepository


INVALID_READINGS = "INVALID_READINGS"
FROZEN_VALUE = "FROZEN_VALUE"
READING_INTERVAL = timedelta(seconds=10)


@dataclass(frozen=True)
class DeviceDirectives:
    """Instructions returned to the ESP32 in its next reading response."""

    alarm_active: bool
    buzzer_muted: bool
    signal_test: bool
    maintenance_active: bool
    maintenance_origin: str | None = None
    maintenance_expires_at: datetime | None = None

    def as_response(self) -> dict[str, object]:
        maintenance: dict[str, object] = {"active": self.maintenance_active}
        if self.maintenance_origin:
            maintenance["origin"] = self.maintenance_origin
        if self.maintenance_expires_at:
            maintenance["expiresAt"] = _iso(self.maintenance_expires_at)
        return {
            "alarmActive": self.alarm_active,
            "buzzerMuted": self.buzzer_muted,
            "signalTest": self.signal_test,
            "maintenanceMode": maintenance,
        }


@dataclass(frozen=True)
class RemoteCommandResult:
    """Outcome of one command the apps gave through the cloud, reported back to it."""

    applied: bool
    directives: DeviceDirectives
    detail: str | None = None

    def as_response(self) -> dict[str, object]:
        return {
            "applied": self.applied,
            "detail": self.detail,
            "resulting_state": {
                "alarm_active": self.directives.alarm_active,
                "buzzer_muted": self.directives.buzzer_muted,
                "maintenance_active": self.directives.maintenance_active,
                "maintenance_expires_at": (
                    _iso(self.directives.maintenance_expires_at)
                    if self.directives.maintenance_expires_at
                    else None
                ),
            },
        }


@dataclass(frozen=True)
class ButtonResult:
    """Feedback understood by the firmware after a physical long press."""

    feedback: str
    directives: DeviceDirectives

    def as_response(self) -> dict[str, object]:
        return {"feedback": self.feedback, "maintenanceMode": self.directives.as_response()["maintenanceMode"]}


class EdgeControlService:
    """Evaluate readings and maintain local hardware state without WAN access.

    Every reading goes through three local evaluations, all persisted so they survive
    restarts and WAN outages:

    - Probe health: consecutive invalid readings or a value frozen while the rest of the
      reading changes open a sensor fault; valid readings close it.
    - Door: a light level above the configured threshold for the debounce time opens a
      door episode; its presence context, its duration and an over-limit notice are
      queued for the cloud.
    - Thermal excursion: calibrated temperature against the configured range, with the
      sustained time, the hysteresis margin, maintenance windows and their safety limit.

    Between readings, ``detect_link_lost`` reports a board that stopped delivering readings, and
    ``apply_remote_command`` applies the commands the apps give through the cloud.
    """

    BUTTON_WINDOW = timedelta(minutes=30)
    APP_WINDOW = timedelta(hours=2)
    MAX_BUTTON_ACTIVATIONS_PER_DAY = 3
    SAFETY_LIMIT_CELSIUS = 5.0
    SENSOR_FAULT_READINGS = 3
    SENSOR_RECOVERY_READINGS = 3
    FROZEN_READINGS = 180

    def __init__(
        self,
        control_repository: EdgeControlRepository,
        configuration_repository: EdgeConfigurationRepository,
        telemetry_repository: TelemetryRepository | None = None,
    ):
        self._control_repository = control_repository
        self._configuration_repository = configuration_repository
        self._telemetry_repository = telemetry_repository

    def evaluate_reading(self, sample: TelemetrySample) -> DeviceDirectives:
        """Persist the local transitions caused by one already-stored reading."""
        now = sample.recorded_at.value
        device_uid = sample.submitting_device.device_uid
        state = self._expire_maintenance_if_needed(self._control_repository.get_state(device_uid), now)
        # The reading itself tells the cloud the board is back, so a restored link needs no event
        state = replace(state, last_reading_at=now, link_lost=False)
        configuration = self._configuration_repository.get(device_uid)

        if configuration is not None and state.config_version != configuration.config_version:
            state = replace(
                state,
                config_version=configuration.config_version,
                outside_started_at=None,
                recovery_started_at=None,
            )

        state = self._evaluate_probe(state, sample, now)
        calibrated_temperature = None
        under_maintenance = state.maintenance_active
        if configuration is not None:
            state = self._evaluate_door(state, sample, now, configuration)
            calibrated_temperature = round(
                sample.temperature + configuration.calibration_offset_celsius, 2
            )
            # Invalid probe readings carry stale values and never drive the thresholds
            if sample.sensor_valid:
                band_changed = state.evaluated_min_celsius is not None and (
                    state.evaluated_min_celsius != configuration.min_celsius
                    or state.evaluated_max_celsius != configuration.max_celsius
                )
                state = self._evaluate_thresholds(
                    state, calibrated_temperature, now, configuration, band_changed
                )
                state = replace(
                    state,
                    evaluated_min_celsius=configuration.min_celsius,
                    evaluated_max_celsius=configuration.max_celsius,
                )

        if self._telemetry_repository is not None and sample.id is not None:
            self._telemetry_repository.annotate_evaluation(
                sample.id,
                calibrated_temperature,
                under_maintenance,
                configuration.config_version if configuration is not None else None,
            )
        return self._save_and_direct(state)

    def toggle_button_maintenance(self, device_uid: str, now: datetime | None = None) -> ButtonResult:
        """Open or close the shared BUTTON maintenance window after a physical long press."""
        occurred_at = now or datetime.now(UTC)
        state = self._expire_maintenance_if_needed(
            self._control_repository.get_state(device_uid), occurred_at
        )
        if state.maintenance_active:
            state = self._close_maintenance(state, occurred_at, "MANUAL_BUTTON")
            self._control_repository.save_state(state)
            return ButtonResult("DEACTIVATED", self._directives_for(state))
        if self._control_repository.button_activations_last_day(device_uid, occurred_at) >= self.MAX_BUTTON_ACTIVATIONS_PER_DAY:
            self._control_repository.enqueue_event(
                device_uid, "MAINTENANCE_BUTTON_LIMIT_REACHED", occurred_at, origin="BUTTON"
            )
            self._control_repository.save_state(state)
            return ButtonResult("REJECTED_DAILY_LIMIT", self._directives_for(state))
        state = replace(
            state,
            maintenance_active=True,
            maintenance_origin="BUTTON",
            maintenance_expires_at=occurred_at + self.BUTTON_WINDOW,
            maintenance_baseline_distance=self._current_distance(state),
        )
        self._control_repository.register_button_activation(device_uid, occurred_at)
        self._control_repository.enqueue_event(
            device_uid, "MAINTENANCE_WINDOW_STARTED", occurred_at, origin="BUTTON"
        )
        self._control_repository.save_state(state)
        return ButtonResult("ACTIVATED", self._directives_for(state))

    def process_button_event(
        self, device_uid: str, event_uid: str, now: datetime | None = None
    ) -> tuple[dict[str, object], bool]:
        """Apply one physical press only once and replay its original response."""
        request = {"pressType": "LONG"}
        receipt = self._control_repository.get_action_receipt(event_uid)
        if receipt is not None:
            if (
                receipt.device_uid != device_uid
                or receipt.action_type != "BUTTON_MAINTENANCE"
                or receipt.request != request
            ):
                raise ValueError("eventUid has already been used for another action")
            return receipt.response, True

        with self._control_repository.database.atomic():
            receipt = self._control_repository.get_action_receipt(event_uid)
            if receipt is not None:
                if receipt.device_uid != device_uid or receipt.action_type != "BUTTON_MAINTENANCE":
                    raise ValueError("eventUid has already been used for another action")
                return receipt.response, True
            response = self.toggle_button_maintenance(device_uid, now).as_response()
            self._control_repository.save_action_receipt(
                event_uid, device_uid, "BUTTON_MAINTENANCE", request, response
            )
            return response, False

    def set_app_maintenance(
        self, device_uid: str, active: bool, now: datetime | None = None
    ) -> DeviceDirectives:
        """Open or close the technician-controlled maintenance window locally."""
        occurred_at = now or datetime.now(UTC)
        state = self._expire_maintenance_if_needed(
            self._control_repository.get_state(device_uid), occurred_at
        )
        if active:
            if not state.maintenance_active or state.maintenance_origin != "APP":
                self._control_repository.enqueue_event(
                    device_uid, "MAINTENANCE_WINDOW_STARTED", occurred_at, origin="APP"
                )
            state = replace(
                state,
                maintenance_active=True,
                maintenance_origin="APP",
                maintenance_expires_at=occurred_at + self.APP_WINDOW,
            )
        elif state.maintenance_active:
            state = self._close_maintenance(state, occurred_at, "MANUAL_APP")
        self._control_repository.save_state(state)
        return self._directives_for(state)

    def apply_remote_command(
        self,
        device_uid: str,
        command_uid: str,
        command_type: str,
        active: bool | None,
        now: datetime | None = None,
    ) -> tuple[RemoteCommandResult, bool]:
        """Apply one command the apps gave through the cloud, only once by its uid.

        The cloud hands a command out again until it is answered, so a retry after a lost answer
        replays the stored outcome instead of applying the command twice. Returns the outcome and
        whether it was a replay.
        """
        request = {"type": command_type, "active": active}
        receipt = self._control_repository.get_action_receipt(command_uid)
        if receipt is not None:
            if receipt.device_uid != device_uid or receipt.action_type != "REMOTE_COMMAND":
                raise ValueError("commandUid has already been used for another action")
            return _remote_result_from_response(receipt.response), True
        with self._control_repository.database.atomic():
            result = self._apply_remote_command(device_uid, command_type, active, now)
            self._control_repository.save_action_receipt(
                command_uid, device_uid, "REMOTE_COMMAND", request, result.as_response()
            )
        return result, False

    def _apply_remote_command(
        self, device_uid: str, command_type: str, active: bool | None, now: datetime | None
    ) -> RemoteCommandResult:
        if command_type == "MAINTENANCE":
            if active is None:
                return self._rejected(device_uid, "MAINTENANCE needs active")
            return RemoteCommandResult(True, self.set_app_maintenance(device_uid, active, now))
        if command_type == "BUZZER_MUTE":
            if active is None:
                return self._rejected(device_uid, "BUZZER_MUTE needs active")
            state = self._control_repository.get_state(device_uid)
            if active and not state.excursion_active:
                return self._rejected(
                    device_uid, "No excursion is open, so there is no buzzer to silence"
                )
            return RemoteCommandResult(True, self.set_buzzer_muted(device_uid, active))
        if command_type == "SIGNAL_TEST":
            return RemoteCommandResult(True, self.request_signal_test(device_uid))
        return self._rejected(device_uid, f"Unknown command type {command_type}")

    def _rejected(self, device_uid: str, detail: str) -> RemoteCommandResult:
        return RemoteCommandResult(
            False, self._directives_for(self._control_repository.get_state(device_uid)), detail
        )

    def detect_link_lost(
        self, device_uid: str, now: datetime | None = None
    ) -> bool:
        """Report once that the board stopped delivering readings.

        The board reads every 10 s; after ``missed_sync_windows_for_offline`` readings in a row
        did not arrive, a ``DEVICE_LINK_LOST`` event dated at the last reading is queued for the
        cloud, which marks the unit offline at once. The next reading clears the flag.
        """
        checked_at = now or datetime.now(UTC)
        state = self._control_repository.get_state(device_uid)
        if state.link_lost or state.last_reading_at is None:
            return False
        configuration = self._configuration_repository.get(device_uid)
        missed = configuration.missed_sync_windows_for_offline if configuration is not None else 3
        last_reading_at = _aware(state.last_reading_at)
        if checked_at - last_reading_at < READING_INTERVAL * max(missed, 1):
            return False
        self._control_repository.enqueue_event(device_uid, "DEVICE_LINK_LOST", last_reading_at)
        self._control_repository.save_state(replace(state, link_lost=True))
        return True

    def set_buzzer_muted(self, device_uid: str, muted: bool) -> DeviceDirectives:
        """Persist a technician mute instruction for the next ESP32 reading response."""
        state = self._control_repository.get_state(device_uid)
        state = replace(state, buzzer_muted=muted if state.excursion_active else False)
        self._control_repository.save_state(state)
        return self._directives_for(state)

    def request_signal_test(self, device_uid: str) -> DeviceDirectives:
        """Queue a one-reading signal-test instruction for the ESP32."""
        state = replace(
            self._control_repository.get_state(device_uid), signal_test_pending=True
        )
        self._control_repository.save_state(state)
        return self._directives_for(state)

    def _save_and_direct(self, state: EdgeRuntimeState) -> DeviceDirectives:
        directives = self._directives_for(state)
        if state.signal_test_pending:
            state = replace(state, signal_test_pending=False)
        self._control_repository.save_state(state)
        return directives

    def _evaluate_probe(self, state: EdgeRuntimeState, sample: TelemetrySample, now: datetime) -> EdgeRuntimeState:
        """Track invalid and frozen probe readings and open or close the sensor fault."""
        presence = _presence_value(sample)
        if not sample.sensor_valid:
            invalid_streak = state.invalid_reading_streak + 1
            state = replace(
                state,
                invalid_reading_streak=invalid_streak,
                valid_reading_streak=0,
                frozen_reading_streak=0,
                frozen_context_changed=False,
                last_light_level=sample.light_level,
                last_presence=presence,
            )
            if invalid_streak >= self.SENSOR_FAULT_READINGS and not state.sensor_fault_active:
                state = self._open_sensor_fault(state, INVALID_READINGS, now)
            return state

        same_value = (
            state.last_valid_temperature == sample.temperature
            and state.last_valid_humidity == sample.humidity
        )
        context_changed = (
            sample.light_level != state.last_light_level or presence != state.last_presence
        )
        frozen_streak = state.frozen_reading_streak + 1 if same_value else 0
        frozen_context_changed = (state.frozen_context_changed or context_changed) if same_value else False
        value_changed = state.sensor_fault_value_changed or not same_value
        valid_streak = state.valid_reading_streak + 1
        if state.sensor_fault_active and state.sensor_fault_reason == FROZEN_VALUE and not value_changed:
            valid_streak = 0  # A frozen probe only recovers once its value moves again

        state = replace(
            state,
            invalid_reading_streak=0,
            valid_reading_streak=valid_streak,
            frozen_reading_streak=frozen_streak,
            frozen_context_changed=frozen_context_changed,
            sensor_fault_value_changed=value_changed,
            last_valid_temperature=sample.temperature,
            last_valid_humidity=sample.humidity,
            last_light_level=sample.light_level,
            last_presence=presence,
        )

        if not state.sensor_fault_active:
            if frozen_streak >= self.FROZEN_READINGS and frozen_context_changed:
                state = self._open_sensor_fault(state, FROZEN_VALUE, now)
        elif valid_streak >= self.SENSOR_RECOVERY_READINGS:
            self._control_repository.enqueue_event(
                state.device_uid, "SENSOR_FAULT_CLEARED", now, reason=state.sensor_fault_reason
            )
            state = replace(
                state,
                sensor_fault_active=False,
                sensor_fault_reason=None,
                sensor_fault_value_changed=False,
                frozen_reading_streak=0,
                frozen_context_changed=False,
            )
        return state

    def _open_sensor_fault(self, state: EdgeRuntimeState, reason: str, now: datetime) -> EdgeRuntimeState:
        self._control_repository.enqueue_event(
            state.device_uid, "SENSOR_FAULT_DETECTED", now, reason=reason
        )
        return replace(
            state,
            sensor_fault_active=True,
            sensor_fault_reason=reason,
            sensor_fault_value_changed=False,
            valid_reading_streak=0,
        )

    def _evaluate_door(
        self,
        state: EdgeRuntimeState,
        sample: TelemetrySample,
        now: datetime,
        configuration: EdgeConfiguration,
    ) -> EdgeRuntimeState:
        """Detect door openings from the light level and queue their cloud events."""
        if sample.light_level is None:
            return state  # Door state is unavailable without the light sensor
        presence = _presence_value(sample)

        if sample.light_level < configuration.door_open_light_threshold_percent:
            if not state.door_open:
                return replace(state, light_above_since=None)
            duration = int((now - state.door_opened_at).total_seconds())
            self._control_repository.enqueue_event(
                state.device_uid,
                "DOOR_CLOSED",
                now,
                duration_seconds=duration,
                presence_detected=state.door_presence_detected,
                during_maintenance=state.maintenance_active,
            )
            return replace(
                state,
                light_above_since=None,
                door_open=False,
                door_opened_at=None,
                door_presence_detected=None,
                door_alert_raised=False,
            )

        above_since = state.light_above_since or now
        state = replace(state, light_above_since=above_since)
        if not state.door_open:
            if now - above_since < timedelta(seconds=configuration.light_debounce_seconds):
                return state
            state = replace(
                state, door_open=True, door_opened_at=above_since, door_presence_detected=presence
            )
            self._control_repository.enqueue_event(
                state.device_uid,
                "DOOR_OPENED",
                above_since,
                presence_detected=presence,
                during_maintenance=state.maintenance_active,
            )
        else:
            state = replace(
                state,
                door_presence_detected=_merge_presence(state.door_presence_detected, presence),
            )

        if (
            not state.door_alert_raised
            and now - state.door_opened_at >= timedelta(minutes=configuration.door_open_alert_minutes)
        ):
            self._control_repository.enqueue_event(
                state.device_uid,
                "DOOR_OPEN_LIMIT_EXCEEDED",
                now,
                duration_seconds=int((now - state.door_opened_at).total_seconds()),
                presence_detected=state.door_presence_detected,
                during_maintenance=state.maintenance_active,
            )
            state = replace(state, door_alert_raised=True)
        return state

    def _evaluate_thresholds(
        self,
        state: EdgeRuntimeState,
        temperature: float,
        now: datetime,
        configuration: EdgeConfiguration,
        band_changed: bool = False,
    ) -> EdgeRuntimeState:
        """Open or close the local excursion with the calibrated temperature.

        When the owner changes the band while an excursion is open and the temperature is
        already inside the new band, the excursion closes with this reading: it was opened
        against a band that no longer applies, so waiting for a sustained recovery inside the
        hysteresis margin would keep the alarm sounding for a condition that does not exist.
        A new excursion still needs the usual sustained time outside the new band.
        """
        if state.maintenance_active:
            distance = _distance_from_range(
                temperature, configuration.min_celsius, configuration.max_celsius
            )
            baseline = state.maintenance_baseline_distance or 0.0
            if (
                state.maintenance_origin == "BUTTON"
                and distance - baseline >= self.SAFETY_LIMIT_CELSIUS
            ):
                state = self._close_maintenance(state, now, "SAFETY_LIMIT")
                return self._open_excursion(state, temperature, now)
            return state

        outside = temperature < configuration.min_celsius or temperature > configuration.max_celsius
        sustained_for = timedelta(minutes=configuration.sustained_excursion_minutes)
        if not state.excursion_active:
            if outside and band_changed:
                # The owner moved the band under a temperature that was already steady here; the
                # sustained time guards against spikes, not against a band that changed.
                return self._open_excursion(state, temperature, now)
            if outside:
                state = replace(state, outside_started_at=state.outside_started_at or now)
                if now - state.outside_started_at >= sustained_for:
                    state = self._open_excursion(state, temperature, now)
            else:
                state = replace(state, outside_started_at=None)
            return state
        if band_changed and not outside:
            return self._normalize_excursion(state, now, state.peak_temperature or temperature)
        return self._update_open_excursion(state, temperature, now, configuration, sustained_for)

    def _update_open_excursion(self, state, temperature, now, configuration, sustained_for):
        peak = state.peak_temperature
        if peak is None or _distance_from_range(temperature, configuration.min_celsius, configuration.max_celsius) > _distance_from_range(peak, configuration.min_celsius, configuration.max_celsius):
            peak = temperature
        normalized = (
            temperature >= configuration.min_celsius + configuration.hysteresis_margin_celsius
            and temperature <= configuration.max_celsius - configuration.hysteresis_margin_celsius
        )
        if normalized:
            recovery_started = state.recovery_started_at or now
            if now - recovery_started >= sustained_for:
                return self._normalize_excursion(state, now, peak)
            return replace(state, peak_temperature=peak, recovery_started_at=recovery_started)
        return replace(state, peak_temperature=peak, recovery_started_at=None)

    def _normalize_excursion(self, state, now, peak) -> EdgeRuntimeState:
        self._control_repository.enqueue_event(
            state.device_uid,
            "THERMAL_EXCURSION_NORMALIZED",
            now,
            peak_temperature_celsius=peak,
        )
        return replace(
            state,
            excursion_active=False,
            excursion_started_at=None,
            peak_temperature=None,
            outside_started_at=None,
            recovery_started_at=None,
            buzzer_muted=False,
        )

    def _open_excursion(self, state, temperature, now) -> EdgeRuntimeState:
        if not state.excursion_active:
            self._control_repository.enqueue_event(
                state.device_uid,
                "THERMAL_EXCURSION_DETECTED",
                now,
                temperature_celsius=temperature,
            )
        return replace(
            state,
            excursion_active=True,
            excursion_started_at=state.excursion_started_at or now,
            peak_temperature=temperature,
            outside_started_at=None,
            recovery_started_at=None,
        )

    def _expire_maintenance_if_needed(self, state: EdgeRuntimeState, now: datetime) -> EdgeRuntimeState:
        expires_at = state.maintenance_expires_at
        if state.maintenance_active and expires_at is not None and now >= expires_at:
            return self._close_maintenance(state, now, "EXPIRED")
        return state

    def _close_maintenance(self, state: EdgeRuntimeState, now: datetime, reason: str) -> EdgeRuntimeState:
        self._control_repository.enqueue_event(
            state.device_uid,
            "MAINTENANCE_WINDOW_ENDED",
            now,
            closure_reason=reason,
        )
        return replace(
            state,
            maintenance_active=False,
            maintenance_origin=None,
            maintenance_expires_at=None,
            maintenance_baseline_distance=None,
        )

    def _current_distance(self, state: EdgeRuntimeState) -> float | None:
        """Distance of the last valid temperature from the band, when both are known."""
        configuration = self._configuration_repository.get(state.device_uid)
        if configuration is None or state.last_valid_temperature is None:
            return None
        calibrated = state.last_valid_temperature + configuration.calibration_offset_celsius
        return _distance_from_range(calibrated, configuration.min_celsius, configuration.max_celsius)

    @staticmethod
    def _directives_for(state: EdgeRuntimeState) -> DeviceDirectives:
        directives = DeviceDirectives(
            alarm_active=state.excursion_active,
            buzzer_muted=state.buzzer_muted,
            signal_test=state.signal_test_pending,
            maintenance_active=state.maintenance_active,
            maintenance_origin=state.maintenance_origin,
            maintenance_expires_at=state.maintenance_expires_at,
        )
        return directives


def _presence_value(sample: TelemetrySample) -> bool | None:
    """Return the presence flag, or None when the PIR state is unavailable."""
    return sample.presence if sample.presence_available else None


def _merge_presence(previous: bool | None, current: bool | None) -> bool | None:
    """Combine presence over a door episode without treating missing data as absence."""
    if previous is True or current is True:
        return True
    if previous is None or current is None:
        return None
    return False


def _remote_result_from_response(response: dict[str, object]) -> RemoteCommandResult:
    state = response["resulting_state"]
    expires_at = state.get("maintenance_expires_at")
    return RemoteCommandResult(
        applied=bool(response["applied"]),
        detail=response.get("detail"),
        directives=DeviceDirectives(
            alarm_active=bool(state["alarm_active"]),
            buzzer_muted=bool(state["buzzer_muted"]),
            signal_test=False,
            maintenance_active=bool(state["maintenance_active"]),
            maintenance_expires_at=(
                datetime.fromisoformat(expires_at.replace("Z", "+00:00")) if expires_at else None
            ),
        ),
    )


def _aware(value: datetime) -> datetime:
    """SQLite returns naive datetimes; the Edge stores UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _distance_from_range(value: float, minimum: float, maximum: float) -> float:
    return max(minimum - value, value - maximum, 0.0)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
