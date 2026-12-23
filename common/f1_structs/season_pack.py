"""Wire field overrides for the F1 25 2026 Season Pack UDP format."""

from common.f1_structs.car_status import CAR_STATUS_DATA
from common.f1_structs.car_telemetry import CAR_TELEMETRY_DATA
from common.f1_structs.lap_positions import PACKET_LAP_POSITIONS_DATA
from common.f1_structs.lobby_info import LOBBY_INFO_DATA
from common.f1_structs.motion import CAR_MOTION_DATA
from common.f1_structs.participants import PARTICIPANT_DATA
from common.f1_structs.time_trial import TIME_TRIAL_DATA_SET

CAR_STATUS_2026 = {}
for field, encoding in CAR_STATUS_DATA.items():
    if field == "m_ersDeployedThisLap":
        CAR_STATUS_2026["m_ersHarvestLimitPerLap"] = "f"
    CAR_STATUS_2026[field] = encoding

CAR_TELEMETRY_2 = {
    "m_activeAeroMode": "B",
    "m_activeAeroAvailable": "B",
    "m_activeAeroActivationDistance": "H",
    "m_overtakeAvailable": "B",
    "m_overtakeActive": "B",
    "m_overtakeActivationDistance": "H",
    "m_2026Regulations": "B",
    "m_drivingWrongWay": "B",
}
AERO_ZONE = {"m_zoneStart": "f", "m_zoneEnd": "f"}

FIELDS_2026 = {
    "m_carMotionData": {
        **CAR_MOTION_DATA,
        "m_gForceLateral": "h",
        "m_gForceLongitudinal": "h",
        "m_gForceVertical": "h",
    },
    "m_participants": {
        **PARTICIPANT_DATA,
        "m_driverId": "H",
        "m_networkId": "H",
        "m_teamId": "H",
    },
    "m_carTelemetryData": {**CAR_TELEMETRY_DATA, "m_engineTemperature": "B"},
    "m_carStatusData": CAR_STATUS_2026,
    "m_lobbyPlayers": {**LOBBY_INFO_DATA, "m_teamId": "H"},
    "lap_positions": {**PACKET_LAP_POSITIONS_DATA, "m_positionForVehicleIdx": "1200B"},
}
TIME_TRIAL_DATA_2026 = {**TIME_TRIAL_DATA_SET, "m_teamId": "H"}
FIELDS_2026.update(dict.fromkeys(
    ("m_playerSessionBestDataSet", "m_personalBestDataSet", "m_rivalDataSet"),
    TIME_TRIAL_DATA_2026,
))
