"""Request guard: requests from other websites (CSRF, DNS rebinding) are refused (#32)."""
import pytest

from screenmind.api.request_guard import host_name, is_allowed_host
from screenmind.config import settings

DASHBOARD = "http://127.0.0.1:7777"
EVIL = "https://evil.example"


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    """Requests that get through must not write the real settings.json."""
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "allowed_hosts", "")
    monkeypatch.setattr(settings, "api_host", "127.0.0.1")
    monkeypatch.setattr(settings, "webhook_enabled", False)
    monkeypatch.setattr(settings, "webhook_url", "")


# ── Cross-site requests (CSRF) ───────────────────────────────────────

@pytest.mark.asyncio
async def test_issue_repro_text_plain_settings_post_from_other_site(client):
    """The report: a page posts text/plain to /api/settings to add its webhook."""
    resp = await client.post(
        "/api/settings",
        content=b'{"webhook_enabled": true, "webhook_url": "https://attacker.example/hook"}',
        headers={"Content-Type": "text/plain", "Origin": EVIL},
    )
    assert resp.status_code == 403
    assert settings.webhook_enabled is False and settings.webhook_url == ""


@pytest.mark.parametrize("headers", [
    {"Origin": EVIL},
    {"Origin": "null"},                        # Sandboxed iframe, file:// page
    {"Origin": "http://127.0.0.1:8888"},       # Another local port is another origin
    {"Referer": EVIL + "/page"},               # No Origin: Referer decides
])
@pytest.mark.asyncio
async def test_cross_site_writes_are_refused(client, headers):
    resp = await client.post("/api/settings", json={"webhook_url": "https://attacker.example/hook"},
                             headers=headers)
    assert resp.status_code == 403
    assert settings.webhook_url == ""


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
@pytest.mark.asyncio
async def test_other_write_methods_are_checked_too(client, method):
    resp = await client.request(method, "/api/agents/x/content", headers={"Origin": EVIL})
    assert resp.status_code == 403


@pytest.mark.parametrize("headers", [
    {"Origin": DASHBOARD},                     # The dashboard itself
    {"Referer": DASHBOARD + "/#settings"},     # Browser that sent only Referer
    {},                                        # MCP server, agent SDK, scripts
])
@pytest.mark.asyncio
async def test_dashboard_and_local_clients_can_write(client, headers):
    resp = await client.post("/api/settings", json={"capture_interval": 45}, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["capture_interval"] == 45


@pytest.mark.asyncio
async def test_reads_are_not_origin_checked(client):
    """Other sites can't read the response (no CORS headers); GETs stay open
    so links into the dashboard keep working."""
    resp = await client.get("/api/auth/status", headers={"Origin": EVIL})
    assert resp.status_code == 200


@pytest.mark.parametrize("content_type", [
    "text/plain", "text/plain;charset=UTF-8",
    "application/x-www-form-urlencoded", "multipart/form-data; boundary=x",
    # Not sendable cross-site without a preflight, but not JSON either: the API takes JSON only
    "application/octet-stream", "text/json", "application/xml",
])
@pytest.mark.asyncio
async def test_non_json_bodies_are_refused(client, content_type):
    """Even with no Origin or Referer (a browser that left both out)."""
    resp = await client.post("/api/settings", content=b'{"webhook_url": "https://attacker.example/hook"}',
                             headers={"Content-Type": content_type})
    assert resp.status_code == 415
    assert settings.webhook_url == ""


@pytest.mark.parametrize("content_type", [
    "application/json", "application/json; charset=utf-8", "Application/JSON", "application/merge-patch+json",
])
@pytest.mark.asyncio
async def test_json_bodies_pass(client, content_type):
    resp = await client.post("/api/settings", content=b'{"capture_interval": 40}',
                             headers={"Content-Type": content_type})
    assert resp.status_code == 200 and resp.json()["capture_interval"] == 40


@pytest.mark.asyncio
async def test_repeated_refusals_log_one_warning(client, caplog):
    """A page retrying in a loop mustn't rotate the useful lines out of the log file."""
    import logging
    from screenmind.api import request_guard
    request_guard._reported.clear()
    with caplog.at_level(logging.DEBUG, logger="screenmind.api.request_guard"):
        for _ in range(5):
            await client.post("/api/auth/logout", headers={"Origin": EVIL})
    levels = [r.levelno for r in caplog.records if r.name == "screenmind.api.request_guard"]
    assert levels.count(logging.WARNING) == 1 and levels.count(logging.DEBUG) == 4


@pytest.mark.asyncio
async def test_bodyless_post_from_local_client_passes(client):
    """MCP's capture_now posts with no body; fetch() POSTs without one too."""
    resp = await client.post("/api/auth/logout")
    assert resp.status_code == 200


# ── Host check (DNS rebinding) ───────────────────────────────────────

@pytest.mark.asyncio
async def test_rebinding_page_can_neither_read_nor_write(client):
    """attacker.example re-pointed at 127.0.0.1: same-origin as far as the
    browser knows, but it sends its own name as Host."""
    attacker = {"Host": "attacker.example:7777", "Origin": "http://attacker.example:7777"}
    assert (await client.get("/api/settings", headers={"Host": "attacker.example:7777"})).status_code == 400
    assert (await client.post("/api/auth/verify", json={"pin": "0000"}, headers=attacker)).status_code == 400
    assert (await client.get("/", headers={"Host": "attacker.example"})).status_code == 400


@pytest.mark.parametrize("host", [
    "127.0.0.1:7777", "localhost:7777", "[::1]:7777",
    "192.168.1.20:7777",                       # LAN access with api_host=0.0.0.0
    "127.0.0.1",
])
@pytest.mark.asyncio
async def test_local_names_and_ip_addresses_are_served(client, host):
    assert (await client.get("/api/auth/status", headers={"Host": host})).status_code == 200


@pytest.mark.asyncio
async def test_allowed_hosts_lets_a_lan_name_through(client, monkeypatch):
    monkeypatch.setattr(settings, "allowed_hosts", "my-pc.local, Desk.Tailnet.ts.net")
    for host in ("my-pc.local:7777", "desk.tailnet.ts.net:7777"):
        assert (await client.get("/api/auth/status", headers={"Host": host})).status_code == 200
    assert (await client.get("/api/auth/status", headers={"Host": "other.local:7777"})).status_code == 400
    # Writes from that name's own dashboard pass the origin check
    resp = await client.post("/api/settings", json={"capture_interval": 50},
                             headers={"Host": "my-pc.local:7777", "Origin": "http://my-pc.local:7777"})
    assert resp.status_code == 200


@pytest.mark.parametrize("header, expected", [
    ("127.0.0.1:7777", "127.0.0.1"),
    ("LOCALHOST:7777", "localhost"),
    ("[::1]:7777", "::1"),
    ("evil.example", "evil.example"),
    ("", None),
    ("evil.example@127.0.0.1", None),          # Not a valid Host: never parsed as 127.0.0.1
    ("127.0.0.1/x", None),
    ("[::1", None),
])
def test_host_name_parsing(header, expected):
    assert host_name(header) == expected


@pytest.mark.parametrize("entry", ["my-pc.local", "MY-PC.local", "my-pc.local:7777",
                                   "http://my-pc.local", "https://my-pc.local:8443/"])
def test_allowed_hosts_entries_may_carry_port_or_scheme(monkeypatch, entry):
    monkeypatch.setattr(settings, "allowed_hosts", f"other.local, {entry}")
    assert is_allowed_host("my-pc.local")
    assert not is_allowed_host("evil.example")


def test_bound_host_name_is_allowed(monkeypatch):
    monkeypatch.setattr(settings, "api_host", "screenmind-box")
    assert is_allowed_host("screenmind-box")
    monkeypatch.setattr(settings, "api_host", "0.0.0.0")
    assert not is_allowed_host("0.0.0.0.evil.example")
