"""HTTP-level tests for protected local Edge control routes."""

import hashlib
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path


class HttpControlsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temporary_directory = tempfile.TemporaryDirectory()
        cls.device_uid = "test-esp32"
        cls.device_key = "test-device-key"
        os.environ.update(
            {
                "APP_ENV": "development",
                "DEBUG": "false",
                "DATABASE_PATH": str(Path(cls._temporary_directory.name) / "edge.sqlite3"),
                "SEED_EDGE_DEVICE": "true",
                "EDGE_DEVICE_UID": cls.device_uid,
                "EDGE_DEVICE_API_KEY": cls.device_key,
                "CLOUD_API_BASE_URL": "",
                "SYNC_ENABLED": "false",
                "SYNC_INTERVAL_SECONDS": "60",
                "SYNC_BATCH_SIZE": "30",
                "SYNC_TIMEOUT_SECONDS": "10",
                "HOST": "127.0.0.1",
                "PORT": "5000",
            }
        )
        from app import create_app
        from synchronization.infrastructure.repositories import (
            EdgeConfiguration,
            EdgeConfigurationRepository,
        )

        cls.app = create_app()
        cls.client = cls.app.test_client()
        cls.grant = "valid-technician-grant"
        EdgeConfigurationRepository().save(
            EdgeConfiguration(
                device_uid=cls.device_uid,
                config_version=1,
                min_celsius=2.0,
                max_celsius=8.0,
                sustained_excursion_minutes=2,
                hysteresis_margin_celsius=1.0,
                missed_sync_windows_for_offline=3,
                grants_json=(
                    '[{"sha256":"%s","expires_at":"%s"}]'
                    % (
                        hashlib.sha256(cls.grant.encode()).hexdigest(),
                        (datetime.now(UTC) + timedelta(hours=1))
                        .isoformat()
                        .replace("+00:00", "Z"),
                    )
                ),
            )
        )

    @classmethod
    def tearDownClass(cls):
        from shared.infrastructure.database import db

        if not db.is_closed():
            db.close()
        cls._temporary_directory.cleanup()

    def test_technician_maintenance_requires_and_accepts_grant(self):
        payload = {
            "deviceId": self.device_uid,
            "commandUid": "maintenance-1",
            "active": True,
        }
        denied = self.client.post("/edge/api/v1/maintenance", json=payload)
        accepted = self.client.post(
            "/edge/api/v1/maintenance",
            json=payload,
            headers={"X-Edge-Grant": self.grant},
        )
        replay = self.client.post(
            "/edge/api/v1/maintenance",
            json=payload,
            headers={"X-Edge-Grant": self.grant},
        )

        self.assertEqual(denied.status_code, 401)
        self.assertEqual(accepted.status_code, 200)
        self.assertTrue(accepted.json["maintenanceMode"]["active"])
        self.assertFalse(accepted.json["idempotentReplay"])
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json["idempotentReplay"])

    def test_button_and_synchronization_routes_require_device_key(self):
        event = {
            "deviceId": self.device_uid,
            "pressType": "LONG",
            "eventUid": "button-1",
            "timestamp": 0,
            "capturedAt": 0,
            "uptimeMs": 1,
        }
        denied = self.client.post("/edge/api/v1/button-events", json=event)
        accepted = self.client.post(
            "/edge/api/v1/button-events",
            json=event,
            headers={"X-Device-Key": self.device_key},
        )
        replay = self.client.post(
            "/edge/api/v1/button-events",
            json=event,
            headers={"X-Device-Key": self.device_key},
        )
        status_denied = self.client.get("/api/v1/synchronization/status")
        status = self.client.get(
            "/api/v1/synchronization/status",
            headers={"X-Device-Key": self.device_key},
        )

        self.assertEqual(denied.status_code, 401)
        self.assertEqual(accepted.status_code, 200)
        self.assertFalse(accepted.json["idempotentReplay"])
        self.assertTrue(replay.json["idempotentReplay"])
        self.assertEqual(status_denied.status_code, 401)
        self.assertEqual(status.status_code, 200)
        self.assertIn("pending_events", status.json)


if __name__ == "__main__":
    unittest.main()
