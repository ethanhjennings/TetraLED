"""Deterministic show playback clock with startup preroll, pause-safe seeking, and media PLL."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple


@dataclass(frozen=True)
class FrameDecision:
    """Action returned by `ShowPlaybackClock.next_frame_decision`."""

    action: str  # "send" | "wait_preroll" | "wait_next" | "wait_drain" | "complete"
    frame_idx: int = -1
    target_pi_us: int = 0
    wait_us: int = 0


class ShowPlaybackClock:
    """Encapsulates FSEQ show timeline timing, startup preroll, pause/seek, and media PLL locking.

    Designed as pure state + arithmetic (zero threads or I/O) so every edge case
    (short <lookahead shows, pause-while-seeking, A/V offset changes, rate-limited media PLL)
    is deterministic and directly unit-testable.
    """

    def __init__(
        self,
        step_time_ms: int,
        frame_count: int,
        duration_sec: float,
        t0_us: int,
        init_lookahead_us: int,
        init_total_av_offset_us: int,
    ) -> None:
        self.frame_step_us: int = max(1_000, int(round(float(step_time_ms) * 1000.0)))
        self.step_sec: float = float(step_time_ms) / 1000.0
        self.frame_count: int = max(0, int(frame_count))
        self.duration_sec: float = max(0.0, float(duration_sec))
        self.duration_us: int = int(self.duration_sec * 1_000_000)

        # Cap per-poll PLL slew to <= 8% of one frame (max 1.0 ms) so libvlc's ~250 ms
        # timestamp quantization can never compress frame spacing into RMT wire time.
        self.max_pll_slew_us: int = min(1_000, max(250, int(self.frame_step_us * 0.08)))

        self.show_origin_us: int = 0
        self.media_launch_pi_us: int = 0
        self.prev_total_av_offset_us: int = int(init_total_av_offset_us)
        self.last_sent_frame: int = -1
        self._is_startup: bool = True
        self._prefilling: bool = True
        self.pause_started_us: Optional[int] = None

        self.pll_lock_snaps: int = 0
        self.pll_err_ema_us: float = 0.0
        self.pll_big_err_streak: int = 0

        self.reset_for_start(t0_us, init_lookahead_us, init_total_av_offset_us)

    def reset_for_start(self, t0_us: int, lookahead_us: int, total_av_offset_us: int) -> None:
        """Initialize media & LED origins with enough preroll for whichever output starts first.

        For A/V offset `d = total_av_offset_us`:
          - `media_start = t0 + lookahead + max(0, -d)`
          - `led_start   = media_start + d`
        This guarantees BOTH `led_start >= t0 + lookahead` AND `media_start >= t0 + lookahead`
        regardless of whether `d` is positive or negative, so negative A/V offsets never place
        opening LED frames in the past.
        """
        self.prev_total_av_offset_us = int(total_av_offset_us)
        extra_preroll_us = max(0, -self.prev_total_av_offset_us)
        self.media_launch_pi_us = int(t0_us) + int(lookahead_us) + extra_preroll_us
        self.show_origin_us = self.media_launch_pi_us + self.prev_total_av_offset_us
        self.last_sent_frame = -1
        self._is_startup = True
        self._prefilling = True
        self.pause_started_us = None
        self.pll_lock_snaps = 0
        self.pll_err_ema_us = 0.0
        self.pll_big_err_streak = 0

    def _reanchor_after_positive_origin_shift(self, delta_us: int, now_us: Optional[int]) -> None:
        """Re-anchor `last_sent_frame` to the current shifted timeline frame (never frame 0 mid-show!)."""
        if self._is_startup and self.last_sent_frame < 0:
            return
        if now_us is not None:
            cur_show_us = int(now_us) - self.show_origin_us
            if cur_show_us <= 0:
                self.last_sent_frame = -1
                self._prefilling = True
                return
            # Next frame at or after cur_show_us so its target timestamp is never in the past
            next_idx = int((cur_show_us + self.frame_step_us - 1) // self.frame_step_us)
            if self.frame_count > 0:
                next_idx = min(self.frame_count - 1, max(0, next_idx))
            self.last_sent_frame = min(self.last_sent_frame, next_idx - 1)
            self._prefilling = True
        elif self.last_sent_frame >= 0:
            shift_frames = max(1, (int(delta_us) + self.frame_step_us - 1) // self.frame_step_us)
            self.last_sent_frame = max(0, self.last_sent_frame - shift_frames)
            self._prefilling = True

    def apply_av_offset(self, total_av_offset_us: int, now_us: Optional[int] = None) -> bool:
        """Apply live global or per-show A/V offset adjustment; returns True if changed."""
        new_off = int(total_av_offset_us)
        if new_off == self.prev_total_av_offset_us:
            return False
        delta_us = new_off - self.prev_total_av_offset_us
        self.show_origin_us += delta_us
        self.prev_total_av_offset_us = new_off
        self.pll_err_ema_us = 0.0
        self.pll_big_err_streak = 0
        if delta_us > 0:
            self._reanchor_after_positive_origin_shift(delta_us, now_us)
        return True

    def apply_seek(
        self,
        seek_sec: float,
        now_us: int,
        total_av_offset_us: int,
        paused: bool,
    ) -> Tuple[float, int]:
        """Seek to `seek_sec` (even while paused!) and return `(clamped_seek_sec, seek_frame_idx)`."""
        clamped = max(0.0, min(self.duration_sec, float(seek_sec)))
        self.show_origin_us = int(now_us) - int(clamped * 1_000_000) + int(total_av_offset_us)
        if self.frame_count > 0:
            seek_idx = min(self.frame_count - 1, max(0, int((clamped * 1_000_000) // self.frame_step_us)))
        else:
            seek_idx = 0
        self.last_sent_frame = seek_idx - 1
        self._is_startup = False
        self._prefilling = True
        self.pll_lock_snaps = 0
        self.pll_err_ema_us = 0.0
        self.pll_big_err_streak = 0
        if paused:
            # Anchor pause clock at the new seek position so unpausing resumes right here!
            self.pause_started_us = int(now_us)
        else:
            # Seek already re-anchored `show_origin_us` while resumed; clear any prior pause
            # anchor so `on_resume()` on the same tick never subtracts the old pause twice!
            self.pause_started_us = None
        return clamped, seek_idx

    def on_pause(self, now_us: int) -> None:
        if self.pause_started_us is None:
            self.pause_started_us = int(now_us)

    def on_resume(self, now_us: int) -> None:
        if self.pause_started_us is not None:
            paused_dur_us = int(now_us) - self.pause_started_us
            self.show_origin_us += paused_dur_us
            self.media_launch_pi_us += paused_dur_us
            self.pause_started_us = None
            self.pll_err_ema_us = 0.0
            self.pll_big_err_streak = 0
            # Pausing flushes the ESP32 jitter buffer via an immediate freeze frame, so any
            # previously sent lookahead frames were discarded. Re-anchor `last_sent_frame`
            # and re-enable sequential prefill so resume refills smoothly instead of stalling.
            self._reanchor_after_positive_origin_shift(max(0, paused_dur_us), now_us)

    def should_launch_media(self, now_us: int) -> bool:
        return int(now_us) >= self.media_launch_pi_us

    def current_show_us(self, now_us: int) -> int:
        return int(now_us) - self.show_origin_us

    def current_position_sec(self, now_us: int) -> float:
        return max(0.0, min(self.duration_sec, self.current_show_us(now_us) / 1_000_000.0))

    def current_media_position_sec(self, now_us: int) -> float:
        """Current position along the media timeline (independent of LED A/V offset)."""
        media_origin_us = self.show_origin_us - self.prev_total_av_offset_us
        return max(0.0, min(self.duration_sec, (int(now_us) - media_origin_us) / 1_000_000.0))

    def next_frame_decision(
        self,
        now_us: int,
        lookahead_us: int,
        has_unlaunched_media: bool = False,
    ) -> FrameDecision:
        """Compute the next scheduling action for the active show tick."""
        if self.frame_count <= 0:
            return FrameDecision(action="complete")

        cur_show_us = int(now_us) - self.show_origin_us
        future_show_us = cur_show_us + int(lookahead_us)
        if future_show_us < 0:
            return FrameDecision(action="wait_preroll", wait_us=-future_show_us)

        target_frame_idx = int(future_show_us // self.frame_step_us)
        if target_frame_idx >= self.frame_count and self.last_sent_frame >= self.frame_count - 1:
            if cur_show_us >= self.duration_us:
                return FrameDecision(action="complete")
            return FrameDecision(action="wait_drain", wait_us=10_000)

        capped_target_idx = min(self.frame_count - 1, target_frame_idx)
        if capped_target_idx <= self.last_sent_frame:
            next_frame_show_us = (self.last_sent_frame + 1) * self.frame_step_us
            wait_us = (next_frame_show_us - int(lookahead_us)) - cur_show_us
            if has_unlaunched_media:
                wait_us = min(wait_us, max(0, self.media_launch_pi_us - int(now_us)))
            return FrameDecision(action="wait_next", wait_us=max(0, wait_us))

        # Prefill sequentially from frame 0 at startup (or from seek/re-anchor index) while
        # jumping forward if we ever fall behind mid-show to prevent burst catch-up storms.
        if self._is_startup and self.last_sent_frame < 0:
            send_idx = 0
        elif capped_target_idx == self.last_sent_frame + 1:
            send_idx = capped_target_idx
            self._prefilling = False
        elif cur_show_us < 0 or self._prefilling:
            # Startup preroll or post-seek / post-clock-correction prefill: emit sequentially
            # starting at the first frame whose timestamp is >= now_us (never in the past!)
            floor_idx = (
                int((cur_show_us + self.frame_step_us - 1) // self.frame_step_us)
                if cur_show_us > 0
                else 0
            )
            send_idx = min(capped_target_idx, max(self.last_sent_frame + 1, floor_idx))
            if send_idx >= capped_target_idx:
                self._prefilling = False
        else:
            send_idx = capped_target_idx

        target_pi_us = self.show_origin_us + send_idx * self.frame_step_us
        return FrameDecision(action="send", frame_idx=send_idx, target_pi_us=target_pi_us)

    def mark_frame_sent(self, frame_idx: int) -> None:
        self.last_sent_frame = int(frame_idx)
        self._is_startup = False

    def poll_interval_sec(self) -> float:
        return 0.5 if self.pll_lock_snaps >= 2 else (0.55 if self.pll_lock_snaps == 1 else 0.10)

    def apply_media_pll(
        self,
        media_pos_sec: float,
        poll_now_us: int,
        total_av_offset_us: int,
    ) -> int:
        """Apply smooth, rate-limited media clock correction; returns applied origin delta (us)."""
        observed_origin_us = int(poll_now_us) - int(float(media_pos_sec) * 1_000_000) + int(total_av_offset_us)
        err_us = observed_origin_us - self.show_origin_us
        if self.pll_lock_snaps < 2:
            self.show_origin_us = observed_origin_us
            if err_us > 0:
                self._reanchor_after_positive_origin_shift(err_us, poll_now_us)
            self.pll_lock_snaps += 1
            self.pll_err_ema_us = 0.0
            self.pll_big_err_streak = 0
            return err_us
        if abs(err_us) > 350_000:
            # Require 2 consecutive large-error reads before snapping mid-show
            self.pll_big_err_streak += 1
            if self.pll_big_err_streak >= 2:
                self.show_origin_us = observed_origin_us
                if err_us > 0:
                    self._reanchor_after_positive_origin_shift(err_us, poll_now_us)
                self.pll_err_ema_us = 0.0
                self.pll_big_err_streak = 0
                return err_us
            return 0
        self.pll_big_err_streak = 0
        self.pll_err_ema_us = 0.70 * self.pll_err_ema_us + 0.30 * err_us
        if abs(self.pll_err_ema_us) > 5_000:
            slew_us = int(self.pll_err_ema_us * 0.35)
            if slew_us > self.max_pll_slew_us:
                slew_us = self.max_pll_slew_us
            elif slew_us < -self.max_pll_slew_us:
                slew_us = -self.max_pll_slew_us
            self.show_origin_us += slew_us
            self.pll_err_ema_us -= slew_us
            return slew_us
        return 0
