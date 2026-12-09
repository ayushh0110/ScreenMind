"""
Request guard: refuse requests that other websites make through the user's
browser (cross-site request forgery and DNS rebinding).

The API listens on 127.0.0.1, but any page the user opens can still send
requests there. Allowed are the dashboard itself and local clients that are
not a browser (the MCP server, the agent SDK, scripts):

- Host must be localhost, an IP address, or a name listed in ALLOWED_HOSTS.
  A page that points its own domain at 127.0.0.1 (DNS rebinding) sends that
  domain here, so it can neither read nor change anything.
- POST/PUT/PATCH/DELETE sent by a browser must come from the dashboard's own
  origin. Browsers always send Origin (or at least Referer) with these;
  a request with neither comes from a local client and is let through.
- Those methods carry JSON or no body at all. Any other Content-Type is
  refused, including text/plain, form and multipart bodies: the only ones a
  page can send to another site without the browser checking first.
"""

import ipaddress
import logging
from typing import Optional
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from screenmind.config import settings

logger = logging.getLogger("screenmind.api.request_guard")

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# Refusals already logged as warnings; repeats (a page retrying in a loop)
# go to debug so they don't rotate the useful lines out of the log file
_reported: set = set()
_REPORTED_MAX = 100


def _log_refusal(key: str, message: str):
    if key in _reported or len(_reported) >= _REPORTED_MAX:
        logger.debug(message)
        return
    _reported.add(key)
    logger.warning(message)


def is_json_content_type(header: str) -> bool:
    """Whether a Content-Type header names JSON (application/json or */*+json)."""
    media_type = header.split(";")[0].strip().lower()
    return media_type == "application/json" or (media_type.startswith("application/")
                                                and media_type.endswith("+json"))


def host_name(host_header: str) -> Optional[str]:
    """The name in a Host header, lowercase ("[::1]:7777" -> "::1"), or None
    if the header is missing or malformed."""
    if not host_header or any(c in host_header for c in "@/\\?# "):
        return None
    try:
        return urlsplit(f"//{host_header}").hostname
    except ValueError:
        return None


def is_allowed_host(name: Optional[str]) -> bool:
    """Whether the API answers to this host name."""
    if not name:
        return False
    if name == "localhost":
        return True
    try:
        ipaddress.ip_address(name)
        return True  # A rebinding page sends its own domain, never an IP address
    except ValueError:
        pass
    allowed = {configured_host_name(entry) for entry in settings.allowed_hosts_list}
    if settings.api_host not in ("0.0.0.0", "::"):
        allowed.add(settings.api_host.lower())  # Bound to a name of its own
    return name in allowed


def configured_host_name(entry: str) -> Optional[str]:
    """The host name in an ALLOWED_HOSTS entry, which may be written with a
    port or as a URL ("my-pc.local:7777", "http://my-pc.local/")."""
    if "://" in entry:
        try:
            return urlsplit(entry).hostname
        except ValueError:
            return None
    return host_name(entry)


def is_same_origin(source: str, host_header: str) -> bool:
    """Whether an Origin or Referer value is the origin the request was sent
    to ("null", from sandboxed pages and file:// URLs, never is)."""
    try:
        parts = urlsplit(source)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and parts.netloc.lower() == host_header.lower()


class RequestGuardMiddleware(BaseHTTPMiddleware):
    """Applies the checks in this module's docstring to every request."""

    async def dispatch(self, request: Request, call_next):
        host_header = request.headers.get("host", "")
        if not is_allowed_host(host_name(host_header)):
            _log_refusal(f"host:{host_header}", f"Refused {request.method} {request.url.path}: "
                         f"unknown host {host_header!r} (add it to ALLOWED_HOSTS if it's yours)")
            return JSONResponse({
                "error": "Unknown host",
                "detail": "Open ScreenMind via localhost or an IP address, "
                          "or add this host name to ALLOWED_HOSTS.",
            }, status_code=400)

        if request.method in UNSAFE_METHODS:
            origin = request.headers.get("origin")
            source = origin if origin is not None else request.headers.get("referer")
            if source is not None and not is_same_origin(source, host_header):
                _log_refusal(f"origin:{source}",
                             f"Refused cross-site {request.method} {request.url.path} from {source!r}")
                return JSONResponse({"error": "Cross-site request refused"}, status_code=403)

            # Bodyless requests (no Content-Type) pass: fetch(url, {method: 'POST'})
            content_type = request.headers.get("content-type", "")
            if content_type.strip() and not is_json_content_type(content_type):
                return JSONResponse(
                    {"error": "Send the request body as JSON (Content-Type: application/json)"},
                    status_code=415,
                )

        return await call_next(request)
