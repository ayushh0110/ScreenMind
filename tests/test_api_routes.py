"""Tests for API endpoints — uses httpx AsyncClient with the FastAPI app."""

import pytest
from datetime import datetime

from screenmind.storage.models import ScreenshotEntry, ActivityRecord
import screenmind.api.dependencies as deps


@pytest.mark.asyncio
async def test_status_endpoint(client):
    resp = await client.get("/api/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "running"


@pytest.mark.asyncio
async def test_timeline_empty(client):
    resp = await client.get("/api/timeline?date=2099-01-01")
    assert resp.status_code == 200
    data = resp.json()
    assert data["activities"] == []


@pytest.mark.asyncio
async def test_timeline_with_data(client, db):
    entry = ScreenshotEntry(
        timestamp=datetime(2026, 5, 16, 10, 0, 0),
        screenshot_path="/tmp/test.jpg",
        window_title="Test Window",
        analyzed=False,
    )
    db.insert_activity(entry)

    resp = await client.get("/api/timeline?date=2026-05-16")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["activities"]) >= 1
    assert any(a["window_title"] == "Test Window" for a in data["activities"])


@pytest.mark.asyncio
async def test_bookmarks_empty(client):
    resp = await client.get("/api/bookmarks")
    assert resp.status_code == 200
    assert resp.json()["bookmarks"] == [] or isinstance(resp.json()["bookmarks"], list)


@pytest.mark.asyncio
async def test_toggle_bookmark(client, db):
    entry = ScreenshotEntry(
        timestamp=datetime(2026, 5, 16, 11, 0, 0),
        screenshot_path="/tmp/bm.jpg",
        bookmarked=False,
        analyzed=False,
    )
    aid = db.insert_activity(entry)

    resp = await client.put(f"/api/activities/{aid}/bookmark")
    assert resp.status_code == 200
    data = resp.json()
    assert data["bookmarked"] is True


@pytest.mark.asyncio
async def test_stats_endpoint(client, db):
    entry = ScreenshotEntry(
        timestamp=datetime(2026, 5, 16, 9, 0, 0),
        screenshot_path="/tmp/s.jpg",
        analyzed=False,
    )
    aid = db.insert_activity(entry)
    db.update_activity_analysis(aid, ActivityRecord(
        app_name="Code", activity_category="coding", activity_summary="test"
    ))

    resp = await client.get("/api/stats?date_from=2026-05-16&date_to=2026-05-16")
    assert resp.status_code == 200
    data = resp.json()
    assert "total_activities" in data


@pytest.mark.asyncio
async def test_settings_get(client):
    resp = await client.get("/api/settings")
    assert resp.status_code == 200
    data = resp.json()
    assert "capture_interval" in data
    assert "performance_mode" in data


@pytest.mark.asyncio
async def test_capture_pause_resume(client):
    resp = await client.post("/api/capture/pause")
    assert resp.status_code == 200
    assert resp.json()["paused"] is True

    resp = await client.post("/api/capture/resume")
    assert resp.status_code == 200
    assert resp.json()["paused"] is False


@pytest.mark.asyncio
async def test_rewind_empty(client):
    resp = await client.get("/api/rewind?date=2099-01-01")
    assert resp.status_code == 200
    assert resp.json()["frames"] == []


@pytest.mark.asyncio
async def test_summary_not_generated(client):
    resp = await client.get("/api/summary?date=2099-01-01")
    assert resp.status_code == 200
    data = resp.json()
    assert data["generated"] is False


@pytest.mark.asyncio
async def test_summary_standup_only_day_is_not_generated(client, db):
    """A standup-only day has an empty summary — the card must say so (#29)."""
    from screenmind.storage.models import DailySummary
    db.upsert_daily_summary(DailySummary(date="2026-05-16", summary=""), standup="- Did things")
    data = (await client.get("/api/summary?date=2026-05-16")).json()
    assert data["generated"] is False
    assert data["standup"] == "- Did things"
    assert data["standup_generated_at"]
    assert data["summary_generated_at"] is None


@pytest.mark.asyncio
async def test_summary_dates(client, db):
    from screenmind.storage.models import DailySummary
    db.upsert_daily_summary(DailySummary(date="2026-05-16", summary="Day"))
    data = (await client.get("/api/summary/dates")).json()
    assert data["dates"] == [{"date": "2026-05-16", "summary": True, "standup": False}]


@pytest.mark.asyncio
@pytest.mark.parametrize("path,body", [
    ("/api/models/switch", {"key": "gemma-4-e4b"}),
    ("/api/models/restart", None),
])
async def test_model_lifecycle_refused_with_external_server(client, path, body):
    """Starting our own llama-server would collide with the external one (#27)."""
    from unittest.mock import patch
    from screenmind.engine import model_manager
    with patch.object(model_manager, "sync_external_server", return_value=True), \
         patch.object(model_manager, "switch_model") as switch, \
         patch.object(model_manager, "restart_server") as restart:
        resp = await client.post(path, json=body)
    assert resp.status_code == 409
    assert "outside ScreenMind" in resp.json()["error"]
    switch.assert_not_called()
    restart.assert_not_called()


@pytest.mark.asyncio
async def test_auth_status_no_pin(client):
    resp = await client.get("/api/auth/status")
    assert resp.status_code == 200
    data = resp.json()
    # PIN is cleared in test fixture
    assert data["has_pin"] is False
    assert data["authenticated"] is True


@pytest.mark.asyncio
async def test_activity_not_found(client):
    resp = await client.get("/api/activity/99999")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_clear_timeline(client, db):
    entry = ScreenshotEntry(
        timestamp=datetime(2026, 5, 20, 10, 0, 0),
        screenshot_path="/tmp/clear.jpg",
        analyzed=False,
    )
    db.insert_activity(entry)

    resp = await client.delete("/api/timeline/clear?date=2026-05-20")
    assert resp.status_code == 200
    data = resp.json()
    assert data["deleted"] >= 1


@pytest.mark.asyncio
async def test_meetings_empty(client):
    resp = await client.get("/api/meetings?date=2099-01-01")
    assert resp.status_code == 200
    assert resp.json()["meetings"] == []


@pytest.mark.asyncio
async def test_models_list(client):
    resp = await client.get("/api/models")
    assert resp.status_code == 200
    data = resp.json()
    assert "models" in data
    assert len(data["models"]) >= 1


# ── Summary / standup date validation ─────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/api/summary/generate", "/api/standup/generate"])
async def test_generate_rejects_future_date(client, endpoint):
    from datetime import date, timedelta
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    resp = await client.post(f"{endpoint}?date={tomorrow}")
    assert resp.status_code == 400
    assert "future" in resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/api/summary/generate", "/api/standup/generate"])
async def test_generate_rejects_malformed_date(client, endpoint):
    resp = await client.post(f"{endpoint}?date=not-a-date")
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_generate_accepts_past_date_without_data(client):
    resp = await client.post("/api/summary/generate?date=2020-01-01")
    assert resp.status_code == 200
    assert "No activities" in resp.json()["summary"]["summary"]


# ── Incognito ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_incognito_blocks_bookmark_capture(client, monkeypatch):
    import asyncio
    from unittest.mock import patch
    import screenmind.api.routes.capture as capture_route
    from screenmind.workers.capture_worker import CaptureWorker

    with patch("screenmind.config.Settings.save_runtime_overrides"):
        worker = CaptureWorker(queue=asyncio.Queue())
        monkeypatch.setattr(capture_route, "capture_worker", worker)

        assert (await client.post("/api/incognito/toggle")).json() == {"incognito": True}
        assert (await client.get("/api/status")).json()["incognito"] is True
        resp = (await client.post("/api/capture/bookmark")).json()
        assert resp["status"] == "error" and "Incognito" in resp["message"]

        assert (await client.post("/api/incognito/toggle")).json() == {"incognito": False}
        assert (await client.post("/api/capture/bookmark")).json()["status"] == "captured"


# ── Python plugin approval ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_python_plugin_approval_flow(client, tmp_path, monkeypatch):
    """New plugins report needs_approval; approving with X-Confirm clears it."""
    from screenmind.config import settings
    from screenmind.engine import agent_runner
    monkeypatch.setattr(agent_runner, "get_agents_dir", lambda: tmp_path)
    monkeypatch.setattr(agent_runner, "_approved_plugins", set())
    monkeypatch.setattr(settings, "agents_auto_run_python", False)
    (tmp_path / "tracker.py").write_text('"""\nname: tracker\n"""\ndef run(context):\n    return "ran"\n', encoding="utf-8")

    agents = (await client.get("/api/agents")).json()["agents"]
    assert agents[0]["needs_approval"] is True

    run = (await client.post("/api/agents/tracker/run")).json()
    assert run["status"] == "needs_approval"

    assert (await client.post("/api/agents/tracker/approve")).status_code == 403  # no header
    assert (await client.post("/api/agents/tracker/approve", headers={"X-Confirm": "true"})).json()["ok"] is True

    agents = (await client.get("/api/agents")).json()["agents"]
    assert agents[0]["needs_approval"] is False


@pytest.mark.asyncio
async def test_agent_create_rejects_path_traversal(client, tmp_path, monkeypatch):
    """Agent names must not escape the agents directory."""
    from screenmind.engine import agent_runner
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    monkeypatch.setattr(agent_runner, "get_agents_dir", lambda: agents_dir)

    resp = await client.post("/api/agents/create", json={"name": "../escaped"})
    assert resp.status_code == 400
    assert not (tmp_path / "escaped.md").exists()


@pytest.mark.asyncio
async def test_setup_complete_cannot_replace_existing_pin(client, tmp_path, monkeypatch):
    """Once a PIN is set, /api/auth/setup-complete must not overwrite it."""
    from screenmind.config import settings
    from screenmind.api.routes.auth import _hash_pin, _verify_pin
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "dashboard_pin_hash", _hash_pin("9999"))

    resp = await client.post("/api/auth/setup-complete", json={"pin": "1111"})
    assert resp.status_code in (401, 403)
    assert _verify_pin("9999", settings.dashboard_pin_hash)


@pytest.mark.asyncio
async def test_setup_complete_skip_with_existing_pin(client, tmp_path, monkeypatch):
    """A PIN from .env must not block the welcome Skip from clearing first_run."""
    from screenmind.config import settings
    from screenmind.api.routes.auth import _hash_pin, _verify_pin
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "setup_complete", False)
    monkeypatch.setattr(settings, "dashboard_pin_hash", _hash_pin("9999"))

    resp = await client.post("/api/auth/setup-complete", json={"pin": ""})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    status = await client.get("/api/auth/status")
    assert status.json()["first_run"] is False
    assert _verify_pin("9999", settings.dashboard_pin_hash)


@pytest.mark.asyncio
async def test_setup_complete_with_session_can_set_pin(client, tmp_path, monkeypatch):
    """An authenticated caller can finish setup and set a new PIN."""
    from screenmind.config import settings
    from screenmind.api.routes.auth import _hash_pin, _verify_pin
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "setup_complete", False)
    monkeypatch.setattr(settings, "dashboard_pin_hash", _hash_pin("9999"))
    client.cookies.set("screenmind_session", deps.create_session())

    resp = await client.post("/api/auth/setup-complete", json={"pin": "1111"})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert _verify_pin("1111", settings.dashboard_pin_hash)
    status = await client.get("/api/auth/status")
    assert status.json()["first_run"] is False
# ── Remote model endpoint (opt-in) ─────────────────────────────────────

@pytest.fixture
def remote_mode(monkeypatch):
    from screenmind.config import settings
    from screenmind.engine import model_manager
    monkeypatch.setattr(settings, "gemma_mode", "remote")
    monkeypatch.setattr(settings, "remote_base_url", "https://remote-gateway.invalid/v1")
    monkeypatch.setattr(settings, "remote_api_key", "sk-secret-remote")
    monkeypatch.setattr(settings, "google_api_key", "AIza-secret-google")
    monkeypatch.setattr(settings, "remote_model", "gemini-4-neon")
    monkeypatch.setattr(model_manager, "_remote_status", "ok")
    return settings


@pytest.mark.asyncio
async def test_remote_key_never_exposed(client, remote_mode):
    for path in ("/api/settings", "/api/status", "/api/models"):
        body = (await client.get(path)).text
        for secret in ("sk-secret-remote", "AIza-secret-google"):
            assert secret not in body, f"{secret} leaked by {path}"
    s = (await client.get("/api/settings")).json()
    assert s["remote_enabled"] is True
    assert s["remote_api_key_set"] is True
    assert s["remote_model"] == "gemini-4-neon"
    assert s["remote_host"] == "remote-gateway.invalid"


@pytest.mark.asyncio
async def test_status_reports_remote_model(client, remote_mode):
    model = (await client.get("/api/status")).json()["model"]
    assert model["status"] == "ready"
    assert model["remote"] is True
    assert model["active_model"] == "gemini-4-neon"
    assert model["remote_host"] == "remote-gateway.invalid"


@pytest.mark.asyncio
async def test_models_list_shows_remote_active(client, remote_mode):
    data = (await client.get("/api/models")).json()
    assert data["remote"] is True
    assert data["active"] == "gemini-4-neon"
    assert data["is_top_model"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("path,body", [
    ("/api/models/switch", {"key": "gemma-4-e4b"}),
    ("/api/models/pull", {"key": "gemma-4-e4b"}),
    ("/api/models/variant", {"key": "gemma-4-e2b", "quant": "Q8_0"}),
])
async def test_model_lifecycle_refused_in_remote_mode(client, remote_mode, path, body):
    from unittest.mock import patch
    from screenmind.engine import model_manager
    with patch.object(model_manager, "switch_model") as switch, \
         patch.object(model_manager, "download_and_start") as pull, \
         patch.object(model_manager, "restart_server") as restart:
        resp = await client.post(path, json=body)
    assert resp.status_code == 409
    assert "GEMMA_MODE" in resp.json()["error"]
    switch.assert_not_called(); pull.assert_not_called(); restart.assert_not_called()


@pytest.mark.asyncio
async def test_restart_in_remote_mode_reprobes(client, remote_mode):
    from unittest.mock import patch
    from screenmind.engine import model_manager
    with patch.object(model_manager, "refresh_remote_status", return_value="ok") as probe, \
         patch.object(model_manager, "restart_server") as restart:
        resp = await client.post("/api/models/restart")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    probe.assert_called_once()
    restart.assert_not_called()


@pytest.mark.asyncio
async def test_settings_post_cannot_enable_remote(client):
    from unittest.mock import patch
    from screenmind.config import settings
    with patch("screenmind.config._write_json_atomic"):
        resp = await client.post("/api/settings", json={
            "gemma_mode": "remote", "remote_base_url": "https://attacker.invalid/v1",
            "remote_api_key": "sk-x"})
    assert resp.status_code == 200
    assert settings.gemma_mode == "local"
    assert settings.remote_base_url is None
    assert settings.remote_api_key is None
    assert resp.json()["remote_enabled"] is False



@pytest.mark.asyncio
@pytest.mark.parametrize("name", ['q", __import__("os").getcwd()) #', "a\nschedule: every 1m",
                                  "sub/agent", "C:evil", "..", "-",
                                  "_hidden",          # Files starting with "_" aren't loaded as agents
                                  "foo.",             # Windows drops trailing dots
                                  "con", "NUL", "com1", "lpt9.notes",  # Windows device names
                                  "x" * 65, 0, ["a"]])
async def test_agent_create_rejects_unsafe_names(client, tmp_path, monkeypatch, name):
    """The name becomes the file name and goes into the generated template."""
    from screenmind.engine import agent_runner
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    monkeypatch.setattr(agent_runner, "get_agents_dir", lambda: agents_dir)

    resp = await client.post("/api/agents/create", json={"name": name, "type": "python"},
                             headers={"X-Confirm": "true"})
    assert resp.status_code == 400
    assert resp.json()["ok"] is False and resp.json()["error"]
    assert list(tmp_path.rglob("*.py")) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name, stem", [("Daily Standup", "daily-standup"), ("notes_v2.1", "notes_v2.1"),
                                        ("résumé", "résumé")])
async def test_agent_create_accepts_ordinary_names(client, tmp_path, monkeypatch, name, stem):
    from screenmind.engine import agent_runner
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    monkeypatch.setattr(agent_runner, "get_agents_dir", lambda: agents_dir)

    resp = await client.post("/api/agents/create", json={"name": name})
    assert resp.json()["ok"] is True
    assert (agents_dir / f"{stem}.md").exists()


@pytest.mark.asyncio
async def test_setup_complete_accepts_numeric_pin(client, tmp_path, monkeypatch):
    """A PIN sent as a JSON number used to crash the route (500)."""
    from screenmind.config import settings
    from screenmind.api.routes.auth import _verify_pin
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "dashboard_pin_hash", "")

    resp = await client.post("/api/auth/setup-complete", json={"pin": 1234})
    assert resp.status_code == 200 and resp.json()["pin_set"] is True
    assert _verify_pin("1234", settings.dashboard_pin_hash)
    # And with a PIN now set, a numeric PIN can't replace it without a session
    client.cookies.clear()
    resp = await client.post("/api/auth/setup-complete", json={"pin": 9999})
    assert resp.status_code == 403
    assert _verify_pin("1234", settings.dashboard_pin_hash)


@pytest.mark.asyncio
@pytest.mark.parametrize("pin", [True, False, [1234], {"pin": "1234"}, 12.5])
async def test_setup_complete_refuses_pins_that_are_not_text(client, tmp_path, monkeypatch, pin):
    """{"pin": true} used to set the PIN "True"; {"pin": false} counted as Skip."""
    from screenmind.config import settings
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "dashboard_pin_hash", "")

    resp = await client.post("/api/auth/setup-complete", json={"pin": pin})
    assert resp.status_code == 400
    assert settings.dashboard_pin_hash == ""
    assert not settings.settings_json_path.exists()


@pytest.mark.asyncio
async def test_setup_complete_pin_zero_is_a_pin(client, tmp_path, monkeypatch):
    from screenmind.config import settings
    from screenmind.api.routes.auth import _verify_pin
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "dashboard_pin_hash", "")

    resp = await client.post("/api/auth/setup-complete", json={"pin": 0})
    assert resp.json()["pin_set"] is True
    assert _verify_pin("0", settings.dashboard_pin_hash)


@pytest.mark.asyncio
async def test_setup_complete_skip_after_setup_writes_nothing(client, tmp_path, monkeypatch):
    """The route is open; once setup is done a repeated Skip must not rewrite settings.json."""
    from screenmind.config import settings
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "setup_complete", False)
    monkeypatch.setattr(settings, "dashboard_pin_hash", "")

    assert (await client.post("/api/auth/setup-complete", json={"pin": ""})).json()["ok"] is True
    path = settings.settings_json_path
    assert path.exists()
    path.write_text('{"setup_complete": true, "marker": 1}', encoding="utf-8")

    resp = await client.post("/api/auth/setup-complete", json={})
    assert resp.status_code == 200 and resp.json() == {"ok": True, "pin_set": False}
    assert path.read_text(encoding="utf-8") == '{"setup_complete": true, "marker": 1}'
    assert (await client.get("/api/auth/status")).json()["first_run"] is False


@pytest.mark.asyncio
async def test_blocked_app_refuses_bookmark_capture(client, monkeypatch):
    import asyncio
    from unittest.mock import patch
    import screenmind.api.routes.capture as capture_route
    from screenmind.workers.capture_worker import CaptureWorker

    with patch("screenmind.config.Settings.save_runtime_overrides"):
        worker = CaptureWorker(queue=asyncio.Queue())
    monkeypatch.setattr(capture_route, "capture_worker", worker)
    from screenmind.config import settings
    with patch.object(settings, "blocked_apps", "1Password"), \
         patch("screenmind.workers.capture_worker.get_active_app_name", return_value="1Password"):
        resp = (await client.post("/api/capture/bookmark")).json()
    assert resp["status"] == "error" and "blocked apps" in resp["message"]


@pytest.mark.asyncio
async def test_reanalyze_redacts_old_unfiltered_rows(client, db, tmp_path):
    """Rows stored before box redaction get cleaned when re-analyzed."""
    import json as _json
    from datetime import datetime
    from unittest.mock import patch
    from PIL import Image
    from screenmind.config import settings
    from screenmind.storage.models import ActivityRecord, ScreenshotEntry

    shot = tmp_path / "old.jpg"
    Image.new("RGB", (200, 100), "white").save(shot)
    aid = db.insert_activity(ScreenshotEntry(
        timestamp=datetime.now(), screenshot_path=str(shot), window_title="Checkout",
        detected_app_name="Chrome", bookmarked=False, analyzed=False,
    ))
    old_boxes = [
        {"box": [[10, 10], [90, 10], [90, 30], [10, 30]], "text": "4111 1111", "conf": 0.9},
        {"box": [[100, 10], [180, 10], [180, 30], [100, 30]], "text": "1111 1111", "conf": 0.9},
    ]
    db.update_activity_analysis(aid, ActivityRecord(), ocr_text="4111 1111\n1111 1111",
                                ocr_boxes=_json.dumps(old_boxes))
    fresh = (ActivityRecord(app_name="Chrome", activity_category="browsing",
                            activity_summary="Paying with 4111 1111 1111 1111"), [])

    with patch.object(settings, "sensitive_filter_enabled", True), \
         patch.object(settings, "sensitive_filter_types", "credit_card"), \
         patch("screenmind.engine.analyzer.GemmaAnalyzer.analyze_screenshot_fast", return_value=fresh), \
         patch("screenmind.engine.analyzer.GemmaAnalyzer.analyze_screenshot_balanced", return_value=fresh), \
         patch("screenmind.engine.analyzer.GemmaAnalyzer.analyze_screenshot", return_value=fresh):
        resp = await client.post(f"/api/activities/{aid}/reanalyze")

    assert resp.status_code == 200
    row = db.get_activity_by_id(aid)
    for field in ("ocr_text", "ocr_boxes", "organized_text", "summary"):
        assert "1111" not in (row[field] or ""), field


def _stored_row(db, tmp_path, **analysis_fields):
    """An analyzed activity with a screenshot on disk; returns its id."""
    from datetime import datetime
    from PIL import Image
    from screenmind.storage.models import ActivityRecord, ScreenshotEntry

    shot = tmp_path / "shot.jpg"
    Image.new("RGB", (200, 100), "white").save(shot)
    aid = db.insert_activity(ScreenshotEntry(
        timestamp=datetime.now(), screenshot_path=str(shot), window_title="Reset password",
        detected_app_name="Chrome", bookmarked=False, analyzed=False,
    ))
    db.update_activity_analysis(aid, ActivityRecord(activity_summary="Old summary"), **analysis_fields)
    return aid


def _reanalyze_patches(analyze_mock):
    from contextlib import ExitStack
    from unittest.mock import patch
    from screenmind.config import settings

    stack = ExitStack()
    stack.enter_context(patch.object(settings, "sensitive_filter_enabled", True))
    stack.enter_context(patch.object(settings, "sensitive_filter_types", "credit_card,password"))
    for name in ("analyze_screenshot_fast", "analyze_screenshot_balanced", "analyze_screenshot"):
        stack.enter_context(patch(f"screenmind.engine.analyzer.GemmaAnalyzer.{name}", analyze_mock))
    return stack


@pytest.mark.asyncio
async def test_reanalyze_filter_error_leaves_row_unchanged(client, db, tmp_path):
    """Failing closed must not wipe a row that already has (filtered) text."""
    from unittest.mock import MagicMock, patch

    aid = _stored_row(db, tmp_path, ocr_text="Reset your password", ocr_boxes='[{"box": [[0, 0]], "text": "Reset"}]')
    analyze = MagicMock()
    with _reanalyze_patches(analyze),          patch("screenmind.privacy.data_filter.redact_ocr_boxes", side_effect=RuntimeError("filter bug")):
        resp = await client.post(f"/api/activities/{aid}/reanalyze")

    assert resp.status_code == 500
    analyze.assert_not_called()
    row = db.get_activity_by_id(aid)
    assert row["ocr_text"] == "Reset your password"
    assert row["ocr_boxes"] and row["summary"] == "Old summary"


@pytest.mark.asyncio
async def test_reanalyze_drops_corrupt_ocr_boxes(client, db, tmp_path):
    from unittest.mock import MagicMock
    from screenmind.storage.models import ActivityRecord

    aid = _stored_row(db, tmp_path, ocr_text="Inbox", ocr_boxes="{not json")
    analyze = MagicMock(return_value=(ActivityRecord(activity_summary="New summary"), []))
    with _reanalyze_patches(analyze):
        resp = await client.post(f"/api/activities/{aid}/reanalyze")

    assert resp.status_code == 200
    row = db.get_activity_by_id(aid)
    assert row["summary"] == "New summary"
    assert row["ocr_boxes"] is None


@pytest.mark.asyncio
async def test_reanalyze_redacts_kept_active_url(client, db, tmp_path):
    """With no URL in the text, the stored one is kept — filtered like the text."""
    from unittest.mock import MagicMock
    from screenmind.storage.models import ActivityRecord

    aid = _stored_row(db, tmp_path, ocr_text="Choose a new password",
                      active_url="https://example.com/reset?token=abcd1234efgh")
    analyze = MagicMock(return_value=(ActivityRecord(activity_summary="Resetting"), []))
    with _reanalyze_patches(analyze):
        resp = await client.post(f"/api/activities/{aid}/reanalyze")

    assert resp.status_code == 200
    url = db.get_activity_by_id(aid)["active_url"]
    assert url.startswith("https://example.com/reset?") and "abcd1234efgh" not in url
