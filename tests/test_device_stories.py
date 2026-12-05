"""End-to-end Edge behaviour driven through the ESP32 HTTP contract."""

import hashlib
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path


DEVICE_UID = "ESP32-ICE-TEST"
DEVICE_KEY = "test-device-key"
OTHER_DEVICE_UID = "ESP32-ICE-OTHER"
GRANT = "technician-grant"
OTHER_GRANT = "other-equipment-grant"


def _grants_json(grant: str) -> str:
    expires_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    return '[{"sha256":"%s","expires_at":"%s"}]' % (
        hashlib.sha256(grant.encode()).hexdigest(),
        expires_at,
    )


class DeviceStoriesTest(unittest.TestCase):
    def setUp(self):
        self._temporary_directory = tempfile.TemporaryDirectory()
        os.environ.update(
            {
                "APP_ENV": "development",
                "DEBUG": "false",
                "DATABASE_PATH": str(Path(self._temporary_directory.name) / "edge.sqlite3"),
                "SEED_EDGE_DEVICE": "true",
                "EDGE_DEVICE_UID": DEVICE_UID,
                "EDGE_DEVICE_API_KEY": DEVICE_KEY,
                "CLOUD_API_BASE_URL": "",
                "SYNC_ENABLED": "false",
                "SYNC_INTERVAL_SECONDS": "60",
                "SYNC_BATCH_SIZE": "30",
                "SYNC_TIMEOUT_SECONDS": "10",
                "HOST": "127.0.0.1",
                "PORT": "5000",
            }
        )
        from shared.infrastructure.database import db

        if not db.is_closed():
            db.close()
        from app import create_app
        from synchronization.infrastructure.repositories import (
            EdgeConfiguration,
            EdgeConfigurationRepository,
        )
        from telemetry.infrastructure.control_repository import EdgeControlRepository

        self.app = create_app()
        self.client = self.app.test_client()
        self.configurations = EdgeConfigurationRepository()
        self.controls = EdgeControlRepository()
        self.configuration = EdgeConfiguration(
            device_uid=DEVICE_UID,
            config_version=7,
            min_celsius=2.0,
            max_celsius=8.0,
            sustained_excursion_minutes=2,
            hysteresis_margin_celsius=1.0,
            missed_sync_windows_for_offline=3,
            grants_json=_grants_json(GRANT),
            door_open_light_threshold_percent=30,
            door_open_alert_minutes=3,
            light_debounce_seconds=5,
            calibration_offset_celsius=0.0,
        )
        self.configurations.save(self.configuration)
        self.configurations.save(
            EdgeConfiguration(
                device_uid=OTHER_DEVICE_UID,
                config_version=1,
                min_celsius=2.0,
                max_celsius=8.0,
                sustained_excursion_minutes=2,
                hysteresis_margin_celsius=1.0,
                missed_sync_windows_for_offline=3,
                grants_json=_grants_json(OTHER_GRANT),
            )
        )
        self.start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
        self.sequence = 0

    def tearDown(self):
        from shared.infrastructure.database import db

        if not db.is_closed():
            db.close()
        self._temporary_directory.cleanup()

    def post_reading(self, seconds: int, temperature: float = 5.0, humidity: float = 60.0,
                     light: int | None = 5, presence: bool | None = False,
                     presence_available: bool = True, sensor_valid: bool = True):
        self.sequence += 1
        captured_at = int((self.start + timedelta(seconds=seconds)).timestamp())
        response = self.client.post(
            "/edge/api/v1/readings",
            headers={"X-Device-Key": DEVICE_KEY},
            json={
                "deviceId": DEVICE_UID,
                "firmwareVersion": "2.0.0",
                "readingUid": f"{DEVICE_UID}-test-{self.sequence}",
                "temperature": temperature,
                "humidity": humidity,
                "lightLevel": light,
                "presence": presence,
                "presenceAvailable": presence_available,
                "sensorValid": sensor_valid,
                "sensorFailures": 0 if sensor_valid else 1,
                "sequence": self.sequence,
                "uptimeMs": seconds * 1000,
                "capturedAt": captured_at,
            },
        )
        self.assertIn(response.status_code, (200, 201), response.get_json())
        return response.get_json()

    def events(self, event_type: str):
        return self.controls.events_of_type(DEVICE_UID, event_type)

    def test_firmware_reading_returns_directives(self):
        body = self.post_reading(0)
        self.assertTrue(body["accepted"])
        self.assertFalse(body["alarmActive"])
        self.assertFalse(body["buzzerMuted"])
        self.assertFalse(body["signalTest"])
        self.assertEqual({"active": False}, body["maintenanceMode"])

    def test_sustained_excursion_opens_and_closes_with_hysteresis(self):
        for second in range(0, 121, 10):
            body = self.post_reading(second, temperature=11.0)
        self.assertTrue(body["alarmActive"])
        self.assertEqual(1, len(self.events("THERMAL_EXCURSION_DETECTED")))
        for second in range(130, 251, 10):
            body = self.post_reading(second, temperature=7.5)  # inside range, not past the margin
        self.assertTrue(body["alarmActive"])
        for second in range(260, 381, 10):
            body = self.post_reading(second, temperature=5.0)
        self.assertFalse(body["alarmActive"])
        self.assertEqual(1, len(self.events("THERMAL_EXCURSION_NORMALIZED")))

    def test_invalid_readings_open_sensor_fault_and_skip_thresholds(self):
        for second in range(0, 181, 10):
            body = self.post_reading(second, temperature=20.0, sensor_valid=False)
        self.assertFalse(body["alarmActive"], "invalid readings must not open an excursion")
        faults = self.events("SENSOR_FAULT_DETECTED")
        self.assertEqual(1, len(faults))
        self.assertEqual("INVALID_READINGS", faults[0].reason)
        for second in range(190, 220, 10):
            self.post_reading(second)
        cleared = self.events("SENSOR_FAULT_CLEARED")
        self.assertEqual(1, len(cleared))

    def test_frozen_value_with_changing_context_opens_sensor_fault(self):
        from telemetry.application.control_services import EdgeControlService

        original = EdgeControlService.FROZEN_READINGS
        EdgeControlService.FROZEN_READINGS = 4
        try:
            for index, second in enumerate(range(0, 60, 10)):
                self.post_reading(second, temperature=5.0, light=5 + index % 2)
            faults = self.events("SENSOR_FAULT_DETECTED")
            self.assertEqual(1, len(faults))
            self.assertEqual("FROZEN_VALUE", faults[0].reason)
            self.post_reading(60, temperature=5.0)
            self.assertEqual([], self.events("SENSOR_FAULT_CLEARED"))
            for second, temperature in ((70, 6.0), (80, 5.0), (90, 6.0)):
                self.post_reading(second, temperature=temperature)
            self.assertEqual(1, len(self.events("SENSOR_FAULT_CLEARED")))
        finally:
            EdgeControlService.FROZEN_READINGS = original

    def test_door_opening_limit_and_closing_carry_presence(self):
        self.post_reading(0, light=60, presence=False)
        self.assertEqual([], self.events("DOOR_OPENED"), "one reading is below the debounce")
        self.post_reading(10, light=60, presence=True)
        opened = self.events("DOOR_OPENED")
        self.assertEqual(1, len(opened))
        self.assertEqual(self.start, opened[0].occurred_at)
        self.post_reading(200, light=60)
        exceeded = self.events("DOOR_OPEN_LIMIT_EXCEEDED")
        self.assertEqual(1, len(exceeded))
        self.assertTrue(exceeded[0].presence_detected)
        self.assertFalse(exceeded[0].during_maintenance)
        self.post_reading(210, light=60)
        self.assertEqual(1, len(self.events("DOOR_OPEN_LIMIT_EXCEEDED")), "no duplicate notice")
        self.post_reading(220, light=5)
        closed = self.events("DOOR_CLOSED")
        self.assertEqual(1, len(closed))
        self.assertEqual(220, closed[0].duration_seconds)
        self.assertTrue(closed[0].presence_detected)

    def test_missing_presence_is_not_absence(self):
        self.post_reading(0, light=60, presence=None, presence_available=False)
        self.post_reading(10, light=60, presence=None, presence_available=False)
        self.post_reading(20, light=5)
        self.assertIsNone(self.events("DOOR_CLOSED")[0].presence_detected)

    def test_missing_light_level_never_closes_the_door(self):
        self.post_reading(0, light=60)
        self.post_reading(10, light=60)
        self.post_reading(20, light=None)
        self.assertEqual([], self.events("DOOR_CLOSED"))

    def open_excursion_at(self, temperature: float) -> int:
        """Keep a reading outside 2-8 C long enough to open the excursion; return the next second."""
        for second in range(0, 121, 10):
            body = self.post_reading(second, temperature=temperature)
        self.assertTrue(body["alarmActive"])
        return 130

    def test_new_band_containing_the_temperature_closes_the_open_excursion_at_once(self):
        from dataclasses import replace

        second = self.open_excursion_at(27.0)
        self.configurations.save(replace(self.configuration, config_version=8, max_celsius=30.0))

        body = self.post_reading(second, temperature=27.0)

        self.assertFalse(body["alarmActive"], "27 C is inside the new 2-30 C band")
        normalized = self.events("THERMAL_EXCURSION_NORMALIZED")
        self.assertEqual(1, len(normalized))
        self.assertEqual(27.0, normalized[0].peak_temperature_celsius)
        for later in range(second + 10, second + 131, 10):
            body = self.post_reading(later, temperature=27.0)
        self.assertFalse(body["alarmActive"])
        self.assertEqual(1, len(self.events("THERMAL_EXCURSION_DETECTED")))

    def test_new_band_still_excluding_the_temperature_keeps_the_excursion(self):
        from dataclasses import replace

        second = self.open_excursion_at(27.0)
        self.configurations.save(replace(self.configuration, config_version=8, max_celsius=20.0))

        body = self.post_reading(second, temperature=27.0)

        self.assertTrue(body["alarmActive"])
        self.assertEqual([], self.events("THERMAL_EXCURSION_NORMALIZED"))

    def test_other_configuration_changes_keep_the_sustained_recovery(self):
        from dataclasses import replace

        second = self.open_excursion_at(11.0)
        self.configurations.save(replace(self.configuration, config_version=8, grants_json=_grants_json(OTHER_GRANT)))

        body = self.post_reading(second, temperature=5.0)

        self.assertTrue(body["alarmActive"], "the band did not change, so recovery must be sustained")
        self.assertEqual([], self.events("THERMAL_EXCURSION_NORMALIZED"))

    def test_calibration_offset_drives_thresholds_and_keeps_raw_value(self):
        from dataclasses import replace

        from telemetry.infrastructure.models import TelemetrySampleModel

        self.configurations.save(replace(self.configuration, calibration_offset_celsius=-4.0))
        for second in range(0, 121, 10):
            body = self.post_reading(second, temperature=11.0)
        self.assertFalse(body["alarmActive"], "11 C calibrated by -4 C is inside 2-8 C")
        row = TelemetrySampleModel.select().order_by(TelemetrySampleModel.id.desc()).first()
        self.assertEqual(11.0, row.temperature)
        self.assertEqual(7.0, row.calibrated_temperature)
        self.assertEqual(7, row.applied_config_version)

    def test_button_window_marks_readings_and_safety_limit_cancels_it(self):
        from telemetry.infrastructure.models import TelemetrySampleModel

        response = self.client.post(
            "/edge/api/v1/button-events",
            headers={"X-Device-Key": DEVICE_KEY},
            json={
                "deviceId": DEVICE_UID,
                "pressType": "LONG",
                "eventUid": "button-1",
                "timestamp": 1,
                "capturedAt": 0,
                "uptimeMs": 1000,
            },
        )
        self.assertEqual("ACTIVATED", response.get_json()["feedback"])
        self.start = datetime.now(UTC).replace(microsecond=0)
        body = self.post_reading(0, temperature=10.0)
        self.assertTrue(body["maintenanceMode"]["active"])
        row = TelemetrySampleModel.select().order_by(TelemetrySampleModel.id.desc()).first()
        self.assertTrue(row.under_maintenance)
        body = self.post_reading(10, temperature=13.0)
        self.assertFalse(body["maintenanceMode"]["active"])
        self.assertTrue(body["alarmActive"], "safety limit opens the excursion at once")

    def test_fourth_button_window_is_rejected_and_reported(self):
        feedback = []
        for index in range(7):
            response = self.client.post(
                "/edge/api/v1/button-events",
                headers={"X-Device-Key": DEVICE_KEY},
                json={
                    "deviceId": DEVICE_UID,
                    "pressType": "LONG",
                    "eventUid": f"press-{index}",
                    "timestamp": index,
                    "capturedAt": 0,
                    "uptimeMs": index,
                },
            )
            feedback.append(response.get_json()["feedback"])
        self.assertEqual(
            ["ACTIVATED", "DEACTIVATED"] * 3 + ["REJECTED_DAILY_LIMIT"], feedback
        )
        self.assertEqual(1, len(self.events("MAINTENANCE_BUTTON_LIMIT_REACHED")))

    def test_local_status_requires_a_grant_for_the_equipment(self):
        self.post_reading(0, temperature=5.0, light=12, presence=True)
        missing = self.client.get("/edge/api/v1/devices/status")
        self.assertEqual(401, missing.status_code)
        invalid = self.client.get("/edge/api/v1/devices/status", headers={"X-Edge-Grant": "nope"})
        self.assertEqual(401, invalid.status_code)
        forbidden = self.client.get(
            f"/edge/api/v1/devices/status?deviceId={DEVICE_UID}",
            headers={"X-Edge-Grant": OTHER_GRANT},
        )
        self.assertEqual(403, forbidden.status_code)

        response = self.client.get("/edge/api/v1/devices/status", headers={"X-Edge-Grant": GRANT})
        self.assertEqual(200, response.status_code)
        body = response.get_json()
        self.assertEqual("PENDING", body["cloudSyncStatus"])
        self.assertEqual(1, len(body["devices"]))
        device = body["devices"][0]
        self.assertEqual(DEVICE_UID, device["deviceId"])
        self.assertEqual(5.0, device["lastReading"]["temperature"])
        self.assertTrue(device["lastReading"]["presence"])
        self.assertEqual(7, device["appliedConfigVersion"])
        self.assertGreaterEqual(device["pendingRecords"], 1)
        self.assertFalse(device["localExcursionOpen"])
        self.assertEqual({"active": False}, device["maintenanceMode"])

    def test_technician_command_with_other_equipment_grant_is_forbidden(self):
        response = self.client.post(
            "/edge/api/v1/buzzer/mute",
            headers={"X-Edge-Grant": OTHER_GRANT},
            json={"deviceId": DEVICE_UID, "commandUid": "mute-1", "muted": True},
        )
        self.assertEqual(403, response.status_code)

    def test_mute_lasts_until_the_excursion_closes(self):
        for second in range(0, 121, 10):
            self.post_reading(second, temperature=11.0)
        response = self.client.post(
            "/edge/api/v1/buzzer/mute",
            headers={"X-Edge-Grant": GRANT},
            json={"deviceId": DEVICE_UID, "commandUid": "mute-2", "muted": True},
        )
        self.assertEqual(200, response.status_code)
        body = self.post_reading(130, temperature=11.0)
        self.assertTrue(body["alarmActive"])
        self.assertTrue(body["buzzerMuted"])
        for second in range(140, 261, 10):
            body = self.post_reading(second, temperature=5.0)
        self.assertFalse(body["alarmActive"])
        self.assertFalse(body["buzzerMuted"])


    def test_new_band_excluding_a_steady_temperature_opens_the_excursion_at_once(self):
        from dataclasses import replace

        for second in range(0, 31, 10):
            body = self.post_reading(second, temperature=6.0)
        self.assertFalse(body["alarmActive"])
        self.configurations.save(replace(self.configuration, config_version=8, max_celsius=5.0))

        body = self.post_reading(40, temperature=6.0)

        self.assertTrue(body["alarmActive"], "6 C is outside the new 2-5 C band, no sustained wait")
        self.assertEqual(1, len(self.events("THERMAL_EXCURSION_DETECTED")))

    def test_button_window_opened_during_an_excursion_measures_the_safety_limit_from_there(self):
        self.start = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
        self.open_excursion_at(14.0)
        response = self.client.post(
            "/edge/api/v1/button-events",
            headers={"X-Device-Key": DEVICE_KEY},
            json={
                "deviceId": DEVICE_UID,
                "pressType": "LONG",
                "eventUid": "button-excursion",
                "timestamp": 1,
                "capturedAt": 0,
                "uptimeMs": 1000,
            },
        )
        self.assertEqual("ACTIVATED", response.get_json()["feedback"])

        body = self.post_reading(140, temperature=14.0)
        self.assertTrue(body["maintenanceMode"]["active"], "14 C is where the window started")
        body = self.post_reading(150, temperature=19.0)
        self.assertFalse(body["maintenanceMode"]["active"], "5 C further than at the press")

    def test_remote_maintenance_command_applies_once_and_replays(self):
        from telemetry.application.control_services import EdgeControlService

        service = self.app.extensions["edge_control_service"]
        self.assertIsInstance(service, EdgeControlService)
        first, first_replayed = service.apply_remote_command(DEVICE_UID, "cmd-1", "MAINTENANCE", True)
        again, replayed = service.apply_remote_command(DEVICE_UID, "cmd-1", "MAINTENANCE", True)

        self.assertTrue(first.applied)
        self.assertFalse(first_replayed)
        self.assertTrue(replayed)
        self.assertEqual(first.as_response(), again.as_response())
        self.assertEqual(1, len(self.events("MAINTENANCE_WINDOW_STARTED")))
        body = self.post_reading(0)
        self.assertEqual("APP", body["maintenanceMode"]["origin"])

    def test_remote_mute_needs_an_open_excursion(self):
        service = self.app.extensions["edge_control_service"]
        rejected, _ = service.apply_remote_command(DEVICE_UID, "mute-early", "BUZZER_MUTE", True)
        self.assertFalse(rejected.applied)
        self.assertIn("No excursion", rejected.detail)

        second = self.open_excursion_at(11.0)
        muted, _ = service.apply_remote_command(DEVICE_UID, "mute-late", "BUZZER_MUTE", True)
        self.assertTrue(muted.applied)
        body = self.post_reading(second, temperature=11.0)
        self.assertTrue(body["alarmActive"], "the board keeps showing the excursion")
        self.assertTrue(body["buzzerMuted"])

    def test_silent_board_is_reported_once_and_cleared_by_its_next_reading(self):
        service = self.app.extensions["edge_control_service"]
        self.post_reading(0)
        last_reading = self.start

        self.assertFalse(service.detect_link_lost(DEVICE_UID, last_reading + timedelta(seconds=29)))
        self.assertTrue(service.detect_link_lost(DEVICE_UID, last_reading + timedelta(seconds=30)))
        self.assertFalse(service.detect_link_lost(DEVICE_UID, last_reading + timedelta(seconds=60)))
        lost = self.events("DEVICE_LINK_LOST")
        self.assertEqual(1, len(lost))
        self.assertEqual(last_reading, lost[0].occurred_at.replace(tzinfo=UTC))

        self.post_reading(70)
        self.assertFalse(self.controls.get_state(DEVICE_UID).link_lost)

if __name__ == "__main__":
    unittest.main()
