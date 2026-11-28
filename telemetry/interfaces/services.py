"""Flask HTTP adapter for the ESP32 refrigeration-reading contract."""

from datetime import UTC, datetime

from flask import current_app, jsonify, request
from flask_openapi3 import APIBlueprint
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from shared.interfaces.openapi import (
    DEVICE_KEY_SECURITY,
    EDGE_GRANT_SECURITY,
    DeviceStatusResponse,
    ErrorResponse,
    TELEMETRY_TAG,
    TelemetryReadingResponse,
    document_without_runtime_validation,
)
from telemetry.application.errors import DeviceAuthenticationFailed
from telemetry.application.technician_services import (
    CommandConflict,
    EdgeGrantDenied,
    EdgeGrantForbidden,
)
from telemetry.domain.errors import TelemetryEventConflict


telemetry_api = APIBlueprint("telemetry_api", __name__, abp_tags=[TELEMETRY_TAG])


class TelemetryReadingRequest(BaseModel):
    """Payload emitted by the current ESP32 firmware every sampling cycle."""

    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, populate_by_name=True
    )

    device_id: str = Field(..., alias="deviceId", min_length=1, max_length=64)
    firmware_version: str = Field(
        ..., alias="firmwareVersion", min_length=1, max_length=30
    )
    reading_uid: str = Field(..., alias="readingUid", min_length=1, max_length=128)
    temperature: float = Field(..., ge=0, le=50)
    humidity: float = Field(..., ge=20, le=90)
    light_level: int | None = Field(None, alias="lightLevel", ge=0, le=100)
    presence: bool | None = None
    presence_available: bool = Field(True, alias="presenceAvailable")
    sensor_valid: bool = Field(..., alias="sensorValid")
    sensor_failures: int = Field(..., alias="sensorFailures", ge=0)
    sequence: int = Field(..., ge=0)
    uptime_ms: int = Field(..., alias="uptimeMs", ge=0)
    captured_at: int = Field(..., alias="capturedAt", ge=0)


class ButtonEventRequest(BaseModel):
    """Long-press event emitted by the ESP32 maintenance button."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True)

    device_id: str = Field(..., alias="deviceId", min_length=1, max_length=64)
    press_type: str = Field(..., alias="pressType", pattern="^LONG$")
    event_uid: str = Field(..., alias="eventUid", min_length=1, max_length=128)
    timestamp: int = Field(..., ge=0)
    captured_at: int = Field(..., alias="capturedAt", ge=0)
    uptime_ms: int = Field(..., alias="uptimeMs", ge=0)


class MaintenanceCommandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True)

    device_id: str = Field(..., alias="deviceId", min_length=1, max_length=64)
    command_uid: str = Field(..., alias="commandUid", min_length=1, max_length=128)
    active: bool


class BuzzerMuteCommandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True)

    device_id: str = Field(..., alias="deviceId", min_length=1, max_length=64)
    command_uid: str = Field(..., alias="commandUid", min_length=1, max_length=128)
    muted: bool


class SignalTestCommandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True)

    device_id: str = Field(..., alias="deviceId", min_length=1, max_length=64)
    command_uid: str = Field(..., alias="commandUid", min_length=1, max_length=128)


@telemetry_api.post(
    "/edge/api/v1/readings",
    summary="Store an ESP32 refrigeration reading",
    security=DEVICE_KEY_SECURITY,
    responses={
        200: TelemetryReadingResponse,
        201: TelemetryReadingResponse,
        400: ErrorResponse,
        401: ErrorResponse,
        409: ErrorResponse,
        415: ErrorResponse,
    },
)
@document_without_runtime_validation
def create_telemetry_reading(body: TelemetryReadingRequest = None):
    """Authenticate, validate and persist one idempotent ESP32 reading."""
    if not request.is_json:
        return jsonify({"error": "Content-Type must be application/json"}), 415
    request_data = request.get_json(silent=True)
    if request_data is None:
        return jsonify({"error": "Invalid JSON request body"}), 400

    try:
        reading = TelemetryReadingRequest.model_validate(request_data)
    except ValidationError:
        return jsonify({"error": "Invalid reading payload"}), 400

    device_key = request.headers.get("X-Device-Key")
    if not device_key:
        return jsonify({"error": "Missing X-Device-Key"}), 401

    recorded_at = (
        datetime.fromtimestamp(reading.captured_at, UTC)
        if reading.captured_at > 0
        else None
    )
    try:
        result = current_app.extensions["telemetry_service"].record_sample(
            reading.device_id,
            reading.reading_uid,
            reading.firmware_version,
            reading.temperature,
            reading.humidity,
            reading.light_level,
            reading.presence,
            reading.presence_available,
            reading.sensor_valid,
            reading.sensor_failures,
            reading.sequence,
            reading.uptime_ms,
            reading.captured_at,
            recorded_at,
            device_key,
        )
    except DeviceAuthenticationFailed:
        return jsonify({"error": "Invalid deviceId or device key"}), 401
    except TelemetryEventConflict:
        return jsonify({"error": "readingUid has already been used for different telemetry"}), 409
    except (TypeError, ValueError, OverflowError, OSError):
        return jsonify({"error": "Invalid reading payload"}), 400

    sample = result.sample
    directives = current_app.extensions["edge_control_service"].evaluate_reading(sample)
    return jsonify({
        "id": sample.id,
        "deviceId": sample.submitting_device.device_uid,
        "readingUid": sample.event_id.value,
        "accepted": True,
        **directives.as_response(),
    }), 201 if result.created else 200


@telemetry_api.post(
    "/edge/api/v1/button-events",
    summary="Toggle local maintenance through an ESP32 long press",
    security=DEVICE_KEY_SECURITY,
    responses={200: ErrorResponse, 400: ErrorResponse, 401: ErrorResponse, 415: ErrorResponse},
)
@document_without_runtime_validation
def create_button_event(body: ButtonEventRequest = None):
    """Toggle the shared BUTTON maintenance window and enqueue its cloud event."""
    if not request.is_json:
        return jsonify({"error": "Content-Type must be application/json"}), 415
    request_data = request.get_json(silent=True)
    if request_data is None:
        return jsonify({"error": "Invalid JSON request body"}), 400
    try:
        event = ButtonEventRequest.model_validate(request_data)
    except ValidationError:
        return jsonify({"error": "Invalid button event payload"}), 400
    device_key = request.headers.get("X-Device-Key")
    if not device_key:
        return jsonify({"error": "Missing X-Device-Key"}), 401
    telemetry_service = current_app.extensions["telemetry_service"]
    if not telemetry_service.is_authenticated(event.device_id, device_key):
        return jsonify({"error": "Invalid deviceId or device key"}), 401
    try:
        response, replayed = current_app.extensions["edge_control_service"].process_button_event(
            event.device_id, event.event_uid
        )
    except ValueError as error:
        return jsonify({"error": str(error)}), 409
    return jsonify({**response, "idempotentReplay": replayed}), 200


@telemetry_api.post(
    "/edge/api/v1/maintenance",
    summary="Set a local maintenance window from the technician mobile app",
    security=EDGE_GRANT_SECURITY,
    responses={200: TelemetryReadingResponse, 401: ErrorResponse, 409: ErrorResponse},
)
@document_without_runtime_validation
def set_maintenance(body: MaintenanceCommandRequest = None):
    request_data, error_response = _command_request(MaintenanceCommandRequest)
    if error_response is not None:
        return error_response
    command = request_data
    return _technician_command(
        command.command_uid,
        lambda grant: current_app.extensions["technician_command_service"].set_maintenance(
            command.device_id, command.command_uid, grant, command.active
        ),
    )


@telemetry_api.post(
    "/edge/api/v1/buzzer/mute",
    summary="Mute or restore the local buzzer from the technician mobile app",
    security=EDGE_GRANT_SECURITY,
    responses={200: TelemetryReadingResponse, 401: ErrorResponse, 409: ErrorResponse},
)
@document_without_runtime_validation
def set_buzzer_mute(body: BuzzerMuteCommandRequest = None):
    request_data, error_response = _command_request(BuzzerMuteCommandRequest)
    if error_response is not None:
        return error_response
    command = request_data
    return _technician_command(
        command.command_uid,
        lambda grant: current_app.extensions["technician_command_service"].set_buzzer_muted(
            command.device_id, command.command_uid, grant, command.muted
        ),
    )


@telemetry_api.post(
    "/edge/api/v1/signal-tests",
    summary="Request one local ESP32 signal test from the technician mobile app",
    security=EDGE_GRANT_SECURITY,
    responses={200: TelemetryReadingResponse, 401: ErrorResponse, 409: ErrorResponse},
)
@document_without_runtime_validation
def request_signal_test(body: SignalTestCommandRequest = None):
    request_data, error_response = _command_request(SignalTestCommandRequest)
    if error_response is not None:
        return error_response
    command = request_data
    return _technician_command(
        command.command_uid,
        lambda grant: current_app.extensions["technician_command_service"].request_signal_test(
            command.device_id, command.command_uid, grant
        ),
    )


def _command_request(model):
    if not request.is_json:
        return None, (jsonify({"error": "Content-Type must be application/json"}), 415)
    request_data = request.get_json(silent=True)
    if request_data is None:
        return None, (jsonify({"error": "Invalid JSON request body"}), 400)
    try:
        return model.model_validate(request_data), None
    except ValidationError:
        return None, (jsonify({"error": "Invalid technician command"}), 400)


def _technician_command(command_uid: str, operation):
    grant = request.headers.get("X-Edge-Grant")
    if not grant:
        return jsonify({"error": "Missing X-Edge-Grant"}), 401
    try:
        response, replayed = operation(grant)
    except EdgeGrantForbidden as error:
        return jsonify({"error": str(error)}), 403
    except EdgeGrantDenied as error:
        return jsonify({"error": str(error)}), 401
    except CommandConflict as error:
        return jsonify({"error": str(error)}), 409
    return jsonify({"commandUid": command_uid, "idempotentReplay": replayed, **response}), 200


@telemetry_api.get(
    "/edge/api/v1/devices/status",
    summary="Report the local status of the devices covered by a technician grant",
    security=EDGE_GRANT_SECURITY,
    responses={200: DeviceStatusResponse, 401: ErrorResponse, 403: ErrorResponse},
)
def get_devices_status():
    """Return the last reading, open excursion, backlog, configuration and maintenance."""
    grant = request.headers.get("X-Edge-Grant")
    if not grant:
        return jsonify({"error": "Missing X-Edge-Grant"}), 401
    device_uid = request.args.get("deviceId") or None
    try:
        status = current_app.extensions["device_status_service"].status_for_grant(grant, device_uid)
    except EdgeGrantForbidden as error:
        return jsonify({"error": str(error)}), 403
    except EdgeGrantDenied as error:
        return jsonify({"error": str(error)}), 401
    return jsonify(status), 200
