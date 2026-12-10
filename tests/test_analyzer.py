"""Tests for engine/analyzer.py — response parsing logic (no Ollama needed)."""

from screenmind.engine.analyzer import GemmaAnalyzer


def test_parse_clean_json():
    analyzer = GemmaAnalyzer()
    raw = '{"app_name": "Chrome", "activity_category": "browsing", "activity_summary": "Reading docs", "detailed_context": "", "visible_text_snippets": [], "mood": "learning", "confidence": 0.9, "scene_description": ""}'
    record = analyzer._parse_response(raw)
    assert record.app_name == "Chrome"
    assert record.activity_category == "browsing"
    assert record.mood == "learning"


def test_parse_json_in_code_block():
    analyzer = GemmaAnalyzer()
    raw = '```json\n{"app_name": "VS Code", "activity_category": "coding", "activity_summary": "Editing main.py", "detailed_context": "", "visible_text_snippets": [], "mood": "productive", "confidence": 0.85, "scene_description": ""}\n```'
    record = analyzer._parse_response(raw)
    assert record.app_name == "VS Code"
    assert record.activity_category == "coding"


def test_parse_with_thinking_tags():
    analyzer = GemmaAnalyzer()
    raw = '<think>Let me analyze this screenshot...</think>{"app_name": "Slack", "activity_category": "communication", "activity_summary": "Chatting", "detailed_context": "", "visible_text_snippets": [], "mood": "collaborative", "confidence": 0.8, "scene_description": ""}'
    record = analyzer._parse_response(raw)
    assert record.app_name == "Slack"
    assert record.activity_category == "communication"


def test_parse_regex_fallback():
    analyzer = GemmaAnalyzer()
    raw = 'Here is the analysis: "app_name": "Terminal", "activity_category": "terminal", "activity_summary": "running tests"'
    record = analyzer._parse_response(raw)
    # Regex fallback should extract what it can
    assert record.confidence == 0.3  # Low confidence for regex


def test_normalize_category():
    analyzer = GemmaAnalyzer()
    from screenmind.storage.models import ActivityRecord
    # The normalize function checks if a valid category is a substring
    record = ActivityRecord(activity_category="browsing", mood="productive")
    normalized = analyzer._normalize(record)
    assert normalized.activity_category == "browsing"
    assert normalized.mood == "productive"


def test_normalize_invalid_category():
    analyzer = GemmaAnalyzer()
    from screenmind.storage.models import ActivityRecord
    record = ActivityRecord(activity_category="invalid_thing", mood="unknown_mood")
    normalized = analyzer._normalize(record)
    assert normalized.activity_category == "other"
    assert normalized.mood == "neutral"


def test_normalize_confidence_clamping():
    analyzer = GemmaAnalyzer()
    from screenmind.storage.models import ActivityRecord
    # Pydantic enforces 0-1 range, so test that normalize handles edge values
    record = ActivityRecord(confidence=1.0)
    normalized = analyzer._normalize(record)
    assert normalized.confidence == 1.0

    record = ActivityRecord(confidence=0.0)
    normalized = analyzer._normalize(record)
    assert normalized.confidence == 0.0


def _fast_messages(llm_model):
    from unittest.mock import patch
    from PIL import Image
    from screenmind.config import settings
    from screenmind.engine import analyzer as mod
    raw = '{"app_name": "Code", "activity_category": "coding", "activity_summary": "Editing", "detailed_context": "", "visible_text_snippets": [], "mood": "productive", "confidence": 0.9, "scene_description": "editor"}'
    with patch.object(mod.llm_client, "is_available", return_value=True), \
         patch.object(mod.llm_client, "chat", return_value=raw) as chat, \
         patch.object(settings, "llm_model", llm_model):
        GemmaAnalyzer().analyze_screenshot_fast(Image.new("RGB", (64, 64)))
    return chat.call_args[1]["messages"]


def test_fast_mode_keeps_think_prefill_for_llama_server():
    assert _fast_messages(None)[-1]["role"] == "assistant"


def test_fast_mode_skips_prefill_for_remote_model():
    """Remote servers such as Gemini reject a trailing assistant prefill (400)."""
    msgs = _fast_messages("gemini-4-hydrogen")
    assert msgs[-1]["role"] == "user"
    assert len(msgs) == 1
# ── Chat pre-emption ─────────────────────────────────────────────────────────

import pytest
from unittest.mock import patch
from PIL import Image

from screenmind.engine import llm_client


def _connected_analyzer():
    analyzer = GemmaAnalyzer()
    analyzer._initialized = True  # Skip the llama-server health check
    return analyzer


@pytest.mark.parametrize("method, target", [
    ("analyze_screenshot", "chat_with_images"),
    ("analyze_screenshot_balanced", "chat_with_images"),
    ("analyze_screenshot_fast", "chat"),
])
def test_cancellation_propagates_instead_of_failing(method, target):
    """A cancelled analysis must reach the worker (which re-queues it), not be
    stored as an "Analysis failed" record."""
    analyzer = _connected_analyzer()
    with patch.object(llm_client, target,
                      side_effect=llm_client.InferenceCancelled("chat")) as call:
        with pytest.raises(llm_client.InferenceCancelled):
            getattr(analyzer, method)(image=Image.new("RGB", (32, 32)), cancellable=True)
    # Fast mode must not retry once cancelled — that would take the GPU from chat
    assert call.call_count == 1
    assert call.call_args.kwargs["cancellable"] is True


@pytest.mark.parametrize("method, target", [
    ("analyze_screenshot", "chat_with_images"),
    ("analyze_screenshot_balanced", "chat_with_images"),
    ("analyze_screenshot_fast", "chat"),
])
def test_not_cancellable_by_default(method, target):
    """Re-analysis from the dashboard is user-initiated: chat must not cancel it."""
    analyzer = _connected_analyzer()
    with patch.object(llm_client, target, return_value="{}") as call:
        getattr(analyzer, method)(image=Image.new("RGB", (32, 32)))
    assert call.call_args.kwargs["cancellable"] is False


@pytest.mark.parametrize("method, target, calls", [
    ("analyze_screenshot", "chat_with_images", 1),
    ("analyze_screenshot_balanced", "chat_with_images", 1),
    ("analyze_screenshot_fast", "chat", 1),  # The worker owns retries
])
def test_inference_errors_propagate(method, target, calls):
    """Server errors reach the worker, which retries and marks the capture
    failed (so it's backfilled) instead of storing "Analysis failed" as ok."""
    import httpx
    analyzer = _connected_analyzer()
    with patch.object(llm_client, target, side_effect=httpx.ConnectError("refused")) as call:
        with pytest.raises(httpx.ConnectError):
            getattr(analyzer, method)(image=Image.new("RGB", (32, 32)))
    assert call.call_count == calls


@pytest.mark.parametrize("method, target", [
    ("analyze_screenshot", "chat_with_images"),
    ("analyze_screenshot_balanced", "chat_with_images"),
    ("analyze_screenshot_fast", "chat"),
])
def test_unparseable_output_still_returns_a_record(method, target):
    analyzer = _connected_analyzer()
    with patch.object(llm_client, target, return_value="not json at all"):
        record, regions = getattr(analyzer, method)(image=Image.new("RGB", (32, 32)), app_name_hint="Notepad")
    assert record.app_name
    assert isinstance(regions, list)


def test_fast_mode_parse_error_is_not_an_inference_error():
    """A parsing bug falls back to a record after one re-ask — it must not
    propagate into the worker's retries (which would multiply GPU calls)."""
    analyzer = _connected_analyzer()
    with patch.object(llm_client, "chat", return_value='{"app_name": "X"}') as chat,          patch.object(GemmaAnalyzer, "_safe_parse_json", side_effect=KeyError("parser bug")):
        record, regions = analyzer.analyze_screenshot_fast(image=Image.new("RGB", (32, 32)))
    assert chat.call_count == 2
    assert record.activity_summary == "Analysis failed"
