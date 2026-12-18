"""Device data service - handles device information retrieval and command sending"""
import logging
from typing import Dict, List, Any

from .api_client import ApiClient
from .token_manager import TokenManager
from ..api_constants import API_ENDPOINTS, COMMANDS_PER_REQUEST
from ..base import ErrorHandler
from ..exceptions import (
    PanasonicAPIError,
    PanasonicDeviceOffline,
    PanasonicDevicePoweredOff,
    PanasonicLoginFailed,
    PanasonicTokenExpired,
    PanasonicRefreshTokenNotFound,
)

_LOGGER = logging.getLogger(__name__)


class DeviceService:
    """Device data service, responsible for device-related API operations"""
    
    def __init__(self, api_client: ApiClient, token_manager: TokenManager):
        """
        Initialize device service
        
        Args:
            api_client: API client instance
            token_manager: Token manager instance
        """
        self._api_client = api_client
        self._token_manager = token_manager
    
    async def get_device_list(self) -> List[Dict[str, Any]]:
        """
        Get device list
        
        Returns:
            Device list
        """
        _LOGGER.debug("Getting device list...")
        
        try:
            # Ensure authenticated
            await self._token_manager.ensure_authenticated()
            
            # Get authentication headers
            headers = self._token_manager.get_auth_headers()
            
            # Send request (use GET method, not POST)
            response = await self._api_client.request(
                method="GET",
                endpoint=API_ENDPOINTS["get_devices"],
                headers=headers
            )
            
            # Extract device list
            devices = response.get("GwList", [])
            
            # Update API client's device cache
            self._api_client.set_devices_cache(devices)

            _LOGGER.debug("Successfully retrieved %s devices", len(devices))
            return devices

        except (PanasonicLoginFailed, PanasonicTokenExpired, PanasonicRefreshTokenNotFound):
            # Authentication failures must propagate so the coordinator can
            # trigger re-authentication instead of masking them as UpdateFailed.
            raise
        except Exception as e:
            # Propagate: an empty list here used to be reported as a successful
            # poll with zero devices, which blanked every entity without a
            # reason in the log (seen with DNS timeouts, 2026-10-06).
            ErrorHandler.handle_coordinator_error(e, "get device list")
            raise
    
    async def get_device_status(
        self,
        device: Dict[str, Any],
        status_codes: List[str],
        chunk_size: int = COMMANDS_PER_REQUEST,
    ) -> Dict[str, Any]:
        """
        Get device status in bounded DeviceGetInfo batches.

        Args:
            device: Device information dictionary
            status_codes: Status code list
            chunk_size: Maximum command types per DeviceGetInfo request

        Returns:
            Device status dictionary

        Raises:
            PanasonicDevicePoweredOff: Propagated when a JP-bridged appliance
                answers 503:DeviceJPInfo:aStatusCode and no chunks succeeded, so
                callers can distinguish powered-off from a cloud outage.
        """
        device_id = device.get("Auth", "")
        device_name = device.get("NickName", "unknown device")

        if chunk_size < 1:
            chunk_size = len(status_codes) or 1

        try:
            # Ensure authenticated
            await self._token_manager.ensure_authenticated()

            # Get device authentication headers
            headers = self._token_manager.get_device_auth_headers(
                device_id=device_id,
                gwid=device.get("GWID")
            )
        except Exception as e:
            ErrorHandler.handle_api_error(e, "get device status", device_name)
            return {}

        status_dict: Dict[str, Any] = {}
        chunks = [
            status_codes[idx : idx + chunk_size]
            for idx in range(0, len(status_codes), chunk_size)
        ]

        for chunk in chunks:
            commands = {
                "CommandTypes": [{"CommandType": code} for code in chunk],
                "DeviceID": 1,
            }
            try:
                response = await self._api_client.request(
                    method="POST",
                    endpoint=API_ENDPOINTS["get_device_info"],
                    headers=headers,
                    data=[commands],
                )
            except PanasonicDevicePoweredOff:
                if not status_dict:
                    raise
                break
            except PanasonicAPIError as e:
                # A single rejected register chunk (e.g. JP GetCmdTransResult)
                # must not discard valid chunks from the same appliance.
                _LOGGER.warning(
                    "Skipping failed status chunk %s for %s: %s",
                    chunk,
                    device_name,
                    e,
                )
                continue
            except PanasonicDeviceOffline as e:
                ErrorHandler.handle_api_error(e, "get device status", device_name)
                break
            except Exception as e:
                ErrorHandler.handle_api_error(e, "get device status", device_name)
                break

            devices = response.get("devices", [])
            if devices:
                dev = devices[0]
                for info in dev.get("Info", []):
                    command_type = info.get("CommandType")
                    status = info.get("status")
                    if command_type and status is not None:
                        status_dict[command_type] = status

        return status_dict
    
    async def send_command(
        self, 
        device: Dict[str, Any], 
        command_type: str, 
        value: Any
    ) -> bool:
        """
        Send device command
        
        Args:
            device: Device information dictionary
            command_type: Command type
            value: Command value
            
        Returns:
            Whether sending was successful
        """
        device_id = device.get("Auth", "")
        device_name = device.get("NickName", "unknown device")
        
        _LOGGER.debug("Sending command to device %s: %s = %s", device_name, command_type, value)
        
        try:
            # Ensure authenticated
            await self._token_manager.ensure_authenticated()
            
            # Get device authentication headers
            headers = self._token_manager.get_device_auth_headers(
                device_id=device_id,
                gwid=device.get("GWID")
            )
            
            # Prepare command parameters (original API uses GET method and params)
            params = {
                "DeviceID": 1,
                "CommandType": command_type,
                "Value": value
            }
            
            # Send command (use GET method, not POST)
            await self._api_client.request(
                method="GET",
                endpoint=API_ENDPOINTS["set_command"],
                headers=headers,
                params=params
            )
            
            _LOGGER.debug("Device %s command sent successfully", device_name)
            return True
            
        except Exception as e:
            ErrorHandler.handle_api_error(e, "send device command", device_name)
            return False

    async def send_wm_commands(
        self,
        device: Dict[str, Any],
        commands: List[Dict[str, Any]],
        *,
        smart: str = "0",
    ) -> bool:
        """Send a batch washing-machine command payload via POST /api/WMSetCommands.

        JP-bridged washers (e.g. NA-LX128B) reject single GET DeviceSetCommand
        writes and require the full course/mode/dispenser/start bundle in one
        WMSetCommands POST with the lowercase ``deviceId`` header.
        """
        device_id = device.get("Auth", "")
        device_name = device.get("NickName", "unknown device")

        _LOGGER.debug(
            "Sending WMSetCommands to %s: smart=%s, commands=%s",
            device_name,
            smart,
            commands,
        )

        try:
            await self._token_manager.ensure_authenticated()

            headers = self._token_manager.get_device_auth_headers(
                device_id=device_id,
                gwid=device.get("GWID"),
            )
            headers["deviceId"] = "1"

            payload = {
                "Smart": smart,
                "Commands": commands,
            }

            response = await self._api_client.request(
                method="POST",
                endpoint=API_ENDPOINTS["wm_set_commands"],
                headers=headers,
                data=payload,
            )

            state = str(
                response.get("State", response.get("status", ""))
            ).lower()
            if state == "success":
                _LOGGER.debug("Device %s WMSetCommands sent successfully", device_name)
                return True

            _LOGGER.warning(
                "Device %s WMSetCommands failed (state=%s, msg=%s)",
                device_name,
                state,
                response.get("StateMsg", ""),
            )
            return False

        except Exception as e:
            ErrorHandler.handle_api_error(e, "send washing machine commands", device_name)
            return False
    
    async def get_device_info(self, device: Dict[str, Any]) -> Dict[str, Any]:
        """
        Get device detailed information

        Kept for future use; nothing calls it yet. Note that it posts to the
        UserGetInfo endpoint (account/report information), NOT DeviceGetInfo,
        which is the register-read endpoint used by get_device_status.

        Args:
            device: Device information dictionary

        Returns:
            Device detailed information
        """
        device_name = device.get("NickName", "unknown device")
        
        try:
            # Ensure authenticated
            await self._token_manager.ensure_authenticated()
            
            # Get device authentication headers
            headers = self._token_manager.get_device_auth_headers(
                device_id=device.get("Auth", ""),
                gwid=device.get("GWID")
            )
            
            # Send request
            response = await self._api_client.request(
                method="POST",
                endpoint=API_ENDPOINTS["get_info"],
                headers=headers,
                data={}
            )
            
            _LOGGER.debug("Device %s detailed information retrieved successfully", device_name)
            return response
            
        except Exception as e:
            ErrorHandler.handle_api_error(e, "get device detailed information", device_name)
            return {}