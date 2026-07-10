from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .enums import EventTag


@dataclass(frozen=True)
class BasePacket:
    tag: int
    payload: bytes

    @property
    def length(self) -> int:
        return len(self.payload)

    @property
    def raw(self) -> bytes:
        return bytes((self.tag, self.length)) + self.payload


@dataclass(frozen=True)
class EventPacket:
    tag: int
    timestamp: int
    payload: bytes

    @property
    def tag_name(self) -> str:
        try:
            return EventTag(self.tag).name
        except ValueError:
            return f"UNKNOWN_0X{self.tag:02X}"

    @property
    def raw(self) -> bytes:
        payload = self.timestamp.to_bytes(4, "little") + self.payload
        return bytes((self.tag, len(payload))) + payload


@dataclass(frozen=True)
class SemVer:
    major: int
    minor: int
    patch: int

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"


@dataclass(frozen=True)
class FirmwareInfo:
    api_version: SemVer
    firmware_version: SemVer
    bootloader_version: SemVer
    bluetooth_stack_version: SemVer
    mac_address: bytes


@dataclass(frozen=True)
class BatteryInfo:
    battery_level: int
    charging_progress: int
    charging_recommended: int
    unknown: bytes


@dataclass(frozen=True)
class TimeAnchor:
    unix_timestamp: int
    device_timestamp: int
    status: int = 0

    def to_unix_timestamp(self, device_timestamp: int) -> int:
        return self.unix_timestamp + (device_timestamp - self.device_timestamp)

    def to_datetime(self, device_timestamp: int) -> datetime:
        return datetime.fromtimestamp(
            self.to_unix_timestamp(device_timestamp),
            tz=timezone.utc,
        )


@dataclass(frozen=True)
class ProductInfo:
    request_type: bytes
    raw: bytes

    @property
    def text(self) -> str | None:
        try:
            decoded = self.raw.decode("utf-8").strip("\x00")
        except UnicodeDecodeError:
            return None
        return decoded or None


@dataclass(frozen=True)
class ExtendedResponse:
    command_id: int
    payload: bytes


@dataclass(frozen=True)
class FeatureStatus:
    feature_id: int
    mode: int
    status_value: int
    state: int
    subscription_mode: int


@dataclass(frozen=True)
class EventSyncPage:
    events: list[EventPacket]
    events_received: int
    sleep_analysis_progress: int | None
    bytes_left: int | None
    unknown: int | None


@dataclass(frozen=True)
class EventSyncResult:
    pages: list[EventSyncPage]
    events: list[EventPacket]
    start_timestamp: int
    end_timestamp: int | None


@dataclass(frozen=True)
class TemperatureReading:
    """Decoded TEMP_EVENT: three temperature channels in Celsius."""
    finger_c: float
    core_estimate_c: float
    distal_c: float
    timestamp: int | None = None
    wall_time: datetime | None = None


@dataclass(frozen=True)
class HeartRateReading:
    """Decoded IBI_AND_AMPLITUDE_EVENT: heart rate values in BPM."""
    hr_values: list[int]  # individual BPM readings from the event
    raw_payload: bytes = b""
    timestamp: int | None = None
    wall_time: datetime | None = None

    @property
    def average_hr(self) -> float | None:
        return sum(self.hr_values) / len(self.hr_values) if self.hr_values else None


@dataclass(frozen=True)
class SpO2Reading:
    """Decoded SPO2_EVENT."""
    values: list[int]  # raw SpO2 readings
    raw_payload: bytes = b""
    timestamp: int | None = None
    wall_time: datetime | None = None


@dataclass(frozen=True)
class MotionReading:
    """Decoded MOTION_EVENT."""
    raw: dict
    timestamp: int | None = None
    wall_time: datetime | None = None


@dataclass(frozen=True)
class StateChange:
    """Decoded STATE_CHANGE event."""
    state_code: int
    description: str
    timestamp: int | None = None
    wall_time: datetime | None = None


@dataclass(frozen=True)
class WearState:
    """Decoded WEAR_EVENT."""
    wear_state: int
    timestamp: int | None = None
    wall_time: datetime | None = None


@dataclass(frozen=True)
class RingInfo:
    """Aggregated ring device information."""
    firmware: FirmwareInfo | None = None
    battery: BatteryInfo | None = None
    serial_number: str | None = None
    hardware_id: str | None = None
    product_code: bytes | None = None


@dataclass
class SensorData:
    """Collection of decoded sensor readings from an event sync."""
    temperature: list[TemperatureReading]
    heart_rate: list[HeartRateReading]
    spo2: list[SpO2Reading]
    motion: list[MotionReading]
    state_changes: list[StateChange]
    wear_events: list[WearState]
    debug_messages: list[str]
    raw_events: list[EventPacket]

    @property
    def latest_temperature(self) -> TemperatureReading | None:
        return self.temperature[-1] if self.temperature else None

    @property
    def latest_heart_rate(self) -> HeartRateReading | None:
        return self.heart_rate[-1] if self.heart_rate else None

    @property
    def latest_spo2(self) -> SpO2Reading | None:
        return self.spo2[-1] if self.spo2 else None

    @property
    def summary(self) -> dict:
        result = {
            "total_events": len(self.raw_events),
            "temperature_readings": len(self.temperature),
            "heart_rate_readings": len(self.heart_rate),
            "spo2_readings": len(self.spo2),
            "motion_readings": len(self.motion),
            "state_changes": len(self.state_changes),
            "debug_messages": len(self.debug_messages),
        }
        if self.temperature:
            result["latest_temp_finger_c"] = self.temperature[-1].finger_c
            result["latest_temp_core_c"] = self.temperature[-1].core_estimate_c
        if self.heart_rate:
            avg = self.heart_rate[-1].average_hr
            if avg:
                result["latest_hr_bpm"] = round(avg)
        return result


@dataclass(frozen=True)
class StoredAuthKey:
    source: Path
    ring_id: str
    auth_key: bytes
