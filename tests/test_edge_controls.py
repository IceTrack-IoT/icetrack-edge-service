"""Regression tests for local technician authorization and idempotent actions."""

import hashlib
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from shared.infrastructure.database import configure_database, db, init_db
from synchronization.infrastructure.repositories import (
    EdgeConfiguration,
    EdgeConfigurationRepository,
)
from telemetry.application.control_services import EdgeControlService
from telemetry.application.technician_services import EdgeGrantDenied, TechnicianCommandService
from telemetry.infrastructure.control_repository import EdgeControlRepository
from telemetry.infrastructure.models import EdgeButtonActivationModel, EdgeEventOutboxModel


class EdgeControlsTest(unittest.TestCase):
    def setUp(self):
        self._temporary_directory = tempfile.TemporaryDirectory()
        database_path = Path(self._temporary_directory.name) / "edge.sqlite3"
        if not db.is_closed():
            db.close()
        configure_database(str(database_path))
        init_db()
        self.controls_repository = EdgeControlRepository()
        self.controls_repository.migrate_schema()
        self.configuration_repository = EdgeConfigurationRepository()
        self.controls = EdgeControlService(
            self.controls_repository, self.configuration_repository
        )
        self.technician = TechnicianCommandService(
            self.configuration_repository, self.controls_repository, self.controls
        )
        self.device_uid = "ice-esp32-001"
        self.grant = "a-short-lived-local-grant"
        self.configuration_repository.save(
            EdgeConfiguration(
                device_uid=self.device_uid,
                config_version=1,
                min_celsius=2.0,
                max_celsius=8.0,
                sustained_excursion_minutes=2,
                hysteresis_margin_celsius=1.0,
                missed_sync_windows_for_offline=3,
                grants_json=(
                    '[{"sha256":"%s","expires_at":"%s"}]'
                    % (
                        hashlib.sha256(self.grant.encode("utf-8")).hexdigest(),
                        (datetime.now(UTC) + timedelta(hours=1))
                        .isoformat()
                        .replace("+00:00", "Z"),
                    )
                ),
            )
        )

    def tearDown(self):
        if not db.is_closed():
            db.close()
        self._temporary_directory.cleanup()

    def test_technician_command_requires_a_current_grant(self):
        with self.assertRaises(EdgeGrantDenied):
            self.technician.request_signal_test(
                self.device_uid, "command-1", "wrong-grant"
            )

    def test_technician_command_replays_without_repeating_side_effect(self):
        first_response, first_replayed = self.technician.set_maintenance(
            self.device_uid, "command-1", self.grant, True
        )
        replay_response, replayed = self.technician.set_maintenance(
            self.device_uid, "command-1", self.grant, True
        )

        self.assertFalse(first_replayed)
        self.assertTrue(replayed)
        self.assertEqual(first_response, replay_response)
        self.assertTrue(first_response["maintenanceMode"]["active"])

    def test_button_event_is_idempotent(self):
        first_response, first_replayed = self.controls.process_button_event(
            self.device_uid, "button-1"
        )
        replay_response, replayed = self.controls.process_button_event(
            self.device_uid, "button-1"
        )

        self.assertFalse(first_replayed)
        self.assertTrue(replayed)
        self.assertEqual(first_response, replay_response)
        self.assertEqual(
            EdgeButtonActivationModel.select()
            .where(EdgeButtonActivationModel.device_uid == self.device_uid)
            .count(),
            1,
        )

    def test_failed_event_is_deferred_with_persisted_backoff(self):
        event = self.controls_repository.enqueue_event(
            self.device_uid,
            "THERMAL_EXCURSION_DETECTED",
            datetime.now(UTC),
            temperature_celsius=12.0,
        )
        self.controls_repository.mark_event_failed(event.event_uid, "network unavailable")
        stored = EdgeEventOutboxModel.get_by_id(event.event_uid)

        self.assertEqual(stored.sync_attempts, 1)
        self.assertIsNotNone(stored.next_attempt_at)
        self.assertGreater(stored.next_attempt_at, datetime.now(UTC))
        self.assertIsNone(self.controls_repository.next_deliverable_event())


if __name__ == "__main__":
    unittest.main()
