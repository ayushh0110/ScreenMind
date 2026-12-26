"""Comprehensive tests for LLM client module."""
import pytest
import threading
from unittest.mock import patch, MagicMock, PropertyMock
import httpx

from screenmind.engine.llm_client import (
    InferenceCancelled, cancel_current_inference, is_inference_active,
    chat, chat_reply, chat_with_images, transcribe_audio, generate, is_available,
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

    @pytest.mark.parametrize("thinking", [True, False])
    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_thinking_is_turned_off_per_request(self, mock_client_cls, thinking):
        """Left alone, requests keep the server's own default."""
        mock_client_cls.return_value.post.return_value.json.return_value = {
            "choices": [{"message": {"content": "ok"}}]}

        chat_reply([{"role": "user", "content": "hi"}], thinking=thinking)

        payload = mock_client_cls.return_value.post.call_args[1]["json"]
        assert payload.get("chat_template_kwargs") == (None if thinking else {"enable_thinking": False})

    @pytest.mark.parametrize("reason, cut_off", [("stop", False), ("length", True), (None, False)])
    @patch("screenmind.engine.llm_client.httpx.Client")
    def test_reply_says_when_it_was_cut_off(self, mock_client_cls, reason, cut_off):
        mock_client_cls.return_value.post.return_value.json.return_value = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": reason}]}

        assert chat_reply([{"role": "user", "content": "hi"}]) == ("ok", cut_off)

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
