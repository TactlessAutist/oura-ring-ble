"""
Live heart rate + temperature reading from Oura Ring 4.

Connects, authenticates, enables sensors, streams data for ~90 seconds.
"""
from __future__ import annotations

import asyncio
import os
import struct
import sys
import time as _time
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from bleak import BleakClient, BleakScanner
from oura_ring_ble.crypto import encrypt_auth_nonce
from oura_ring_ble.enums import EventTag
from oura_ring_ble.protocol import NotificationDecoder
from oura_ring_ble.models import BasePacket, EventPacket

WRITE_UUID = "98ed0002-a541-11e4-b6a0-0002a5d5c51b"
NOTIFY_UUID = "98ed0003-a541-11e4-b6a0-0002a5d5c51b"
AUTH_KEY = bytes.fromhex(os.environ.get("OURA_AUTH_KEY", "00112233445566778899aabbccddeeff"))

LISTEN_DURATION = 90


def pkt(tag: int, payload: bytes = b"") -> bytes:
    return bytes((tag, len(payload))) + payload


def ext(command: int, payload: bytes = b"") -> bytes:
    return pkt(0x2F, bytes((command,)) + payload)


FEATURE_NAMES = {
    0x00: "BG_DFU", 0x01: "RESEARCH", 0x02: "DAY_HR", 0x03: "EX_HR",
    0x04: "SPO2", 0x05: "BUNDLE", 0x06: "ENC_API", 0x07: "TAP_TAG",
    0x08: "REST_HR", 0x09: "APP_AUTH", 0x0A: "BLE_MODE", 0x0B: "STEPS",
    0x0C: "EXPERIMENTAL", 0x0D: "CVA_PPG",
}
STATUS_NAMES = {0: "OFF", 1: "ON", 2: "SEARCHING", 3: "NO_PPG", 4: "COLD", 5: "MOVEMENT", 6: "IDENTIFYING"}
STATE_NAMES = {0: "IDLE", 1: "SCANNING", 2: "MEASURING", 3: "POSTPROCESSING"}

EVENT_NAMES = {t.value: t.name for t in EventTag}


async def find_ring():
    print("Scanning for Oura Ring...")
    for attempt in range(30):
        device = await BleakScanner.find_device_by_filter(
            lambda d, ad: "oura" in ((ad.local_name or d.name or "")).lower(),
            timeout=3.0,
        )
        if device:
            return device
        if attempt % 5 == 4:
            print(f"  ...attempt {attempt + 1}")
    raise RuntimeError("Ring not found")


async def main():
    device = await find_ring()
    print(f"Found: {device.name} @ {device.address}")

    decoder = NotificationDecoder()
    raw_queue: asyncio.Queue[bytes] = asyncio.Queue()

    def on_notify(_, data: bytearray):
        raw_queue.put_nowait(bytes(data))

    async def send(data: bytes, label: str, timeout: float = 5.0):
        while not raw_queue.empty():
            raw_queue.get_nowait()
        await client.write_gatt_char(WRITE_UUID, data, response=True)
        results = []
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            rem = deadline - asyncio.get_running_loop().time()
            if rem <= 0:
                break
            try:
                raw = await asyncio.wait_for(raw_queue.get(), min(rem, 0.5))
                for frame in decoder.feed(raw):
                    results.append(frame)
                if results:
                    deadline = min(deadline, asyncio.get_running_loop().time() + 0.3)
            except asyncio.TimeoutError:
                if results:
                    break
        return results

    print("Connecting...")
    async with BleakClient(device, timeout=60.0) as client:
        print("Connected!")
        await client.start_notify(NOTIFY_UUID, on_notify)

        # --- Auth ---
        r = await send(ext(0x2B), "nonce")
        nonce = r[0].payload[1:]
        encrypted = encrypt_auth_nonce(AUTH_KEY, nonce)
        r = await send(ext(0x2D, encrypted), "auth")
        if r[0].payload[1] != 0:
            print("Auth FAILED"); return
        print("Authenticated!")

        # --- Time sync ---
        now = int(_time.time())
        offset = datetime.now(timezone.utc).astimezone().utcoffset()
        tz_hh = int(offset.total_seconds() / 1800)
        r = await send(pkt(0x12, struct.pack("<QB", now, tz_hh & 0xFF)), "time_sync")
        # Parse time anchor for event timestamp conversion
        time_anchor_unix = now
        time_anchor_device = 0
        for frame in r:
            if isinstance(frame, BasePacket) and frame.tag == 0x13 and len(frame.payload) >= 4:
                time_anchor_device = struct.unpack_from("<I", frame.payload, 0)[0]
        print(f"Time synced. Device ts={time_anchor_device}")

        # --- Enable notification flags (all) ---
        await send(pkt(0x1C, b"\x3F"), "notif_flags")
        print("Notification flags enabled (0x3F)")

        # --- Enable realtime measurements ---
        r = await send(pkt(0x06, b"\x01"), "realtime_meas")
        for frame in r:
            if isinstance(frame, BasePacket):
                print(f"  Realtime measurements response: tag=0x{frame.tag:02x} {frame.payload.hex()}")

        # --- Enable features ---
        print("\nEnabling features...")
        for fid, fname in [(0x02, "DAY_HR"), (0x03, "EX_HR"), (0x04, "SPO2"), (0x08, "REST_HR"), (0x0B, "STEPS")]:
            r = await send(ext(0x22, bytes((fid, 0x01))), f"enable_{fname}", timeout=2.0)
            for frame in r:
                if isinstance(frame, BasePacket) and frame.tag == 0x2F:
                    result = frame.payload[2] if len(frame.payload) > 2 else "?"
                    print(f"  {fname}: result={result}")

        # --- Subscribe to features (LATEST mode) ---
        print("Subscribing...")
        for fid, fname in [(0x02, "DAY_HR"), (0x03, "EX_HR"), (0x04, "SPO2"), (0x08, "REST_HR"), (0x0B, "STEPS")]:
            r = await send(ext(0x26, bytes((fid, 0x02))), f"sub_{fname}", timeout=2.0)
            for frame in r:
                if isinstance(frame, BasePacket) and frame.tag == 0x2F and len(frame.payload) > 2 and frame.payload[0] == 0x27:
                    result = frame.payload[2]
                    result_name = {0: "OK", 1: "NOT_SUPPORTED", 2: "NOT_AVAILABLE", 3: "NOT_IN_FINGER", 4: "MSG_SHORT", 5: "LOW_BAT"}
                    print(f"  {fname}: {result_name.get(result, result)}")

        # --- Initial status check ---
        print("\nFeature status:")
        for fid in [0x02, 0x03, 0x04, 0x08, 0x0B]:
            r = await send(ext(0x20, bytes((fid,))), f"status_{fid:02x}", timeout=2.0)
            for frame in r:
                if isinstance(frame, BasePacket) and frame.tag == 0x2F and len(frame.payload) >= 6 and frame.payload[0] == 0x21:
                    p = frame.payload
                    fname = FEATURE_NAMES.get(p[1], f"0x{p[1]:02x}")
                    print(f"  {fname}: mode={p[2]} status={STATUS_NAMES.get(p[3], p[3])} state={STATE_NAMES.get(p[4], p[4])} sub={p[5]}")

        # --- Stream ---
        print()
        print("=" * 60)
        print("  LIVE SENSOR STREAM")
        print("  (streaming for ~90s, Ctrl+C to stop)")
        print("=" * 60)
        print()

        start = asyncio.get_running_loop().time()
        event_count = 0
        hr_estimates = []
        ppg_values = []
        last_status = {}

        deadline = start + LISTEN_DURATION

        while True:
            rem = deadline - asyncio.get_running_loop().time()
            if rem <= 0:
                break
            try:
                raw = await asyncio.wait_for(raw_queue.get(), min(rem, 1.0))
            except asyncio.TimeoutError:
                continue

            elapsed = asyncio.get_running_loop().time() - start

            for frame in decoder.feed(raw):
                if isinstance(frame, EventPacket):
                    # Sensor event with timestamp
                    event_count += 1
                    tag_name = EVENT_NAMES.get(frame.tag, f"0x{frame.tag:02X}")

                    # Convert device timestamp to wall clock
                    if time_anchor_device > 0:
                        wall_ts = time_anchor_unix + (frame.timestamp - time_anchor_device)
                        dt = datetime.fromtimestamp(wall_ts, tz=timezone.utc).astimezone()
                        ts_str = dt.strftime("%H:%M:%S")
                    else:
                        ts_str = f"dev_ts={frame.timestamp}"

                    payload = frame.payload
                    payload_hex = payload.hex()

                    if frame.tag == EventTag.IBI_EVENT:
                        # Parse IBI values (2 bytes each, little-endian, in ms)
                        ibis = []
                        for i in range(0, len(payload) - 1, 2):
                            v = struct.unpack_from("<H", payload, i)[0]
                            if v > 0:
                                ibis.append(v)
                        if ibis:
                            hrs = [round(60000 / v) for v in ibis if 200 < v < 3000]
                            hr_estimates.extend(hrs)
                            print(f"  [{elapsed:5.1f}s] {ts_str} IBI: {ibis}ms -> {hrs} bpm")
                        else:
                            print(f"  [{elapsed:5.1f}s] {ts_str} IBI: {payload_hex}")

                    elif frame.tag == EventTag.IBI_AND_AMPLITUDE_EVENT:
                        print(f"  [{elapsed:5.1f}s] {ts_str} IBI+AMP: {payload_hex}")

                    elif frame.tag == EventTag.PPG_AMPLITUDE:
                        if len(payload) >= 2:
                            amp = struct.unpack_from("<H", payload, 0)[0]
                            ppg_values.append(amp)
                            print(f"  [{elapsed:5.1f}s] {ts_str} PPG_AMP: {amp}")

                    elif frame.tag == EventTag.TEMP_EVENT:
                        # Temperature - try to decode
                        if len(payload) >= 2:
                            raw_temp = struct.unpack_from("<h", payload, 0)[0]
                            # Could be in 0.01 C or 0.1 C
                            temp_c_01 = raw_temp / 100.0
                            temp_c_1 = raw_temp / 10.0
                            print(f"  [{elapsed:5.1f}s] {ts_str} TEMP: raw={raw_temp} ({temp_c_01:.2f}C or {temp_c_1:.1f}C)  {payload_hex}")
                        else:
                            print(f"  [{elapsed:5.1f}s] {ts_str} TEMP: {payload_hex}")

                    elif frame.tag == EventTag.SPO2_EVENT:
                        print(f"  [{elapsed:5.1f}s] {ts_str} SPO2: {payload_hex}")

                    elif frame.tag == EventTag.MOTION_EVENT:
                        print(f"  [{elapsed:5.1f}s] {ts_str} MOTION: {payload_hex}")

                    elif frame.tag == EventTag.HRV_EVENT:
                        print(f"  [{elapsed:5.1f}s] {ts_str} HRV: {payload_hex}")

                    elif frame.tag == EventTag.WEAR_EVENT:
                        print(f"  [{elapsed:5.1f}s] {ts_str} WEAR: {payload_hex}")

                    elif frame.tag == EventTag.GREEN_IBI_AND_AMPLITUDE_EVENT:
                        print(f"  [{elapsed:5.1f}s] {ts_str} GREEN_IBI: {payload_hex}")

                    elif frame.tag == EventTag.PPG_PEAK_EVENT:
                        print(f"  [{elapsed:5.1f}s] {ts_str} PPG_PEAK: {payload_hex}")

                    elif frame.tag == EventTag.RAW_PPG_EVENT:
                        print(f"  [{elapsed:5.1f}s] {ts_str} RAW_PPG: {payload_hex}")

                    elif frame.tag == EventTag.MEAS_QUALITY_EVENT:
                        print(f"  [{elapsed:5.1f}s] {ts_str} QUALITY: {payload_hex}")

                    else:
                        print(f"  [{elapsed:5.1f}s] {ts_str} {tag_name}: {payload_hex}")

                elif isinstance(frame, BasePacket) and frame.tag == 0x2F:
                    cmd = frame.payload[0] if frame.payload else 0
                    data = frame.payload[1:]

                    if cmd == 0x21 and len(data) >= 5:
                        # Feature status update
                        fid = data[0]
                        fname = FEATURE_NAMES.get(fid, f"0x{fid:02x}")
                        status = STATUS_NAMES.get(data[2], str(data[2]))
                        state = STATE_NAMES.get(data[3], str(data[3]))
                        key = f"{fname}_{status}_{state}"
                        if key != last_status.get(fid):
                            last_status[fid] = key
                            print(f"  [{elapsed:5.1f}s] STATUS {fname}: {status}/{state}")

                    elif cmd == 0x28 and len(data) >= 13:
                        # Measurement notification from feature status stream
                        feat = data[0]
                        sub_type = data[1]
                        meas_status = data[2]
                        ppg_val = struct.unpack_from("<H", data, 4)[0]
                        # bytes 6-9 seem to be zeros
                        byte_11 = data[10]  # slowly changing value - possible HR estimate?
                        byte_12 = data[11]  # 0x0d = 13
                        byte_13 = data[12]  # 0x7f = 127

                        fname = FEATURE_NAMES.get(feat, f"0x{feat:02x}")
                        status_str = STATUS_NAMES.get(meas_status, str(meas_status))

                        # byte_11 might be HR if in plausible range
                        if 30 < byte_11 < 200:
                            hr_estimates.append(byte_11)
                            print(f"  [{elapsed:5.1f}s] {fname} [{status_str}]: ppg={ppg_val:5d}  hr_est={byte_11} bpm  qual={byte_12},{byte_13}")
                        else:
                            print(f"  [{elapsed:5.1f}s] {fname} [{status_str}]: ppg={ppg_val:5d}  b11={byte_11} b12={byte_12} b13={byte_13}  raw={data.hex()}")

                    elif cmd == 0x28:
                        print(f"  [{elapsed:5.1f}s] cmd_0x28: {data.hex()}")

        # --- Summary ---
        print()
        print("=" * 60)
        print("  SESSION COMPLETE")
        print("=" * 60)
        total = asyncio.get_running_loop().time() - start
        print(f"  Duration: {total:.0f}s")
        print(f"  Sensor events (EventPacket): {event_count}")
        if hr_estimates:
            print(f"  HR estimates: {len(hr_estimates)} readings")
            print(f"  HR range: {min(hr_estimates)}-{max(hr_estimates)} bpm")
            print(f"  HR average: {sum(hr_estimates) / len(hr_estimates):.0f} bpm")
            # Show last 10
            print(f"  Last 10: {hr_estimates[-10:]}")
        if ppg_values:
            print(f"  PPG readings: {len(ppg_values)}")
            print(f"  PPG range: {min(ppg_values)}-{max(ppg_values)}")
        print()

        await client.stop_notify(NOTIFY_UUID)


if __name__ == "__main__":
    asyncio.run(main())
