"""
Dump ALL stored events from the Oura Ring.

Syncs every page until bytes_left=0, decodes and categorizes everything,
saves to JSON with human-readable summaries.
"""
import asyncio
import json
import os
import struct
import sys
import time as _time
from datetime import datetime, timezone
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from bleak import BleakClient, BleakScanner
from oura_ring_ble.crypto import encrypt_auth_nonce
from oura_ring_ble.protocol import NotificationDecoder
from oura_ring_ble.models import BasePacket, EventPacket
from oura_ring_ble.enums import EventTag

WRITE = "98ed0002-a541-11e4-b6a0-0002a5d5c51b"
NOTIFY = "98ed0003-a541-11e4-b6a0-0002a5d5c51b"
KEY = bytes.fromhex(os.environ.get("OURA_AUTH_KEY", "00112233445566778899aabbccddeeff"))


def pkt(tag, p=b""):
    return bytes((tag, len(p))) + p


def ext(cmd, p=b""):
    return pkt(0x2F, bytes((cmd,)) + p)


def try_ascii(data: bytes) -> str | None:
    try:
        s = data.decode("ascii")
        if all(32 <= ord(c) < 127 or c in "\n\r\t" for c in s):
            return s
    except (UnicodeDecodeError, ValueError):
        pass
    return None


def decode_temp(payload: bytes) -> dict | None:
    if len(payload) < 6:
        return None
    v1 = struct.unpack_from("<H", payload, 0)[0]
    v2 = struct.unpack_from("<H", payload, 2)[0]
    v3 = struct.unpack_from("<H", payload, 4)[0]
    return {
        "finger_c": round(v1 / 100, 2),
        "core_est_c": round(v2 / 100, 2),
        "distal_c": round(v3 / 100, 2),
    }


async def find_ring():
    for attempt in range(20):
        device = await BleakScanner.find_device_by_filter(
            lambda d, ad: "oura" in ((ad.local_name or d.name or "")).lower(),
            timeout=5.0,
        )
        if device:
            return device
        if attempt % 5 == 4:
            print(f"  scan attempt {attempt + 1}...")
    return None


async def main():
    print("Scanning for ring...")
    device = await find_ring()
    if not device:
        print("Not found")
        return

    decoder = NotificationDecoder()
    q: asyncio.Queue[bytes] = asyncio.Queue()

    def on_n(_, data):
        q.put_nowait(bytes(data))

    print(f"Connecting to {device.name}...")
    async with BleakClient(device, timeout=60.0) as client:
        print("Connected!")
        await client.start_notify(NOTIFY, on_n)

        # Auth
        while not q.empty():
            q.get_nowait()
        await client.write_gatt_char(WRITE, ext(0x2B), response=True)
        raw = await asyncio.wait_for(q.get(), 5)
        nonce = decoder.feed(raw)[0].payload[1:]
        while not q.empty():
            q.get_nowait()
        decoder._buffer.clear()
        await client.write_gatt_char(
            WRITE, ext(0x2D, encrypt_auth_nonce(KEY, nonce)), response=True
        )
        raw = await asyncio.wait_for(q.get(), 5)
        if decoder.feed(raw)[0].payload[1] != 0:
            print("Auth FAILED")
            return
        print("Authenticated!")

        # Time sync to get anchor
        while not q.empty():
            q.get_nowait()
        decoder._buffer.clear()
        now = int(_time.time())
        tz_hh = int(
            datetime.now(timezone.utc).astimezone().utcoffset().total_seconds() / 1800
        )
        await client.write_gatt_char(
            WRITE, pkt(0x12, struct.pack("<QB", now, tz_hh & 0xFF)), response=True
        )
        await asyncio.sleep(0.5)
        dev_ts = 0
        while not q.empty():
            for f in decoder.feed(q.get_nowait()):
                if isinstance(f, BasePacket) and f.tag == 0x13 and len(f.payload) >= 4:
                    dev_ts = struct.unpack_from("<I", f.payload, 0)[0]
        print(f"Time anchor: unix={now} device={dev_ts}")

        # Sync ALL events
        print("\nSyncing all events...")
        all_events: list[EventPacket] = []
        cursor = 0
        page_num = 0
        total_bytes_left = None

        while True:
            page_num += 1
            while not q.empty():
                q.get_nowait()
            decoder._buffer.clear()

            payload = struct.pack("<IBi", cursor, 0xFF, -1)
            await client.write_gatt_char(WRITE, pkt(0x10, payload), response=True)

            events: list[EventPacket] = []
            footer = None
            deadline = asyncio.get_running_loop().time() + 15.0
            while asyncio.get_running_loop().time() < deadline:
                try:
                    raw = await asyncio.wait_for(q.get(), 3.0)
                    for f in decoder.feed(raw):
                        if isinstance(f, EventPacket):
                            events.append(f)
                        elif isinstance(f, BasePacket) and f.tag == 0x11:
                            footer = f
                except asyncio.TimeoutError:
                    break

            all_events.extend(events)

            if footer and len(footer.payload) >= 6:
                events_received = footer.payload[0]
                bytes_left = struct.unpack_from("<I", footer.payload, 2)[0]
                total_bytes_left = bytes_left
                print(
                    f"  Page {page_num}: {len(events)} events "
                    f"(total: {len(all_events)}, bytes_left: {bytes_left})"
                )
                if bytes_left == 0 or events_received == 0:
                    break
            elif not events:
                print(f"  Page {page_num}: no events, stopping")
                break
            else:
                print(f"  Page {page_num}: {len(events)} events (no footer)")

            if events:
                cursor = events[-1].timestamp + 1

        print(f"\nTotal events synced: {len(all_events)}")

        # Categorize and decode
        by_type: dict[str, list] = defaultdict(list)
        for e in all_events:
            name = e.tag_name
            entry = {
                "timestamp": e.timestamp,
                "payload_hex": e.payload.hex(),
                "payload_len": len(e.payload),
            }

            # Convert timestamp to wall clock if we have anchor
            if dev_ts > 0:
                wall = now + (e.timestamp - dev_ts)
                entry["wall_time"] = datetime.fromtimestamp(
                    wall, tz=timezone.utc
                ).isoformat()

            # Decode known types
            if e.tag == EventTag.DEBUG_EVENT:
                ascii_str = try_ascii(e.payload)
                if ascii_str:
                    entry["text"] = ascii_str

            elif e.tag == EventTag.TEMP_EVENT:
                temp = decode_temp(e.payload)
                if temp:
                    entry["decoded"] = temp

            elif e.tag == EventTag.STATE_CHANGE:
                ascii_str = try_ascii(e.payload[1:])
                if ascii_str:
                    entry["state"] = e.payload[0]
                    entry["text"] = ascii_str

            elif e.tag == EventTag.WEAR_EVENT:
                entry["decoded"] = {"wear_state": e.payload[0] if e.payload else None}

            elif e.tag == EventTag.BLE_CONNECTION:
                entry["decoded"] = {"type": e.payload[0] if e.payload else None}

            by_type[name].append(entry)

        # Print summary
        print("\n" + "=" * 60)
        print("EVENT TYPE SUMMARY")
        print("=" * 60)
        for name in sorted(by_type.keys(), key=lambda n: -len(by_type[n])):
            entries = by_type[name]
            print(f"\n  {name}: {len(entries)} events")

            # Show payload sizes
            sizes = set(e["payload_len"] for e in entries)
            print(f"    Payload sizes: {sorted(sizes)}")

            # Show time range
            if entries[0].get("wall_time"):
                print(f"    First: {entries[0]['wall_time']}")
                print(f"    Last:  {entries[-1]['wall_time']}")

            # Show samples
            if name == "TEMP_EVENT":
                for e in entries[:5]:
                    if "decoded" in e:
                        d = e["decoded"]
                        print(
                            f"    {e.get('wall_time','?')}: "
                            f"finger={d['finger_c']}C core={d['core_est_c']}C distal={d['distal_c']}C"
                        )

            elif name == "DEBUG_EVENT":
                seen = set()
                for e in entries:
                    if "text" in e and e["text"] not in seen and len(seen) < 15:
                        seen.add(e["text"])
                        print(f"    {e['text']}")

            elif name == "STATE_CHANGE":
                for e in entries[:10]:
                    print(
                        f"    state={e.get('state','?')} {e.get('text', e['payload_hex'])}"
                    )

            elif name in ("IBI_AND_AMPLITUDE_EVENT", "SPO2_IBI_AND_AMPLITUDE_EVENT"):
                # Show first few with byte analysis
                for e in entries[:3]:
                    raw = bytes.fromhex(e["payload_hex"])
                    first_bytes = list(raw[:6])
                    print(f"    {e.get('wall_time','?')}: first_bytes={first_bytes} full={e['payload_hex']}")

            elif name == "SPO2_EVENT":
                for e in entries[:5]:
                    print(f"    {e.get('wall_time','?')}: {e['payload_hex']}")

            elif name == "FEATURE_SESSION":
                for e in entries[:5]:
                    print(f"    {e.get('wall_time','?')}: {e['payload_hex']}")

            else:
                for e in entries[:3]:
                    print(f"    {e.get('wall_time','?')}: {e['payload_hex']}")

        # Save full dump
        outfile = f"event_dump_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        with open(outfile, "w") as f:
            json.dump(
                {
                    "sync_time": datetime.now().isoformat(),
                    "time_anchor": {"unix": now, "device": dev_ts},
                    "total_events": len(all_events),
                    "events_by_type": {k: v for k, v in by_type.items()},
                },
                f,
                indent=2,
            )
        print(f"\nFull dump saved to {outfile}")

        await client.stop_notify(NOTIFY)
    print("Done.")


if __name__ == "__main__":
    asyncio.run(main())
