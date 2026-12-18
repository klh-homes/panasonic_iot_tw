"""Washing machine device logic for Panasonic IoT TW integration."""
import logging
from typing import List, Optional

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfTime, UnitOfVolume

from ..base import BaseDevice, value_processors
from ..const import (
    DISPENSER_AMOUNT_LEVELS,
    WASHING_MACHINE_AVAILABLE_STATUS,
    WASHING_MACHINE_AVAILABLE_CYCLES,
    WASHING_MACHINE_AVAILABLE_PHASES,
    WASHING_MACHINE_JP_AVAILABLE_CYCLES,
    WASHING_MACHINE_JP_AVAILABLE_MODES,
    WASHING_MACHINE_JP_AVAILABLE_STAGES,
    WASHING_MACHINE_JP_AVAILABLE_STATUS,
    WASHING_MACHINE_JP_MODEL_TYPES,
)

_LOGGER = logging.getLogger(__name__)


class WashingMachineDevice(BaseDevice):
    """Washing machine device logic."""

    # Device registers, ordered by command type. const.py's
    # DEVICE_STATUS_CODES decides which of them are polled.
    WASHING_REMAINING_TIME_COMMAND = "0x13"   # Washing remaining time (0-599 min)   Sensor
    SCHEDULE_REMAINING_TIME_COMMAND = "0x15"  # Reservation remaining time (0-24 h)  Sensor
    ERROR_CODE_COMMAND = "0x19"               # Panel error code, 0 = no fault       Sensor
    ENGINEERING_INFO_COMMAND = "0x34"         # Stage bits 128/64/32/16              4x BinarySensor

    # Also gates the remaining-time sensors: they report nothing while idle,
    # because the register keeps the last programme's duration.
    OPERATION_STATUS_COMMAND = "0x50"         # Operation status, 8 = fault          Sensor

    CYCLE_MESSAGE_COMMAND = "0x55"            # Selected programme                   Sensor

    # Auto-dispenser state. Absent from the cloud's CommandList; the two flag
    # bytes track the tanks behind the vendor app's "please refill detergent"
    # and "please refill softener" notifications. The app splits the word into
    # two hex bytes and warns when a byte reads 1 (high byte = detergent,
    # low byte = softener), so 0x0101 means both tanks are low.
    # Evidence for the detergent byte: 0x0100 stayed set across three separate
    # low-detergent events (idle and running alike) and cleared the moment the
    # tank was refilled, including at an identical cycle stage (0x34=16),
    # which rules out the value merely following the programme. The softener
    # byte has not been observed low yet.
    DISPENSER_COMMAND = "0x71"                # Dispenser flags                      BinarySensor
    DETERGENT_LOW_BIT = 0x0100
    DETERGENT2_LOW_BIT = 0x1000               # Third dispenser tank (LX128B)
    SOFTENER_LOW_BIT = 0x0001

    # Dispenser amounts. The two warnings above only mean something while the
    # matching slot is in use: the vendor app hides a tank's warning unless its
    # amount here is non-zero, so a machine that never uses a slot keeps that
    # warning byte at 0 forever. Gating on this keeps the sensors from claiming
    # a tank is fine when the tank is simply not in use.
    DISPENSER_SETTING_COMMAND = "0x72"        # Dispenser amounts                    Sensor
    OPERATION_MODE_COMMAND = "0x73"           # Operation mode (LX128B: wash/wash_dry)
    REMOTE_CONTROL_COMMAND = "0x74"           # Remote control allowed               BinarySensor

    # JP-bridged washer (e.g. NA-LX128B) specific registers verified live
    # against the appliance on 2026-12-16.
    JP_WASHING_REMAINING_TIME_COMMAND = "0x41"
    JP_STAGE_REMAINING_TIME_COMMAND = "0x4F"
    JP_STAGE_COMMAND = "0x54"
    JP_SCHEDULE_REMAINING_TIME_COMMAND = "0x58"
    JP_DRYING_TIME_COMMAND = "0x49"
    JP_DRYING_METHOD_COMMAND = "0x4C"
    JP_DETERGENT_BASE_DOSE_COMMAND = "0x76"
    JP_SOFTENER_BASE_DOSE_COMMAND = "0x77"
    JP_DETERGENT2_BASE_DOSE_COMMAND = "0x78"

    # Operation status (0x50) values for which a remaining time is meaningful
    STANDBY_STATUS = 1
    RUNNING_STATUS = 2
    REMAINING_TIME_STATUSES = {1, 2, 3, 4}     # standby / running / reserved
    RESERVED_STATUSES = {3, 4}                 # reservation pending
    FINISHED_STATUS = 5                        # programme complete

    # JP WMSetCommands batch write command IDs (verified live on NA-LX128B).
    JP_WM_CMD_START = 1       # 0x01: "1" = start operation immediately
    JP_WM_CMD_CYCLE = 85      # 0x55: "0" = standard course
    JP_WM_CMD_DISPENSER = 114 # 0x72: auto-dispenser setting (e.g. "512")
    JP_WM_CMD_MODE = 115      # 0x73: "1" = wash, "2" = dry, "3" = wash_dry
    JP_WM_DEFAULT_CYCLE = "0"
    JP_WM_DEFAULT_DISPENSER = "512"
    JP_WM_MODE_WASH = "1"
    JP_WM_MODE_WASH_DRY = "3"

    @property
    def _is_jp_washer(self) -> bool:
        """Return True if this washer uses the JP-bridged (DeviceJPInfo) register map."""
        return self._device_data.get("model_type", "") in WASHING_MACHINE_JP_MODEL_TYPES

    @property
    def washing_remaining_time(self) -> Optional[int]:
        """Return washing remaining time in minutes."""
        return self.get_int_status(self.WASHING_REMAINING_TIME_COMMAND)

    @property
    def schedule_remaining_time(self) -> Optional[int]:
        """Return schedule remaining time in hours."""
        return self.get_int_status(self.SCHEDULE_REMAINING_TIME_COMMAND)

    @property
    def operation_status(self) -> Optional[int]:
        """Return current operation status."""
        return self.get_int_status(self.OPERATION_STATUS_COMMAND)

    @property
    def cycle_message(self) -> Optional[int]:
        """Return current cycle message."""
        return self.get_int_status(self.CYCLE_MESSAGE_COMMAND)

    @property
    def is_remote_control_allowed(self) -> bool:
        """Return if remote control is allowed."""
        return self.get_boolean_status(self.REMOTE_CONTROL_COMMAND)
    
    def get_sensor_entities(self, coordinator) -> List:
        """Return sensor entities for washing machine."""
        if self._is_jp_washer:
            return self._get_jp_sensor_entities(coordinator)
        return [
            # Time sensors with formatting
            self._create_sensor(
                coordinator,
                command_type=self.WASHING_REMAINING_TIME_COMMAND,
                name="洗衣殘時間",
                sensor_key="washing_remaining_time",
                device_class=SensorDeviceClass.DURATION,
                unit=UnitOfTime.MINUTES,
                value_processor=value_processors.safe_int,
                extra_state_processor=value_processors.create_time_formatter("minutes"),
                gate_command=self.OPERATION_STATUS_COMMAND,
                gate_allowed=self.REMAINING_TIME_STATUSES,
                translation_key="washing_machine_washing_remaining_time"
            ),
            self._create_sensor(
                coordinator,
                command_type=self.SCHEDULE_REMAINING_TIME_COMMAND,
                name="預約殘時間",
                sensor_key="schedule_remaining_time",
                device_class=SensorDeviceClass.DURATION,
                unit=UnitOfTime.HOURS,
                value_processor=value_processors.safe_int,
                extra_state_processor=value_processors.create_time_formatter("hours"),
                gate_command=self.OPERATION_STATUS_COMMAND,
                gate_allowed=self.RESERVED_STATUSES,
                translation_key="washing_machine_schedule_remaining_time"
            ),
            # Status sensors with mapping
            self._create_sensor(
                coordinator,
                command_type=self.OPERATION_STATUS_COMMAND,
                name="運轉情報",
                sensor_key="operation_status",
                device_class=SensorDeviceClass.ENUM,
                options=list(dict.fromkeys(WASHING_MACHINE_AVAILABLE_STATUS.values())),
                value_processor=value_processors.create_status_mapping_processor(WASHING_MACHINE_AVAILABLE_STATUS),
                translation_key="washing_machine_operation_status"
            ),
            self._create_sensor(
                coordinator,
                command_type=self.CYCLE_MESSAGE_COMMAND,
                name="行程別訊息",
                sensor_key="cycle_message",
                device_class=SensorDeviceClass.ENUM,
                options=list(dict.fromkeys(WASHING_MACHINE_AVAILABLE_CYCLES.values())),
                value_processor=value_processors.create_status_mapping_processor(WASHING_MACHINE_AVAILABLE_CYCLES),
                translation_key="washing_machine_cycle_message"
            ),
            # Which phase is running right now. Gated on the operation status:
            # while the machine sits idle the register still holds the whole
            # programme's bits, and reading a phase out of it would be wrong.
            self._create_sensor(
                coordinator,
                command_type=self.ENGINEERING_INFO_COMMAND,
                name="目前階段",
                sensor_key="current_stage",
                device_class=SensorDeviceClass.ENUM,
                options=list(WASHING_MACHINE_AVAILABLE_PHASES.values()) + ["finished"],
                value_processor=value_processors.create_pending_phase_processor(
                    WASHING_MACHINE_AVAILABLE_PHASES
                ),
                gate_command=self.OPERATION_STATUS_COMMAND,
                gate_allowed=(self.RUNNING_STATUS, self.FINISHED_STATUS),
                translation_key="washing_machine_current_stage"
            ),
            # How much each dispenser slot is set to dispense. The word is the
            # sum of the app's two amounts, so the detergent side sits in the
            # high byte and the softener side in the low nibble; both are levels
            # (無/較少/標準/較多) rather than volumes.
            self._create_sensor(
                coordinator,
                command_type=self.DISPENSER_SETTING_COMMAND,
                name="洗劑投入量",
                sensor_key="detergent_amount",
                device_class=SensorDeviceClass.ENUM,
                options=list(DISPENSER_AMOUNT_LEVELS.values()),
                value_processor=value_processors.create_level_processor(
                    value_processors.dispenser_detergent_level, DISPENSER_AMOUNT_LEVELS
                ),
                translation_key="washing_machine_detergent_amount"
            ),
            self._create_sensor(
                coordinator,
                command_type=self.DISPENSER_SETTING_COMMAND,
                name="柔軟劑投入量",
                sensor_key="softener_amount",
                device_class=SensorDeviceClass.ENUM,
                options=list(DISPENSER_AMOUNT_LEVELS.values()),
                value_processor=value_processors.create_level_processor(
                    value_processors.dispenser_softener_level, DISPENSER_AMOUNT_LEVELS
                ),
                translation_key="washing_machine_softener_amount"
            ),
            # Undecoded dispenser-area registers, recorded so a future
            # "softener low" or maintenance alert can be traced to a bit.
            # 0x71 next to them is the confirmed detergent flag.
            self._create_sensor(
                coordinator,
                command_type=self.DISPENSER_SETTING_COMMAND,
                name="暫存器 0x72",
                sensor_key="register_72",
                value_processor=value_processors.raw_register_word,
                extra_state_processor=value_processors.process_status_flag_bits,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_register_72"
            ),
            self._create_sensor(
                coordinator,
                command_type="0x73",
                name="暫存器 0x73",
                sensor_key="register_73",
                value_processor=value_processors.raw_register_word,
                extra_state_processor=value_processors.process_status_flag_bits,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_register_73"
            ),
            self._create_sensor(
                coordinator,
                command_type="0x75",
                name="暫存器 0x75",
                sensor_key="register_75",
                value_processor=value_processors.raw_register_word,
                extra_state_processor=value_processors.process_status_flag_bits,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_register_75"
            ),
            self._create_sensor(
                coordinator,
                command_type=self.ERROR_CODE_COMMAND,
                name="錯誤代碼",
                sensor_key="error_code",
                value_processor=value_processors.process_error_code,
                extra_state_processor=value_processors.process_error_code_attributes,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_error_code"
            ),
        ]
    
    def get_binary_sensor_entities(self, coordinator) -> List:
        """Return binary sensor entities for washing machine."""
        if self._is_jp_washer:
            return self._get_jp_binary_sensor_entities(coordinator)
        return [
            # Engineering info 0x34 marks the phases that have NOT finished
            # yet, so these report the phase being run right now instead of
            # testing their own bit (which stayed set for the whole programme
            # and made every phase look active at once). Gated on the
            # operation status for the same reason as the stage sensor.
            self._create_binary_sensor(
                coordinator,
                command_type=self.ENGINEERING_INFO_COMMAND,
                name="進行中 - 預洗",
                sensor_key="prewash_status",
                device_class=BinarySensorDeviceClass.RUNNING,
                value_processor=value_processors.create_current_phase_matcher(
                    WASHING_MACHINE_AVAILABLE_PHASES, "prewash"
                ),
                gate_command=self.OPERATION_STATUS_COMMAND,
                gate_allowed=(self.RUNNING_STATUS, self.FINISHED_STATUS),
                translation_key="washing_machine_prewash_status",
                entity_registry_enabled_default=False
            ),
            self._create_binary_sensor(
                coordinator,
                command_type=self.ENGINEERING_INFO_COMMAND,
                name="進行中 - 洗衣",
                sensor_key="washing_status",
                device_class=BinarySensorDeviceClass.RUNNING,
                value_processor=value_processors.create_current_phase_matcher(
                    WASHING_MACHINE_AVAILABLE_PHASES, "washing"
                ),
                gate_command=self.OPERATION_STATUS_COMMAND,
                gate_allowed=(self.RUNNING_STATUS, self.FINISHED_STATUS),
                translation_key="washing_machine_washing_status",
                entity_registry_enabled_default=False
            ),
            self._create_binary_sensor(
                coordinator,
                command_type=self.ENGINEERING_INFO_COMMAND,
                name="進行中 - 洗清",
                sensor_key="rinsing_status",
                device_class=BinarySensorDeviceClass.RUNNING,
                value_processor=value_processors.create_current_phase_matcher(
                    WASHING_MACHINE_AVAILABLE_PHASES, "rinsing"
                ),
                gate_command=self.OPERATION_STATUS_COMMAND,
                gate_allowed=(self.RUNNING_STATUS, self.FINISHED_STATUS),
                translation_key="washing_machine_rinsing_status",
                entity_registry_enabled_default=False
            ),
            self._create_binary_sensor(
                coordinator,
                command_type=self.ENGINEERING_INFO_COMMAND,
                name="進行中 - 脫水",
                sensor_key="spinning_status",
                device_class=BinarySensorDeviceClass.RUNNING,
                value_processor=value_processors.create_current_phase_matcher(
                    WASHING_MACHINE_AVAILABLE_PHASES, "spinning"
                ),
                gate_command=self.OPERATION_STATUS_COMMAND,
                gate_allowed=(self.RUNNING_STATUS, self.FINISHED_STATUS),
                translation_key="washing_machine_spinning_status",
                entity_registry_enabled_default=False
            ),
            # Detergent tank low (high byte of the dispenser register). Silent
            # while the detergent slot is not in use.
            self._create_binary_sensor(
                coordinator,
                command_type=self.DISPENSER_COMMAND,
                name="洗衣劑不足",
                sensor_key="detergent_low",
                device_class=BinarySensorDeviceClass.PROBLEM,
                bit_mask=self.DETERGENT_LOW_BIT,
                gate_command=self.DISPENSER_SETTING_COMMAND,
                gate_when=value_processors.dispenser_has_detergent,
                translation_key="washing_machine_detergent_low"
            ),
            # Softener tank low (low byte of the same register, which the app
            # decodes as a second warning flag; 0x0101 = both tanks low).
            # Silent while the softener slot is not in use, which is how the
            # vendor app behaves too.
            self._create_binary_sensor(
                coordinator,
                command_type=self.DISPENSER_COMMAND,
                name="柔軟劑不足",
                sensor_key="softener_low",
                device_class=BinarySensorDeviceClass.PROBLEM,
                bit_mask=self.SOFTENER_LOW_BIT,
                gate_command=self.DISPENSER_SETTING_COMMAND,
                gate_when=value_processors.dispenser_has_softener,
                translation_key="washing_machine_softener_low"
            ),
            # Remote control allowance
            self._create_binary_sensor(
                coordinator,
                command_type=self.REMOTE_CONTROL_COMMAND,
                name="遠端控制允許",
                sensor_key="remote_control_allowed",
                value_processor=value_processors.process_remote_control,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_remote_control_allowed"
            )
        ]

    def _get_jp_sensor_entities(self, coordinator) -> List:
        """Return sensor entities for JP-bridged washers (e.g. NA-LX128B)."""
        sensors = [
            # Remaining time sensors (0x41 / 0x4F / 0x58). DeviceJPInfo reports
            # 15555 (255h 255m) when idle and -1683.3 when unavailable.
            self._create_sensor(
                coordinator,
                command_type=self.JP_WASHING_REMAINING_TIME_COMMAND,
                name="洗衣殘時間",
                sensor_key="washing_remaining_time",
                device_class=SensorDeviceClass.DURATION,
                unit=UnitOfTime.MINUTES,
                value_processor=value_processors.jp_remaining_minutes,
                extra_state_processor=value_processors.create_jp_time_formatter("minutes"),
                gate_command=self.OPERATION_STATUS_COMMAND,
                gate_allowed=self.REMAINING_TIME_STATUSES,
                translation_key="washing_machine_washing_remaining_time"
            ),
            self._create_sensor(
                coordinator,
                command_type=self.JP_STAGE_REMAINING_TIME_COMMAND,
                name="目前階段剩餘時間",
                sensor_key="stage_remaining_time",
                device_class=SensorDeviceClass.DURATION,
                unit=UnitOfTime.MINUTES,
                value_processor=value_processors.jp_remaining_minutes,
                extra_state_processor=value_processors.create_jp_time_formatter("minutes"),
                gate_command=self.OPERATION_STATUS_COMMAND,
                gate_allowed=self.REMAINING_TIME_STATUSES,
                translation_key="washing_machine_stage_remaining_time"
            ),
            self._create_sensor(
                coordinator,
                command_type=self.JP_SCHEDULE_REMAINING_TIME_COMMAND,
                name="預約殘時間",
                sensor_key="schedule_remaining_time",
                device_class=SensorDeviceClass.DURATION,
                unit=UnitOfTime.MINUTES,
                value_processor=value_processors.jp_remaining_minutes,
                extra_state_processor=value_processors.create_jp_time_formatter("minutes"),
                gate_command=self.OPERATION_STATUS_COMMAND,
                gate_allowed=self.RESERVED_STATUSES,
                translation_key="washing_machine_schedule_remaining_time"
            ),
            # Operation status includes synthetic "off" when powered off
            # (503:DeviceJPInfo:aStatusCode).
            self._create_sensor(
                coordinator,
                command_type=self.OPERATION_STATUS_COMMAND,
                name="運轉情報",
                sensor_key="operation_status",
                device_class=SensorDeviceClass.ENUM,
                options=list(dict.fromkeys(WASHING_MACHINE_JP_AVAILABLE_STATUS.values())),
                value_processor=value_processors.create_status_mapping_processor(
                    WASHING_MACHINE_JP_AVAILABLE_STATUS
                ),
                translation_key="washing_machine_operation_status"
            ),
            # JP 14-cycle table verified against NA-LX128B CommandList.
            self._create_sensor(
                coordinator,
                command_type=self.CYCLE_MESSAGE_COMMAND,
                name="行程別訊息",
                sensor_key="cycle_message",
                device_class=SensorDeviceClass.ENUM,
                options=list(dict.fromkeys(WASHING_MACHINE_JP_AVAILABLE_CYCLES.values())),
                value_processor=value_processors.create_status_mapping_processor(
                    WASHING_MACHINE_JP_AVAILABLE_CYCLES
                ),
                translation_key="washing_machine_jp_cycle_message"
            ),
            # Operation mode (0x73): wash / dry / wash_dry.
            self._create_sensor(
                coordinator,
                command_type=self.OPERATION_MODE_COMMAND,
                name="運轉模式",
                sensor_key="operation_mode",
                device_class=SensorDeviceClass.ENUM,
                options=list(dict.fromkeys(WASHING_MACHINE_JP_AVAILABLE_MODES.values())),
                value_processor=value_processors.create_status_mapping_processor(
                    WASHING_MACHINE_JP_AVAILABLE_MODES
                ),
                translation_key="washing_machine_operation_mode"
            ),
            # Engineering stage enum (0x54). Returns -1683.3 while idle.
            self._create_sensor(
                coordinator,
                command_type=self.JP_STAGE_COMMAND,
                name="目前階段",
                sensor_key="current_stage",
                device_class=SensorDeviceClass.ENUM,
                options=list(dict.fromkeys(WASHING_MACHINE_JP_AVAILABLE_STAGES.values())),
                value_processor=value_processors.create_status_mapping_processor(
                    WASHING_MACHINE_JP_AVAILABLE_STAGES
                ),
                gate_command=self.OPERATION_STATUS_COMMAND,
                gate_allowed=(self.RUNNING_STATUS,),
                translation_key="washing_machine_jp_current_stage"
            ),
            # Auto-dispenser levels (0x72).
            self._create_sensor(
                coordinator,
                command_type=self.DISPENSER_SETTING_COMMAND,
                name="洗劑投入量",
                sensor_key="detergent_amount",
                device_class=SensorDeviceClass.ENUM,
                options=list(DISPENSER_AMOUNT_LEVELS.values()),
                value_processor=value_processors.create_level_processor(
                    value_processors.dispenser_detergent_level, DISPENSER_AMOUNT_LEVELS
                ),
                translation_key="washing_machine_detergent_amount"
            ),
            self._create_sensor(
                coordinator,
                command_type=self.DISPENSER_SETTING_COMMAND,
                name="柔軟劑投入量",
                sensor_key="softener_amount",
                device_class=SensorDeviceClass.ENUM,
                options=list(DISPENSER_AMOUNT_LEVELS.values()),
                value_processor=value_processors.create_level_processor(
                    value_processors.dispenser_softener_level, DISPENSER_AMOUNT_LEVELS
                ),
                translation_key="washing_machine_softener_amount"
            ),
            # Base dispenser dose settings per 30L (0x76/0x77/0x78 in mL).
            self._create_sensor(
                coordinator,
                command_type=self.JP_DETERGENT_BASE_DOSE_COMMAND,
                name="洗劑1基準量",
                sensor_key="detergent_base_dose",
                unit=UnitOfVolume.MILLILITERS,
                value_processor=value_processors.jp_safe_int,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_detergent_base_dose"
            ),
            self._create_sensor(
                coordinator,
                command_type=self.JP_SOFTENER_BASE_DOSE_COMMAND,
                name="柔軟劑基準量",
                sensor_key="softener_base_dose",
                unit=UnitOfVolume.MILLILITERS,
                value_processor=value_processors.jp_safe_int,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_softener_base_dose"
            ),
            self._create_sensor(
                coordinator,
                command_type=self.JP_DETERGENT2_BASE_DOSE_COMMAND,
                name="洗劑2基準量",
                sensor_key="detergent2_base_dose",
                unit=UnitOfVolume.MILLILITERS,
                value_processor=value_processors.jp_safe_int,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_detergent2_base_dose"
            ),
            # Panel error code (0x19; "0000" when normal).
            self._create_sensor(
                coordinator,
                command_type=self.ERROR_CODE_COMMAND,
                name="錯誤代碼",
                sensor_key="error_code",
                value_processor=value_processors.process_error_code,
                extra_state_processor=value_processors.process_error_code_attributes,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_error_code"
            ),
            # Monthly wash count from UserGetInfo (Other -> WM_WashTime_Total).
            self._create_sensor(
                coordinator,
                command_type="special_wash_count",
                name="當月洗衣次數",
                sensor_key="monthly_wash_count",
                state_class=SensorStateClass.TOTAL_INCREASING,
                data_source="wash_count",
                translation_key="washing_machine_monthly_wash_count"
            ),
            # Diagnostic raw registers to observe live cycle transitions.
            self._create_sensor(
                coordinator,
                command_type="0x01",
                name="暫存器 0x01",
                sensor_key="register_01",
                value_processor=value_processors.raw_register_word,
                extra_state_processor=value_processors.process_status_flag_bits,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_register_01"
            ),
            self._create_sensor(
                coordinator,
                command_type="0x20",
                name="暫存器 0x20",
                sensor_key="register_20",
                value_processor=value_processors.raw_register_word,
                extra_state_processor=value_processors.process_status_flag_bits,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_register_20"
            ),
            self._create_sensor(
                coordinator,
                command_type=self.JP_DRYING_TIME_COMMAND,
                name="暫存器 0x49",
                sensor_key="register_49",
                value_processor=value_processors.raw_register_word,
                extra_state_processor=value_processors.process_status_flag_bits,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_register_49"
            ),
            self._create_sensor(
                coordinator,
                command_type=self.JP_DRYING_METHOD_COMMAND,
                name="暫存器 0x4C",
                sensor_key="register_4c",
                value_processor=value_processors.raw_register_word,
                extra_state_processor=value_processors.process_status_flag_bits,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_register_4c"
            ),
            self._create_sensor(
                coordinator,
                command_type=self.DISPENSER_SETTING_COMMAND,
                name="暫存器 0x72",
                sensor_key="register_72",
                value_processor=value_processors.raw_register_word,
                extra_state_processor=value_processors.process_status_flag_bits,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_register_72"
            ),
            self._create_sensor(
                coordinator,
                command_type=self.OPERATION_MODE_COMMAND,
                name="暫存器 0x73",
                sensor_key="register_73",
                value_processor=value_processors.raw_register_word,
                extra_state_processor=value_processors.process_status_flag_bits,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_register_73"
            ),
        ]
        return sensors

    def _get_jp_binary_sensor_entities(self, coordinator) -> List:
        """Return binary sensor entities for JP-bridged washers (e.g. NA-LX128B)."""
        return [
            # Three auto-dispenser tank low flags on 0x71:
            # 0x0100 = detergent 1, 0x1000 = detergent 2, 0x0001 = softener.
            # Verified on NA-LX128B (2026-12-16): 0x71=4097 (0x1001) when tank 1
            # had detergent and both tank 2 and softener tank were empty.
            self._create_binary_sensor(
                coordinator,
                command_type=self.DISPENSER_COMMAND,
                name="洗衣劑不足",
                sensor_key="detergent_low",
                device_class=BinarySensorDeviceClass.PROBLEM,
                bit_mask=self.DETERGENT_LOW_BIT,
                gate_command=self.DISPENSER_SETTING_COMMAND,
                gate_when=value_processors.dispenser_has_detergent,
                translation_key="washing_machine_detergent_low"
            ),
            self._create_binary_sensor(
                coordinator,
                command_type=self.DISPENSER_COMMAND,
                name="洗衣劑2不足",
                sensor_key="detergent2_low",
                device_class=BinarySensorDeviceClass.PROBLEM,
                bit_mask=self.DETERGENT2_LOW_BIT,
                translation_key="washing_machine_detergent2_low"
            ),
            self._create_binary_sensor(
                coordinator,
                command_type=self.DISPENSER_COMMAND,
                name="柔軟劑不足",
                sensor_key="softener_low",
                device_class=BinarySensorDeviceClass.PROBLEM,
                bit_mask=self.SOFTENER_LOW_BIT,
                gate_command=self.DISPENSER_SETTING_COMMAND,
                gate_when=value_processors.dispenser_has_softener,
                translation_key="washing_machine_softener_low"
            ),
            # Remote control allowance (0x74: 0 -> 1 confirmed when panel button pressed).
            self._create_binary_sensor(
                coordinator,
                command_type=self.REMOTE_CONTROL_COMMAND,
                name="遠端控制允許",
                sensor_key="remote_control_allowed",
                value_processor=value_processors.process_remote_control,
                entity_category=EntityCategory.DIAGNOSTIC,
                translation_key="washing_machine_remote_control_allowed"
            ),
        ]

    @staticmethod
    def _jp_optional_int(raw) -> Optional[int]:
        """Parse a JP register value as int, returning None on missing/sentinel data."""
        if raw is None:
            return None
        try:
            return value_processors.jp_safe_int(raw)
        except (ValueError, TypeError):
            return None

    @classmethod
    def _jp_can_remote_start(cls, button_entity) -> bool:
        """Return True only while the JP washer is in standby with remote control enabled."""
        current_device = button_entity._current_device
        if current_device.get("powered_off", False):
            return False
        status = button_entity.get_device_status()
        op_status = cls._jp_optional_int(status.get(cls.OPERATION_STATUS_COMMAND))
        remote_val = cls._jp_optional_int(status.get(cls.REMOTE_CONTROL_COMMAND))
        return op_status == cls.STANDBY_STATUS and remote_val == 1

    def _build_jp_start_action(self, mode_value: str):
        """Build a press action that starts a standard cycle via POST /api/WMSetCommands."""
        async def _start_action(button_entity) -> None:
            if not self._jp_can_remote_start(button_entity):
                raise HomeAssistantError(
                    "Cannot remote start: washer must be in standby with remote control enabled"
                )

            smart_app = button_entity.get_smart_app()
            if smart_app is None:
                raise HomeAssistantError(
                    f"Cannot run action for {button_entity._attr_unique_id}: "
                    "device connection is not available"
                )

            status = button_entity.get_device_status()
            dispenser_int = self._jp_optional_int(
                status.get(self.DISPENSER_SETTING_COMMAND)
            )
            dispenser_value = (
                str(dispenser_int)
                if dispenser_int is not None
                else self.JP_WM_DEFAULT_DISPENSER
            )

            commands = [
                {"CommandType": self.JP_WM_CMD_CYCLE, "Value": self.JP_WM_DEFAULT_CYCLE},
                {"CommandType": self.JP_WM_CMD_MODE, "Value": mode_value},
                {"CommandType": self.JP_WM_CMD_DISPENSER, "Value": dispenser_value},
                {"CommandType": self.JP_WM_CMD_START, "Value": "1"},
            ]

            try:
                success = await smart_app.set_wm_commands(
                    button_entity._device_key,
                    commands,
                )
            except Exception as err:
                raise HomeAssistantError(
                    f"Failed to start washing machine ({button_entity._attr_unique_id}): {err}"
                ) from err

            if not success:
                raise HomeAssistantError(
                    f"Remote start command for {button_entity._attr_unique_id} "
                    "was rejected by the washing machine"
                )

            await button_entity.coordinator.async_request_refresh()

        return _start_action

    def get_button_entities(self, coordinator) -> List:
        """Return remote-start button entities for JP-bridged washers."""
        if not self._is_jp_washer:
            return []
        return [
            self._create_button(
                coordinator,
                command_type=self.OPERATION_MODE_COMMAND,
                name="開始洗衣（純洗脫）",
                button_key="start_wash",
                icon="mdi:washing-machine",
                press_action=self._build_jp_start_action(self.JP_WM_MODE_WASH),
                availability_fn=self._jp_can_remote_start,
                translation_key="washing_machine_start_wash",
            ),
            self._create_button(
                coordinator,
                command_type=self.OPERATION_MODE_COMMAND,
                name="開始洗脫烘",
                button_key="start_wash_dry",
                icon="mdi:tumble-dryer",
                press_action=self._build_jp_start_action(self.JP_WM_MODE_WASH_DRY),
                availability_fn=self._jp_can_remote_start,
                translation_key="washing_machine_start_wash_dry",
            ),
        ]
    
