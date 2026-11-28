"""Authorization and idempotent execution of technician commands on the local Edge."""

import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Callable

from synchronization.infrastructure.repositories import EdgeConfigurationRepository
from telemetry.application.control_services import DeviceDirectives, EdgeControlService
from telemetry.infrastructure.control_repository import EdgeControlRepository


class EdgeGrantDenied(ValueError):
    """Raised when a local technician command has no current authorization grant."""


class EdgeGrantForbidden(ValueError):
    """Raised when a valid technician grant belongs to another equipment."""


class CommandConflict(ValueError):
    """Raised when a command UID is reused for a different action."""


class TechnicianCommandService:
    """Use cached cloud grants to authorize local technician actions while offline."""

    def __init__(
        self,
        configuration_repository: EdgeConfigurationRepository,
        control_repository: EdgeControlRepository,
        edge_control_service: EdgeControlService,
    ):
        self._configuration_repository = configuration_repository
        self._control_repository = control_repository
        self._edge_control_service = edge_control_service

    def set_maintenance(
        self, device_uid: str, command_uid: str, grant: str, active: bool
    ) -> tuple[dict[str, object], bool]:
        return self._execute(
            device_uid,
            command_uid,
            grant,
            "APP_MAINTENANCE",
            {"active": active},
            lambda: self._edge_control_service.set_app_maintenance(device_uid, active),
        )

    def set_buzzer_muted(
        self, device_uid: str, command_uid: str, grant: str, muted: bool
    ) -> tuple[dict[str, object], bool]:
        return self._execute(
            device_uid,
            command_uid,
            grant,
            "BUZZER_MUTE",
            {"muted": muted},
            lambda: self._edge_control_service.set_buzzer_muted(device_uid, muted),
        )

    def request_signal_test(
        self, device_uid: str, command_uid: str, grant: str
    ) -> tuple[dict[str, object], bool]:
        return self._execute(
            device_uid,
            command_uid,
            grant,
            "SIGNAL_TEST",
            {},
            lambda: self._edge_control_service.request_signal_test(device_uid),
        )

    def _execute(
        self,
        device_uid: str,
        command_uid: str,
        grant: str,
        action_type: str,
        request: dict[str, object],
        action: Callable[[], DeviceDirectives],
    ) -> tuple[dict[str, object], bool]:
        self._authorize(device_uid, grant)
        receipt = self._control_repository.get_action_receipt(command_uid)
        if receipt is not None:
            self._assert_same_command(receipt.device_uid, receipt.action_type, receipt.request,
                                      device_uid, action_type, request)
            return receipt.response, True

        with self._control_repository.database.atomic():
            receipt = self._control_repository.get_action_receipt(command_uid)
            if receipt is not None:
                self._assert_same_command(receipt.device_uid, receipt.action_type, receipt.request,
                                          device_uid, action_type, request)
                return receipt.response, True
            response = action().as_response()
            self._control_repository.save_action_receipt(
                command_uid, device_uid, action_type, request, response
            )
            return response, False

    def authorized_devices(self, presented_grant: str) -> list[str]:
        """Return the devices whose cached configuration holds this current grant."""
        digest = hashlib.sha256(presented_grant.encode("utf-8")).hexdigest()
        now = datetime.now(UTC)
        return [
            configuration.device_uid
            for configuration in self._configuration_repository.all()
            if _grant_is_current(configuration.grants_json, digest, now)
        ]

    def authorize_device(self, device_uid: str, presented_grant: str) -> None:
        """Raise EdgeGrantDenied (unknown/expired) or EdgeGrantForbidden (other equipment)."""
        self._authorize(device_uid, presented_grant)

    def _authorize(self, device_uid: str, presented_grant: str) -> None:
        configuration = self._configuration_repository.get(device_uid)
        digest = hashlib.sha256(presented_grant.encode("utf-8")).hexdigest()
        now = datetime.now(UTC)
        if configuration is not None and _grant_is_current(configuration.grants_json, digest, now):
            return
        if self.authorized_devices(presented_grant):
            raise EdgeGrantForbidden("The technician grant belongs to another equipment")
        if configuration is None:
            raise EdgeGrantDenied("No cached configuration is available for this device")
        raise EdgeGrantDenied("The technician grant is invalid or expired")

    @staticmethod
    def _assert_same_command(
        saved_device_uid: str,
        saved_action_type: str,
        saved_request: dict[str, object],
        device_uid: str,
        action_type: str,
        request: dict[str, object],
    ) -> None:
        if (
            saved_device_uid != device_uid
            or saved_action_type != action_type
            or saved_request != request
        ):
            raise CommandConflict("commandUid has already been used for another action")


def _grant_is_current(grants_json: str, digest: str, now: datetime) -> bool:
    """Compare the grant digest in constant time against the cached, unexpired grants."""
    try:
        grants = json.loads(grants_json)
    except json.JSONDecodeError:
        return False
    if not isinstance(grants, list):
        return False
    for grant in grants:
        if not isinstance(grant, dict) or not hmac.compare_digest(
            str(grant.get("sha256", "")), digest
        ):
            continue
        expires_at = _parse_expiry(grant.get("expires_at"))
        if expires_at is not None and expires_at > now:
            return True
    return False


def _parse_expiry(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)
