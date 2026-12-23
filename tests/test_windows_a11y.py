"""Text read from Windows apps: from UI Automation, or not at all."""
import sys
from types import SimpleNamespace

import pytest

from screenmind.platform_support.windows import WindowsAdapter


def _control(name="", value=None, children=()):
    def value_pattern():
        if value is None:
            raise LookupError("no ValuePattern")
        return SimpleNamespace(Value=value)
    return SimpleNamespace(Name=name, GetValuePattern=value_pattern, GetChildren=lambda: list(children))


@pytest.fixture
def show(monkeypatch):
    """show(window) puts a window in front, as uiautomation sees it."""
    def _show(window):
        monkeypatch.setitem(sys.modules, "uiautomation", SimpleNamespace(
            ControlFromHandle=lambda hwnd: window, GetForegroundControl=lambda: window))
        return WindowsAdapter()
    return _show


def test_text_of_a_window(show):
    text = "same line\nsame line\nsame line"
    adapter = show(_control("notes.txt - Notepad", children=[_control("Text editor", value=text)]))
    assert adapter.extract_a11y_text() == (f"notes.txt - Notepad\nText editor\n{text}", "a11y")


def test_browser_helper_windows_are_not_text(show):
    """Edge can have one per tab, all with this title."""
    page = _control("Page", children=[_control("Text on the page")])
    adapter = show(_control("Page - Edge", children=[_control("Chrome Legacy Window", children=[page])] * 8))
    text, _ = adapter.extract_a11y_text()
    assert "Text on the page" in text and "Chrome Legacy Window" not in text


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
    assert [adapter.extract_a11y_text() for _ in range(3)] == [(None, "none")] * 3
    assert adapter.is_a11y_available() is False
    assert caplog.text.count("using OCR only") == 1
