"""Dashboard shows when the opt-in remote model sends data off-device.

No JS test runner in this repo, so these check the shipped static files.
"""

from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "screenmind" / "api" / "static"


def test_index_has_hidden_remote_indicator():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'id="remote-indicator"' in html
    tag = html.split('id="remote-indicator"', 1)[1].split(">", 1)[0]
    assert "hidden" in tag  # off by default — local mode shows nothing


def test_core_js_toggles_indicator_from_status():
    js = (STATIC / "js" / "core.js").read_text(encoding="utf-8")
    assert "s.model.remote" in js
    assert "remote-indicator" in js
    assert "leaves this device" in js
