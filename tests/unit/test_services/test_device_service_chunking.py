"""Unit tests for DeviceGetInfo chunking, JP error classification, and LX128B SmartApp polling."""
import json
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.panasonic_iot_tw.const import (
    DEVICE_STATUS_CODES,
    DEVICE_STATUS_CODES_BY_MODEL,
    DEVICE_TYPE_WASHING_MACHINE,
    WASHING_MACHINE_OFF_STATUS,
)
from custom_components.panasonic_iot_tw.exceptions import (
    PanasonicAPIError,
    PanasonicDeviceOffline,
    PanasonicDevicePoweredOff,
)
from custom_components.panasonic_iot_tw.services.api_client import ApiClient
from custom_components.panasonic_iot_tw.services.device_service import DeviceService
from custom_components.panasonic_iot_tw.services.smart_app import SmartApp


class _Fake417:
    status = 417

    def __init__(self, payload: dict):
        self._body = json.dumps(payload)

    async def json(self):
        return json.loads(self._body)

    async def text(self):
        return self._body


class _Fake417Session:
    def __init__(self, payload: dict):
        self._payload = payload

    async def request(self, *args, **kwargs):
        return _Fake417(self._payload)


class TestJPErrorClassification:
    """Verify DeviceJPInfo 417 responses map to the right exception types."""

    async def test_jp_powered_off_raises_powered_off_subclass(self):
        client = ApiClient(
            _Fake417Session({"State": "fail", "StateMsg": "503:DeviceJPInfo:aStatusCode"})
        )
        with pytest.raises(PanasonicDevicePoweredOff) as exc_info:
            await client.request("POST", "https://example.invalid/api", apply_delay=False)
        assert isinstance(exc_info.value, PanasonicDeviceOffline)

    async def test_jp_gateway_timeout_504_raises_offline_not_powered_off_or_login(self):
        client = ApiClient(
            _Fake417Session({"State": "fail", "StateMsg": "504:DeviceJPInfo:aStatusCode"})
        )
        with pytest.raises(PanasonicDeviceOffline) as exc_info:
            await client.request("POST", "https://example.invalid/api", apply_delay=False)
        assert not isinstance(exc_info.value, PanasonicDevicePoweredOff)

    async def test_jp_cmd_trans_result_raises_api_error_not_login_failure(self):
        client = ApiClient(
            _Fake417Session(
                {
                    "State": "fail",
                    "StateMsg": ":DeviceJPInfo:GetCmdTransResult(1b)failed(ExpectationFailed)",
                }
            )
        )
        with pytest.raises(PanasonicAPIError):
            await client.request("POST", "https://example.invalid/api", apply_delay=False)


class TestDeviceServiceChunking:
    """Verify DeviceService.get_device_status batches requests and isolates bad chunks."""

    def _make_service(self, request_mock):
        api_client = Mock()
        api_client.request = request_mock
        token_manager = Mock()
        token_manager.ensure_authenticated = AsyncMock()
        token_manager.get_device_auth_headers.return_value = {"cptoken": "t"}
        return DeviceService(api_client, token_manager)

    async def test_splits_commands_into_bounded_chunks_and_merges(self):
        seen_chunks = []

        async def fake_request(method, endpoint, headers=None, data=None, **kwargs):
            chunk = [c["CommandType"] for c in data[0]["CommandTypes"]]
            seen_chunks.append(chunk)
            return {
                "devices": [
                    {"Info": [{"CommandType": code, "status": f"v_{code}"} for code in chunk]}
                ]
            }

        service = self._make_service(AsyncMock(side_effect=fake_request))
        codes = [f"0x{i:02X}" for i in range(14)]
        result = await service.get_device_status(
            {"Auth": "a", "GWID": "g", "NickName": "Washer"},
            codes,
            chunk_size=6,
        )

        assert [len(c) for c in seen_chunks] == [6, 6, 2]
        assert len(result) == 14
        assert result["0x00"] == "v_0x00"
        assert result["0x0D"] == "v_0x0D"

    async def test_skips_single_rejected_chunk_and_keeps_other_chunks(self):
        async def fake_request(method, endpoint, headers=None, data=None, **kwargs):
            chunk = [c["CommandType"] for c in data[0]["CommandTypes"]]
            if "0x64" in chunk:
                raise PanasonicAPIError(":DeviceJPInfo:GetCmdTransResult(1b)failed")
            return {
                "devices": [
                    {"Info": [{"CommandType": code, "status": "1"} for code in chunk]}
                ]
            }

        service = self._make_service(AsyncMock(side_effect=fake_request))
        result = await service.get_device_status(
            {"Auth": "a", "GWID": "g", "NickName": "Washer"},
            ["0x50", "0x55", "0x64", "0x69", "0x71", "0x72"],
            chunk_size=2,
        )

        assert result == {"0x50": "1", "0x55": "1", "0x71": "1", "0x72": "1"}

    async def test_powered_off_on_first_chunk_propagates_and_stops_polling(self):
        request_mock = AsyncMock(
            side_effect=PanasonicDevicePoweredOff("503:DeviceJPInfo:aStatusCode")
        )
        service = self._make_service(request_mock)

        with pytest.raises(PanasonicDevicePoweredOff):
            await service.get_device_status(
                {"Auth": "a", "GWID": "g", "NickName": "Washer"},
                ["0x50", "0x55", "0x71", "0x72", "0x73", "0x74", "0x76"],
                chunk_size=4,
            )

        assert request_mock.await_count == 1

    async def test_send_wm_commands_posts_with_device_id_header_and_checks_state(self):
        request_mock = AsyncMock(return_value={"State": "success", "StateMsg": ""})
        service = self._make_service(request_mock)
        commands = [
            {"CommandType": 85, "Value": "0"},
            {"CommandType": 115, "Value": "1"},
            {"CommandType": 114, "Value": "512"},
            {"CommandType": 1, "Value": "1"},
        ]

        ok = await service.send_wm_commands(
            {"Auth": "a", "GWID": "g", "NickName": "Washer"},
            commands,
        )

        assert ok is True
        kwargs = request_mock.await_args.kwargs
        assert kwargs["method"] == "POST"
        assert kwargs["endpoint"].endswith("/WMSetCommands")
        assert kwargs["headers"]["deviceId"] == "1"
        assert kwargs["data"] == {"Smart": "0", "Commands": commands}

    async def test_send_wm_commands_returns_false_on_fail_state(self):
        request_mock = AsyncMock(return_value={"State": "fail", "StateMsg": "rejected"})
        service = self._make_service(request_mock)

        ok = await service.send_wm_commands(
            {"Auth": "a", "GWID": "g", "NickName": "Washer"},
            [{"CommandType": 1, "Value": "1"}],
        )

        assert ok is False


class TestSmartAppLX128BIntegration:
    """Verify SmartApp model-specific polling, powered-off state, and Other-only reports."""

    def _raw_lx128b(self):
        return {
            "Auth": "lx-auth-1",
            "GWID": "lx-gwid-1",
            "NickName": "洗衣機",
            "Model": "NA-LX128B",
            "ModelType": "LX128B",
            "DeviceType": str(DEVICE_TYPE_WASHING_MACHINE),
            "Online": True,
        }

    async def test_lx128b_uses_model_specific_status_codes_without_0x64(self):
        app = SmartApp(Mock(), "user", "pw")
        app._device_service.get_device_list = AsyncMock(return_value=[self._raw_lx128b()])
        app._device_service.get_device_status = AsyncMock(
            return_value={"0x50": "1", "0x55": "0", "0x74": "1"}
        )
        app._report_service.get_energy_data = AsyncMock(return_value={})
        app._report_service.get_co2_data = AsyncMock(return_value={})
        app._report_service.get_door_data = AsyncMock(return_value={})

        data = await app.get_device_with_info(DEVICE_STATUS_CODES)

        polled_codes = app._device_service.get_device_status.await_args.args[1]
        expected = [c for c, enabled in DEVICE_STATUS_CODES_BY_MODEL[(3, "LX128B")] if enabled]
        assert polled_codes == expected
        assert "0x64" not in polled_codes
        assert "0x41" in polled_codes
        assert data["lx-auth-1"]["available"] is True
        assert data["lx-auth-1"]["powered_off"] is False
        assert data["lx-auth-1"]["model_type"] == "LX128B"

        # Washer-only account fetches only the "Other" report (wash count), not Power/CO2.
        app._report_service.get_door_data.assert_awaited_once()
        app._report_service.get_energy_data.assert_not_awaited()
        app._report_service.get_co2_data.assert_not_awaited()

    async def test_lx128b_powered_off_sets_synthetic_off_status(self):
        app = SmartApp(Mock(), "user", "pw")
        app._device_service.get_device_list = AsyncMock(return_value=[self._raw_lx128b()])
        app._device_service.get_device_status = AsyncMock(
            side_effect=PanasonicDevicePoweredOff("503:DeviceJPInfo:aStatusCode")
        )
        app._report_service.get_door_data = AsyncMock(return_value={})

        data = await app.get_device_with_info(DEVICE_STATUS_CODES)

        washer = data["lx-auth-1"]
        assert washer["available"] is True
        assert washer["powered_off"] is True
        assert washer["status"] == {"0x50": WASHING_MACHINE_OFF_STATUS}
