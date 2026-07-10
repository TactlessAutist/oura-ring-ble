"""
Comprehensive Oura Ring 4 BLE discovery session.

Polls until the ring is found, connects, then systematically probes
every safe read-only command to catalog the ring's capabilities and
current state.  Logs everything to stdout and a timestamped JSON file.
"""
from __future__ import annotations

import asyncio
import json
import sys
import traceback
from datetime import datetime

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice

# UUIDs for the Oura custom GATT service
OURA_SERVICE_UUID = "98ed0001-a541-11e4-b6a0-0002a5d5c51b"
WRITE_UUID = "98ed0002-a541-11e4-b6a0-0002a5d5c51b"
NOTIFY_UUID = "98ed0003-a541-11e4-b6a0-0002a5d5c51b"

# Secondary characteristics we also want to explore
EXTRA_CHAR_UUIDS = [
    "98ed0004-a541-11e4-b6a0-0002a5d5c51b",
    "98ed0005-a541-11e4-b6a0-0002a5d5c51b",
    "98ed0006-a541-11e4-b6a0-0002a5d5c51b",
    "00060001-f8ce-11e4-abf4-0002a5d5c51b",
]

TIMEOUT = 5.0  # per-command response timeout


def packet(tag: int, payload: bytes = b"") -> bytes:
    return bytes((tag, len(payload))) + payload


def extended(command: int, payload: bytes = b"") -> bytes:
    inner = bytes((command,)) + payload
    return packet(0x2F, inner)


# ---------- discovery / connect helpers ----------

async def find_ring(scan_timeout: float = 0, poll_interval: float = 3.0) -> BLEDevice:
    """Poll until we see a device whose name contains 'oura'."""
    loop = asyncio.get_running_loop()
    deadline = None if scan_timeout <= 0 else loop.time() + scan_timeout
    attempt = 0
    while True:
        attempt += 1
        if deadline is not None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise RuntimeError("Scan budget expired without finding the ring.")
            window = min(poll_interval, remaining)
        else:
            window = poll_interval

        print(f"[scan] attempt {attempt}, window={window:.1f}s ...")

        def match(device: BLEDevice, adv: object) -> bool:
            name = (getattr(adv, "local_name", None) or device.name or "").lower()
            return "oura" in name

        device = await BleakScanner.find_device_by_filter(match, timeout=window)
        if device is not None:
            print(f"[scan] FOUND: name={device.name!r}  address={device.address}")
            return device


async def send_and_collect(
    client: BleakClient,
    queue: asyncio.Queue[bytes],
    *,
    label: str,
    data: bytes,
    timeout: float = TIMEOUT,
    collect_window: float = 0.5,
) -> list[bytes]:
    """Send a command and collect all response notifications within timeout."""
    # drain stale notifications
    while not queue.empty():
        queue.get_nowait()

    print(f"  [{label}] TX -> {data.hex()}")
    try:
        await client.write_gatt_char(WRITE_UUID, data, response=True)
    except Exception as e:
        print(f"  [{label}] WRITE ERROR: {e}")
        return []

    received: list[bytes] = []
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        try:
            raw = await asyncio.wait_for(queue.get(), min(remaining, collect_window))
            received.append(raw)
            # after first response, shorten deadline to collect_window to grab any
            # multi-frame responses without waiting the full timeout
            deadline = min(deadline, asyncio.get_running_loop().time() + collect_window)
        except asyncio.TimeoutError:
            break

    if received:
        for r in received:
            print(f"  [{label}] RX <- {r.hex()}")
    else:
        print(f"  [{label}] RX <- (no response)")
    return received


# ---------- individual probes ----------

PROBES: list[tuple[str, bytes]] = [
    # --- Basic device info ---
    ("get_firmware_version",      packet(0x08, b"\x00\x00\x00")),
    ("get_battery_level",         packet(0x0C)),

    # --- Auth nonce (no auth needed to request) ---
    ("get_auth_nonce",            extended(0x2B)),

    # --- Product info variants ---
    ("product_info_hw_frodo",     packet(0x18, bytes.fromhex("140010"))),
    ("product_info_hw_not_frodo", packet(0x18, bytes.fromhex("180010"))),
    ("product_info_code_gandalf", packet(0x18, bytes.fromhex("280009"))),
    ("product_info_code_frodo",   packet(0x18, bytes.fromhex("340004"))),
    ("product_info_serial_old",   packet(0x18, bytes.fromhex("040010"))),
    ("product_info_serial",       packet(0x18, bytes.fromhex("080010"))),

    # --- Capabilities ---
    ("get_capabilities_0xFF",     extended(0x01, b"\xFF")),
    ("get_capabilities_0x00",     extended(0x01, b"\x00")),
    ("get_capabilities_0x01",     extended(0x01, b"\x01")),

    # --- Feature status for every known FeatureId ---
    ("feature_status_BACKGROUND_DFU",  extended(0x20, b"\x00")),
    ("feature_status_RESEARCH_DATA",   extended(0x20, b"\x01")),
    ("feature_status_DAYTIME_HR",      extended(0x20, b"\x02")),
    ("feature_status_EXERCISE_HR",     extended(0x20, b"\x03")),
    ("feature_status_SPO2",            extended(0x20, b"\x04")),
    ("feature_status_BUNDLING",        extended(0x20, b"\x05")),
    ("feature_status_ENCRYPTED_API",   extended(0x20, b"\x06")),
    ("feature_status_TAP_TO_TAG",      extended(0x20, b"\x07")),
    ("feature_status_RESTING_HR",      extended(0x20, b"\x08")),
    ("feature_status_APP_AUTH",        extended(0x20, b"\x09")),
    ("feature_status_BLE_MODE",        extended(0x20, b"\x0A")),
    ("feature_status_REAL_STEPS",      extended(0x20, b"\x0B")),
    ("feature_status_EXPERIMENTAL",    extended(0x20, b"\x0C")),
    ("feature_status_CVA_PPG_SAMPLER", extended(0x20, b"\x0D")),

    # --- Self test (all subsystems) ---
    ("self_test_all",             packet(0x0A, b"\xff\xff\xff\xff")),

    # --- Sleep analysis check (read-only, not forcing) ---
    ("check_sleep_analysis",      packet(0x28, b"\x00")),

    # --- Realtime measurements query (empty payload = query current state) ---
    ("get_realtime_measurements", packet(0x06, b"")),

    # --- Events: page from timestamp 0 ---
    ("get_events_from_0",         packet(0x10, b"\x00\x00\x00\x00\xff\xff\xff\xff")),
]


# ---------- main ----------

async def main_async() -> int:
    results: dict[str, object] = {
        "timestamp": datetime.now().isoformat(),
        "probes": {},
    }

    # 1. Find the ring
    device = await find_ring()
    results["device"] = {"name": device.name, "address": device.address}

    # 2. Connect
    queue: asyncio.Queue[bytes] = asyncio.Queue()

    def on_notify(_: object, data: bytearray) -> None:
        queue.put_nowait(bytes(data))

    print(f"\n[connect] Connecting to {device.name} @ {device.address} ...")
    async with BleakClient(device, timeout=60.0) as client:
        elapsed_msg = "connected"
        print(f"[connect] {elapsed_msg}")

        # 3. Enumerate GATT
        print("\n=== GATT SERVICE MAP ===")
        gatt_map = []
        for service in client.services:
            for char in service.characteristics:
                entry = {
                    "service": service.uuid,
                    "handle": f"0x{char.handle:04x}",
                    "uuid": char.uuid,
                    "properties": list(char.properties),
                }
                gatt_map.append(entry)
                print(f"  {entry['handle']} {char.uuid}  [{', '.join(char.properties)}]")
        results["gatt"] = gatt_map

        # 4. Read any readable characteristics
        print("\n=== READING READABLE CHARACTERISTICS ===")
        readable_results = {}
        for service in client.services:
            for char in service.characteristics:
                if "read" in char.properties:
                    try:
                        val = await client.read_gatt_char(char.uuid)
                        hex_val = val.hex()
                        print(f"  {char.uuid}: {hex_val}")
                        readable_results[char.uuid] = hex_val
                    except Exception as e:
                        print(f"  {char.uuid}: READ ERROR: {e}")
                        readable_results[char.uuid] = f"ERROR: {e}"
        results["readable_chars"] = readable_results

        # 5. Subscribe to primary notify characteristic
        await client.start_notify(NOTIFY_UUID, on_notify)
        print(f"\n[notify] Subscribed to {NOTIFY_UUID}")

        # 6. Run all probes
        print("\n=== RUNNING PROBES ===")
        for label, data in PROBES:
            try:
                responses = await send_and_collect(client, queue, label=label, data=data)
                results["probes"][label] = {
                    "tx": data.hex(),
                    "rx": [r.hex() for r in responses],
                }
            except Exception as e:
                print(f"  [{label}] EXCEPTION: {e}")
                results["probes"][label] = {
                    "tx": data.hex(),
                    "error": str(e),
                }

        # 7. Try subscribing to features and listening for events
        print("\n=== FEATURE SUBSCRIPTIONS (LATEST mode) ===")
        feature_names = [
            (0x02, "DAYTIME_HR"),
            (0x03, "EXERCISE_HR"),
            (0x04, "SPO2"),
            (0x08, "RESTING_HR"),
            (0x0B, "REAL_STEPS"),
            (0x01, "RESEARCH_DATA"),
        ]
        subscription_results = {}
        for fid, fname in feature_names:
            # SET_FEATURE_SUBSCRIPTION with LATEST mode (0x02)
            sub_cmd = extended(0x26, bytes((fid, 0x02)))
            try:
                responses = await send_and_collect(
                    client, queue, label=f"subscribe_{fname}", data=sub_cmd, timeout=3.0,
                )
                subscription_results[fname] = [r.hex() for r in responses]
            except Exception as e:
                print(f"  [subscribe_{fname}] EXCEPTION: {e}")
                subscription_results[fname] = f"ERROR: {e}"
        results["subscriptions"] = subscription_results

        # 8. Listen for any events for 10 seconds
        print("\n=== LISTENING FOR EVENTS (10s) ===")
        events_received = []
        listen_deadline = asyncio.get_running_loop().time() + 10.0
        while True:
            remaining = listen_deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(queue.get(), remaining)
                hex_val = raw.hex()
                print(f"  EVENT: {hex_val}")
                events_received.append(hex_val)
            except asyncio.TimeoutError:
                break
        results["live_events"] = events_received
        if not events_received:
            print("  (no events received)")

        # 9. Try secondary characteristics
        print("\n=== PROBING SECONDARY CHARACTERISTICS ===")
        secondary_results = {}
        for uuid in EXTRA_CHAR_UUIDS:
            try:
                # Try subscribing to notify
                sub_queue: asyncio.Queue[bytes] = asyncio.Queue()
                def make_cb(q: asyncio.Queue[bytes]):
                    def cb(_: object, data: bytearray):
                        q.put_nowait(bytes(data))
                    return cb

                await client.start_notify(uuid, make_cb(sub_queue))
                print(f"  [{uuid}] subscribed to notify, listening 3s...")
                notifs = []
                dl = asyncio.get_running_loop().time() + 3.0
                while True:
                    rem = dl - asyncio.get_running_loop().time()
                    if rem <= 0:
                        break
                    try:
                        raw = await asyncio.wait_for(sub_queue.get(), rem)
                        print(f"    NOTIFY: {raw.hex()}")
                        notifs.append(raw.hex())
                    except asyncio.TimeoutError:
                        break
                await client.stop_notify(uuid)
                secondary_results[uuid] = {"notifications": notifs}
            except Exception as e:
                print(f"  [{uuid}] {e}")
                secondary_results[uuid] = {"error": str(e)}
        results["secondary_chars"] = secondary_results

        # Unsubscribe
        await client.stop_notify(NOTIFY_UUID)

    # 10. Save results
    outfile = f"discovery_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    with open(outfile, "w") as f:
        json.dump(results, f, indent=2)
    print(f"\n=== RESULTS SAVED TO {outfile} ===")
    return 0


def main() -> int:
    return asyncio.run(main_async())


if __name__ == "__main__":
    raise SystemExit(main())
