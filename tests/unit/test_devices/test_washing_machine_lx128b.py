"""Unit tests for JP-bridged washing machine (NA-LX128B) support."""
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfTime, UnitOfVolume
from homeassistant.exceptions import HomeAssistantError

from custom_components.panasonic_iot_tw.const import (
    DEVICE_TYPE_WASHING_MACHINE,
    WASHING_MACHINE_OFF_STATUS,
)
from custom_components.panasonic_iot_tw.devices.washing_machine import WashingMachineDevice


DEVICE_KEY = "lx128b-auth-key"
GWID = "lx128b-gwid"


def _make_device(status, *, available=True, powered_off=False, wash_count_report=None):
    coordinator = Mock()
    coordinator.last_update_success = True
    coordinator.data = {
        DEVICE_KEY: {
            "device_id": DEVICE_KEY,
            "gwid": GWID,
            "nickname": "洗衣機",
            "model": "NA-LX128B",
            "model_type": "LX128B",
            "device_type": DEVICE_TYPE_WASHING_MACHINE,
            "available": available,
            "powered_off": powered_off,
            "status": dict(status),
        }
    }
    smart_app = Mock()
    smart_app.get_device_wash_count_data.return_value = wash_count_report
    smart_app.set_wm_commands = AsyncMock(return_value=True)
    coordinator.smart_app = smart_app
    coordinator.async_request_refresh = AsyncMock()
    device_data = coordinator.data[DEVICE_KEY]
    device = WashingMachineDevice(coordinator, DEVICE_KEY, device_data)
    return device, coordinator


def _entities_by_key(entities):
    return {e.unique_id.removeprefix(f"{DEVICE_KEY}_"): e for e in entities}


# Live standby snapshot captured from NA-LX128B on 2026-12-16.
STANDBY_SNAPSHOT = {
    "0x50": "1",
    "0x55": "0",
    "0x54": "-1683.3",
    "0x41": "15555",
    "0x4F": "15555",
    "0x58": "0",
    "0x19": "0000",
    "0x74": "1",
    "0x71": "4097",
    "0x72": "512",
    "0x73": "1",
    "0x76": "12",
    "0x77": "10",
    "0x78": "10",
    "0x49": "0",
    "0x4C": "0",
    "0x01": "3",
    "0x20": "66",
}


class TestLX128BStandbySnapshot:
    """Verify decoding against the real NA-LX128B standby snapshot."""

    def test_standby_sensors_and_sentinels(self):
        device, coordinator = _make_device(
            STANDBY_SNAPSHOT,
            wash_count_report={"WM_WashTime_Total": 9},
        )
        sensors = _entities_by_key(device.get_sensor_entities(coordinator))

        assert sensors["operation_status"].native_value == "standby"
        assert sensors["cycle_message"].native_value == "standard"
        assert sensors["operation_mode"].native_value == "wash"

        # 15555 (0xFF hours + 0xFF min) and -1683.3 must resolve to None (unknown).
        assert sensors["washing_remaining_time"].native_value is None
        assert sensors["washing_remaining_time"].extra_state_attributes is None
        assert sensors["stage_remaining_time"].native_value is None
        assert sensors["schedule_remaining_time"].native_value is None
        assert sensors["current_stage"].native_value is None

        # Dispenser amounts & base doses.
        assert sensors["detergent_amount"].native_value == "normal"
        assert sensors["softener_amount"].native_value == "none"
        assert sensors["detergent_base_dose"].native_value == 12
        assert sensors["detergent_base_dose"].native_unit_of_measurement == UnitOfVolume.MILLILITERS
        assert sensors["softener_base_dose"].native_value == 10
        assert sensors["detergent2_base_dose"].native_value == 10

        # Panel error code "0000" -> no fault.
        assert sensors["error_code"].native_value is None
        assert sensors["error_code"].extra_state_attributes == {"raw_value": 0}

        # Monthly wash count from ReportService.
        assert sensors["monthly_wash_count"].native_value == 9
        assert sensors["monthly_wash_count"].state_class == SensorStateClass.TOTAL_INCREASING

        # Diagnostic raw registers.
        assert sensors["register_01"].native_value == 3
        assert sensors["register_20"].native_value == 66
        assert sensors["register_49"].native_value == 0
        assert sensors["register_4c"].native_value == 0

    def test_standby_three_tank_binary_sensors_and_remote_permission(self):
        device, coordinator = _make_device(STANDBY_SNAPSHOT)
        binary_sensors = _entities_by_key(device.get_binary_sensor_entities(coordinator))

        # 0x71 = 4097 (0x1001), 0x72 = 512 (detergent1=normal, softener=none):
        # tank 1 has detergent -> False; tank 2 empty -> True; softener slot disabled -> None.
        assert binary_sensors["detergent_low"].is_on is False
        assert binary_sensors["detergent2_low"].is_on is True
        assert binary_sensors["softener_low"].is_on is None
        assert binary_sensors["remote_control_allowed"].is_on is True

        # When softener is enabled in 0x72 (514 = det=2, soft=2), softener low warning activates.
        coordinator.data[DEVICE_KEY]["status"]["0x72"] = "514"
        assert binary_sensors["softener_low"].is_on is True


class TestLX128BRunningAndReserved:
    """Verify running, drying, and reservation states."""

    def test_running_cycle_stage_and_remaining_minutes(self):
        status = {
            **STANDBY_SNAPSHOT,
            "0x50": "2",   # running
            "0x55": "18",  # warm_standard (differs from Taiwan models where 18=custom)
            "0x73": "3",   # wash_dry
            "0x54": "6",   # drying
            "0x41": "75",  # 1h 15m remaining
            "0x4F": "15",  # 15m current stage remaining
        }
        device, coordinator = _make_device(status)
        sensors = _entities_by_key(device.get_sensor_entities(coordinator))

        assert sensors["operation_status"].native_value == "running"
        assert sensors["cycle_message"].native_value == "warm_standard"
        assert sensors["operation_mode"].native_value == "wash_dry"
        assert sensors["current_stage"].native_value == "drying"
        assert sensors["washing_remaining_time"].native_value == 75
        assert sensors["washing_remaining_time"].native_unit_of_measurement == UnitOfTime.MINUTES
        assert sensors["washing_remaining_time"].device_class == SensorDeviceClass.DURATION
        assert sensors["washing_remaining_time"].extra_state_attributes == {
            "formatted_time": "1小時15分鐘"
        }
        assert sensors["stage_remaining_time"].native_value == 15

    def test_reserved_schedule_remaining_time_is_gated(self):
        status = {
            **STANDBY_SNAPSHOT,
            "0x50": "3",    # reserved
            "0x58": "120",  # 120 minutes until finish
        }
        device, coordinator = _make_device(status)
        sensors = _entities_by_key(device.get_sensor_entities(coordinator))

        assert sensors["operation_status"].native_value == "reserved"
        assert sensors["schedule_remaining_time"].native_value == 120
        assert sensors["schedule_remaining_time"].extra_state_attributes == {
            "formatted_time": "2小時0分鐘"
        }


class TestLX128BPoweredOff:
    """When 503:DeviceJPInfo:aStatusCode arrives, show operation_status='off' cleanly."""

    def test_powered_off_keeps_entities_available_with_off_status(self):
        device, coordinator = _make_device(
            {"0x50": WASHING_MACHINE_OFF_STATUS},
            available=True,
            powered_off=True,
            wash_count_report={"WM_WashTime_Total": 9},
        )
        sensors = _entities_by_key(device.get_sensor_entities(coordinator))
        binary_sensors = _entities_by_key(device.get_binary_sensor_entities(coordinator))

        assert sensors["operation_status"].available is True
        assert sensors["operation_status"].native_value == "off"

        # Other live sensors stay available with unknown (None) state.
        assert sensors["washing_remaining_time"].available is True
        assert sensors["washing_remaining_time"].native_value is None
        assert sensors["current_stage"].available is True
        assert sensors["current_stage"].native_value is None

        # Monthly wash count still works while powered off.
        assert sensors["monthly_wash_count"].available is True
        assert sensors["monthly_wash_count"].native_value == 9

        # Binary sensors stay available with unknown (None) state while powered off.
        for key in ("detergent_low", "detergent2_low", "softener_low", "remote_control_allowed"):
            assert binary_sensors[key].available is True
            assert binary_sensors[key].is_on is None


class TestLX128BRemoteStartButtons:
    """Verify JP WMSetCommands remote-start buttons and safety gating."""

    def test_non_jp_washer_exposes_no_remote_start_buttons(self):
        coordinator = Mock()
        coordinator.last_update_success = True
        device_data = {
            "device_id": "tw-washer",
            "nickname": "台製洗衣機",
            "model": "NA-V170MDH",
            "model_type": "MDH",
            "device_type": DEVICE_TYPE_WASHING_MACHINE,
            "available": True,
            "status": {"0x50": "1", "0x74": "1"},
        }
        coordinator.data = {"tw-washer": device_data}
        device = WashingMachineDevice(coordinator, "tw-washer", device_data)
        assert device.get_button_entities(coordinator) == []

    def test_button_availability_requires_standby_and_remote_control(self):
        device, coordinator = _make_device(STANDBY_SNAPSHOT)
        buttons = _entities_by_key(device.get_button_entities(coordinator))
        assert set(buttons) == {"start_wash", "start_wash_dry"}

        # Standby + remote_control_allowed=1 -> available.
        assert buttons["start_wash"].available is True
        assert buttons["start_wash_dry"].available is True

        # Remote control disabled -> unavailable.
        coordinator.data[DEVICE_KEY]["status"]["0x74"] = "0"
        assert buttons["start_wash"].available is False
        assert buttons["start_wash_dry"].available is False

        # Running -> unavailable even if 0x74 is still 1.
        coordinator.data[DEVICE_KEY]["status"]["0x74"] = "1"
        coordinator.data[DEVICE_KEY]["status"]["0x50"] = "2"
        assert buttons["start_wash"].available is False

        # Powered off -> unavailable.
        coordinator.data[DEVICE_KEY]["powered_off"] = True
        coordinator.data[DEVICE_KEY]["status"]["0x50"] = WASHING_MACHINE_OFF_STATUS
        assert buttons["start_wash"].available is False

    async def test_start_wash_sends_exact_wm_set_commands_bundle(self):
        device, coordinator = _make_device({**STANDBY_SNAPSHOT, "0x72": "514"})
        buttons = _entities_by_key(device.get_button_entities(coordinator))

        await buttons["start_wash"].async_press()

        coordinator.smart_app.set_wm_commands.assert_awaited_once_with(
            DEVICE_KEY,
            [
                {"CommandType": 85, "Value": "0"},
                {"CommandType": 115, "Value": "1"},
                {"CommandType": 114, "Value": "514"},
                {"CommandType": 1, "Value": "1"},
            ],
        )
        coordinator.async_request_refresh.assert_awaited_once()

    async def test_start_wash_dry_sends_mode_3_and_falls_back_when_dispenser_sentinel(self):
        device, coordinator = _make_device({**STANDBY_SNAPSHOT, "0x72": "-1683.3"})
        buttons = _entities_by_key(device.get_button_entities(coordinator))

        await buttons["start_wash_dry"].async_press()

        coordinator.smart_app.set_wm_commands.assert_awaited_once_with(
            DEVICE_KEY,
            [
                {"CommandType": 85, "Value": "0"},
                {"CommandType": 115, "Value": "3"},
                {"CommandType": 114, "Value": "512"},
                {"CommandType": 1, "Value": "1"},
            ],
        )
        coordinator.async_request_refresh.assert_awaited_once()

    async def test_press_rejected_when_not_in_remote_standby(self):
        device, coordinator = _make_device({**STANDBY_SNAPSHOT, "0x74": "0"})
        buttons = _entities_by_key(device.get_button_entities(coordinator))

        with pytest.raises(HomeAssistantError):
            await buttons["start_wash"].async_press()
        coordinator.smart_app.set_wm_commands.assert_not_awaited()

    async def test_press_raises_when_cloud_rejects_command(self):
        device, coordinator = _make_device(STANDBY_SNAPSHOT)
        coordinator.smart_app.set_wm_commands.return_value = False
        buttons = _entities_by_key(device.get_button_entities(coordinator))

        with pytest.raises(HomeAssistantError):
            await buttons["start_wash_dry"].async_press()
        coordinator.async_request_refresh.assert_not_awaited()
