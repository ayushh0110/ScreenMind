"""
Unified LLM Client for ScreenMind
Communicates with llama-server (llama.cpp) via OpenAI-compatible API.
Supports text, vision (images), and audio input.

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
from typing import List, NamedTuple, Optional

import httpx

from screenmind.config import settings

logger = logging.getLogger("screenmind.engine.llm_client")


# Timeout for inference calls (screenshots can take 30-60s on slow hardware)
INFERENCE_TIMEOUT = 300.0
HEALTH_TIMEOUT = 5.0


class InferenceCancelled(Exception):
    """Raised when an in-flight inference is cancelled (e.g., chat pre-emption)."""
    pass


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
    cancel_current_inference()


def _base_url() -> str:
    return settings.llama_server_host.rstrip("/")


class Reply(NamedTuple):
    text: Optional[str]
    cut_off: bool  # stopped at max_tokens, so the text may be incomplete


def chat(
    messages: list,
    temperature: float = 0.1,
    max_tokens: int = 1024,
    timeout: float = INFERENCE_TIMEOUT,
    cancellable: bool = False,
) -> str:
    """Send a chat completion request and return the response text.
    See chat_reply() for the arguments."""
    return chat_reply(messages, temperature=temperature, max_tokens=max_tokens,
                      timeout=timeout, cancellable=cancellable).text


def chat_reply(
    messages: list,
    temperature: float = 0.1,
    max_tokens: int = 1024,
    timeout: float = INFERENCE_TIMEOUT,
    cancellable: bool = False,
    thinking: bool = True,
) -> Reply:
    """
    Send a chat completion request to llama-server.

    Messages follow OpenAI format:
    [{"role": "user", "content": "text"}]
    or multimodal:
    [{"role": "user", "content": [
        {"type": "text", "text": "..."},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,..."}},
    ]}]

    cancellable: background work that chat may pre-empt. Such a request waits
    while user_priority() is held, and raises InferenceCancelled if
    cancel_current_inference() aborts it or the app is shutting down.

    thinking: False makes the model answer straight away. Thinking counts
    towards max_tokens, and can use all of it before the answer starts. The
    setting applies to this request only.

    Returns the assistant's response text and whether it was cut off.
    """
    url = f"{_base_url()}/v1/chat/completions"
    payload = {
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        # Reuse the KV cache for the shared prompt prefix (system prompt,
        # analysis instructions) instead of re-processing it every request.
        # Recent llama-server builds default to this; older or external
        # servers may not. This is the only HTTP path to llama-server —
        # chat(), generate(), chat_with_images() and transcribe_audio() all use it.
        "cache_prompt": True,
    }
    if not thinking:
        payload["chat_template_kwargs"] = {"enable_thinking": False}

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
        response = client.post(url, json=payload)
        response.raise_for_status()
        data = response.json()
        choice = data["choices"][0]
        return Reply(choice["message"]["content"], choice.get("finish_reason") == "length")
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
    if not model_manager.is_audio_capable():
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

    result = chat(messages, temperature=temperature, max_tokens=max_tokens, timeout=timeout)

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


def is_available() -> bool:
    """Check if llama-server is reachable and healthy."""
    try:
        url = f"{_base_url()}/health"
        response = httpx.get(url, timeout=HEALTH_TIMEOUT)
        return response.status_code == 200
    except Exception:
        return False


def get_server_status() -> dict:
    """Get detailed server status."""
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
