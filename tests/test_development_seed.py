"""The development seed configuration follows the dotenv file but never a cloud configuration."""

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path


class DevelopmentSeedTest(unittest.TestCase):
    def setUp(self):
        self._temporary_directory = tempfile.TemporaryDirectory()
        os.environ.update(
            {
                "APP_ENV": "development",
                "DEBUG": "false",
                "DATABASE_PATH": str(Path(self._temporary_directory.name) / "edge.sqlite3"),
                "SEED_EDGE_DEVICE": "true",
                "EDGE_DEVICE_UID": "ESP32-SEED",
                "EDGE_DEVICE_API_KEY": "seed-key",
                "CLOUD_API_BASE_URL": "",
                "SYNC_ENABLED": "false",
                "SYNC_INTERVAL_SECONDS": "60",
                "SYNC_BATCH_SIZE": "30",
                "SYNC_TIMEOUT_SECONDS": "10",
                "HOST": "127.0.0.1",
                "PORT": "5000",
                "EDGE_SEED_DOOR_LIGHT_THRESHOLD_PERCENT": "45",
            }
        )
        from shared.infrastructure.database import db

        if not db.is_closed():
            db.close()

    def tearDown(self):
        from shared.infrastructure.database import db

        os.environ.pop("EDGE_SEED_DOOR_LIGHT_THRESHOLD_PERCENT", None)
        if not db.is_closed():
            db.close()
        self._temporary_directory.cleanup()

    def test_seed_applies_and_refreshes_the_door_threshold(self):
        from app import _seed_development_configuration, create_app
        from synchronization.infrastructure.repositories import EdgeConfigurationRepository

        application = create_app()
        repository = EdgeConfigurationRepository()
        self.assertEqual(45, repository.get("ESP32-SEED").door_open_light_threshold_percent)

        application.config["EDGE_SEED_DOOR_LIGHT_THRESHOLD_PERCENT"] = 20
        _seed_development_configuration(application, repository)
        self.assertEqual(20, repository.get("ESP32-SEED").door_open_light_threshold_percent)

    def test_seed_never_overwrites_a_cloud_configuration(self):
        from app import _seed_development_configuration, create_app
        from synchronization.infrastructure.repositories import EdgeConfigurationRepository

        application = create_app()
        repository = EdgeConfigurationRepository()
        cloud = replace(repository.get("ESP32-SEED"), config_version=4, door_open_light_threshold_percent=60)
        repository.save(cloud)

        application.config["EDGE_SEED_DOOR_LIGHT_THRESHOLD_PERCENT"] = 20
        _seed_development_configuration(application, repository)
        self.assertEqual(60, repository.get("ESP32-SEED").door_open_light_threshold_percent)
        self.assertEqual(4, repository.get("ESP32-SEED").config_version)


if __name__ == "__main__":
    unittest.main()
