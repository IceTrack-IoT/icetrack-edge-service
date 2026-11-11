"""Local, offline-capable refrigeration evaluation and maintenance use cases."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from synchronization.infrastructure.repositories import EdgeConfigurationRepository
from telemetry.domain.entities import TelemetrySample
from telemetry.infrastructure.control_repository import (
    EdgeControlRepository,
    EdgeRuntimeState,
)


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
class ButtonResult:
    """Feedback understood by the firmware after a physical long press."""

    feedback: str
    directives: DeviceDirectives

    def as_response(self) -> dict[str, object]:
        return {"feedback": self.feedback, "maintenanceMode": self.directives.as_response()["maintenanceMode"]}


class EdgeControlService:
    """Evaluate thermal excursions and maintain local hardware state without WAN access."""

    BUTTON_WINDOW = timedelta(minutes=30)
    MAX_BUTTON_ACTIVATIONS_PER_DAY = 3

    def __init__(
        self,
        control_repository: EdgeControlRepository,
        configuration_repository: EdgeConfigurationRepository,
    ):
        self._control_repository = control_repository
        self._configuration_repository = configuration_repository

    def evaluate_reading(self, sample: TelemetrySample) -> DeviceDirectives:
        """Persist local alarm transitions caused by one already-stored sensor reading."""
        now = sample.recorded_at.value
        state = self._expire_maintenance_if_needed(
            self._control_repository.get_state(sample.submitting_device.device_uid), now
        )
        configuration = self._configuration_repository.get(sample.submitting_device.device_uid)
        if configuration is None:
            return self._save_and_direct(state)

        if state.config_version != configuration.config_version:
            state = replace(
                state,
                config_version=configuration.config_version,
                outside_started_at=None,
                recovery_started_at=None,
            )

        temperature = sample.temperature
        if state.maintenance_active:
            if (
                state.maintenance_origin == "BUTTON"
                and (temperature <= configuration.min_celsius - 5
                     or temperature >= configuration.max_celsius + 5)
            ):
                state = self._close_maintenance(state, now, "SAFETY_LIMIT")
                state = self._open_excursion(state, temperature, now)
            else:
                return self._save_and_direct(state)

        outside = temperature < configuration.min_celsius or temperature > configuration.max_celsius
        sustained_for = timedelta(minutes=configuration.sustained_excursion_minutes)
        if not state.excursion_active:
            if outside:
                state = replace(state, outside_started_at=state.outside_started_at or now)
                if now - state.outside_started_at >= sustained_for:
                    state = self._open_excursion(state, temperature, now)
            else:
                state = replace(state, outside_started_at=None)
        else:
            state = self._update_open_excursion(state, temperature, now, configuration, sustained_for)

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
            self._control_repository.save_state(state)
            return ButtonResult("REJECTED_DAILY_LIMIT", self._directives_for(state))
        state = replace(
            state,
            maintenance_active=True,
            maintenance_origin="BUTTON",
            maintenance_expires_at=occurred_at + self.BUTTON_WINDOW,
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
                maintenance_expires_at=occurred_at + timedelta(hours=2),
            )
        elif state.maintenance_active:
            state = self._close_maintenance(state, occurred_at, "MANUAL_APP")
        self._control_repository.save_state(state)
        return self._directives_for(state)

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
            return replace(state, peak_temperature=peak, recovery_started_at=recovery_started)
        return replace(state, peak_temperature=peak, recovery_started_at=None)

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
        )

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


def _distance_from_range(value: float, minimum: float, maximum: float) -> float:
    return max(minimum - value, value - maximum, 0.0)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
