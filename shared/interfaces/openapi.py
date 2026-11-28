"""Reusable OpenAPI metadata and response contracts for the Edge HTTP API."""

from pydantic import BaseModel, ConfigDict, Field

from flask_openapi3 import Tag


SYSTEM_TAG = Tag(name="System", description="Service health and readiness endpoints.")
IAM_TAG = Tag(name="IAM", description="Local ESP32 authentication at the Edge.")
TELEMETRY_TAG = Tag(
    name="Telemetry", description="Authenticated refrigeration sensor readings."
)
SYNCHRONIZATION_TAG = Tag(
    name="Synchronization", description="Durable outbox status and cloud delivery controls."
)

DEVICE_KEY_SECURITY = [{"DeviceKey": []}]
EDGE_GRANT_SECURITY = [{"EdgeGrant": []}]
API_KEY_SECURITY_SCHEMES = {
    "DeviceKey": {
        "type": "apiKey",
        "in": "header",
        "name": "X-Device-Key",
        "description": "Local API key assigned to the ESP32 during provisioning.",
    },
    "EdgeGrant": {
        "type": "apiKey",
        "in": "header",
        "name": "X-Edge-Grant",
        "description": "Short-lived technician grant cached from the cloud configuration.",
    },
}


class ErrorResponse(BaseModel):
    """Common JSON error envelope returned by the Edge Service."""

    error: str


class StatusResponse(BaseModel):
    """Response returned when the Edge HTTP service is ready."""

    status: str = "ok"


class AuthenticationResponse(BaseModel):
    """Successful local authentication response."""

    device_uid: str
    authenticated: bool = True


class TelemetryReadingResponse(BaseModel):
    """A refrigeration reading accepted by the local durable store."""

    id: int
    deviceId: str
    readingUid: str
    accepted: bool = True
    alarmActive: bool = False
    buzzerMuted: bool = False
    signalTest: bool = False
    maintenanceMode: dict[str, bool | str]


class DeviceStatusEntry(BaseModel):
    """Local status of one device as known by the Edge."""

    deviceId: str
    lastReading: dict[str, object] | None = None
    receivedAt: str | None = None
    localExcursionOpen: bool = False
    pendingRecords: int = Field(ge=0)
    appliedConfigVersion: int | None = None
    maintenanceMode: dict[str, bool | str]
    sensorFault: dict[str, bool | str | None]
    door: dict[str, bool | str | None]


class DeviceStatusResponse(BaseModel):
    """Local device status returned to the technician without WAN access."""

    cloudSyncStatus: str
    devices: list[DeviceStatusEntry]


class SynchronizationStatusResponse(BaseModel):
    """Summary counters for the local synchronization outbox."""

    unbatched_samples: int = Field(ge=0)
    pending_batches: int = Field(ge=0)
    failed_batches: int = Field(ge=0)
    synchronized_batches: int = Field(ge=0)
    pending_events: int = Field(ge=0)
    failed_events: int = Field(ge=0)
    synchronized_events: int = Field(ge=0)


class SynchronizationAttemptResponse(BaseModel):
    """Result of one explicit cloud synchronization attempt."""

    model_config = ConfigDict(extra="forbid")

    outcome: str
    batch_uid: str | None = None
    sample_count: int = Field(ge=0)
    error: str | None = None


def document_without_runtime_validation(function):
    """Expose Pydantic models in OpenAPI while preserving legacy Flask validation.

    The endpoint implementations already return their established 400/401/415
    responses.  This marker avoids Flask-OpenAPI3 replacing them with 422 errors.
    """

    setattr(function, "__delay_validate_request__", True)
    return function
