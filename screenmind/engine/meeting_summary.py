"""
Meeting Summary
Summarizes a meeting transcript of any length with the local model.

A transcript that fits in one request is summarized directly. A longer one is
split into parts, each part is summarized, and the part summaries are combined.
When those don't fit in one request either, neighbouring ones are merged in
groups first, so the end of a long meeting is never dropped.

Thinking is turned off for every request: it used up the token limit before the
summary started, and the summaries are as good without it.
"""

import logging
from typing import List, NamedTuple

from screenmind.config import settings
from screenmind.engine import llm_client

logger = logging.getLogger("screenmind.engine.meeting_summary")

# Longest transcript summarized in one request, and the length of each part
# of a longer one
SINGLE_REQUEST_BYTES = 12_000
PART_CHARS = 3000

# Length asked for when summarizing one part, or merging a group of parts
PART_WORDS = 80
GROUP_WORDS = 250

# Tokens are estimated from the UTF-8 size. Text takes 4 or more bytes per
# token in the languages tried, so 3 leaves some room.
BYTES_PER_TOKEN = 3
# Room for the instructions around the text
PROMPT_MARGIN_TOKENS = 300

PART_PROMPT = """Summarize this portion ({number}/{total}) of a meeting transcript in at most {words} words. \
Extract key topics, decisions, and action items. Keep names, dates and numbers.

Transcript segment:
{content}"""

GROUP_PROMPT = """These are summaries of consecutive parts of one meeting. \
Merge them into one summary in at most {words} words. \
Keep every decision and action item, with names, dates and numbers.

{content}"""

FINAL_PROMPT = """You are a meeting notes assistant. Summarize this meeting content into structured sections.
Be concise and actionable. Extract the key information.

{content}

Generate a structured summary with these exact sections:

TOPICS DISCUSSED:
- topic 1
- topic 2

PROBLEMS RAISED:
- problem (if any)

SOLUTIONS PROPOSED:
- solution (if any)

ACTION ITEMS:
- [Speaker] specific action item

If a section has no content, write "None discussed."
"""


class SummaryError(Exception):
    """No summary could be made. The message is shown to the user."""


class _PartSummary(NamedTuple):
    first: int   # first and last part covered: the same, unless merged
    last: int
    parts: int   # how many of those parts are really in the text
    text: str

    def render(self) -> str:
        label = f"Part {self.first}" if self.first == self.last else f"Parts {self.first}-{self.last}"
        return f"--- {label} ---\n{self.text}"


def summarize_meeting(transcript: str) -> str:
    """Return the summary, with a closing note if anything is missing from it.

    Raises SummaryError when the model returned no usable text, or the model
    client's error when the final request fails.
    """
    return _MeetingSummarizer(settings.context_window).summarize(transcript)


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def _join(summaries: List[_PartSummary]) -> str:
    return "\n\n".join(s.render() for s in summaries)


class _MeetingSummarizer:
    def __init__(self, context_window: int):
        # The prompt and the reply share the context window
        self._max_tokens = min(2048, context_window // 3)
        input_tokens = context_window - self._max_tokens - PROMPT_MARGIN_TOKENS
        self._input_bytes = input_tokens * BYTES_PER_TOKEN
        self._cut_off = False

    def summarize(self, transcript: str) -> str:
        if _size(transcript) <= min(SINGLE_REQUEST_BYTES, self._input_bytes):
            return self._final(f"Meeting transcript:\n{transcript}") + self._note(0, 0)

        parts = self._split(transcript)
        logger.info(f"Long transcript ({len(transcript)} chars): summarizing {len(parts)} parts")
        summaries = self._summarize_parts(parts)
        while len(summaries) > 1 and _size(_join(summaries)) > self._input_bytes:
            summaries = self._merge_groups(summaries)
        if not summaries:
            raise SummaryError("no part of the meeting could be summarized")

        summary = self._final(f"Combined meeting summaries:\n{_join(summaries)}")
        missing = len(parts) - sum(s.parts for s in summaries)
        return summary + self._note(missing, len(parts))

    def _split(self, transcript: str) -> List[str]:
        """Split into parts of about PART_CHARS, at line ends where possible."""
        # Smaller parts when the context window is small for this language
        bytes_per_char = _size(transcript) / len(transcript)
        size = min(PART_CHARS, int(self._input_bytes / bytes_per_char))
        parts = []
        start = 0
        while start < len(transcript):
            end = start + size
            if end < len(transcript):
                line_end = transcript.rfind("\n", start + size // 2, end)
                if line_end != -1:
                    end = line_end + 1
            parts.append(transcript[start:end])
            start = end
        return parts

    def _summarize_parts(self, parts: List[str]) -> List[_PartSummary]:
        summaries = []
        for number, content in enumerate(parts, 1):
            text = self._try_ask(f"Part {number}/{len(parts)}", PART_PROMPT.format(
                number=number, total=len(parts), words=PART_WORDS, content=content))
            if text:
                summaries.append(_PartSummary(number, number, 1, text))
        return summaries

    def _merge_groups(self, summaries: List[_PartSummary]) -> List[_PartSummary]:
        """Merge neighbouring summaries, as many at a time as fit in a request.

        Any two fit together (see _try_ask), so every round leaves fewer.
        """
        groups = [[summaries[0]]]
        for summary in summaries[1:]:
            if _size(_join(groups[-1] + [summary])) <= self._input_bytes:
                groups[-1].append(summary)
            else:
                groups.append([summary])
        logger.info(f"Merging {len(summaries)} part summaries into {len(groups)}")

        merged = []
        # Shorter when the context window is small, so that two still fit together
        words = min(GROUP_WORDS, self._input_bytes // 30)
        for group in groups:
            if len(group) == 1:
                merged.append(group[0])
                continue
            first, last = group[0].first, group[-1].last
            text = self._try_ask(f"Merging parts {first}-{last}",
                                 GROUP_PROMPT.format(words=words, content=_join(group)))
            if text:
                merged.append(_PartSummary(first, last, sum(s.parts for s in group), text))
        return merged

    def _final(self, content: str) -> str:
        summary = self._ask(FINAL_PROMPT.format(content=content))
        if not summary:
            raise SummaryError("the model returned an empty summary")
        return summary

    def _try_ask(self, what: str, prompt: str) -> str:
        """Ask for a part or group summary. Returns "" if that failed, so the
        rest of the meeting is still summarized."""
        try:
            text = self._ask(prompt)
        except Exception as e:
            logger.warning(f"{what} failed: {e}")
            return ""
        if not text:
            logger.warning(f"{what} gave no text")
            return ""
        # Far longer than asked for: keep any two small enough for one request
        limit = self._input_bytes // 2 - 50
        if _size(text) > limit:
            logger.warning(f"{what} gave a very long text, shortening it")
            text = text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
            self._cut_off = True
        return text

    def _ask(self, prompt: str) -> str:
        """Send one prompt, once more if the reply is empty."""
        for _ in range(2):
            reply = llm_client.chat_reply(
                [{"role": "user", "content": prompt}],
                temperature=0.3, max_tokens=self._max_tokens, thinking=False,
            )
            text = (reply.text or "").strip()
            if text:
                if reply.cut_off:
                    logger.warning("The model's reply reached the token limit")
                    self._cut_off = True
                return text
        return ""

    def _note(self, missing: int, total: int) -> str:
        facts = []
        if missing:
            facts.append(f"is missing {missing} of {total} parts that could not be summarized")
        if self._cut_off:
            facts.append("may be incomplete, because a reply from the model was cut off")
        return f"\n\nNote: this summary {' and '.join(facts)}." if facts else ""
