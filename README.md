# TetraLED

<p align="center">
  <img src="docs/neon-tetra.webp" alt="School of Neon Tetra fish" width="360" />
</p>

**Synchronized xLights DDP LED show system** — inspired by **Neon Tetra** fish, which swim together in tight, synchronized schools and shimmer with reflected light.

TetraLED eliminates Wi-Fi playback choppiness across **1–20+ ESP32 controllers** without requiring SD cards on every board:

- **TetraManager** (Raspberry Pi · Python + FastAPI Web UI): Reads xLights `.fseq` v1/v2 sequences directly, syncs audio-only and fullscreen HDMI music videos via `mpv`, runs a dedicated-thread 4-timestamp clock sync server, streams lookahead timestamped DDP packets, and provides a real-time Web UI with Effect Studio, Sequencer, and a default **Warm White + Light Shimmer** ambient effect.
- **TetraNode** (ESP32 · Native Hardware RMT C++ Firmware): Disables Wi-Fi power saving, locks its microsecond hardware timer (`esp_timer`) to TetraManager with linear crystal-skew (`ppm`) compensation, buffers timestamped DDP frames in SRAM, drives up to **8 LED strips in parallel hardware RMT** (default **GPIO 16 / DATA1**) across **WS281x, FW1906/WS2811 RGBCCT, WS2805 RGBCCT, SK6812/WS2814 RGBW, TM1814 RGBW, WS2811 400kHz, and WS2812 WWA**, and supports wireless **HTTP OTA** + **ArduinoOTA**.

---

## Architecture Highlights

1. **4-Timestamp Clock Sync (UDP `4049`)** — Each TetraNode sends a 3-ping min-RTT burst to TetraManager, estimates both clock offset and crystal frequency skew (`ppm`), fast-locks on boot (~18 s), and then syncs only once every **60 seconds** (~0.33 packets/sec across 20 nodes) while holding **~1–2 ms** accuracy.
2. **Timestamped DDP Lookahead Streaming (UDP `4048`)** — TetraManager reads `.fseq` frames **250 ms ahead**, stamps them with standard DDP v1 Timecode headers (`flags 0x50`/`0x51`), and paces UDP packets smoothly across controllers.
3. **Dual-Core ESP32 Jitter Buffer + Parallel RMT** — Core 0 handles Wi-Fi (`WIFI_PS_NONE`), UDP DDP reception, and clock sync; Core 1 latches buffered frames on exact schedule across multiple GPIO strings simultaneously.
4. **Audio & HDMI Music Video Sync** — Unified `mpv` JSON IPC controller supporting MP3/WAV/OGG/FLAC audio and fullscreen HDMI MP4/MKV/MOV videos (auto-using DRM/KMS on headless Raspberry Pi OS Lite), PLL-locked to the master LED clock with an adjustable A/V offset slider.
5. **Wireless Fleet OTA** — Flash each ESP32 once over USB; all future firmware updates push over Wi-Fi from the TetraManager Web UI (**OTA Update All Online**) or CLI (`flash.ps1 -Action ota-fleet`).

See [PROTOCOL.md](PROTOCOL.md) for the wire protocol specification.

---

## 1. Build & Flash TetraNode (ESP32 CLI)

Requires `arduino-cli` with the `esp32:esp32` core (no IDE required).

```powershell
# Detect ESP32 chip on COM4
.\tetranode\flash.ps1 -Action chip -Port COM4

# Compile & flash over USB (classic ESP32; for S3 use -Fqbn esp32:esp32:esp32s3)
.\tetranode\flash.ps1 -Action all -Port COM4

# Open USB serial monitor (115200 baud)
.\tetranode\flash.ps1 -Action monitor -Port COM4

# Optional: save Wi-Fi credentials once (Windows DPAPI-encrypted outside git at ~\.tetraled-wifi.xml)
.\tetranode\flash.ps1 -Action save-wifi

# Provision saved Wi-Fi credentials silently to a connected TetraNode (or pass -Provision to -Action all/flash)
.\tetranode\flash.ps1 -Action provision -Port COM4
```

Configure Wi-Fi once over USB serial (persisted in NVS flash):
```text
wifi "YourWiFiSSID" "YourWiFiPassword"
name TetraNode-Roofline
status
```

Useful serial commands:
- `test` — toggles a standalone warm-white shimmer test on **GPIO 16** (works even without TetraManager)
- `strip <idx> <pin> <count> [GRB|RGB|...] [rgbw:0|1] [rev:0|1]` — configure multiple LED outputs
- `pi <ip|auto>` — defaults to automatic TetraManager discovery over UDP `4050`

### Wireless OTA Updates
Once TetraNode is on Wi-Fi, you never need to unmount it:
```powershell
# Compile & push OTA directly to specific TetraNode IPs
.\tetranode\flash.ps1 -Action ota -Targets 192.168.0.146

# Or compile & update ALL online TetraNodes in one command via TetraManager (use the final HTTPS URL + admin API token if auth is enabled)
.\tetranode\flash.ps1 -Action ota-fleet -PiUrl https://<raspberry-pi-ip>:8443 -ApiToken <admin-api-token>
```
*(Note: HTTP port `8080` redirects with `308` to HTTPS; always pass the final `https://...` URL—e.g. `https://<pi-ip>:8443` or your custom HTTPS domain—so firmware upload succeeds and per-node OTA results are verified.)*
You can also upload `tetranode/build/esp32.ino.bin` directly inside the TetraManager Web UI (**Controllers & LED Strips -> OTA Update All Online**).

---

## 2. Install & Run TetraManager (Raspberry Pi)

Clone this repository onto your Raspberry Pi and run the installer:

```bash
git clone https://github.com/ethanhjennings/TetraLED.git
cd TetraLED/tetramanager
chmod +x install_pi.sh
./install_pi.sh
```

Open the Web UI in your browser:
```text
http://<raspberry-pi-ip>:8080
```

### Web UI Overview
- **Shows & Ambient:** Master brightness, default **Warm White + Light Shimmer** controls, lookahead buffer, A/V sync offset, HDMI output mode, and show playback/looping.
- **Controllers & LED Strips:** Auto-discovered TetraNodes with live RTT, crystal skew (`ppm`), buffer depth, Wi-Fi RSSI, firmware version, multi-strip editor (default **GPIO 16 / DATA1**), `xlights_networks.xml` import, and single/fleet OTA updates.
- **Files & Media:** Upload xLights `.fseq` (v1/v2 uncompressed, `zlib`, or `zstd`) plus audio or HDMI music video files.

---

## License

MIT License — see [LICENSE](LICENSE) for details.

## Attribution

- Neon Tetra image (`docs/neon-tetra.webp`) sourced from [Google Images / original source](https://encrypted-tbn0.gstatic.com/images?q=tbn:ANd9GcRZjW065JyJ7UGbCIWkoX0rrIw3RylkVJprJkPHs9ArkbV7--20VX83dgcFZOsqnmkh_cJHzZU4tcnxTX4DA31_bcCiKrEBB93TiI5Z4A&s=10).
