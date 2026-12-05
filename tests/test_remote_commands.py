"""Commands the apps give through the cloud, applied by the Edge between deliveries."""

import tempfile
import unittest
from pathlib import Path

from shared.infrastructure.database import configure_database, db, init_db
from synchronization.application.services import EdgeSupervisionService
from synchronization.infrastructure.cloud_gateway import CloudRequestError, RemoteCommand
from synchronization.infrastructure.repositories import (
    EdgeConfiguration,
    EdgeConfigurationRepository,
)
from telemetry.application.control_services import EdgeControlService
from telemetry.infrastructure.control_repository import EdgeControlRepository


class _CommandGateway:
    """Hands out commands and records the answers, optionally losing the first one."""

    is_configured = True

    def __init__(self, commands, lose_first_answer=False):
        self.commands = commands
        self.answers: list[tuple[str, dict[str, object]]] = []
        self._lose_next_answer = lose_first_answer

    def fetch_remote_commands(self):
        return list(self.commands)

    def submit_remote_command_result(self, command_uid, result):
        if self._lose_next_answer:
            self._lose_next_answer = False
            raise CloudRequestError("Cloud request could not be completed")
        self.answers.append((command_uid, result))


class EdgeSupervisionServiceTest(unittest.TestCase):
    def setUp(self):
        self._temporary_directory = tempfile.TemporaryDirectory()
        if not db.is_closed():
            db.close()
        configure_database(str(Path(self._temporary_directory.name) / "edge.sqlite3"))
        init_db()
        self.controls_repository = EdgeControlRepository()
        self.controls_repository.migrate_schema()
        configurations = EdgeConfigurationRepository()
        self.device_uid = "ice-esp32-001"
        configurations.save(
            EdgeConfiguration(
                device_uid=self.device_uid,
                config_version=1,
                min_celsius=2.0,
                max_celsius=8.0,
                sustained_excursion_minutes=2,
                hysteresis_margin_celsius=1.0,
                missed_sync_windows_for_offline=3,
                grants_json="[]",
            )
        )
        self.controls = EdgeControlService(self.controls_repository, configurations)

    def tearDown(self):
        if not db.is_closed():
            db.close()
        self._temporary_directory.cleanup()

    def supervision(self, gateway, sync_enabled=True):
        return EdgeSupervisionService(gateway, self.controls, sync_enabled, self.device_uid)

    def test_commands_are_applied_and_answered_in_order(self):
        gateway = _CommandGateway(
            [
                RemoteCommand("cmd-1", "MAINTENANCE", True),
                RemoteCommand("cmd-2", "BUZZER_MUTE", True),
                RemoteCommand("cmd-3", "SIGNAL_TEST", None),
            ]
        )

        results = self.supervision(gateway).process_remote_commands()

        self.assertEqual(["applied", "rejected", "applied"], [result.outcome for result in results])
        self.assertEqual(["cmd-1", "cmd-2", "cmd-3"], [uid for uid, _ in gateway.answers])
        maintenance = gateway.answers[0][1]
        self.assertTrue(maintenance["resulting_state"]["maintenance_active"])
        self.assertIsNotNone(maintenance["resulting_state"]["maintenance_expires_at"])
        self.assertIn("No excursion", gateway.answers[1][1]["detail"])
        self.assertTrue(self.controls_repository.get_state(self.device_uid).signal_test_pending)

    def test_a_lost_answer_is_replayed_without_applying_the_command_twice(self):
        gateway = _CommandGateway([RemoteCommand("cmd-1", "MAINTENANCE", True)], lose_first_answer=True)
        supervision = self.supervision(gateway)

        first = supervision.process_remote_commands()
        second = supervision.process_remote_commands()

        self.assertEqual("failed", first[0].outcome)
        self.assertEqual("applied", second[0].outcome)
        self.assertEqual(1, len(gateway.answers))
        self.assertEqual(
            1, len(self.controls_repository.events_of_type(self.device_uid, "MAINTENANCE_WINDOW_STARTED"))
        )

    def test_nothing_is_polled_while_synchronization_is_disabled(self):
        gateway = _CommandGateway([RemoteCommand("cmd-1", "SIGNAL_TEST", None)])

        self.assertEqual([], self.supervision(gateway, sync_enabled=False).process_remote_commands())
        self.assertEqual([], gateway.answers)


if __name__ == "__main__":
    unittest.main()
