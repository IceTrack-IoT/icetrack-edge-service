"""Configuration polling between synchronization cycles."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synchronization.application.services import (
    SynchronizationResult,
    TelemetrySynchronizationService,
)
from synchronization.application.worker import SynchronizationWorker
from synchronization.infrastructure.cloud_gateway import CloudRequestError, ConfigurationPollResult


class _RecordingService:
    """Stands in for the synchronization service and records when each kind of work runs."""

    def __init__(self):
        self.synchronizations: list[float] = []
        self.configuration_polls: list[float] = []

    def synchronize_available(self):
        self.synchronizations.append(time.monotonic())
        return [SynchronizationResult(outcome="idle")]

    def refresh_configuration(self):
        self.configuration_polls.append(time.monotonic())
        return SynchronizationResult(outcome="configuration_refreshed")


class _Gateway:
    is_configured = True

    def __init__(self, result=None, error=None):
        self._result = result
        self._error = error
        self.etags: list[str | None] = []

    def fetch_configuration(self, etag):
        self.etags.append(etag)
        if self._error is not None:
            raise self._error
        return self._result


class _ConfigurationRepository:
    def __init__(self, cached=None):
        self.cached = cached

    def get(self, device_uid):
        return self.cached


class SynchronizationWorkerTest(unittest.TestCase):
    def test_configuration_is_polled_between_synchronization_cycles(self):
        service = _RecordingService()
        worker = SynchronizationWorker(service, interval_seconds=3, config_poll_interval_seconds=1)
        with mock.patch("synchronization.application.worker.connect_database"), mock.patch(
            "synchronization.application.worker.db"
        ):
            worker.start()
            time.sleep(3.6)
            worker.stop()
            worker._thread.join(timeout=5)

        self.assertEqual(2, len(service.synchronizations), "a cycle at start and one after 3 s")
        self.assertEqual(2, len(service.configuration_polls), "polls at about 1 s and 2 s")
        self.assertTrue(
            all(service.synchronizations[0] < poll < service.synchronizations[1]
                for poll in service.configuration_polls)
        )

    def test_poll_interval_never_exceeds_the_synchronization_interval(self):
        worker = SynchronizationWorker(_RecordingService(), interval_seconds=60, config_poll_interval_seconds=300)
        self.assertEqual(60, worker._config_poll_interval_seconds)
        self.assertEqual(60, SynchronizationWorker(_RecordingService(), 60)._config_poll_interval_seconds)


class RefreshConfigurationTest(unittest.TestCase):
    def service(self, gateway, cached=None, sync_enabled=True):
        return TelemetrySynchronizationService(
            repository=mock.Mock(),
            configuration_repository=_ConfigurationRepository(cached),
            control_repository=mock.Mock(),
            cloud_gateway=gateway,
            batch_size=30,
            sync_enabled=sync_enabled,
            device_uid="ESP32-ICE-TEST",
        )

    def test_unchanged_configuration_is_kept_and_sends_the_cached_version(self):
        gateway = _Gateway(result=ConfigurationPollResult(unchanged=True))
        cached = mock.Mock(config_version=7)

        result = self.service(gateway, cached).refresh_configuration()

        self.assertEqual("configuration_refreshed", result.outcome)
        self.assertEqual(['"7"'], gateway.etags)

    def test_unreachable_cloud_is_reported_and_delivers_nothing(self):
        gateway = _Gateway(error=CloudRequestError("offline"))

        result = self.service(gateway, mock.Mock(config_version=7)).refresh_configuration()

        self.assertEqual("failed", result.outcome)

    def test_disabled_synchronization_never_calls_the_cloud(self):
        gateway = _Gateway(result=ConfigurationPollResult(unchanged=True))

        result = self.service(gateway, sync_enabled=False).refresh_configuration()

        self.assertEqual("disabled", result.outcome)
        self.assertEqual([], gateway.etags)


class ConfigurationSettingTest(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self._environment = mock.patch.dict(
            os.environ,
            {
                "APP_ENV": "development",
                "DEBUG": "false",
                "DATABASE_PATH": str(Path(self._directory.name) / "edge.sqlite3"),
                "SEED_EDGE_DEVICE": "false",
                "EDGE_DEVICE_UID": "ESP32-ICE-TEST",
                "SYNC_ENABLED": "false",
                "SYNC_INTERVAL_SECONDS": "60",
                "SYNC_BATCH_SIZE": "30",
                "SYNC_TIMEOUT_SECONDS": "10",
                "HOST": "127.0.0.1",
                "PORT": "5000",
            },
        )
        self._environment.start()

    def tearDown(self):
        self._environment.stop()
        self._directory.cleanup()

    def load(self):
        from config import load_config

        return load_config(Path(self._directory.name))

    def test_poll_interval_defaults_to_15_seconds(self):
        os.environ.pop("CONFIG_POLL_INTERVAL_SECONDS", None)
        self.assertEqual(15, self.load()["CONFIG_POLL_INTERVAL_SECONDS"])

    def test_poll_interval_must_be_positive(self):
        os.environ["CONFIG_POLL_INTERVAL_SECONDS"] = "0"
        with self.assertRaises(ValueError):
            self.load()
