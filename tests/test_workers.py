"""Comprehensive tests for capture and analysis workers."""
import json
import time

import pytest
import asyncio
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch, AsyncMock

from PIL import Image

from screenmind.workers.capture_worker import CaptureWorker, CaptureResult
from screenmind.workers.analysis_worker import Outcome


class TestCaptureWorker:
    """Tests for the capture worker."""

    def _make_worker(self):
        queue = asyncio.Queue(maxsize=100)
        return CaptureWorker(queue=queue), queue

    def test_starts_paused(self):
        worker, _ = self._make_worker()
        assert worker.is_paused is True
        assert worker._running is False

    def test_pause_resume(self):
        worker, _ = self._make_worker()
        worker.resume(source="test")
        assert worker.is_paused is False
        worker.pause(source="test")
        assert worker.is_paused is True

    def test_stats_keys(self):
        worker, _ = self._make_worker()
        stats = worker.stats
        assert "running" in stats
        assert "paused" in stats
        assert "captures" in stats
        assert "skipped" in stats

    def test_request_bookmark(self):
        worker, _ = self._make_worker()
        assert worker._pending_bookmark is False
        assert worker.request_bookmark() is None
        assert worker._pending_bookmark is True

    def test_stop_sets_running_false(self):
        worker, _ = self._make_worker()
        worker._running = True
        worker.stop()
        assert worker._running is False

    def test_pause_resets_dedup(self):
        """Pausing resets the dedup hash so next capture is always fresh."""
        worker, _ = self._make_worker()
        worker._paused = False  # Must be unpaused for pause() to run (idempotent guard)
        worker._dedup._last_hash = "something"
        worker.pause(source="test")
        assert worker._dedup._last_hash is None

    def test_initial_counts_zero(self):
        worker, _ = self._make_worker()
        assert worker._capture_count == 0
        assert worker._skip_count == 0
        assert worker._consecutive_skips == 0


class TestCaptureResult:
    """Tests for CaptureResult dataclass."""

    def test_create_basic(self, tmp_path):
        result = CaptureResult(
            filepath=tmp_path / "test.jpg",
            timestamp=datetime.now(),
            window_title="Test Window",
            app_name="TestApp",
        )
        assert result.app_name == "TestApp"
        assert result.bookmarked is False
        assert result.activity_id is None
        assert result.a11y_text is None
        assert result.phash is None

    def test_create_bookmarked(self, tmp_path):
        result = CaptureResult(
            filepath=tmp_path / "test.jpg",
            timestamp=datetime.now(),
            bookmarked=True,
        )
        assert result.bookmarked is True


class TestAnalysisWorkerStats:
    """Tests for analysis worker state management."""

    def test_flush_queue(self):
        """flush_queue drains all items."""
        from screenmind.workers.analysis_worker import AnalysisWorker

        queue = asyncio.Queue(maxsize=100)
        db = MagicMock()
        worker = AnalysisWorker(queue=queue, database=db)

        # Add some items
        for i in range(5):
            queue.put_nowait(MagicMock())

        # And captures re-queued after chat pre-empted them
        worker._priority_items.extend([MagicMock(), MagicMock()])

        assert queue.qsize() == 5
        worker.flush_queue()
        assert queue.qsize() == 0
        assert len(worker._priority_items) == 0

    def test_stats_keys(self):
        from screenmind.workers.analysis_worker import AnalysisWorker

        queue = asyncio.Queue(maxsize=100)
        db = MagicMock()
        worker = AnalysisWorker(queue=queue, database=db)

        stats = worker.stats
        assert "running" in stats
        assert "processed" in stats
        assert "errors" in stats
        assert "queue_size" in stats
        assert "cache_hits" in stats
        assert "cache_size" in stats

    def test_initial_state(self):
        from screenmind.workers.analysis_worker import AnalysisWorker

        queue = asyncio.Queue(maxsize=100)
        db = MagicMock()
        worker = AnalysisWorker(queue=queue, database=db)

        assert worker._processed == 0
        assert worker._errors == 0
        assert worker._cache_hits == 0
        assert len(worker._app_cache) == 0
        assert len(worker._priority_items) == 0

    def test_stop(self):
        from screenmind.workers.analysis_worker import AnalysisWorker

        queue = asyncio.Queue(maxsize=100)
        db = MagicMock()
        worker = AnalysisWorker(queue=queue, database=db)
        worker._running = True
        worker.stop()
        assert worker._running is False


class TestURLExtraction:
    """Tests for URL extraction in analysis worker."""

    def test_extract_url_basic(self):
        from screenmind.workers.analysis_worker import _extract_url
        assert _extract_url("Visit https://github.com/user/repo today") == "https://github.com/user/repo"

    def test_extract_url_none_for_empty(self):
        from screenmind.workers.analysis_worker import _extract_url
        assert _extract_url("") is None
        assert _extract_url("no urls here") is None

    def test_extract_url_filters_noise(self):
        from screenmind.workers.analysis_worker import _extract_url
        # localhost and CDN URLs should be filtered
        assert _extract_url("http://localhost:3000/api") is None
        assert _extract_url("https://cdn.example.com/file.js") is None

    def test_extract_all_urls(self):
        from screenmind.workers.analysis_worker import _extract_all_urls
        text = "Check https://github.com and https://dev.to for updates"
        urls = _extract_all_urls(text)
        assert len(urls) == 2
        assert "https://github.com" in urls[0]

    def test_extract_url_strips_punctuation(self):
        from screenmind.workers.analysis_worker import _extract_all_urls
        urls = _extract_all_urls("See https://example.com/page.")
        assert urls[0] == "https://example.com/page"


class TestAnalysisWorkerBackfill:
    """Backfill re-analyzes rows that were never analyzed."""

    async def test_backfill_passes_detected_app_as_hint(self, db, tmp_path):
        """Unanalyzed rows have app_name NULL; the OS-detected app must be used."""
        from PIL import Image
        from screenmind.storage.models import ScreenshotEntry
        from screenmind.workers.analysis_worker import AnalysisWorker

        shot = tmp_path / "shot.jpg"
        Image.new("RGB", (64, 64), "white").save(shot)
        db.insert_activity(ScreenshotEntry(
            timestamp=datetime.now(),
            screenshot_path=str(shot),
            window_title="Chats",
            detected_app_name="Telegram",
            bookmarked=False,
            analyzed=False,
        ))

        worker = AnalysisWorker(queue=asyncio.Queue(maxsize=100), database=db)
        worker._process = AsyncMock()
        await worker._backfill_skipped()

        worker._process.assert_awaited_once()
        capture = worker._process.await_args.args[0]
        assert capture.app_name == "Telegram"
        assert capture.window_title == "Chats"

    async def test_backfill_ignores_unknown_app_name(self, db, tmp_path):
        """A skipped row with no OS detection stores app_name="unknown".

        That placeholder must not reach the analyzer as an OS hint, or
        _normalize() would record "unknown" as the app name.
        """
        from PIL import Image
        from screenmind.storage.models import ActivityRecord, ScreenshotEntry
        from screenmind.workers.analysis_worker import AnalysisWorker

        shot = tmp_path / "shot.jpg"
        Image.new("RGB", (64, 64), "white").save(shot)
        activity_id = db.insert_activity(ScreenshotEntry(
            timestamp=datetime.now(),
            screenshot_path=str(shot),
            window_title="Untitled",
            detected_app_name=None,
            bookmarked=False,
            analyzed=False,
        ))
        db.update_activity_analysis(
            activity_id=activity_id,
            analysis=ActivityRecord(app_name="unknown", activity_summary="Skipped (analysis backlog)"),
            analysis_method="skipped",
            status="skipped",
        )

        worker = AnalysisWorker(queue=asyncio.Queue(maxsize=100), database=db)
        worker._process = AsyncMock()
        await worker._backfill_skipped()

        capture = worker._process.await_args.args[0]
        assert capture.app_name is None


class TestCaptureWorkerIncognito:
    """Incognito promises that nothing is recorded."""

    @pytest.fixture
    def worker(self):
        # pause()/resume() persist to settings.json — keep tests off the real file
        with patch("screenmind.config.Settings.save_runtime_overrides"):
            w = CaptureWorker(queue=asyncio.Queue(maxsize=100))
            w._audio_worker = MagicMock()
            yield w

    def test_incognito_pauses_and_suspends_meetings(self, worker):
        worker.resume(source="test")
        worker.set_incognito(True)
        assert worker.incognito is True
        assert worker.is_paused is True
        worker._audio_worker.set_suspended.assert_called_with(True)

    def test_bookmark_refused_while_incognito(self, worker):
        """Hotkey, dashboard, MCP and agents all go through request_bookmark()."""
        worker.set_incognito(True)
        assert worker.request_bookmark() == "incognito"
        assert worker._pending_bookmark is False

    def test_turning_incognito_on_drops_queued_bookmark(self, worker):
        assert worker.request_bookmark() is None
        worker.set_incognito(True)
        assert worker._pending_bookmark is False

    def test_incognito_off_resumes(self, worker):
        worker.set_incognito(True)
        worker.set_incognito(False)
        assert worker.incognito is False
        assert worker.is_paused is False
        worker._audio_worker.set_suspended.assert_called_with(False)

    def test_resume_ends_incognito(self, worker):
        """Start Capturing / pause hotkey while incognito turns incognito off."""
        worker.set_incognito(True)
        worker.resume(source="dashboard")
        assert worker.incognito is False
        worker._audio_worker.set_suspended.assert_called_with(False)

    async def test_meeting_detection_skipped_while_incognito(self, worker):
        worker.set_incognito(True)
        worker._running = True

        async def stop_after_one_tick(_):
            worker._running = False

        with patch("screenmind.workers.capture_worker.get_active_app_name", return_value="Zoom"), \
             patch("screenmind.workers.capture_worker.asyncio.sleep", side_effect=stop_after_one_tick):
            await worker.run()
        worker._audio_worker.check_meeting.assert_not_called()

    async def test_title_only_fetched_for_browsers(self, worker):
        worker._running = True

        async def stop_after_one_tick(_):
            worker._running = False

        with patch("screenmind.workers.capture_worker.get_active_app_name", return_value="Zoom"), \
             patch("screenmind.workers.capture_worker.get_active_window_title") as title, \
             patch("screenmind.workers.capture_worker.asyncio.sleep", side_effect=stop_after_one_tick):
            await worker.run()
        title.assert_not_called()
        worker._audio_worker.check_meeting.assert_called_once_with("Zoom", None)


class TestCaptureThrottle:
    """Idle throttling and dedup-before-save (#26)."""

    @pytest.fixture
    def worker(self, tmp_path):
        with patch("screenmind.config.Settings.save_runtime_overrides"):
            w = CaptureWorker(queue=asyncio.Queue(maxsize=1000))
        w._paused = False
        w._screen = MagicMock()
        w._screen.grab.return_value = Image.new("RGB", (64, 64), color=(90, 90, 90))
        w._screen.save.return_value = tmp_path / "shot.jpg"
        w._screen.last_monitor_key = None
        w._a11y = MagicMock(is_available=False)
        return w

    @pytest.fixture
    def env(self):
        """Fake clock + settings + a fixed active window."""
        clock = {"now": 1_000_000.0}
        window = {"app": "Code", "title": "main.py"}
        mock_settings = MagicMock(
            capture_interval=40, blocked_apps_list=[], heavy_apps_list=[],
            auto_pause_heavy_apps=False,
        )
        # Replace only the worker's `time` — asyncio itself uses time.monotonic
        mock_time = MagicMock()
        mock_time.monotonic.side_effect = lambda: clock["now"]
        with patch("screenmind.workers.capture_worker.time", mock_time), \
             patch("screenmind.workers.capture_worker.settings", mock_settings), \
             patch("screenmind.workers.capture_worker.get_active_app_name", side_effect=lambda: window["app"]), \
             patch("screenmind.workers.capture_worker.get_active_window_title", side_effect=lambda: window["title"]), \
             patch("screenmind.integrations.smart_notify.check"):
            yield clock, window

    async def _run_for(self, worker, clock, seconds):
        end = clock["now"] + seconds
        worker._running = True

        async def fake_sleep(delay):
            clock["now"] += delay
            if clock["now"] >= end:
                worker._running = False

        with patch("screenmind.workers.capture_worker.asyncio.sleep", side_effect=fake_sleep):
            await worker.run()

    async def test_static_screen_backs_off_to_capture_interval(self, worker, env):
        clock, _ = env
        await self._run_for(worker, clock, 600)
        # 1 save + 3 change checks, then one check per 40s ≈ 18 grabs.
        # Before the fix this was a grab every 5s (~115).
        assert worker._screen.grab.call_count <= 20
        assert worker._screen.save.call_count == 1

    async def test_duplicate_frame_writes_nothing(self, worker, env):
        await worker._capture_tick()
        await worker._capture_tick()
        assert worker._screen.grab.call_count == 2
        worker._screen.save.assert_called_once()
        assert worker._skip_count == 1

    async def test_failed_grabs_back_off(self, worker, env):
        clock, _ = env
        worker._screen.grab.return_value = None
        await self._run_for(worker, clock, 600)
        assert worker._consecutive_skips >= 3
        assert worker._screen.grab.call_count <= 20
        worker._screen.save.assert_not_called()

    async def test_window_change_wakes_idle_check(self, worker, env):
        clock, window = env
        await worker._capture_tick()  # records the current window
        worker._consecutive_skips = 3  # idle
        grabs = worker._screen.grab.call_count

        await self._run_for(worker, clock, 5)  # well under capture_interval
        assert worker._screen.grab.call_count == grabs

        window["app"], window["title"] = "Chrome", "Docs"
        await self._run_for(worker, clock, 5)
        assert worker._screen.grab.call_count == grabs + 1

    async def test_blocked_app_does_not_recheck_every_poll(self, worker, env):
        """A blocked app stops the check before it records the window — the
        switch to it must still wake only one check, not one every 5s."""
        clock, window = env
        await worker._capture_tick()
        worker._consecutive_skips = 3  # idle
        window["app"], window["title"] = "1Password", "Vault"
        tick = AsyncMock(side_effect=worker._capture_tick)
        worker._capture_tick = tick

        with patch("screenmind.workers.capture_worker.settings.blocked_apps_list", ["1password"]):
            await self._run_for(worker, clock, 30)  # under capture_interval
        assert tick.await_count == 1

    async def test_quick_stop_start_captures_right_away(self, worker, env):
        """Stop then Start Capturing while idle must not wait out the idle
        interval since the last check before capturing again."""
        clock, _ = env
        await worker._capture_tick()
        clock["now"] += 60  # last save a minute ago, screen unchanged since
        await worker._capture_tick()
        worker._consecutive_skips = 3  # idle; a check just happened
        with patch("screenmind.config.Settings.save_runtime_overrides"):
            worker.pause(source="test")
            worker.resume(source="test")
        grabs = worker._screen.grab.call_count

        await self._run_for(worker, clock, 5)  # first poll after resuming
        assert worker._screen.grab.call_count == grabs + 1

    async def test_ticking_title_waits_for_cooldown(self, worker, env):
        """A title that changes every second (timer, unread count) in the same
        app wakes a check at most every CHANGE_COOLDOWN, not every 5s poll."""
        clock, window = env
        await worker._capture_tick()
        worker._consecutive_skips = 3  # idle
        grabs = worker._screen.grab.call_count

        async def run_with_ticking_title(seconds):
            end = clock["now"] + seconds
            worker._running = True

            async def fake_sleep(delay):
                clock["now"] += delay
                window["title"] = f"main.py — {clock['now']:.1f}"
                if clock["now"] >= end:
                    worker._running = False

            with patch("screenmind.workers.capture_worker.asyncio.sleep", side_effect=fake_sleep):
                await worker.run()

        await run_with_ticking_title(35)  # under capture_interval
        # A check every 10s (3) — not one every 5s poll (7)
        assert worker._screen.grab.call_count - grabs == 3


class TestAnalysisWorkerProcess:
    """_process(): chat pre-emption, sensitive-data redaction, and when OCR runs."""

    CARD = "4111 1111 1111 1111"          # Luhn-valid test number
    KEY = "sk-abcdefghijklmnopqrstuvwxyz123456"
    OCR_BOXES = [
        {"box": [[10, 10], [300, 10], [300, 30], [10, 30]], "text": f"Card {CARD}", "conf": 0.9},
        {"box": [[10, 40], [300, 40], [300, 60], [10, 60]], "text": "password: hunter22", "conf": 0.9},
        {"box": [[10, 70], [300, 70], [300, 90], [10, 90]], "text": "Shopping cart", "conf": 0.9},
    ]

    @pytest.fixture
    def worker_settings(self):
        mock = MagicMock(
            analysis_mode="fast",
            sensitive_filter_enabled=True,
            sensitive_filter_types="credit_card,ssn,api_key,jwt,password",
            auto_bookmark=False,
            defer_analysis=False,
        )
        with patch("screenmind.workers.analysis_worker.settings", mock), \
             patch("screenmind.integrations.smart_notify.check_focus"):
            yield mock

    @pytest.fixture
    def worker(self, db, worker_settings):
        from screenmind.storage.models import ActivityRecord
        from screenmind.workers.analysis_worker import AnalysisWorker

        w = AnalysisWorker(queue=asyncio.Queue(maxsize=100), database=db)
        w._embedder_available = False
        w._dev_context = MagicMock()
        w._dev_context.is_coding_activity.return_value = False
        w._ocr = MagicMock(is_available=True)
        w._ocr.extract_text_with_boxes.return_value = (
            "\n".join(b["text"] for b in self.OCR_BOXES), [dict(b) for b in self.OCR_BOXES],
        )
        w._analyzer = MagicMock()
        w._analyzer.analyze_screenshot_fast.return_value = (ActivityRecord(
            app_name="Chrome",
            activity_category="browsing",
            activity_summary=f"Checking out with card {self.CARD}",
            detailed_context=f"Config shows api_key = {self.KEY}",
            visible_text_snippets=[f"Card {self.CARD}", "password: hunter22", "Shopping cart"],
            scene_description="A checkout page",
        ), [])
        return w

    @pytest.fixture
    def capture(self, db, tmp_path):
        from screenmind.storage.models import ScreenshotEntry

        shot = tmp_path / "shot.jpg"
        image = Image.new("RGB", (400, 200), "white")
        image.save(shot)
        activity_id = db.insert_activity(ScreenshotEntry(
            timestamp=datetime.now(), screenshot_path=str(shot),
            window_title="Checkout", detected_app_name="Chrome",
            bookmarked=False, analyzed=False,
        ))
        return CaptureResult(
            filepath=shot, timestamp=datetime.now(), window_title="Checkout",
            app_name="Chrome", image=image, activity_id=activity_id,
        )

    def _stored_text(self, db, activity_id):
        row = db.get_activity_by_id(activity_id)
        return " ".join(str(row.get(k) or "") for k in (
            "ocr_text", "ocr_boxes", "organized_text", "summary", "details",
            "visible_text", "scene_description",
        )), row

    async def test_cancelled_analysis_is_requeued_not_failed(self, worker, capture, db):
        from screenmind.engine.llm_client import InferenceCancelled

        worker._analyzer.analyze_screenshot_fast.side_effect = InferenceCancelled("chat")
        await worker._process(capture)

        assert list(worker._priority_items) == [capture]
        assert worker._errors == 0
        row = db.get_activity_by_id(capture.activity_id)
        assert row["status"] == "pending"
        assert "failed" not in (row["summary"] or "").lower()
        assert worker._analyzer.analyze_screenshot_fast.call_args.kwargs["cancellable"] is True

    async def test_priority_item_is_processed_on_next_pass(self, worker, capture, db):
        from screenmind.engine.llm_client import InferenceCancelled
        from screenmind.storage.models import ActivityRecord

        ok = (ActivityRecord(app_name="Chrome", activity_category="browsing",
                             activity_summary="Shopping", scene_description="A page"), [])
        worker._analyzer.analyze_screenshot_fast.side_effect = [InferenceCancelled("chat"), ok]
        await worker._process(capture)
        await worker._process(worker._priority_items.popleft())

        row = db.get_activity_by_id(capture.activity_id)
        assert row["status"] == "ok"
        assert row["summary"] == "Shopping"

    async def test_inference_error_marks_capture_failed(self, worker, capture, db):
        """Failed rows are what backfill retries once the server is back."""
        import httpx
        worker._analyzer.analyze_screenshot_fast.side_effect = httpx.ConnectError("refused")
        with patch("screenmind.workers.analysis_worker.asyncio.sleep", new=AsyncMock()):
            await worker._process(capture)

        row = db.get_activity_by_id(capture.activity_id)
        assert row["status"] == "failed"
        assert worker._analyzer.analyze_screenshot_fast.call_count == 3  # Worker retries
        assert worker._errors == 1

    async def test_failed_quality_retry_keeps_first_result(self, worker, capture, db):
        import httpx
        from screenmind.storage.models import ActivityRecord

        incomplete = (ActivityRecord(app_name="Chrome", activity_category="other",
                                     activity_summary="Shopping"), [])
        worker._analyzer.analyze_screenshot_fast.side_effect = [incomplete, httpx.ConnectError("refused")]
        with patch("screenmind.workers.analysis_worker.asyncio.sleep", new=AsyncMock()):
            await worker._process(capture)

        row = db.get_activity_by_id(capture.activity_id)
        assert row["status"] == "ok"
        assert row["summary"] == "Shopping"
        assert worker._analyzer.analyze_screenshot_fast.call_count == 2  # No retry storm
        assert worker._queue.qsize() == 0  # And no re-queue

    async def test_rejected_request_is_not_retried(self, worker, capture, db):
        """A 4xx (e.g. too large for the context) would fail the same way again."""
        import httpx
        request = httpx.Request("POST", "http://127.0.0.1:5809/v1/chat/completions")
        rejected = httpx.HTTPStatusError("400", request=request,
                                         response=httpx.Response(400, request=request))
        worker._analyzer.analyze_screenshot_fast.side_effect = rejected
        with patch("screenmind.workers.analysis_worker.asyncio.sleep", new=AsyncMock()):
            outcome = await worker._process(capture)

        assert outcome is Outcome.FAILED
        assert worker._analyzer.analyze_screenshot_fast.call_count == 1
        assert db.get_activity_by_id(capture.activity_id)["status"] == "failed"

    async def test_server_error_is_retried(self, worker, capture, db):
        import httpx
        request = httpx.Request("POST", "http://127.0.0.1:5809/v1/chat/completions")
        error = httpx.HTTPStatusError("503", request=request,
                                      response=httpx.Response(503, request=request))
        worker._analyzer.analyze_screenshot_fast.side_effect = error
        with patch("screenmind.workers.analysis_worker.asyncio.sleep", new=AsyncMock()):
            assert await worker._process(capture, attempts=2) is Outcome.FAILED
        assert worker._analyzer.analyze_screenshot_fast.call_count == 2

    async def test_outcomes(self, worker, capture, db):
        from screenmind.engine.llm_client import InferenceCancelled

        assert await worker._process(capture) is Outcome.OK
        worker._analyzer.analyze_screenshot_fast.side_effect = InferenceCancelled("chat")
        worker._app_cache.clear()
        assert await worker._process(capture) is Outcome.CANCELLED
        capture.filepath.unlink()
        assert await worker._process(capture) is Outcome.SKIPPED

    async def test_cancelled_quality_retry_keeps_first_result(self, worker, capture, db):
        """Chat pre-empting the optional re-ask must not throw away a usable result."""
        from screenmind.engine.llm_client import InferenceCancelled
        from screenmind.storage.models import ActivityRecord

        incomplete = (ActivityRecord(app_name="Chrome", activity_category="other",
                                     activity_summary="Shopping"), [])
        worker._analyzer.analyze_screenshot_fast.side_effect = [incomplete, InferenceCancelled("chat")]
        with patch("screenmind.workers.analysis_worker.asyncio.sleep", new=AsyncMock()):
            outcome = await worker._process(capture)

        assert outcome is Outcome.OK
        assert not worker._priority_items
        assert db.get_activity_by_id(capture.activity_id)["summary"] == "Shopping"

    async def test_card_split_across_ocr_boxes_never_stored(self, worker, capture, db):
        worker._ocr.extract_text_with_boxes.return_value = ("4111 1111\n1111 1111", [
            {"box": [[10, 10], [90, 10], [90, 30], [10, 30]], "text": "4111 1111", "conf": 0.9},
            {"box": [[100, 10], [180, 10], [180, 30], [100, 30]], "text": "1111 1111", "conf": 0.9},
        ])
        await worker._process(capture)

        stored, row = self._stored_text(db, capture.activity_id)
        assert "1111" not in row["ocr_boxes"]
        assert "1111" not in (row["organized_text"] or "")
        assert "1111" not in row["ocr_text"]

    async def test_secrets_redacted_everywhere_they_are_stored(self, worker, capture, db):
        await worker._process(capture)

        stored, row = self._stored_text(db, capture.activity_id)
        assert row["status"] == "ok"
        assert row["ocr_boxes"] and row["organized_text"]
        for secret in ("4111", "hunter22", self.KEY):
            assert secret not in stored
        assert "[REDACTED:card]" in row["ocr_boxes"]
        assert "[REDACTED:password]" in row["organized_text"]
        assert "[REDACTED:card]" in row["summary"]
        assert "[REDACTED:" in row["details"]
        # Box geometry and harmless text are kept for search highlighting
        boxes = json.loads(row["ocr_boxes"])
        assert [b["box"] for b in boxes] == [b["box"] for b in self.OCR_BOXES]
        assert boxes[2]["text"] == "Shopping cart"

    async def test_cached_minor_tier_stays_redacted(self, worker, capture, db, tmp_path):
        """The 'minor' tier reuses cached analysis with fresh OCR boxes."""
        import imagehash
        from screenmind.storage.models import ScreenshotEntry

        capture.phash = imagehash.phash(capture.image)
        await worker._process(capture)

        second_id = db.insert_activity(ScreenshotEntry(
            timestamp=datetime.now(), screenshot_path=str(capture.filepath),
            window_title="Checkout", detected_app_name="Chrome",
            bookmarked=False, analyzed=False,
        ))
        # Same window, pHash 5 bits away → "minor": OCR re-runs, Gemma doesn't
        flipped = capture.phash.hash.copy()
        flipped.flat[:5] = ~flipped.flat[:5]
        second = CaptureResult(
            filepath=capture.filepath, timestamp=datetime.now(), window_title="Checkout",
            app_name="Chrome", image=capture.image, activity_id=second_id,
            phash=imagehash.ImageHash(flipped),
        )
        await worker._process(second)

        assert worker._analyzer.analyze_screenshot_fast.call_count == 1
        stored, row = self._stored_text(db, second_id)
        assert row["analysis_method"] == "cache:minor"
        for secret in ("4111", "hunter22", self.KEY):
            assert secret not in stored

    async def test_cache_from_before_filter_was_enabled_is_not_reused(
            self, worker, capture, db, worker_settings):
        """An identical screen must not copy text cached while the filter was off."""
        import imagehash
        from screenmind.storage.models import ScreenshotEntry

        capture.phash = imagehash.phash(capture.image)
        worker_settings.sensitive_filter_enabled = False
        await worker._process(capture)

        worker_settings.sensitive_filter_enabled = True
        second_id = db.insert_activity(ScreenshotEntry(
            timestamp=datetime.now(), screenshot_path=str(capture.filepath),
            window_title="Checkout", detected_app_name="Chrome",
            bookmarked=False, analyzed=False,
        ))
        await worker._process(CaptureResult(
            filepath=capture.filepath, timestamp=datetime.now(), window_title="Checkout",
            app_name="Chrome", image=capture.image, activity_id=second_id,
            phash=capture.phash,  # Identical frame
        ))

        stored, row = self._stored_text(db, second_id)
        assert not row["analysis_method"].startswith("cache:")
        for secret in ("4111", "hunter22", self.KEY):
            assert secret not in stored

    async def test_nothing_redacted_when_filter_off(self, worker, capture, db, worker_settings):
        worker_settings.sensitive_filter_enabled = False
        await worker._process(capture)

        stored, _ = self._stored_text(db, capture.activity_id)
        assert "4111" in stored and "hunter22" in stored

    async def test_filter_error_fails_closed(self, worker, capture, db):
        with patch("screenmind.privacy.data_filter.redact_ocr_boxes", side_effect=RuntimeError("boom")):
            await worker._process(capture)

        stored, row = self._stored_text(db, capture.activity_id)
        assert row["ocr_text"] is None and row["ocr_boxes"] is None
        assert "hunter22" not in stored

    PAGE_OCR = "Page heading\nPage body text"

    def _with_a11y_text(self, worker, capture, a11y_text):
        worker._ocr.extract_text_with_boxes.return_value = (self.PAGE_OCR, [
            {"box": [[10, 10], [300, 10], [300, 30], [10, 30]], "text": "Page heading", "conf": 0.9},
            {"box": [[10, 40], [300, 40], [300, 60], [10, 60]], "text": "Page body text", "conf": 0.9},
        ])
        capture.a11y_text = a11y_text
        capture.app_name = "notepad"

    async def test_native_app_a11y_text_skips_ocr(self, worker, capture, db):
        a11y_text = ("Meeting notes for Thursday\nAgenda: budget review and hiring plan\n"
                     "Action items are listed below\nSend the draft to the team by Friday")
        assert len(a11y_text) > 100
        self._with_a11y_text(worker, capture, a11y_text)
        await worker._process(capture)

        assert worker._ocr.extract_text_with_boxes.call_count == 0
        _, row = self._stored_text(db, capture.activity_id)
        assert row["ocr_text"] == a11y_text

    async def test_repeated_lines_are_content_like_any_other(self, worker, capture, db):
        """A page may well say the same thing on every line."""
        a11y_text = "\n".join(["All work and no play makes Jack a dull boy"] * 8)
        self._with_a11y_text(worker, capture, a11y_text)
        await worker._process(capture)

        assert worker._ocr.extract_text_with_boxes.call_count == 0
        _, row = self._stored_text(db, capture.activity_id)
        assert row["ocr_text"] == a11y_text

    async def test_single_long_a11y_line_skips_ocr(self, worker, capture, db):
        a11y_text = ("The quarterly report shows steady growth in every region, "
                     "with the strongest results coming from new customers")
        assert len(a11y_text) > 100
        self._with_a11y_text(worker, capture, a11y_text)
        await worker._process(capture)

        assert worker._ocr.extract_text_with_boxes.call_count == 0
        _, row = self._stored_text(db, capture.activity_id)
        assert row["ocr_text"] == a11y_text

    # A German browser: none of the English words that give window buttons away
    GERMAN_UI = ("Nachrichten - Google Chrome\nMinimieren\nMaximieren\nSchließen\nNeuer Tab\nZurück\nVorwärts\n"
                 "Aktualisieren\nAdress- und Suchleiste\nhttps://news.example/heute\nErweiterungen")

    @pytest.mark.parametrize("app_name, partial", [("chrome", False), ("WINWORD", True)])
    async def test_ocr_runs_when_the_content_may_be_missing(self, worker, capture, db, app_name, partial):
        assert len(self.GERMAN_UI) > 100
        self._with_a11y_text(worker, capture, self.GERMAN_UI)
        capture.app_name, capture.a11y_partial = app_name, partial
        await worker._process(capture)

        _, row = self._stored_text(db, capture.activity_id)
        assert "Page body text" in row["ocr_text"] and "Neuer Tab" in row["ocr_text"]
        assert row["active_url"] == "https://news.example/heute"

    @pytest.mark.parametrize("installed", [True, False])
    async def test_a11y_text_is_kept_without_ocr_text(self, worker, capture, db, installed):
        """OCR not installed, or it found nothing."""
        self._with_a11y_text(worker, capture, self.GERMAN_UI)
        capture.a11y_partial = True
        worker._ocr.is_available = installed
        worker._ocr.extract_text_with_boxes.return_value = ("", [])
        await worker._process(capture)

        _, row = self._stored_text(db, capture.activity_id)
        assert row["ocr_text"] == self.GERMAN_UI


class TestBackfillBackoff:
    """A failing row (or a stopped llama-server) must not be retried every 2s."""

    @pytest.fixture
    def worker(self, db):
        from screenmind.workers.analysis_worker import AnalysisWorker

        w = AnalysisWorker(queue=asyncio.Queue(maxsize=100), database=db)
        w._analyzer = MagicMock()
        w._analyzer.is_available.return_value = True
        self.outcome = {"value": Outcome.FAILED}

        async def fake_process(capture, attempts=3):
            outcome = self.outcome["value"]
            if outcome in (Outcome.OK, Outcome.FAILED):  # What _process stores
                db._get_conn().execute(
                    "UPDATE activities SET status = ? WHERE id = ?",
                    (outcome.value, capture.activity_id),
                )
                db._get_conn().commit()
            return outcome
        w._process = AsyncMock(side_effect=fake_process)
        return w

    def _add_row(self, db, tmp_path, name, seconds_ago=0):
        from datetime import timedelta
        from screenmind.storage.models import ScreenshotEntry

        shot = tmp_path / f"{name}.jpg"
        Image.new("RGB", (32, 32), "white").save(shot)
        return db.insert_activity(ScreenshotEntry(
            timestamp=datetime.now() - timedelta(seconds=seconds_ago),
            screenshot_path=str(shot), window_title=name, detected_app_name="App",
            bookmarked=False, analyzed=False,
        ))

    def _processed_ids(self, worker):
        return [c.args[0].activity_id for c in worker._process.await_args_list]

    async def test_failure_backs_off(self, worker, db, tmp_path):
        self._add_row(db, tmp_path, "a")
        await worker._backfill_skipped()
        await worker._backfill_skipped()  # Within the back-off window
        assert worker._process.await_count == 1
        assert worker._backfill_backoff == 30

    async def test_backoff_doubles_and_is_capped(self, worker, db, tmp_path):
        self._add_row(db, tmp_path, "a")
        worker._analyzer.is_available.return_value = False  # Never give up the row
        delays = []
        for _ in range(7):
            worker._backfill_resume_at = 0  # Skip the wait
            await worker._backfill_skipped()
            delays.append(worker._backfill_backoff)
        assert delays == [30, 60, 120, 240, 480, 600, 600]

    async def test_row_given_up_after_repeated_failures_with_server_up(self, worker, db, tmp_path):
        older = self._add_row(db, tmp_path, "older", seconds_ago=1)
        newest = self._add_row(db, tmp_path, "newest")
        for _ in range(4):
            worker._backfill_resume_at = 0
            await worker._backfill_skipped()
        assert self._processed_ids(worker) == [newest, newest, newest, older]

    async def test_failures_while_server_down_do_not_give_up_the_row(self, worker, db, tmp_path):
        row = self._add_row(db, tmp_path, "a")
        worker._analyzer.is_available.return_value = False
        for _ in range(5):
            worker._backfill_resume_at = 0
            await worker._backfill_skipped()
        assert self._processed_ids(worker) == [row] * 5
        assert worker._backfill_failures == {}

        # Server back: the row is analyzed and the back-off resets
        self.outcome["value"] = Outcome.OK
        worker._backfill_resume_at = 0
        await worker._backfill_skipped()
        assert worker._backfill_backoff == 0

    async def test_success_resets_backoff_and_failure_count(self, worker, db, tmp_path):
        row = self._add_row(db, tmp_path, "a")
        await worker._backfill_skipped()
        assert worker._backfill_failures == {row: 1}

        self.outcome["value"] = Outcome.OK
        worker._backfill_resume_at = 0
        await worker._backfill_skipped()
        assert worker._backfill_backoff == 0
        assert worker._backfill_failures == {}
        # Immediately ready for the next row
        assert worker._backfill_resume_at <= time.monotonic()

    @pytest.mark.parametrize("earlier_status", ["pending", "skipped", "failed"])
    @pytest.mark.parametrize("outcome_name", ["CANCELLED", "REQUEUED", "SKIPPED"])
    async def test_non_failures_do_not_count(self, worker, db, tmp_path, earlier_status, outcome_name):
        """Yielding to chat is not a failure — even for a row that had
        failed before, whose stored status is still 'failed' afterwards."""
        from screenmind.storage.models import ActivityRecord

        row = self._add_row(db, tmp_path, "a")
        if earlier_status != "pending":
            db.update_activity_analysis(row, ActivityRecord(), status=earlier_status)
        self.outcome["value"] = Outcome[outcome_name]
        await worker._backfill_skipped()
        assert worker._backfill_backoff == 0
        assert worker._backfill_failures == {}
        worker._analyzer.is_available.assert_not_called()

    async def test_backfill_makes_one_attempt_and_is_marked(self, worker, db, tmp_path):
        """Back-off is the retry: the worker's own retries must not multiply it."""
        self._add_row(db, tmp_path, "a")
        await worker._backfill_skipped()
        call = worker._process.await_args
        assert call.kwargs["attempts"] == 1
        assert call.args[0].backfill is True

    async def test_giving_up_a_row_does_not_delay_the_others(self, worker, db, tmp_path):
        from screenmind.workers.analysis_worker import BACKFILL_MAX_ATTEMPTS

        older = self._add_row(db, tmp_path, "older", seconds_ago=1)
        newest = self._add_row(db, tmp_path, "newest")
        for _ in range(BACKFILL_MAX_ATTEMPTS):
            worker._backfill_resume_at = 0
            await worker._backfill_skipped()
        assert worker._backfill_backoff == 120  # Level kept, for failures that hit every row
        # Given up on newest: the very next pass goes on to older
        await worker._backfill_skipped()
        assert self._processed_ids(worker) == [newest] * BACKFILL_MAX_ATTEMPTS + [older]

    async def test_backfill_resumed_after_chat_is_recorded(self, worker, db, tmp_path):
        """A backfill pre-empted by chat finishes in the main loop: still one
        attempt, and its failure still counts and backs off."""
        row = self._add_row(db, tmp_path, "a")
        worker._ensure_embedder = MagicMock()
        worker._priority_items.append(CaptureResult(
            filepath=tmp_path / "a.jpg", timestamp=datetime.now(), window_title="a",
            app_name="App", activity_id=row, backfill=True,
        ))

        async def fail_and_stop(capture, attempts=3):
            worker._running = False  # One item, then leave the loop
            return Outcome.FAILED
        worker._process.side_effect = fail_and_stop

        await asyncio.wait_for(worker.run(), timeout=10)
        assert worker._process.await_args.kwargs["attempts"] == 1
        assert worker._backfill_failures == {row: 1}
        assert worker._backfill_backoff == 30


class TestBookmarkBlockedApps:
    """Bookmark captures (hotkey, dashboard, MCP, agents) respect blocked apps."""

    @pytest.fixture
    def worker(self, tmp_path):
        with patch("screenmind.config.Settings.save_runtime_overrides"):
            w = CaptureWorker(queue=asyncio.Queue(maxsize=100))
        w._screen = MagicMock()
        w._screen.capture.return_value = (tmp_path / "shot.jpg", Image.new("RGB", (64, 64)))
        w._a11y = MagicMock(is_available=False)
        return w

    @pytest.fixture
    def window(self):
        from screenmind.workers.capture_worker import settings as capture_settings
        window = {"app": "1Password"}
        with patch.object(capture_settings, "blocked_apps", "1Password"), \
             patch("screenmind.workers.capture_worker.get_active_app_name", side_effect=lambda: window["app"]), \
             patch("screenmind.workers.capture_worker.get_active_window_title", return_value="Vault"):
            yield window

    def test_refused_while_blocked_app_in_front(self, worker, window):
        assert worker.request_bookmark() == "blocked_app"
        assert worker._pending_bookmark is False

    def test_allowed_for_other_apps(self, worker, window):
        window["app"] = "Code"
        assert worker.request_bookmark() is None
        assert worker._pending_bookmark is True

    def test_incognito_reported_first(self, worker, window):
        worker.incognito = True
        assert worker.request_bookmark() == "incognito"

    async def test_skipped_if_blocked_app_comes_to_front_before_capture(self, worker, window):
        window["app"] = "Code"
        assert worker.request_bookmark() is None
        window["app"] = "1Password"
        await worker._do_bookmark_capture()
        worker._screen.capture.assert_not_called()
        assert worker._queue.qsize() == 0

    async def test_captured_otherwise(self, worker, window):
        window["app"] = "Code"
        await worker._do_bookmark_capture()
        worker._screen.capture.assert_called_once()
        assert worker._queue.qsize() == 1

    async def test_text_of_the_window_that_was_checked(self, worker, window):
        """Not of the one in front by the time the screenshot is saved."""
        window["app"] = "Code"
        worker._a11y = MagicMock(is_available=True)
        worker._a11y.extract_text.return_value = ("def main():", "a11y-partial")
        with patch("screenmind.workers.capture_worker.get_active_window_handle", side_effect=[42, 99]):
            await worker._do_bookmark_capture()
        worker._a11y.extract_text.assert_called_once_with(42)
        result = worker._queue.get_nowait()
        assert (result.a11y_text, result.a11y_partial) == ("def main():", True)

    async def test_no_text_if_blocked_app_comes_to_front_meanwhile(self, worker, window):
        window["app"] = "Code"
        worker._a11y = MagicMock(is_available=True)

        def read(hwnd):
            window["app"] = "1Password"
            return "all my passwords", "a11y"
        worker._a11y.extract_text.side_effect = read
        await worker._do_bookmark_capture()
        assert worker._queue.get_nowait().a11y_text is None
