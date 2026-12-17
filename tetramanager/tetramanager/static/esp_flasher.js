/**
 * TetraLED Browser ESP32 Serial Flasher
 *
 * Uses the locally vendored Espressif esptool-js ESM bundle
 * (/static/vendor/esptool-js/bundle.js) to flash built-in TetraNode firmware
 * or arbitrary local .bin files onto generic ESP32 boards over Web Serial
 * (with optional WebUSB fallback for WCH CH340/CH341 when no OS driver is loaded).
 */
(function (globalScope) {
  "use strict";

  const ESPTOOL_BUNDLE_URL = "/static/vendor/esptool-js/bundle.js";
  const MAX_LOCAL_BIN_BYTES = 16 * 1024 * 1024;
  const MAX_FLASH_OFFSET = 0x08000000;
  const MAX_LOG_CHARS = 48000;

  // ---- Pure-JS RFC 1321 MD5 (for hardware SPI_FLASH_MD5 verification) ----
  const MD5_S = new Uint8Array([
    7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22,
    5,  9, 14, 20, 5,  9, 14, 20, 5,  9, 14, 20, 5,  9, 14, 20,
    4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23,
    6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21,
  ]);
  const MD5_K = new Uint32Array(64);
  for (let i = 0; i < 64; i++) {
    MD5_K[i] = Math.floor(Math.abs(Math.sin(i + 1)) * 0x100000000) >>> 0;
  }

  function md5Bytes(input) {
    const bytes = input instanceof Uint8Array ? input : new Uint8Array(input);
    const origLen = bytes.length;
    const withOne = origLen + 1;
    const padLen = ((56 - (withOne % 64)) + 64) % 64;
    const totalLen = withOne + padLen + 8;
    const buf = new Uint8Array(totalLen);
    buf.set(bytes, 0);
    buf[origLen] = 0x80;
    const dv = new DataView(buf.buffer);
    const bitLenLo = (origLen * 8) >>> 0;
    const bitLenHi = Math.floor((origLen * 8) / 0x100000000) >>> 0;
    dv.setUint32(totalLen - 8, bitLenLo, true);
    dv.setUint32(totalLen - 4, bitLenHi, true);

    let a0 = 0x67452301 | 0;
    let b0 = 0xefcdab89 | 0;
    let c0 = 0x98badcfe | 0;
    let d0 = 0x10325476 | 0;
    const M = new Int32Array(16);

    for (let off = 0; off < totalLen; off += 64) {
      for (let j = 0; j < 16; j++) {
        M[j] = dv.getInt32(off + j * 4, true);
      }
      let A = a0;
      let B = b0;
      let C = c0;
      let D = d0;
      for (let i = 0; i < 64; i++) {
        let F;
        let g;
        if (i < 16) {
          F = (B & C) | (~B & D);
          g = i;
        } else if (i < 32) {
          F = (D & B) | (~D & C);
          g = (5 * i + 1) & 15;
        } else if (i < 48) {
          F = B ^ C ^ D;
          g = (3 * i + 5) & 15;
        } else {
          F = C ^ (B | ~D);
          g = (7 * i) & 15;
        }
        const sum = (A + F + (MD5_K[i] | 0) + M[g]) | 0;
        const s = MD5_S[i];
        const rot = (sum << s) | (sum >>> (32 - s));
        A = D;
        D = C;
        C = B;
        B = (B + rot) | 0;
      }
      a0 = (a0 + A) | 0;
      b0 = (b0 + B) | 0;
      c0 = (c0 + C) | 0;
      d0 = (d0 + D) | 0;
    }

    const out = new Uint8Array(16);
    const odv = new DataView(out.buffer);
    odv.setInt32(0, a0, true);
    odv.setInt32(4, b0, true);
    odv.setInt32(8, c0, true);
    odv.setInt32(12, d0, true);
    let hex = "";
    for (let i = 0; i < 16; i++) {
      hex += out[i].toString(16).padStart(2, "0");
    }
    return hex;
  }

  async function sha256Hex(bytes) {
    if (typeof crypto === "undefined" || !crypto.subtle) return null;
    const digest = await crypto.subtle.digest("SHA-256", bytes);
    const view = new Uint8Array(digest);
    let hex = "";
    for (let i = 0; i < view.length; i++) {
      hex += view[i].toString(16).padStart(2, "0");
    }
    return hex;
  }

  function parseFlashOffset(raw) {
    const s = String(raw ?? "").trim().toLowerCase();
    if (!s) return { ok: false, error: "Flash offset is required." };
    let val;
    if (/^0x[0-9a-f]+$/.test(s)) {
      val = Number.parseInt(s, 16);
    } else if (/^\d+$/.test(s)) {
      val = Number.parseInt(s, 10);
    } else {
      return { ok: false, error: `Invalid offset "${raw}". Use hex like 0x0 or 0x10000.` };
    }
    if (!Number.isSafeInteger(val) || val < 0 || val > MAX_FLASH_OFFSET) {
      return { ok: false, error: `Offset out of range (0x0 – 0x${MAX_FLASH_OFFSET.toString(16)}).` };
    }
    if ((val & 0xfff) !== 0) {
      return { ok: false, error: `Offset 0x${val.toString(16)} must be 4 KB aligned (multiple of 0x1000).` };
    }
    return { ok: true, value: val, hex: "0x" + val.toString(16) };
  }

  function inspectLocalBin(filename, bytes) {
    const name = String(filename || "").toLowerCase();
    const len = bytes ? bytes.length : 0;
    const hasClassicMerged =
      len > 0x10000 && bytes[0x1000] === 0xe9 && bytes[0x8000] === 0xaa && bytes[0x8001] === 0x50;
    const hasModernMerged =
      len > 0x10000 && bytes[0x0] === 0xe9 && bytes[0x8000] === 0xaa && bytes[0x8001] === 0x50;

    if (hasClassicMerged || hasModernMerged) {
      const fam = hasClassicMerged ? "ESP32" : "ESP32-S3/C3/C6";
      return {
        offset: "0x0",
        kind: "merged",
        eraseDefault: true,
        hint: `Detected full merged ${fam} image (bootloader + partition table). Flash at 0x0.`,
      };
    }
    if (name.includes("merged") || name.includes("factory")) {
      return {
        offset: "0x0",
        kind: "merged",
        eraseDefault: true,
        hint: "Filename looks like a full merged/factory image. Flashing at 0x0.",
      };
    }
    if (len >= 32 && bytes[0] === 0xaa && bytes[1] === 0x50) {
      return {
        offset: "0x8000",
        kind: "partitions",
        eraseDefault: false,
        hint: "Detected ESP32 partition table binary. Flash at 0x8000.",
      };
    }
    if (name.includes("boot_app0")) {
      return {
        offset: "0xe000",
        kind: "boot_app0",
        eraseDefault: false,
        hint: "Detected OTA boot data (boot_app0). Flash at 0xe000.",
      };
    }
    if (len >= 16 && bytes[0] === 0xe9 && name.includes("bootloader")) {
      return {
        offset: "0x1000",
        kind: "bootloader",
        eraseDefault: false,
        hint: "Detected bootloader image. Classic ESP32 uses 0x1000 (ESP32-S3/C3/C6 use 0x0).",
      };
    }
    if (len >= 16 && bytes[0] === 0xe9) {
      return {
        offset: "0x10000",
        kind: "app",
        eraseDefault: false,
        hint: "Detected app-only / OTA firmware (.bin). Good for updating an existing ESP32 at 0x10000; blank or WLED boards need a full merged factory image at 0x0.",
      };
    }
    return {
      offset: "0x0",
      kind: "unknown",
      eraseDefault: false,
      hint: "Unrecognized binary header — double-check the flash offset before flashing.",
    };
  }

  function escHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtBytes(n) {
    const v = Number(n) || 0;
    if (v < 1024) return `${v} B`;
    if (v < 1048576) return `${(v / 1024).toFixed(1)} KB`;
    return `${(v / 1048576).toFixed(2)} MB`;
  }

  // ---- Runtime UI Controller ----
  let _esptoolMod = null;
  let _initialized = false;
  let _busy = false;
  let _serverInfo = null;
  let _localFile = null;
  let _localBytes = null;
  let _localInspect = null;
  let _userTouchedErase = false;
  let _lastFlashed = null; // { port, useWebUsb, isTetraNode }
  let _logBuf = "";
  let _hooks = {
    releaseWebSerialPort: async () => null,
    connectAndProvision: async () => {},
    toast: (msg, dur) => { if (typeof globalScope.toast === "function") globalScope.toast(msg, dur); },
    setButtonBusy: (btn, busy, lbl) => { globalScope.TetraUI?.setButtonBusy?.(btn, busy, lbl); },
    withButtonSpinner: (btn, lbl, fn) =>
      globalScope.TetraUI?.withButtonSpinner
        ? globalScope.TetraUI.withButtonSpinner(btn, lbl, fn)
        : fn(() => {}),
    waitForNodeOnlineByMac: null,
    isKnownNodeMac: () => false,
  };

  function $(id) {
    return typeof document !== "undefined" ? document.getElementById(id) : null;
  }

  async function loadEsptool() {
    if (!_esptoolMod) {
      _esptoolMod = await import(ESPTOOL_BUNDLE_URL);
    }
    return _esptoolMod;
  }

  function getSelectedSource() {
    const checked = document.querySelector('input[name="usbFlashSource"]:checked');
    return checked ? checked.value : "builtin";
  }

  function setSelectedSource(val) {
    const el = document.querySelector(`input[name="usbFlashSource"][value="${val}"]`);
    if (el) el.checked = true;
    const localWrap = $("usbFlashLocalWrap");
    if (localWrap) localWrap.classList.toggle("hidden", val !== "local");
    updateEraseDefaultAndHint();
    updateActionButtons();
  }

  function getActiveOffset() {
    const preset = $("usbFlashOffsetPreset")?.value || "0x0";
    if (preset === "custom") {
      return parseFlashOffset($("usbFlashOffsetCustom")?.value || "");
    }
    return parseFlashOffset(preset);
  }

  function updateEraseDefaultAndHint() {
    const eraseEl = $("usbFlashErase");
    const hintEl = $("usbFlashEraseHint");
    if (!eraseEl || !hintEl) return;
    const src = getSelectedSource();

    if (src === "builtin") {
      const factory = !!(_serverInfo && _serverInfo.has_factory_image);
      const preservesNvs = !!(_serverInfo && _serverInfo.preserves_nvs);
      if (!_userTouchedErase) {
        eraseEl.checked = factory;
      }
      if (!factory) {
        hintEl.textContent = "Leave unchecked to keep Wi-Fi & security key when updating an existing TetraNode.";
      } else if (preservesNvs) {
        hintEl.textContent = eraseEl.checked
          ? "Recommended for blank or WLED ESP32s — wipes all old firmware, Wi-Fi, and settings first."
          : "Unchecked: updates bootloader, partitions, and app while keeping saved Wi-Fi, node name, and security key (NVS).";
      } else {
        hintEl.textContent = "Single merged image overwrites NVS (0x9000–0xE000); re-provision Wi-Fi and security key after flashing.";
      }
    } else {
      const off = getActiveOffset();
      const isZero = off.ok && off.value === 0;
      if (!_userTouchedErase) {
        eraseEl.checked = _localInspect ? _localInspect.eraseDefault : isZero;
      }
      hintEl.textContent = eraseEl.checked
        ? "Erases the entire flash chip before writing your .bin file."
        : "Writes only the selected offset range without erasing the rest of flash.";
    }
  }

  function updateActionButtons() {
    const hasSerial = typeof navigator !== "undefined" && "serial" in navigator;
    const hasUsb = typeof navigator !== "undefined" && "usb" in navigator;
    const src = getSelectedSource();
    const canFlash =
      !_busy &&
      (src === "builtin"
        ? !!(_serverInfo && _serverInfo.available)
        : !!(_localFile && _localBytes && getActiveOffset().ok));

    const btnSerial = $("btnUsbFlashStart");
    const btnWebUsb = $("btnUsbFlashWebUsb");
    const btnDetect = $("btnUsbFlashDetect");
    const btnErase = $("btnUsbFlashEraseOnly");
    const btnDetectUsb = $("btnUsbFlashDetectWebUsb");

    if (btnSerial) btnSerial.disabled = !hasSerial || !canFlash;
    if (btnWebUsb) {
      btnWebUsb.classList.toggle("hidden", !hasUsb);
      btnWebUsb.disabled = !hasUsb || !canFlash;
    }
    if (btnDetect) btnDetect.disabled = !hasSerial || _busy;
    if (btnDetectUsb) {
      btnDetectUsb.classList.toggle("hidden", !hasUsb);
      btnDetectUsb.disabled = !hasUsb || _busy;
    }
    if (btnErase) btnErase.disabled = (!hasSerial && !hasUsb) || _busy;
  }

  function setBusy(flag) {
    _busy = !!flag;
    document.querySelectorAll("#usbPaneFlash input, #usbPaneFlash select").forEach((el) => {
      el.disabled = _busy;
    });
    const refreshBtn = $("btnUsbFlashRefreshFw");
    if (refreshBtn) refreshBtn.disabled = _busy;
    const provBtn = $("btnUsbFlashToProvision");
    if (provBtn) provBtn.disabled = _busy;
    updateActionButtons();
  }

  function resetLog() {
    _logBuf = "";
    const wrap = $("usbFlashLogWrap");
    const el = $("usbFlashLog");
    if (el) el.textContent = "";
    if (wrap) wrap.classList.add("hidden");
  }

  function appendLog(chunk) {
    const text = String(chunk ?? "");
    if (!text) return;
    const wrap = $("usbFlashLogWrap");
    const el = $("usbFlashLog");
    if (!el) return;
    if (text.includes("\r") && !text.includes("\r\n")) {
      const segs = text.split("\r");
      for (let i = 0; i < segs.length; i++) {
        if (i > 0) {
          const lastNl = _logBuf.lastIndexOf("\n");
          _logBuf = lastNl >= 0 ? _logBuf.slice(0, lastNl + 1) : "";
        }
        _logBuf += segs[i];
      }
    } else {
      _logBuf += text.replace(/\r\n/g, "\n");
    }
    if (_logBuf.length > MAX_LOG_CHARS) {
      _logBuf = "…(truncated)…\n" + _logBuf.slice(-Math.floor(MAX_LOG_CHARS * 0.8));
    }
    el.textContent = _logBuf;
    el.scrollTop = el.scrollHeight;
    if (wrap) wrap.classList.remove("hidden");
  }

  function makeTerminal() {
    return {
      clean() {
        _logBuf = "";
        const el = $("usbFlashLog");
        if (el) el.textContent = "";
      },
      writeLine(data) {
        appendLog(String(data ?? "") + "\n");
      },
      write(data) {
        appendLog(String(data ?? ""));
      },
    };
  }

  function setProgress(visible, { stage = "", pct = 0, detail = "", indeterminate = false } = {}) {
    const wrap = $("usbFlashProgressWrap");
    if (!wrap) return;
    wrap.classList.toggle("hidden", !visible);
    if (!visible) return;
    const stageEl = $("usbFlashStage");
    const pctEl = $("usbFlashPct");
    const detailEl = $("usbFlashDetail");
    const fillEl = $("usbFlashFill");
    if (stageEl) stageEl.textContent = stage;
    if (pctEl) pctEl.textContent = indeterminate ? "…" : `${Math.max(0, Math.min(100, Math.round(pct)))}%`;
    if (detailEl) detailEl.textContent = detail;
    if (fillEl) {
      fillEl.classList.toggle("is-indeterminate", !!indeterminate);
      fillEl.style.width = indeterminate ? "40%" : `${Math.max(0, Math.min(100, pct))}%`;
    }
  }

  function clearResult() {
    const el = $("usbFlashResult");
    if (el) {
      el.classList.add("hidden");
      el.classList.remove("flash-result-ok", "flash-result-err");
      el.innerHTML = "";
    }
  }

  function showResult(ok, title, bodyHtml, { showProvisionBtn = false } = {}) {
    const el = $("usbFlashResult");
    if (!el) return;
    el.classList.remove("hidden", "flash-result-ok", "flash-result-err");
    el.classList.add(ok ? "flash-result-ok" : "flash-result-err");
    el.innerHTML = `
      <div class="flash-result-title">${escHtml(title)}</div>
      <div class="flash-result-body">${bodyHtml}</div>
      ${
        showProvisionBtn
          ? `<div class="btn-row" style="margin-top:8px;">
               <button type="button" id="btnUsbFlashToProvision" class="btn btn-primary btn-sm">Connect &amp; Provision Wi-Fi / Security &rarr;</button>
             </div>`
          : ""
      }
    `;
    if (showProvisionBtn) {
      $("btnUsbFlashToProvision")?.addEventListener("click", async () => {
        if (!_lastFlashed || !_lastFlashed.port) return;
        const target = _lastFlashed;
        await _hooks.connectAndProvision(target.port, { isWebUsb: target.useWebUsb, bootDelayMs: 1800 });
      });
    }
  }

  function renderBanner() {
    const banner = $("usbFlashBanner");
    if (!banner) return;
    const hasSerial = typeof navigator !== "undefined" && "serial" in navigator;
    const hasUsb = typeof navigator !== "undefined" && "usb" in navigator;
    if (hasSerial) {
      banner.innerHTML =
        `<strong>Direct Browser Flasher (esptool-js):</strong> Flash any blank, generic, or WLED-loaded ESP32 right from Chrome/Edge — no drivers or CLI needed on the server.` +
        (hasUsb
          ? ` On macOS without a CH340 driver, you can also try <strong>Flash via WebUSB (CH340)</strong>.`
          : "");
    } else if (hasUsb) {
      banner.innerHTML =
        `<strong>Web Serial unavailable in this browser/context.</strong> Use Chrome/Edge over <code>https://${escHtml(location.hostname)}</code> (or <code>localhost</code>) for all boards, or try <strong>Flash via WebUSB (CH340)</strong> below.`;
    } else {
      const httpsHint = location.protocol === "https:" ? "" : ` — open <code>https://${escHtml(location.hostname)}</code> instead of <code>${escHtml(location.origin)}</code>`;
      banner.innerHTML =
        `<strong>Browser flashing requires Chrome, Edge, or Brave over HTTPS or localhost</strong>${httpsHint}.`;
    }
  }

  function renderServerFirmwareCard() {
    const box = $("usbFlashBuiltinMeta");
    if (!box) return;
    if (!_serverInfo) {
      box.innerHTML = `<span class="muted">Checking server firmware&hellip;</span>`;
      return;
    }
    if (!_serverInfo.available) {
      box.innerHTML =
        `<span class="badge badge-sec-warn">Not Found</span> ` +
        `<span class="muted">No compiled ESP32 firmware found in <code>tetranode/build/</code>. Pick a <strong>Local .bin File</strong> instead.</span>`;
      return;
    }
    const ver = escHtml(_serverInfo.version || "unknown");
    const size = fmtBytes(_serverInfo.total_bytes || 0);
    const params = `${escHtml(_serverInfo.flash_mode || "dio").toUpperCase()} · ${escHtml(_serverInfo.flash_freq || "80m")} · ${escHtml(_serverInfo.flash_size || "4MB")}`;
    const updated = _serverInfo.updated_at
      ? new Date(_serverInfo.updated_at * 1000).toLocaleString()
      : "";
    const partsList = (_serverInfo.parts || [])
      .map((p) => `<code>${escHtml(p.address_hex)}</code> ${escHtml(p.label)} (${fmtBytes(p.size)})`)
      .join(" · ");

    if (_serverInfo.has_factory_image) {
      const nvsTag = _serverInfo.preserves_nvs ? "4-part · NVS-safe" : "Merged 0x0";
      box.innerHTML = `
        <div class="flash-fw-row">
          <span class="badge badge-ok">v${ver}</span>
          <span class="badge">Full Factory Image</span>
          <span class="muted">${size} · ${params} · ${nvsTag}${updated ? ` · ${escHtml(updated)}` : ""}</span>
        </div>
        <div class="muted flash-fw-parts">${partsList}</div>
      `;
    } else {
      const missing = (_serverInfo.missing || []).join(", ");
      box.innerHTML = `
        <div class="flash-fw-row">
          <span class="badge badge-ok">v${ver}</span>
          <span class="badge badge-sec-warn">App-Only (0x10000)</span>
          <span class="muted">${size} · missing ${escHtml(missing)}</span>
        </div>
        <div class="muted flash-fw-parts">Updates existing TetraNodes only. For blank or WLED ESP32s, deploy <code>esp32.ino.merged.bin</code> (or bootloader/partitions) or select a <strong>Local .bin File</strong>.</div>
      `;
    }
  }

  async function refreshServerFirmware({ autoSelect = false } = {}) {
    try {
      const res = await fetch("/api/firmware/esp32/info", { cache: "no-store" });
      if (res.status === 401) {
        const data = await res.json().catch(() => ({}));
        if (data.auth_required) {
          window.location.replace("/");
          return;
        }
      }
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${res.status}`);
      }
      _serverInfo = await res.json();
    } catch (e) {
      _serverInfo = { available: false, has_factory_image: false, parts: [], error: e.message };
    }
    renderServerFirmwareCard();
    if (autoSelect && (!_serverInfo || !_serverInfo.available)) {
      setSelectedSource("local");
    } else {
      updateEraseDefaultAndHint();
      updateActionButtons();
    }
  }

  async function acquirePort(mod, useWebUsb, terminal) {
    const released = await _hooks.releaseWebSerialPort();
    if (useWebUsb) {
      if (!navigator.usb) throw new Error("WebUSB is not available in this browser.");
      terminal.writeLine("Requesting WCH CH340/CH341 device via WebUSB…");
      return await mod.WebUSBSerialPort.requestPort();
    }
    if (!navigator.serial) throw new Error("Web Serial is not available in this browser.");
    if (released && released.port && !released.isWebUsb) {
      terminal.writeLine("Reusing currently selected Web Serial port.");
      return released.port;
    }
    terminal.writeLine("Select your ESP32 serial port in the browser prompt…");
    return await navigator.serial.requestPort();
  }

  function isUserCancelError(err) {
    if (!err) return false;
    return err.name === "NotFoundError" || /no port selected|no device selected/i.test(err.message || "");
  }

  function formatBootHintIfNeeded(msg) {
    if (/timeout|failed to connect|wrong boot mode|sync|invalid head|stopped bit|no serial data/i.test(msg || "")) {
      return `<div class="flash-boot-tip"><strong>Tip for generic ESP32 boards:</strong> Hold the <strong>BOOT / IO0</strong> button while clicking Flash (or press &amp; release <strong>EN / RST</strong> while holding <strong>BOOT</strong>), then release once <code>Connecting...</code> finishes.</div>`;
    }
    if (/unable to claim|access denied|in use|failed to open/i.test(msg || "")) {
      return `<div class="flash-boot-tip"><strong>Port busy:</strong> Close any other serial monitor (Arduino IDE, PlatformIO, screen, another tab). If using WebUSB on a machine where the CH340 driver is already active, use <strong>Web Serial</strong> instead.</div>`;
    }
    return "";
  }

  async function buildFlashPlan(terminal) {
    const src = getSelectedSource();
    if (src === "builtin") {
      if (!_serverInfo || !_serverInfo.available || !(_serverInfo.parts || []).length) {
        throw new Error("No built-in ESP32 firmware is available on the server.");
      }
      const parts = _serverInfo.parts;
      const fileArray = [];
      const labels = [];
      for (let i = 0; i < parts.length; i++) {
        const p = parts[i];
        setProgress(true, {
          stage: "Downloading firmware",
          pct: Math.round((i / parts.length) * 100),
          detail: `${p.label} (${fmtBytes(p.size)})…`,
        });
        terminal.writeLine(`Downloading ${p.label} (${p.address_hex}, ${fmtBytes(p.size)})…`);
        const res = await fetch(p.url, { cache: "no-store" });
        if (!res.ok) throw new Error(`Failed to download ${p.label} (HTTP ${res.status}).`);
        const data = new Uint8Array(await res.arrayBuffer());
        if (p.sha256) {
          const got = await sha256Hex(data);
          if (got && got !== p.sha256) {
            throw new Error(`SHA-256 mismatch on ${p.label} (download corrupted).`);
          }
        }
        fileArray.push({ data, address: p.address });
        labels.push(`${p.label} @ ${p.address_hex}`);
      }
      return {
        isTetraNode: true,
        expectedChipFamily: _serverInfo.chip_family || "ESP32",
        summary: `TetraNode v${_serverInfo.version || "unknown"}`,
        fileArray,
        labels,
      };
    }

    if (!_localFile || !_localBytes) {
      throw new Error("Choose a .bin file first.");
    }
    const off = getActiveOffset();
    if (!off.ok) throw new Error(off.error);
    return {
      isTetraNode: false,
      expectedChipFamily: null,
      summary: `${_localFile.name} @ ${off.hex}`,
      fileArray: [{ data: _localBytes, address: off.value }],
      labels: [`${_localFile.name} @ ${off.hex}`],
    };
  }

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  // Work around two esptool-js@0.7.1 bugs:
  // 1. HardReset.reset() only calls setRTS(false) without pulsing RTS=true first.
  // 2. Transport.setSignals(dtr, rts) checks `if (dtr) this._DTR_state = dtr`, leaving
  //    _DTR_state stuck true after ClassicReset so setRTS(false) pulls IO0 LOW instead
  //    of rebooting into the flashed application.
  function createCleanHardReset(transport, usingUsbOtg) {
    return {
      async reset() {
        const dev = transport && transport.device;
        if (!dev || typeof dev.setSignals !== "function") return;
        try {
          transport._DTR_state = false;
          await dev.setSignals({ dataTerminalReady: false, requestToSend: false });
          await sleep(20);
          await dev.setSignals({ dataTerminalReady: false, requestToSend: true });
          await sleep(usingUsbOtg ? 200 : 120);
          await dev.setSignals({ dataTerminalReady: false, requestToSend: false });
          if (usingUsbOtg) await sleep(200);
        } catch (_) {}
      },
    };
  }

  async function connectLoader(mod, port, baudrate, beforeReset, terminal) {
    const transport = new mod.Transport(port, false);
    const loader = new mod.ESPLoader({
      transport,
      baudrate,
      romBaudrate: 115200,
      terminal,
      debugLogging: false,
      resetConstructors: {
        classicReset: (t, delay) => new mod.ClassicReset(t, delay),
        customReset: (t, seq) => new mod.CustomReset(t, seq),
        hardReset: (t, usingUsbOtg) => createCleanHardReset(t, usingUsbOtg),
        usbJTAGSerialReset: (t) => new mod.UsbJtagSerialReset(t),
      },
    });
    setProgress(true, {
      stage: "Connecting to bootloader",
      indeterminate: true,
      detail: beforeReset === "no_reset" ? "Waiting for bootloader sync (BOOT mode)…" : "Resetting into ROM bootloader & uploading stub…",
    });
    const chipDesc = await loader.main(beforeReset);
    const chipName = loader.chip && loader.chip.CHIP_NAME ? String(loader.chip.CHIP_NAME) : "UNKNOWN";
    let mac = "";
    try {
      if (loader.chip && typeof loader.chip.readMac === "function") {
        mac = await loader.chip.readMac(loader);
      }
    } catch (_) {}
    let flashSize = "";
    try {
      flashSize = (await loader.detectFlashSize()) || "";
    } catch (_) {}
    return { transport, loader, chipDesc: String(chipDesc || chipName), chipName, mac, flashSize };
  }

  async function runFlash({ useWebUsb = false } = {}) {
    if (_busy) return;
    clearResult();
    _lastFlashed = null;
    const activeBtn = $(useWebUsb ? "btnUsbFlashWebUsb" : "btnUsbFlashStart");
    const terminal = makeTerminal();
    terminal.clean();
    setBusy(true);
    _hooks.setButtonBusy(activeBtn, true, "Connecting…");

    let transport = null;
    let port = null;
    try {
      const mod = await loadEsptool();
      port = await acquirePort(mod, useWebUsb, terminal);
      const plan = await buildFlashPlan(terminal);

      const baudrate = Number.parseInt($("usbFlashBaud")?.value || "460800", 10) || 460800;
      const eraseAll = !!$("usbFlashErase")?.checked;
      const beforeReset = $("usbFlashBefore")?.value || "default_reset";
      const afterReset = $("usbFlashAfter")?.value || "hard_reset";
      const flashMode = $("usbFlashMode")?.value || "keep";
      const flashFreq = $("usbFlashFreq")?.value || "keep";
      const flashSizeOpt = $("usbFlashSize")?.value || "keep";
      const verifyMd5 = $("usbFlashVerifyMd5")?.checked !== false;
      const compress = $("usbFlashCompress")?.checked !== false;

      const conn = await connectLoader(mod, port, baudrate, beforeReset, terminal);
      transport = conn.transport;

      if (plan.expectedChipFamily && conn.chipName.toUpperCase() !== plan.expectedChipFamily.toUpperCase()) {
        throw new Error(
          `Connected chip is ${conn.chipName}, but the built-in TetraNode firmware is compiled for ${plan.expectedChipFamily}. ` +
            `Switch to "Local .bin File" with firmware built for ${conn.chipName} instead.`
        );
      }

      if (eraseAll) {
        _hooks.setButtonBusy(activeBtn, true, "Erasing…");
        setProgress(true, {
          stage: "Erasing flash",
          indeterminate: true,
          detail: `Wiping ${conn.flashSize || "entire"} flash chip (takes ~5–15 s)…`,
        });
      }

      const weights = plan.fileArray.map((f) => Math.max(1, f.data.length));
      const prefix = [];
      let totalWeight = 0;
      for (const w of weights) {
        prefix.push(totalWeight);
        totalWeight += w;
      }

      const t0 = performance.now();
      let lastBtnPct = -1;
      await conn.loader.writeFlash({
        fileArray: plan.fileArray,
        flashSize: flashSizeOpt,
        flashMode,
        flashFreq,
        eraseAll,
        compress,
        reportProgress(fileIndex, written, total) {
          const frac = total > 0 ? Math.min(1, written / total) : 1;
          const pct = totalWeight > 0 ? ((prefix[fileIndex] + weights[fileIndex] * frac) / totalWeight) * 100 : 0;
          const rPct = Math.round(pct);
          if (rPct !== lastBtnPct) {
            lastBtnPct = rPct;
            _hooks.setButtonBusy(activeBtn, true, `Flashing ${rPct}%…`);
          }
          setProgress(true, {
            stage: `Flashing (${fileIndex + 1}/${plan.fileArray.length})`,
            pct,
            detail: `${plan.labels[fileIndex]} — ${fmtBytes(written)} / ${fmtBytes(total)}${compress ? " compressed" : ""}`,
          });
        },
        calculateMD5Hash: verifyMd5 ? (image) => md5Bytes(image) : undefined,
      });

      _hooks.setButtonBusy(activeBtn, true, "Resetting…");
      setProgress(true, {
        stage: "Resetting ESP32",
        pct: 100,
        detail: `Applying ${afterReset}…`,
      });
      await conn.loader.after(afterReset);
      try {
        await transport.disconnect();
      } catch (_) {}
      transport = null;

      const elapsed = ((performance.now() - t0) / 1000).toFixed(1);
      terminal.writeLine(`Done in ${elapsed}s.`);
      setProgress(true, { stage: "Flash complete", pct: 100, detail: `Finished in ${elapsed}s` });

      _lastFlashed = { port, useWebUsb, isTetraNode: plan.isTetraNode };
      const metaBits = [
        `<strong>${escHtml(plan.summary)}</strong>`,
        escHtml(conn.chipDesc),
        conn.flashSize ? `${escHtml(conn.flashSize)} flash` : "",
        conn.mac ? `MAC <code>${escHtml(conn.mac)}</code>` : "",
        verifyMd5 ? "MD5 verified" : "",
        `${elapsed}s`,
      ].filter(Boolean);

      const canWaitOnline =
        plan.isTetraNode &&
        afterReset !== "no_reset" &&
        afterReset !== "no_reset_stub" &&
        !eraseAll &&
        conn.mac &&
        typeof _hooks.waitForNodeOnlineByMac === "function" &&
        _hooks.isKnownNodeMac(conn.mac);

      if (canWaitOnline) {
        _hooks.setButtonBusy(activeBtn, true, "Waiting for Wi-Fi…");
        setProgress(true, {
          stage: "Waiting for node to reconnect",
          indeterminate: true,
          detail: "Watching TetraManager for heartbeat after reboot…",
        });
        showResult(
          true,
          "Flashed — Waiting for Node to Come Online",
          metaBits.join(" · ") +
            `<div class="muted" style="margin-top:4px;">Waiting up to 35 s for the rebooted node to report back online with its new firmware…</div>`,
          { showProvisionBtn: true }
        );
        const wr = await _hooks.waitForNodeOnlineByMac(conn.mac, {
          timeoutMs: 35000,
          onStage: (s) => {
            _hooks.setButtonBusy(activeBtn, true, s);
            setProgress(true, { stage: s, indeterminate: true, detail: "Confirming new firmware boot…" });
          },
        });
        setProgress(true, { stage: wr && wr.ok ? "Online & updated" : "Flash complete", pct: 100, detail: `Flashed in ${elapsed}s` });
        if (wr && wr.ok) {
          const nodeName = wr.item?.config?.name || conn.chipName;
          const liveFw = wr.telemetry?.fw ? `v${wr.telemetry.fw}` : "";
          showResult(
            true,
            `${nodeName} Flashed & Online${liveFw ? ` (${liveFw})` : ""}`,
            metaBits.join(" · ") +
              `<div class="muted" style="margin-top:4px;">Reconnected at <code>${escHtml(wr.telemetry?.ip || "")}</code>${liveFw ? ` running <strong>${escHtml(liveFw)}</strong>` : ""}.</div>`,
            { showProvisionBtn: true }
          );
          _hooks.toast(`${nodeName} flashed & back online${liveFw ? ` (${liveFw})` : ""}!`, 4800);
        } else {
          showResult(
            true,
            "ESP32 Flashed Successfully",
            metaBits.join(" · ") +
              `<div class="muted" style="margin-top:4px;">Still waiting for Wi-Fi. Plug it back in near Wi-Fi or click below to check/provision its settings over USB.</div>`,
            { showProvisionBtn: true }
          );
          _hooks.toast(`Flashed ${plan.summary} in ${elapsed}s — waiting for Wi-Fi`, 4800);
        }
      } else {
        showResult(
          true,
          "ESP32 Flashed Successfully",
          metaBits.join(" · ") +
            (plan.isTetraNode
              ? `<div class="muted" style="margin-top:4px;">The board is rebooting into TetraNode. Click below to set its Name, Wi-Fi, and Fleet Security Key over the same cable.</div>`
              : ""),
          { showProvisionBtn: plan.isTetraNode && afterReset !== "no_reset" && afterReset !== "no_reset_stub" }
        );
        _hooks.toast(`Flashed ${plan.summary} to ${conn.chipName} in ${elapsed}s!`, 4500);
      }
    } catch (err) {
      setProgress(false);
      if (isUserCancelError(err)) {
        terminal.writeLine("Cancelled: no port selected.");
        _hooks.toast("Flash cancelled — no port selected");
      } else {
        const msg = err && err.message ? err.message : String(err);
        terminal.writeLine(`ERROR: ${msg}`);
        showResult(false, "Flash Failed", escHtml(msg) + formatBootHintIfNeeded(msg));
        _hooks.toast("Flash failed: " + msg, 5200);
      }
    } finally {
      if (transport) {
        try {
          await transport.disconnect();
        } catch (_) {}
      }
      _hooks.setButtonBusy(activeBtn, false);
      setBusy(false);
    }
  }

  async function runDetect({ useWebUsb = false } = {}) {
    if (_busy) return;
    clearResult();
    const activeBtn = $(useWebUsb ? "btnUsbFlashDetectWebUsb" : "btnUsbFlashDetect");
    const terminal = makeTerminal();
    terminal.clean();
    setBusy(true);
    _hooks.setButtonBusy(activeBtn, true, "Detecting…");
    let transport = null;
    try {
      const mod = await loadEsptool();
      const port = await acquirePort(mod, useWebUsb, terminal);
      const beforeReset = $("usbFlashBefore")?.value || "default_reset";
      const conn = await connectLoader(mod, port, 115200, beforeReset, terminal);
      transport = conn.transport;
      await conn.loader.after("hard_reset");
      setProgress(false);
      const bits = [
        `Chip: <strong>${escHtml(conn.chipDesc)}</strong>`,
        conn.flashSize ? `Flash: <strong>${escHtml(conn.flashSize)}</strong>` : "",
        conn.mac ? `MAC: <code>${escHtml(conn.mac)}</code>` : "",
      ].filter(Boolean);
      showResult(true, "ESP32 Detected", bits.join(" · "));
      _hooks.toast(`Detected ${conn.chipDesc}`);
    } catch (err) {
      setProgress(false);
      if (isUserCancelError(err)) {
        _hooks.toast("No port selected");
      } else {
        const msg = err && err.message ? err.message : String(err);
        terminal.writeLine(`ERROR: ${msg}`);
        showResult(false, "Detection Failed", escHtml(msg) + formatBootHintIfNeeded(msg));
        _hooks.toast("Detection failed: " + msg, 4500);
      }
    } finally {
      if (transport) {
        try { await transport.disconnect(); } catch (_) {}
      }
      _hooks.setButtonBusy(activeBtn, false);
      setBusy(false);
    }
  }

  async function runEraseOnly() {
    if (_busy) return;
    if (!confirm("Erase the ENTIRE flash chip on the connected ESP32? This removes all firmware, Wi-Fi credentials, and saved settings.")) {
      return;
    }
    clearResult();
    const activeBtn = $("btnUsbFlashEraseOnly");
    const terminal = makeTerminal();
    terminal.clean();
    setBusy(true);
    _hooks.setButtonBusy(activeBtn, true, "Erasing…");
    let transport = null;
    try {
      const mod = await loadEsptool();
      const useWebUsb = !navigator.serial && !!navigator.usb;
      const port = await acquirePort(mod, useWebUsb, terminal);
      const beforeReset = $("usbFlashBefore")?.value || "default_reset";
      const conn = await connectLoader(mod, port, 115200, beforeReset, terminal);
      transport = conn.transport;
      setProgress(true, { stage: "Erasing flash", indeterminate: true, detail: `Wiping ${conn.flashSize || "entire"} flash chip…` });
      await conn.loader.eraseFlash();
      await conn.loader.after("hard_reset");
      setProgress(false);
      showResult(true, "Flash Erased", `Wiped ${escHtml(conn.flashSize || "all")} flash on <strong>${escHtml(conn.chipDesc)}</strong>${conn.mac ? ` (MAC <code>${escHtml(conn.mac)}</code>)` : ""}.`);
      _hooks.toast("ESP32 flash erased", 3800);
    } catch (err) {
      setProgress(false);
      if (isUserCancelError(err)) {
        _hooks.toast("No port selected");
      } else {
        const msg = err && err.message ? err.message : String(err);
        terminal.writeLine(`ERROR: ${msg}`);
        showResult(false, "Erase Failed", escHtml(msg) + formatBootHintIfNeeded(msg));
        _hooks.toast("Erase failed: " + msg, 4500);
      }
    } finally {
      if (transport) {
        try { await transport.disconnect(); } catch (_) {}
      }
      _hooks.setButtonBusy(activeBtn, false);
      setBusy(false);
    }
  }

  function init(hooks = {}) {
    _hooks = Object.assign({}, _hooks, hooks);
    if (_initialized || typeof document === "undefined") return;
    _initialized = true;

    renderBanner();

    document.querySelectorAll('input[name="usbFlashSource"]').forEach((r) => {
      r.addEventListener("change", () => {
        _userTouchedErase = false;
        setSelectedSource(r.value);
      });
    });

    $("btnUsbFlashRefreshFw")?.addEventListener("click", (ev) =>
      _hooks.withButtonSpinner(ev.currentTarget, "Checking…", () => refreshServerFirmware())
    );

    $("usbFlashFile")?.addEventListener("change", async (e) => {
      const file = e.target.files && e.target.files[0];
      const hint = $("usbFlashFileHint");
      _localFile = null;
      _localBytes = null;
      _localInspect = null;
      if (!file) {
        if (hint) hint.textContent = "Select a compiled .bin image (merged factory image or app-only .ino.bin).";
        updateActionButtons();
        return;
      }
      if (file.size <= 0 || file.size > MAX_LOCAL_BIN_BYTES) {
        if (hint) hint.textContent = `File size must be between 1 B and ${fmtBytes(MAX_LOCAL_BIN_BYTES)}.`;
        updateActionButtons();
        return;
      }
      const bytes = new Uint8Array(await file.arrayBuffer());
      _localFile = file;
      _localBytes = bytes;
      _localInspect = inspectLocalBin(file.name, bytes);
      const preset = $("usbFlashOffsetPreset");
      const custom = $("usbFlashOffsetCustom");
      if (preset) preset.value = _localInspect.offset;
      if (custom) custom.classList.add("hidden");
      const errEl = $("usbFlashOffsetErr");
      if (errEl) {
        errEl.textContent = "";
        errEl.classList.add("hidden");
      }
      if (hint) hint.textContent = `${file.name} (${fmtBytes(file.size)}) — ${_localInspect.hint}`;
      _userTouchedErase = false;
      updateEraseDefaultAndHint();
      updateActionButtons();
    });

    $("usbFlashOffsetPreset")?.addEventListener("change", (e) => {
      const isCustom = e.target.value === "custom";
      const custom = $("usbFlashOffsetCustom");
      if (custom) {
        custom.classList.toggle("hidden", !isCustom);
        if (isCustom) custom.focus();
      }
      if (!isCustom) {
        const errEl = $("usbFlashOffsetErr");
        if (errEl) {
          errEl.textContent = "";
          errEl.classList.add("hidden");
        }
      }
      _userTouchedErase = false;
      updateEraseDefaultAndHint();
      updateActionButtons();
    });

    $("usbFlashOffsetCustom")?.addEventListener("input", () => {
      const res = getActiveOffset();
      const errEl = $("usbFlashOffsetErr");
      if (errEl) {
        errEl.textContent = res.ok ? "" : res.error;
        errEl.classList.toggle("hidden", res.ok);
      }
      updateActionButtons();
    });

    $("usbFlashErase")?.addEventListener("change", () => {
      _userTouchedErase = true;
      updateEraseDefaultAndHint();
    });

    $("btnUsbFlashStart")?.addEventListener("click", () => runFlash({ useWebUsb: false }));
    $("btnUsbFlashWebUsb")?.addEventListener("click", () => runFlash({ useWebUsb: true }));
    $("btnUsbFlashDetect")?.addEventListener("click", () => runDetect({ useWebUsb: false }));
    $("btnUsbFlashDetectWebUsb")?.addEventListener("click", () => runDetect({ useWebUsb: true }));
    $("btnUsbFlashEraseOnly")?.addEventListener("click", () => runEraseOnly());

    $("btnUsbFlashCopyLog")?.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(_logBuf);
        _hooks.toast("Flash log copied");
      } catch (_) {
        _hooks.toast("Could not copy log");
      }
    });
    $("btnUsbFlashClearLog")?.addEventListener("click", () => resetLog());

    updateActionButtons();
  }

  async function onTabShown() {
    init();
    renderBanner();
    await refreshServerFirmware({ autoSelect: !_localFile });
  }

  function onModalClosed() {
    _lastFlashed = null;
  }

  globalScope.TetraFlasher = {
    init,
    onTabShown,
    onModalClosed,
    isBusy: () => _busy,
    _util: { md5Bytes, parseFlashOffset, inspectLocalBin },
  };
})(typeof window !== "undefined" ? window : globalThis);
