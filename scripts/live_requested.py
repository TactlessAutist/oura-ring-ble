"""Try REQUESTED mode to activate sensors after setting user info."""
import asyncio, struct, sys, time as _time, os
from datetime import datetime, timezone
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
from bleak import BleakClient, BleakScanner
from oura_ring_ble.crypto import encrypt_auth_nonce
from oura_ring_ble.protocol import NotificationDecoder
from oura_ring_ble.models import BasePacket, EventPacket

WRITE = '98ed0002-a541-11e4-b6a0-0002a5d5c51b'
NOTIFY = '98ed0003-a541-11e4-b6a0-0002a5d5c51b'
KEY = bytes.fromhex(os.environ.get('OURA_AUTH_KEY', '00112233445566778899aabbccddeeff'))
STATUS = {0:'OFF',1:'ON',2:'SEARCHING',3:'NO_PPG',4:'COLD',5:'MOVEMENT',6:'IDENTIFYING'}
STATE = {0:'IDLE',1:'SCANNING',2:'MEASURING',3:'POSTPROC'}
FEAT = {2:'DAY_HR',3:'EX_HR',4:'SPO2',8:'REST_HR',0xB:'STEPS'}

def pkt(tag, p=b''): return bytes((tag, len(p))) + p
def ext(cmd, p=b''): return pkt(0x2F, bytes((cmd,)) + p)

async def main():
    print('Scanning...')
    device = await BleakScanner.find_device_by_filter(
        lambda d,ad: 'oura' in ((ad.local_name or d.name or '')).lower(), timeout=15.0)
    if not device: print('Not found'); return

    decoder = NotificationDecoder()
    q = asyncio.Queue()
    def on_n(_, data): q.put_nowait(bytes(data))

    async def send(data, label, timeout=5.0):
        while not q.empty(): q.get_nowait()
        decoder._buffer.clear()
        await client.write_gatt_char(WRITE, data, response=True)
        frames = []
        dl = asyncio.get_running_loop().time() + timeout
        while True:
            rem = dl - asyncio.get_running_loop().time()
            if rem <= 0: break
            try:
                raw = await asyncio.wait_for(q.get(), min(rem, 0.5))
                for f in decoder.feed(raw): frames.append(f)
                if frames: dl = min(dl, asyncio.get_running_loop().time() + 0.3)
            except asyncio.TimeoutError:
                if frames: break
        return frames

    async with BleakClient(device, timeout=60.0) as client:
        print('Connected!')
        await client.start_notify(NOTIFY, on_n)

        # Auth
        r = await send(ext(0x2B), 'nonce')
        nonce = r[0].payload[1:]
        r = await send(ext(0x2D, encrypt_auth_nonce(KEY, nonce)), 'auth')
        if r[0].payload[1] != 0: print('Auth FAILED'); return
        print('Authenticated!')

        # Time sync
        now = int(_time.time())
        tz_hh = int(datetime.now(timezone.utc).astimezone().utcoffset().total_seconds() / 1800)
        await send(pkt(0x12, struct.pack('<QB', now, tz_hh & 0xFF)), 'ts')

        # Enable features with REQUESTED mode (0x02)
        print('Enabling features (REQUESTED mode)...')
        for fid in [0x02, 0x03, 0x04, 0x08]:
            r = await send(ext(0x22, bytes([fid, 0x02])), f'enable_{fid:02x}')
            for f in r:
                if isinstance(f, BasePacket) and f.tag == 0x2F and len(f.payload) >= 3 and f.payload[0] == 0x23:
                    fn = FEAT.get(fid, '?')
                    print(f'  {fn}: result={f.payload[2]}')

        # Subscribe LATEST
        print('Subscribing (LATEST)...')
        for fid in [0x02, 0x03, 0x04, 0x08]:
            r = await send(ext(0x26, bytes([fid, 0x02])), f'sub_{fid:02x}')
            for f in r:
                if isinstance(f, BasePacket) and f.tag == 0x2F and len(f.payload) >= 3 and f.payload[0] == 0x27:
                    fn = FEAT.get(fid, '?')
                    res = {0:'OK',1:'NOT_SUP',2:'NOT_AVAIL',3:'NOT_FINGER'}
                    print(f'  {fn}: {res.get(f.payload[2], f.payload[2])}')

        # Check status
        print('Initial status:')
        for fid in [0x02, 0x03, 0x04, 0x08]:
            r = await send(ext(0x20, bytes([fid])), f's_{fid:02x}', timeout=3.0)
            for f in r:
                if isinstance(f, BasePacket) and f.tag == 0x2F and len(f.payload) >= 6 and f.payload[0] == 0x21:
                    p = f.payload
                    fn = FEAT.get(p[1], '?')
                    print(f'  {fn}: mode={p[2]} status={STATUS.get(p[3],p[3])} state={STATE.get(p[4],p[4])} sub={p[5]}')

        # Stream with periodic polls
        print()
        print('=' * 60)
        print('  STREAMING (120s, polling every 15s)')
        print('=' * 60)

        start = asyncio.get_running_loop().time()
        event_count = 0
        meas_count = 0
        last_poll = start
        last_status_key = ''

        while asyncio.get_running_loop().time() - start < 120:
            elapsed = asyncio.get_running_loop().time() - start

            # Poll every 15s to keep connection alive
            if asyncio.get_running_loop().time() - last_poll > 15:
                last_poll = asyncio.get_running_loop().time()
                while not q.empty(): q.get_nowait()
                await client.write_gatt_char(WRITE, ext(0x20, bytes([0x02])), response=True)
                await asyncio.sleep(0.3)
                await client.write_gatt_char(WRITE, pkt(0x0C), response=True)
                await asyncio.sleep(0.3)

            try:
                raw = await asyncio.wait_for(q.get(), 1.0)
            except asyncio.TimeoutError:
                continue

            for frame in decoder.feed(raw):
                if isinstance(frame, EventPacket):
                    event_count += 1
                    print(f'  [{elapsed:5.1f}s] EVENT {frame.tag_name} ts={frame.timestamp} {frame.payload.hex()}')

                elif isinstance(frame, BasePacket) and frame.tag == 0x2F:
                    p = frame.payload
                    cmd = p[0]
                    if cmd == 0x21 and len(p) >= 6:
                        fid = p[1]
                        fn = FEAT.get(fid, f'0x{fid:02x}')
                        s = f'{fn}: {STATUS.get(p[3],p[3])}/{STATE.get(p[4],p[4])}'
                        if s != last_status_key:
                            last_status_key = s
                            print(f'  [{elapsed:5.1f}s] STATUS {s}')
                            if p[3] == 1 and p[4] == 2:
                                print(f'  >>> {fn} SENSOR LOCKED - MEASURING! <<<')
                    elif cmd == 0x28:
                        meas_count += 1
                        if meas_count <= 5 or meas_count % 20 == 0:
                            data = p[1:]
                            print(f'  [{elapsed:5.1f}s] MEAS#{meas_count}: {data.hex()}')

                elif isinstance(frame, BasePacket) and frame.tag == 0x0d:
                    print(f'  [{elapsed:5.1f}s] BATTERY: {frame.payload[0]}%')

        print(f'\n  Total: Events={event_count}, Measurements={meas_count}')
        await client.stop_notify(NOTIFY)
    print('Done.')

asyncio.run(main())
