"""Tests for privacy/data_filter.py — sensitive data redaction."""

from screenmind.privacy.data_filter import filter_sensitive_text, parse_enabled_types


def test_redact_credit_card():
    text = "My card is 4111-1111-1111-1111 thanks"
    result = filter_sensitive_text(text, ["credit_card"])
    assert "[REDACTED:card]" in result["clean_text"]
    assert "4111" not in result["clean_text"]
    assert result["redacted_count"] == 1
    assert "credit_card" in result["types_found"]


def test_credit_card_luhn_rejects_random_16_digits():
    """16-digit numbers that fail Luhn checksum are NOT redacted."""
    text = "tracking number: 1234-5678-9012-3456"
    result = filter_sensitive_text(text, ["credit_card"])
    assert result["redacted_count"] == 0
    assert "1234-5678-9012-3456" in result["clean_text"]


def test_credit_card_luhn_accepts_valid_mastercard():
    """Valid Mastercard test number passes Luhn."""
    text = "pay with 5500-0000-0000-0004"
    result = filter_sensitive_text(text, ["credit_card"])
    assert "[REDACTED:card]" in result["clean_text"]


def test_redact_ssn():
    text = "SSN: 123-45-6789"
    result = filter_sensitive_text(text, ["ssn"])
    assert "[REDACTED:ssn]" in result["clean_text"]
    assert "123-45-6789" not in result["clean_text"]


def test_redact_api_key_openai():
    text = "key: sk-abcdefghijklmnopqrstuvwxyz1234567890"
    result = filter_sensitive_text(text, ["api_key"])
    assert "[REDACTED:key]" in result["clean_text"]


def test_redact_api_key_github():
    text = "token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij"
    result = filter_sensitive_text(text, ["api_key"])
    assert "[REDACTED:key]" in result["clean_text"]


def test_redact_password():
    text = "password: mysecretpass123"
    result = filter_sensitive_text(text, ["password"])
    assert "[REDACTED:password]" in result["clean_text"]
    assert "mysecretpass123" not in result["clean_text"]


def test_no_redaction_clean_text():
    text = "Just a normal sentence about coding in Python."
    result = filter_sensitive_text(text, ["credit_card", "ssn", "api_key", "password"])
    assert result["clean_text"] == text
    assert result["redacted_count"] == 0
    assert result["types_found"] == []


def test_empty_text():
    result = filter_sensitive_text("", ["credit_card"])
    assert result["clean_text"] == ""
    assert result["redacted_count"] == 0


def test_none_text():
    result = filter_sensitive_text(None, ["credit_card"])
    assert result["clean_text"] == ""


def test_multiple_redactions():
    text = "Card: 4111 1111 1111 1111, SSN: 999-88-7777, key: sk-AAAABBBBCCCCDDDDEEEEFFFFGGGG"
    result = filter_sensitive_text(text, ["credit_card", "ssn", "api_key"])
    assert result["redacted_count"] == 3
    assert len(result["types_found"]) == 3


def test_parse_enabled_types():
    assert parse_enabled_types("credit_card,ssn") == ["credit_card", "ssn"]
    assert parse_enabled_types("") == ["credit_card", "ssn", "api_key", "jwt", "password"]
    assert parse_enabled_types("invalid,credit_card") == ["credit_card"]


# ── New pattern coverage ──────────────────────────────────────────────


def test_redact_anthropic_key():
    text = "key: sk-ant-api03-AAAABBBBCCCCDDDDEEEEFFFFGGGG-1234567890"
    result = filter_sensitive_text(text, ["api_key"])
    assert "[REDACTED:key]" in result["clean_text"]
    assert "sk-ant-" not in result["clean_text"]


def test_redact_stripe_live_key():
    text = "STRIPE_KEY=" + "sk_live_" + "A" * 24  # build key dynamically to avoid GitHub push protection
    result = filter_sensitive_text(text, ["api_key"])
    assert "[REDACTED:key]" in result["clean_text"]
    assert "sk_live_" not in result["clean_text"]


def test_redact_stripe_test_key():
    text = "key: " + "sk_test_" + "A" * 24  # dynamic to avoid GitHub push protection
    result = filter_sensitive_text(text, ["api_key"])
    assert "[REDACTED:key]" in result["clean_text"]


def test_redact_stripe_publishable_key():
    text = "pk_live_" + "A" * 24 + " in the frontend"
    result = filter_sensitive_text(text, ["api_key"])
    assert "[REDACTED:key]" in result["clean_text"]


def test_redact_github_fine_grained_pat():
    text = "token: github_pat_AAAA_BBBBCCCCDDDDEEEEFFFFGGGG"
    result = filter_sensitive_text(text, ["api_key"])
    assert "[REDACTED:key]" in result["clean_text"]
    assert "github_pat_" not in result["clean_text"]


def test_redact_github_oauth_token():
    text = "gho_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ" + "abcdefghij1234"
    result = filter_sensitive_text(text, ["api_key"])
    assert "[REDACTED:key]" in result["clean_text"]


def test_redact_notion_key():
    text = "NOTION_KEY=" + "ntn_" + "A" * 24
    result = filter_sensitive_text(text, ["api_key"])
    assert "[REDACTED:key]" in result["clean_text"]


def test_redact_webhook_secret():
    text = "webhook: " + "whsec_" + "A" * 24  # build dynamically to avoid GitHub push protection
    result = filter_sensitive_text(text, ["api_key"])
    assert "[REDACTED:key]" in result["clean_text"]


def test_redact_jwt_token():
    text = "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    result = filter_sensitive_text(text, ["jwt"])
    assert "[REDACTED:jwt]" in result["clean_text"]
    assert "eyJ" not in result["clean_text"]


def test_jwt_not_triggered_by_short_strings():
    """Short 'eyJ' strings that aren't JWTs should not match."""
    text = "the eyJ fragment alone is not a JWT"
    result = filter_sensitive_text(text, ["jwt"])
    assert result["redacted_count"] == 0


def test_redact_aws_access_key():
    text = "AWS_KEY=" + "AKIA" + "IOSFODNN7EXAMPLE"
    result = filter_sensitive_text(text, ["api_key"])
    assert "[REDACTED:key]" in result["clean_text"]


def test_redact_slack_token():
    text = "SLACK=xoxb-123456789012-abcdefghij"
    result = filter_sensitive_text(text, ["api_key"])
    assert "[REDACTED:key]" in result["clean_text"]


def test_redact_gitlab_token():
    text = "token: " + "glpat-" + "A" * 24
    result = filter_sensitive_text(text, ["api_key"])
    assert "[REDACTED:key]" in result["clean_text"]


def test_email_not_redacted_by_default():
    """Email is defined but not in the default enabled list."""
    text = "contact me at user@example.com"
    result = filter_sensitive_text(text)  # uses defaults
    assert "user@example.com" in result["clean_text"]


def test_email_redacted_when_enabled():
    text = "contact me at user@example.com"
    result = filter_sensitive_text(text, ["email"])
    assert "[REDACTED:email]" in result["clean_text"]



# ── OCR boxes and derived text ───────────────────────────────────────

from screenmind.privacy.data_filter import redact_ocr_boxes, redact_text


def test_redact_ocr_boxes_redacts_each_box_and_keeps_geometry():
    boxes = [
        {"box": [[0, 0], [10, 0], [10, 5], [0, 5]], "text": "4111 1111 1111 1111", "conf": 0.9},
        {"box": [[0, 9], [10, 9], [10, 14], [0, 14]], "text": "Inbox", "conf": 0.8},
    ]
    out = redact_ocr_boxes(boxes)
    assert out[0]["text"] == "[REDACTED:card]"
    assert out[0]["box"] == boxes[0]["box"] and out[0]["conf"] == 0.9
    assert out[1] == boxes[1]
    # The input is not modified
    assert boxes[0]["text"] == "4111 1111 1111 1111"


def test_redact_ocr_boxes_respects_enabled_types():
    boxes = [{"box": [], "text": "123-45-6789", "conf": 1.0}]
    assert redact_ocr_boxes(boxes, ["credit_card"])[0]["text"] == "123-45-6789"
    assert redact_ocr_boxes(boxes, ["ssn"])[0]["text"] == "[REDACTED:ssn]"


def test_redact_ocr_boxes_tolerates_odd_input():
    assert redact_ocr_boxes(None) is None
    assert redact_ocr_boxes([]) == []
    odd = [{"box": []}, {"text": None}, "not a box"]
    assert redact_ocr_boxes(odd) == odd


def test_redact_text():
    assert redact_text(None) is None
    assert redact_text("") == ""
    assert redact_text("ssn 123-45-6789") == "ssn [REDACTED:ssn]"
    assert redact_text("nothing here") == "nothing here"


# ── Secrets split across OCR boxes ───────────────────────────────────

def _box(x, y, text):
    return {"box": [[x, y], [x + 80, y], [x + 80, y + 20], [x, y + 20]], "text": text, "conf": 0.9}


def _texts(boxes):
    return [b["text"] for b in redact_ocr_boxes(boxes)]


def test_card_split_across_boxes_on_one_row():
    assert _texts([_box(0, 0, "4111 1111"), _box(90, 2, "1111 1111")]) == ["[REDACTED:card]"] * 2


def test_card_split_across_rows():
    """Plain OCR text joins boxes with newlines, so this is redacted there too."""
    assert _texts([_box(0, 0, "4111 1111"), _box(0, 40, "1111 1111")]) == ["[REDACTED:card]"] * 2


def test_password_label_and_value_in_separate_boxes():
    assert _texts([_box(0, 0, "Password:"), _box(200, 0, "hunter2222")]) == ["[REDACTED:password]"] * 2


def test_card_in_its_own_box_next_to_another_number_is_found():
    """'2024 4111 1111 1111' fails Luhn, but the card's own box is checked alone."""
    assert _texts([_box(0, 0, "2024"), _box(50, 0, "4111 1111 1111 1111")]) == ["2024", "[REDACTED:card]"]


def test_rows_of_numbers_are_not_rescanned_for_cards():
    """Rejected digit groups aren't re-checked from an overlapping start:
    in a row of numbers, every 4-group window would get a 1-in-10 chance
    to pass Luhn and be redacted."""
    # "2014 2015 2016 2017" fails Luhn; the overlapping "2015 2016 2017 2018" passes
    assert redact_text("2014 2015 2016 2017 2018") == "2014 2015 2016 2017 2018"
    years = [_box(60 * i, 0, str(2014 + i)) for i in range(5)]
    assert _texts(years) == ["2014", "2015", "2016", "2017", "2018"]


def test_split_number_failing_luhn_is_kept():
    assert _texts([_box(0, 0, "1234 5678"), _box(90, 0, "1234 5678")]) == ["1234 5678", "1234 5678"]


def test_unrelated_neighbouring_boxes_are_kept():
    boxes = [_box(0, 0, "Inbox"), _box(90, 0, "Settings"), _box(0, 40, "Total: 42")]
    assert _texts(boxes) == ["Inbox", "Settings", "Total: 42"]


def test_split_secret_respects_enabled_types():
    boxes = [_box(0, 0, "4111 1111"), _box(90, 0, "1111 1111")]
    assert [b["text"] for b in redact_ocr_boxes(boxes, ["ssn"])] == ["4111 1111", "1111 1111"]


def test_boxes_without_geometry_still_covered_in_ocr_order():
    boxes = [{"text": "4111 1111"}, {"text": "1111 1111"}]
    assert [b["text"] for b in redact_ocr_boxes(boxes)] == ["[REDACTED:card]"] * 2


def test_label_and_value_on_one_row_when_ocr_reads_the_value_first():
    """Seen with real EasyOCR on a form: OCR order was value, label, next line.
    Reading order pairs the label with the next line; the screen row still
    pairs it with its value, so neither the boxes nor the plain text keep it."""
    from screenmind.privacy.data_filter import DEFAULT_TYPES, redact_extracted
    boxes = [_box(700, 300, "hunter2222"), _box(60, 302, "Password:"),
             _box(60, 440, "Ship to: 221B Baker Street")]
    assert "hunter2222" not in " ".join(_texts(boxes))

    text, clean = redact_extracted("\n".join(b["text"] for b in boxes), boxes, list(DEFAULT_TYPES))
    assert "hunter2222" not in text
    assert "221B Baker Street" in text
    assert [b["box"] for b in clean] == [b["box"] for b in boxes]


def test_text_not_built_from_the_boxes_is_filtered_as_it_is():
    """Accessibility text (or OCR merged with it) isn't replaced by the boxes."""
    from screenmind.privacy.data_filter import redact_extracted
    text, _ = redact_extracted("SSN 123-45-6789 in a form", [_box(0, 0, "Inbox")], ["ssn"])
    assert text == "SSN [REDACTED:ssn] in a form"
