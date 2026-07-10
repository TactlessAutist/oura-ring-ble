"""
Exhaustive Oura Ring 4 BLE discovery.

Systematically tries every command, every feature, every mode.
Logs everything. Designed to run for a long time.
"""
from __future__ import annotations

import asyncio
import json
import os
import struct
import sys
import time as _time
import traceback
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from bleak import BleakClient, BleakScanner
from oura_ring_ble.crypto import encrypt_auth_nonce
from oura_ring_ble.protocol import NotificationDecoder
from oura_ring_ble.models import BasePacket, EventPacket
from oura_ring_ble.enums import EventTag

WRITE_UUID = "98ed0002-a541-11e4-b6a0-0002a5d5c51b"
NOTIFY_UUID = "98ed0003-a541-11e4-b6a0-0002a5d5c51b"
ALL_CHAR_UUIDS = [
    "98ed0003-a541-11e4-b6a0-0002a5d5c51b",
    "98ed0004-a541-11e4-b6a0-0002a5d5c51b",
    "98ed0005-a541-11e4-b6a0-0002a5d5c51b",
    "98ed0006-a541-11e4-b6a0-0002a5d5c51b",
    "00060001-f8ce-11e4-abf4-0002a5d5c51b",
]
AUTH_KEY = bytes.fromhex(os.environ.get("OURA_AUTH_KEY", "00112233445566778899aabbccddeeff"))

STATUS_NAMES = {0: "OFF", 1: "ON", 2: "SEARCHING", 3: "NO_PPG", 4: "COLD", 5: "MOVEMENT", 6: "IDENTIFYING"}
STATE_NAMES = {0: "IDLE", 1: "SCANNING", 2: "MEASURING", 3: "POSTPROC"}
FEAT_NAMES = {
    0: "BG_DFU", 1: "RESEARCH", 2: "DAY_HR", 3: "EX_HR", 4: "SPO2",
    5: "BUNDLE", 6: "ENC_API", 7: "TAP_TAG", 8: "REST_HR", 9: "APP_AUTH",
    0xA: "BLE_MODE", 0xB: "STEPS", 0xC: "EXPERIMENTAL", 0xD: "CVA_PPG",
}
EVENT_NAMES = {t.value: t.name for t in EventTag}

log_lines = []


def log(msg: str):
    ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    line = f"[{ts}] {msg}"
    print(line)
    log_lines.append(line)


def pkt(tag: int, payload: bytes = b"") -> bytes:
    return bytes((tag, len(payload))) + payload


def ext(cmd: int, payload: bytes = b"") -> bytes:
    return pkt(0x2F, bytes((cmd,)) + payload)


async def find_ring(timeout: float = 60.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    attempt = 0
    while loop.time() < deadline:
        attempt += 1
        device = await BleakScanner.find_device_by_filter(
            lambda d, ad: "oura" in ((ad.local_name or d.name or "")).lower(),
            timeout=5.0,
        )
        if device:
            return device
        if attempt % 5 == 0:
            log(f"  ...scan attempt {attempt}")
    return None


class RingSession:
    def __init__(self, client: BleakClient):
        self.client = client
        self.decoder = NotificationDecoder()
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.all_events: list[EventPacket] = []
        self.all_responses: list[BasePacket] = []
        self.results: dict = {}

    def on_notify(self, _: object, data: bytearray):
        self.queue.put_nowait(bytes(data))

    async def drain(self):
        while not self.queue.empty():
            raw = self.queue.get_nowait()
            self.decoder.feed(raw)  # consume but ignore

    async def send(self, data: bytes, label: str, timeout: float = 8.0) -> list:
        """Send a command and collect all responses."""
        await self.drain()
        self.decoder._buffer.clear()

        log(f"  [{label}] TX {data.hex()}")
        try:
            await self.client.write_gatt_char(WRITE_UUID, data, response=True)
        except Exception as e:
            log(f"  [{label}] WRITE ERROR: {e}")
            return []

        frames = []
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            rem = deadline - asyncio.get_running_loop().time()
            if rem <= 0:
                break
            try:
                raw = await asyncio.wait_for(self.queue.get(), min(rem, 0.8))
                for f in self.decoder.feed(raw):
                    frames.append(f)
                    if isinstance(f, EventPacket):
                        self.all_events.append(f)
                    else:
                        self.all_responses.append(f)
                if frames:
                    deadline = min(deadline, asyncio.get_running_loop().time() + 0.5)
            except asyncio.TimeoutError:
                if frames:
                    break

        for f in frames:
            if isinstance(f, EventPacket):
                log(f"  [{label}] RX EVENT {f.tag_name} ts={f.timestamp} {f.payload.hex()}")
            else:
                log(f"  [{label}] RX tag=0x{f.tag:02x} {f.payload.hex()}")

        if not frames:
            log(f"  [{label}] (no response)")

        self.results[label] = [
            {"type": "event" if isinstance(f, EventPacket) else "base",
             "tag": f.tag, "payload": f.payload.hex(),
             **({"timestamp": f.timestamp} if isinstance(f, EventPacket) else {})}
            for f in frames
        ]
        return frames

    async def listen(self, duration: float, label: str = "listen") -> list:
        """Listen for unsolicited notifications for a period."""
        log(f"  [{label}] Listening for {duration}s...")
        frames = []
        deadline = asyncio.get_running_loop().time() + duration
        while True:
            rem = deadline - asyncio.get_running_loop().time()
            if rem <= 0:
                break
            try:
                raw = await asyncio.wait_for(self.queue.get(), min(rem, 1.0))
                for f in self.decoder.feed(raw):
                    frames.append(f)
                    if isinstance(f, EventPacket):
                        self.all_events.append(f)
                        log(f"  [{label}] EVENT {f.tag_name} ts={f.timestamp} {f.payload.hex()}")
                    elif isinstance(f, BasePacket) and f.tag == 0x2F:
                        cmd = f.payload[0] if f.payload else 0
                        if cmd == 0x21:
                            p = f.payload
                            fid = p[1]
                            fn = FEAT_NAMES.get(fid, f"0x{fid:02x}")
                            log(f"  [{label}] STATUS {fn}: {STATUS_NAMES.get(p[3], p[3])}/{STATE_NAMES.get(p[4], p[4])}")
                        elif cmd == 0x28:
                            log(f"  [{label}] MEAS: {f.payload[1:].hex()}")
                        else:
                            log(f"  [{label}] EXT cmd=0x{cmd:02x}: {f.payload[1:].hex()}")
                    else:
                        log(f"  [{label}] PKT tag=0x{f.tag:02x}: {f.payload.hex()}")
            except asyncio.TimeoutError:
                pass

        log(f"  [{label}] Got {len(frames)} frames in {duration}s")
        self.results[label] = [
            {"type": "event" if isinstance(f, EventPacket) else "base",
             "tag": f.tag, "payload": f.payload.hex(),
             **({"timestamp": f.timestamp} if isinstance(f, EventPacket) else {})}
            for f in frames
        ]
        return frames


async def run_session(client: BleakClient):
    s = RingSession(client)
    await client.start_notify(NOTIFY_UUID, s.on_notify)

    # ===== PHASE 1: Authentication =====
    log("\n" + "=" * 60)
    log("PHASE 1: AUTHENTICATION")
    log("=" * 60)

    r = await s.send(ext(0x2B), "get_nonce")
    if not r:
        log("FATAL: No nonce response")
        return s
    nonce = r[0].payload[1:]
    encrypted = encrypt_auth_nonce(AUTH_KEY, nonce)
    r = await s.send(ext(0x2D, encrypted), "authenticate")
    if not r or r[0].payload[1] != 0:
        log("FATAL: Authentication failed")
        return s
    log("** AUTHENTICATED **")

    # ===== PHASE 2: Basic Device Info =====
    log("\n" + "=" * 60)
    log("PHASE 2: DEVICE INFO")
    log("=" * 60)

    await s.send(pkt(0x08, b"\x00\x00\x00"), "firmware_version")
    await s.send(pkt(0x0C), "battery_level")

    # Time sync - try both formats
    now = int(_time.time())
    tz_hh = int(datetime.now(timezone.utc).astimezone().utcoffset().total_seconds() / 1800)
    r = await s.send(pkt(0x12, struct.pack("<QB", now, tz_hh & 0xFF)), "time_sync_QB")
    got_time_sync = any(isinstance(f, BasePacket) and f.tag == 0x13 for f in r)
    if not got_time_sync:
        log("  QB format didn't get 0x13 response, trying iB format...")
        now = int(_time.time())
        r = await s.send(pkt(0x12, struct.pack("<iB", now, tz_hh & 0xFF)), "time_sync_iB")

    # Product info - all variants
    for name, payload in [
        ("hw_frodo", "140010"), ("hw_not_frodo", "180010"),
        ("code_gandalf", "280009"), ("code_frodo", "340004"),
        ("serial_old", "040010"), ("serial_new", "080010"),
    ]:
        await s.send(pkt(0x18, bytes.fromhex(payload)), f"product_{name}")

    # Self test
    await s.send(pkt(0x0A, b"\xff\xff\xff\xff"), "self_test")

    # Capabilities
    for page in [0xFF, 0x00, 0x01, 0x02, 0x03]:
        await s.send(ext(0x01, bytes((page,))), f"capabilities_0x{page:02x}")

    # ===== PHASE 3: Feature Status (all features) =====
    log("\n" + "=" * 60)
    log("PHASE 3: FEATURE STATUS (ALL)")
    log("=" * 60)

    for fid in range(0x0E):
        fname = FEAT_NAMES.get(fid, f"0x{fid:02x}")
        await s.send(ext(0x20, bytes((fid,))), f"feat_status_{fname}")

    # ===== PHASE 4: Enable ALL features =====
    log("\n" + "=" * 60)
    log("PHASE 4: ENABLE FEATURES")
    log("=" * 60)

    # Mode 0x01 = AUTOMATIC, 0x02 = REQUESTED, 0x03 = REQUESTED_SUBSCRIPTION
    for fid in [0x02, 0x03, 0x04, 0x08, 0x0B, 0x01, 0x07, 0x0C, 0x0D]:
        fname = FEAT_NAMES.get(fid, f"0x{fid:02x}")
        for mode in [0x01, 0x02, 0x03]:
            mode_name = {1: "AUTO", 2: "REQUESTED", 3: "REQ_SUB"}[mode]
            r = await s.send(ext(0x22, bytes((fid, mode))), f"enable_{fname}_{mode_name}", timeout=3.0)
            # Check if it worked
            for f in r:
                if isinstance(f, BasePacket) and f.tag == 0x2F and len(f.payload) >= 3 and f.payload[0] == 0x23:
                    result = f.payload[2]
                    if result == 0:
                        log(f"  >> {fname} {mode_name}: SUCCESS")
                        break
                    else:
                        log(f"  >> {fname} {mode_name}: result={result}")
                        break

    # ===== PHASE 5: Subscribe ALL features =====
    log("\n" + "=" * 60)
    log("PHASE 5: SUBSCRIBE FEATURES")
    log("=" * 60)

    # Sub modes: 0x00=OFF, 0x01=STATE, 0x02=LATEST
    for fid in [0x02, 0x03, 0x04, 0x08, 0x0B, 0x01, 0x07, 0x0C, 0x0D]:
        fname = FEAT_NAMES.get(fid, f"0x{fid:02x}")
        for sub_mode in [0x01, 0x02]:
            sub_name = {1: "STATE", 2: "LATEST"}[sub_mode]
            r = await s.send(ext(0x26, bytes((fid, sub_mode))), f"sub_{fname}_{sub_name}", timeout=3.0)
            for f in r:
                if isinstance(f, BasePacket) and f.tag == 0x2F and len(f.payload) >= 3 and f.payload[0] == 0x27:
                    result = f.payload[2]
                    result_names = {0: "OK", 1: "NOT_SUPPORTED", 2: "NOT_AVAILABLE", 3: "NOT_IN_FINGER", 4: "MSG_SHORT", 5: "LOW_BAT"}
                    log(f"  >> {fname} {sub_name}: {result_names.get(result, result)}")
                    break

    # ===== PHASE 6: Feature status after enabling =====
    log("\n" + "=" * 60)
    log("PHASE 6: FEATURE STATUS AFTER ENABLE")
    log("=" * 60)

    for fid in range(0x0E):
        fname = FEAT_NAMES.get(fid, f"0x{fid:02x}")
        await s.send(ext(0x20, bytes((fid,))), f"feat_status_after_{fname}")

    # ===== PHASE 7: Notification flags =====
    log("\n" + "=" * 60)
    log("PHASE 7: NOTIFICATION FLAGS & REALTIME")
    log("=" * 60)

    await s.send(pkt(0x1C, b"\x3F"), "set_notif_flags_0x3F")
    await s.send(pkt(0x1C, b"\xFF"), "set_notif_flags_0xFF")
    await s.send(pkt(0x06, b"\x01"), "realtime_meas_01")
    await s.send(pkt(0x06, b"\xFF"), "realtime_meas_FF")
    await s.send(pkt(0x06, b"\x00"), "realtime_meas_00")
    await s.send(pkt(0x06, b"\x01"), "realtime_meas_01_again")

    # ===== PHASE 8: Bundling =====
    log("\n" + "=" * 60)
    log("PHASE 8: BUNDLING")
    log("=" * 60)

    await s.send(ext(0x03, b"\x01"), "bundling_enable")
    await s.send(ext(0x03, b"\x00"), "bundling_disable")

    # ===== PHASE 9: Sleep analysis =====
    log("\n" + "=" * 60)
    log("PHASE 9: SLEEP ANALYSIS")
    log("=" * 60)

    await s.send(pkt(0x28, b"\x00"), "sleep_analysis_check")
    await s.send(pkt(0x28, b"\x01"), "sleep_analysis_force")

    # ===== PHASE 10: Ring mode =====
    log("\n" + "=" * 60)
    log("PHASE 10: RING MODE")
    log("=" * 60)

    await s.send(pkt(0x31, b"\x00"), "ring_mode_normal")
    await s.send(pkt(0x31, b"\x01"), "ring_mode_fast_hr")

    # Listen for data after setting fast HR mode
    await s.listen(15, "listen_fast_hr_mode")

    # Set back to normal
    await s.send(pkt(0x31, b"\x00"), "ring_mode_back_to_normal")

    # ===== PHASE 11: Events sync =====
    log("\n" + "=" * 60)
    log("PHASE 11: EVENT SYNC")
    log("=" * 60)

    await s.send(pkt(0x10, struct.pack("<IBi", 0, 0xFF, -1)), "events_from_0")
    await s.send(pkt(0x10, struct.pack("<IBi", 0, 0xFF, 0)), "events_marker_0")

    # ===== PHASE 12: Listen for live data (long) =====
    log("\n" + "=" * 60)
    log("PHASE 12: EXTENDED LISTEN (60s)")
    log("=" * 60)

    await s.listen(60, "extended_listen_60s")

    # ===== PHASE 13: Try feature parameters =====
    log("\n" + "=" * 60)
    log("PHASE 13: FEATURE PARAMETERS")
    log("=" * 60)

    for fid in [0x02, 0x03, 0x04, 0x08, 0x0B]:
        fname = FEAT_NAMES.get(fid, f"0x{fid:02x}")
        # Try reading current parameters (send with empty extra payload)
        await s.send(ext(0x29, bytes((fid, 0x00))), f"feat_params_{fname}_00", timeout=3.0)
        await s.send(ext(0x29, bytes((fid, 0x01))), f"feat_params_{fname}_01", timeout=3.0)

    # ===== PHASE 14: Subscribe to secondary characteristics =====
    log("\n" + "=" * 60)
    log("PHASE 14: SECONDARY CHARACTERISTICS")
    log("=" * 60)

    for uuid in ALL_CHAR_UUIDS[1:]:  # skip primary notify (already subscribed)
        try:
            sec_q: asyncio.Queue[bytes] = asyncio.Queue()
            def make_cb(q):
                def cb(_, data):
                    q.put_nowait(bytes(data))
                return cb
            await client.start_notify(uuid, make_cb(sec_q))
            log(f"  Subscribed to {uuid}")
            # Listen briefly
            frames = []
            deadline = asyncio.get_running_loop().time() + 5.0
            while asyncio.get_running_loop().time() < deadline:
                try:
                    raw = await asyncio.wait_for(sec_q.get(), 1.0)
                    log(f"  [{uuid[-8:]}] NOTIFY: {raw.hex()}")
                    frames.append(raw.hex())
                except asyncio.TimeoutError:
                    pass
            await client.stop_notify(uuid)
            s.results[f"secondary_{uuid[-8:]}"] = frames
            if not frames:
                log(f"  [{uuid[-8:]}] (no notifications)")
        except Exception as e:
            log(f"  [{uuid[-8:]}] ERROR: {e}")

    # ===== PHASE 15: Read all readable chars =====
    log("\n" + "=" * 60)
    log("PHASE 15: READ CHARACTERISTICS")
    log("=" * 60)

    for service in client.services:
        for char in service.characteristics:
            if "read" in char.properties:
                try:
                    val = await client.read_gatt_char(char.uuid)
                    log(f"  {char.uuid}: {val.hex()}")
                    s.results[f"read_{char.uuid[-8:]}"] = val.hex()
                except Exception as e:
                    log(f"  {char.uuid}: ERROR {e}")

    # ===== PHASE 16: Unknown/undocumented commands =====
    log("\n" + "=" * 60)
    log("PHASE 16: PROBE UNDOCUMENTED COMMANDS")
    log("=" * 60)

    # Try various unknown packet tags with empty payload
    for tag in [0x01, 0x02, 0x03, 0x04, 0x05, 0x14, 0x15, 0x1E, 0x1F, 0x22, 0x23, 0x2A, 0x2C, 0x2D, 0x2E, 0x30, 0x33, 0x34, 0x35, 0x36]:
        await s.send(pkt(tag), f"probe_tag_0x{tag:02x}", timeout=2.0)

    # Try undocumented extended commands
    for cmd in [0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x10, 0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17, 0x18, 0x19, 0x1A, 0x1B, 0x1C, 0x1D, 0x1E, 0x1F, 0x24, 0x25, 0x28, 0x30]:
        await s.send(ext(cmd), f"probe_ext_0x{cmd:02x}", timeout=2.0)

    # ===== PHASE 17: Final status sweep =====
    log("\n" + "=" * 60)
    log("PHASE 17: FINAL STATUS SWEEP")
    log("=" * 60)

    for fid in range(0x0E):
        fname = FEAT_NAMES.get(fid, f"0x{fid:02x}")
        r = await s.send(ext(0x20, bytes((fid,))), f"final_status_{fname}", timeout=2.0)
        for f in r:
            if isinstance(f, BasePacket) and f.tag == 0x2F and len(f.payload) >= 6 and f.payload[0] == 0x21:
                p = f.payload
                log(f"  {fname}: mode={p[2]} status={STATUS_NAMES.get(p[3], p[3])} state={STATE_NAMES.get(p[4], p[4])} sub={p[5]}")

    # ===== PHASE 18: Final listen =====
    log("\n" + "=" * 60)
    log("PHASE 18: FINAL LISTEN (30s)")
    log("=" * 60)

    await s.listen(30, "final_listen_30s")

    # ===== DONE =====
    await client.stop_notify(NOTIFY_UUID)
    return s


async def main():
    log("=" * 60)
    log("EXHAUSTIVE OURA RING 4 DISCOVERY")
    log(f"Started: {datetime.now().isoformat()}")
    log("=" * 60)

    device = await find_ring(timeout=60)
    if not device:
        log("Ring not found!")
        return

    log(f"Found: {device.name} @ {device.address}")
    log("Connecting...")

    try:
        async with BleakClient(device, timeout=60.0) as client:
            log(f"Connected! MTU={client.mtu_size}")

            # Print GATT map
            log("\nGATT SERVICE MAP:")
            for service in client.services:
                for char in service.characteristics:
                    log(f"  0x{char.handle:04x} {char.uuid} [{', '.join(char.properties)}]")

            session = await run_session(client)

            # Summary
            log("\n" + "=" * 60)
            log("SESSION COMPLETE")
            log("=" * 60)
            log(f"Total EventPackets: {len(session.all_events)}")
            log(f"Total BasePacket responses: {len(session.all_responses)}")
            log(f"Probes executed: {len(session.results)}")

            if session.all_events:
                tag_counts = {}
                for e in session.all_events:
                    name = EVENT_NAMES.get(e.tag, f"0x{e.tag:02X}")
                    tag_counts[name] = tag_counts.get(name, 0) + 1
                log("Event tag distribution:")
                for name, count in sorted(tag_counts.items(), key=lambda x: -x[1]):
                    log(f"  {name}: {count}")

            # Save results
            outfile = f"exhaustive_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
            with open(outfile, "w") as f:
                json.dump(session.results, f, indent=2, default=str)
            log(f"\nResults saved to {outfile}")

            # Save log
            logfile = f"exhaustive_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
            with open(logfile, "w") as f:
                f.write("\n".join(log_lines))
            log(f"Log saved to {logfile}")

    except Exception as e:
        log(f"SESSION ERROR: {e}")
        traceback.print_exc()

        # Save partial results
        logfile = f"exhaustive_partial_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
        with open(logfile, "w") as f:
            f.write("\n".join(log_lines))
        log(f"Partial log saved to {logfile}")


if __name__ == "__main__":
    asyncio.run(main())
