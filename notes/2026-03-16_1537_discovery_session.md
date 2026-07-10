# Oura Ring 4 BLE Discovery Session
**Date:** 2026-03-16 15:37
**Ring State:** Factory reset, on charger, setup mode (blinking blue light)

---

## Connection Findings

- **Ring advertises as "Oura <16-char device serial>" in setup mode** (on charger after factory reset; serial redacted here)
- **Ring advertises as "Oura Ring 4" when off charger** but REFUSES BLE connections in that state
- BLE address rotates every scan (macOS CoreBluetooth UUIDs, not stable)
- Must discover by name, not address
- Connection only succeeds in setup mode on charger (~1.8-5.5s connect time)
- GATT handles differ from hardcoded values in protocol.py:
  - Actual notify: `0x0011` (UUID `98ed0003-...`) -- code had `0x0012`
  - Actual write:  `0x0014` (UUID `98ed0002-...`) -- code had `0x0015`
  - **Fix:** Use UUIDs instead of integer handles for robustness

## GATT Service Map

All under service `98ed0001-a541-11e4-b6a0-0002a5d5c51b`:

| Handle | UUID | Properties |
|--------|------|-----------|
| 0x0011 | 98ed0003-... | notify, read |
| 0x0014 | 98ed0002-... | write-without-response, write |
| 0x0016 | 98ed0004-... | write, write-without-response, read, indicate, notify |
| 0x0019 | 98ed0005-... | write-without-response, notify |
| 0x001c | 98ed0006-... | write-without-response, notify |

Plus DFU service `00060000-f8ce-11e4-abf4-0002a5d5c51b`:

| Handle | UUID | Properties |
|--------|------|-----------|
| 0x0020 | 00060001-... | write-without-response, write, notify |

Readable characteristics (0x0011, 0x0016) returned all zeros when read directly.

## Firmware & Device Info

- **Firmware response (raw):** `091202000002090b01000105000fbcdc72f838a0`
- **API version:** 2.0
- **Firmware:** 2.9.11
- **Bootloader:** 1.0.1
- **BLE stack:** 5.0.15

## Battery

- **Raw:** `0d0663630000a510`
- **Level:** 99% (0x63)
- On charger

## Serial / Product Info

| Probe | Raw Response | Decoded |
|-------|-------------|---------|
| HW ID (frodo) | `191100...` (redacted: ASCII, last 4 serial chars + model) | `XXXXORE_06` |
| HW ID (not frodo) | `1911004f52455f303600000000000000000000` | `ORE_06` |
| Product code (gandalf) | `190a00010000000d00000004` | (binary, needs parsing) |
| Product code (frodo) | `19050001000199` | (binary) |
| Serial (old) | `19110007000000...` (redacted: ASCII-encoded 12-char serial) | `XXXXXXXXXXXX` (redacted) |
| Serial (new) | `191100...` (redacted: ASCII-encoded 16-char serial) | `XXXXXXXXXXXXXXXX` (redacted) |

## Auth Nonce

- Successfully retrieved: `ef4ff7bd1687154e25e45e8c5de853`
- Ring is ready for authentication
- **No auth key is currently set** (factory reset state)

## Self Test

- **Raw:** `0b0a00000000ffffffff3846`
- **Result:** `0x00000000` = ALL SUBSYSTEMS PASSED
- Bitmask `0xffffffff` = all tested

## Capabilities

- **Page 0xFF:** `0202` (2 capability pages)
- **Page 0x00:** `020200050103020503030404050108020900` -- lists feature IDs and their parameter counts
- **Page 0x01:** `02020a060b000c000d010e0210001200` -- additional features/parameters

## Feature Status (All 14 Features)

| Feature (ID) | Mode | Status | State | Subscription |
|--------------|------|--------|-------|-------------|
| BACKGROUND_DFU (0x00) | OFF (0) | OFF (0) | IDLE (0) | LATEST (2) |
| RESEARCH_DATA (0x01) | OFF (0) | OFF (0) | IDLE (0) | LATEST (2) |
| DAYTIME_HR (0x02) | AUTO (1) | OFF (0) | IDLE (0) | OFF (0) |
| EXERCISE_HR (0x03) | OFF (0) | OFF (0) | IDLE (0) | OFF (0) |
| SPO2 (0x04) | OFF (0) | OFF (0) | IDLE (0) | OFF (0) |
| BUNDLING (0x05) | OFF (0) | OFF (0) | IDLE (0) | LATEST (2) |
| ENCRYPTED_API (0x06) | OFF (0) | OFF (0) | IDLE (0) | STATE (1) |
| TAP_TO_TAG (0x07) | OFF (0) | OFF (0) | IDLE (0) | STATE (1) |
| RESTING_HR (0x08) | AUTO (1) | OFF (0) | IDLE (0) | OFF (0) |
| APP_AUTH (0x09) | OFF (0) | OFF (0) | IDLE (0) | LATEST (2) |
| BLE_MODE (0x0A) | OFF (0) | OFF (0) | IDLE (0) | LATEST (2) |
| REAL_STEPS (0x0B) | OFF (0) | OFF (0) | IDLE (0) | OFF (0) |
| EXPERIMENTAL (0x0C) | OFF (0) | OFF (0) | IDLE (0) | OFF (0) |
| CVA_PPG_SAMPLER (0x0D) | OFF (0) | OFF (0) | IDLE (0) | OFF (0) |

**Notable:** DAYTIME_HR and RESTING_HR are in AUTOMATIC mode (enabled by default). Everything else is OFF. No features are actively measuring (all IDLE) -- expected on charger with no finger.

## Feature Subscriptions (LATEST mode)

| Feature | Response | Meaning |
|---------|----------|---------|
| DAYTIME_HR | `0x00` | SUCCESS |
| EXERCISE_HR | `0x02` | NOT_AVAILABLE |
| SPO2 | `0x02` | NOT_AVAILABLE |
| RESTING_HR | `0x02` | NOT_AVAILABLE |
| REAL_STEPS | `0x02` | NOT_AVAILABLE |
| RESEARCH_DATA | `0x02` | NOT_AVAILABLE |

Only DAYTIME_HR accepted subscription. Others returned NOT_AVAILABLE (ring not on finger / feature not enabled).

## Other Probes

- **Sleep analysis check:** Response `0x00` (no sleep analysis in progress)
- **Realtime measurements:** Response `0x0101` (meaning TBD)
- **Events from timestamp 0:** No response (no stored events after factory reset)
- **Secondary characteristics (0x0004, 0x0005, 0x0006, DFU):** All subscribed successfully to notify, but no notifications received in 3s windows
- **Live event listening (10s):** No events received (expected -- on charger, no finger)

## Auth Key Setup (~15:45)

### Process
1. Generated random 16-byte auth key (redacted; example placeholder `00112233445566778899aabbccddeeff`)
2. Connected to ring while in setup mode on charger
3. Sent `SET_AUTH_KEY` (tag `0x24`, payload = 16-byte key)
4. Response: `250100` = **SUCCESS** (result byte `0x00`)
5. Verified by requesting auth nonce, encrypting with AES-ECB, sending `AUTHENTICATE`
6. Auth response: `2f022e00` = **SUCCESS** (result `0x00`)
7. Key saved to `.env` as `OURA_AUTH_KEY=<your-16-byte-hex-key>`

### Key Insight
- After setting the auth key on charger, the ring **accepts BLE connections when off charger (on finger)**
- Before setting auth key, ring advertised but refused connections when off charger
- The auth key effectively "bonds" our client to the ring

---

## On-Finger Session (~15:50)

### Connection
- Ring off charger, on finger
- Advertised as **"Oura Ring 4"** (not setup name)
- **Connected successfully!** Auth with stored key worked perfectly
- Same CoreBluetooth UUID `D7CF29EE-06E7-4067-2747-404E9B31333C` (happened to be same, but can rotate)

### Battery (on finger)
- Raw: `0d0663000000a510`
- Level: 99% (0x63)

### Feature Status (on finger)

| Feature (ID) | Mode | Status | State | Sub |
|--------------|------|--------|-------|-----|
| DAYTIME_HR (0x02) | AUTO (1) | ON (1) | SCANNING (1) | LATEST (2) |
| EXERCISE_HR (0x03) | OFF (0) | OFF (0) | IDLE (0) | OFF (0) |
| SPO2 (0x04) | OFF (0) | OFF (0) | IDLE (0) | OFF (0) |
| RESTING_HR (0x08) | AUTO (1) | OFF (0) | IDLE (0) | OFF (0) |
| REAL_STEPS (0x0B) | OFF (0) | OFF (0) | IDLE (0) | OFF (0) |

**DAYTIME_HR is now ON and SCANNING** -- it detected the finger!

### Enabling Features
Sent `SET_FEATURE_MODE` (command `0x22`) with mode=AUTOMATIC (0x01) for:

| Feature | Enable Response | Meaning |
|---------|----------------|---------|
| EXERCISE_HR | `2f03230300` | SUCCESS (0x00) |
| SPO2 | `2f03230400` | SUCCESS (0x00) |
| REAL_STEPS | `2f03230b00` | SUCCESS (0x00) |

### Feature Status After Enabling

| Feature (ID) | Mode | Status | State | Sub |
|--------------|------|--------|-------|-----|
| DAYTIME_HR (0x02) | AUTO (1) | ON (1) | SCANNING (1) | LATEST (2) |
| EXERCISE_HR (0x03) | AUTO (1) | SEARCHING (2) | SCANNING (1) | OFF (0) |
| SPO2 (0x04) | AUTO (1) | OFF (0) | IDLE (0) | OFF (0) |
| RESTING_HR (0x08) | AUTO (1) | OFF (0) | IDLE (0) | OFF (0) |
| REAL_STEPS (0x0B) | AUTO (1) | ON (1) | SCANNING (1) | LATEST (2) |

- **EXERCISE_HR** went to SEARCHING/SCANNING after enabling
- **REAL_STEPS** went to ON/SCANNING
- **SPO2** stayed OFF/IDLE (may need different trigger or warm-up time)

### Subscriptions (on finger)

| Feature | Response | Meaning |
|---------|----------|---------|
| DAYTIME_HR | `0x00` | SUCCESS |
| SPO2 | `0x02` | NOT_AVAILABLE (still off) |
| RESTING_HR | `0x02` | NOT_AVAILABLE |
| REAL_STEPS | `0x02` | NOT_AVAILABLE |

### Live Events: 52 events in 45 seconds!

All events were tag `0x2F` (EXTENDED_REQUEST), 17 bytes each. Pattern:
```
2f 0f 28 02 [01|11] 02 0000 [4-byte-value] 00000000 [2-byte-suffix]
```

Breakdown of the event structure:
- `2f` = EXTENDED_REQUEST tag
- `0f` = length (15 bytes)
- `28` = CHECK_SLEEP_ANALYSIS command (0x28)
- `02` = feature_id (DAYTIME_HR)
- `01` or `11` = sub-type (possibly HR measurement vs status update)
- `02` = status (SEARCHING)
- `0000` = padding?
- 4 bytes = measurement value (little-endian, varies: e.g. `9b32` = 0x329B = 12955, could be IBI in 1/1024s?)
- `00000000` = padding/timestamp?
- 2 bytes = suffix (changed from `1c0d` to `2b0d` to `280d` over time -- possibly signal quality?)
- `7f` = terminator?

The ring was actively measuring heart rate (DAYTIME_HR feature) and streaming data back ~1 event per second.

---

## Key Takeaways

1. **Ring works perfectly in setup mode on charger** -- all commands respond correctly
2. **Setting auth key enables off-charger connections** -- this is the "bonding" step
3. **On finger: DAYTIME_HR auto-activates**, starts SCANNING, streams ~1 event/sec
4. **EXERCISE_HR and REAL_STEPS can be enabled** via SET_FEATURE_MODE
5. **SPO2 and RESTING_HR** didn't activate immediately -- may need longer warm-up or different conditions
6. **GATT handles shifted** from what protocol.py expects -- use UUIDs instead
7. **Event format needs decoding** -- the 0x28-prefixed events contain HR measurement data but the field layout needs reverse engineering
8. **All 52 events were from DAYTIME_HR** -- the ring was actively measuring heart rate on the finger

## Exhaustive Discovery Session (~16:16-16:20)

### Event Sync - Massive Data Retrieved

- Got **510 EventPackets** from syncing events from timestamp 0
- Mostly `DEBUG_EVENT` and `DEBUG_DATA` types containing ASCII-encoded internal ring state
- The debug events contain human-readable key-value pairs about the ring's internal state
- The `events_from_0` response contained a `GET_EVENTS_RESPONSE` footer at the end: `tag=0x11 ff003f5a00000300` -- the `0xff` (255) indicates max events per response were returned, and the remaining bytes indicate `bytes_left`, meaning there are more events still to sync beyond the 510 retrieved

### Decoded Debug Events (Boot Sequence)

| Key | Value | Meaning |
|-----|-------|---------|
| `blestda` | `50` | BLE standard advertisement interval |
| `git` | `<redacted>` | Firmware git commit hash |
| `SNH` | `<redacted>` | Serial number (high part) |
| `SNL` | `<redacted>` | Serial number (low part) |
| `HWID` | `ORE_06` | Hardware ID |
| `Sw to App` | -- | Switched to application mode |
| `in_bed` | `0` | Not in bed (sleep detection) |
| `i_info` | `6` | Info level |
| `bc` | `0x14` | Boot count = 20 |
| `pf` | `0x7` | Platform flags |
| `EFLO` | `0` | Event flow |
| `CcM` | `1` | Connection mode |
| `CcP` | `1;NA` | Connection parameters |
| `CcV` | `645010CC` | Connection version/config |
| `ChgSt` | `0000081e` | Charger state |
| `FGdcap` | `42` | Fuel gauge design capacity: 42 mAh |
| `tef` | `1991;0000` | Temperature/efficiency |
| `BMVbI` | `50` | Battery millivolt/current baseline: 50 |
| `bleseck` | `15` | BLE security key length: 15 |
| `blep256` | `401` | BLE P256 parameters |
| `acm_bma456` | -- | Accelerometer: Bosch BMA456 |
| `rdata init` | -- | Research data initialized |
| `FGVf%` | `87` | Fuel gauge voltage factor: 87% |
| `BLS` | `3` | BLE stack version 3 |
| `chg_rp` | `0;0` | Charger report params |
| `chgv` | `6776;4312` | Charger voltage readings (mV) |
| `chg_hs` | `5250` | Charger high-side voltage: 5250 mV |
| `chg_ind` | `100;1` | Charger indicator: 100% charged |
| `chg_rc` | `1;1` | Charger regulation cycle |
| `chg_bc` | `3` | Charger battery count: 3 |

### Feature Enable Results

All three modes tested (AUTO, REQUESTED, REQ_SUB) for each feature:

| Feature | AUTO | REQUESTED | REQ_SUB | Notes |
|---------|------|-----------|---------|-------|
| DAY_HR | 0 (success) | 0 (success) | 0 (success) | All three modes succeeded |
| EX_HR | 32 (error) | 0 (success) | 1 | AUTO returned error |
| SPO2 | 0 (success) | 0 (success) | 1 | |
| REST_HR | 0 (success) | 0 (success) | 1 | |
| STEPS | 0 (success) | 0 (success) | 1 | |
| RESEARCH | 2 (not available) | 2 (not available) | 2 (not available) | All returned 2 -- needs special enablement |
| TAP_TAG | 1 | 1 | 1 | Not supported on this hardware/firmware |
| EXPERIMENTAL | 0 (success) | 0 (success) | 1 | |
| CVA_PPG | 0 (success) | 0 (success) | 1 | |

### Feature Status After Enabling (on Finger)

| Feature | Mode | Status | Sub | Notes |
|---------|------|--------|-----|-------|
| DAY_HR | REQUESTED (3) | NO_PPG (3) / ON (1) | LATEST (2) | Set to REQUESTED mode, no PPG signal at first |
| EX_HR | REQUESTED (2) | ON (1) | LATEST (2) | |
| SPO2 | REQUESTED (2) | OFF (0) | STATE (1) | |
| REST_HR | REQUESTED (2) | OFF (0) | OFF (0) | |
| STEPS | REQUESTED (2) | ON (1) | LATEST (2) | |
| EXPERIMENTAL | REQUESTED (2) | OFF (0) | OFF (0) | |
| CVA_PPG | AUTO (1) | OFF (0) | OFF (0) | Reverted to AUTO despite being set |

### Subscription Results

| Subscription | Result | Notes |
|-------------|--------|-------|
| DAY_HR LATEST | OK (0) | |
| CVA_PPG STATE | OK (0) | Interesting -- STATE subscription worked |
| All others | NOT_AVAILABLE (2) or NOT_SUPPORTED (1) | TAP_TAG returned NOT_SUPPORTED (1) |

### Notification Flags

- `set_notif_flags 0x3F`: Succeeded (`0x00`), triggered tag `0x1F` response `20050300`
- `set_notif_flags 0xFF`: Succeeded (`0x00`)

### Realtime Measurements

- All variants (`0x01`, `0xFF`, `0x00`) returned same response: `0x07 01` (enabled)
- One variant triggered tag `0x1F` response `20050300`

### Ring Modes

- Normal mode (`0x00`): Accepted; got measurement data during wait
- Fast HR mode (`0x01`): No direct response, but measurements continued
- **14 measurement frames received** during 15s fast HR listen
- Measurements continued after switching back to normal mode

### Bundling

- Enable: Response `0401` (result=1, enabled)
- Disable: Response `0401` (same result format)

### Sleep Analysis

- Check (force=0): Response `0x00` (no analysis in progress)
- Force (force=1): Response `0x00` (started/acknowledged)

### Feature Parameters

- All feature parameter probes (`feat_params_*_00` and `*_01`) returned `0x2A` command responses
- Most returned `2a XX 00` -- parameter query acknowledged

### Undocumented Extended Commands

Most undocumented extended commands returned `00XX` (command echo with `0x00` prefix = "unknown command" response).

Notable exceptions:
- `ext 0x30`: Returned `31663df800` -- looks like a timestamp/state response (`0x31` = SET_RING_MODE_RESPONSE?)
- `ext 0x24`: No response at all (timeout)

### Undocumented Packet Tags

- Tags `0x01`-`0x05`: No direct response (measurement data only in queue)
- Tag `0x03`: No response
- Tag `0x22`: Response `0x23 ffff` (SET_AUTH_KEY_RESPONSE with error -- as expected without a valid key payload)
- Tags `0x23`-`0x36`: Mostly no direct response; measurement data interleaved

### 0x28 Measurement Stream Analysis

The measurement notifications (`cmd 0x28`) flowed consistently throughout the session.

**Structure:** `feat_id sub_type status 0000 [2-byte-value] 00000000 [byte] [byte] 7f`

Key observations:
- `feat_id` alternates between `0x02` (DAY_HR) with subtype `0x01` and subtype `0x11` -- likely two separate sensor channels
- `status` was always `0x02` (SEARCHING) throughout the session -- the sensor never transitioned to MEASURING
- The 2-byte values at offset 4-5 (little-endian) ranged from ~`0x1100` to ~`0x3300`
- The byte before the `0x0d 0x7f` terminator changed slowly over time: `0x8f` -> `0x90` -> `0x92` -> `0x95` -> `0x98`
  - This is likely a **temperature reading** reflecting the ring warming up on the finger
  - Values 143-152 in 0.1C units = 14.3C-15.2C (or some other unit -- the slow upward trend is consistent with body heat transfer)
- Last byte is always `0x7f` (127)
- Second-to-last is always `0x0c` or `0x0d`

### Secondary Characteristics

All subscribed successfully but none produced any notifications in 5-second windows.

### Session Totals

- 510 EventPackets (mostly from event sync)
- 186 probes executed
- 0 actual sensor events (IBI, temperature, etc.) received during live listening
- Many `0x28` measurement notifications received but sensor stayed in SEARCHING state

### Key Insight: Why HR Stays in SEARCHING

The ring's HR sensor never transitioned from SEARCHING to MEASURING during this session. Possible reasons:

1. **App setup required first** -- after factory reset, the ring may need to be initialized through the Oura app to calibrate
2. **User profile missing** -- the ring may need weight/height/age set before sensors fully activate
3. **Warm-up period** -- sessions were ~2 min max; the ring may require longer time on finger to lock in
4. **Activation command sequence** -- the Oura app likely sends a specific sequence of commands that puts the ring into full measurement mode that we have not yet identified

---

## User Info & Sensor Activation (~16:25)

### User Info Set Successfully
Set via `SET_USER_INFO` (tag `0x20`) -- all returned SUCCESS (0x00):
- Gender: male (0x01)
- Height: <redacted>
- Weight: <redacted>
- DOB: <redacted> (unix timestamp)
- Units: imperial (0x01)

### REQUESTED Mode Activates Sensors!
**Key discovery:** Using `SET_FEATURE_MODE` with mode=REQUESTED (0x02) instead of AUTO (0x01) keeps sensors active.
- After enabling with REQUESTED mode, **EX_HR and SPO2 were both ON/MEASURING**
- **DAY_HR reached MEASURING state** (~15s after enable) with undocumented status code 0x11
- Measurement session lasted ~35 seconds before auto-stopping (OFF/IDLE at ~62s)
- This matches the Oura app's ~60 second live HR session behavior

### Event Sync After Measurement -- Real Sensor Data!
Synced **2,550 events** across 10 pages with 20,458 bytes still remaining. Event breakdown:

| Event Type | Count | Notes |
|-----------|-------|-------|
| DEBUG_EVENT | 717 | Internal ring state |
| DEBUG_DATA | 610 | Binary debug data |
| SPO2_DC_EVENT | 270 | SpO2 DC signal |
| UNKNOWN_0x80 | 190 | Undocumented |
| SPO2_IBI_AND_AMPLITUDE | 152 | SpO2 IBI + signal |
| REAL_STEP_EVENT_1 | 85 | Step counting |
| REAL_STEP_EVENT_2 | 85 | Step counting |
| MOTION_EVENT | 82 | Accelerometer |
| **IBI_AND_AMPLITUDE** | **78** | **Heart rate IBI data** |
| EHR_TRACE_EVENT | 75 | EHR trace |
| **TEMP_EVENT** | **44** | **Temperature** |
| BLE_CONNECTION | 27 | Connection events |
| **SPO2_EVENT** | **27** | **SpO2 readings** |
| FEATURE_SESSION | 22 | Session markers |
| STATE_CHANGE | 18 | State transitions |
| SLEEP_ACM_PERIOD | 12 | Sleep accelerometer |
| WEAR_EVENT | 1 | Ring wear detection |

### Temperature Data (Decoded!)
`TEMP_EVENT` payload = 6 bytes = 3x LE16 values, each in hundredths of °C:

| Time | Ch1 (finger) | Ch2 (core est) | Ch3 (distal) |
|------|-------------|----------------|-------------|
| Early | 31.54°C | 33.00°C | 26.40°C |
| +10min | 33.69°C | 36.00°C | 28.27°C |
| +20min | 33.97°C | 37.00°C | 28.75°C |
| +30min | 34.36°C | 37.00°C | 29.08°C |
| Later | 31.80°C | 36.00°C | 28.10°C |
| Late | 32.14°C | 33.85°C | 26.77°C |

Ch2 approaches 37°C (core body temp) - confirms it's a core temperature estimate.

### IBI / Heart Rate Data (Partially Decoded)
`IBI_AND_AMPLITUDE_EVENT` payload = 14 bytes. First ~5 bytes appear to be **direct HR values in BPM**:
- Sample 1: [62, 73, 71, 74, 70] → avg ~70 bpm
- Sample 2: [102, 104, 114, 111, 83] → avg ~103 bpm
- Sample 3: [95, 97, 86, 82, 71] → avg ~86 bpm

Remaining bytes contain amplitude/quality data. Full field layout still needs reverse engineering.

---

## Full Event Dump & Data Logging Model (~16:44)

### Dump Summary

Synced **all 4,968 events** across 20 pages (0 bytes remaining). Data spans ~12 hours from factory reset (00:34 UTC) through final session (~12:54 UTC).

### What Gets Logged Automatically (Always-On)

These log continuously without any explicit feature activation:

| Data Type | Event Tag | Count | Frequency | Payload | Notes |
|-----------|-----------|-------|-----------|---------|-------|
| Temperature | `TEMP_EVENT` (0x46) | 63 | ~10 min | 6 bytes: 3x LE16 (hundredths °C) | 3 channels: finger, core est, distal |
| Motion | `MOTION_EVENT` (0x47) | 118 | ~5 min | 4-6 bytes | Accelerometer summary |
| Steps (type 1) | `REAL_STEP_EVENT_FEATURE_1` (0x7E) | 121 | ~5 min | 14 bytes | Step counter |
| Steps (type 2) | `REAL_STEP_EVENT_FEATURE_2` (0x7F) | 121 | ~5 min | 14 bytes | Step counter |
| Wear detection | `WEAR_EVENT` (0x53) | 1 | On change | 6 bytes | Ring on/off finger |
| State changes | `STATE_CHANGE` (0x45) | 18 | On event | 6-13 bytes | ASCII: "chg. stopped", "hr enable", "fea off", etc. |
| BLE connections | `BLE_CONNECTION` (0x5B) | 40 | On connect | 10-13 bytes | Every BLE connection logged |
| Activity info | `ACTIVITY_INFORMATION` (0x50) | 5 | ~hourly | 5-14 bytes | Activity summary |
| Motion period | `MOTION_PERIOD` (0x6B) | 3 | ~6 hours | 2-14 bytes | Long-term motion summary |
| Temp period | `TEMP_PERIOD` (0x69) | 2 | ~5 hours | 2 bytes | Long-term temp summary |
| Ring boot | `RING_START` (0x41) | 2 | On boot | 14 bytes | Firmware version, boot info |
| Time sync | `TIME_SYNC` (0x42) | 3 | On sync | 9 bytes | Unix timestamp + timezone |
| Debug events | `DEBUG_EVENT` (0x43) | 826 | Continuous | 3-14 bytes | ASCII key-value internal state |
| Debug data | `DEBUG_DATA` (0x61) | 745 | Continuous | 1-14 bytes | Binary debug payloads |

### What Gets Logged Only When Features Are Active

These only appear after enabling a feature with `SET_FEATURE_MODE` (REQUESTED mode):

| Data Type | Event Tag | Count | Trigger | Payload | Notes |
|-----------|-----------|-------|---------|---------|-------|
| Heart rate IBI | `IBI_AND_AMPLITUDE_EVENT` (0x60) | 112 | DAY_HR REQUESTED + MEASURING | 14 bytes | HR + signal amplitude |
| SpO2 IBI | `SPO2_IBI_AND_AMPLITUDE_EVENT` (0x6E) | 487 | SPO2 active | 13 bytes | SpO2 IBI + amplitude |
| SpO2 readings | `SPO2_EVENT` (0x6F) | 97 | SPO2 active | 6-14 bytes | SpO2 percentage values |
| SpO2 DC signal | `SPO2_DC_EVENT` (0x77) | 1,413 | SPO2 active | 2-14 bytes | Raw photodetector data |
| EHR trace | `EHR_TRACE_EVENT` (0x73) | 383 | Seems auto with HR | 5-14 bytes | ECG-like trace data |
| EHR accel intensity | `EHR_ACM_INTENSITY_EVENT` (0x74) | 83 | Seems auto with HR | 4-14 bytes | Accel during HR measurement |
| Sleep accel period | `SLEEP_ACM_PERIOD` (0x72) | 17 | Auto (sleep detection) | 12 bytes | Sleep accelerometer data |
| Sleep period info | `SLEEP_PERIOD_INFORMATION_2` (0x6A) | 16 | Auto (sleep detection) | 10 bytes | Sleep period boundaries |
| Sleep temp | `SLEEP_TEMP_EVENT` (0x75) | 3 | Auto (during sleep) | 4-14 bytes | Multi-sample temp during sleep |
| Feature session | `FEATURE_SESSION` (0x6C) | 30 | On feature start/stop | 3-7 bytes | Session markers |
| Scan start/end | `SCAN_START/SCAN_END` (0x82/0x83) | 10 each | On sensor scan | 4-8 bytes | Sensor scan boundaries |
| Unknown 0x80 | -- | 236 | Unknown | 2-14 bytes | Undocumented event type |
| Unknown 0x85 | -- | 3 | On time sync? | 10 bytes | Contains unix timestamp |

### Feature Session Events Decoded

`FEATURE_SESSION` events mark when features start/stop. Payload byte 0 = feature ID, byte 1 = start(01)/stop(03):
- `02 01 05 00` = DAY_HR (0x02) start (0x01), duration/params follow
- `02 03 05 00` = DAY_HR (0x02) stop (0x03)
- `0b 01 00` = STEPS (0x0B) start

### State Change Events Decoded

`STATE_CHANGE` byte 0 = state code, remaining bytes = ASCII description:
- `01` = "chg. stopped" (charger disconnected)
- `02` = "orientation" (ring orientation detected)
- `03` = "24825" / "fea off" (feature deactivated / number may be device timestamp)
- `05` = "hr enable" (heart rate sensor activated)

### SpO2 Event Data

`SPO2_EVENT` 14-byte payloads contain what appear to be SpO2 percentage readings:
- `1e 65 65 65 65 65 65 65 66 66 66 66 66 66` → values 0x65=101, 0x66=102
- These are likely raw values that need scaling, or they represent SpO2 in some encoded form
- The 0x65/0x66 range (~101-102) could be raw R-ratio values or SpO2 * some factor

### How to Control What Gets Logged

1. **Temperature, motion, steps** -- always logging, cannot be disabled (base firmware behavior)
2. **Heart rate (IBI)** -- enable with `SET_FEATURE_MODE(DAY_HR, REQUESTED)`, logs only while sensor is in MEASURING state
3. **SpO2** -- enable with `SET_FEATURE_MODE(SPO2, REQUESTED)`, generates large amount of data (1,413 DC events + 487 IBI + 97 readings in 12 hours)
4. **Sleep detection** -- appears automatic when ring detects sleep-like stillness, no explicit enable needed
5. **Feature sessions auto-stop** -- the ring automatically stops measurement sessions after ~60 seconds (matches Oura app behavior); to get continuous logging, would need to periodically re-request

### Data Retention

After factory reset, the ring accumulated 4,968 events in ~12 hours. The ring has limited storage -- at this rate (~414 events/hour with SpO2 active), it would fill up in perhaps 1-3 days. The Oura app syncs events regularly to keep the ring's storage from overflowing.

---

## Raw Data Files

- `discovery_20260316_153722.json` -- initial charger session
- `exhaustive_20260316_162016.json` -- exhaustive probe session
- `exhaustive_20260316_162016.log` -- full log
- `event_dump_20260316_164440.json` -- complete event dump (4,968 events, all decoded)
