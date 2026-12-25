"""
Capture Worker
Background loop that captures screenshots at regular intervals,
deduplicates them, and enqueues them for Gemma 4 analysis.
Also handles hotkey-triggered instant bookmarked captures.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from PIL import Image

from screenmind.capture.screen import ScreenCapture
from screenmind.capture.dedup import ScreenDeduplicator
from screenmind.capture.window import (
    get_active_app_name, get_active_window_handle, get_active_window_title,
)
from screenmind.config import settings
from screenmind.engine.a11y_extractor import A11yExtractor
from screenmind.engine.browsers import is_browser
from screenmind.storage.models import ScreenshotEntry

logger = logging.getLogger("screenmind.workers.capture_worker")

# Seconds between change checks after a save (active mode), and the wait
# before a window *title* change wakes an idle check
CHANGE_COOLDOWN = 10


def _is_blocked_app(app_name: Optional[str]) -> bool:
    """True if app_name is in the user's blocked apps (privacy zones)."""
    if not app_name:
        return False
    return app_name.lower() in [a.lower() for a in settings.blocked_apps_list]


@dataclass
class CaptureResult:
    """A single captured screenshot with metadata."""

    filepath: Path
    timestamp: datetime
    window_title: Optional[str] = None
    app_name: Optional[str] = None
    bookmarked: bool = False
    image: Optional[Image.Image] = None
    activity_id: Optional[int] = None
    a11y_text: Optional[str] = None  # Pre-captured at screenshot time (correct window)
    a11y_partial: bool = False  # The main content may be missing from a11y_text
    phash: Optional[object] = None  # imagehash.ImageHash for per-app cache comparison
    # Analysis bookkeeping (set by AnalysisWorker)
    backfill: bool = False         # Re-analysis of an earlier capture, not a live one
    oom_requeues: int = 0          # Times put back in the queue after running out of memory
    quality_retried: bool = False  # Already re-asked once for missing fields


class CaptureWorker:
    """
    Background worker that captures screenshots at configurable intervals.
    Skips duplicate frames. Supports hotkey-triggered instant captures.
    """

    def __init__(self, queue: asyncio.Queue, database=None):
        """
        Args:
            queue: Async queue to push CaptureResult items for downstream processing.
            database: Database instance for immediate activity insertion.
        """
        self._queue = queue
        self._db = database
        self._screen = ScreenCapture()
        self._dedup = ScreenDeduplicator(threshold=8)
        self._a11y = A11yExtractor()  # Runs at capture time for correct window
        self._paused = True  # Start paused — user must explicitly start capture
        self._running = False
        self._capture_count = 0
        self._skip_count = 0
        self._pending_bookmark = False
        # time.monotonic() — immune to system clock changes; -inf = never
        self._last_save_time = float("-inf")
        self._last_check_time = float("-inf")  # Last change check, saved or not
        self._last_window: Optional[tuple] = None  # (app, title) at last check
        self._consecutive_skips = 0  # Track idle state
        self._audio_worker = None  # Set by main.py for meeting detection
        # Incognito: nothing is recorded — no captures, bookmarks or meetings
        self.incognito = False

    async def run(self):
        """
        Main capture loop.
        Smart polling: wakes every 5s, checks for a change at most every 10s
        after the last save, and saves only when the screen content changed.
        Idle detection: once 3 checks in a row find nothing new (unchanged
        screen or failed grab), checks only every capture_interval — or
        sooner when the active window changes (see _window_changed).
        """
        self._running = True
        logger.info(
            f"Ready (paused). Smart capture (5s poll, "
            f"{settings.capture_interval}s max), "
            f"Saving to: {settings.screenshots_dir}"
        )
        logger.info("Press Ctrl+Shift+P or click 'Start Capturing' in the dashboard to begin.")

        while self._running:
            # Handle pending bookmark captures
            if self._pending_bookmark:
                self._pending_bookmark = False
                await self._do_bookmark_capture()

            # Meeting detection runs even when capture is paused, but never in
            # incognito. The window title is only needed (and only fetched)
            # for browsers, where meetings like Google Meet run in a tab.
            try:
                if self._audio_worker and not self.incognito:
                    _app = get_active_app_name()
                    if _app:
                        _title = get_active_window_title() if is_browser(_app) else None
                        await asyncio.get_event_loop().run_in_executor(
                            None, self._audio_worker.check_meeting, _app, _title
                        )
            except Exception:
                pass

            if not self._paused:
                now = time.monotonic()
                since_save = now - self._last_save_time
                trigger = "periodic" if since_save >= settings.capture_interval else "change"

                if self._consecutive_skips >= 3:
                    # Idle mode — nothing new for 3+ checks. Throttle on the
                    # last *check*: an unchanged screen never saves, so the
                    # last save time would keep every poll overdue.
                    since_check = now - self._last_check_time
                    if (since_check >= settings.capture_interval
                            or self._window_changed(since_check)):
                        await self._capture_tick(trigger=trigger)
                elif since_save >= CHANGE_COOLDOWN:
                    # Active mode — 10s cooldown after a save prevents burst
                    # captures during scrolling while still catching
                    # meaningful screen changes promptly
                    await self._capture_tick(trigger=trigger)
                # else: too soon, skip

            # Poll every 5 seconds (fast enough to catch content changes)
            for _ in range(10):
                if not self._running:
                    break
                await asyncio.sleep(0.5)

    def _window_changed(self, since_check: float) -> bool:
        """True if the active window changed since the last check.

        An app switch counts right away. A title change within the same app
        (new tab or document, but also unread counters, timers, progress)
        only once CHANGE_COOLDOWN has passed, so a title that ticks every
        second can't keep an idle screen checking every 5s.

        Records the window it reports, so each change wakes one check — even
        when that check stops early (blocked or heavy app) and never gets to
        record the window itself.
        """
        current = (get_active_app_name(), get_active_window_title())
        if current == self._last_window:
            return False
        app_switched = self._last_window is None or current[0] != self._last_window[0]
        if not app_switched and since_check < CHANGE_COOLDOWN:
            return False
        self._last_window = current
        return True

    async def _capture_tick(self, trigger="periodic"):
        """Capture a screenshot and enqueue if content changed."""
        self._last_check_time = time.monotonic()
        try:
            # Check privacy zones
            hwnd = get_active_window_handle()
            app_name = get_active_app_name()
            if _is_blocked_app(app_name):
                return

            # Auto-pause for heavy apps (games, video editors)
            if settings.auto_pause_heavy_apps and app_name:
                app_lower = app_name.lower()
                for heavy in settings.heavy_apps_list:
                    if heavy in app_lower:
                        if not getattr(self, '_heavy_app_logged', None) == app_name:
                            self._heavy_app_logged = app_name
                            logger.debug(f"Auto-paused (heavy app: {app_name})")
                        return
                # Clear the log flag when returning to normal apps
                if hasattr(self, '_heavy_app_logged'):
                    self._heavy_app_logged = None

            window_title = get_active_window_title()
            self._last_window = (app_name, window_title)

            # Grab into memory — nothing touches disk until we know it's new
            image = self._screen.grab()
            if image is None:
                # Failed grab (e.g. Wayland portal error): back off like an
                # unchanged screen instead of retrying every poll
                self._consecutive_skips += 1
                return

            # Check for duplicate (content-change detection)
            monitor_key = self._screen.last_monitor_key
            if self._dedup.is_duplicate(image, monitor_key=monitor_key):
                self._skip_count += 1
                self._consecutive_skips += 1
                return

            # Content has changed! Save it.
            filepath = self._screen.save(image)
            if filepath is None:
                return
            self._consecutive_skips = 0  # Reset idle detection
            now = datetime.now()

            # Insert to DB immediately so it shows in timeline right away
            activity_id = None
            if self._db:
                entry = ScreenshotEntry(
                    timestamp=now,
                    screenshot_path=str(filepath),
                    window_title=window_title,
                    detected_app_name=app_name,
                    bookmarked=False,
                    analyzed=False,
                )
                activity_id = self._db.insert_activity(entry)

            # A11y extraction — MUST happen now while window is still focused
            # This fixes the wrong-window bug (analysis worker runs later)
            a11y_text, a11y_partial = self._read_text(hwnd)

            capture_result = CaptureResult(
                filepath=filepath,
                timestamp=now,
                window_title=window_title,
                app_name=app_name,
                bookmarked=False,
                image=image,
                activity_id=activity_id,
                a11y_text=a11y_text,
                a11y_partial=a11y_partial,
                phash=self._dedup.last_computed_hash,
            )

            await self._queue.put(capture_result)
            self._capture_count += 1
            self._last_save_time = time.monotonic()

            trigger_label = "[snap]" if trigger == "periodic" else "[change]"
            logger.info(
                f"{trigger_label} Captured #{self._capture_count} "
                f"({app_name or 'unknown'}: {_truncate(window_title, 50)}) "
                f"[skipped: {self._skip_count}]"
            )

            # Smart notifications check
            try:
                from screenmind.integrations.smart_notify import check as notify_check
                notify_check(app_name or "")
            except Exception:
                pass

        except Exception as e:
            logger.error(f"Error: {e}")

    def request_bookmark(self) -> Optional[str]:
        """
        Queue an immediate bookmarked capture (hotkey, dashboard, MCP, agents).
        The capture loop picks it up on its next tick.

        Returns None when queued, or why nothing will be captured:
        "incognito" or "blocked_app" (a blocked app is in the foreground).
        Looks up the foreground app, so call it off the event loop.
        """
        if self.incognito:
            logger.info("Bookmark capture ignored (incognito).")
            return "incognito"
        if settings.blocked_apps_list and _is_blocked_app(get_active_app_name()):
            logger.info("Bookmark capture ignored (blocked app in foreground).")
            return "blocked_app"
        self._pending_bookmark = True
        logger.info("Bookmark capture queued.")
        return None

    def set_incognito(self, enabled: bool):
        """Turn incognito on/off: pauses capture and suspends meeting recording.

        Blocking: stopping an in-progress meeting waits for the recorder
        thread, so call it off the event loop.
        """
        self.incognito = enabled
        if enabled:
            self._pending_bookmark = False
            self.pause(source="incognito_on")
        else:
            self.resume(source="incognito_off")
        if self._audio_worker:
            self._audio_worker.set_suspended(enabled)

    def _read_text(self, hwnd: Optional[int]) -> tuple[Optional[str], bool]:
        """Text of the window that passed the blocked apps check, and whether
        its main content may be missing."""
        if not self._a11y.is_available:
            return None, False
        text, method = self._a11y.extract_text(hwnd)
        # Linux can't look a window up by its handle and reads the one in front,
        # which may be another one by now
        if _is_blocked_app(get_active_app_name()):
            return None, False
        return text, method == "a11y-partial"

    async def _do_bookmark_capture(self):
        """Perform an immediate bookmarked capture."""
        hwnd = get_active_window_handle()
        window_title = get_active_window_title()
        app_name = get_active_app_name()

        # Checked again here: the foreground app may have changed since the
        # bookmark was requested
        if _is_blocked_app(app_name):
            logger.info("Bookmark capture skipped (blocked app in foreground).")
            return

        result = self._screen.capture()
        if result is None:
            return

        filepath, image = result

        # Always process bookmarked captures — never dedup
        now = datetime.now()

        # Insert to DB immediately
        activity_id = None
        if self._db:
            entry = ScreenshotEntry(
                timestamp=now,
                screenshot_path=str(filepath),
                window_title=window_title,
                detected_app_name=app_name,
                bookmarked=True,
                analyzed=False,
            )
            activity_id = self._db.insert_activity(entry)

        # A11y extraction at capture time (correct window)
        a11y_text, a11y_partial = self._read_text(hwnd)

        # Compute pHash for bookmark captures (dedup doesn't run for bookmarks)
        import imagehash
        bookmark_phash = imagehash.phash(image)

        capture_result = CaptureResult(
            filepath=filepath,
            timestamp=now,
            window_title=window_title,
            app_name=app_name,
            bookmarked=True,
            image=image,
            activity_id=activity_id,
            a11y_text=a11y_text,
            a11y_partial=a11y_partial,
            phash=bookmark_phash,
        )

        await self._queue.put(capture_result)
        self._capture_count += 1
        logger.info(f"[*] Bookmarked capture #{self._capture_count}")

    def pause(self, source: str = "unknown"):
        """Pause capture (e.g., for privacy). Persists state to settings.json."""
        if self._paused:
            return  # Already paused — skip redundant persist + log
        self._paused = True
        self._dedup.reset()
        try:
            settings.save_runtime_overrides({"capture_paused": True})
        except Exception:
            pass  # Never fail capture operations due to settings persistence
        logger.info(f"Paused. (source: {source})")

    def resume(self, source: str = "unknown"):
        """Resume capture. Persists state to settings.json.

        Explicitly resuming (dashboard button, pause hotkey) also ends
        incognito, so capture and incognito can't both be on.
        """
        if self.incognito:
            self.incognito = False
            if self._audio_worker:
                self._audio_worker.set_suspended(False)
            logger.info("Incognito off (capture resumed)")
        if not self._paused:
            return  # Already running — skip redundant persist + log
        self._paused = False
        # Start in active mode: idle mode would wait up to capture_interval
        # since the last check before the first capture after resuming
        self._consecutive_skips = 0
        try:
            settings.save_runtime_overrides({"capture_paused": False})
        except Exception:
            pass  # Never fail capture operations due to settings persistence
        logger.info(f"Resumed. (source: {source})")

    def stop(self):
        """Stop the capture worker."""
        self._running = False
        logger.info(
            f"Stopped. "
            f"Total captures: {self._capture_count}, "
            f"Skipped: {self._skip_count}"
        )

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def stats(self) -> dict:
        return {
            "running": self._running,
            "paused": self._paused,
            "captures": self._capture_count,
            "skipped": self._skip_count,
        }


def _truncate(text: Optional[str], max_len: int = 60) -> str:
    """Truncate a string for log display."""
    if not text:
        return ""
    return text[:max_len] + "…" if len(text) > max_len else text
