"""
Sensitive Data Filter
Detects and redacts credit cards, SSNs, API keys, passwords from OCR text
before it's stored in the database or passed to AI models.
"""

import logging
import re
from typing import Optional

from screenmind.engine.layout_analyzer import group_into_rows

logger = logging.getLogger("screenmind.privacy.data_filter")


# ── Pattern Definitions ──────────────────────────────────────────────

def _luhn_check(number: str) -> bool:
    """Validate a credit card number using the Luhn algorithm."""
    digits = [int(d) for d in number if d.isdigit()]
    if len(digits) < 13 or len(digits) > 19:
        return False
    checksum = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        checksum += d
    return checksum % 10 == 0


# Types applied when none are configured (email is opt-in)
DEFAULT_TYPES = ("credit_card", "ssn", "api_key", "jwt", "password")


PATTERNS = {
    "credit_card": {
        "label": "Credit Card",
        "regex": re.compile(
            r"\b(?:\d{4}[\s\-]?){3}\d{4}\b"
        ),
        "replacement": "[REDACTED:card]",
        "validator": _luhn_check,
    },
    "ssn": {
        "label": "SSN",
        "regex": re.compile(
            r"\b\d{3}-\d{2}-\d{4}\b"
        ),
        "replacement": "[REDACTED:ssn]",
    },
    "api_key": {
        "label": "API Key",
        "regex": re.compile(
            r"\b(?:"
            r"sk-ant-[A-Za-z0-9\-]{20,}"    # Anthropic (before sk- to prevent false match)
            r"|sk-[A-Za-z0-9]{20,}"          # OpenAI
            r"|sk_live_[A-Za-z0-9]{20,}"     # Stripe live
            r"|sk_test_[A-Za-z0-9]{20,}"     # Stripe test
            r"|pk_live_[A-Za-z0-9]{20,}"     # Stripe publishable
            r"|ghp_[A-Za-z0-9]{36,}"         # GitHub PAT
            r"|github_pat_[A-Za-z0-9_]{20,}" # GitHub fine-grained PAT
            r"|gho_[A-Za-z0-9]{36,}"         # GitHub OAuth
            r"|AKIA[A-Z0-9]{16}"             # AWS Access Key
            r"|xox[bps]-[A-Za-z0-9\-]{10,}"  # Slack
            r"|glpat-[A-Za-z0-9\-]{20,}"     # GitLab
            r"|AIza[A-Za-z0-9\-_]{35}"       # Google API
            r"|whsec_[A-Za-z0-9]{20,}"       # Webhook secrets
            r"|ntn_[A-Za-z0-9]{20,}"         # Notion
            r")\b",
            re.ASCII,
        ),
        "replacement": "[REDACTED:key]",
    },
    "jwt": {
        "label": "JWT Token",
        "regex": re.compile(
            r"\beyJ[A-Za-z0-9_-]{20,}\.eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\b"
        ),
        "replacement": "[REDACTED:jwt]",
    },
    "password": {
        "label": "Password",
        "regex": re.compile(
            r"(?i)(?:password|passwd|pwd|secret|token|api.?key)"
            r"\s*[:=]\s*"
            r"[\"']?(\S{4,})[\"']?",
        ),
        "replacement": r"[REDACTED:password]",
    },
    "email": {
        "label": "Email Address",
        "regex": re.compile(
            r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Z|a-z]{2,}\b"
        ),
        "replacement": "[REDACTED:email]",
    },
}


def filter_sensitive_text(
    text: str,
    enabled_types: Optional[list] = None,
) -> dict:
    """
    Scan text and redact sensitive data.

    Args:
        text: Raw OCR / organized text
        enabled_types: List of pattern keys to apply.
            Defaults to ["credit_card", "ssn", "api_key", "jwt", "password"]

    Returns:
        {
            "clean_text": "...",
            "redacted_count": 3,
            "types_found": ["credit_card", "api_key"],
            "details": [
                {"type": "credit_card", "count": 2},
                {"type": "api_key", "count": 1},
            ]
        }
    """
    if not text:
        return {
            "clean_text": text or "",
            "redacted_count": 0,
            "types_found": [],
            "details": [],
        }

    clean, total_redacted, types_found, details = _apply_patterns(text, enabled_types)

    if total_redacted > 0:
        logger.info(f"Redacted {total_redacted} sensitive item(s): {', '.join(types_found)}")

    return {
        "clean_text": clean,
        "redacted_count": total_redacted,
        "types_found": types_found,
        "details": details,
    }


def _find_matches(pattern_info: dict, text: str) -> list:
    """(start, end) spans of the pattern's matches in text that pass its
    validator (Luhn for cards), if it has one.

    Matches don't overlap: after a rejected match the scan carries on from
    its end, as re.sub does. Re-checking overlapping digit groups would find
    a card glued to a preceding 4-digit number ("2024 4111 1111 1111 1111"),
    but it more than doubles false positives on rows of numbers (years,
    amounts), so that case is only caught when OCR reads the card as a box
    of its own.
    """
    validator = pattern_info.get("validator")
    return [m.span() for m in pattern_info["regex"].finditer(text)
            if validator is None or validator(m.group())]


def _replace_spans(text: str, spans: list, replacement: str) -> str:
    """Replace non-overlapping (start, end) spans of text with replacement."""
    parts = []
    last = 0
    for start, end in sorted(spans):
        parts.append(text[last:start])
        parts.append(replacement)
        last = end
    parts.append(text[last:])
    return "".join(parts)


def _apply_patterns(text: str, enabled_types: Optional[list]):
    """Redact text. Returns (clean_text, redacted_count, types_found, details)."""
    if enabled_types is None:
        enabled_types = list(DEFAULT_TYPES)

    clean = text
    total_redacted = 0
    types_found = []
    details = []

    for ptype in enabled_types:
        pattern_info = PATTERNS.get(ptype)
        if not pattern_info:
            continue
        spans = _find_matches(pattern_info, clean)
        if spans:
            clean = _replace_spans(clean, spans, pattern_info["replacement"])
            total_redacted += len(spans)
            types_found.append(ptype)
            details.append({"type": ptype, "count": len(spans)})

    return clean, total_redacted, types_found, details


def redact_text(text: Optional[str], enabled_types: Optional[list] = None) -> Optional[str]:
    """Redact one piece of text and return it (None and "" pass through).

    Quieter than filter_sensitive_text(): logs at debug level only, for use on
    text derived from something already filtered and logged (organized text,
    model output).
    """
    if not text:
        return text
    clean, count, types_found, _ = _apply_patterns(text, enabled_types)
    if count:
        logger.debug(f"Redacted {count} item(s) from derived text: {', '.join(types_found)}")
    return clean


def redact_ocr_boxes(boxes: Optional[list], enabled_types: Optional[list] = None) -> Optional[list]:
    """Return a copy of OCR boxes ({"box", "text", "conf"} dicts) with
    sensitive text redacted. The input is not modified.

    The boxes are stored (search highlighting) and the layout-organized text
    is built from them, so they need the same filtering as the plain OCR text
    — including secrets that OCR split across boxes, like a card number read
    as "4111 1111" + "1111 1111", or a "Password:" label and its value. Three
    passes:
      1. each box on its own;
      2. boxes in OCR order, one per line — how the plain OCR text joins them;
      3. boxes in screen rows, left to right — how organized text joins them.
    In passes 2 and 3 every box a match touches is redacted. Both passes look
    at the boxes as pass 1 left them, and the union of what they find is
    redacted: run one after the other, a false pairing in pass 2 (a
    "Password:" label and the next line in OCR order) would rewrite the label
    so pass 3 could no longer pair it with its value on the same row.
    """
    if not boxes:
        return boxes
    types = list(DEFAULT_TYPES) if enabled_types is None else enabled_types
    texts = [b.get("text") if isinstance(b, dict) and isinstance(b.get("text"), str) else None
             for b in boxes]

    total = 0
    for i, text in enumerate(texts):
        if text:
            texts[i], count, _, _ = _apply_patterns(text, types)
            total += count
    marks = [[] for _ in texts]
    total += _mark_across_boxes(texts, [list(range(len(boxes)))], "\n", types, marks)
    total += _mark_across_boxes(texts, _screen_rows(boxes, texts), " ", types, marks)
    for i, box_marks in enumerate(marks):
        if box_marks:
            texts[i] = _replace_marked(texts[i], box_marks)

    if total:
        logger.debug(f"Redacted {total} item(s) in OCR boxes")
    return [{**box, "text": text} if text is not None and text != box.get("text") else box
            for box, text in zip(boxes, texts)]


def _mark_across_boxes(texts: list, groups: list, sep: str, types: list, marks: list) -> int:
    """Join each group's box texts with sep and find matches. The part of
    every box a match touches is added to marks[i] as (start, end,
    replacement); texts aren't changed. Returns the number of matches."""
    total = 0
    for group in groups:
        indices = [i for i in group if texts[i]]
        if len(indices) < 2:
            continue  # A single box was already handled on its own
        box_spans = []  # (box index, start, end) within the joined text
        offset = 0
        for i in indices:
            box_spans.append((i, offset, offset + len(texts[i])))
            offset += len(texts[i]) + len(sep)
        joined = sep.join(texts[i] for i in indices)
        for ptype in types:
            pattern_info = PATTERNS.get(ptype)
            if not pattern_info:
                continue
            matches = _find_matches(pattern_info, joined)
            total += len(matches)
            for ms, me in matches:
                for i, start, end in box_spans:
                    if ms < end and me > start:
                        marks[i].append((max(ms, start) - start, min(me, end) - start,
                                         pattern_info["replacement"]))
    return total


def _replace_marked(text: str, marks: list) -> str:
    """Replace the (start, end, replacement) parts of text. Overlapping marks
    are merged and take the replacement of the one that starts first."""
    merged = []
    for start, end, replacement in sorted(marks):
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end, replacement])
    parts, last = [], 0
    for start, end, replacement in merged:
        parts.append(text[last:start])
        parts.append(replacement)
        last = end
    parts.append(text[last:])
    return "".join(parts)


def _screen_rows(boxes: list, texts: list) -> list:
    """Indices of boxes grouped into screen rows (same grouping as the
    layout-organized text), each row ordered left to right."""
    positioned = []
    for i, box in enumerate(boxes):
        if not texts[i]:
            continue
        try:
            x, y = float(box["box"][0][0]), float(box["box"][0][1])
        except (KeyError, IndexError, TypeError, ValueError):
            continue  # No usable geometry: covered by passes 1 and 2 only
        positioned.append({"box": [[x, y]], "index": i})
    return [[b["index"] for b in sorted(row, key=lambda b: b["box"][0][0])]
            for row in group_into_rows(positioned)]


# ── Redaction before storage (analysis worker and re-analysis) ──────

def active_redaction_types(settings) -> Optional[list]:
    """Types to redact under the given settings, or None when the filter is off."""
    if not settings.sensitive_filter_enabled:
        return None
    return parse_enabled_types(settings.sensitive_filter_types)


def redact_extracted(text: Optional[str], boxes: Optional[list], enabled_types: list,
                     drop_on_error: bool = True):
    """Redact extracted screen text and its OCR boxes; returns (text, boxes).

    Fails closed: if the filter itself errors, both are dropped rather than
    stored unchecked. With drop_on_error=False the error is raised instead,
    for callers that would rather keep the data they already have.
    """
    try:
        clean_boxes = redact_ocr_boxes(boxes, enabled_types)
        if text and boxes and text == _ocr_join(boxes):
            # Plain OCR text is the boxes joined in OCR order (see ocr.py):
            # rebuild it from the redacted boxes so it gets the screen-row
            # pass too. OCR order doesn't always put a label next to its value.
            text = _ocr_join(clean_boxes)
        if text:
            text = filter_sensitive_text(text, enabled_types)["clean_text"]
        return text, clean_boxes
    except Exception as e:
        if not drop_on_error:
            raise
        logger.warning(f"Sensitive filter error, dropping extracted text: {e}")
        return None, None


def _ocr_join(boxes: list) -> str:
    """Box texts joined the way OCRExtractor builds its plain text."""
    return "\n".join(b["text"] for b in boxes
                     if isinstance(b, dict) and isinstance(b.get("text"), str))


def redact_analysis(analysis, enabled_types: list):
    """Return a copy of an ActivityRecord with the model's text fields redacted.

    Gemma reads the unredacted screenshot, so its visible-text snippets (and
    sometimes summary or scene description) can quote a secret on screen.
    """
    updates = {}
    for field in ("activity_summary", "detailed_context", "scene_description"):
        value = getattr(analysis, field)
        clean = redact_text(value, enabled_types)
        if clean != value:
            updates[field] = clean
    snippets = [redact_text(s, enabled_types) if isinstance(s, str) else s
                for s in analysis.visible_text_snippets]
    if snippets != analysis.visible_text_snippets:
        updates["visible_text_snippets"] = snippets
    return analysis.model_copy(update=updates) if updates else analysis


def parse_enabled_types(types_str: str) -> list:
    """Parse comma-separated filter types string into a list."""
    if not types_str:
        return list(DEFAULT_TYPES)
    return [t.strip() for t in types_str.split(",") if t.strip() in PATTERNS]
