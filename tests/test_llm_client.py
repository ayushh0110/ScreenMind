"""Comprehensive tests for LLM client module."""
import pytest
import threading
from unittest.mock import patch, MagicMock, PropertyMock
import httpx

from screenmind.engine.llm_client import (
    InferenceCancelled, cancel_current_inference, is_inference_active,
    chat, chat_with_images, transcribe_audio, generate, is_available,
    get_server_status, user_priority,
)
from screenmind.engine import llm_client as _llm_mod


class _SignallingCondition(threading.Condition):
    """Condition that reports when someone starts waiting on it, so tests
    can wait for that instead of sleeping."""

    def __init__(self):
        super().__init__()
        self.waiting = threading.Event()

    def wait_for(self, predicate, timeout=None):
        self.waiting.set()
        return super().wait_for(predicate, timeout)


def _ok_response(content="ok"):
    resp = MagicMock()
    resp.json.return_value = {"choices": [{"message": {"content": content}}]}
    resp.raise_for_status = MagicMock()
    return resp


class TestInferenceCancellation:
    """Tests for the GPU priority / cancellation system."""

    def test_inference_cancelled_is_exception(self):
        with pytest.raises(InferenceCancelled):
            raise InferenceCancelled("test")

    def test_is_inference_active_default_false(self):
        assert is_inference_active() is False

    def test_cancel_no_active_client(self):
        """Cancel when nothing is running doesn't crash."""
        cancel_current_inference()

    def test_cancel_with_nothing_running_returns_false(self):
        assert cancel_current_inference() is False

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_stale_cancel_does_not_affect_later_request(self, mock_client_cls):
        """A cancel with nothing in flight must not cancel the next request."""
        cancel_current_inference()
        mock_client_cls.return_value.post.return_value = _ok_response("hi")
        assert chat([{"role": "user", "content": "test"}], cancellable=True) == "hi"

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_cancellable_request_raises_cancelled(self, mock_client_cls):
        """Cancelling a cancellable request closes its client and raises InferenceCancelled."""
        client = mock_client_cls.return_value
        cancelled = []

        def post(*args, **kwargs):
            cancelled.append(cancel_current_inference())
            raise httpx.ReadError("connection closed")
        client.post.side_effect = post

        with pytest.raises(InferenceCancelled):
            chat([{"role": "user", "content": "test"}], cancellable=True)
        assert cancelled == [True]
        client.close.assert_called()
        assert is_inference_active() is False

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_non_cancellable_request_is_left_running(self, mock_client_cls):
        """Transcription, summaries, agents and chat itself are never cancelled."""
        client = mock_client_cls.return_value
        cancelled = []

        def post(*args, **kwargs):
            cancelled.append(cancel_current_inference())
            client.close.assert_not_called()
            return _ok_response("transcript")
        client.post.side_effect = post

        assert chat([{"role": "user", "content": "test"}]) == "transcript"
        assert cancelled == [False]

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_plain_error_is_not_reported_as_cancelled(self, mock_client_cls):
        mock_client_cls.return_value.post.side_effect = httpx.ConnectError("refused")
        with pytest.raises(httpx.ConnectError):
            chat([{"role": "user", "content": "test"}], cancellable=True)

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_chat_with_images_passes_cancellable(self, mock_client_cls):
        client = mock_client_cls.return_value

        def post(*args, **kwargs):
            cancel_current_inference()
            raise httpx.ReadError("connection closed")
        client.post.side_effect = post

        with pytest.raises(InferenceCancelled):
            chat_with_images("describe", [b"img"], cancellable=True)

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_cancellable_request_waits_for_user_priority(self, mock_client_cls, monkeypatch):
        """Background analysis doesn't start while chat holds priority."""
        state = _SignallingCondition()
        monkeypatch.setattr(_llm_mod, "_state", state)
        mock_client_cls.return_value.post.return_value = _ok_response("done")
        result = []
        t = threading.Thread(target=lambda: result.append(
            chat([{"role": "user", "content": "analyze"}], cancellable=True)))

        with user_priority():
            t.start()
            assert state.waiting.wait(5), "the request never waited for chat"
            mock_client_cls.return_value.post.assert_not_called()
        t.join(5)
        assert result == ["done"]

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_begin_shutdown_releases_waiting_requests_without_sending(self, mock_client_cls, monkeypatch):
        """A priority holder that never ends (server thread gone) can't stall
        exit, and the released request doesn't start on a stopping server."""
        state = _SignallingCondition()
        monkeypatch.setattr(_llm_mod, "_state", state)
        monkeypatch.setattr(_llm_mod, "_shutting_down", False)
        mock_client_cls.return_value.post.return_value = _ok_response("done")
        result = []

        def run():
            try:
                result.append(chat([{"role": "user", "content": "analyze"}], cancellable=True))
            except InferenceCancelled as e:
                result.append(e)
        t = threading.Thread(target=run)

        with user_priority():
            t.start()
            assert state.waiting.wait(5)
            _llm_mod.begin_shutdown()
            t.join(5)
            # Released while priority is still held
            assert len(result) == 1 and isinstance(result[0], InferenceCancelled)
        mock_client_cls.return_value.post.assert_not_called()
        assert not is_inference_active()

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_after_shutdown_only_background_analysis_is_refused(self, mock_client_cls, monkeypatch):
        monkeypatch.setattr(_llm_mod, "_shutting_down", False)
        post = mock_client_cls.return_value.post
        post.return_value = _ok_response("transcript")
        _llm_mod.begin_shutdown()

        with pytest.raises(InferenceCancelled):
            chat([{"role": "user", "content": "analyze"}], cancellable=True)
        post.assert_not_called()
        # Transcription, summaries etc. still finish
        assert generate("summarize") == "transcript"

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_begin_shutdown_aborts_analysis_in_flight(self, mock_client_cls, monkeypatch):
        monkeypatch.setattr(_llm_mod, "_shutting_down", False)
        client = mock_client_cls.return_value

        def post(*args, **kwargs):
            _llm_mod.begin_shutdown()  # Arrives mid-request
            client.close.assert_called()  # The connection is dropped
            raise httpx.ReadError("connection closed")
        client.post.side_effect = post

        with pytest.raises(InferenceCancelled):
            chat([{"role": "user", "content": "analyze"}], cancellable=True)

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_non_cancellable_request_ignores_user_priority(self, mock_client_cls):
        """Transcription etc. must not wait behind chat."""
        mock_client_cls.return_value.post.return_value = _ok_response("now")
        with user_priority():
            assert generate("summarize") == "now"

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_priority_wait_is_bounded(self, mock_client_cls, monkeypatch):
        """A stuck priority holder can't stall analysis forever."""
        monkeypatch.setattr(_llm_mod, "PRIORITY_WAIT_MAX", 0.05)
        mock_client_cls.return_value.post.return_value = _ok_response("late")
        with user_priority():
            assert chat([{"role": "user", "content": "x"}], cancellable=True) == "late"

    def test_user_priority_released_on_error(self):
        with pytest.raises(RuntimeError):
            with user_priority():
                raise RuntimeError("boom")
        assert _llm_mod._priority_holders == 0

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_active_client_set_during_request(self, mock_client_cls):
        """A request counts as active while in flight, and not after."""
        active_during = []

        def capture_post(*args, **kwargs):
            active_during.append(is_inference_active())
            resp = MagicMock()
            resp.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
            resp.raise_for_status = MagicMock()
            return resp

        mock_client_cls.return_value.post.side_effect = capture_post
        chat([{"role": "user", "content": "test"}])
        assert active_during[0] is True
        assert is_inference_active() is False


class TestChat:
    """Tests for the chat() function."""

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_chat_returns_content(self, mock_client_cls):
        """chat() returns the assistant message content."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"choices": [{"message": {"content": "Hello!"}}]}
        mock_resp.raise_for_status = MagicMock()
        mock_client_cls.return_value.post.return_value = mock_resp
        result = chat([{"role": "user", "content": "hi"}])
        assert result == "Hello!"

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_chat_sends_correct_payload(self, mock_client_cls):
        """chat() sends messages, temperature, max_tokens in payload."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
        mock_resp.raise_for_status = MagicMock()
        mock_client_cls.return_value.post.return_value = mock_resp

        messages = [{"role": "user", "content": "test"}]
        chat(messages, temperature=0.5, max_tokens=512)

        call_args = mock_client_cls.return_value.post.call_args
        payload = call_args[1]["json"]
        assert payload["messages"] == messages
        assert payload["temperature"] == 0.5
        assert payload["max_tokens"] == 512
        assert payload["cache_prompt"] is True

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_cache_prompt_sent_from_every_entry_point(self, mock_client_cls):
        """generate(), chat_with_images() and transcribe_audio() all reach
        llama-server through chat(), so all of them send cache_prompt."""
        from screenmind.engine.llm_client import chat_with_images, transcribe_audio
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
        mock_resp.raise_for_status = MagicMock()
        post = mock_client_cls.return_value.post
        post.return_value = mock_resp

        generate("summarize my day")
        chat_with_images("describe", [b"\xff\xd8jpeg"])
        with patch("screenmind.engine.model_manager.is_audio_capable", return_value=True):
            transcribe_audio(b"RIFFwav")

        assert post.call_count == 3
        assert all(c[1]["json"]["cache_prompt"] is True for c in post.call_args_list)

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_chat_raises_on_http_error(self, mock_client_cls):
        """chat() raises on non-cancelled HTTP errors."""
        mock_client_cls.return_value.post.side_effect = httpx.HTTPStatusError(
            "500", request=MagicMock(), response=MagicMock()
        )
        with pytest.raises(httpx.HTTPStatusError):
            chat([{"role": "user", "content": "test"}])


class TestChatWithImages:
    """Tests for chat_with_images()."""

    @patch("screenmind.engine.llm_client.chat")
    def test_encodes_images_as_base64(self, mock_chat):
        """Images are base64 encoded in the message."""
        mock_chat.return_value = "I see an image"
        result = chat_with_images("describe this", [b"\xff\xd8\xff\xe0test"])
        assert result == "I see an image"

        call_args = mock_chat.call_args[1] if mock_chat.call_args[1] else {}
        messages = mock_chat.call_args[0][0]
        user_msg = messages[-1]
        assert user_msg["role"] == "user"
        assert isinstance(user_msg["content"], list)
        assert user_msg["content"][0]["type"] == "text"
        assert user_msg["content"][1]["type"] == "image_url"

    @patch("screenmind.engine.llm_client.chat")
    def test_includes_system_message(self, mock_chat):
        """System message is prepended when provided."""
        mock_chat.return_value = "ok"
        chat_with_images("describe", [b"img"], system="You are helpful")
        messages = mock_chat.call_args[0][0]
        assert messages[0]["role"] == "system"
        assert messages[0]["content"] == "You are helpful"

    @patch("screenmind.engine.llm_client.chat")
    def test_multiple_images(self, mock_chat):
        """Multiple images are all included."""
        mock_chat.return_value = "ok"
        chat_with_images("compare", [b"img1", b"img2", b"img3"])
        messages = mock_chat.call_args[0][0]
        user_content = messages[-1]["content"]
        image_parts = [p for p in user_content if p["type"] == "image_url"]
        assert len(image_parts) == 3


class TestTranscribeAudio:
    """Tests for transcribe_audio()."""

    @patch("screenmind.engine.llm_client.chat")
    @patch("screenmind.engine.model_manager.is_audio_capable", return_value=True)
    def test_sends_audio_as_input_audio(self, _cap, mock_chat):
        """Audio bytes are sent as input_audio type."""
        mock_chat.return_value = "Hello world"
        result = transcribe_audio(b"fake wav bytes")
        assert result == "Hello world"
        messages = mock_chat.call_args[0][0]
        user_content = messages[0]["content"]
        audio_part = [p for p in user_content if p["type"] == "input_audio"]
        assert len(audio_part) == 1
        assert audio_part[0]["input_audio"]["format"] == "wav"

    @patch("screenmind.engine.model_manager.is_audio_capable", return_value=False)
    @patch("screenmind.engine.model_manager.get_active_model", return_value="non-audio-model")
    def test_raises_on_non_audio_model(self, _get, _cap):
        """transcribe_audio raises ValueError when model doesn't support audio."""
        with pytest.raises(ValueError, match="does not support audio"):
            transcribe_audio(b"fake wav bytes")

    @patch("screenmind.engine.llm_client.chat")
    @patch("screenmind.engine.model_manager.is_audio_capable", return_value=True)
    def test_strips_unused_tokens(self, _cap, mock_chat):
        """<unusedN> garbage tokens from audio encoder are stripped."""
        mock_chat.return_value = "<unused0><unused1>Hello world<unused99>"
        result = transcribe_audio(b"fake wav bytes")
        assert result == "Hello world"

    @patch("screenmind.engine.llm_client.chat")
    @patch("screenmind.engine.model_manager.is_audio_capable", return_value=True)
    def test_strips_only_unused_tokens(self, _cap, mock_chat):
        """Normal text with angle brackets is preserved."""
        mock_chat.return_value = "The value is <100 and >50"
        result = transcribe_audio(b"fake wav bytes")
        assert result == "The value is <100 and >50"

    @patch("screenmind.engine.llm_client.chat")
    @patch("screenmind.engine.model_manager.is_audio_capable", return_value=True)
    def test_all_unused_returns_empty(self, _cap, mock_chat):
        """If result is entirely garbage tokens, returns empty string."""
        mock_chat.return_value = "<unused0><unused1><unused2>"
        result = transcribe_audio(b"fake wav bytes")
        assert result == ""


class TestGenerate:
    """Tests for generate()."""

    @patch("screenmind.engine.llm_client.chat")
    def test_generate_wraps_as_user_message(self, mock_chat):
        """generate() wraps prompt as a single user message."""
        mock_chat.return_value = "response"
        result = generate("tell me a joke")
        assert result == "response"
        messages = mock_chat.call_args[0][0]
        assert len(messages) == 1
        assert messages[0]["role"] == "user"
        assert messages[0]["content"] == "tell me a joke"


class TestHealthCheck:
    """Tests for is_available() and get_server_status()."""

    @patch("screenmind.engine.llm_client.httpx.get")
    def test_is_available_true(self, mock_get):
        mock_get.return_value = MagicMock(status_code=200)
        assert is_available() is True

    @patch("screenmind.engine.llm_client.httpx.get")
    def test_is_available_false_on_error(self, mock_get):
        mock_get.side_effect = Exception("refused")
        assert is_available() is False

    @patch("screenmind.engine.llm_client.httpx.get")
    def test_get_server_status_ok(self, mock_get):
        mock_resp = MagicMock(status_code=200, text='{"status":"ok"}')
        mock_resp.json.return_value = {"status": "ok"}
        mock_get.return_value = mock_resp
        status = get_server_status()
        assert status["status"] == "ok"

    @patch("screenmind.engine.llm_client.httpx.get")
    def test_get_server_status_unreachable(self, mock_get):
        mock_get.side_effect = httpx.ConnectError("refused")
        status = get_server_status()
        assert status["status"] == "unreachable"

    @patch("screenmind.engine.llm_client.httpx.get")
    def test_get_server_status_http_error(self, mock_get):
        mock_get.return_value = MagicMock(status_code=503)
        status = get_server_status()
        assert status["status"] == "error"


class TestRemoteOpenAICompatibleServer:
    """LLAMA_SERVER_HOST may point at a remote OpenAI-compatible server (e.g. a
    local proxy to Gemini). Such servers need a model name, and may need a key."""

    def _post(self, mock_client_cls):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
        mock_resp.raise_for_status = MagicMock()
        mock_client_cls.return_value.post.return_value = mock_resp
        return mock_client_cls.return_value.post

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_no_model_or_auth_by_default(self, mock_client_cls):
        post = self._post(mock_client_cls)
        chat([{"role": "user", "content": "hi"}])
        assert "model" not in post.call_args[1]["json"]
        assert "Authorization" not in (post.call_args[1].get("headers") or {})

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_sends_configured_model(self, mock_client_cls):
        from screenmind.config import settings
        post = self._post(mock_client_cls)
        with patch.object(settings, "llm_model", "gemini-4-hydrogen"):
            chat([{"role": "user", "content": "hi"}])
        assert post.call_args[1]["json"]["model"] == "gemini-4-hydrogen"

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_sends_bearer_key_when_set(self, mock_client_cls):
        from screenmind.config import settings
        post = self._post(mock_client_cls)
        with patch.object(settings, "llm_api_key", "k-123"):
            chat([{"role": "user", "content": "hi"}])
        assert post.call_args[1]["headers"]["Authorization"] == "Bearer k-123"


# ── Remote OpenAI-compatible endpoint (opt-in) ─────────────────────────

import screenmind.engine.llm_client as llm_mod
from screenmind.config import settings as _settings

_GW = "https://remote-gateway.invalid:8787/v1"  # never a real host
_PREFILL = {"role": "assistant", "content": "<think>\n</think>\n"}


def _resp(status, body=None, headers=None):
    req = httpx.Request("POST", _GW + "/chat/completions")
    return httpx.Response(status, json=body if body is not None else {}, headers=headers, request=req)


def _ok(content="hi"):
    return _resp(200, {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})


@pytest.fixture
def remote(monkeypatch):
    """Remote mode against a fake gateway; no real network."""
    monkeypatch.setattr(_settings, "gemma_mode", "remote")
    monkeypatch.setattr(_settings, "remote_base_url", _GW + "/")
    monkeypatch.setattr(_settings, "remote_api_key", "sk-test")
    monkeypatch.setattr(_settings, "google_api_key", None)
    monkeypatch.setattr(_settings, "remote_model", "gemini-4-neon")
    monkeypatch.setattr(_settings, "remote_reasoning_effort", None)
    monkeypatch.setattr(_settings, "remote_audio_model", None)
    monkeypatch.setattr(_settings, "remote_audio", True)
    from screenmind.engine import model_manager
    monkeypatch.setattr(model_manager, "_remote_status", "unknown")
    monkeypatch.setattr(model_manager, "_remote_reason", "")
    monkeypatch.setattr(model_manager, "_remote_noted_at", 0.0)
    waits = []
    monkeypatch.setattr(llm_mod, "_backoff_wait", lambda s: waits.append(s) or False)
    return waits


class TestRemoteChat:
    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_request_shape(self, mock_client_cls, remote):
        post = mock_client_cls.return_value.post
        post.return_value = _ok("Hello")
        assert chat([{"role": "user", "content": "hi"}], temperature=0.2, max_tokens=64) == "Hello"
        args, kwargs = post.call_args
        assert args[0] == _GW + "/chat/completions"
        assert kwargs["headers"]["Authorization"] == "Bearer sk-test"
        payload = kwargs["json"]
        assert payload["model"] == "gemini-4-neon"
        assert payload["temperature"] == 0.2 and payload["max_tokens"] == 64
        assert "cache_prompt" not in payload
        assert "reasoning_effort" not in payload

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_reasoning_effort_sent_when_set(self, mock_client_cls, remote, monkeypatch):
        monkeypatch.setattr(_settings, "remote_reasoning_effort", "low")
        post = mock_client_cls.return_value.post
        post.return_value = _ok()
        generate("x")
        assert post.call_args[1]["json"]["reasoning_effort"] == "low"

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_gemini_default_base_and_google_key(self, mock_client_cls, remote, monkeypatch):
        monkeypatch.setattr(_settings, "gemma_mode", "api")
        monkeypatch.setattr(_settings, "remote_base_url", None)
        monkeypatch.setattr(_settings, "remote_api_key", None)
        monkeypatch.setattr(_settings, "google_api_key", "AIza-x")
        post = mock_client_cls.return_value.post
        post.return_value = _ok()
        generate("x")
        assert post.call_args[0][0] == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        assert post.call_args[1]["headers"]["Authorization"] == "Bearer AIza-x"

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_assistant_prefill_dropped(self, mock_client_cls, remote):
        """The llama.cpp '<think></think>' prefill can't disable Gemini
        thinking and a trailing assistant turn may be rejected."""
        post = mock_client_cls.return_value.post
        post.return_value = _ok()
        user = {"role": "user", "content": "analyze"}
        msgs = [user, dict(_PREFILL)]
        chat(msgs)
        assert post.call_args[1]["json"]["messages"] == [user]
        assert msgs[-1] == _PREFILL  # caller's list untouched

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_local_mode_keeps_prefill_and_has_no_auth(self, mock_client_cls):
        post = mock_client_cls.return_value.post
        post.return_value = _ok()
        chat([{"role": "user", "content": "a"}, dict(_PREFILL)])
        kwargs = post.call_args[1]
        assert kwargs["json"]["messages"][-1] == _PREFILL
        assert "model" not in kwargs["json"]
        assert not (kwargs.get("headers") or {}).get("Authorization")

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_retry_on_429_honours_retry_after(self, mock_client_cls, remote):
        post = mock_client_cls.return_value.post
        post.side_effect = [_resp(429, {"error": {"message": "slow down"}}, {"Retry-After": "3"}),
                            _resp(503), _ok("done")]
        assert generate("x") == "done"
        assert post.call_count == 3
        assert remote[0] == 3.0
        assert len(remote) == 2 and 0 < remote[1] <= 60

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_retries_are_bounded_and_error_is_clear(self, mock_client_cls, remote):
        post = mock_client_cls.return_value.post
        post.return_value = _resp(429, {"error": {"message": "quota exceeded"}})
        with pytest.raises(llm_mod.RemoteModelError, match="429.*quota exceeded") as ei:
            generate("x")
        assert post.call_count == llm_mod.REMOTE_MAX_ATTEMPTS
        assert "sk-test" not in str(ei.value)

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_400_is_not_retried(self, mock_client_cls, remote):
        post = mock_client_cls.return_value.post
        post.return_value = _resp(400, {"error": {"message": "parameter_unknown"}})
        with pytest.raises(llm_mod.RemoteModelError, match="400"):
            generate("x")
        assert post.call_count == 1
        assert remote == []

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_cancel_during_backoff_raises_cancelled(self, mock_client_cls, remote, monkeypatch):
        monkeypatch.setattr(llm_mod, "_backoff_wait", lambda s: True)  # cancelled while waiting
        post = mock_client_cls.return_value.post
        post.return_value = _resp(503)
        with pytest.raises(InferenceCancelled):
            generate("x")
        assert post.call_count == 1
        assert is_inference_active() is False

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_null_content_is_an_error(self, mock_client_cls, remote):
        post = mock_client_cls.return_value.post
        post.return_value = _resp(200, {"choices": [{"message": {"content": None}, "finish_reason": "length"}]})
        with pytest.raises(llm_mod.RemoteModelError, match="length"):
            generate("x")

    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_audio_uses_audio_model_and_input_audio(self, mock_client_cls, remote, monkeypatch):
        monkeypatch.setattr(_settings, "remote_audio_model", "gemini-4-hydrogen")
        post = mock_client_cls.return_value.post
        post.return_value = _ok("words")
        assert transcribe_audio(b"RIFFwav") == "words"
        payload = post.call_args[1]["json"]
        assert payload["model"] == "gemini-4-hydrogen"
        part = payload["messages"][0]["content"][1]
        assert part["type"] == "input_audio" and part["input_audio"]["format"] == "wav"

    @patch("screenmind.engine.llm_client.httpx.Client", side_effect=AssertionError("network call"))
    def test_audio_refused_when_remote_audio_off(self, _no_net, remote, monkeypatch):
        monkeypatch.setattr(_settings, "remote_audio", False)
        with pytest.raises(ValueError, match="REMOTE_AUDIO"):
            transcribe_audio(b"RIFFwav")


class TestRemoteHealth:
    @patch("screenmind.engine.llm_client.httpx.get")
    def test_probe_uses_models_with_key(self, mock_get, remote):
        mock_get.return_value = MagicMock(status_code=200)
        assert is_available() is True
        args, kwargs = mock_get.call_args
        assert args[0] == _GW + "/models"
        assert kwargs["headers"]["Authorization"] == "Bearer sk-test"

    @patch("screenmind.engine.llm_client.httpx.get")
    def test_probe_states(self, mock_get, remote):
        mock_get.return_value = MagicMock(status_code=401)
        assert llm_mod.remote_probe() == "auth_error"
        assert is_available() is False
        mock_get.return_value = MagicMock(status_code=500)
        assert llm_mod.remote_probe() == "unreachable"
        mock_get.side_effect = httpx.ConnectError("down")
        assert llm_mod.remote_probe() == "unreachable"
        assert get_server_status()["status"] == "unreachable"


class TestSlotPolling:
    def test_local_server_has_slots(self):
        assert llm_mod.has_slot_endpoint() is True

    def test_remote_has_no_slots(self, remote):
        """llama-server's /slots doesn't exist remotely — polling it would add
        a 10 s wait to every chat that pre-empts analysis."""
        assert llm_mod.has_slot_endpoint() is False
