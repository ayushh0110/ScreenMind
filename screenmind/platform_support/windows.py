"""
Windows Platform Adapter
Uses Win32 APIs (ctypes) for window detection and UI Automation for a11y.
"""

import logging
import os
import re
import sys
import threading
import time
from typing import Optional, Tuple

from screenmind.platform_support.base import PlatformAdapter

logger = logging.getLogger("screenmind.platform_support.windows")

# A helper window in every Chromium app (Edge, VS Code, Slack...), not text on the screen
_CHROMIUM_HELPER = "Chrome Legacy Window"

# The address bar in Chrome and Edge. It leaves out "https://" (and "http://")
_ADDRESS_BAR = "OmniboxViewViews"
_BARE_ADDRESS = re.compile(
    r"(?:(localhost|\d+(?:\.\d+){3})|[\w-]+(?:\.[\w-]+)+)(?::\d+)?(?:[/?#]\S*)?", re.IGNORECASE)

# How long reading a window may take
_READ_SECONDS = 3


def _full_address(shown: str) -> str:
    """Make "github.com/user" "https://github.com/user", so it's recognized as the
    page's address. Anything else in the bar (a search, about:blank) stays as is."""
    match = _BARE_ADDRESS.fullmatch(shown)
    if not match:
        return shown
    return ("http://" if match[1] else "https://") + shown


class WindowsAdapter(PlatformAdapter):
    """Windows implementation using ctypes + UI Automation."""

    def __init__(self):
        self._a11y_initialized = False
        self._uia = None
        self._a11y_available = True
        self._reader: Optional[threading.Thread] = None

    @property
    def platform_name(self) -> str:
        return "Windows"

    def get_foreground_window_handle(self) -> Optional[int]:
        """Get the foreground window handle using Win32 API."""
        try:
            import ctypes
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            return hwnd if hwnd else None
        except Exception:
            return None

    def get_active_window_title(self) -> Optional[str]:
        """Get window title using Win32 GetWindowTextW."""
        try:
            import ctypes

            hwnd = ctypes.windll.user32.GetForegroundWindow()
            length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
            if length == 0:
                return None
            buf = ctypes.create_unicode_buffer(length + 1)
            ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
            return buf.value if buf.value else None
        except Exception:
            return None

    def get_active_app_name(self) -> Optional[str]:
        """Get process name via Win32 APIs."""
        try:
            import ctypes
            from ctypes import wintypes

            hwnd = ctypes.windll.user32.GetForegroundWindow()

            # Get process ID from window handle
            pid = wintypes.DWORD()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

            # Open process and get executable name
            PROCESS_QUERY_INFORMATION = 0x0400
            PROCESS_VM_READ = 0x0010
            handle = ctypes.windll.kernel32.OpenProcess(
                PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid.value
            )

            if handle:
                try:
                    buf = ctypes.create_unicode_buffer(260)
                    size = wintypes.DWORD(260)
                    ctypes.windll.kernel32.QueryFullProcessImageNameW(
                        handle, 0, buf, ctypes.byref(size)
                    )
                    if buf.value:
                        name = os.path.basename(buf.value)
                        return os.path.splitext(name)[0]
                finally:
                    ctypes.windll.kernel32.CloseHandle(handle)

            return None
        except Exception:
            return None

    # ── Accessibility ────────────────────────────────────────────────

    def _ensure_a11y_init(self):
        """Lazy-init the UI Automation client."""
        if self._a11y_initialized:
            return
        self._a11y_initialized = True

        try:
            import uiautomation as auto
            auto.GetRootControl()  # Connects to UI Automation, for all reader threads
            self._uia = auto
            logger.debug("Windows UI Automation initialized")
        except Exception as e:
            # Leave it to OCR. Child window titles are no substitute: they are
            # never what's on the page, but would be taken for it
            self._a11y_available = False
            logger.warning(f"uiautomation not available, using OCR only: {e}")

    def is_a11y_available(self) -> bool:
        return self._a11y_available

    def extract_a11y_text(self, hwnd: Optional[int] = None) -> Tuple[Optional[str], str]:
        """Extract text using Windows UI Automation.

        That gives names and values, but not what's written in Word, for example,
        or on a web page. So the method is "a11y-partial": OCR is needed as well.
        """
        if not self._a11y_available:
            return None, "none"

        self._ensure_a11y_init()
        hwnd = hwnd or self.get_foreground_window_handle()
        if not self._uia or not hwnd or self._is_frozen(hwnd):
            return None, "none"

        # A program that freezes while it's read never answers, so a thread does
        # the reading. While one still waits for an answer, OCR does the work
        if self._reader and self._reader.is_alive():
            return None, "none"
        start = time.monotonic()
        texts = []
        self._reader = threading.Thread(
            target=self._read_window, args=(hwnd, texts, start + _READ_SECONDS),
            name="a11y-reader", daemon=True)
        self._reader.start()
        self._reader.join(_READ_SECONDS)

        text = "\n".join(texts).strip()
        if len(text) <= 20:
            return None, "none"
        logger.debug(f"Extracted {len(texts)} text elements in {time.monotonic() - start:.2f}s")
        return text, "a11y-partial"

    def _is_frozen(self, hwnd: int) -> bool:
        """Whether the window has stopped responding, by Windows' own measure (5s)."""
        try:
            import ctypes
            return bool(ctypes.windll.user32.IsHungAppWindow(hwnd))
        except Exception:
            return False

    def _read_window(self, hwnd: int, texts: list, deadline: float):
        """Add the window's text to texts. Runs in its own thread."""
        try:
            with self._uia.UIAutomationInitializerInThread():
                self._walk_tree(self._uia.ControlFromHandle(hwnd), texts, deadline)
        except Exception as e:
            logger.debug(f"Extraction failed: {e}")

    def _walk_tree(self, control, texts: list, deadline: float, depth: int = 0, max_depth: int = 8):
        """Recursively walk the UI Automation tree and extract text."""
        if depth > max_depth or time.monotonic() > deadline:
            return

        try:
            name = control.Name
            if name and len(name.strip()) > 1 and name.strip() != _CHROMIUM_HELPER:
                text = name.strip()
                if text not in texts[-5:] if texts else True:
                    texts.append(text)

            try:
                value = control.GetValuePattern().Value
                if value and value.strip() and value.strip() != name:
                    value = value.strip()
                    # With the cursor in it, it may be a search being typed
                    if control.ClassName == _ADDRESS_BAR and not control.HasKeyboardFocus:
                        value = _full_address(value)
                    texts.append(value)
            except Exception:
                pass

            children = control.GetChildren()
            if children:
                for child in children:
                    self._walk_tree(child, texts, deadline, depth + 1, max_depth)
                    if len(texts) > 500:
                        return

        except Exception:
            pass
