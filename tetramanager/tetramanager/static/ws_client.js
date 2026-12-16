/* ==========================================================================
   TetraLED WebSocket-First Client (ws_client.js)
   Instant RPC controls, multi-device state sync, and binary 3D preview frames
   ========================================================================== */
(function () {
  class TetraWSClient {
    constructor() {
      this.ws = null;
      this.connected = false;
      this.shouldConnect = false;
      this.reconnectDelay = 300;
      this.reconnectTimer = null;
      this.pingTimer = null;
      this.reqSeq = 1;
      this.pending = new Map(); // id -> { resolve, reject, timer }
      this.listeners = new Map(); // event -> Set<fn>
      this.previewSubscribed = false;
      this.tileColorsSubscribed = false;
      this.rttMs = null;
    }

    on(event, fn) {
      if (!this.listeners.has(event)) this.listeners.set(event, new Set());
      this.listeners.get(event).add(fn);
      return () => this.off(event, fn);
    }

    off(event, fn) {
      const s = this.listeners.get(event);
      if (s) s.delete(fn);
    }

    _emit(event, payload) {
      const s = this.listeners.get(event);
      if (!s) return;
      for (const fn of s) {
        try {
          fn(payload);
        } catch (err) {
          console.error("[TetraWS] listener error for", event, err);
        }
      }
    }

    connect() {
      this.shouldConnect = true;
      if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
        return;
      }
      clearTimeout(this.reconnectTimer);
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      const url = `${proto}//${location.host}/ws`;
      try {
        const ws = new WebSocket(url);
        ws.binaryType = "arraybuffer";
        this.ws = ws;

        ws.onopen = () => {
          this.connected = true;
          this.reconnectDelay = 300;
          this._emit("connection", { connected: true, rttMs: this.rttMs });
          if (this.previewSubscribed) {
            this.sendRaw({ type: "preview.subscribe", payload: { enabled: true } });
          }
          if (this.tileColorsSubscribed) {
            this.sendRaw({ type: "tile_colors.subscribe", payload: { enabled: true } });
          }
          this._startPing();
        };

        ws.onmessage = (ev) => {
          if (ev.data instanceof ArrayBuffer) {
            this._handleBinary(ev.data);
            return;
          }
          try {
            const msg = JSON.parse(ev.data);
            if (msg.id && this.pending.has(msg.id)) {
              const entry = this.pending.get(msg.id);
              this.pending.delete(msg.id);
              clearTimeout(entry.timer);
              if (msg.ok) entry.resolve(msg.data ?? {});
              else {
                const err = new Error(msg.error || `WS error (${msg.status || 500})`);
                err.status = msg.status || 500;
                err.code = msg.error || "";
                err.detail = msg;
                entry.reject(err);
              }
              return;
            }
            if (msg.event) {
              this._emit(msg.event, msg.data);
            }
          } catch (err) {
            console.warn("[TetraWS] malformed JSON", err);
          }
        };

        ws.onclose = (ev) => {
          const wasConnected = this.connected;
          this.connected = false;
          this._stopPing();
          for (const [, entry] of this.pending) {
            clearTimeout(entry.timer);
            entry.reject(new Error("WebSocket disconnected"));
          }
          this.pending.clear();
          if (wasConnected || ev.code === 4401) {
            this._emit("connection", { connected: false, code: ev.code, reason: ev.reason });
          }
          if (ev.code === 4401) {
            this._emit("auth_revoked", { reason: ev.reason });
            return;
          }
          if (this.shouldConnect) {
            const delay = this.reconnectDelay + Math.round(Math.random() * 250);
            this.reconnectDelay = Math.min(4000, Math.round(this.reconnectDelay * 1.6));
            this.reconnectTimer = setTimeout(() => this.connect(), delay);
          }
        };

        ws.onerror = () => {
          // onclose handles reconnect
        };
      } catch (err) {
        console.warn("[TetraWS] connect exception", err);
      }
    }

    disconnect() {
      this.shouldConnect = false;
      clearTimeout(this.reconnectTimer);
      this._stopPing();
      if (this.ws) {
        try {
          this.ws.close(1000, "client logout");
        } catch {}
        this.ws = null;
      }
      this.connected = false;
      this._emit("connection", { connected: false });
    }

    _startPing() {
      this._stopPing();
      const doPing = () => {
        if (!this.connected) return;
        const t0 = performance.now();
        this.call("ping", {}, 2500)
          .then(() => {
            this.rttMs = Math.max(1, Math.round(performance.now() - t0));
            this._emit("connection", { connected: true, rttMs: this.rttMs });
          })
          .catch(() => {});
      };
      doPing();
      this.pingTimer = setInterval(doPing, 10000);
    }

    _stopPing() {
      if (this.pingTimer) {
        clearInterval(this.pingTimer);
        this.pingTimer = null;
      }
    }

    _handleBinary(buf) {
      if (!buf || buf.byteLength < 14) return;
      const view = new DataView(buf);
      // Magic 'TLP1' = 0x54 0x4C 0x50 0x31
      if (
        view.getUint8(0) !== 0x54 ||
        view.getUint8(1) !== 0x4c ||
        view.getUint8(2) !== 0x50 ||
        view.getUint8(3) !== 0x31
      ) {
        return;
      }
      const flags = view.getUint8(5);
      const timeMs = view.getUint32(6, true);
      const ledCount = view.getUint32(10, true);
      const rgb = new Uint8Array(buf, 14, Math.min(ledCount * 3, buf.byteLength - 14));
      this._emit("preview_frame", { flags, timeMs, ledCount, rgb });
    }

    sendRaw(obj) {
      if (!this.connected || !this.ws || this.ws.readyState !== WebSocket.OPEN) return false;
      try {
        this.ws.send(JSON.stringify(obj));
        return true;
      } catch {
        return false;
      }
    }

    call(type, payload = {}, timeoutMs = 6000) {
      if (!this.connected || !this.ws || this.ws.readyState !== WebSocket.OPEN) {
        return Promise.reject(new Error("WS_OFFLINE"));
      }
      const id = String(this.reqSeq++);
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          this.pending.delete(id);
          reject(new Error(`WS timeout (${type})`));
        }, timeoutMs);
        this.pending.set(id, { resolve, reject, timer });
        try {
          this.ws.send(JSON.stringify({ id, type, payload }));
        } catch (err) {
          clearTimeout(timer);
          this.pending.delete(id);
          reject(err);
        }
      });
    }

    setPreviewSubscribed(enabled) {
      this.previewSubscribed = !!enabled;
      if (this.connected) {
        this.sendRaw({ type: "preview.subscribe", payload: { enabled: this.previewSubscribed } });
      }
    }

    setTileColorsSubscribed(enabled) {
      this.tileColorsSubscribed = !!enabled;
      if (this.connected) {
        this.sendRaw({ type: "tile_colors.subscribe", payload: { enabled: this.tileColorsSubscribed } });
      }
    }
  }

  window.TetraWS = new TetraWSClient();
})();
