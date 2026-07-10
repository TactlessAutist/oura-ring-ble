from __future__ import annotations

import struct
from collections import deque
from typing import TypeVar

from .enums import EventTag
from .models import (
    BasePacket,
    BatteryInfo,
    EventPacket,
    EventSyncPage,
    ExtendedResponse,
    FeatureStatus,
    FirmwareInfo,
    SemVer,
    TimeAnchor,
)

WRITE_HANDLE = 0x0015
NOTIFY_HANDLE = 0x0012

# GATT characteristic UUIDs (stable across connections, unlike integer handles)
OURA_SERVICE_UUID = "98ed0001-a541-11e4-b6a0-0002a5d5c51b"
WRITE_UUID = "98ed0002-a541-11e4-b6a0-0002a5d5c51b"
NOTIFY_UUID = "98ed0003-a541-11e4-b6a0-0002a5d5c51b"
SECONDARY_RW_UUID = "98ed0004-a541-11e4-b6a0-0002a5d5c51b"
SECONDARY_NOTIFY1_UUID = "98ed0005-a541-11e4-b6a0-0002a5d5c51b"
SECONDARY_NOTIFY2_UUID = "98ed0006-a541-11e4-b6a0-0002a5d5c51b"
DFU_UUID = "00060001-f8ce-11e4-abf4-0002a5d5c51b"

T = TypeVar("T")


def enum_or_int(enum_cls: type[T], value: int) -> T | int:
    try:
        return enum_cls(value)
    except ValueError:
        return value


def encode_packet(tag: int, payload: bytes = b"") -> bytes:
    payload_bytes = bytes(payload)
    if len(payload_bytes) > 0xFF:
        raise ValueError("payload is too large for a single BLE packet")
    return bytes((tag, len(payload_bytes))) + payload_bytes


def decode_frame(raw: bytes) -> BasePacket | EventPacket:
    if len(raw) < 2:
        raise ValueError("frame is too short")
    tag = raw[0]
    payload_length = raw[1]
    if len(raw) != payload_length + 2:
        raise ValueError("frame length does not match payload length")
    payload = raw[2:]
    if tag >= EventTag.RING_START:
        if len(payload) < 4:
            raise ValueError("event payload must include a 4-byte timestamp")
        timestamp = int.from_bytes(payload[:4], "little")
        return EventPacket(tag=tag, timestamp=timestamp, payload=payload[4:])
    return BasePacket(tag=tag, payload=payload)


def split_frames(raw: bytes) -> list[BasePacket | EventPacket]:
    buffer = bytearray(raw)
    frames: list[BasePacket | EventPacket] = []
    while buffer:
        if len(buffer) < 2:
            raise ValueError("trailing incomplete frame")
        total = buffer[1] + 2
        if len(buffer) < total:
            raise ValueError("trailing incomplete frame")
        chunk = bytes(buffer[:total])
        del buffer[:total]
        frames.append(decode_frame(chunk))
    return frames


class NotificationDecoder:
    def __init__(self) -> None:
        self._buffer = bytearray()

    def feed(self, raw: bytes) -> list[BasePacket | EventPacket]:
        self._buffer.extend(raw)
        frames: list[BasePacket | EventPacket] = []
        while len(self._buffer) >= 2:
            total = self._buffer[1] + 2
            if len(self._buffer) < total:
                break
            chunk = bytes(self._buffer[:total])
            del self._buffer[:total]
            frames.append(decode_frame(chunk))
        return frames


def build_extended_payload(command_id: int, payload: bytes = b"") -> bytes:
    return bytes((command_id,)) + bytes(payload)


def parse_extended_response(packet: BasePacket) -> ExtendedResponse:
    if not packet.payload:
        raise ValueError("extended response payload is empty")
    return ExtendedResponse(command_id=packet.payload[0], payload=packet.payload[1:])


def parse_semver(raw: bytes) -> SemVer:
    if len(raw) != 3:
        raise ValueError("semver payload must be 3 bytes")
    return SemVer(major=raw[0], minor=raw[1], patch=raw[2])


def parse_firmware_info(payload: bytes) -> FirmwareInfo:
    if len(payload) < 18:
        raise ValueError("firmware info payload is too short")
    return FirmwareInfo(
        api_version=parse_semver(payload[0:3]),
        firmware_version=parse_semver(payload[3:6]),
        bootloader_version=parse_semver(payload[6:9]),
        bluetooth_stack_version=parse_semver(payload[9:12]),
        mac_address=payload[12:18],
    )


def parse_battery_info(payload: bytes) -> BatteryInfo:
    if len(payload) < 6:
        raise ValueError("battery payload is too short")
    return BatteryInfo(
        battery_level=payload[0],
        charging_progress=payload[1],
        charging_recommended=payload[2],
        unknown=payload[3:6],
    )


def build_sync_time_payload(unix_timestamp: int, timezone_half_hours: int) -> bytes:
    return struct.pack("<QB", unix_timestamp, timezone_half_hours & 0xFF)


def parse_sync_time_response(payload: bytes, unix_timestamp: int) -> TimeAnchor:
    if len(payload) < 5:
        raise ValueError("sync time response is too short")
    return TimeAnchor(
        unix_timestamp=unix_timestamp,
        device_timestamp=struct.unpack_from("<I", payload, 0)[0],
        status=payload[4],
    )


def build_get_events_payload(
    start_timestamp: int,
    maximum_number_of_events: int = 0xFF,
    marker: int = -1,
) -> bytes:
    return struct.pack("<IBi", start_timestamp, maximum_number_of_events, marker)


def parse_get_events_footer(payload: bytes) -> EventSyncPage:
    if not payload:
        raise ValueError("get-events footer is empty")
    events_received = payload[0]
    sleep_analysis_progress = payload[1] if len(payload) >= 2 else None
    bytes_left = struct.unpack_from("<I", payload, 2)[0] if len(payload) >= 6 else None
    unknown = struct.unpack_from("<H", payload, 6)[0] if len(payload) >= 8 else None
    return EventSyncPage(
        events=[],
        events_received=events_received,
        sleep_analysis_progress=sleep_analysis_progress,
        bytes_left=bytes_left,
        unknown=unknown,
    )


def parse_feature_status(payload: bytes) -> FeatureStatus:
    if len(payload) < 5:
        raise ValueError("feature status payload is too short")
    return FeatureStatus(
        feature_id=payload[0],
        mode=payload[1],
        status_value=payload[2],
        state=payload[3],
        subscription_mode=payload[4],
    )


def drain_matching(queue: deque[BasePacket], tag: int) -> BasePacket | None:
    for _ in range(len(queue)):
        packet = queue.popleft()
        if packet.tag == tag:
            return packet
        queue.append(packet)
    return None


def parse_temperature_event(payload: bytes) -> tuple[float, float, float]:
    """Decode TEMP_EVENT payload into (finger_c, core_est_c, distal_c) in Celsius."""
    if len(payload) < 6:
        raise ValueError("temperature payload must be at least 6 bytes")
    v1 = struct.unpack_from("<H", payload, 0)[0]
    v2 = struct.unpack_from("<H", payload, 2)[0]
    v3 = struct.unpack_from("<H", payload, 4)[0]
    return (v1 / 100.0, v2 / 100.0, v3 / 100.0)


def parse_ibi_event(payload: bytes) -> list[int]:
    """Extract plausible heart rate values (BPM) from IBI_AND_AMPLITUDE_EVENT payload.

    The first several bytes of the 14-byte payload appear to be direct HR readings
    in BPM. Bytes beyond the HR readings contain signal amplitude data.
    """
    # First ~5-6 bytes are individual HR BPM values; remaining are amplitude/quality
    hr_values = []
    for b in payload[:6]:
        if 30 <= b <= 220:  # plausible HR range
            hr_values.append(b)
        else:
            break  # amplitude data starts
    return hr_values


def parse_spo2_event(payload: bytes) -> list[int]:
    """Extract SpO2 percentage values from SPO2_EVENT payload.

    Payload contains up to 14 bytes of SpO2-related readings.
    The first byte may be a header/flag; remaining bytes are readings.
    """
    if len(payload) < 2:
        return []
    return list(payload[1:])  # skip first byte (appears to be a flag/header)


def parse_motion_event(payload: bytes) -> dict:
    """Decode MOTION_EVENT payload."""
    result = {"raw": payload.hex()}
    if len(payload) >= 4:
        result["x"] = payload[0]
        result["y"] = payload[1]
        result["z"] = payload[2]
        result["intensity"] = payload[3]
    return result


def parse_state_change(payload: bytes) -> tuple[int, str]:
    """Decode STATE_CHANGE event into (state_code, description)."""
    if not payload:
        return (0, "")
    state = payload[0]
    try:
        desc = payload[1:].decode("ascii")
    except (UnicodeDecodeError, ValueError):
        desc = payload[1:].hex()
    return (state, desc)


def parse_debug_event(payload: bytes) -> str | None:
    """Try to decode DEBUG_EVENT payload as ASCII text."""
    try:
        s = payload.decode("ascii")
        if all(32 <= ord(c) < 127 or c in "\n\r\t" for c in s):
            return s
    except (UnicodeDecodeError, ValueError):
        pass
    return None


def parse_wear_event(payload: bytes) -> int:
    """Decode WEAR_EVENT. Returns wear state byte."""
    return payload[0] if payload else 0


def parse_feature_session(payload: bytes) -> dict:
    """Decode FEATURE_SESSION event.

    Byte 0: feature_id, Byte 1: 0x01=start / 0x03=stop, remaining: params.
    """
    if len(payload) < 2:
        return {"raw": payload.hex()}
    return {
        "feature_id": payload[0],
        "action": "start" if payload[1] == 0x01 else "stop" if payload[1] == 0x03 else f"0x{payload[1]:02x}",
        "params": payload[2:].hex() if len(payload) > 2 else "",
    }
