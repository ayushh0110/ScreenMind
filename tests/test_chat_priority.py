"""Chat-first GPU priority in the /api/chat route."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from screenmind.engine import llm_client


def _answer(resp_text):
    events = [json.loads(line[len("data: "):]) for line in resp_text.splitlines()
              if line.startswith("data: ")]
    return next(e for e in events if e["type"] == "answer")


@pytest.mark.asyncio
async def test_chat_holds_priority_while_answering(client):
    holders_during_call = []

    def fake_chat(messages, **kwargs):
        holders_during_call.append(llm_client._priority_holders)
        assert kwargs.get("cancellable", False) is False  # Chat itself is never cancelled
        return "Hello there!"

    with patch.object(llm_client, "chat", side_effect=fake_chat), \
         patch.object(llm_client, "is_inference_active", return_value=False):
        resp = await client.post("/api/chat", json={"question": "hi"})

    assert resp.status_code == 200
    assert _answer(resp.text)["answer"] == "Hello there!"
    assert holders_during_call == [1]
    assert llm_client._priority_holders == 0  # Released afterwards


@pytest.mark.asyncio
async def test_chat_cancels_analysis_and_waits_for_slot_without_blocking(client):
    slots_resp = MagicMock(status_code=200)
    slots_resp.json.return_value = [{"is_processing": False}]
    async_client = MagicMock()
    async_client.get = AsyncMock(return_value=slots_resp)
    async_client.__aenter__ = AsyncMock(return_value=async_client)
    async_client.__aexit__ = AsyncMock(return_value=False)

    with patch.object(llm_client, "chat", return_value="Done"), \
         patch.object(llm_client, "is_inference_active", return_value=True), \
         patch.object(llm_client, "cancel_current_inference") as cancel, \
         patch("httpx.AsyncClient", return_value=async_client), \
         patch("httpx.get", side_effect=AssertionError("blocking call in async route")):
        resp = await client.post("/api/chat", json={"question": "hi"})

    assert _answer(resp.text)["answer"] == "Done"
    cancel.assert_called_once()
    async_client.get.assert_awaited()
    assert llm_client._priority_holders == 0
