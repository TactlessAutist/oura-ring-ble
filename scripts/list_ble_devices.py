from __future__ import annotations

import argparse
import asyncio

from bleak import BleakScanner


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="List nearby BLE devices as seen by Bleak.")
    parser.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        help="BLE scan duration in seconds.",
    )
    parser.add_argument(
        "--use-bdaddr",
        action="store_true",
        help="On macOS, ask Bleak to use Bluetooth addresses instead of CoreBluetooth UUIDs. "
        "This relies on an undocumented API and may not work on every macOS release.",
    )
    return parser.parse_args()


async def main_async() -> int:
    args = parse_args()
    kwargs = {"cb": {"use_bdaddr": True}} if args.use_bdaddr else {}
    devices = await BleakScanner.discover(timeout=args.timeout, **kwargs)
    if not devices:
        print("No BLE devices discovered.")
        return 1
    def sort_key(device) -> tuple[int, str]:
        rssi = getattr(device, "rssi", None)
        score = rssi if isinstance(rssi, int) else -999
        return (score, str(device.address))

    for device in sorted(devices, key=sort_key, reverse=True):
        print(
            f"name={device.name!r} address={device.address} rssi={getattr(device, 'rssi', None)}"
        )
    return 0


def main() -> int:
    return asyncio.run(main_async())


if __name__ == "__main__":
    raise SystemExit(main())
