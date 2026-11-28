"""Application services for local Edge device authentication."""

from iam.domain.entities import Device
from iam.domain.repositories import DeviceRepository
from iam.infrastructure.repositories import DeviceRepository as DeviceRepositoryImpl


class AuthApplicationService:
    """Coordinate device enrollment and authentication use cases."""

    def __init__(self, device_repository: DeviceRepository | None = None):
        self.device_repository = device_repository or DeviceRepositoryImpl()

    def authenticate(self, device_uid: str, api_key: str) -> bool:
        """Return whether this active local device accepts the supplied key."""
        device = self.device_repository.find_by_device_uid(device_uid)
        return device is not None and device.authenticate(api_key)

    def enroll_device(self, device_uid: str, api_key: str) -> Device:
        """Create a device enrollment unless its UID already exists."""
        if self.device_repository.find_by_device_uid(device_uid) is not None:
            raise ValueError("Device is already enrolled")
        return self.device_repository.save(Device.enroll(device_uid, api_key))

    def provision_configured_device(self, device_uid: str, api_key: str) -> Device:
        """Enroll the ESP32 named by the installation, or adopt its current key.

        The key is the one the cloud issued when the device was paired. When it changes, for
        example after a rotation in the web application, the stored verifier is replaced so the
        ESP32 configured with the new key is accepted and the old key stops working.
        """
        device = self.device_repository.find_by_device_uid(device_uid)
        if device is None:
            return self.device_repository.save(Device.enroll(device_uid, api_key))
        if device.authenticate(api_key):
            return device
        return self.device_repository.save(device.with_credential(api_key))

    def revoke_device(self, device_uid: str) -> Device:
        """Revoke a locally enrolled device."""
        device = self.device_repository.find_by_device_uid(device_uid)
        if device is None:
            raise ValueError("Device not found")
        return self.device_repository.save(device.revoke())
