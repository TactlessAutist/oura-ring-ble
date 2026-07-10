from __future__ import annotations

import asyncio
import struct
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, time, timezone
from typing import Any

from .crypto import encrypt_auth_nonce, normalize_auth_key
from .enums import (
    AuthenticationResult,
    DfuBlockType,
    DfuMode,
    ExtendedCommand,
    FeatureId,
    FeatureSubscriptionMode,
    PacketTag,
    ProductInfoRequest,
    RingManufacturingMode,
    RingMode,
    UserInfoType,
)
from .models import (
    BasePacket,
    BatteryInfo,
    EventPacket,
    EventSyncPage,
    EventSyncResult,
    ExtendedResponse,
    FeatureStatus,
    FirmwareInfo,
    ProductInfo,
    TimeAnchor,
)
from .protocol import (
    NOTIFY_HANDLE,
    NOTIFY_UUID,
    WRITE_HANDLE,
    WRITE_UUID,
    NotificationDecoder,
    build_extended_payload,
    build_get_events_payload,
    build_sync_time_payload,
    drain_matching,
    encode_packet,
    parse_battery_info,
    parse_extended_response,
    parse_feature_status,
    parse_firmware_info,
    parse_get_events_footer,
    parse_sync_time_response,
)

try:
    from bleak import BleakClient, BleakScanner
except ImportError:  # pragma: no cover - exercised only when bleak is absent.
    BleakClient = None
    BleakScanner = None


class OuraRing4Client:
    def __init__(
        self,
        address: str | Any | None,
        auth_key: bytes | bytearray | memoryview | str | None = None,
        *,
        device_name: str | None = None,
        allow_risky_operations: bool = False,
        write_handle: int | str = WRITE_UUID,
        notify_handle: int | str = NOTIFY_UUID,
        bleak_client_kwargs: dict[str, Any] | None = None,
        scanner_kwargs: dict[str, Any] | None = None,
        connect_scan_timeout: float = 10.0,
        connect_scan_interval: float = 5.0,
    ) -> None:
        self.address = address
        self.device_name = device_name
        self.auth_key = normalize_auth_key(auth_key) if auth_key is not None else None
        self.allow_risky_operations = allow_risky_operations
        self.write_handle = write_handle
        self.notify_handle = notify_handle
        self._bleak_client_kwargs = bleak_client_kwargs or {}
        self._scanner_kwargs = scanner_kwargs or {}
        self._connect_scan_timeout = connect_scan_timeout
        self._connect_scan_interval = max(0.25, connect_scan_interval)
        self._client: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._decoder = NotificationDecoder()
        self._request_lock = asyncio.Lock()
        self._response_queue: asyncio.Queue[BasePacket] = asyncio.Queue()
        self._pending_responses: deque[BasePacket] = deque()
        self._event_listeners: set[asyncio.Queue[EventPacket]] = set()
        self.time_anchor: TimeAnchor | None = None

    async def __aenter__(self) -> OuraRing4Client:
        await self.connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.disconnect()

    @property
    def is_connected(self) -> bool:
        return bool(self._client and self._client.is_connected)

    @staticmethod
    async def discover(timeout: float = 5.0) -> list[Any]:
        if BleakScanner is None:
            raise RuntimeError("bleak is required to scan for BLE devices")
        devices = await BleakScanner.discover(timeout=timeout)
        return [
            device
            for device in devices
            if "oura" in ((device.name or "") + " " + (getattr(device, "address", "") or "")).lower()
        ]

    def _select_named_device(self, devices: list[Any]) -> Any | None:
        exact_matches = [
            device
            for device in devices
            if (getattr(device, "name", None) or "").strip().lower() == self.device_name.strip().lower()
        ]
        if len(exact_matches) == 1:
            return exact_matches[0]
        oura_matches = [
            device
            for device in devices
            if "oura" in ((getattr(device, "name", None) or "")).lower()
        ]
        if len(oura_matches) == 1:
            return oura_matches[0]
        return None

    async def _discover_device_by_name(self) -> Any | None:
        if BleakScanner is None or not self.device_name:
            return None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._connect_scan_timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            timeout = min(self._connect_scan_interval, remaining)

            def match(device: Any, advertisement_data: Any) -> bool:
                normalized_name = (
                    getattr(advertisement_data, "local_name", None)
                    or getattr(device, "name", None)
                    or ""
                ).strip().lower()
                if normalized_name == self.device_name.strip().lower():
                    return True
                return "oura" in normalized_name

            device = await BleakScanner.find_device_by_filter(
                match,
                timeout=timeout,
                **self._scanner_kwargs,
            )
            if device is not None:
                return device

    async def connect(self) -> None:
        if BleakClient is None:
            raise RuntimeError("bleak is required to connect to the ring")
        if self.is_connected:
            return
        self._loop = asyncio.get_running_loop()
        address_or_device = self.address
        if isinstance(self.address, str) and BleakScanner is not None:
            device = await BleakScanner.find_device_by_address(
                self.address,
                timeout=self._connect_scan_timeout,
                **self._scanner_kwargs,
            )
            if device is not None:
                address_or_device = device
            elif self.device_name:
                named_device = await self._discover_device_by_name()
                if named_device is not None:
                    address_or_device = named_device
        elif self.address is None and self.device_name:
            named_device = await self._discover_device_by_name()
            if named_device is None:
                raise RuntimeError(
                    f"device_name={self.device_name!r} was not found during BLE scan"
                )
            address_or_device = named_device
        self._client = BleakClient(address_or_device, **self._bleak_client_kwargs)
        await self._client.connect()
        await self._client.start_notify(self.notify_handle, self._notification_callback)

    async def disconnect(self) -> None:
        if not self._client:
            return
        if self.is_connected:
            try:
                await self._client.stop_notify(self.notify_handle)
            except Exception:
                pass
            await self._client.disconnect()
        self._client = None

    def _notification_callback(self, _: Any, data: bytearray) -> None:
        if self._loop is None:
            return
        self._loop.call_soon_threadsafe(self._consume_notification, bytes(data))

    def _consume_notification(self, data: bytes) -> None:
        for frame in self._decoder.feed(data):
            if isinstance(frame, EventPacket):
                self._publish_event(frame)
            else:
                self._response_queue.put_nowait(frame)

    def _publish_event(self, event: EventPacket) -> None:
        for queue in tuple(self._event_listeners):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                continue

    def _require_connection(self) -> None:
        if not self.is_connected:
            raise RuntimeError("client is not connected")

    def _require_risky(self, operation: str) -> None:
        if not self.allow_risky_operations:
            raise PermissionError(
                f"{operation} is gated; initialize with allow_risky_operations=True to enable it"
            )

    async def write_raw(
        self,
        payload: bytes,
        *,
        handle: int | None = None,
        response: bool = True,
    ) -> None:
        self._require_connection()
        await self._client.write_gatt_char(handle or self.write_handle, bytes(payload), response=response)

    async def send_raw_request(
        self,
        tag: int,
        payload: bytes = b"",
        *,
        handle: int | None = None,
        response: bool = True,
    ) -> None:
        await self.write_raw(encode_packet(tag, payload), handle=handle, response=response)

    async def _wait_for_response(
        self,
        predicate: Any,
        timeout: float = 10.0,
    ) -> BasePacket:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            for _ in range(len(self._pending_responses)):
                packet = self._pending_responses.popleft()
                if predicate(packet):
                    return packet
                self._pending_responses.append(packet)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for response")
            packet = await asyncio.wait_for(self._response_queue.get(), remaining)
            if predicate(packet):
                return packet
            self._pending_responses.append(packet)

    async def _send_request(
        self,
        tag: int,
        payload: bytes = b"",
        *,
        expected_tag: int | None = None,
        timeout: float = 10.0,
    ) -> BasePacket | None:
        async with self._request_lock:
            await self.send_raw_request(tag, payload)
            if expected_tag is None:
                return None
            return await self._wait_for_response(lambda packet: packet.tag == expected_tag, timeout=timeout)

    async def _send_extended_request(
        self,
        command: int,
        payload: bytes = b"",
        *,
        expected_command: int | None = None,
        timeout: float = 10.0,
    ) -> ExtendedResponse | None:
        async with self._request_lock:
            await self.send_raw_request(
                PacketTag.EXTENDED_REQUEST,
                build_extended_payload(command, payload),
            )
            if expected_command is None:
                return None
            packet = await self._wait_for_response(
                lambda item: item.tag == PacketTag.EXTENDED_REQUEST
                and bool(item.payload)
                and item.payload[0] == expected_command,
                timeout=timeout,
            )
            return parse_extended_response(packet)

    def add_event_listener(self, max_queue_size: int = 0) -> asyncio.Queue[EventPacket]:
        queue: asyncio.Queue[EventPacket] = asyncio.Queue(maxsize=max_queue_size)
        self._event_listeners.add(queue)
        return queue

    def remove_event_listener(self, queue: asyncio.Queue[EventPacket]) -> None:
        self._event_listeners.discard(queue)

    async def iter_events(self, max_queue_size: int = 0) -> AsyncIterator[EventPacket]:
        queue = self.add_event_listener(max_queue_size=max_queue_size)
        try:
            while True:
                yield await queue.get()
        finally:
            self.remove_event_listener(queue)

    @asynccontextmanager
    async def event_listener(self, max_queue_size: int = 0) -> AsyncIterator[asyncio.Queue[EventPacket]]:
        queue = self.add_event_listener(max_queue_size=max_queue_size)
        try:
            yield queue
        finally:
            self.remove_event_listener(queue)

    async def get_firmware_version(self, *, timeout: float = 10.0) -> FirmwareInfo:
        packet = await self._send_request(
            PacketTag.GET_FIRMWARE_VERSION,
            b"\x00\x00\x00",
            expected_tag=PacketTag.GET_FIRMWARE_VERSION_RESPONSE,
            timeout=timeout,
        )
        return parse_firmware_info(packet.payload)

    async def run_self_test(
        self,
        payload: bytes = b"\xff\xff\xff\xff",
        *,
        timeout: float = 10.0,
    ) -> bytes:
        packet = await self._send_request(
            PacketTag.RUN_SELF_TEST,
            payload,
            expected_tag=PacketTag.RUN_SELF_TEST_RESPONSE,
            timeout=timeout,
        )
        return packet.payload

    async def get_battery_level(self, *, timeout: float = 10.0) -> BatteryInfo:
        packet = await self._send_request(
            PacketTag.GET_BATTERY_LEVEL,
            expected_tag=PacketTag.GET_BATTERY_LEVEL_RESPONSE,
            timeout=timeout,
        )
        return parse_battery_info(packet.payload)

    async def start_firmware_update(self, flags: int = 0x00, *, timeout: float = 10.0) -> int:
        self._require_risky("start_firmware_update")
        packet = await self._send_request(
            PacketTag.START_FIRMWARE_UPDATE,
            bytes((flags & 0xFF,)),
            expected_tag=PacketTag.START_FIRMWARE_UPDATE_RESPONSE,
            timeout=timeout,
        )
        return packet.payload[0]

    async def get_events(
        self,
        start_timestamp: int,
        *,
        maximum_number_of_events: int = 0xFF,
        marker: int = -1,
        timeout: float = 15.0,
    ) -> EventSyncPage:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        async with self._request_lock:
            async with self.event_listener() as queue:
                await self.send_raw_request(
                    PacketTag.GET_EVENTS,
                    build_get_events_payload(start_timestamp, maximum_number_of_events, marker),
                )
                events: list[EventPacket] = []
                while True:
                    footer = drain_matching(self._pending_responses, PacketTag.GET_EVENTS_RESPONSE)
                    if footer is not None:
                        page = parse_get_events_footer(footer.payload)
                        return replace(page, events=events)
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise TimeoutError("timed out waiting for events footer")
                    response_task = asyncio.create_task(self._response_queue.get())
                    event_task = asyncio.create_task(queue.get())
                    done, pending = await asyncio.wait(
                        {response_task, event_task},
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        for task in pending:
                            task.cancel()
                        raise TimeoutError("timed out waiting for get-events traffic")
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    if response_task in done:
                        packet = response_task.result()
                        if packet.tag == PacketTag.GET_EVENTS_RESPONSE:
                            page = parse_get_events_footer(packet.payload)
                            return replace(page, events=events)
                        self._pending_responses.append(packet)
                    if event_task in done:
                        events.append(event_task.result())

    async def sync_events(
        self,
        start_timestamp: int = 0,
        *,
        maximum_number_of_events: int = 0xFF,
        timeout: float = 15.0,
    ) -> EventSyncResult:
        pages: list[EventSyncPage] = []
        events: list[EventPacket] = []
        cursor = start_timestamp
        while True:
            page = await self.get_events(
                cursor,
                maximum_number_of_events=maximum_number_of_events,
                timeout=timeout,
            )
            pages.append(page)
            events.extend(page.events)
            if not page.events:
                break
            cursor = page.events[-1].timestamp + 1
            if page.bytes_left in (None, 0) and page.events_received < maximum_number_of_events:
                break
        end_timestamp = events[-1].timestamp if events else None
        return EventSyncResult(
            pages=pages,
            events=events,
            start_timestamp=start_timestamp,
            end_timestamp=end_timestamp,
        )

    async def sync_time(
        self,
        when: datetime | None = None,
        *,
        timezone_half_hours: int | None = None,
        timeout: float = 10.0,
    ) -> TimeAnchor:
        if when is None:
            when = datetime.now().astimezone()
        elif when.tzinfo is None:
            when = when.astimezone()
        unix_timestamp = int(when.timestamp())
        if timezone_half_hours is None:
            offset = when.utcoffset() or datetime.now(timezone.utc).utcoffset() or timezone.utc.utcoffset(None)
            timezone_half_hours = int(offset.total_seconds() / 1800)
        packet = await self._send_request(
            PacketTag.SYNC_TIME,
            build_sync_time_payload(unix_timestamp, timezone_half_hours),
            expected_tag=PacketTag.SYNC_TIME_RESPONSE,
            timeout=timeout,
        )
        self.time_anchor = parse_sync_time_response(packet.payload, unix_timestamp)
        return self.time_anchor

    async def set_ble_mode(self, mode: int, *, timeout: float = 10.0) -> int:
        self._require_risky("set_ble_mode")
        packet = await self._send_request(
            PacketTag.SET_BLE_MODE,
            bytes((mode & 0xFF,)),
            expected_tag=PacketTag.SET_BLE_MODE_RESPONSE,
            timeout=timeout,
        )
        return packet.payload[0]

    async def get_product_info(
        self,
        request_type: ProductInfoRequest | bytes,
        *,
        timeout: float = 10.0,
    ) -> ProductInfo:
        request_bytes = request_type.value if isinstance(request_type, ProductInfoRequest) else bytes(request_type)
        if len(request_bytes) != 3:
            raise ValueError("product-info request type must be 3 bytes")
        packet = await self._send_request(
            PacketTag.GET_PRODUCT_INFO,
            request_bytes,
            expected_tag=PacketTag.GET_PRODUCT_INFO_RESPONSE,
            timeout=timeout,
        )
        return ProductInfo(request_type=request_bytes, raw=packet.payload)

    async def factory_reset(self, *, timeout: float = 10.0) -> int:
        self._require_risky("factory_reset")
        packet = await self._send_request(
            PacketTag.FACTORY_RESET,
            expected_tag=PacketTag.FACTORY_RESET_RESPONSE,
            timeout=timeout,
        )
        return struct.unpack_from("<H", packet.payload, 0)[0]

    async def set_notification_flags(self, flags: int = 0x3F, *, timeout: float = 10.0) -> int:
        packet = await self._send_request(
            PacketTag.SET_NOTIFICATION,
            bytes((flags & 0xFF,)),
            expected_tag=PacketTag.SET_NOTIFICATION_RESPONSE,
            timeout=timeout,
        )
        return packet.payload[0]

    async def set_user_info(
        self,
        info_type: UserInfoType | int,
        value: int | date | datetime,
        *,
        timeout: float = 10.0,
    ) -> tuple[int, int]:
        self._require_risky("set_user_info")
        info_type_int = int(info_type)
        if info_type_int in (UserInfoType.GENDER, UserInfoType.UNIT_SYSTEM):
            data = struct.pack("<B", int(value))
        elif info_type_int in (UserInfoType.HEIGHT, UserInfoType.WEIGHT):
            data = struct.pack("<H", int(value))
        elif info_type_int == UserInfoType.DATE_OF_BIRTH:
            if isinstance(value, datetime):
                timestamp = int(value.timestamp())
            elif isinstance(value, date):
                timestamp = int(datetime.combine(value, time.min, tzinfo=timezone.utc).timestamp())
            else:
                timestamp = int(value)
            data = struct.pack("<Q", timestamp)
        else:
            raise ValueError(f"unsupported user info type: {info_type_int}")
        packet = await self._send_request(
            PacketTag.SET_USER_INFO,
            bytes((info_type_int,)) + data,
            expected_tag=PacketTag.SET_USER_INFO_RESPONSE,
            timeout=timeout,
        )
        return packet.payload[0], packet.payload[1]

    async def set_auth_key(
        self,
        auth_key: bytes | bytearray | memoryview | str,
        *,
        timeout: float = 10.0,
    ) -> int:
        self._require_risky("set_auth_key")
        auth_key_bytes = normalize_auth_key(auth_key)
        packet = await self._send_request(
            PacketTag.SET_AUTH_KEY,
            auth_key_bytes,
            expected_tag=PacketTag.SET_AUTH_KEY_RESPONSE,
            timeout=timeout,
        )
        self.auth_key = auth_key_bytes
        return packet.payload[0]

    async def enable_flight_mode(self, *, timeout: float = 10.0) -> None:
        self._require_risky("enable_flight_mode")
        await self._send_request(PacketTag.ENABLE_FLIGHT_MODE, bytes.fromhex("6027"), timeout=timeout)

    async def get_capabilities(self, page: int = 0xFF, *, timeout: float = 10.0) -> bytes:
        response = await self._send_extended_request(
            ExtendedCommand.GET_CAPABILITIES,
            bytes((page & 0xFF,)),
            expected_command=ExtendedCommand.GET_CAPABILITIES_RESPONSE,
            timeout=timeout,
        )
        return response.payload

    async def set_bundling_enabled(self, enabled: bool, *, timeout: float = 10.0) -> bool:
        response = await self._send_extended_request(
            ExtendedCommand.SET_BUNDLING_STATUS,
            bytes((1 if enabled else 0,)),
            expected_command=ExtendedCommand.SET_BUNDLING_STATUS_RESPONSE,
            timeout=timeout,
        )
        return bool(response.payload[0])

    async def get_feature_status(
        self,
        feature_id: FeatureId | int,
        *,
        timeout: float = 10.0,
    ) -> FeatureStatus:
        response = await self._send_extended_request(
            ExtendedCommand.GET_FEATURE_STATUS,
            bytes((int(feature_id),)),
            expected_command=ExtendedCommand.GET_FEATURE_STATUS_RESPONSE,
            timeout=timeout,
        )
        return parse_feature_status(response.payload)

    async def set_feature_mode(
        self,
        feature_id: FeatureId | int,
        mode: int,
        *,
        wait_for_response: bool = False,
        timeout: float = 10.0,
    ) -> bytes | None:
        response = await self._send_extended_request(
            ExtendedCommand.SET_FEATURE_MODE,
            bytes((int(feature_id), mode & 0xFF)),
            expected_command=ExtendedCommand.SET_FEATURE_MODE_RESPONSE if wait_for_response else None,
            timeout=timeout,
        )
        return response.payload if response else None

    async def set_feature_subscription(
        self,
        feature_id: FeatureId | int,
        subscription_mode: FeatureSubscriptionMode | int,
        *,
        timeout: float = 10.0,
    ) -> int:
        response = await self._send_extended_request(
            ExtendedCommand.SET_FEATURE_SUBSCRIPTION,
            bytes((int(feature_id), int(subscription_mode))),
            expected_command=ExtendedCommand.SET_FEATURE_SUBSCRIPTION_RESPONSE,
            timeout=timeout,
        )
        return response.payload[1]

    async def set_feature_parameters(
        self,
        feature_id: FeatureId | int,
        payload: bytes,
        *,
        timeout: float = 10.0,
    ) -> int:
        response = await self._send_extended_request(
            ExtendedCommand.SET_FEATURE_PARAMETERS,
            bytes((int(feature_id),)) + bytes(payload),
            expected_command=ExtendedCommand.SET_FEATURE_PARAMETERS_RESPONSE,
            timeout=timeout,
        )
        return response.payload[1]

    async def get_auth_nonce(self, *, timeout: float = 10.0) -> bytes:
        response = await self._send_extended_request(
            ExtendedCommand.GET_AUTH_NONCE,
            expected_command=ExtendedCommand.GET_AUTH_NONCE_RESPONSE,
            timeout=timeout,
        )
        return response.payload

    async def authenticate(
        self,
        auth_key: bytes | bytearray | memoryview | str | None = None,
        *,
        timeout: float = 10.0,
    ) -> AuthenticationResult | int:
        key = normalize_auth_key(auth_key) if auth_key is not None else self.auth_key
        if key is None:
            raise ValueError("authenticate requires auth_key or client auth_key")
        nonce = await self.get_auth_nonce(timeout=timeout)
        encrypted_nonce = encrypt_auth_nonce(key, nonce)
        response = await self._send_extended_request(
            ExtendedCommand.AUTHENTICATE,
            encrypted_nonce,
            expected_command=ExtendedCommand.AUTHENTICATE_RESPONSE,
            timeout=timeout,
        )
        self.auth_key = key
        result = response.payload[0]
        try:
            return AuthenticationResult(result)
        except ValueError:
            return result

    async def set_realtime_measurements(self, payload: bytes = b"", *, timeout: float = 10.0) -> bytes:
        packet = await self._send_request(
            PacketTag.SET_REALTIME_MEASUREMENTS,
            payload,
            expected_tag=PacketTag.SET_REALTIME_MEASUREMENTS_RESPONSE,
            timeout=timeout,
        )
        return packet.payload

    async def check_sleep_analysis(self, force_sleep_analysis: bool = False, *, timeout: float = 10.0) -> int:
        packet = await self._send_request(
            PacketTag.CHECK_SLEEP_ANALYSIS,
            bytes((1 if force_sleep_analysis else 0,)),
            expected_tag=PacketTag.CHECK_SLEEP_ANALYSIS_RESPONSE,
            timeout=timeout,
        )
        return packet.payload[0]

    async def set_ring_mode(self, mode: RingMode | int, *, timeout: float = 10.0) -> int:
        packet = await self._send_request(
            PacketTag.SET_RING_MODE,
            bytes((int(mode),)),
            expected_tag=PacketTag.SET_RING_MODE_RESPONSE,
            timeout=timeout,
        )
        return struct.unpack_from("<H", packet.payload, 0)[0]

    async def set_manufacturing_info(
        self,
        mode: RingManufacturingMode | bytes,
        *,
        timeout: float = 10.0,
    ) -> int:
        self._require_risky("set_manufacturing_info")
        payload = mode.value if isinstance(mode, RingManufacturingMode) else bytes(mode)
        if len(payload) != 4:
            raise ValueError("manufacturing mode must be 4 bytes")
        packet = await self._send_request(
            PacketTag.SET_MANUFACTURING_INFO,
            payload,
            expected_tag=PacketTag.SET_MANUFACTURING_INFO_RESPONSE,
            timeout=timeout,
        )
        return packet.payload[0]

    async def sync_manufacturing_info(self, *, timeout: float = 10.0) -> int:
        self._require_risky("sync_manufacturing_info")
        packet = await self._send_request(
            PacketTag.SYNC_MANUFACTURING_INFO,
            expected_tag=PacketTag.SYNC_MANUFACTURING_INFO_RESPONSE,
            timeout=timeout,
        )
        return packet.payload[0]

    async def dfu_reset(self, *, timeout: float = 10.0) -> None:
        self._require_risky("dfu_reset")
        await self._send_request(PacketTag.DFU, bytes((DfuMode.RESET,)), timeout=timeout)

    async def dfu_start(
        self,
        application_id: int,
        version: tuple[int, int, int],
        start_address: int,
        image_length: int,
        *,
        timeout: float = 10.0,
    ) -> None:
        self._require_risky("dfu_start")
        payload = struct.pack(
            "<BBBBBii",
            DfuMode.START,
            application_id & 0xFF,
            version[0] & 0xFF,
            version[1] & 0xFF,
            version[2] & 0xFF,
            start_address,
            image_length,
        )
        await self._send_request(PacketTag.DFU, payload, timeout=timeout)

    async def dfu_block_transfer(
        self,
        application_id: int,
        block_type: DfuBlockType | int,
        block_index: int,
        block_size: int,
        number_of_packets: int,
        crc32: int,
        *,
        timeout: float = 10.0,
    ) -> None:
        self._require_risky("dfu_block_transfer")
        payload = struct.pack(
            "<BBBHHBi",
            DfuMode.BLOCK_TRANSFER,
            application_id & 0xFF,
            int(block_type) & 0xFF,
            block_index & 0xFFFF,
            block_size & 0xFFFF,
            number_of_packets & 0xFF,
            crc32,
        )
        await self._send_request(PacketTag.DFU, payload, timeout=timeout)

    async def dfu_activate(
        self,
        application_id: int,
        crc32: int,
        force_flags: int | None = None,
        *,
        timeout: float = 10.0,
    ) -> None:
        self._require_risky("dfu_activate")
        payload = struct.pack("<BBi", DfuMode.ACTIVATE, application_id & 0xFF, crc32)
        if force_flags is not None:
            payload += bytes((force_flags & 0xFF,))
        await self._send_request(PacketTag.DFU, payload, timeout=timeout)

    def event_datetime(self, event: EventPacket) -> datetime | None:
        if self.time_anchor is None:
            return None
        return self.time_anchor.to_datetime(event.timestamp)
