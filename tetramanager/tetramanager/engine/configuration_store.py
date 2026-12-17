"""Power-cut-safe atomic configuration store with coalesced background disk writes."""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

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
        self.last_write_error: Optional[str] = None
        self._consecutive_write_failures: int = 0

    @staticmethod
    def _quarantine_corrupt_file(path: str, tag: str) -> Optional[str]:
        """Preserve a damaged settings file beside the original with 0600 permissions."""
        if not os.path.isfile(path):
            return None
        dest = f"{path}.corrupt.{tag}"
        suffix = 1
        while os.path.exists(dest):
            dest = f"{path}.corrupt.{tag}.{suffix}"
            suffix += 1
        try:
            shutil.copy2(path, dest)
            try:
                os.chmod(dest, 0o600)
            except OSError:
                pass
            try:
                fd = os.open(dest, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError:
                pass
            return dest
        except OSError as exc:
            logger.error("Failed to quarantine corrupt settings file %s -> %s (%s)", path, dest, exc)
            return None

    @staticmethod
    def _recover_partial_config(raw: Dict[str, Any]) -> Tuple[AppConfig, List[str]]:
        """Salvage valid top-level fields, list items, and nested mapping entries from a damaged dict."""
        work: Dict[str, Any] = dict(raw)
        try:
            migrated = AppConfig._migrate_legacy_plugins(dict(work))
            if isinstance(migrated, dict):
                work = migrated
        except Exception:
            pass

        recovered: Dict[str, Any] = {}
        dropped: List[str] = []
        valid_fields = AppConfig.model_fields

        for key, val in work.items():
            if key not in valid_fields:
                continue
            try:
                AppConfig(**{key: val})
                recovered[key] = val
                continue
            except Exception:
                pass

            if isinstance(val, list):
                kept_items: List[Any] = []
                bad_count = 0
                for item in val:
                    try:
                        AppConfig(**{key: [item]})
                        kept_items.append(item)
                    except Exception:
                        bad_count += 1
                if kept_items or bad_count == 0:
                    recovered[key] = kept_items
                if bad_count > 0:
                    dropped.append(f"{key}[{bad_count}/{len(val)}]")
            elif isinstance(val, dict):
                kept_map: Dict[str, Any] = {}
                for sub_k, sub_v in val.items():
                    try:
                        AppConfig(**{key: {sub_k: sub_v}})
                        kept_map[sub_k] = sub_v
                    except Exception:
                        dropped.append(f"{key}.{sub_k}")
                if kept_map:
                    recovered[key] = kept_map
            else:
                dropped.append(key)

        recovered.setdefault("auto_groups_initialized", True)
        recovered.setdefault("plugins_initialized", True)
        try:
            return AppConfig(**recovered), dropped
        except Exception:
            dropped.append("<cross-field>")
            return AppConfig(auto_groups_initialized=True, plugins_initialized=True), dropped

    def load(self) -> AppConfig:
        """Load `settings.json`, falling back to `.bak`, quarantine, and partial recovery on damage."""
        bak_path = self.config_path + ".bak"
        failed_paths: List[str] = []
        parsed_dicts: List[Tuple[str, Dict[str, Any]]] = []

        for cand in (self.config_path, bak_path):
            if os.path.isfile(cand):
                raw: Any = None
                try:
                    with open(cand, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    if not isinstance(raw, dict):
                        raise ValueError(f"Expected JSON object, got {type(raw).__name__}")
                    cfg = AppConfig(**raw)
                    if cand == bak_path:
                        tag = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
                        saved_bad = [
                            q for q in (self._quarantine_corrupt_file(p, tag) for p in failed_paths) if q
                        ]
                        logger.warning(
                            "Primary %s was unreadable after power loss; restored from %s%s",
                            self.config_path,
                            bak_path,
                            f" (quarantined: {', '.join(saved_bad)})" if saved_bad else "",
                        )
                        self.save_obj(cfg)
                    return cfg
                except Exception as exc:
                    logger.warning("Failed to load %s (%s)", cand, exc)
                    failed_paths.append(cand)
                    if isinstance(raw, dict):
                        parsed_dicts.append((cand, raw))

        if failed_paths:
            tag = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
            quarantined = [
                q for q in (self._quarantine_corrupt_file(p, tag) for p in failed_paths) if q
            ]
            if parsed_dicts:
                src_path, raw_dict = parsed_dicts[0]
                cfg, dropped = self._recover_partial_config(raw_dict)
                logger.warning(
                    "Both settings files failed validation; partially recovered from %s "
                    "(dropped: %s; quarantined: %s)",
                    src_path,
                    ", ".join(dropped) if dropped else "none",
                    ", ".join(quarantined) if quarantined else "none",
                )
            else:
                logger.warning(
                    "Both settings files were unparseable; quarantined %s and initializing defaults",
                    ", ".join(quarantined) if quarantined else "none",
                )
                cfg = AppConfig(auto_groups_initialized=True, plugins_initialized=True)
            self.save_obj(cfg)
            return cfg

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

    def flush_pending(self, *, rethrow: bool = True) -> bool:
        with self._disk_pending_lock:
            rev = self._pending_disk_rev
            payload = self._pending_disk_payload
            dirty = self._pending_disk_dirty
            self._pending_disk_payload = None
            self._pending_disk_dirty = False
            self._pending_disk_due_mono = 0.0
        if not dirty or rev <= 0:
            return True
        if payload is None:
            with self.cfg_lock:
                rev = self.rev
                payload = self._get_current_config().model_dump_json(indent=2)
        try:
            self.write_payload(rev, payload)
            self.last_write_error = None
            self._consecutive_write_failures = 0
            return True
        except Exception as exc:
            self._consecutive_write_failures += 1
            self.last_write_error = str(exc)
            backoff = min(5.0, 0.25 * (2 ** min(4, self._consecutive_write_failures - 1)))
            with self._disk_pending_lock:
                if rev >= self._pending_disk_rev:
                    self._pending_disk_rev = rev
                    self._pending_disk_payload = None
                    self._pending_disk_dirty = True
                    self._pending_disk_due_mono = time.monotonic() + backoff
            logger.error(
                "Deferred settings save failed (attempt %d, retrying in %.2fs): %s",
                self._consecutive_write_failures,
                backoff,
                exc,
            )
            if rethrow:
                raise
            return False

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
        self.flush_pending(rethrow=False)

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
            self.flush_pending(rethrow=False)
        self.flush_pending(rethrow=False)
