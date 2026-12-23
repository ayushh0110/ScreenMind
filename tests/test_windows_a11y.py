"""Text read from Windows apps: from UI Automation, or not at all."""
import contextlib
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from screenmind.engine.a11y_extractor import MAX_CHARS, A11yExtractor
from screenmind.platform_support import windows
from screenmind.platform_support.windows import WindowsAdapter
from screenmind.workers.analysis_worker import _extract_url

HWND = 1


def _control(name="", value=None, children=(), cls="", focus=False):
    def value_pattern():
        if value is None:
            raise LookupError("no ValuePattern")
        return SimpleNamespace(Value=value)
    return SimpleNamespace(Name=name, ClassName=cls, HasKeyboardFocus=focus,
                           GetValuePattern=value_pattern, GetChildren=lambda: list(children))


@pytest.fixture
def show(monkeypatch):
    """show(window) puts a window in front, as uiautomation sees it."""
    def _show(window):
        monkeypatch.setitem(sys.modules, "uiautomation", SimpleNamespace(
            ControlFromHandle=lambda hwnd: window() if callable(window) else window,
            GetRootControl=lambda: None, UIAutomationInitializerInThread=contextlib.nullcontext))
        return WindowsAdapter()
    return _show


def test_text_of_a_window(show):
    text = "same line\nsame line\nsame line"
    adapter = show(_control("notes.txt - Notepad", children=[_control("Text editor", value=text)]))
    assert adapter.extract_a11y_text(HWND) == (f"notes.txt - Notepad\nText editor\n{text}", "a11y-partial")


def test_browser_helper_windows_are_not_text(show):
    """Edge can have one per tab, all with this title."""
    page = _control("Page", children=[_control("Text on the page")])
    adapter = show(_control("Page - Edge", children=[_control("Chrome Legacy Window", children=[page])] * 8))
    text, _ = adapter.extract_a11y_text(HWND)
    assert "Text on the page" in text and "Chrome Legacy Window" not in text


@pytest.mark.parametrize("shown, address", [
    ("github.com/user/repo?tab=1#top", "https://github.com/user/repo?tab=1#top"),
    ("https://github.com/user", "https://github.com/user"),
    ("shop.example:8443", "https://shop.example:8443"),
    ("localhost.example.com/a", "https://localhost.example.com/a"),
    ("192.168.1.20/status", "http://192.168.1.20/status"),
    ("localhost:7777", None),  # Never stored as a page's address
    ("about:blank", None),
    ("chrome://settings", None),
    ("C:/notes/file.html", None),
    ("weather in rome", None),
    ("what is node.js", None),
])
def test_address_of_the_page(show, shown, address):
    """Chrome shows "github.com/user", without the "https://"."""
    bar = _control("Address and search bar", value=shown, cls="OmniboxViewViews")
    text, _ = show(_control("Page - Google Chrome", children=[bar])).extract_a11y_text(HWND)
    assert _extract_url(text) == address


def test_only_the_address_bar_is_an_address(show):
    typing = _control("Address and search bar", value="node.js", cls="OmniboxViewViews", focus=True)
    field = _control("File name", value="setup.py", cls="Textfield")
    text, _ = show(_control("Page - Google Chrome", children=[typing, field])).extract_a11y_text(HWND)
    assert text.splitlines()[-3:] == ["node.js", "File name", "setup.py"]


@pytest.mark.parametrize("error", [ImportError("not installed"), OSError("COM is broken")])
def test_without_uiautomation_ocr_does_the_work(monkeypatch, caplog, error):
    """Child window titles were used instead: never the page, but taken for it."""
    class Broken:
        def find_spec(self, name, path=None, target=None):
            if name == "uiautomation":
                raise error
    monkeypatch.delitem(sys.modules, "uiautomation", raising=False)
    monkeypatch.setattr(sys, "meta_path", [Broken()] + sys.meta_path)
    adapter = WindowsAdapter()
    assert [adapter.extract_a11y_text(HWND) for _ in range(3)] == [(None, "none")] * 3
    assert adapter.is_a11y_available() is False
    assert caplog.text.count("using OCR only") == 1


def test_frozen_program_is_left_alone(show, monkeypatch):
    asked = []
    adapter = show(lambda: asked.append(1))
    monkeypatch.setattr(adapter, "_is_frozen", lambda hwnd: True)
    assert adapter.extract_a11y_text(HWND) == (None, "none")
    assert not asked


def test_program_that_freezes_while_read(show, monkeypatch):
    """Capture goes on, with what was read so far."""
    monkeypatch.setattr(windows, "_READ_SECONDS", 0.2)
    answers = threading.Event()

    class Freezes:
        @property
        def Name(self):
            answers.wait(10)
            return "Read later"

    adapter = show(_control("A window with a long title", children=[Freezes()]))
    start = time.monotonic()
    assert adapter.extract_a11y_text(HWND) == ("A window with a long title", "a11y-partial")
    assert adapter.extract_a11y_text(HWND) == (None, "none")  # No second thread stuck on it
    assert time.monotonic() - start < 2

    answers.set()
    adapter._reader.join(5)
    assert adapter.extract_a11y_text(HWND)[0].splitlines() == ["A window with a long title", "Read later"]


def test_reading_stops_when_time_is_up(show, monkeypatch):
    monkeypatch.setattr(windows, "_READ_SECONDS", 0.2)
    read = []

    class Slow:
        @property
        def Name(self):
            time.sleep(0.02)
            read.append(1)
            return f"Row number {len(read)}"

    adapter = show(_control("A window with a long title", children=[Slow() for _ in range(400)]))
    text, _ = adapter.extract_a11y_text(HWND)
    adapter._reader.join(5)
    assert "Row number 1" in text and len(read) < 50


def test_long_files_are_cut(show, monkeypatch):
    lines = [f"{i:06} a line of a very long log file" for i in range(20_000)]
    extractor = A11yExtractor()
    extractor._adapter = show(_control("server.log", children=[_control("Editor", value="\r".join(lines))]))
    text, _ = extractor.extract_text(HWND)
    assert MAX_CHARS - 100 < len(text) <= MAX_CHARS
    assert text.splitlines()[-1] in lines  # Whole lines only
