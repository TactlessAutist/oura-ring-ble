from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path

from bleak import BleakScanner
from bleak.backends.device import BLEDevice

from oura_ring_ble import AuthenticationResult, OuraRing4Client
from oura_ring_ble.storage import extract_auth_keys_from_ios_backup, extract_auth_keys_from_sqlite


DEFAULT_BACKUP_ROOT = Path.home() / "Library" / "Application Support" / "MobileSync" / "Backup"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Try extracted Oura auth keys against a live ring and report the key that authenticates."
    )
    parser.add_argument(
        "--address",
        default=os.environ.get("OURA_RING_ADDRESS"),
        help="BLE address / identifier for the ring. Defaults to $OURA_RING_ADDRESS. "
        "If the ring uses rotating private addresses, prefer --name instead.",
    )
    parser.add_argument(
        "--name",
        default=os.environ.get("OURA_RING_NAME", "Oura Ring 4"),
        help="Preferred device name to match from the current scan. Defaults to $OURA_RING_NAME or 'Oura Ring 4'.",
    )
    parser.add_argument(
        "--path",
        default=str(DEFAULT_BACKUP_ROOT),
        help="Backup root directory, device-backup directory, or assa.sqlite file.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=8.0,
        help="Per-request response timeout in seconds after the BLE link is already connected.",
    )
    parser.add_argument(
        "--scan-timeout",
        type=float,
        default=30.0,
        help="Total BLE discovery budget in seconds for each attempt when auto-resolving the ring identifier. "
        "Use 0 to poll indefinitely until the ring appears.",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=5.0,
        help="Short discovery window in seconds. The script scans in slices and connects immediately once the ring appears.",
    )
    parser.add_argument(
        "--connect-timeout",
        type=float,
        default=30.0,
        help="BLE connection timeout in seconds.",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=2,
        help="Connection/authentication retries per key.",
    )
    parser.add_argument(
        "--use-bdaddr",
        action="store_true",
        help="On macOS, ask Bleak to use Bluetooth addresses instead of CoreBluetooth UUIDs. "
        "This relies on an undocumented API and may not work on every macOS release.",
    )
    return parser.parse_args()


def load_candidate_keys(path: Path) -> list[bytes]:
    items = extract_auth_keys_from_sqlite(path) if path.is_file() else extract_auth_keys_from_ios_backup(path)
    unique: list[bytes] = []
    seen: set[bytes] = set()
    for item in items:
        if item.auth_key in seen:
            continue
        seen.add(item.auth_key)
        unique.append(item.auth_key)
    return unique


def scanner_kwargs(use_bdaddr: bool) -> dict:
    if use_bdaddr:
        return {"cb": {"use_bdaddr": True}}
    return {}


async def list_scan_candidates(timeout: float, use_bdaddr: bool) -> list[tuple[str | None, str | None]]:
    devices = await BleakScanner.discover(timeout=timeout, **scanner_kwargs(use_bdaddr))
    return [
        (getattr(device, "name", None), getattr(device, "address", None))
        for device in devices
    ]


def _normalized_name(device: BLEDevice, advertisement_name: str | None = None) -> str:
    return (advertisement_name or getattr(device, "name", None) or "").strip().lower()


async def resolve_device(
    address: str | None,
    name: str | None,
    scan_timeout: float,
    poll_interval: float,
    use_bdaddr: bool,
) -> tuple[BLEDevice | None, str | None]:
    loop = asyncio.get_running_loop()
    deadline = None if scan_timeout <= 0 else loop.time() + scan_timeout
    poll_interval = max(0.25, poll_interval)
    while True:
        if deadline is None:
            remaining = poll_interval
        else:
            remaining = deadline - loop.time()
        if remaining <= 0:
            return None, None

        timeout = min(poll_interval, remaining)
        if address:
            device = await BleakScanner.find_device_by_address(
                address,
                timeout=timeout,
                **scanner_kwargs(use_bdaddr),
            )
            if device is not None:
                return device, None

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
            note = None
            if address and device.address.lower() != address.lower():
                note = (
                    f"Address rotated from {address} to {device.address}; "
                    "using the currently advertised device."
                )
            return device, note


async def try_key(
    address: str | None,
    name: str | None,
    key: bytes,
    scan_timeout: float,
    poll_interval: float,
    use_bdaddr: bool,
    connect_timeout: float,
    timeout: float,
    retries: int,
) -> tuple[bool, str | None]:
    last_error: Exception | None = None
    last_address: str | None = None
    for _ in range(retries):
        device, resolution_note = await resolve_device(
            address,
            name,
            scan_timeout,
            poll_interval,
            use_bdaddr,
        )
        if device is None:
            last_error = RuntimeError(
                "No matching ring was found during the refresh scan. "
                "Keep the ring on the charger or your finger and disconnected from the phone."
            )
            await asyncio.sleep(0.25)
            continue
        if resolution_note:
            print(f"  note: {resolution_note}")
        if last_address and last_address.lower() != device.address.lower():
            print(f"  note: current advertised address changed to {device.address}")
        last_address = device.address
        client = OuraRing4Client(
            address=device,
            auth_key=key,
            bleak_client_kwargs={"timeout": connect_timeout},
        )
        try:
            started = asyncio.get_running_loop().time()
            await client.connect()
            print(f"  note: connected in {asyncio.get_running_loop().time() - started:.2f}s")
            result = await client.authenticate(timeout=timeout)
            if result != AuthenticationResult.SUCCESS:
                return False, last_address
            try:
                await client.get_battery_level(timeout=timeout)
            except Exception:
                pass
            return True, last_address
        except Exception as exc:
            last_error = exc
            await asyncio.sleep(0.25)
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

    if last_error is not None:
        raise last_error
    return False, last_address


async def main_async() -> int:
    args = parse_args()
    path = Path(args.path).expanduser()
    if not path.exists():
        print(f"Path does not exist: {path}")
        return 1
    device, resolution_note = await resolve_device(
        args.address,
        args.name,
        args.scan_timeout,
        args.poll_interval,
        args.use_bdaddr,
    )
    if device is None:
        print(
            "No matching ring was found during the initial scan. "
            "Keep the ring awake, on your finger or charger, and disconnected from the phone."
        )
        print("Tip: try --use-bdaddr and/or pass --name 'Oura Ring 4'.")
        return 1
    if resolution_note:
        print(resolution_note)
    keys = load_candidate_keys(path)
    if not keys:
        print(f"No auth keys found under: {path}")
        return 1

    print(f"Trying {len(keys)} unique candidate keys against ring {device.address}")
    for index, key in enumerate(keys, start=1):
        print(f"[{index}/{len(keys)}] trying {key.hex()} ...")
        try:
            ok, current_address = await try_key(
                args.address,
                args.name,
                key,
                args.scan_timeout,
                args.poll_interval,
                args.use_bdaddr,
                args.connect_timeout,
                args.timeout,
                args.retries,
            )
            if ok:
                print("")
                print(f"VALID_AUTH_KEY={key.hex()}")
                if current_address:
                    print(f"CURRENT_RING_ADDRESS={current_address}")
                return 0
        except Exception as exc:
            print(f"  error: {type(exc).__name__}: {exc}")
    print("")
    print("No candidate key authenticated successfully.")
    return 1


def main() -> int:
    return asyncio.run(main_async())


if __name__ == "__main__":
    raise SystemExit(main())
