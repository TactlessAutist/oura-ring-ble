from __future__ import annotations

import argparse
import asyncio
from datetime import datetime

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice


WRITE_UUID = "98ed0002-a541-11e4-b6a0-0002a5d5c51b"
NOTIFY_UUID = "98ed0003-a541-11e4-b6a0-0002a5d5c51b"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Debug raw Oura BLE transport by scanning, connecting, and sending harmless requests."
    )
    parser.add_argument(
        "--name",
        default="Oura Ring 4",
        help="Preferred advertised device name to select from the current scan.",
    )
    parser.add_argument(
        "--address",
        default=None,
        help="Optional current advertised address to match exactly.",
    )
    parser.add_argument(
        "--scan-timeout",
        type=float,
        default=30.0,
        help="Total BLE discovery budget in seconds. Use 0 to poll indefinitely until the ring appears.",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=5.0,
        help="Short discovery window in seconds. The script connects as soon as the ring appears.",
    )
    parser.add_argument(
        "--connect-timeout",
        type=float,
        default=30.0,
        help="BLE connection timeout in seconds.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Per-command response wait time in seconds after the BLE link is already connected.",
    )
    parser.add_argument(
        "--use-bdaddr",
        action="store_true",
        help="On macOS, ask Bleak to use Bluetooth addresses instead of CoreBluetooth UUIDs.",
    )
    return parser.parse_args()


def scanner_kwargs(use_bdaddr: bool) -> dict:
    if use_bdaddr:
        return {"cb": {"use_bdaddr": True}}
    return {}


def _normalized_name(device: BLEDevice, advertisement_name: str | None = None) -> str:
    return (advertisement_name or device.name or "").strip().lower()


async def resolve_device(
    address: str | None,
    name: str | None,
    scan_timeout: float,
    poll_interval: float,
    use_bdaddr: bool,
) -> BLEDevice:
    loop = asyncio.get_running_loop()
    deadline = None if scan_timeout <= 0 else loop.time() + scan_timeout
    poll_interval = max(0.25, poll_interval)
    while True:
        if deadline is None:
            remaining = poll_interval
        else:
            remaining = deadline - loop.time()
        if remaining <= 0:
            break
        timeout = min(poll_interval, remaining)

        if address:
            device = await BleakScanner.find_device_by_address(
                address,
                timeout=timeout,
                **scanner_kwargs(use_bdaddr),
            )
            if device is not None:
                return device

        def match(device: BLEDevice, advertisement_data: object) -> bool:
            adv_name = getattr(advertisement_data, "local_name", None)
            normalized_name = _normalized_name(device, adv_name)
            if name and normalized_name == name.strip().lower():
                return True
            return "oura" in normalized_name

        device = await BleakScanner.find_device_by_filter(
            match,
            timeout=timeout,
            **scanner_kwargs(use_bdaddr),
        )
        if device is not None:
            return device

    raise RuntimeError(
        "No matching ring was detected before the scan budget expired. "
        "Keep the ring on the charger, move the phone away or turn its Bluetooth off, and try again."
    )


def packet(tag: int, payload: bytes = b"") -> bytes:
    return bytes((tag, len(payload))) + payload


async def send_and_wait(
    client: BleakClient,
    queue: asyncio.Queue[bytes],
    *,
    label: str,
    data: bytes,
    write_handle: str,
    timeout: float,
) -> list[bytes]:
    while not queue.empty():
        queue.get_nowait()

    print(f"{label}: TX {data.hex()}")
    started = asyncio.get_running_loop().time()
    await client.write_gatt_char(write_handle, data, response=True)
    received: list[bytes] = []
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        try:
            raw = await asyncio.wait_for(queue.get(), remaining)
        except asyncio.TimeoutError:
            break
        received.append(raw)
    if not received:
        elapsed = asyncio.get_running_loop().time() - started
        print(f"{label}: RX <none> after {elapsed:.2f}s")
    else:
        for raw in received:
            print(f"{label}: RX {raw.hex()}")
        elapsed = asyncio.get_running_loop().time() - started
        print(f"{label}: completed in {elapsed:.2f}s")
    print("")
    return received


async def main_async() -> int:
    args = parse_args()
    device = await resolve_device(
        args.address,
        args.name,
        args.scan_timeout,
        args.poll_interval,
        args.use_bdaddr,
    )
    print(f"Selected device: name={device.name!r} address={device.address}")

    queue: asyncio.Queue[bytes] = asyncio.Queue()

    def callback(_: object, data: bytearray) -> None:
        queue.put_nowait(bytes(data))

    connect_started = asyncio.get_running_loop().time()
    async with BleakClient(device, timeout=args.connect_timeout) as client:
        connect_elapsed = asyncio.get_running_loop().time() - connect_started
        print("Connected")
        print(f"Connect+service discovery completed in {connect_elapsed:.2f}s")
        print("GATT characteristics:")
        for service in client.services:
            for characteristic in service.characteristics:
                print(
                    f"  service={service.uuid} handle=0x{characteristic.handle:04x} "
                    f"uuid={characteristic.uuid} properties={','.join(characteristic.properties)}"
                )
        print("")

        await client.start_notify(NOTIFY_UUID, callback)
        print(f"Subscribed to {NOTIFY_UUID}")
        print("")

        await send_and_wait(
            client,
            queue,
            label="get_firmware_version",
            data=packet(0x08, b"\x00\x00\x00"),
            write_handle=WRITE_UUID,
            timeout=args.timeout,
        )
        await send_and_wait(
            client,
            queue,
            label="get_battery_level",
            data=packet(0x0C),
            write_handle=WRITE_UUID,
            timeout=args.timeout,
        )
        await send_and_wait(
            client,
            queue,
            label="get_auth_nonce",
            data=packet(0x2F, b"\x2B"),
            write_handle=WRITE_UUID,
            timeout=args.timeout,
        )
        await client.stop_notify(NOTIFY_UUID)

    print(f"Finished at {datetime.now().isoformat(timespec='seconds')}")
    return 0


def main() -> int:
    return asyncio.run(main_async())


if __name__ == "__main__":
    raise SystemExit(main())
