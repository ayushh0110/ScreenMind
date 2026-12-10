"""
Analysis Worker
Consumes screenshots from the capture queue, sends them to Gemma 4,
enriches with developer context and semantic embeddings, then stores everything.

Three analysis modes (configurable via settings.analysis_mode):
  - "merged" (Accurate): Single LLM call with thinking (~76s). Gemma detects
    layout regions + produces analysis in one pass. Best for complex layouts.
  - "balanced": Analysis-only LLM call with thinking (~40s) + OCR-based
    layout clustering.
  - "fast": No-thinking LLM call for analysis (~12s) + instant OCR-based
    layout clustering. 6x faster, no LLM needed for layout.

Per-app pHash cache avoids redundant processing for similar screens:
  - identical (diff <= 3): skip OCR + Gemma, reuse everything from cache
  - minor (diff 4-10, cache still fresh): reuse layout + Gemma analysis, re-run OCR
  - full (diff 11+, or stale cache): run full pipeline

Analysis requests are cancellable: chat pre-empts them, and a cancelled
capture is re-queued at the front (see llm_client.user_priority).
"""

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict, deque
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional

import httpx
from PIL import Image

from screenmind.config import settings
from screenmind.engine.analyzer import GemmaAnalyzer
from screenmind.engine.dev_context import DevContextDetector
from screenmind.engine.embedder import Embedder
from screenmind.config import is_remote_mode
from screenmind.engine.llm_client import InferenceCancelled, RemoteModelError
from screenmind.engine.ocr import OCRExtractor
from screenmind.privacy.data_filter import (
    active_redaction_types, redact_analysis, redact_extracted, redact_text,
)
from screenmind.storage.database import Database
from screenmind.storage.models import ScreenshotEntry, ActivityRecord
from screenmind.workers.capture_worker import CaptureResult

logger = logging.getLogger("screenmind.workers.analysis_worker")

# Regex for extracting URLs from OCR/A11y text
_URL_RE = re.compile(
    r'https?://[^\s<>"\']+'   # Standard http(s) URLs
    r'|(?<![\w@./])'
    r'(?:www\.)[^\s<>"\']+'    # www. prefixed URLs
    , re.IGNORECASE
)
# Only live captures drive notifications about what the user is doing now
FOCUS_CHECK_MAX_AGE_SECONDS = 180

# Backfill back-off: after a failed backfill, wait before the next one
# (doubling up to the max, reset by a success). A row that fails this many
# times while llama-server is reachable is left alone until restart; failures
# while the server is down don't count, so those rows are analyzed once it's back.
BACKFILL_BACKOFF_START = 30
BACKFILL_BACKOFF_MAX = 600
BACKFILL_MAX_ATTEMPTS = 3

# Live captures get this many analysis attempts. Backfill makes one attempt
# per pass: its own back-off is the retry, so the two don't multiply.
ANALYSIS_ATTEMPTS = 3


class Outcome(str, Enum):
    """What _process() did with a capture."""
    OK = "ok"                # Analysis stored
    FAILED = "failed"        # Stored as failed (backfill retries it later)
    CANCELLED = "cancelled"  # Yielded to chat, re-queued at the front
    REQUEUED = "requeued"    # Out of memory, put back in the queue
    SKIPPED = "skipped"      # Screenshot or row deleted meanwhile


def _is_retryable(error: Exception) -> bool:
    """Connection problems and server errors may pass. A request the server
    rejects (4xx, e.g. too large for the context) would fail the same way."""
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        return code >= 500 or code in (408, 429)
    return True


# Common noise URLs that aren't the "active page"
_URL_NOISE = {'http://localhost', 'http://127.0.0.1', 'https://fonts.googleapis.com',
              'https://cdn.', 'http://schemas.', 'chrome-extension://'}


def _extract_url(text: str) -> str | None:
    """Extract the most likely active-page URL from OCR/A11y text.

    Strategy: find all URLs, filter noise, pick the first "real" one.
    Address bar text usually appears near the top of OCR output.
    """
    urls = _extract_all_urls(text)
    return urls[0] if urls else None


def _extract_all_urls(text: str) -> list[str]:
    """Extract all unique, non-noise URLs from OCR/A11y text."""
    if not text:
        return []
    matches = _URL_RE.findall(text)
    seen = set()
    result = []
    for url in matches:
        url = url.rstrip('.,;:)]\'"')  # Strip trailing punctuation
        if len(url) < 10:
            continue
        if any(url.startswith(n) for n in _URL_NOISE):
            continue
        if url.lower() not in seen:
            seen.add(url.lower())
            result.append(url)
    return result


class AnalysisWorker:
    """
    Background worker that processes queued screenshots through the full pipeline:
    1. OCR text extraction (fast, feeds into Gemma as context)
    2. Gemma 4 analysis (merged or fast mode) + Layout detection (Gemma or OCR clustering)
    3. Developer context enrichment (git integration)
    4. Semantic embedding generation
    5. Database storage
    """

    _APP_CACHE_MAX = 30  # Max entries in per-app LRU cache

    def __init__(self, queue: asyncio.Queue, database: Database):
        self._queue = queue
        self._db = database
        self._analyzer = GemmaAnalyzer()
        self._dev_context = DevContextDetector()
        self._ocr = OCRExtractor()
        self._embedder: Optional[Embedder] = None
        self._running = False
        self._processed = 0
        self._errors = 0
        # Remote mode: backfill only rows captured after this process started
        # (earlier ones were captured under the local-only promise), and never
        # while incognito. capture_worker is injected by main.
        self._started_at = datetime.now()
        self.capture_worker = None

        # Lazy-init embedder (large model download on first use)
        self._embedder_available = True

        # Per-app analysis cache: (app_name, title) -> cached results
        # Avoids redundant Gemma calls for identical/similar screens
        self._app_cache: OrderedDict = OrderedDict()
        self._cache_hits = 0
        self._cache_skips = 0

        # Priority re-queue: items cancelled by chat pre-emption go here
        # and are processed BEFORE new queue items (front-of-queue behavior)
        self._priority_items: deque = deque()

        # Backfill back-off (see BACKFILL_* above)
        self._backfill_failures: dict = {}  # activity_id -> failures with server up
        self._backfill_backoff = 0.0
        self._backfill_resume_at = 0.0  # time.monotonic()

    def _ensure_embedder(self):
        """Lazy-load the embedding model."""
        if self._embedder is None and self._embedder_available:
            try:
                self._embedder = Embedder()
                self._embedder._ensure_model()  # Pre-load
            except Exception as e:
                logger.warning(f"Embedder unavailable: {e}")
                self._embedder_available = False

    async def run(self):
        """Main processing loop."""
        self._running = True

        # Pre-load embedder in background
        await asyncio.get_event_loop().run_in_executor(None, self._ensure_embedder)

        logger.info("Started. Waiting for screenshots...")
        self._last_queue_log = 0  # Track periodic queue depth logging

        # Startup scan: count unanalyzed entries from previous session
        try:
            conn = self._db._get_conn()
            pending = conn.execute(
                "SELECT COUNT(*) FROM activities WHERE status IN ('pending', 'skipped', 'failed') AND DATE(timestamp) = DATE('now', 'localtime')"
            ).fetchone()[0]
            if pending:
                logger.info(f"Found {pending} unanalyzed entries — will backfill during idle")
        except Exception:
            pass

        while self._running:
            try:
                from_priority = False
                try:
                    # Priority items first (re-queued after chat pre-emption)
                    if self._priority_items:
                        capture: CaptureResult = self._priority_items.popleft()
                        from_priority = True
                        logger.info(f"Resuming priority item ({len(self._priority_items)} remaining)")
                    else:
                        capture: CaptureResult = await asyncio.wait_for(
                            self._queue.get(), timeout=2.0
                        )
                except asyncio.TimeoutError:
                    # Queue empty — check for skipped entries to backfill
                    if self._queue.qsize() == 0:
                        await self._backfill_skipped()
                    # Log queue depth every 60s so user knows items are pending
                    qsize = self._queue.qsize()
                    now = time.time()
                    if qsize > 0 and now - self._last_queue_log > 60:
                        logger.info(f"Queue: {qsize} screenshots pending")
                        self._last_queue_log = now
                    continue

                # Deferred analysis: wait until idle (60s no new items)
                if settings.defer_analysis:
                    while True:
                        try:
                            next_item = await asyncio.wait_for(
                                self._queue.get(), timeout=60.0
                            )
                            # Got another item before idle timeout — keep the latest
                            capture = next_item
                        except asyncio.TimeoutError:
                            # 60s idle — time to process
                            break

                # Time-based staleness skip: don't analyze captures > 3 min old
                # (they're stale — user has moved on). Bookmarks always analyzed.
                # Priority items bypass this — they were mid-analysis before chat pre-empted.
                age_seconds = (datetime.now() - capture.timestamp).total_seconds()
                if age_seconds > 180 and not capture.bookmarked and not from_priority:
                    if capture.activity_id:
                        self._db.update_activity_analysis(
                            activity_id=capture.activity_id,
                            analysis=ActivityRecord(
                                app_name=capture.app_name or "unknown",
                                activity_category="other",
                                activity_summary="Skipped (analysis backlog)",
                                confidence=0.0,
                            ),
                            analysis_method="skipped",
                            status="skipped",
                        )
                    self._cache_skips += 1
                    self._queue.task_done()
                    logger.debug(f"Skipped stale capture ({age_seconds:.0f}s old)")
                    continue

                if capture.backfill:
                    # A backfill pre-empted by chat comes back here: still
                    # one attempt, and the same bookkeeping as in backfill
                    outcome = await self._process(capture, attempts=1)
                    await self._backfill_done(capture.activity_id, outcome)
                else:
                    await self._process(capture)
                if not from_priority:
                    self._queue.task_done()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Unexpected error: {e}")
                self._errors += 1

    async def _process(self, capture: CaptureResult, attempts: int = ANALYSIS_ATTEMPTS) -> Outcome:
        """Process a single screenshot through the full pipeline.

        attempts: how many times to try the Gemma call on a retryable error.
        """
        start = time.time()

        # Guard: skip if screenshot was deleted (user cleared timeline mid-queue)
        if capture.filepath and not capture.filepath.exists():
            logger.debug(f"Skipping — screenshot deleted: {capture.filepath.name}")
            return Outcome.SKIPPED

        # Guard: skip if DB row was deleted (user cleared timeline after capture)
        if capture.activity_id:
            row_exists = self._db._get_conn().execute(
                "SELECT 1 FROM activities WHERE id = ?", (capture.activity_id,)
            ).fetchone()
            if not row_exists:
                logger.debug(f"Skipping — activity #{capture.activity_id} deleted from DB")
                return Outcome.SKIPPED

        # Use existing DB entry (inserted by CaptureWorker for instant timeline display)
        # or create one if not present (backward compat)
        if capture.activity_id:
            activity_id = capture.activity_id
        else:
            entry = ScreenshotEntry(
                timestamp=capture.timestamp,
                screenshot_path=str(capture.filepath),
                window_title=capture.window_title,
                detected_app_name=capture.app_name,
                bookmarked=capture.bookmarked,
                analyzed=False,
            )
            activity_id = self._db.insert_activity(entry)

        try:
            logger.info(f"Processing #{activity_id} ({capture.app_name or 'unknown'})...")

            # 2. Per-app cache check — skip OCR + Gemma for identical screens
            #    Compare pHash against last analyzed frame for same (app, title).
            cache_key = (capture.app_name or "unknown", (capture.window_title or "")[:100])
            cached = self._app_cache.get(cache_key)
            redact_types = active_redaction_types(settings)
            if cached and cached.get("redact_types") != redact_types:
                # Cached under different filter settings (e.g. the filter was
                # just turned on) — don't reuse its text
                cached = None
            tier = "full"  # default: full Gemma call

            if cached and capture.phash and not capture.bookmarked:
                phash_diff = capture.phash - cached["phash"]
                cache_age = time.time() - cached["timestamp"]

                # Communication apps change content faster — shorter stale window
                _app_lower = (capture.app_name or "").lower()
                _is_comms = any(c in _app_lower for c in ("discord", "slack", "teams", "whatsapp", "telegram", "gmail", "outlook", "mail"))
                stale_limit = 240 if _is_comms else 420  # 4min comms, 7min others

                if phash_diff <= 3:
                    tier = "identical"
                elif phash_diff <= 10 and cache_age < stale_limit:
                    tier = "minor"
                # else: 11+ or stale -> full pipeline

            # --- Tier "identical": copy everything from cache, skip OCR entirely ---
            if tier == "identical":
                active_url = cached.get("active_url")
                method_label = "backfill:cache:identical" if capture.backfill else "cache:identical"
                self._db.update_activity_analysis(
                    activity_id=activity_id,
                    analysis=cached["analysis"],
                    embedding=cached.get("embedding"),
                    ocr_text=cached.get("ocr_text"),
                    ocr_boxes=cached.get("ocr_boxes_json"),
                    organized_text=cached.get("organized_text"),
                    analysis_method=method_label,
                    active_url=active_url,
                )
                self._cache_hits += 1
                self._check_focus(capture, cached["analysis"].activity_category)
                elapsed = time.time() - start
                self._processed += 1
                logger.info(f"#{self._processed} in {elapsed:.1f}s: "
                      f"{cached['analysis'].app_name} ({cached['analysis'].activity_category}) "
                      f"[cache: identical]")
                return Outcome.OK

            # 3. Text extraction (only for minor/full tiers)
            ocr_text = None
            ocr_boxes = None
            ocr_boxes_json = None
            text_method = "none"

            # 3a. Use a11y text captured at screenshot time (correct window)
            a11y_text = capture.a11y_text

            # Detect if a11y text is just window chrome (buttons, menus, tabs)
            # vs actual app content. Window chrome contains these telltale elements
            # that every windowed app exposes to the accessibility tree.
            CHROME_MARKERS = [
                'minimize', 'maximize', 'restore', 'close',
                'tab bar', 'app bar', 'address and search bar',
                'has access to this site', 'no access needed',
                'memory usage', 'sleeping', 'extensions',
            ]
            a11y_is_content = False
            if a11y_text and len(a11y_text.strip()) > 100:
                a11y_lower = a11y_text.lower()
                chrome_hits = sum(1 for m in CHROME_MARKERS if m in a11y_lower)
                # 3+ chrome markers = it's window UI, not app content
                a11y_is_content = chrome_hits < 3

            if a11y_text and a11y_is_content:
                # A11y has real content (native apps like Notepad, File Explorer)
                # Skip OCR — a11y is more accurate and faster
                ocr_text = a11y_text
                text_method = "a11y"
            elif a11y_text and len(a11y_text.strip()) > 20:
                # A11y got some text but it's chrome — keep for metadata, will use OCR as primary
                text_method = "a11y"

            # 3b. OCR — runs when a11y text is chrome-only or insufficient
            needs_ocr = not a11y_is_content or text_method == "none"
            if needs_ocr and self._ocr.is_available:
                ocr_raw, ocr_boxes = await asyncio.get_event_loop().run_in_executor(
                    None, lambda: self._ocr.extract_text_with_boxes(capture.image)
                )

                if ocr_raw:
                    if a11y_is_content and ocr_text:
                        # A11y has real content — merge OCR extras (rare path)
                        a11y_lower = ocr_text.lower()
                        ocr_extras = []
                        for line in ocr_raw.split('\n'):
                            line_stripped = line.strip()
                            if line_stripped and len(line_stripped) > 3 and line_stripped.lower() not in a11y_lower:
                                ocr_extras.append(line_stripped)
                        if ocr_extras:
                            ocr_text += '\n--- (from image OCR) ---\n' + '\n'.join(ocr_extras)
                            text_method = "a11y+ocr"
                    else:
                        # A11y is chrome or empty — OCR is the primary source
                        # Prepend a11y chrome for metadata (window title, URL)
                        if a11y_text:
                            ocr_text = a11y_text + '\n--- (from image OCR) ---\n' + ocr_raw
                            text_method = "a11y+ocr"
                        else:
                            ocr_text = ocr_raw
                            text_method = "ocr"

            # 3c. Sensitive data filter — redact before AI + storage. The OCR
            #     boxes are stored too (search highlighting) and organized_text
            #     is built from them, so they're redacted as well.
            if redact_types is not None:
                ocr_text, ocr_boxes = redact_extracted(ocr_text, ocr_boxes, redact_types)
            if ocr_boxes:
                ocr_boxes_json = json.dumps(ocr_boxes)

            # 3d. Extract URLs from text (for Gemma hint + DB storage)
            found_urls = _extract_all_urls(ocr_text)
            active_url = found_urls[0] if found_urls else None

            # --- Tier "minor": run OCR (already done above), reuse Gemma + layout ---
            if tier == "minor":
                analysis = cached["analysis"]
                layout_regions = cached["regions"]

                # Rebuild organized text with NEW OCR boxes + CACHED layout regions
                organized_text = None
                if layout_regions and ocr_boxes:
                    try:
                        from screenmind.engine.layout_analyzer import organize_ocr_text
                        screen_w, screen_h = capture.image.size
                        organized_text = organize_ocr_text(ocr_boxes, layout_regions, screen_w, screen_h)
                        if organized_text:
                            text_method += "+layout"
                    except Exception as e:
                        logger.debug(f"Text organization failed (non-fatal): {e}")

                self._cache_hits += 1
                tier_label = "cache: minor"
                logger.info(f"Processing #{activity_id} [{tier_label}] ...")
                # Falls through to: dev_context -> embedding -> DB update -> auto-bookmark
            else:
                # --- Tier "full": run Gemma analysis + layout detection ---
                tier_label = "full"

                async def _run_analysis(max_attempts, requeue_on_oom=True):
                    """Gemma 4 analysis + layout with smart OOM retry."""
                    OOM_KEYWORDS = {"memory", "oom", "resource", "allocat", "failed to load"}
                    _MODE_MAP = {
                        "fast": self._analyzer.analyze_screenshot_fast,
                        "balanced": self._analyzer.analyze_screenshot_balanced,
                        "merged": self._analyzer.analyze_screenshot,
                    }
                    analyze_fn = _MODE_MAP.get(settings.analysis_mode, self._analyzer.analyze_screenshot_fast)
                    for attempt in range(max_attempts):
                        try:
                            return await asyncio.get_event_loop().run_in_executor(
                                None,
                                lambda: analyze_fn(
                                    image=capture.image,
                                    window_title=capture.window_title,
                                    app_name_hint=capture.app_name,
                                    ocr_text=ocr_text,
                                    active_urls=found_urls,
                                    cancellable=True,  # Chat may pre-empt
                                ),
                            )
                        except (InferenceCancelled, RemoteModelError):
                            # Cancel: re-queue. Remote error: llm_client already
                            # retried; the row is stored as failed for backfill.
                            raise
                        except Exception as e:
                            if not _is_retryable(e):
                                raise  # Would fail the same way again
                            err_msg = str(e).lower()
                            is_oom = any(kw in err_msg for kw in OOM_KEYWORDS)
                            if attempt < max_attempts - 1:
                                wait = 15 * (attempt + 1) if is_oom else 2 ** (attempt + 1)
                                kind = "OOM" if is_oom else "Error"
                                logger.warning(f"{kind} (attempt {attempt + 1}), retry in {wait}s: {e}", exc_info=is_oom)
                                await asyncio.sleep(wait)
                            else:
                                if requeue_on_oom and capture.oom_requeues < 2 and is_oom:
                                    capture.oom_requeues += 1
                                    await self._queue.put(capture)
                                    logger.warning(f"Re-queued (attempt {capture.oom_requeues}/2): {e}", exc_info=True)
                                    return None
                                raise

                result = await _run_analysis(attempts)

                if result is None:
                    return Outcome.REQUEUED

                analysis, layout_regions = result

                # ── Quality gate: retry once if critical fields are missing ──
                _missing = []
                if not analysis.activity_summary:
                    _missing.append("summary")
                if not analysis.scene_description:
                    _missing.append("scene_description")
                if not analysis.activity_category or analysis.activity_category == "other":
                    _missing.append("category")

                if _missing and not capture.quality_retried:
                    capture.quality_retried = True
                    logger.debug(f"Missing fields ({', '.join(_missing)}) — retrying analysis...")
                    await asyncio.sleep(1)
                    # One attempt, no re-queue. If it fails or chat pre-empts
                    # it, keep the (incomplete but usable) first result.
                    try:
                        retry_result = await _run_analysis(1, requeue_on_oom=False)
                    except InferenceCancelled:
                        logger.debug("Quality retry yielded to chat — keeping original")
                        retry_result = None
                    except Exception as e:
                        logger.debug(f"Quality retry failed — keeping original: {e}")
                        retry_result = None
                    if retry_result:
                        retry_analysis, retry_regions = retry_result
                        # Take retry if it filled more fields
                        retry_missing = []
                        if not retry_analysis.activity_summary:
                            retry_missing.append("summary")
                        if not retry_analysis.scene_description:
                            retry_missing.append("scene_description")
                        if len(retry_missing) < len(_missing):
                            analysis, layout_regions = retry_analysis, retry_regions
                            logger.debug(f"Retry filled: {set(_missing) - set(retry_missing)}")
                        else:
                            logger.debug(f"Retry didn't improve — keeping original")

                # Organize text using layout regions + OCR boxes (geometry only, no LLM)
                organized_text = None
                if ocr_boxes:
                    try:
                        from screenmind.engine.layout_analyzer import organize_ocr_text, cluster_ocr_layout
                        screen_w, screen_h = capture.image.size
                        # Use Gemma regions if available, otherwise OCR clustering
                        regions = layout_regions if layout_regions else cluster_ocr_layout(ocr_boxes, screen_w, screen_h)
                        organized_text = organize_ocr_text(ocr_boxes, regions, screen_w, screen_h)
                        if organized_text:
                            logger.debug(f"Organized text: {len(organized_text)} chars ({len(regions)} regions)")
                            text_method += "+layout"
                    except Exception as e:
                        logger.debug(f"Text organization failed (non-fatal): {e}")

            if redact_types is not None:
                analysis = redact_analysis(analysis, redact_types)
                # Built from boxes that are already redacted (split secrets
                # included); this pass is a backstop for the joined text
                if organized_text:
                    organized_text = redact_text(organized_text, redact_types)

            # 4+5. Developer context + Semantic embedding — run in parallel
            #       Both are independent CPU tasks, no shared state.
            loop = asyncio.get_event_loop()

            async def _get_dev_context():
                if self._dev_context.is_coding_activity(
                    category=analysis.activity_category,
                    app_name=capture.app_name,
                    window_title=capture.window_title,
                ):
                    return await loop.run_in_executor(
                        None,
                        lambda: self._dev_context.get_context(
                            window_title=capture.window_title,
                            visible_text=analysis.visible_text_snippets,
                        ),
                    )
                return None

            async def _get_embedding():
                if self._embedder and self._embedder_available:
                    try:
                        return await loop.run_in_executor(
                            None,
                            lambda: self._embedder.embed_activity(
                                summary=analysis.activity_summary,
                                details=analysis.detailed_context,
                                visible_text=analysis.visible_text_snippets,
                                app_name=analysis.app_name,
                                category=analysis.activity_category,
                                scene_description=analysis.scene_description,
                            ),
                        )
                    except Exception as e:
                        logger.debug(f"Embedding failed: {e}")
                return None

            dev_ctx, embedding = await asyncio.gather(
                _get_dev_context(), _get_embedding()
            )

            # 6. Update DB with all results
            analysis_label = f"cache:minor" if tier == "minor" else f"full:{settings.analysis_mode}"
            if capture.backfill:
                analysis_label = f"backfill:{analysis_label}"
            self._db.update_activity_analysis(
                activity_id=activity_id,
                analysis=analysis,
                embedding=embedding,
                ocr_text=ocr_text,
                ocr_boxes=ocr_boxes_json,
                organized_text=organized_text,
                analysis_method=analysis_label,
                active_url=active_url,
            )

            # 7. Update per-app cache (for both "full" and "minor" tiers)
            if capture.phash:
                self._app_cache[cache_key] = {
                    "phash": capture.phash,
                    "analysis": analysis,
                    "regions": layout_regions if tier == "full" else cached.get("regions", []),
                    "ocr_text": ocr_text,
                    "ocr_boxes_json": ocr_boxes_json,
                    "organized_text": organized_text,
                    "embedding": embedding,
                    "active_url": active_url,
                    "timestamp": cached["timestamp"] if tier == "minor" else time.time(),
                    "redact_types": redact_types,
                }
                # LRU eviction
                if len(self._app_cache) > self._APP_CACHE_MAX:
                    self._app_cache.popitem(last=False)

            # 8. Store dev context if present
            if dev_ctx:
                self._db.insert_dev_context(activity_id, dev_ctx)

            # 8b. Focus-streak notification (needs the analyzed category)
            self._check_focus(capture, analysis.activity_category)

            # 9. Auto-bookmark important moments
            if settings.auto_bookmark and not capture.bookmarked:
                keywords = [k.strip().lower() for k in settings.auto_bookmark_keywords.split(",") if k.strip()]
                searchable = (
                    (organized_text or "") + " " +
                    (analysis.activity_summary or "") + " " +
                    (analysis.detailed_context or "")
                ).lower()
                for kw in keywords:
                    if kw in searchable:
                        self._db._get_conn().execute(
                            "UPDATE activities SET bookmarked = 1 WHERE id = ?", (activity_id,)
                        )
                        self._db._get_conn().commit()
                        logger.info(f"Bookmarked #{activity_id} (matched: '{kw}')")
                        # Fire webhook
                        try:
                            from screenmind.integrations.webhooks import fire_all
                            fire_all("bookmark", {
                                "activity_id": activity_id,
                                "timestamp": str(capture.timestamp),
                                "app_name": analysis.app_name,
                                "summary": analysis.activity_summary,
                                "keyword": kw,
                                "auto": True,
                            })
                        except Exception:
                            pass
                        break

            elapsed = time.time() - start
            self._processed += 1

            # Log with context
            text_len = len(ocr_text) if ocr_text else 0
            parts = [
                f"#{self._processed} in {elapsed:.1f}s:",
                f"{analysis.app_name} ({analysis.activity_category})",
                f"-- {analysis.activity_summary[:50]}",
                f"[text: {text_len} chars via {text_method}]",
                f"[{tier_label}]",
            ]
            if dev_ctx:
                parts.append(f"[git] {dev_ctx.repo_name}/{dev_ctx.branch}")
            if capture.bookmarked:
                parts.append("[*]")

            logger.info(" ".join(parts))
            return Outcome.OK

        except InferenceCancelled:
            # Chat pre-empted this analysis (or the app is shutting down) —
            # re-queue at front, not an error
            elapsed = time.time() - start
            self._priority_items.append(capture)
            logger.info(f"Analysis cancelled after {elapsed:.1f}s (chat priority or shutdown), "
                        f"re-queued at front (priority: {len(self._priority_items)})")
            return Outcome.CANCELLED

        except Exception as e:
            elapsed = time.time() - start
            self._errors += 1
            logger.error(f"Failed after {elapsed:.1f}s: {e}")

            self._db.update_activity_analysis(
                activity_id=activity_id,
                analysis=ActivityRecord(
                    app_name=capture.app_name or "unknown",
                    activity_category="other",
                    activity_summary=f"Analysis failed: {str(e)[:100]}",
                    confidence=0.0,
                ),
                status="failed",
            )
            return Outcome.FAILED

    def _check_focus(self, capture: CaptureResult, category: str):
        """Run the focus-streak notification for a freshly analyzed capture."""
        if capture.backfill:
            return
        if (datetime.now() - capture.timestamp).total_seconds() > FOCUS_CHECK_MAX_AGE_SECONDS:
            return
        try:
            from screenmind.integrations.smart_notify import check_focus
            check_focus(capture.app_name or "", category)
        except Exception as e:
            logger.debug(f"Focus check failed: {e}")

    async def _backfill_skipped(self):
        """Re-analyze one unanalyzed or skipped entry when idle.
        Catches: entries from crashes (analyzed=0) + stale skips.
        """
        if time.monotonic() < self._backfill_resume_at:
            return  # Backing off after a failure
        remote = is_remote_mode(settings)
        if remote:
            if self.capture_worker is not None and getattr(self.capture_worker, "incognito", False):
                return  # incognito: no data leaves the machine
            from screenmind.engine import model_manager
            if not model_manager.is_server_running():
                return  # endpoint down, key rejected or rate limited: don't spin
        try:
            conn = self._db._get_conn()
            given_up = {aid for aid, n in self._backfill_failures.items()
                        if n >= BACKFILL_MAX_ATTEMPTS}
            since_sql, params = "", ()
            if remote:
                since_sql = " AND timestamp >= ?"
                params = (self._started_at.isoformat(),)
            rows = conn.execute(
                f"""SELECT id, screenshot_path, window_title, detected_app, ocr_text, ocr_boxes
                   FROM activities
                   WHERE status IN ('pending', 'skipped', 'failed')
                     AND DATE(timestamp) = DATE('now', 'localtime'){since_sql}
                   ORDER BY timestamp DESC LIMIT ?""",
                params + (len(given_up) + 1,),
            ).fetchall()
            row = next((r for r in rows if r[0] not in given_up), None)

            if not row:
                return  # No skipped entries — nothing to backfill

            activity_id, ss_path, window_title, app_name, ocr_text, ocr_boxes_raw = row

            # Check screenshot still exists on disk
            if not ss_path or not Path(ss_path).exists():
                # Screenshot deleted — mark as permanently unprocessable
                conn.execute(
                    "UPDATE activities SET analyzed = 1, status = 'dead', summary = 'Skipped (screenshot deleted)' WHERE id = ?",
                    (activity_id,),
                )
                conn.commit()
                return

            # Abort if fresh captures arrived
            if self._queue.qsize() > 0:
                return

            logger.info(f"Backfilling #{activity_id} ({app_name})...")

            # Load image and create a minimal CaptureResult
            try:
                from screenmind.privacy.encryption import open_image
                img = open_image(ss_path)
                img.load()  # Force full decode — catches truncated files
            except Exception as img_err:
                # Corrupt/truncated screenshot — mark as permanently failed
                logger.warning(f"Backfill #{activity_id}: corrupt image, skipping permanently ({img_err})")
                conn.execute(
                    "UPDATE activities SET analyzed = 1, status = 'dead', summary = 'Skipped (corrupt screenshot)' WHERE id = ?",
                    (activity_id,),
                )
                conn.commit()
                return

            import imagehash
            phash = imagehash.phash(img)

            capture = CaptureResult(
                filepath=Path(ss_path),
                timestamp=datetime.now(),  # Use now — it's no longer stale
                window_title=window_title,
                app_name=app_name,
                bookmarked=False,
                image=img,
                activity_id=activity_id,
                a11y_text=None,
                phash=phash,
                backfill=True,
            )

            # One attempt per pass: the back-off below is the retry
            outcome = await self._process(capture, attempts=1)
            await self._backfill_done(activity_id, outcome)

        except Exception as e:
            logger.error(f"Backfill error: {e}")

    async def _backfill_done(self, activity_id: int, outcome: Outcome):
        """Record how a backfill attempt went, wherever it ran (one pre-empted
        by chat finishes later in the main loop)."""
        if outcome is Outcome.FAILED:
            await self._backfill_failed(activity_id)
        elif outcome is Outcome.OK:
            self._backfill_failures.pop(activity_id, None)
            self._backfill_backoff = 0.0
            logger.info(f"Backfill #{activity_id} complete")
        # CANCELLED (yielded to chat), REQUEUED or SKIPPED: not a failure

    async def _backfill_failed(self, activity_id: int):
        """Back off after a failed backfill so a failing row (or a stopped
        llama-server) isn't retried every idle tick."""
        try:
            server_up = await asyncio.get_event_loop().run_in_executor(
                None, self._analyzer.is_available
            )
        except Exception:
            server_up = False
        gave_up = False
        if server_up:
            attempts = self._backfill_failures.get(activity_id, 0) + 1
            self._backfill_failures[activity_id] = attempts
            gave_up = attempts >= BACKFILL_MAX_ATTEMPTS
        # Doubled even when giving up on the row, so failures that hit every
        # row still slow backfill down
        self._backfill_backoff = min(
            max(self._backfill_backoff * 2, BACKFILL_BACKOFF_START), BACKFILL_BACKOFF_MAX
        )
        if gave_up:
            # Done with this row: the other rows needn't wait for it
            self._backfill_resume_at = 0.0
            logger.warning(f"Backfill #{activity_id} failed {BACKFILL_MAX_ATTEMPTS} times — "
                           f"not retrying it until restart")
            return
        self._backfill_resume_at = time.monotonic() + self._backfill_backoff
        logger.info(f"Backfill #{activity_id} failed"
                    f"{'' if server_up else ' (llama-server unreachable)'} — "
                    f"next backfill in {self._backfill_backoff:.0f}s")

    def stop(self):
        self._running = False
        logger.info(
            f"Stopped. "
            f"Processed: {self._processed}, Errors: {self._errors}"
        )

    def flush_queue(self):
        """Drop all pending analysis: the queue and captures re-queued after
        chat pre-empted them. Called when user clears timeline to prevent
        stale items from blocking fresh captures.
        """
        flushed = len(self._priority_items)
        self._priority_items.clear()
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
                self._queue.task_done()
                flushed += 1
            except Exception:
                break
        if flushed:
            logger.debug(f"Flushed {flushed} queued items")

    @property
    def stats(self) -> dict:
        return {
            "running": self._running,
            "processed": self._processed,
            "errors": self._errors,
            "queue_size": self._queue.qsize(),
            "embedder_available": self._embedder_available,
            "cache_hits": self._cache_hits,
            "cache_skips": self._cache_skips,
            "cache_size": len(self._app_cache),
        }
