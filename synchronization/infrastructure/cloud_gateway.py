"""HTTP adapter for Device Management configuration and Monitoring ingestion."""

import json
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from synchronization.infrastructure.repositories import TelemetrySyncBatch
from telemetry.infrastructure.control_repository import EdgeEvent


class CloudRequestError(RuntimeError):
    """Raised when the cloud cannot authenticate the Edge or accept its request."""


@dataclass(frozen=True)
class CloudConfiguration:
    """A validated configuration returned by Device Management."""

    config_version: int
    min_celsius: float
    max_celsius: float
    sustained_excursion_minutes: int
    hysteresis_margin_celsius: float
    missed_sync_windows_for_offline: int
    grants: list[dict[str, object]]
    door_open_light_threshold_percent: int = 30
    door_open_alert_minutes: int = 3
    light_debounce_seconds: int = 5
    calibration_offset_celsius: float = 0.0


@dataclass(frozen=True)
class RemoteCommand:
    """A command the apps gave to this board through the cloud."""

    command_uid: str
    command_type: str
    active: bool | None = None


@dataclass(frozen=True)
class ConfigurationPollResult:
    """Either an unchanged ETag response or a replacement configuration."""

    unchanged: bool
    configuration: CloudConfiguration | None = None


class IceTrackCloudGateway:
    """Call the public cloud routes authenticated by the device API key."""

    def __init__(
        self,
        cloud_api_base_url: str | None,
        device_api_key: str | None,
        timeout_seconds: int,
    ):
        self._cloud_api_base_url = cloud_api_base_url
        self._device_api_key = device_api_key
        self._timeout_seconds = timeout_seconds

    @property
    def is_configured(self) -> bool:
        """Whether the Edge has the endpoint and key required for cloud delivery."""
        return bool(self._cloud_api_base_url and self._device_api_key)

    def fetch_configuration(self, etag: str | None) -> ConfigurationPollResult:
        """Poll Device Management, sending the cached version through If-None-Match."""
        headers = {"Accept": "application/json"}
        if etag:
            headers["If-None-Match"] = etag
        status, response = self._request(
            "GET", "/api/v1/devices/me/config", headers=headers
        )
        if status == 304:
            return ConfigurationPollResult(unchanged=True)
        try:
            return ConfigurationPollResult(
                unchanged=False,
                configuration=CloudConfiguration(
                    config_version=int(response["config_version"]),
                    min_celsius=float(response["min_celsius"]),
                    max_celsius=float(response["max_celsius"]),
                    sustained_excursion_minutes=int(
                        response["sustained_excursion_minutes"]
                    ),
                    hysteresis_margin_celsius=float(
                        response["hysteresis_margin_celsius"]
                    ),
                    missed_sync_windows_for_offline=int(
                        response["missed_sync_windows_for_offline"]
                    ),
                    grants=list(response.get("grants", [])),
                    door_open_light_threshold_percent=int(
                        response.get("door_open_light_threshold_percent", 30)
                    ),
                    door_open_alert_minutes=int(response.get("door_open_alert_minutes", 3)),
                    light_debounce_seconds=int(response.get("light_debounce_seconds", 5)),
                    calibration_offset_celsius=float(
                        response.get("calibration_offset_celsius", 0.0)
                    ),
                ),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise CloudRequestError("Cloud configuration response is incomplete") from error

    def fetch_remote_commands(self) -> list[RemoteCommand]:
        """Collect the commands the apps gave to this board that the Edge has not answered."""
        _, response = self._request_json("GET", "/api/v1/devices/me/commands")
        if not isinstance(response, list):
            raise CloudRequestError("Cloud commands response must be a JSON array")
        try:
            return [
                RemoteCommand(
                    command_uid=str(item["command_uid"]),
                    command_type=str(item["type"]),
                    active=item.get("active"),
                )
                for item in response
            ]
        except (KeyError, TypeError) as error:
            raise CloudRequestError("Cloud commands response is incomplete") from error

    def submit_remote_command_result(self, command_uid: str, result: dict[str, object]) -> None:
        """Answer one command with whether it was applied and what the board shows now."""
        self._request("POST", f"/api/v1/devices/me/commands/{command_uid}/result", payload=result)

    def submit_batch(self, batch: TelemetrySyncBatch) -> None:
        """Deliver one persisted batch; cloud identity comes from the API key."""
        payload: dict[str, object] = {
            "reading_uid": batch.batch_uid,
            "min_temperature": batch.min_temperature,
            "max_temperature": batch.max_temperature,
            "avg_temperature": batch.avg_temperature,
            "raw_min_temperature": batch.raw_min_temperature,
            "raw_max_temperature": batch.raw_max_temperature,
            "raw_avg_temperature": batch.raw_avg_temperature,
            "humidity": batch.avg_humidity,
            "sample_count": batch.sample_count,
            "recorded_at": batch.recorded_at.isoformat().replace("+00:00", "Z"),
            "applied_config_version": batch.applied_config_version,
        }
        if batch.light_level_max is not None:
            payload["light_level_max"] = batch.light_level_max
        if batch.presence_detected is not None:
            payload["presence_detected"] = batch.presence_detected
        self._request("POST", "/api/v1/telemetry", payload=payload)

    def submit_event(self, event: EdgeEvent) -> None:
        """Deliver one locally detected excursion or maintenance transition."""
        payload: dict[str, object] = {
            "event_uid": event.event_uid,
            "type": event.event_type,
            "occurred_at": event.occurred_at.isoformat().replace("+00:00", "Z"),
        }
        if event.temperature_celsius is not None:
            payload["temperature_celsius"] = event.temperature_celsius
        if event.peak_temperature_celsius is not None:
            payload["peak_temperature_celsius"] = event.peak_temperature_celsius
        if event.origin is not None:
            payload["origin"] = event.origin
        if event.closure_reason is not None:
            payload["closure_reason"] = event.closure_reason
        if event.reason is not None:
            payload["reason"] = event.reason
        if event.duration_seconds is not None:
            payload["duration_seconds"] = event.duration_seconds
        if event.event_type.startswith("DOOR_"):
            # A null presence means "not available", never "nobody was there"
            payload["presence_detected"] = event.presence_detected
        if event.during_maintenance is not None:
            payload["during_maintenance"] = event.during_maintenance
        self._request("POST", "/api/v1/telemetry/events", payload=payload)

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, object]]:
        status, parsed = self._request_json(method, path, payload, headers)
        if not isinstance(parsed, dict):
            raise CloudRequestError("Cloud response must be a JSON object")
        return status, parsed

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, object]:
        if not self.is_configured:
            raise CloudRequestError("Cloud synchronization is not configured")
        request_headers = {
            "Accept": "application/json",
            "X-API-Key": self._device_api_key or "",
            **(headers or {}),
        }
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = Request(
            self._cloud_api_base_url + path,
            data=body,
            headers=request_headers,
            method=method,
        )
        try:
            with urlopen(request, timeout=self._timeout_seconds) as response:
                status = response.status
                response_body = response.read().decode("utf-8")
        except HTTPError as error:
            if error.code == 304:
                return 304, {}
            raise CloudRequestError(
                "Cloud request failed with HTTP status " + str(error.code)
            ) from error
        except URLError as error:
            raise CloudRequestError("Cloud request could not be completed") from error
        try:
            parsed = json.loads(response_body) if response_body else {}
        except json.JSONDecodeError as error:
            raise CloudRequestError("Cloud response is not valid JSON") from error
        return status, parsed
