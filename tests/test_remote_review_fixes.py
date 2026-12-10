"""Regression tests for the remote-endpoint review findings.

No network: every httpx call is mocked, and hosts end in .invalid.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import ValidationError

import screenmind.engine.llm_client as llm
from screenmind.config import Settings, settings
from screenmind.engine import model_manager

_GW = "https://remote-gateway.invalid/v1"
_STATIC = Path(__file__).resolve().parent.parent / "screenmind" / "api" / "static"


def _resp(status, body=None, headers=None, text=None):
    req = httpx.Request("POST", _GW + "/chat/completions")
    if text is not None:
        return httpx.Response(status, text=text, headers=headers, request=req)
    return httpx.Response(status, json=body if body is not None else {}, headers=headers, request=req)


def _ok(content="hi", finish="stop"):
    return _resp(200, {"choices": [{"message": {"content": content}, "finish_reason": finish}]})


@pytest.fixture
def remote(monkeypatch):
    monkeypatch.setattr(settings, "gemma_mode", "remote")
    monkeypatch.setattr(settings, "remote_base_url", _GW)
    monkeypatch.setattr(settings, "remote_api_key", "sk-test")
    monkeypatch.setattr(settings, "google_api_key", None)
    monkeypatch.setattr(settings, "remote_model", "gemini-4-neon")
    monkeypatch.setattr(settings, "remote_reasoning_effort", None)
    monkeypatch.setattr(settings, "remote_vision", True)
    monkeypatch.setattr(model_manager, "_remote_status", "unknown")
    monkeypatch.setattr(model_manager, "_remote_reason", "")
    monkeypatch.setattr(model_manager, "_remote_noted_at", 0.0)
    monkeypatch.setattr(llm, "_backoff_wait", lambda s: False)
    return settings


# ── 1/8: GOOGLE_API_KEY only goes to Google ─────────────────────────────

class TestKeyScope:
    def _s(self, **kw):
        return Settings(_env_file=None, data_dir="/tmp/test", gemma_mode="remote", **kw)

    def test_google_key_not_sent_to_other_host(self):
        s = self._s(remote_base_url="https://third-party-gw.invalid/v1", google_api_key="AIza-google-only")
        assert s.remote_key is None

    def test_google_key_used_for_gemini(self):
        assert self._s(google_api_key="AIza-g").remote_key == "AIza-g"
        s = self._s(remote_base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                    google_api_key="AIza-g")
        assert s.remote_key == "AIza-g"

    def test_remote_key_always_wins(self):
        s = self._s(remote_base_url="https://gw.invalid/v1", remote_api_key="sk-a", google_api_key="AIza-b")
        assert s.remote_key == "sk-a"

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_no_authorization_header_to_custom_host(self, mock_client_cls, remote, monkeypatch):
        monkeypatch.setattr(settings, "remote_api_key", None)
        monkeypatch.setattr(settings, "google_api_key", "AIza-google-only")
        mock_client_cls.return_value.post.return_value = _ok()
        llm.generate("x")
        headers = mock_client_cls.return_value.post.call_args[1]["headers"]
        assert "Authorization" not in headers

    @pytest.mark.asyncio
    async def test_settings_reports_key_unset(self, client, remote, monkeypatch):
        monkeypatch.setattr(settings, "remote_api_key", None)
        monkeypatch.setattr(settings, "google_api_key", "AIza-google-only")
        data = (await client.get("/api/settings")).json()
        assert data["remote_api_key_set"] is False


# ── 4/9/15: REMOTE_BASE_URL is validated at startup ─────────────────────

class TestBaseUrlValidation:
    @pytest.mark.parametrize("url,match", [
        ("http://gw.example:80a/v1", "port"),
        ("127.0.0.1:8787/v1", "http"),
        ("ftp://gw.example/v1", "http"),
        ("https://user:pw@gw.example/v1", "user:password"),
        ("http://gw.example/v1", "https"),
        ("http://192.168.1.5:8787/v1", "https"),
    ])
    def test_bad_values_rejected(self, url, match):
        with pytest.raises(ValidationError, match=match):
            Settings(_env_file=None, data_dir="/tmp/test", remote_base_url=url)

    @pytest.mark.parametrize("url,host", [
        ("http://127.0.0.1:8787/v1", "127.0.0.1:8787"),
        ("http://localhost:8787/v1", "localhost:8787"),
        ("http://[::1]:8787/v1", "::1:8787"),
        ("https://gw.example/v1", "gw.example"),
    ])
    def test_good_values_accepted(self, url, host):
        s = Settings(_env_file=None, data_dir="/tmp/test", remote_base_url=url)
        assert s.remote_host == host

    def test_credential_not_echoed(self):
        with pytest.raises(ValidationError) as ei:
            Settings(_env_file=None, data_dir="/tmp/test", remote_base_url="https://u:s3cret@gw.example/v1")
        assert "s3cret" not in str(ei.value).split("[type=")[0]


# ── 2/13: remote errors propagate and the row is stored as failed ───────

class TestAnalyzerPropagates:
    @pytest.mark.parametrize("method", ["analyze_screenshot_fast", "analyze_screenshot_balanced",
                                        "analyze_screenshot"])
    @pytest.mark.parametrize("exc", [llm.RemoteModelError("HTTP 429"), llm.InferenceCancelled("x")])
    def test_raises(self, method, exc, sample_image):
        from screenmind.engine.analyzer import GemmaAnalyzer
        a = GemmaAnalyzer()
        a._initialized = True
        with patch.object(llm, "chat", side_effect=exc) as chat, \
             patch.object(llm, "chat_with_images", side_effect=exc):
            with pytest.raises(type(exc)):
                getattr(a, method)(sample_image)
        if method == "analyze_screenshot_fast":
            assert chat.call_count == 1  # no second upload of the screenshot


class TestWorkerStoresFailed:
    async def test_remote_429_gives_failed_row(self, db, tmp_path, monkeypatch):
        from PIL import Image
        from screenmind.storage.models import ScreenshotEntry
        from screenmind.workers.analysis_worker import AnalysisWorker
        from screenmind.workers.capture_worker import CaptureResult

        monkeypatch.setattr(settings, "analysis_mode", "fast")
        shot = tmp_path / "shot.jpg"
        img = Image.new("RGB", (64, 64), "white")
        img.save(shot)
        aid = db.insert_activity(ScreenshotEntry(timestamp=datetime.now(), screenshot_path=str(shot),
                                                 window_title="w", analyzed=False))
        worker = AnalysisWorker(queue=asyncio.Queue(maxsize=10), database=db)
        worker._ocr = MagicMock(is_available=False)
        worker._embedder = None
        fail = MagicMock(side_effect=llm.RemoteModelError("Remote model returned HTTP 429: quota"))
        worker._analyzer.analyze_screenshot_fast = fail
        await worker._process(CaptureResult(filepath=shot, timestamp=datetime.now(), image=img,
                                            activity_id=aid))
        row = db._get_conn().execute("SELECT status, summary FROM activities WHERE id = ?", (aid,)).fetchone()
        assert row[0] == "failed"
        assert "429" in row[1]
        assert fail.call_count == 1  # no worker-level retry on top of llm_client's


# ── 11: remote backfill guards ─────────────────────────────────────────

class TestRemoteBackfill:
    def _worker(self, db, tmp_path, ts):
        from PIL import Image
        from screenmind.storage.models import ScreenshotEntry
        from screenmind.workers.analysis_worker import AnalysisWorker
        shot = tmp_path / f"s{ts.microsecond}.jpg"
        Image.new("RGB", (64, 64), "white").save(shot)
        db.insert_activity(ScreenshotEntry(timestamp=ts, screenshot_path=str(shot), analyzed=False))
        w = AnalysisWorker(queue=asyncio.Queue(maxsize=10), database=db)
        w._process = AsyncMock()
        return w

    async def test_old_rows_not_uploaded(self, db, tmp_path, remote, monkeypatch):
        monkeypatch.setattr(model_manager, "_remote_status", "ok")
        w = self._worker(db, tmp_path, datetime.now() - timedelta(seconds=30))
        w._started_at = datetime.now()
        await w._backfill_skipped()
        w._process.assert_not_awaited()

    async def test_new_rows_uploaded(self, db, tmp_path, remote, monkeypatch):
        monkeypatch.setattr(model_manager, "_remote_status", "ok")
        w = self._worker(db, tmp_path, datetime.now())
        w._started_at = datetime.now() - timedelta(seconds=30)
        await w._backfill_skipped()
        w._process.assert_awaited_once()

    async def test_incognito_blocks_backfill(self, db, tmp_path, remote, monkeypatch):
        monkeypatch.setattr(model_manager, "_remote_status", "ok")
        w = self._worker(db, tmp_path, datetime.now())
        w._started_at = datetime.now() - timedelta(seconds=30)
        w.capture_worker = MagicMock(incognito=True)
        await w._backfill_skipped()
        w._process.assert_not_awaited()

    async def test_endpoint_down_blocks_backfill(self, db, tmp_path, remote, monkeypatch):
        monkeypatch.setattr(model_manager, "_remote_status", "rate_limited")
        w = self._worker(db, tmp_path, datetime.now())
        w._started_at = datetime.now() - timedelta(seconds=30)
        await w._backfill_skipped()
        w._process.assert_not_awaited()

    async def test_local_mode_unchanged(self, db, tmp_path):
        w = self._worker(db, tmp_path, datetime.now() - timedelta(seconds=30))
        await w._backfill_skipped()
        w._process.assert_awaited_once()


# ── 3/18/24: chat route ────────────────────────────────────────────────

class TestChatRoute:
    @pytest.mark.asyncio
    async def test_no_cancel_in_remote_mode(self, client, remote):
        with patch.object(llm, "is_inference_active", return_value=True), \
             patch.object(llm, "cancel_current_inference") as cancel, \
             patch.object(llm, "chat", return_value="hello"):
            body = (await client.post("/api/chat", json={"question": "hi"})).text
        cancel.assert_not_called()
        assert "hello" in body

    @pytest.mark.asyncio
    async def test_remote_error_is_shown(self, client, remote):
        with patch.object(llm, "chat", side_effect=llm.RemoteModelError("HTTP 429: quota")), \
             patch.object(llm, "chat_with_images") as vision:
            body = (await client.post("/api/chat", json={"question": "hi"})).text
        assert "429" in body
        vision.assert_not_called()


# ── 5/12/16: probe states and reasons ──────────────────────────────────

class TestProbe:
    @pytest.mark.parametrize("status", [404, 405])
    def test_gateway_without_models_is_reachable(self, remote, status):
        with patch.object(llm.httpx, "get", return_value=_resp(status, {"error": "nope"})):
            state, reason = llm.remote_probe_detail()
        assert state == "ok" and str(status) in reason

    def test_gemini_400_bad_key_is_auth_error(self, remote, monkeypatch):
        monkeypatch.setattr(settings, "remote_base_url", None)
        body = [{"error": {"code": 400, "message": "Please pass a valid API key", "status": "INVALID_ARGUMENT"}}]
        with patch.object(llm.httpx, "get", return_value=_resp(400, body)):
            state, reason = llm.remote_probe_detail()
        assert state == "auth_error"
        assert "valid API key" in reason

    def test_no_key_for_gemini_without_network(self, remote, monkeypatch):
        monkeypatch.setattr(settings, "remote_base_url", None)
        monkeypatch.setattr(settings, "remote_api_key", None)
        with patch.object(llm.httpx, "get", side_effect=AssertionError("network")):
            assert llm.remote_probe() == "no_key"
        model_manager.refresh_remote_status()
        assert "GOOGLE_API_KEY" in model_manager.get_model_status()["message"]

    def test_reason_reaches_status_message(self, remote):
        with patch.object(llm.httpx, "get", side_effect=httpx.ConnectError("name resolution failed")):
            model_manager.refresh_remote_status()
        msg = model_manager.get_model_status()["message"]
        assert "ConnectError" in msg and "name resolution failed" in msg
        assert "sk-test" not in msg

    def test_5xx_unreachable(self, remote):
        with patch.object(llm.httpx, "get", return_value=_resp(502)):
            assert llm.remote_probe() == "unreachable"


# ── 14: real chat failures drive the status ───────────────────────────

class TestChatDrivesStatus:
    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_401_sets_auth_error_and_blocks_uploads(self, mock_client_cls, remote):
        post = mock_client_cls.return_value.post
        post.return_value = _resp(401, {"error": {"message": "invalid key"}})
        with pytest.raises(llm.RemoteModelError):
            llm.generate("x")
        assert model_manager.get_model_status()["status"] == "error"
        assert "key" in model_manager.get_model_status()["message"]
        post.reset_mock()
        with pytest.raises(llm.RemoteModelError, match="not sending data"):
            llm.generate("x")
        post.assert_not_called()

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_rate_limit_survives_probe_until_success(self, mock_client_cls, remote):
        post = mock_client_cls.return_value.post
        post.return_value = _resp(429, {"error": {"message": "quota exhausted"}})
        with pytest.raises(llm.RemoteModelError):
            llm.generate("x")
        assert model_manager._remote_status == "rate_limited"
        with patch.object(llm.httpx, "get", return_value=_resp(200, {"data": [{"id": "gemini-4-neon"}]})):
            assert model_manager.refresh_remote_status() == "rate_limited"
        assert "quota exhausted" in model_manager.get_model_status()["message"]
        post.return_value = _ok()
        llm.generate("x")
        assert model_manager.get_model_status()["status"] == "ready"

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_model_not_found(self, mock_client_cls, remote):
        mock_client_cls.return_value.post.return_value = _resp(404, {"error": {"message": "model not found"}})
        with pytest.raises(llm.RemoteModelError):
            llm.generate("x")
        assert model_manager._remote_status == "not_found"
        assert "REMOTE_MODEL" in model_manager.get_model_status()["message"]

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_plain_400_does_not_mark_endpoint_down(self, mock_client_cls, remote, monkeypatch):
        monkeypatch.setattr(model_manager, "_remote_status", "ok")
        mock_client_cls.return_value.post.return_value = _resp(400, {"error": {"message": "bad image"}})
        with pytest.raises(llm.RemoteModelError):
            llm.generate("x")
        assert model_manager._remote_status == "ok"


# ── 10: nothing is sent without a key to Google ────────────────────────

class TestNoKeyNoUpload:
    @patch("screenmind.engine.llm_client.httpx.Client", side_effect=AssertionError("network"))
    def test_refused_before_sending(self, _net, remote, monkeypatch):
        monkeypatch.setattr(settings, "gemma_mode", "api")
        monkeypatch.setattr(settings, "remote_base_url", None)
        monkeypatch.setattr(settings, "remote_api_key", None)
        with pytest.raises(llm.RemoteModelError, match="No API key"):
            llm.chat_with_images("x", [b"jpg"])


# ── 17: REMOTE_VISION=false keeps screenshots local ────────────────────

class TestVisionOff:
    @patch("screenmind.engine.llm_client.httpx.Client", side_effect=AssertionError("network"))
    def test_image_refused(self, _net, remote, monkeypatch):
        monkeypatch.setattr(settings, "remote_vision", False)
        with pytest.raises(llm.RemoteModelError, match="REMOTE_VISION"):
            llm.chat_with_images("x", [b"jpg"])

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_fast_analysis_sends_text_only(self, mock_client_cls, remote, monkeypatch, sample_image):
        from screenmind.engine.analyzer import GemmaAnalyzer
        monkeypatch.setattr(settings, "remote_vision", False)
        post = mock_client_cls.return_value.post
        post.return_value = _ok('{"app_name": "Code", "activity_category": "coding", '
                                '"activity_summary": "Editing", "scene_description": "editor"}')
        a = GemmaAnalyzer()
        a._initialized = True
        record, _ = a.analyze_screenshot_fast(sample_image, ocr_text="def main(): pass")
        payload = post.call_args[1]["json"]
        assert "image_url" not in str(payload["messages"])
        assert record.activity_category == "coding"

    @pytest.mark.parametrize("method", ["analyze_screenshot_balanced", "analyze_screenshot"])
    def test_other_modes_text_only(self, remote, monkeypatch, method, sample_image):
        from screenmind.engine.analyzer import GemmaAnalyzer
        monkeypatch.setattr(settings, "remote_vision", False)
        a = GemmaAnalyzer()
        a._initialized = True
        with patch.object(llm, "chat_with_images", side_effect=AssertionError("image sent")), \
             patch.object(llm, "chat", return_value='{"app_name": "x"}') as chat:
            getattr(a, method)(sample_image)
        assert isinstance(chat.call_args[0][0][0]["content"], str)


# ── 19/20/21: reply and error parsing ─────────────────────────────────

class TestParsing:
    def test_empty_content_with_length_is_error(self):
        with pytest.raises(llm.RemoteModelError, match="REMOTE_REASONING_EFFORT"):
            llm._remote_content({"choices": [{"message": {"content": ""}, "finish_reason": "length"}]})

    def test_content_parts_joined(self):
        data = {"choices": [{"message": {"content": [{"type": "text", "text": "a"},
                                                       {"type": "text", "text": "b"}]},
                             "finish_reason": "stop"}]}
        assert llm._remote_content(data) == "ab"

    @pytest.mark.parametrize("body,expected", [
        ({"error": "Unauthorized"}, "Unauthorized"),
        ({"detail": "Not authenticated"}, "Not authenticated"),
        ({"message": "Bad gateway key"}, "Bad gateway key"),
    ])
    def test_gateway_error_shapes(self, remote, body, expected):
        assert expected in str(llm._remote_error(_resp(401, body)))

    def test_non_json_body(self, remote):
        assert "upstream broke" in str(llm._remote_error(_resp(502, text="<html>upstream broke</html>")))

    def test_key_scrubbed_from_detail(self, remote):
        err = llm._remote_error(_resp(401, {"error": {"message": "bad key sk-test"}}))
        assert "sk-test" not in str(err)

    def test_http_date_retry_after(self):
        when = datetime.now(timezone.utc) + timedelta(seconds=120)
        r = _resp(429, headers={"Retry-After": format_datetime(when, usegmt=True)})
        assert 100 < llm._retry_after(r) <= 121

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_long_retry_after_stops_retrying(self, mock_client_cls, remote):
        post = mock_client_cls.return_value.post
        post.return_value = _resp(429, {"error": {"message": "slow down"}}, {"Retry-After": "120"})
        with pytest.raises(llm.RemoteModelError, match="retry after 120 s"):
            llm.generate("x")
        assert post.call_count == 1


# ── 22: Retry reports failure ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_restart_reports_unreachable(client, remote, monkeypatch):
    def fake():
        model_manager._set_remote_status("unreachable", "HTTP 502 from remote-gateway.invalid/models")
        return "unreachable"
    with patch.object(model_manager, "refresh_remote_status", side_effect=fake):
        resp = await client.post("/api/models/restart")
    assert resp.status_code == 503
    assert "unreachable" in resp.json()["error"]


# ── 6: MCP status names the remote model ──────────────────────────────

def test_mcp_status_remote(remote):
    import json
    from screenmind.mcp_server import get_status
    data = json.loads(get_status())
    assert data["model"] == "gemini-4-neon"
    assert data["remote"] is True
    assert data["remote_host"] == "remote-gateway.invalid"


# ── 6/7/23: dashboard (no JS runner: check the shipped files) ─────────

class TestDashboard:
    def test_answer_is_escaped_before_formatting(self):
        js = (_STATIC / "js" / "chat.js").read_text(encoding="utf-8")
        fn = js.split("function _formatAnswer(text) {", 1)[1].split("}", 1)[0]
        assert "_escapeHtml(text)" in fn

    def test_error_message_escaped(self):
        js = (_STATIC / "js" / "chat.js").read_text(encoding="utf-8")
        assert "${_modelState.message ||" not in js

    def test_remote_lock_screens(self):
        chat = (_STATIC / "js" / "chat.js").read_text(encoding="utf-8")
        summary = (_STATIC / "js" / "summary.js").read_text(encoding="utf-8")
        assert "Checking remote endpoint..." in chat and "Remote endpoint unavailable" in chat
        assert "_modelState.remote" in summary and "Checking remote endpoint..." in summary

    def test_downloads_disabled_in_remote_mode(self):
        for name in ("core.js", "settings.js"):
            assert "_REMOTE_MODEL_HINT" in (_STATIC / "js" / name).read_text(encoding="utf-8")

    def test_welcome_privacy_text_switches(self):
        html = (_STATIC / "index.html").read_text(encoding="utf-8")
        core = (_STATIC / "js" / "core.js").read_text(encoding="utf-8")
        assert 'id="welcome-privacy"' in html
        assert "_syncWelcomePrivacy" in core and "leave this device" in core
