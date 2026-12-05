"""Flask application entry point for the IceTrack Edge Service."""

import atexit
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from flask import jsonify
from flask_openapi3 import Info, OpenAPI

from config import load_config
from iam.application.services import AuthApplicationService
from iam.infrastructure.repositories import DeviceRepository
from iam.interfaces.services import iam_api
from shared.interfaces.openapi import (
    API_KEY_SECURITY_SCHEMES,
    SYSTEM_TAG,
    StatusResponse,
)
from shared.infrastructure.database import configure_database, db, init_db
from synchronization.application.services import (
    EdgeSupervisionService,
    TelemetrySynchronizationService,
)
from synchronization.application.worker import SynchronizationWorker
from synchronization.infrastructure.cloud_gateway import IceTrackCloudGateway
from synchronization.infrastructure.repositories import SynchronizationRepository
from synchronization.infrastructure.repositories import (
    EdgeConfiguration,
    EdgeConfigurationRepository,
)
from synchronization.interfaces.services import synchronization_api
from telemetry.application.services import TelemetryApplicationService
from telemetry.application.control_services import EdgeControlService
from telemetry.application.status_services import DeviceStatusService
from telemetry.application.technician_services import TechnicianCommandService
from telemetry.integration.iam_anti_corruption_layer import IamAntiCorruptionLayer
from telemetry.infrastructure.repositories import TelemetryRepository
from telemetry.infrastructure.control_repository import EdgeControlRepository
from telemetry.interfaces.services import telemetry_api


def create_app() -> OpenAPI:
    """Create the application and prepare its shared infrastructure."""
    app = OpenAPI(
        __name__,
        info=Info(
            title="IceTrack Edge Service API",
            version="1.0.0",
            description=(
                "Local HTTP API between the ESP32, the Edge Service, and "
                "IceTrack cloud synchronization."
            ),
        ),
        security_schemes=API_KEY_SECURITY_SCHEMES,
        doc_prefix="/docs",
        doc_url="/openapi.json",
    )
    app.config.from_mapping(load_config(Path(__file__).resolve().parent))
    configure_database(app.config["DATABASE_PATH"])
    init_db()
    device_repository = DeviceRepository()
    device_repository.migrate_schema()
    telemetry_repository = TelemetryRepository()
    telemetry_repository.migrate_schema()
    synchronization_repository = SynchronizationRepository()
    synchronization_repository.migrate_schema()
    control_repository = EdgeControlRepository()
    control_repository.migrate_schema()
    iam_authentication_service = AuthApplicationService(device_repository)
    app.extensions["iam_authentication_service"] = iam_authentication_service
    app.extensions["telemetry_service"] = TelemetryApplicationService(
        IamAntiCorruptionLayer(iam_authentication_service), telemetry_repository
    )
    configuration_repository = EdgeConfigurationRepository()
    edge_control_service = EdgeControlService(
        control_repository, configuration_repository, telemetry_repository
    )
    app.extensions["edge_control_service"] = edge_control_service
    technician_command_service = TechnicianCommandService(
        configuration_repository, control_repository, edge_control_service
    )
    app.extensions["technician_command_service"] = technician_command_service
    app.extensions["device_status_service"] = DeviceStatusService(
        configuration_repository,
        control_repository,
        telemetry_repository,
        synchronization_repository,
        technician_command_service,
        app.config["SYNC_ENABLED"],
    )
    cloud_gateway = IceTrackCloudGateway(
        app.config["CLOUD_API_BASE_URL"],
        app.config["EDGE_DEVICE_API_KEY"],
        app.config["SYNC_TIMEOUT_SECONDS"],
    )
    synchronization_service = TelemetrySynchronizationService(
        synchronization_repository,
        configuration_repository,
        control_repository,
        cloud_gateway,
        app.config["SYNC_BATCH_SIZE"],
        app.config["SYNC_ENABLED"],
        app.config["EDGE_DEVICE_UID"],
    )
    app.extensions["telemetry_synchronization_service"] = synchronization_service
    app.extensions["edge_supervision_service"] = EdgeSupervisionService(
        cloud_gateway,
        edge_control_service,
        app.config["SYNC_ENABLED"],
        app.config["EDGE_DEVICE_UID"],
    )
    app.register_api(iam_api)
    app.register_api(telemetry_api)
    app.register_api(synchronization_api)

    # The ESP32 of this installation is accepted with the key the cloud issued for it, in every
    # environment; a rotated key replaces the stored one on the next start.
    if app.config["EDGE_DEVICE_UID"] and app.config["EDGE_DEVICE_API_KEY"]:
        iam_authentication_service.provision_configured_device(
            app.config["EDGE_DEVICE_UID"],
            app.config["EDGE_DEVICE_API_KEY"],
        )
    if app.config["SEED_EDGE_DEVICE"]:
        _seed_development_configuration(app, configuration_repository)

    @app.get(
        "/api/v1/status",
        tags=[SYSTEM_TAG],
        summary="Check Edge Service readiness",
        responses={200: StatusResponse},
    )
    def status() -> tuple[dict[str, str], int]:
        """Report that the Edge HTTP service is ready to receive requests."""
        return jsonify({"status": "ok"}), 200

    @app.teardown_appcontext
    def close_database(_exception: BaseException | None) -> None:
        if not db.is_closed():
            db.close()

    return app


def _seed_development_configuration(
    application: OpenAPI, configuration_repository: EdgeConfigurationRepository
) -> None:
    """Give a standalone development Edge a configuration until the cloud provides one.

    Without it the Edge cannot evaluate thresholds or authorize technician commands when
    synchronization is disabled. The seeded configuration (version 0) is rewritten on every
    start, so a recalibrated door threshold in the dotenv file applies after a restart; a
    configuration downloaded from the cloud (version 1 or higher) is never overwritten.
    """
    device_uid = application.config["EDGE_DEVICE_UID"]
    existing = configuration_repository.get(device_uid)
    if existing is not None and existing.config_version != 0:
        return
    grants: list[dict[str, str]] = []
    technician_grant = application.config["EDGE_SEED_TECHNICIAN_GRANT"]
    if technician_grant:
        grants.append(
            {
                "sha256": hashlib.sha256(technician_grant.encode("utf-8")).hexdigest(),
                "expires_at": (datetime.now(UTC) + timedelta(days=365))
                .isoformat()
                .replace("+00:00", "Z"),
            }
        )
    configuration_repository.save(
        EdgeConfiguration(
            device_uid=device_uid,
            config_version=0,
            min_celsius=application.config["EDGE_SEED_MIN_CELSIUS"],
            max_celsius=application.config["EDGE_SEED_MAX_CELSIUS"],
            sustained_excursion_minutes=application.config["EDGE_SEED_SUSTAINED_MINUTES"],
            hysteresis_margin_celsius=1.0,
            missed_sync_windows_for_offline=3,
            grants_json=json.dumps(grants, separators=(",", ":")),
            door_open_light_threshold_percent=application.config[
                "EDGE_SEED_DOOR_LIGHT_THRESHOLD_PERCENT"
            ],
        )
    )


app = create_app()


def start_background_services(application: OpenAPI) -> None:
    """Start the single Edge-process worker after application composition."""
    if not application.config["SYNC_ENABLED"]:
        return
    if "telemetry_synchronization_worker" in application.extensions:
        return
    synchronization_worker = SynchronizationWorker(
        application.extensions["telemetry_synchronization_service"],
        application.config["SYNC_INTERVAL_SECONDS"],
        application.config["CONFIG_POLL_INTERVAL_SECONDS"],
        application.extensions["edge_supervision_service"],
    )
    synchronization_worker.start()
    application.extensions["telemetry_synchronization_worker"] = synchronization_worker
    atexit.register(synchronization_worker.stop)


start_background_services(app)


if __name__ == "__main__":
    if app.config["APP_ENV"] != "development":
        raise RuntimeError("The built-in Flask server is development-only")
    app.run(
        debug=app.config["DEBUG"],
        host=app.config["HOST"],
        port=app.config["PORT"],
        use_reloader=False,
    )
