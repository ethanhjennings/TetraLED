# TetraLED Wire Protocol Specification

This document defines the network protocols between **TetraManager** (Raspberry Pi Show Player) and **TetraNode** (ESP32 LED Controllers).

---

## 1. UDP & TCP Ports

| Port | Proto | Direction | Purpose |
|---|---|---|---|
| `4048` | UDP | TetraManager -> TetraNode | Standard DDP (`10`-byte header) & Timestamped DDP (`14`-byte header, flag `0x10`) |
| `4049` | UDP | TetraNode <-> TetraManager | 4-timestamp SNTP-style clock synchronization (`SYNC` / `SYNR`) |
| `4050` | UDP | Bidirectional | TetraManager discovery beacon (`pi_hello` JSON) & TetraNode telemetry heartbeat (`node_hello` JSON) |
| `80` | TCP | TetraManager -> TetraNode | TetraNode HTTP JSON config, control & streaming OTA API (`/api/status`, `/api/config`, `/api/identify`, `/api/resync`, `/api/reboot`, `/api/ota`) |
| `8080` | TCP | User -> TetraManager | TetraManager Web UI & REST API |

---

## 2. Timestamped DDP (UDP Port `4048`)

Follows the 3waylabs DDP v1 specification, using the official **Timecode flag (`0x10`)** for lookahead scheduled playback.

### Header Layout (Big-Endian)

| Byte Offset | Size | Field | Description |
|---|---|---|---|
| `0` | 1 | `flags1` | `0x40` (ver 1) \| `0x10` (`TIMECODE`, optional) \| `0x01` (`PUSH`, set on final packet of frame) |
| `1` | 1 | `seq` | Sequence number (`1..15`, wrapping; `0` = ignore) |
| `2` | 1 | `data_type` | `0x01` (RGB 8-bit raw channel bytes) |
| `3` | 1 | `dest_id` | `0x01` (default display output) |
| `4..7` | 4 | `offset` | Byte offset into this controller's channel buffer (`uint32` BE) |
| `8..9` | 2 | `length` | Payload length in bytes (`uint16` BE, max `1440` per packet) |
| `10..13` | 4 | `timecode` | **Present only when `flags1 & 0x10`**. Target display time in milliseconds on TetraManager's master clock (`uint32` BE, `master_us / 1000`). |
| `10` or `14` | `length` | `payload` | Raw channel bytes (`R, G, B` or `R, G, B, W` according to strip config) |

### Multi-Packet Frame Assembly & Jitter Buffering
- When `TIMECODE` (`0x10`) is **not** set, TetraNode writes payload bytes to its immediate buffer and displays on `PUSH` (backwards-compatible with vanilla xLights live output).
- When `TIMECODE` (`0x10`) **is** set:
  - All packets belonging to the same frame carry the identical `timecode` value.
  - TetraNode assembles packets into a staging buffer keyed by `timecode`.
  - When `PUSH` (`0x01`) is received, the completed frame is committed into the timestamp-ordered playout ring buffer.
  - Core 1 outputs the next due frame via hardware RMT when `synced_pi_ms >= frame.timecode` (using wrap-safe signed `(int32_t)` comparison).
  - Frames older than `> 120 ms` past their target timestamp are dropped to prevent falling behind.

---

## 3. 4-Timestamp Clock Sync (UDP Port `4049`)

All fields are **little-endian**.

### `SyncRequest` (24 bytes, TetraNode -> TetraManager)

| Offset | Type | Field | Description |
|---|---|---|---|
| `0` | `uint32` | `magic` | `0x53594E43` (`"SYNC"`) |
| `4` | `uint8` | `version` | `1` |
| `5` | `uint8` | `flags` | `0` |
| `6` | `uint16` | `seq` | Request sequence counter |
| `8` | `int64` | `t1_us` | TetraNode `esp_timer_get_time()` at send |
| `16` | `uint64` | `node_id` | ESP32 48-bit MAC address in low bytes |

### `SyncResponse` (40 bytes, TetraManager -> TetraNode)

| Offset | Type | Field | Description |
|---|---|---|---|
| `0` | `uint32` | `magic` | `0x53594E52` (`"SYNR"`) |
| `4` | `uint8` | `version` | `1` |
| `5` | `uint8` | `flags` | `0` |
| `6` | `uint16` | `seq` | Echoed `seq` |
| `8` | `int64` | `t1_us` | Echoed `t1_us` |
| `16` | `int64` | `t2_us` | TetraManager `monotonic_us` immediately on receive |
| `24` | `int64` | `t3_us` | TetraManager `monotonic_us` immediately before send |
| `32` | `uint64` | `epoch_id` | Random 64-bit session ID created on TetraManager startup |

### Clock Math & Adaptive Cadence
On receipt at TetraNode local time `t4_us`:
- `rtt_us = (t4_us - t1_us) - (t3_us - t2_us)`
- `offset_us = ((t2_us - t1_us) + (t3_us - t4_us)) / 2`
- Each sync cycle sends a mini-burst of **3 pings (150 ms apart)** and keeps the **lowest-RTT sample** to reject asymmetric Wi-Fi queuing delays.
- **Boot phase (first ~18 s)**: sync cycle every **3 s** to lock initial offset and estimate linear crystal skew (`ppm`, clamped to `±150 ppm`).
- **Steady state**: sync cycle every **60 s** (configurable up to 600 s). With skew compensation, residual thermal drift stays within `~1–2 ms` across minutes.
- If `epoch_id` changes (TetraManager restarted), TetraNode immediately resets its clock model and re-enters fast-lock mode.

---

## 4. Discovery & Telemetry (UDP Port `4050`)

UTF-8 JSON datagrams:

### TetraManager Beacon (`pi_hello`, broadcast every 4 s)
```json
{
  "type": "pi_hello",
  "sync_port": 4049,
  "http_port": 8080,
  "epoch_id": "1234567890"
}
```

### TetraNode Heartbeat (`node_hello`, unicast to TetraManager or broadcast every 3 s)
```json
{
  "type": "node_hello",
  "id": "20500dee4530",
  "name": "TetraNode-4530",
  "ip": "192.168.0.146",
  "fw": "1.1.0",
  "rssi": -26,
  "total_leds": 300,
  "total_channels": 900,
  "synced": true,
  "rtt_us": 2681,
  "offset_us": -85643070028,
  "skew_ppm": -1.49,
  "buf_depth": 10,
  "buf_cap": 24,
  "rx_frames": 1240,
  "tx_frames": 1230,
  "dropped_late": 0,
  "dropped_full": 0
}
```
