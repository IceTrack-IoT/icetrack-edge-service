"""The configured ESP32 is accepted in production and follows a rotated key."""

import os
import tempfile
import unittest
from pathlib import Path


PRODUCTION_ENVIRONMENT = {
    "APP_ENV": "production",
    "DEBUG": "false",
    "SEED_EDGE_DEVICE": "false",
    "EDGE_DEVICE_UID": "ESP32-PROD",
    "CLOUD_API_BASE_URL": "",
    "SYNC_ENABLED": "false",
    "SYNC_INTERVAL_SECONDS": "60",
    "SYNC_BATCH_SIZE": "30",
    "SYNC_TIMEOUT_SECONDS": "10",
    "HOST": "0.0.0.0",
    "PORT": "5000",
}


class DeviceProvisioningTest(unittest.TestCase):
    def setUp(self):
        self._temporary_directory = tempfile.TemporaryDirectory()
        self._previous = {key: os.environ.get(key) for key in (*PRODUCTION_ENVIRONMENT, "DATABASE_PATH",
                                                               "EDGE_DEVICE_API_KEY")}
        os.environ.update(PRODUCTION_ENVIRONMENT)
        os.environ["DATABASE_PATH"] = str(Path(self._temporary_directory.name) / "edge.sqlite3")
        from shared.infrastructure.database import db

        if not db.is_closed():
            db.close()

    def tearDown(self):
        from shared.infrastructure.database import db

        for key, value in self._previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if not db.is_closed():
            db.close()
        self._temporary_directory.cleanup()

    def _start(self, api_key: str):
        from app import create_app

        os.environ["EDGE_DEVICE_API_KEY"] = api_key
        return create_app()

    def test_production_accepts_the_configured_device_without_seeding(self):
        application = self._start("it_dev_first")
        service = application.extensions["iam_authentication_service"]
        self.assertTrue(service.authenticate("ESP32-PROD", "it_dev_first"))
        self.assertIsNone(application.extensions["edge_control_service"]._configuration_repository.get("ESP32-PROD"),
                          "production never seeds a local configuration")

    def test_a_rotated_key_replaces_the_previous_one(self):
        self._start("it_dev_first")
        from shared.infrastructure.database import db

        db.close()
        application = self._start("it_dev_rotated")
        service = application.extensions["iam_authentication_service"]
        self.assertTrue(service.authenticate("ESP32-PROD", "it_dev_rotated"))
        self.assertFalse(service.authenticate("ESP32-PROD", "it_dev_first"))


if __name__ == "__main__":
    unittest.main()
