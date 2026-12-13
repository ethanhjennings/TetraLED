# TetraLED Hardware-in-the-Loop (HIL) Validation Suite

Automated network-level hardware validation for **TetraManager**, your **ESP32 TetraNode** fleet, **Philips Hue Entertainment (DTLS v2)**, and the **HDMI/Audio media backend**.

## What It Tests

- **Clock Synchronization (`test_clock_sync.py`):** Verifies clock sync lock, RTT bounds, crystal skew (ppm) stability, sub-millisecond `playout_error_p99_us` jitter, and simultaneous inter-node `last_frame_ts` alignment.
- **Buffer Capacity & Hardware Health (`test_buffer_capacity.py`):** Checks jitter-buffer headroom vs. `lookahead_ms × fps`, RMT hardware errors (`rmt_errors`), RMT wire transmission duration (`wire_time_us` vs. `rmt_duration_us`), heap low-water mark (`min_free_heap`), Wi-Fi reconnects, and unexpected reboots (`reset_reason`).
- **Frame Delivery & FPS Sweep (`test_frame_delivery.py`):** Separates true network loss (`dropped_late`, `dropped_full`, `frames_incomplete`) from expected wire-speed superseding (`frames_superseded` when streaming above a long strip's 800 kHz physical refresh limit). Always snapshots and restores your original TetraManager settings in a `finally` block.
- **Philips Hue & HDMI Media (`test_hue_and_media.py`):** Confirms active Hue DTLS streaming cadence with zero disconnects and checks that TetraManager's `libvlc`/`mpv` HDMI media backend is ready.

## Usage

From the repository root (or on the Raspberry Pi):

```bash
# Safe read-only baseline check (does not modify any settings):
python -m hardware_tests.runner --pi http://192.168.0.53:8080 --duration 10

# Controlled multi-FPS sweep (auto-restores original settings afterward):
python -m hardware_tests.runner --pi http://192.168.0.53:8080 --sweep 40,60,100,140,200 --duration 10
```

Reports (Markdown + JSON) are saved under `hardware_tests/reports/`.
