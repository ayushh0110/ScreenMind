"""Tests for meeting summaries — what is asked of the model and what is stored."""

import logging
import re
from datetime import datetime
from unittest.mock import patch

import pytest

import screenmind.engine.meeting_summary as ms
import screenmind.workers.audio_worker as aw
from screenmind.config import settings
from screenmind.engine.llm_client import Reply

PLACEHOLDER = "⏳ Generating summary..."
LONG = "".join(f"segment {i} ".ljust(3000, "x") for i in range(1, 5))  # 4 parts
SHORT = "[You] let's ship the release on Friday."
NO_PARTS = "❌ Summary failed: no part of the meeting could be summarized"
EMPTY_FINAL = "❌ Summary failed: the model returned an empty summary"
FINAL = "TOPICS DISCUSSED:\n- release plan\n\nACTION ITEMS:\n- [You] ship on Friday"


@pytest.fixture(autouse=True)
def context_window(monkeypatch):
    monkeypatch.setattr(settings, "context_window", 6144)


@pytest.fixture
def worker(db):
    with patch("screenmind.engine.llm_client.is_available", return_value=False):
        return aw.AudioWorker(database=db)


@pytest.fixture
def meeting_id(db):
    return db.insert_meeting(datetime(2026, 1, 5, 10), "Zoom", LONG, PLACEHOLDER)


def run(worker, meeting_id, transcript, model):
    """Run the summary with a fake model: a list of replies in order, or a
    function that gets the prompt. Returns the stored summary and the calls."""
    calls = []

    def fake_chat_reply(messages, **kwargs):
        prompt = messages[0]["content"]
        calls.append({"prompt": prompt, **kwargs})
        reply = model(prompt) if callable(model) else model[len(calls) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, Reply) else Reply(reply, False)

    with patch("screenmind.engine.llm_client.chat_reply", side_effect=fake_chat_reply):
        worker._generate_summary(meeting_id, transcript)
    return worker._db.get_meeting_by_id(meeting_id)["summary"], calls


def is_part(prompt):
    return prompt.startswith("Summarize this portion")


def is_merge(prompt):
    return prompt.startswith("These are summaries of consecutive parts")


def part_number(prompt):
    return int(re.search(r"portion \((\d+)/", prompt).group(1))


# ── One request ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("transcript", [SHORT, "[You] hello there\n" * 600], ids=["short", "medium"])
def test_transcript_that_fits_is_summarized_in_one_request(worker, meeting_id, transcript):
    stored, calls = run(worker, meeting_id, transcript, [f"\n{FINAL}  "])

    assert stored == FINAL
    assert len(calls) == 1
    assert f"Meeting transcript:\n{transcript}\n" in calls[0]["prompt"]
    assert calls[0]["temperature"] == 0.3
    assert calls[0]["max_tokens"] == 2048
    assert calls[0]["thinking"] is False


# ── Parts ───────────────────────────────────────────────────────────────────

def test_all_parts_summarized_combines_normally(worker, meeting_id):
    parts = [f"Part {i} notes." for i in range(1, 5)]
    stored, calls = run(worker, meeting_id, LONG, parts + [f"  {FINAL}\n"])

    assert stored == FINAL
    assert len(calls) == 5
    assert all("at most 80 words" in c["prompt"] for c in calls[:4])
    combined = "\n\n".join(f"--- Part {i} ---\nPart {i} notes." for i in range(1, 5))
    assert f"Combined meeting summaries:\n{combined}\n" in calls[4]["prompt"]
    assert all(c["thinking"] is False for c in calls)


def test_empty_reply_is_asked_once_more(worker, meeting_id):
    replies = ["Part 1.", "", "Part 2.", "Part 3.", "Part 4.", "", FINAL]
    stored, calls = run(worker, meeting_id, LONG, replies)

    assert stored == FINAL
    assert calls[1]["prompt"] == calls[2]["prompt"]
    assert "--- Part 2 ---\nPart 2." in calls[-1]["prompt"]


def test_failed_parts_are_left_out_and_counted(worker, meeting_id, caplog):
    caplog.set_level(logging.WARNING, logger="screenmind.engine.meeting_summary")
    replies = ["Part 1.", RuntimeError("timeout"), "", " \n", "Part 4.", FINAL]
    stored, calls = run(worker, meeting_id, LONG, replies)

    assert "Part 2/4 failed: timeout" in caplog.text
    assert "Part 3/4 gave no text" in caplog.text
    assert "--- Part 1 ---\nPart 1.\n\n--- Part 4 ---\nPart 4.\n" in calls[-1]["prompt"]
    assert stored == (f"{FINAL}\n\nNote: this summary is missing 2 of 4 parts "
                      "that could not be summarized.")


def test_all_parts_failed_stores_failure_without_final_request(worker, meeting_id):
    def model(prompt):
        assert is_part(prompt)
        return {1: "", 2: "   ", 3: None, 4: RuntimeError("timeout")}[part_number(prompt)]

    stored, _ = run(worker, meeting_id, LONG, model)

    assert stored == NO_PARTS


@pytest.mark.parametrize("transcript", [SHORT, LONG], ids=["short", "long"])
def test_empty_final_reply_stores_failure_not_placeholder(worker, meeting_id, transcript):
    stored, _ = run(worker, meeting_id, transcript, lambda p: "Notes." if is_part(p) else "")

    assert stored == EMPTY_FINAL


@pytest.mark.parametrize("transcript", [SHORT, LONG], ids=["short", "long"])
def test_generate_summary_never_raises_on_model_error(worker, meeting_id, transcript):
    stored, _ = run(worker, meeting_id, transcript, lambda p: RuntimeError("server down"))

    assert stored.startswith("❌ Summary failed: ")


# ── Merging in groups ───────────────────────────────────────────────────────

@pytest.mark.parametrize("parts, rounds", [(20, 1), (400, 2)])
def test_long_meeting_covers_every_part(worker, meeting_id, parts, rounds):
    """Each part's marker must reach the final request, however long the meeting."""
    def model(prompt):
        if is_part(prompt):
            return f"<{part_number(prompt)}>".ljust(800, "x")
        if is_merge(prompt):
            # Ranges stand for the markers, to stay within the asked length
            numbers = [int(n) for n in re.findall(r"<(\d+)>", prompt)]
            return f"<{min(numbers)}> to <{max(numbers)}>".ljust(1500, "x")
        return FINAL

    stored, calls = run(worker, meeting_id, "x" * 3000 * parts, model)

    assert stored == FINAL  # nothing missing, so no note
    merges = [c["prompt"] for c in calls if is_merge(c["prompt"])]
    first_round = [p for p in merges if "--- Part 1 ---" in p or "--- Parts" not in p]
    seen = {int(n) for p in first_round + [calls[-1]["prompt"]] for n in re.findall(r"--- Part (\d+) ---", p)}
    assert seen == set(range(1, parts + 1))
    assert (len(merges) > len(first_round)) == (rounds > 1)
    labels = re.findall(r"--- Parts? (\d+)(?:-(\d+))? ---", calls[-1]["prompt"])
    spans = [(int(a), int(b or a)) for a, b in labels]
    assert spans[0][0] == 1 and spans[-1][1] == parts
    assert all(b + 1 == c for (_, b), (c, _) in zip(spans, spans[1:]))


def test_failed_merge_counts_every_part_it_covered(worker, meeting_id):
    def model(prompt):
        if is_part(prompt):
            return "" if part_number(prompt) == 2 else "x" * 800
        if is_merge(prompt):
            return "" if "--- Part 1 ---" in prompt else "Merged."
        return FINAL

    stored, calls = run(worker, meeting_id, "x" * 60_000, model)

    failed = next(c["prompt"] for c in calls if is_merge(c["prompt"]))
    lost = failed.count("--- Part ") + 1  # and part 2, which had failed before
    assert lost > 2
    assert f"is missing {lost} of 20 parts" in stored


def test_far_too_long_replies_are_shortened_and_noted(worker, meeting_id):
    """A model that ignores the asked length must not make merging go on forever."""
    stored, calls = run(worker, meeting_id, LONG, lambda p: "é" * 20_000)

    assert len(calls) < 10
    assert "may be incomplete" in stored


# ── Context window ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("window", [2048, 6144, 16384])
@pytest.mark.parametrize("line", [
    "[You] we ship it on Friday, Priya checks the numbers",
    "[You] हमें गुरुवार तक सर्च पेज पूरा करना है",
    "[You] 我们需要在星期四之前完成搜索页面",
], ids=["english", "hindi", "chinese"])
def test_every_request_fits_the_context_window(worker, meeting_id, monkeypatch, window, line):
    monkeypatch.setattr(settings, "context_window", window)
    transcript = "\n".join(f"{line} {i}" for i in range(3000))
    sent = []

    def model(prompt):
        if is_part(prompt):
            sent.append(prompt.split("Transcript segment:\n", 1)[1])
            return line * 8
        return line * 10 if is_merge(prompt) else FINAL

    stored, calls = run(worker, meeting_id, transcript, model)

    assert stored == FINAL
    assert "".join(sent) == transcript  # nothing skipped or repeated
    for call in calls:
        tokens = len(call["prompt"].encode("utf-8")) / ms.BYTES_PER_TOKEN
        assert tokens + call["max_tokens"] <= window


def test_parts_end_at_line_ends(worker, meeting_id):
    transcript = "\n".join(f"[Others] sentence number {i} is here" for i in range(600))
    _, calls = run(worker, meeting_id, transcript, lambda p: "Notes.")

    parts = [c["prompt"].split("Transcript segment:\n", 1)[1] for c in calls if is_part(c["prompt"])]
    assert len(parts) > 3
    assert all(p.startswith("[Others]") for p in parts)


# ── Replies that were cut off ───────────────────────────────────────────────

@pytest.mark.parametrize("cut", ["part", "final"])
def test_cut_off_reply_is_noted(worker, meeting_id, cut):
    def model(prompt):
        return Reply("Notes." if is_part(prompt) else FINAL, is_part(prompt) == (cut == "part"))

    stored, _ = run(worker, meeting_id, LONG, model)

    assert stored == (f"{FINAL}\n\nNote: this summary may be incomplete, "
                      "because a reply from the model was cut off.")


def test_note_names_both_problems(worker, meeting_id):
    replies = ["Part 1.", RuntimeError("timeout"), "Part 3.", "Part 4.", Reply(FINAL, True)]
    stored, _ = run(worker, meeting_id, LONG, replies)

    assert stored.endswith("Note: this summary is missing 1 of 4 parts that could not be summarized "
                           "and may be incomplete, because a reply from the model was cut off.")
