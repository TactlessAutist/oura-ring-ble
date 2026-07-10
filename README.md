# oura-ring-ble

Unofficial Python BLE client for Oura Ring 4, built from the reverse-engineered protocol published at `ringverse/protocol`.

## Why this exists

I wanted my raw Oura data off the ring and onto my own machine, over Bluetooth, without going through Oura's cloud or their app. The official app shows you scores. It does not hand you the underlying event stream, and it does not let you talk to the ring directly. So I read the reverse-engineered protocol, set an auth key on my own ring, and wrote a client that connects, authenticates, and pulls the events.

This is a protocol client, not a health app. It gives you the frames. What you do with them is your problem.

## Status

This decodes the transport and the documented request surface. It does not fully decode most sensor payloads yet, because the public spec documents event tags and framing but not the inner field layout of each event body. If you reverse more of the payload layout, send a patch.

What this package does:

- Connects over Bluetooth using the documented Oura Ring 4 write/notify channel.
- Authenticates with the documented nonce + AES flow.
- Supports the documented request surface for device info, time sync, event sync, feature status, feature subscriptions, ring mode, notifications, user info, and DFU-related packets.
- Streams live event frames and syncs historical event pages.
- Extracts stored auth keys from a normal Finder/iTunes iPhone backup by resolving `Manifest.db` entries for the Oura app database.

What it does not do yet:

- Decode the inner payload layout for most sensor event types, because the reverse-engineered spec currently documents event tags and framing but not the full field layout of each event body.
- Guarantee compatibility with pre-Ring-4 hardware.

## Coexisting with the phone app

The ring holds one BLE connection at a time. While this client is connected, your phone cannot be, so either disconnect the ring in the Oura app or turn the phone's Bluetooth off first. When you are done, the phone reconnects on its own and the app syncs normally. Nothing about using this client breaks the pairing, because the auth key is shared, not moved.

## Install

```bash
python3 -m pip install -e .
```

Requires Python 3.10+, `bleak`, and `cryptography`. macOS and Linux are the tested platforms.

## Config

Copy `.env.example` to `.env` and fill it in. `.env` is gitignored.

- `OURA_AUTH_KEY` - 16-byte auth key as 32 hex chars. Either generate one and write it to the ring in setup mode, or extract it from an iOS backup (see below). The scripts read this from the environment.
- `OURA_RING_ADDRESS` - optional. macOS rotates the CoreBluetooth address, so name-based discovery is usually easier.

Do not commit your real auth key. It bonds a client to your ring.

## Quick start

```python
import asyncio

from oura_ring_ble import FeatureId, FeatureSubscriptionMode, OuraRing4Client


async def main() -> None:
    client = OuraRing4Client(
        address="XX:XX:XX:XX:XX:XX",
        auth_key="00112233445566778899aabbccddeeff",
    )

    await client.connect()
    try:
        await client.authenticate()
        anchor = await client.sync_time()
        battery = await client.get_battery_level()
        print(anchor, battery)

        page = await client.get_events(start_timestamp=0)
        print(f"synced {len(page.events)} historical events")

        await client.set_feature_subscription(
            FeatureId.SPO2,
            FeatureSubscriptionMode.LATEST,
        )

        async for event in client.iter_events():
            print(event.tag_name, event.timestamp, event.payload.hex())
    finally:
        await client.disconnect()


asyncio.run(main())
```

## iOS auth key extraction

```python
from oura_ring_ble import extract_auth_keys_from_ios_backup

for item in extract_auth_keys_from_ios_backup("/path/to/iTunes/backup/root"):
    print(item.source, item.ring_id, item.auth_key.hex())
```

Or use the helper script against a normal Mac backup root, a specific device-backup directory, or a copied `assa.sqlite`:

```bash
PYTHONPATH=src python3 scripts/extract_ios_auth_key.py
PYTHONPATH=src python3 scripts/extract_ios_auth_key.py ~/Library/Application\ Support/MobileSync/Backup
PYTHONPATH=src python3 scripts/extract_ios_auth_key.py /path/to/assa.sqlite
```

By default the extractor collapses duplicate keys. If you want every raw row:

```bash
PYTHONPATH=src python3 scripts/extract_ios_auth_key.py --all
```

To validate the extracted candidates against a live ring:

```bash
export OURA_RING_ADDRESS="XX:XX:XX:XX:XX:XX"
PYTHONPATH=src python3 scripts/find_valid_auth_key.py
```

To list the device identifiers Bleak sees nearby:

```bash
PYTHONPATH=src python3 scripts/list_ble_devices.py
```

On macOS you can also try Bluetooth addresses instead of CoreBluetooth UUIDs:

```bash
PYTHONPATH=src python3 scripts/list_ble_devices.py --use-bdaddr
PYTHONPATH=src python3 scripts/find_valid_auth_key.py --use-bdaddr --name "Oura Ring 4" --poll-interval 5 --connect-timeout 30 --timeout 15
```

To debug the raw BLE transport if key validation only times out:

```bash
PYTHONPATH=src python3 scripts/debug_oura_transport.py --use-bdaddr --name "Oura Ring 4" --poll-interval 5 --connect-timeout 30 --timeout 15
```

## Safety

The client defaults to a non-destructive workflow. The following operations are gated behind `allow_risky_operations=True`:

- setting the auth key on the ring
- flight mode
- firmware update / DFU packets
- factory reset
- manufacturing-mode packets
- user info writes
- BLE mode changes

Those methods still exist, but they raise `PermissionError` unless explicitly enabled.

## Limitations

- Most sensor event payloads are not decoded. You get tag, timestamp, and raw bytes.
- Only tested against Oura Ring 4. Older hardware is not supported.
- macOS exposes CoreBluetooth UUIDs rather than MAC addresses, so address handling differs by platform.
- Unofficial and unaffiliated with Oura. The protocol can change under you at any firmware update. Use at your own risk.

## License

MIT. See [LICENSE](LICENSE).
