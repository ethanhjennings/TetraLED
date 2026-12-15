"""Power-cut-safe atomic configuration store with coalesced background disk writes."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Callable, Optional, Tuple

from ..models import AppConfig

logger = logging.getLogger(__name__)


class ConfigurationStore:
    """Manages atomic JSON persistence, `.bak` crash recovery, and debounced live writes."""

    def __init__(
        self,
        config_path: str,
        get_current_config: Callable[[], AppConfig],
        stop_event: threading.Event,
    ) -> None:
        self.config_path = config_path
        self._get_current_config = get_current_config
        self._stop = stop_event

        self.cfg_lock = threading.RLock()
        self._disk_save_lock = threading.Lock()
        self._disk_pending_lock = threading.Lock()
        self._disk_wake = threading.Event()
        self._pending_disk_rev: int = 0
        self._pending_disk_payload: Optional[str] = None
        self._pending_disk_dirty: bool = False
        self._pending_disk_due_mono: float = 0.0
        self._disk_thread: Optional[threading.Thread] = None
        self.rev: int = 0
        self.disk_rev_written: int = 0

    def load(self) -> AppConfig:
        """Load `settings.json`, falling back to `.bak` on power-cut corruption."""
        bak_path = self.config_path + ".bak"
        for cand in (self.config_path, bak_path):
            if os.path.isfile(cand):
                try:
                    with open(cand, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    cfg = AppConfig(**raw)
                    if cand == bak_path:
                        logger.warning(
                            "Primary %s was unreadable after power loss; restored from %s",
                            self.config_path,
                            bak_path,
                        )
                        self.save_obj(cfg)
                    return cfg
                except Exception as exc:
                    logger.warning("Failed to load %s (%s)", cand, exc)
        logger.warning("No valid settings file found; initializing defaults")
        cfg = AppConfig(auto_groups_initialized=True, plugins_initialized=True)
        self.save_obj(cfg)
        return cfg

    def next_payload_unlocked(
        self, cfg: AppConfig, defer_save: bool = False
    ) -> Tuple[int, Optional[str]]:
        """Increment revision counter under `cfg_lock` and optionally defer JSON serialization."""
        self.rev += 1
        if defer_save and self._disk_thread is not None and self._disk_thread.is_alive():
            # Skip expensive pretty-JSON serialization on every 60 Hz live drag tick;
            # disk writer loop serializes once when the 350 ms debounce settles.
            return self.rev, None
        return self.rev, cfg.model_dump_json(indent=2)

    def write_payload(self, rev: int, payload: str) -> None:
        """Durably write `payload` via temp file + fsync + atomic replace + backup + dir fsync."""
        with self._disk_save_lock:
            if rev <= self.disk_rev_written:
                return
            tmp = self.config_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.config_path)
            try:
                os.chmod(self.config_path, 0o600)
            except OSError:
                pass
            # Keep a fsynced backup copy so a mid-write power cut can never wipe saved light states
            bak_tmp = self.config_path + ".bak.tmp"
            try:
                with open(bak_tmp, "w", encoding="utf-8") as bf:
                    bf.write(payload)
                    bf.flush()
                    os.fsync(bf.fileno())
                try:
                    os.chmod(bak_tmp, 0o600)
                except OSError:
                    pass
                os.replace(bak_tmp, self.config_path + ".bak")
                try:
                    os.chmod(self.config_path + ".bak", 0o600)
                except OSError:
                    pass
            except OSError:
                pass
            # Fsync directory entry so the atomic rename is durable across sudden power cuts
            try:
                dir_fd = os.open(os.path.dirname(self.config_path) or ".", os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
            self.disk_rev_written = rev

    def persist_payload(
        self, rev: int, payload: Optional[str], defer_save: bool = False
    ) -> None:
        if not defer_save:
            if payload is None:
                with self.cfg_lock:
                    rev = self.rev
                    payload = self._get_current_config().model_dump_json(indent=2)
            self.write_payload(rev, payload)
            return
        with self._disk_pending_lock:
            if rev >= self._pending_disk_rev:
                self._pending_disk_rev = rev
                self._pending_disk_payload = payload
                self._pending_disk_dirty = True
                self._pending_disk_due_mono = time.monotonic() + 0.35
        if self._disk_thread is not None and self._disk_thread.is_alive():
            self._disk_wake.set()
        else:
            # Engine loop not started (e.g., direct unit tests): persist synchronously
            if payload is None:
                with self.cfg_lock:
                    rev = self.rev
                    payload = self._get_current_config().model_dump_json(indent=2)
            self.write_payload(rev, payload)

    def flush_pending(self) -> None:
        with self._disk_pending_lock:
            rev = self._pending_disk_rev
            payload = self._pending_disk_payload
            dirty = self._pending_disk_dirty
            self._pending_disk_payload = None
            self._pending_disk_dirty = False
            self._pending_disk_due_mono = 0.0
        if not dirty or rev <= 0:
            return
        if payload is None:
            with self.cfg_lock:
                rev = self.rev
                payload = self._get_current_config().model_dump_json(indent=2)
        self.write_payload(rev, payload)

    def save_obj(self, cfg: AppConfig, defer_save: bool = False) -> None:
        rev, payload = self.next_payload_unlocked(cfg)
        self.persist_payload(rev, payload, defer_save=defer_save)

    def start_writer(self) -> None:
        self._disk_thread = threading.Thread(
            target=self._writer_loop, name="ConfigDiskWriter", daemon=True
        )
        self._disk_thread.start()

    def stop_writer(self) -> None:
        self._disk_wake.set()
        if self._disk_thread is not None:
            self._disk_thread.join(timeout=3.0)
            self._disk_thread = None
        self.flush_pending()

    def _writer_loop(self) -> None:
        """Coalesces rapid live slider updates into durable power-cut-safe disk writes."""
        while not self._stop.is_set():
            with self._disk_pending_lock:
                has_pending = self._pending_disk_dirty
                due = self._pending_disk_due_mono
            if not has_pending:
                self._disk_wake.wait(timeout=1.0)
                self._disk_wake.clear()
                continue
            rem = due - time.monotonic()
            if rem > 0.005:
                self._disk_wake.wait(timeout=min(rem, 0.5))
                self._disk_wake.clear()
                continue
            self.flush_pending()
        self.flush_pending()
