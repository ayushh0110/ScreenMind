"""
Unified LLM Client for ScreenMind
Communicates with llama-server (llama.cpp) via OpenAI-compatible API, or —
opt-in, GEMMA_MODE=remote — with a remote OpenAI-compatible endpoint such as
Google's Gemini API. Supports text, vision (images), and audio input.

Inference priority: background screenshot analysis sends its requests with
cancellable=True. Chat holds user_priority() while it answers: new
cancellable requests wait to start, and cancel_current_inference() aborts the
ones in flight. llama-server frees the GPU slot when the HTTP client disconnects.
"""

import base64
import logging
import threading
import time
from contextlib import contextmanager
from typing import Optional, List

import httpx

from screenmind.config import settings, is_remote_mode

logger = logging.getLogger("screenmind.engine.llm_client")


# Timeout for inference calls (screenshots can take 30-60s on slow hardware)
INFERENCE_TIMEOUT = 300.0
HEALTH_TIMEOUT = 5.0


class InferenceCancelled(Exception):
    """Raised when an in-flight inference is cancelled (e.g., chat pre-emption)."""
    pass


class RemoteModelError(RuntimeError):
    """The remote endpoint returned an error or an unusable reply."""

    def __init__(self, message: str, status_code: Optional[int] = None, detail: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


# Remote retry policy: transient statuses only, bounded (the analysis worker
# adds its own retries on top, so keep this short).
REMOTE_MAX_ATTEMPTS = 3
REMOTE_RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
REMOTE_MAX_BACKOFF = 60.0

# The llama.cpp "skip thinking" prefill used by fast analysis. A remote API
# can't use it (Gemini thinking can't be turned off) and may reject it.
_NO_THINK_PREFILL = "<think>\n</think>\n"


# ── Cancellation state ──────────────────────────────────────────────────────
# _cancel_event: set by cancel_current_inference(), cleared at start of chat()
# _active_client: the httpx.Client for the in-flight request (closed to abort)
# _client_lock: protects only _active_client reference, never blocks requests
_cancel_event = threading.Event()
_active_client: Optional[httpx.Client] = None
_client_lock = threading.Lock()
# ── Inference priority ──────────────────────────────────────────────────────
# Only requests sent with cancellable=True (background screenshot analysis) can
# be cancelled. Meeting and voice memo transcription, summaries, agents and
# chat itself never are: cancelling those would lose the user's data or answer.
#
# _state guards everything below:
#   _active:           in-flight httpx.Client -> whether it is cancellable
#   _cancelled:        in-flight clients closed by cancel_current_inference()
#   _priority_holders: number of user_priority() blocks in progress
#   _shutting_down:    set by begin_shutdown(); nothing waits on chat after it
# Cancellation is tracked per request, so a later request can never clear
# (or inherit) another request's cancellation.
_state = threading.Condition()
_active: dict = {}
_cancelled: set = set()
_priority_holders = 0
_shutting_down = False

# Longest a cancellable request waits for user_priority() holders to finish
# before it starts anyway (a stuck holder must not stall analysis forever)
PRIORITY_WAIT_MAX = 120.0


def cancel_current_inference() -> bool:
    """
    Cancel in-flight cancellable (background analysis) requests. Safe to call anytime.

    Closes their HTTP clients, which makes llama-server free the GPU slot
    immediately. The caller of each cancelled request (the analysis worker)
    receives InferenceCancelled and re-queues its work. Requests that were not
    sent as cancellable are left running.

    Returns True if anything was cancelled.
    """
    with _state:
        targets = [c for c, cancellable in _active.items() if cancellable and c not in _cancelled]
        _cancelled.update(targets)
    for client in targets:
        try:
            client.close()
        except Exception:
            pass  # Already closed or errored — fine
    if targets:
        logger.info(f"Cancelled {len(targets)} background analysis request(s)")
    return bool(targets)


def has_slot_endpoint() -> bool:
    """True when the backend is llama-server, which exposes /slots."""
    return not is_remote_mode()


def images_allowed() -> bool:
    """False when the remote model is configured without vision (REMOTE_VISION=false)."""
    return not is_remote_mode() or bool(settings.remote_vision)


def is_inference_active() -> bool:
    """Check if any inference request is currently in-flight."""
    with _state:
        return bool(_active)


@contextmanager
def user_priority():
    """Give a user-facing request (chat) priority over background analysis.

    While held, new cancellable requests wait before they start (up to
    PRIORITY_WAIT_MAX). Call cancel_current_inference() inside the block to
    also abort the ones already in flight.
    """
    global _priority_holders
    with _state:
        _priority_holders += 1
    try:
        yield
    finally:
        with _state:
            _priority_holders -= 1
            _state.notify_all()


def begin_shutdown():
    """Stop background analysis for shutdown. Cancellable requests in flight
    are aborted, and new ones raise InferenceCancelled instead of starting on
    a server that is about to be stopped. That includes requests waiting on
    chat priority, which may never be released once the server thread is
    gone. Non-cancellable requests (transcription, summaries) are left alone."""
    global _shutting_down
    with _state:
        _shutting_down = True
        _state.notify_all()
    _cancel_event.set()  # Ends a remote retry backoff wait
    cancel_current_inference()


def _base_url() -> str:
    if is_remote_mode():
        return settings.remote_chat_base
    return settings.llama_server_host.rstrip("/")


def _remote_headers() -> dict:
    key = settings.remote_key
    return {"Authorization": f"Bearer {key}"} if key else {}


def _backoff_wait(seconds: float) -> bool:
    """Sleep before a retry. Returns True if inference was cancelled meanwhile."""
    return _cancel_event.wait(seconds)


def _scrub(text: str) -> str:
    """Remove the key from text that came back from the remote (some echo headers)."""
    key = settings.remote_key
    if key and isinstance(text, str):
        text = text.replace(key, "***")
    return text


def _retry_after(response: httpx.Response) -> Optional[float]:
    """Seconds asked for by Retry-After (delta-seconds or HTTP-date), or None."""
    header = response.headers.get("retry-after")
    if not header:
        return None
    try:
        return max(float(header), 0.0)
    except ValueError:
        pass
    try:
        from datetime import datetime, timezone
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(header)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max((when - datetime.now(timezone.utc)).total_seconds(), 0.0)
    except (TypeError, ValueError, IndexError):
        return None


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    """Honour Retry-After when present, else exponential backoff with jitter."""
    asked = _retry_after(response)
    if asked is not None:
        return min(asked, REMOTE_MAX_BACKOFF)
    import random
    return min(2.0 ** attempt + random.uniform(0, 1), REMOTE_MAX_BACKOFF)


def _error_detail(response: httpx.Response) -> str:
    """The error text from an OpenAI-, Google- or gateway-shaped error body."""
    detail = ""
    try:
        body = response.json()
    except Exception:
        body = None
    if isinstance(body, list) and body and isinstance(body[0], dict):
        body = body[0]  # Google's array form
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            detail = str(err.get("message") or err.get("status") or "")
        elif isinstance(err, str):
            detail = err
        if not detail:
            for k in ("message", "detail"):
                if isinstance(body.get(k), str) and body[k]:
                    detail = body[k]
                    break
    if not detail:
        try:
            text = response.text
        except Exception:
            text = ""
        detail = text[:200] if isinstance(text, str) else ""
    return _scrub(detail.strip()[:300])


def _is_key_error(status: int, detail: str) -> bool:
    """401/403, or Google's 400 'Please pass a valid API key'."""
    if status in (401, 403):
        return True
    low = (detail or "").lower()
    return status == 400 and ("api key" in low or "api_key" in low)


def _failure_state(status: int, detail: str) -> Optional[str]:
    """Endpoint-level failure state for model_manager, or None when the
    error is specific to one request (e.g. a 400 for one bad payload)."""
    if _is_key_error(status, detail):
        return "auth_error"
    if status == 404:
        return "not_found"
    low = (detail or "").lower()
    if status == 400 and "model" in low and ("not found" in low or "does not exist" in low):
        return "not_found"
    if status == 429:
        return "rate_limited"
    if status == 408 or status >= 500:
        return "unreachable"
    return None


def _note_remote(state: Optional[str], reason: str = "") -> None:
    """Report a chat outcome to model_manager (None = success). Never raises.
    reason is shown in the dashboard as text, never as HTML."""
    try:
        from screenmind.engine import model_manager
        model_manager.note_remote_result(state, reason)
    except Exception as e:  # status reporting must never break a request
        logger.debug(f"Could not record remote result: {e}")


def _remote_error(response: httpx.Response, suffix: str = "") -> RemoteModelError:
    """A clear error from an HTTP failure. Never includes the key."""
    detail = _error_detail(response)
    return RemoteModelError(
        f"Remote model at {settings.remote_host} returned HTTP {response.status_code}"
        + (f": {detail}" if detail else "") + suffix,
        status_code=response.status_code,
        detail=detail,
    )


def _check_can_send() -> None:
    """Refuse before any data leaves the machine when it can't succeed."""
    if settings.remote_key is None and settings.remote_is_gemini:
        raise RemoteModelError(
            "No API key set (GOOGLE_API_KEY or REMOTE_API_KEY); "
            f"not sending data to {settings.remote_host}"
        )
    from screenmind.engine import model_manager
    if model_manager.remote_auth_failed():
        raise RemoteModelError(
            f"Remote endpoint {settings.remote_host} rejected the API key "
            "(REMOTE_API_KEY / GOOGLE_API_KEY); not sending data until it accepts it"
        )


def _has_image_part(messages: list) -> bool:
    for m in messages:
        content = m.get("content") if isinstance(m, dict) else None
        if isinstance(content, list) and any(
                isinstance(p, dict) and p.get("type") == "image_url" for p in content):
            return True
    return False


def _remote_payload(payload: dict, model: Optional[str]) -> dict:
    """Adapt a llama-server payload for a remote OpenAI-compatible API."""
    messages = payload["messages"]
    if (messages and messages[-1].get("role") == "assistant"
            and messages[-1].get("content") == _NO_THINK_PREFILL):
        messages = messages[:-1]
    out = {
        "model": model or settings.remote_model,
        "messages": messages,
        "temperature": payload["temperature"],
        "max_tokens": payload["max_tokens"],
    }
    if settings.remote_reasoning_effort:
        out["reasoning_effort"] = settings.remote_reasoning_effort
    return out


def _remote_content(data: dict) -> str:
    try:
        choice = data["choices"][0]
        content = choice["message"].get("content")
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise RemoteModelError(f"Remote model returned an unexpected reply: {e}") from e
    if isinstance(content, list):
        # Content-parts form: keep the text parts
        content = "".join(
            str(p.get("text") or "") for p in content
            if isinstance(p, dict) and p.get("type", "text") == "text"
        )
    reason = choice.get("finish_reason") if isinstance(choice, dict) else None
    if content is None or (not str(content).strip() and reason == "length"):
        if reason == "length":
            raise RemoteModelError(
                "Remote model used all its tokens before answering (finish_reason: length); "
                "lower REMOTE_REASONING_EFFORT"
            )
        raise RemoteModelError(f"Remote model returned no text (finish_reason: {reason or 'unknown'})")
    return content


def chat(
    messages: list,
    temperature: float = 0.1,
    max_tokens: int = 1024,
    timeout: float = INFERENCE_TIMEOUT,
    model: Optional[str] = None,
    cancellable: bool = False,
) -> str:
    """
    Send a chat completion request to llama-server (or the remote endpoint).

    Messages follow OpenAI format:
    [{"role": "user", "content": "text"}]
    or multimodal:
    [{"role": "user", "content": [
        {"type": "text", "text": "..."},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,..."}},
    ]}]

    Raises InferenceCancelled if cancel_current_inference() is called during request.
    In remote mode raises RemoteModelError on HTTP errors (after bounded
    retries on 408/429/5xx) or an empty reply. `model` overrides the remote
    model name (ignored by llama-server).
    cancellable: background work that chat may pre-empt (llama-server only).
    Such a request waits while user_priority() is held, and raises
    InferenceCancelled if cancel_current_inference() aborts it or the app is
    shutting down.
    Returns the assistant's response text.
    """
    global _active_client

    # Clear cancel flag at start of every request — prevents stale cancellation
    # from a previous cancel_current_inference() call that had nothing to cancel
    _cancel_event.clear()

    payload = {
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        # Reuse the KV cache for the shared prompt prefix (system prompt,
        # analysis instructions) instead of re-processing it every request.
        # Recent llama-server builds default to this; older or external
        # servers may not. This is the only HTTP path to llama-server —
        # generate(), chat_with_images() and transcribe_audio() all call chat().
        "cache_prompt": True,
    }
    # A remote OpenAI-compatible server (LLAMA_SERVER_HOST pointing at a proxy)
    # needs a model name and may need a key; llama-server needs neither.
    if settings.llm_model:
        payload["model"] = settings.llm_model
    headers = {"Authorization": f"Bearer {settings.llm_api_key}"} if settings.llm_api_key else {}

    if is_remote_mode():
        return _chat_remote(_remote_payload(payload, model), timeout)

    url = f"{_base_url()}/v1/chat/completions"

    # Create a dedicated client for this request so it can be closed independently
    client = httpx.Client(timeout=timeout)
    with _state:
        if cancellable and _priority_holders and not _shutting_down:
            # Chat is answering — don't take the GPU slot from it
            if not _state.wait_for(lambda: _priority_holders == 0 or _shutting_down,
                                   timeout=PRIORITY_WAIT_MAX):
                logger.info("Chat still running after %.0fs — starting analysis anyway", PRIORITY_WAIT_MAX)
        # Checked under the same lock as begin_shutdown(): a request either
        # registers before it (and is aborted by it) or is refused here
        refused = cancellable and _shutting_down
        if not refused:
            _active[client] = cancellable
    if refused:
        client.close()
        raise InferenceCancelled("Shutting down — background analysis not started")

    try:
        response = client.post(url, json=payload, headers=headers)
        response.raise_for_status()
        data = response.json()
        return data["choices"][0]["message"]["content"]
    except Exception as e:
        with _state:
            was_cancelled = client in _cancelled
        if was_cancelled:
            raise InferenceCancelled("Inference cancelled (chat priority or shutdown)") from e
        raise
    finally:
        with _state:
            _active.pop(client, None)
            _cancelled.discard(client)
        try:
            client.close()
        except Exception:
            pass


def _chat_remote(payload: dict, timeout: float) -> str:
    """POST to <remote base>/chat/completions with bounded retry.

    Each attempt uses its own client registered as _active_client, so
    cancel_current_inference() aborts an in-flight request or a backoff wait.
    """
    global _active_client
    if _has_image_part(payload["messages"]) and not settings.remote_vision:
        raise RemoteModelError(
            f"Remote model '{payload.get('model') or settings.remote_model}' does not accept "
            "images (REMOTE_VISION=false); the screenshot was not sent"
        )
    _check_can_send()
    url = f"{settings.remote_chat_base}/chat/completions"
    headers = _remote_headers()

    for attempt in range(1, REMOTE_MAX_ATTEMPTS + 1):
        client = httpx.Client(timeout=timeout)
        with _client_lock:
            _active_client = client
        try:
            response = client.post(url, json=payload, headers=headers)
        except Exception as e:
            if _cancel_event.is_set():
                raise InferenceCancelled("Inference cancelled for chat priority") from e
            raise
        finally:
            with _client_lock:
                if _active_client is client:
                    _active_client = None
            try:
                client.close()
            except Exception:
                pass

        if response.status_code < 400:
            try:
                data = response.json()
            except ValueError as e:
                raise RemoteModelError("Remote model returned a non-JSON reply") from e
            content = _remote_content(data)
            _note_remote(None)
            return content

        status = response.status_code
        if status not in REMOTE_RETRY_STATUSES or attempt == REMOTE_MAX_ATTEMPTS:
            err = _remote_error(response)
            state = _failure_state(status, err.detail)
            if state:  # a per-request 400 says nothing about the endpoint
                _note_remote(state, str(err))
            raise err

        asked = _retry_after(response)
        if asked is not None and asked > REMOTE_MAX_BACKOFF:
            # Retrying early is certain to fail and burns quota
            err = _remote_error(response, suffix=f" (retry after {asked:.0f} s)")
            _note_remote(_failure_state(status, err.detail) or "rate_limited", str(err))
            raise err

        delay = _retry_delay(response, attempt)
        logger.warning(
            f"Remote model HTTP {response.status_code}, retry {attempt}/{REMOTE_MAX_ATTEMPTS - 1} in {delay:.1f}s"
        )
        if _backoff_wait(delay):
            raise InferenceCancelled("Inference cancelled for chat priority")

    raise RemoteModelError("Remote model request failed")  # unreachable


def chat_with_images(
    prompt: str,
    images: List[bytes],
    system: Optional[str] = None,
    temperature: float = 0.1,
    max_tokens: int = 1024,
    timeout: float = INFERENCE_TIMEOUT,
    cancellable: bool = False,
) -> str:
    """
    Chat with image inputs. Convenience wrapper for vision calls.

    Args:
        prompt: User text prompt
        images: List of JPEG image bytes
        system: Optional system message
        temperature: Sampling temperature
        max_tokens: Max response tokens
        cancellable: Background work chat may pre-empt (see chat())
    """
    content = [{"type": "text", "text": prompt}]
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode()
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
        })

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": content})

    return chat(messages, temperature=temperature, max_tokens=max_tokens, timeout=timeout,
                cancellable=cancellable)


def transcribe_audio(
    audio_bytes: bytes,
    prompt: str = "Transcribe this audio accurately. Output only the transcription, nothing else.",
    audio_format: str = "wav",
    temperature: float = 0.1,
    max_tokens: int = 1024,
    timeout: float = INFERENCE_TIMEOUT,
) -> str:
    """
    Transcribe audio using Gemma 4's native audio encoder.

    Args:
        audio_bytes: Raw audio file bytes (WAV format recommended)
        prompt: Instruction for the model
        audio_format: Audio format (wav, mp3, etc.)
        temperature: Sampling temperature
        max_tokens: Max response tokens

    Raises:
        ValueError: If the active model doesn't support audio input.
    """
    # Guard: check if active model supports audio
    from screenmind.engine import model_manager
    remote = is_remote_mode()
    if not model_manager.is_audio_capable():
        if remote:
            raise ValueError(
                f"Remote model '{settings.remote_audio_model or settings.remote_model}' does not "
                f"support audio input (REMOTE_AUDIO=false)."
            )
        active = model_manager.get_active_model() or "unknown"
        raise ValueError(
            f"Model '{active}' does not support audio input. "
            f"Switch to Gemma 4 E2B or E4B for voice memo and meeting transcription."
        )

    b64_audio = base64.b64encode(audio_bytes).decode()

    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": prompt},
            {"type": "input_audio", "input_audio": {"data": b64_audio, "format": audio_format}},
        ],
    }]

    result = chat(messages, temperature=temperature, max_tokens=max_tokens, timeout=timeout,
                  model=(settings.remote_audio_model if remote else None))

    # Strip Gemma's <unusedN> garbage tokens — these appear when the audio
    # encoder can't parse the input (too short, silence, noise)
    import re
    result = re.sub(r'<unused\d+>', '', result).strip()

    return result


def generate(
    prompt: str,
    temperature: float = 0.3,
    max_tokens: int = 1024,
    timeout: float = INFERENCE_TIMEOUT,
) -> str:
    """
    Simple text generation (no conversation history).
    Replaces ollama client.generate().
    """
    messages = [{"role": "user", "content": prompt}]
    return chat(messages, temperature=temperature, max_tokens=max_tokens, timeout=timeout)


def _listed_model_ids(r: httpx.Response) -> Optional[set]:
    """Model ids from a /models body (OpenAI or Google shape), or None."""
    try:
        body = r.json()
    except Exception:
        return None
    items = body.get("data") if isinstance(body, dict) else None
    if items is None and isinstance(body, dict):
        items = body.get("models")
    if not isinstance(items, list):
        return None
    ids = set()
    for m in items:
        if isinstance(m, dict):
            for k in ("id", "name"):
                v = m.get(k)
                if isinstance(v, str) and v:
                    ids.add(v)
                    ids.add(v.split("/", 1)[1] if v.startswith("models/") else v)
    return ids or None


def remote_probe_detail() -> tuple:
    """Cheap remote check: GET <base>/models with the key.

    Returns (state, reason). state is "ok", "no_key", "auth_error" or
    "unreachable"; reason is a short, key-free explanation for logs and the
    dashboard (for "ok" it may hold a warning, e.g. the model isn't listed).
    """
    host = settings.remote_host
    if settings.remote_key is None and settings.remote_is_gemini:
        return "no_key", "no API key set (GOOGLE_API_KEY or REMOTE_API_KEY)"
    url = f"{settings.remote_chat_base}/models"
    try:
        r = httpx.get(url, headers=_remote_headers(), timeout=HEALTH_TIMEOUT)
    except Exception as e:
        return "unreachable", _scrub(f"{type(e).__name__}: {str(e)[:150]}")
    status = r.status_code
    if status >= 500:
        return "unreachable", f"HTTP {status} from {host}/models"
    detail = _error_detail(r) if status >= 400 else ""
    # Google answers a bad key on GET /models with 400 INVALID_ARGUMENT
    if _is_key_error(status, detail) or (status == 400 and settings.remote_is_gemini):
        return "auth_error", f"HTTP {status} from {host}/models" + (f": {detail}" if detail else "")
    if status == 200:
        ids = _listed_model_ids(r)
        model = settings.remote_model
        if ids is not None and model not in ids and f"models/{model}" not in ids:
            # Only a hint: gateways often hide aliases from /models. A real
            # "model not found" from chat/completions sets not_found.
            return "ok", f"model '{model}' is not listed by {host}/models"
        return "ok", ""
    # Any other answer (404/405 for a gateway with no GET /models, 400 …):
    # the endpoint is up; chat requests report their own errors.
    return "ok", f"HTTP {status} from {host}/models (treated as reachable)"


def remote_probe() -> str:
    """The state part of remote_probe_detail()."""
    return remote_probe_detail()[0]


def is_available() -> bool:
    """Check if llama-server (or the remote endpoint) is reachable and healthy."""
    if is_remote_mode():
        return remote_probe() == "ok"
    try:
        url = f"{_base_url()}/health"
        response = httpx.get(url, timeout=HEALTH_TIMEOUT)
        return response.status_code == 200
    except Exception:
        return False


def get_server_status() -> dict:
    """Get detailed server status."""
    if is_remote_mode():
        state = remote_probe()
        return {"status": "ok" if state == "ok" else state,
                "detail": f"remote endpoint {settings.remote_host}"}
    try:
        url = f"{_base_url()}/health"
        response = httpx.get(url, timeout=HEALTH_TIMEOUT)
        if response.status_code == 200:
            return {"status": "ok", "detail": response.json() if response.text else {}}
        return {"status": "error", "detail": f"HTTP {response.status_code}"}
    except httpx.ConnectError:
        return {"status": "unreachable", "detail": "Cannot connect to llama-server"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}
