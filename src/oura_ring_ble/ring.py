"""
High-level Oura Ring 4 API with user-friendly workflow and messages.

Usage::

    from oura_ring_ble.ring import OuraRing

    async with OuraRing(auth_key="...") as ring:
        print(ring.info)
        data = await ring.sync_sensor_data()
        print(data.summary)

        await ring.start_heart_rate_session()
        data = await ring.sync_sensor_data()
        for hr in data.heart_rate:
            print(f"{hr.wall_time}: {hr.average_hr:.0f} bpm")
"""
from __future__ import annotations

import asyncio
import os
import struct
from datetime import date, datetime, time, timezone
from typing import Any, Callable

from .crypto import encrypt_auth_nonce, normalize_auth_key
from .enums import (
    AuthenticationResult,
    EventTag,
    ExtendedCommand,
    FeatureId,
    FeatureMode,
    FeatureState,
    FeatureStatusValue,
    FeatureSubscriptionMode,
    PacketTag,
    ProductInfoRequest,
    RingMode,
    UserInfoType,
)
from .models import (
    BasePacket,
    BatteryInfo,
    EventPacket,
    EventSyncPage,
    FeatureStatus,
    FirmwareInfo,
    HeartRateReading,
    MotionReading,
    ProductInfo,
    RingInfo,
    SensorData,
    SpO2Reading,
    StateChange,
    TemperatureReading,
    TimeAnchor,
    WearState,
)
from .protocol import (
    NOTIFY_UUID,
    WRITE_UUID,
    NotificationDecoder,
    build_extended_payload,
    build_get_events_payload,
    build_sync_time_payload,
    encode_packet,
    parse_battery_info,
    parse_debug_event,
    parse_extended_response,
    parse_feature_session,
    parse_feature_status,
    parse_firmware_info,
    parse_get_events_footer,
    parse_ibi_event,
    parse_motion_event,
    parse_spo2_event,
    parse_state_change,
    parse_sync_time_response,
    parse_temperature_event,
    parse_wear_event,
)

try:
    from bleak import BleakClient, BleakScanner
except ImportError:
    BleakClient = None
    BleakScanner = None


# ---------------------------------------------------------------------------
# User-facing status/tip messages
# ---------------------------------------------------------------------------

TIPS = {
    "scanning": "Scanning for Oura Ring... Make sure the ring is nearby.",
    "not_found": (
        "Ring not found. Tips:\n"
        "  - Move the ring closer to your computer\n"
        "  - If freshly factory-reset, place ring on the charger (look for blinking blue LED)\n"
        "  - Close the Oura app on your phone (it may hold the BLE connection)\n"
        "  - Try tapping or moving the ring to wake it up"
    ),
    "connecting": "Ring found! Connecting...",
    "connected": "Connected to ring.",
    "auth_ok": "Authenticated successfully.",
    "auth_fail": (
        "Authentication failed. Tips:\n"
        "  - The auth key may be wrong or the ring was factory-reset\n"
        "  - If factory-reset, place ring on charger and set a new auth key\n"
        "  - Extract the correct key from an iOS backup if the ring was paired to a phone"
    ),
    "time_synced": "Time synchronized with ring.",
    "charger_required": (
        "This operation requires the ring to be on the charger in setup mode.\n"
        "  - Place the ring on the charger\n"
        "  - Wait for the blue LED to blink\n"
        "  - Then retry"
    ),
    "sensor_waiting": (
        "Waiting for sensor to lock on...\n"
        "  - Keep the ring snug on your finger\n"
        "  - Stay still for best results\n"
        "  - This may take 15-30 seconds"
    ),
    "sensor_measuring": "Sensor locked! Measuring heart rate...",
    "sensor_done": "Measurement session complete. Sync events to retrieve data.",
    "sensor_failed": (
        "Sensor could not lock onto a signal. Tips:\n"
        "  - Make sure the ring is snug (not loose) on your finger\n"
        "  - Warm your hands if they're cold\n"
        "  - Stay still during measurement\n"
        "  - The ring may need user profile set (height/weight/DOB)"
    ),
    "syncing": "Syncing stored events from ring...",
    "sync_done": "Event sync complete.",
    "disconnected": "Disconnected from ring.",
    "user_info_set": "User profile updated on ring.",
}


def _log(msg: str, callback: Callable[[str], None] | None = None) -> None:
    if callback:
        callback(msg)
    else:
        print(msg)


# ---------------------------------------------------------------------------
# Main API
# ---------------------------------------------------------------------------


class OuraRing:
    """High-level async API for the Oura Ring 4.

    Parameters
    ----------
    auth_key : str or bytes or None
        16-byte auth key as hex string or bytes.  Falls back to
        ``$OURA_AUTH_KEY`` environment variable if *None*.
    device_name : str
        BLE advertised name to match during discovery.
    scan_timeout : float
        Maximum seconds to scan for the ring.
    connect_timeout : float
        BLE connection timeout in seconds.
    on_status : callable or None
        Optional callback ``(message: str) -> None`` for user-facing status
        messages.  Defaults to ``print``.
    allow_risky_operations : bool
        Gate for destructive commands (factory reset, DFU, flight mode, etc.).
    """

    def __init__(
        self,
        auth_key: str | bytes | None = None,
        *,
        device_name: str = "Oura Ring 4",
        scan_timeout: float = 30.0,
        connect_timeout: float = 60.0,
        on_status: Callable[[str], None] | None = print,
        allow_risky_operations: bool = False,
    ) -> None:
        if auth_key is None:
            env_key = os.environ.get("OURA_AUTH_KEY")
            if env_key:
                auth_key = env_key
        self._auth_key = normalize_auth_key(auth_key) if auth_key else None
        self._device_name = device_name
        self._scan_timeout = scan_timeout
        self._connect_timeout = connect_timeout
        self._on_status = on_status
        self._allow_risky = allow_risky_operations

        self._client: Any = None
        self._decoder = NotificationDecoder()
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._request_lock = asyncio.Lock()

        self.time_anchor: TimeAnchor | None = None
        self.info: RingInfo = RingInfo()

    # -- context manager -----------------------------------------------------

    async def __aenter__(self) -> OuraRing:
        await self.connect()
        await self.authenticate()
        await self.sync_time()
        await self.read_device_info()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.disconnect()

    @property
    def is_connected(self) -> bool:
        return bool(self._client and self._client.is_connected)

    # -- status helper -------------------------------------------------------

    def _status(self, key: str) -> None:
        _log(TIPS.get(key, key), self._on_status)

    def _msg(self, text: str) -> None:
        _log(text, self._on_status)

    # -- discovery & connection ----------------------------------------------

    async def discover(self, timeout: float | None = None) -> Any:
        """Scan for the Oura Ring by name.  Returns the BLE device or None."""
        if BleakScanner is None:
            raise RuntimeError("bleak is required")
        timeout = timeout or self._scan_timeout
        self._status("scanning")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        attempt = 0
        while loop.time() < deadline:
            attempt += 1
            window = min(5.0, deadline - loop.time())
            if window <= 0:
                break

            def match(device: Any, ad: Any) -> bool:
                name = (getattr(ad, "local_name", None) or device.name or "").lower()
                return self._device_name.lower() in name or "oura" in name

            device = await BleakScanner.find_device_by_filter(match, timeout=window)
            if device is not None:
                return device
            if attempt % 5 == 0:
                self._msg(f"  ...still scanning (attempt {attempt})")
        return None

    async def connect(self) -> None:
        """Discover the ring and establish a BLE connection."""
        if BleakClient is None:
            raise RuntimeError("bleak is required")
        if self.is_connected:
            return

        device = await self.discover()
        if device is None:
            self._status("not_found")
            raise RuntimeError("Oura Ring not found during BLE scan")

        self._msg(f"Found: {device.name} ({device.address})")
        self._status("connecting")
        self._loop = asyncio.get_running_loop()
        self._client = BleakClient(device, timeout=self._connect_timeout)
        await self._client.connect()
        await self._client.start_notify(NOTIFY_UUID, self._on_notify)
        self._status("connected")

    async def disconnect(self) -> None:
        """Disconnect from the ring."""
        if self._client and self.is_connected:
            try:
                await self._client.stop_notify(NOTIFY_UUID)
            except Exception:
                pass
            await self._client.disconnect()
        self._client = None
        self._status("disconnected")

    # -- BLE transport -------------------------------------------------------

    def _on_notify(self, _: Any, data: bytearray) -> None:
        if self._loop:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, bytes(data))

    async def _drain(self) -> None:
        while not self._queue.empty():
            self._queue.get_nowait()
        self._decoder._buffer.clear()

    async def _send(
        self,
        data: bytes,
        *,
        timeout: float = 8.0,
    ) -> list[BasePacket | EventPacket]:
        """Send raw bytes and collect decoded response frames."""
        await self._drain()
        await self._client.write_gatt_char(WRITE_UUID, data, response=True)
        frames: list[BasePacket | EventPacket] = []
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(
                    self._queue.get(), min(remaining, 0.8)
                )
                for f in self._decoder.feed(raw):
                    frames.append(f)
                if frames:
                    deadline = min(deadline, asyncio.get_running_loop().time() + 0.5)
            except asyncio.TimeoutError:
                if frames:
                    break
        return frames

    async def _send_packet(
        self,
        tag: int,
        payload: bytes = b"",
        *,
        expected_tag: int | None = None,
        timeout: float = 8.0,
    ) -> BasePacket | None:
        async with self._request_lock:
            frames = await self._send(encode_packet(tag, payload), timeout=timeout)
            if expected_tag is None:
                return frames[0] if frames else None
            for f in frames:
                if isinstance(f, BasePacket) and f.tag == expected_tag:
                    return f
            return None

    async def _send_extended(
        self,
        command: int,
        payload: bytes = b"",
        *,
        expected_command: int | None = None,
        timeout: float = 8.0,
    ) -> BasePacket | None:
        async with self._request_lock:
            data = encode_packet(
                PacketTag.EXTENDED_REQUEST,
                build_extended_payload(command, payload),
            )
            frames = await self._send(data, timeout=timeout)
            if expected_command is None:
                return frames[0] if frames else None
            for f in frames:
                if (
                    isinstance(f, BasePacket)
                    and f.tag == PacketTag.EXTENDED_REQUEST
                    and f.payload
                    and f.payload[0] == expected_command
                ):
                    return f
            return None

    # -- authentication ------------------------------------------------------

    async def authenticate(
        self, auth_key: str | bytes | None = None
    ) -> AuthenticationResult:
        """Authenticate with the ring using the AES nonce challenge.

        Returns AuthenticationResult.SUCCESS on success.
        """
        key = normalize_auth_key(auth_key) if auth_key else self._auth_key
        if key is None:
            raise ValueError(
                "No auth key provided. Pass auth_key= or set $OURA_AUTH_KEY."
            )

        # Get nonce
        resp = await self._send_extended(
            ExtendedCommand.GET_AUTH_NONCE,
            expected_command=ExtendedCommand.GET_AUTH_NONCE_RESPONSE,
        )
        if not resp:
            raise RuntimeError("No auth nonce response from ring")
        nonce = resp.payload[1:]

        # Encrypt and send
        encrypted = encrypt_auth_nonce(key, nonce)
        resp = await self._send_extended(
            ExtendedCommand.AUTHENTICATE,
            encrypted,
            expected_command=ExtendedCommand.AUTHENTICATE_RESPONSE,
        )
        if not resp:
            raise RuntimeError("No auth response from ring")

        result_code = resp.payload[1]
        try:
            result = AuthenticationResult(result_code)
        except ValueError:
            result = result_code

        if result == AuthenticationResult.SUCCESS:
            self._auth_key = key
            self._status("auth_ok")
        else:
            self._status("auth_fail")

        return result

    # -- time sync -----------------------------------------------------------

    async def sync_time(self, when: datetime | None = None) -> TimeAnchor:
        """Synchronize the ring's clock.  Returns a TimeAnchor for
        converting device timestamps to wall-clock times."""
        if when is None:
            when = datetime.now().astimezone()
        elif when.tzinfo is None:
            when = when.astimezone()

        unix_ts = int(when.timestamp())
        offset = when.utcoffset() or datetime.now(timezone.utc).utcoffset()
        tz_half_hours = int(offset.total_seconds() / 1800)

        resp = await self._send_packet(
            PacketTag.SYNC_TIME,
            build_sync_time_payload(unix_ts, tz_half_hours),
            expected_tag=PacketTag.SYNC_TIME_RESPONSE,
        )
        if resp:
            self.time_anchor = parse_sync_time_response(resp.payload, unix_ts)
        else:
            # Fallback anchor if no response
            self.time_anchor = TimeAnchor(unix_timestamp=unix_ts, device_timestamp=0)

        self._status("time_synced")
        return self.time_anchor

    # -- device info ---------------------------------------------------------

    async def get_firmware_version(self) -> FirmwareInfo:
        resp = await self._send_packet(
            PacketTag.GET_FIRMWARE_VERSION,
            b"\x00\x00\x00",
            expected_tag=PacketTag.GET_FIRMWARE_VERSION_RESPONSE,
        )
        return parse_firmware_info(resp.payload) if resp else None

    async def get_battery_level(self) -> BatteryInfo:
        resp = await self._send_packet(
            PacketTag.GET_BATTERY_LEVEL,
            expected_tag=PacketTag.GET_BATTERY_LEVEL_RESPONSE,
        )
        return parse_battery_info(resp.payload) if resp else None

    async def get_product_info(
        self, request_type: ProductInfoRequest | bytes = ProductInfoRequest.SERIAL_NUMBER,
    ) -> ProductInfo:
        request_bytes = (
            request_type.value if isinstance(request_type, ProductInfoRequest) else bytes(request_type)
        )
        resp = await self._send_packet(
            PacketTag.GET_PRODUCT_INFO,
            request_bytes,
            expected_tag=PacketTag.GET_PRODUCT_INFO_RESPONSE,
        )
        return ProductInfo(request_type=request_bytes, raw=resp.payload) if resp else None

    async def read_device_info(self) -> RingInfo:
        """Read firmware, battery, serial, and hardware ID.  Stores in self.info."""
        fw = await self.get_firmware_version()
        bat = await self.get_battery_level()
        serial_info = await self.get_product_info(ProductInfoRequest.SERIAL_NUMBER)
        hw_info = await self.get_product_info(ProductInfoRequest.HARDWARE_ID_NOT_FRODO)
        serial = serial_info.text if serial_info else None
        hw_id = hw_info.text if hw_info else None
        self.info = RingInfo(
            firmware=fw,
            battery=bat,
            serial_number=serial,
            hardware_id=hw_id,
        )
        if bat:
            self._msg(f"Battery: {bat.battery_level}%")
        if fw:
            self._msg(f"Firmware: {fw.firmware_version}")
        return self.info

    # -- capabilities --------------------------------------------------------

    async def get_capabilities(self, page: int = 0xFF) -> bytes:
        """Query ring capabilities page."""
        resp = await self._send_extended(
            ExtendedCommand.GET_CAPABILITIES,
            bytes((page & 0xFF,)),
            expected_command=ExtendedCommand.GET_CAPABILITIES_RESPONSE,
        )
        return resp.payload[1:] if resp else b""

    # -- feature management --------------------------------------------------

    async def get_feature_status(self, feature: FeatureId | int) -> FeatureStatus | None:
        """Query the current status of a feature."""
        resp = await self._send_extended(
            ExtendedCommand.GET_FEATURE_STATUS,
            bytes((int(feature),)),
            expected_command=ExtendedCommand.GET_FEATURE_STATUS_RESPONSE,
        )
        if resp:
            return parse_feature_status(resp.payload[1:])
        return None

    async def get_all_feature_status(self) -> dict[str, FeatureStatus]:
        """Query status of all known features.  Returns {name: FeatureStatus}."""
        result = {}
        for fid in FeatureId:
            status = await self.get_feature_status(fid)
            if status:
                result[fid.name] = status
        return result

    async def enable_feature(
        self,
        feature: FeatureId | int,
        mode: FeatureMode | int = FeatureMode.REQUESTED,
    ) -> int:
        """Enable a feature with the given mode.

        Use ``FeatureMode.REQUESTED`` (0x02) to activate sensor measurement.
        Use ``FeatureMode.AUTOMATIC`` (0x01) for the ring to self-manage.

        Returns the result code (0 = success).
        """
        resp = await self._send_extended(
            ExtendedCommand.SET_FEATURE_MODE,
            bytes((int(feature), int(mode))),
            expected_command=ExtendedCommand.SET_FEATURE_MODE_RESPONSE,
        )
        if resp and len(resp.payload) >= 3:
            return resp.payload[2]
        return -1

    async def disable_feature(self, feature: FeatureId | int) -> int:
        """Disable a feature (set mode to OFF)."""
        return await self.enable_feature(feature, FeatureMode.OFF)

    async def subscribe_feature(
        self,
        feature: FeatureId | int,
        mode: FeatureSubscriptionMode | int = FeatureSubscriptionMode.LATEST,
    ) -> int:
        """Subscribe to feature notifications.

        Returns result code: 0=OK, 1=NOT_SUPPORTED, 2=NOT_AVAILABLE,
        3=NOT_IN_FINGER, 4=MSG_SHORT, 5=LOW_BAT.
        """
        resp = await self._send_extended(
            ExtendedCommand.SET_FEATURE_SUBSCRIPTION,
            bytes((int(feature), int(mode))),
            expected_command=ExtendedCommand.SET_FEATURE_SUBSCRIPTION_RESPONSE,
        )
        if resp and len(resp.payload) >= 3:
            return resp.payload[2]
        return -1

    async def unsubscribe_feature(self, feature: FeatureId | int) -> int:
        """Unsubscribe from feature notifications."""
        return await self.subscribe_feature(feature, FeatureSubscriptionMode.OFF)

    async def set_feature_parameters(
        self,
        feature: FeatureId | int,
        payload: bytes,
    ) -> int:
        """Set feature-specific parameters."""
        resp = await self._send_extended(
            ExtendedCommand.SET_FEATURE_PARAMETERS,
            bytes((int(feature),)) + bytes(payload),
            expected_command=ExtendedCommand.SET_FEATURE_PARAMETERS_RESPONSE,
        )
        if resp and len(resp.payload) >= 3:
            return resp.payload[2]
        return -1

    # -- sensor sessions -----------------------------------------------------

    async def start_heart_rate_session(self, duration: float = 60.0) -> bool:
        """Trigger a heart rate measurement session.

        Enables DAYTIME_HR in REQUESTED mode, subscribes, and waits for
        the sensor to lock.  The ring automatically measures for ~60s.

        Returns True if the sensor reached MEASURING state.
        """
        self._msg("Starting heart rate session...")

        # Enable with REQUESTED mode
        result = await self.enable_feature(FeatureId.DAYTIME_HR, FeatureMode.REQUESTED)
        if result != 0:
            self._msg(f"  Enable returned {result}")

        # Subscribe
        await self.subscribe_feature(FeatureId.DAYTIME_HR, FeatureSubscriptionMode.LATEST)

        # Wait for MEASURING state
        self._status("sensor_waiting")
        start = asyncio.get_running_loop().time()
        measuring = False

        while asyncio.get_running_loop().time() - start < duration:
            status = await self.get_feature_status(FeatureId.DAYTIME_HR)
            if status:
                if status.state == FeatureState.MEASURING:
                    self._status("sensor_measuring")
                    measuring = True
                    break
                elif status.status_value in (
                    FeatureStatusValue.NO_RELIABLE_PPG_SIGNAL,
                    FeatureStatusValue.COLD_FINGERS,
                    FeatureStatusValue.TOO_MUCH_MOVEMENT,
                ):
                    self._msg(f"  Sensor status: {FeatureStatusValue(status.status_value).name}")
            await asyncio.sleep(3.0)

        if measuring:
            # Wait for session to complete
            self._msg("  Measuring... session runs for ~60s on the ring.")
            while asyncio.get_running_loop().time() - start < duration + 30:
                status = await self.get_feature_status(FeatureId.DAYTIME_HR)
                if status and status.state == FeatureState.IDLE:
                    break
                await asyncio.sleep(5.0)
            self._status("sensor_done")
        else:
            self._status("sensor_failed")

        return measuring

    async def start_spo2_session(self) -> bool:
        """Trigger an SpO2 measurement session.  Similar to heart rate."""
        self._msg("Starting SpO2 session...")
        result = await self.enable_feature(FeatureId.SPO2, FeatureMode.REQUESTED)
        await self.subscribe_feature(FeatureId.SPO2, FeatureSubscriptionMode.LATEST)

        self._status("sensor_waiting")
        start = asyncio.get_running_loop().time()
        while asyncio.get_running_loop().time() - start < 60:
            status = await self.get_feature_status(FeatureId.SPO2)
            if status and status.state == FeatureState.MEASURING:
                self._status("sensor_measuring")
                return True
            await asyncio.sleep(3.0)

        self._status("sensor_failed")
        return False

    # -- ring mode -----------------------------------------------------------

    async def set_ring_mode(self, mode: RingMode | int) -> int:
        """Set the ring operating mode: NORMAL, FAST_HEART_RATE, DEEP_SLEEP."""
        resp = await self._send_packet(
            PacketTag.SET_RING_MODE,
            bytes((int(mode),)),
            expected_tag=PacketTag.SET_RING_MODE_RESPONSE,
        )
        if resp and len(resp.payload) >= 2:
            return struct.unpack_from("<H", resp.payload, 0)[0]
        return -1

    # -- notification flags --------------------------------------------------

    async def set_notification_flags(self, flags: int = 0x3F) -> int:
        """Set notification flags.  0x3F = basic, 0xFF = all."""
        resp = await self._send_packet(
            PacketTag.SET_NOTIFICATION,
            bytes((flags & 0xFF,)),
            expected_tag=PacketTag.SET_NOTIFICATION_RESPONSE,
        )
        return resp.payload[0] if resp and resp.payload else -1

    # -- realtime measurements -----------------------------------------------

    async def set_realtime_measurements(self, enable: bool = True) -> int:
        """Enable or disable realtime measurement notifications."""
        resp = await self._send_packet(
            PacketTag.SET_REALTIME_MEASUREMENTS,
            bytes((0x01 if enable else 0x00,)),
            expected_tag=PacketTag.SET_REALTIME_MEASUREMENTS_RESPONSE,
        )
        return resp.payload[0] if resp and resp.payload else -1

    # -- bundling ------------------------------------------------------------

    async def set_bundling(self, enabled: bool) -> bool:
        """Enable or disable event bundling."""
        resp = await self._send_extended(
            ExtendedCommand.SET_BUNDLING_STATUS,
            bytes((1 if enabled else 0,)),
            expected_command=ExtendedCommand.SET_BUNDLING_STATUS_RESPONSE,
        )
        return bool(resp.payload[1]) if resp and len(resp.payload) >= 2 else False

    # -- sleep analysis ------------------------------------------------------

    async def check_sleep_analysis(self, force: bool = False) -> int:
        """Check or force sleep analysis.  Returns status byte."""
        resp = await self._send_packet(
            PacketTag.CHECK_SLEEP_ANALYSIS,
            bytes((1 if force else 0,)),
            expected_tag=PacketTag.CHECK_SLEEP_ANALYSIS_RESPONSE,
        )
        return resp.payload[0] if resp and resp.payload else -1

    # -- self test -----------------------------------------------------------

    async def run_self_test(self, mask: int = 0xFFFFFFFF) -> bytes:
        """Run hardware self-test.  Returns result payload."""
        resp = await self._send_packet(
            PacketTag.RUN_SELF_TEST,
            struct.pack("<I", mask),
            expected_tag=PacketTag.RUN_SELF_TEST_RESPONSE,
        )
        return resp.payload if resp else b""

    # -- user info -----------------------------------------------------------

    async def set_user_info(
        self,
        *,
        gender: int | None = None,
        height_cm: int | None = None,
        weight_kg: int | None = None,
        date_of_birth: date | datetime | None = None,
        imperial: bool | None = None,
    ) -> dict[str, int]:
        """Set user profile information on the ring.

        Parameters
        ----------
        gender : 0=female, 1=male
        height_cm : height in centimeters
        weight_kg : weight in kilograms
        date_of_birth : date or datetime
        imperial : True for imperial units, False for metric

        Returns dict of {field: result_code} where 0 = success.
        """
        results = {}

        if gender is not None:
            resp = await self._send_packet(
                PacketTag.SET_USER_INFO,
                bytes((UserInfoType.GENDER,)) + struct.pack("<B", gender & 0xFF),
                expected_tag=PacketTag.SET_USER_INFO_RESPONSE,
            )
            results["gender"] = resp.payload[1] if resp and len(resp.payload) >= 2 else -1

        if height_cm is not None:
            resp = await self._send_packet(
                PacketTag.SET_USER_INFO,
                bytes((UserInfoType.HEIGHT,)) + struct.pack("<H", height_cm),
                expected_tag=PacketTag.SET_USER_INFO_RESPONSE,
            )
            results["height"] = resp.payload[1] if resp and len(resp.payload) >= 2 else -1

        if weight_kg is not None:
            resp = await self._send_packet(
                PacketTag.SET_USER_INFO,
                bytes((UserInfoType.WEIGHT,)) + struct.pack("<H", weight_kg),
                expected_tag=PacketTag.SET_USER_INFO_RESPONSE,
            )
            results["weight"] = resp.payload[1] if resp and len(resp.payload) >= 2 else -1

        if date_of_birth is not None:
            if isinstance(date_of_birth, datetime):
                ts = int(date_of_birth.timestamp())
            elif isinstance(date_of_birth, date):
                ts = int(datetime.combine(date_of_birth, time.min, tzinfo=timezone.utc).timestamp())
            else:
                ts = int(date_of_birth)
            resp = await self._send_packet(
                PacketTag.SET_USER_INFO,
                bytes((UserInfoType.DATE_OF_BIRTH,)) + struct.pack("<Q", ts),
                expected_tag=PacketTag.SET_USER_INFO_RESPONSE,
            )
            results["dob"] = resp.payload[1] if resp and len(resp.payload) >= 2 else -1

        if imperial is not None:
            resp = await self._send_packet(
                PacketTag.SET_USER_INFO,
                bytes((UserInfoType.UNIT_SYSTEM,)) + struct.pack("<B", 1 if imperial else 0),
                expected_tag=PacketTag.SET_USER_INFO_RESPONSE,
            )
            results["units"] = resp.payload[1] if resp and len(resp.payload) >= 2 else -1

        if results:
            self._status("user_info_set")
        return results

    # -- auth key management (risky) -----------------------------------------

    async def set_auth_key(self, new_key: str | bytes) -> int:
        """Set a new auth key on the ring.  **Risky operation.**

        The ring must be on the charger in setup mode for this to succeed
        on a factory-reset ring.
        """
        if not self._allow_risky:
            raise PermissionError(
                "set_auth_key is gated; initialize with allow_risky_operations=True"
            )
        key_bytes = normalize_auth_key(new_key)
        resp = await self._send_packet(
            PacketTag.SET_AUTH_KEY,
            key_bytes,
            expected_tag=PacketTag.SET_AUTH_KEY_RESPONSE,
        )
        if resp and resp.payload:
            result = resp.payload[0]
            if result == 0:
                self._auth_key = key_bytes
                self._msg("Auth key updated successfully.")
            return result
        return -1

    # -- event sync ----------------------------------------------------------

    async def sync_events_raw(
        self,
        start_timestamp: int = 0,
        *,
        max_pages: int = 100,
        page_timeout: float = 15.0,
    ) -> list[EventPacket]:
        """Sync all stored events from the ring.

        Returns a flat list of EventPacket objects.  Automatically paginates
        until all events are retrieved.
        """
        self._status("syncing")
        all_events: list[EventPacket] = []
        cursor = start_timestamp
        page_num = 0

        while page_num < max_pages:
            page_num += 1
            async with self._request_lock:
                await self._drain()
                payload = build_get_events_payload(cursor, 0xFF, -1)
                await self._client.write_gatt_char(
                    WRITE_UUID, encode_packet(PacketTag.GET_EVENTS, payload), response=True
                )

                events: list[EventPacket] = []
                footer: BasePacket | None = None
                deadline = asyncio.get_running_loop().time() + page_timeout

                while asyncio.get_running_loop().time() < deadline:
                    try:
                        raw = await asyncio.wait_for(self._queue.get(), 3.0)
                        for f in self._decoder.feed(raw):
                            if isinstance(f, EventPacket):
                                events.append(f)
                            elif isinstance(f, BasePacket) and f.tag == PacketTag.GET_EVENTS_RESPONSE:
                                footer = f
                    except asyncio.TimeoutError:
                        break

            all_events.extend(events)

            bytes_left = 0
            events_received = 0
            if footer and len(footer.payload) >= 6:
                events_received = footer.payload[0]
                bytes_left = struct.unpack_from("<I", footer.payload, 2)[0]

            self._msg(f"  Page {page_num}: {len(events)} events (total: {len(all_events)}, bytes_left: {bytes_left})")

            if not events or bytes_left == 0 or events_received == 0:
                break

            cursor = events[-1].timestamp + 1

        self._status("sync_done")
        return all_events

    async def sync_sensor_data(
        self,
        start_timestamp: int = 0,
        **kwargs: Any,
    ) -> SensorData:
        """Sync events and decode them into a SensorData collection.

        This is the main method for retrieving all sensor readings from the ring.
        """
        raw_events = await self.sync_events_raw(start_timestamp, **kwargs)
        return self._decode_events(raw_events)

    def _decode_events(self, events: list[EventPacket]) -> SensorData:
        """Decode raw EventPackets into typed sensor readings."""
        temperature: list[TemperatureReading] = []
        heart_rate: list[HeartRateReading] = []
        spo2: list[SpO2Reading] = []
        motion: list[MotionReading] = []
        state_changes: list[StateChange] = []
        wear_events: list[WearState] = []
        debug_messages: list[str] = []

        for e in events:
            wall = (
                self.time_anchor.to_datetime(e.timestamp)
                if self.time_anchor and self.time_anchor.device_timestamp > 0
                else None
            )

            if e.tag == EventTag.TEMP_EVENT and len(e.payload) >= 6:
                finger, core, distal = parse_temperature_event(e.payload)
                temperature.append(TemperatureReading(
                    finger_c=finger,
                    core_estimate_c=core,
                    distal_c=distal,
                    timestamp=e.timestamp,
                    wall_time=wall,
                ))

            elif e.tag == EventTag.IBI_AND_AMPLITUDE_EVENT:
                hrs = parse_ibi_event(e.payload)
                if hrs:
                    heart_rate.append(HeartRateReading(
                        hr_values=hrs,
                        raw_payload=e.payload,
                        timestamp=e.timestamp,
                        wall_time=wall,
                    ))

            elif e.tag == EventTag.SPO2_EVENT:
                vals = parse_spo2_event(e.payload)
                spo2.append(SpO2Reading(
                    values=vals,
                    raw_payload=e.payload,
                    timestamp=e.timestamp,
                    wall_time=wall,
                ))

            elif e.tag == EventTag.MOTION_EVENT:
                parsed = parse_motion_event(e.payload)
                motion.append(MotionReading(
                    raw=parsed,
                    timestamp=e.timestamp,
                    wall_time=wall,
                ))

            elif e.tag == EventTag.STATE_CHANGE:
                code, desc = parse_state_change(e.payload)
                state_changes.append(StateChange(
                    state_code=code,
                    description=desc,
                    timestamp=e.timestamp,
                    wall_time=wall,
                ))

            elif e.tag == EventTag.WEAR_EVENT:
                ws = parse_wear_event(e.payload)
                wear_events.append(WearState(
                    wear_state=ws,
                    timestamp=e.timestamp,
                    wall_time=wall,
                ))

            elif e.tag == EventTag.DEBUG_EVENT:
                text = parse_debug_event(e.payload)
                if text:
                    debug_messages.append(text)

        return SensorData(
            temperature=temperature,
            heart_rate=heart_rate,
            spo2=spo2,
            motion=motion,
            state_changes=state_changes,
            wear_events=wear_events,
            debug_messages=debug_messages,
            raw_events=events,
        )

    # -- risky operations (gated) -------------------------------------------

    async def factory_reset(self) -> int:
        """Factory reset the ring.  **Destroys all data and bonds.**"""
        if not self._allow_risky:
            raise PermissionError(
                "factory_reset is gated; initialize with allow_risky_operations=True"
            )
        resp = await self._send_packet(
            PacketTag.FACTORY_RESET,
            expected_tag=PacketTag.FACTORY_RESET_RESPONSE,
        )
        if resp and len(resp.payload) >= 2:
            return struct.unpack_from("<H", resp.payload, 0)[0]
        return -1

    async def enable_flight_mode(self) -> None:
        """Enable flight mode (disables wireless).  **Risky.**"""
        if not self._allow_risky:
            raise PermissionError(
                "enable_flight_mode is gated; initialize with allow_risky_operations=True"
            )
        await self._send_packet(
            PacketTag.ENABLE_FLIGHT_MODE, bytes.fromhex("6027")
        )
