"""Tests for AudioWorker._generate_summary — what is stored when the model replies."""

import logging
from datetime import datetime
from unittest.mock import patch

import pytest

import screenmind.workers.audio_worker as aw

PLACEHOLDER = "⏳ Generating summary..."
LONG = "".join(f"segment {i} ".ljust(3000, "x") for i in range(1, 5))  # 4 parts
SHORT = "You: let's ship the release on Friday."
NO_PARTS = "❌ Summary failed: no part of the meeting could be summarized"
EMPTY_FINAL = "❌ Summary failed: the model returned an empty summary"
FINAL = "TOPICS DISCUSSED:\n- release plan\n\nACTION ITEMS:\n- [You] ship on Friday"


@pytest.fixture
def worker(db):
    with patch("screenmind.engine.llm_client.is_available", return_value=False):
        return aw.AudioWorker(database=db)


@pytest.fixture
def meeting_id(db):
    return db.insert_meeting(datetime(2026, 1, 5, 10), "Zoom", LONG, PLACEHOLDER)


def run(worker, meeting_id, transcript, replies):
    """Run the summary with a fake model; each call takes the next reply in order."""
    calls = []

    def fake_generate(**kwargs):
        calls.append(kwargs)
        reply = replies[len(calls) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    with patch("screenmind.engine.llm_client.generate", side_effect=fake_generate):
        worker._generate_summary(meeting_id, transcript)
    return worker._db.get_meeting_by_id(meeting_id)["summary"], calls


def test_all_parts_summarized_combines_normally(worker, meeting_id):
    parts = [f"Part {i} notes." for i in range(1, 5)]
    stored, calls = run(worker, meeting_id, LONG, parts + [f"  {FINAL}\n"])

    assert stored == FINAL
    assert len(calls) == 5
    combined = "\n\n".join(f"--- Part {i} ---\nPart {i} notes." for i in range(1, 5))
    assert f"Combined meeting summaries:\n{combined}\n" in calls[4]["prompt"]
    assert [c["max_tokens"] for c in calls] == [2048] * 5


def test_empty_part_logged_and_counted(worker, meeting_id, caplog):
    caplog.set_level(logging.WARNING, logger="screenmind.workers.audio_worker")
    replies = ["Part 1 notes.", "", "Part 3 notes.", "Part 4 notes.", FINAL]
    stored, calls = run(worker, meeting_id, LONG, replies)

    assert "Chunk 2/4 summary was empty" in caplog.text
    assert stored.endswith("is missing 1 of 4 parts that could not be summarized.")
    assert "--- Part 2 ---" not in calls[4]["prompt"]


def test_all_parts_empty_stores_failure_no_final_call(worker, meeting_id, caplog):
    caplog.set_level(logging.WARNING, logger="screenmind.workers.audio_worker")
    replies = ["", "   ", None, RuntimeError("timeout"), "Please provide the meeting content."]
    stored, calls = run(worker, meeting_id, LONG, replies)

    assert stored == NO_PARTS
    assert len(calls) == 4
    assert "No summary text for any of the 4 chunks" in caplog.text


@pytest.mark.parametrize("transcript, replies", [
    (SHORT, ["  \n"]),
    (LONG, ["Part 1.", "Part 2.", "Part 3.", "Part 4.", ""]),
], ids=["short", "long"])
def test_empty_final_reply_stores_failure_not_placeholder(worker, meeting_id,
                                                          transcript, replies):
    stored, _ = run(worker, meeting_id, transcript, replies)

    assert stored == EMPTY_FINAL


@pytest.mark.parametrize("replies, note, in_final, not_in_final", [
    (["Part 1.", RuntimeError("timeout"), "", "Part 4."],
     "is missing 2 of 4 parts that could not be summarized.",
     ["--- Part 1 ---", "--- Part 4 ---"], ["(Summary failed)", "--- Part 2 ---"]),
    (["x" * 1500, "y" * 1500, "z" * 1500, "w" * 1500],
     "covers only the first 2 of 4 parts of this meeting.",
     ["--- Part 2 ---\n" + "y" * 1500], ["--- Part 3 ---"]),
    (["x" * 1500, "", "z" * 1500, "w" * 1500],
     "covers only the first 3 of 4 parts of this meeting and "
     "is missing 1 of 4 parts that could not be summarized.",
     ["--- Part 3 ---\n" + "z" * 1500], ["--- Part 2 ---", "--- Part 4 ---"]),
], ids=["missing", "cut", "missing-and-cut"])
def test_partial_coverage_adds_closing_note(worker, meeting_id, replies, note,
                                            in_final, not_in_final):
    stored, calls = run(worker, meeting_id, LONG, replies + [FINAL])

    final_prompt = calls[4]["prompt"]
    for text in in_final:
        assert text in final_prompt
    for text in not_in_final:
        assert text not in final_prompt
    assert stored == f"{FINAL}\n\nNote: this summary {note}"


def test_short_transcript_path_unchanged_except_limit(worker, meeting_id):
    stored, calls = run(worker, meeting_id, SHORT, [f"\n{FINAL}  "])

    assert stored == FINAL
    assert len(calls) == 1
    assert f"Meeting transcript:\n{SHORT}\n" in calls[0]["prompt"]
    assert calls[0]["temperature"] == 0.3
    assert calls[0]["max_tokens"] == 2048


@pytest.mark.parametrize("transcript", [SHORT, LONG], ids=["short", "long"])
def test_generate_summary_never_raises_on_model_error(worker, meeting_id, transcript):
    stored, _ = run(worker, meeting_id, transcript, [RuntimeError("server down")] * 5)

    assert stored.startswith("❌ Summary failed: ")
