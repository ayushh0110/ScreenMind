"""
Active Window Title Capture
Reads the currently focused window title using OS-native APIs.
Provides ground truth for app detection alongside Gemma 4 vision analysis.

This module now delegates to the platform_support adapter for cross-platform
compatibility. The API remains identical for backward compatibility.
"""

from typing import Optional

from screenmind.platform_support import adapter


def get_active_window_title() -> Optional[str]:
    """
    Get the title of the currently active (focused) window.

    Returns:
        Window title string, or None if detection fails.
    """
    try:
        return adapter().get_active_window_title()
    except Exception:
        return None


def get_active_app_name() -> Optional[str]:
    """
    Get the application/process name of the active window.

    Returns:
        App name string, or None if detection fails.
    """
    try:
        return adapter().get_active_app_name()
    except Exception:
        return None


def get_active_window_handle() -> Optional[int]:
    """
    Get the native handle of the active window.

    Returns:
        Window handle (the app's process ID on macOS), or None if detection fails.
    """
    try:
        return adapter().get_foreground_window_handle()
    except Exception:
        return None
