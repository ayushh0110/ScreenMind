"""Tests for config.py — settings parsing and properties."""

from screenmind.config import Settings


def test_default_settings():
    s = Settings(data_dir="/tmp/screenmind_test")
    assert s.capture_interval == 40
    assert s.screenshot_quality == 70
    assert s.ollama_model == "gemma4:e2b"
    assert s.api_port == 7777


def test_blocked_apps_list_empty():
    s = Settings(data_dir="/tmp/test", blocked_apps="")
    assert s.blocked_apps_list == []


def test_blocked_apps_list_parsing():
    s = Settings(data_dir="/tmp/test", blocked_apps="1password, banking, keychain")
    assert s.blocked_apps_list == ["1password", "banking", "keychain"]


def test_workspace_dirs_list():
    s = Settings(data_dir="/tmp/test", workspace_dirs="~/Projects, ~/Code")
    dirs = s.workspace_dirs_list
    assert len(dirs) == 2


def test_heavy_apps_list():
    s = Settings(data_dir="/tmp/test", heavy_apps="game,valorant,blender")
    assert "game" in s.heavy_apps_list
    assert "valorant" in s.heavy_apps_list
    assert len(s.heavy_apps_list) == 3


def test_meeting_apps_list():
    s = Settings(data_dir="/tmp/test", meeting_apps="zoom,teams,meet")
    assert "zoom" in s.meeting_apps_list
    assert len(s.meeting_apps_list) == 3


def test_num_gpu_layers():
    s = Settings(data_dir="/tmp/test", performance_mode="minimal")
    assert s.num_gpu_layers == 0

    s = Settings(data_dir="/tmp/test", performance_mode="balanced")
    assert s.num_gpu_layers == 15

    s = Settings(data_dir="/tmp/test", performance_mode="maximum")
    assert s.num_gpu_layers == 99


def test_data_path_resolution():
    s = Settings(data_dir="~/.screenmind")
    assert s.data_path.is_absolute()
    assert "~" not in str(s.data_path)


# ── settings.json migrations ───────────────────────────────────────────

import json

from screenmind.config import SETTINGS_SCHEMA_VERSION, Settings


def _settings_with_file(tmp_path, data=None):
    """A Settings instance whose settings.json (if any) has the given content."""
    s = Settings(data_dir=str(tmp_path))
    if data is not None:
        s.settings_json_path.write_text(json.dumps(data))
    s.load_runtime_overrides()
    return s


def _file(s):
    return json.loads(s.settings_json_path.read_text())


class TestJwtFilterRestore:
    def test_old_file_gets_jwt_back(self, tmp_path):
        s = _settings_with_file(tmp_path, {"sensitive_filter_types": "credit_card,ssn,api_key,password"})
        assert s.sensitive_filter_types == "credit_card,ssn,api_key,password,jwt"
        assert _file(s)["sensitive_filter_types"] == "credit_card,ssn,api_key,password,jwt"
        assert _file(s)["settings_schema_version"] == SETTINGS_SCHEMA_VERSION

    def test_migration_runs_once(self, tmp_path):
        """After the upgrade, a user who unchecks JWT keeps it unchecked."""
        s = _settings_with_file(tmp_path, {"sensitive_filter_types": "ssn"})
        s.save_runtime_overrides({"sensitive_filter_types": "ssn"})  # user unchecks JWT

        reloaded = _settings_with_file(tmp_path)
        assert reloaded.sensitive_filter_types == "ssn"

    def test_current_version_file_left_alone(self, tmp_path):
        s = _settings_with_file(tmp_path, {
            "sensitive_filter_types": "ssn",
            "settings_schema_version": SETTINGS_SCHEMA_VERSION,
        })
        assert s.sensitive_filter_types == "ssn"

    def test_empty_types_left_alone(self, tmp_path):
        """Empty already means "all default types" — adding jwt would narrow it."""
        s = _settings_with_file(tmp_path, {"sensitive_filter_types": ""})
        assert s.sensitive_filter_types == ""
        assert _file(s)["settings_schema_version"] == SETTINGS_SCHEMA_VERSION

    def test_old_file_without_types_only_stamped(self, tmp_path):
        s = _settings_with_file(tmp_path, {"capture_interval": 60})
        assert "sensitive_filter_types" not in _file(s)
        assert _file(s)["settings_schema_version"] == SETTINGS_SCHEMA_VERSION
        assert "jwt" in s.sensitive_filter_types  # default

    def test_no_file_is_not_created(self, tmp_path):
        """Creating settings.json early would skip the first-run welcome screen."""
        s = _settings_with_file(tmp_path)
        assert not s.settings_json_path.exists()

    def test_every_save_stamps_version(self, tmp_path):
        s = _settings_with_file(tmp_path)
        s.save_runtime_overrides({"capture_interval": 30})
        assert _file(s)["settings_schema_version"] == SETTINGS_SCHEMA_VERSION


class TestSettingsFileSafety:
    def test_write_is_atomic_no_temp_left(self, tmp_path):
        s = _settings_with_file(tmp_path, {"capture_interval": 60})
        s.save_runtime_overrides({"capture_interval": 30})
        assert _file(s)["capture_interval"] == 30
        assert not (tmp_path / "settings.json.tmp").exists()

    def test_corrupt_file_is_backed_up_not_lost(self, tmp_path):
        """A truncated file used to be silently replaced by {} on the next save."""
        s = Settings(data_dir=str(tmp_path))
        s.settings_json_path.write_text('{"capture_interval": 60, "webhook_url": "https://ex', encoding="utf-8")
        s.load_runtime_overrides()          # logs the error, keeps defaults
        s.save_runtime_overrides({"capture_interval": 30})

        backups = list(tmp_path.glob("settings.json.corrupt-*"))
        assert len(backups) == 1
        assert "webhook_url" in backups[0].read_text(encoding="utf-8")
        assert _file(s)["capture_interval"] == 30

    def test_non_object_json_treated_as_corrupt(self, tmp_path):
        s = Settings(data_dir=str(tmp_path))
        s.settings_json_path.write_text("[1, 2, 3]", encoding="utf-8")
        s.load_runtime_overrides()
        s.save_runtime_overrides({"capture_interval": 30})
        assert _file(s)["capture_interval"] == 30
        assert list(tmp_path.glob("settings.json.corrupt-*"))


# ── Remote model endpoint (opt-in) ─────────────────────────────────────

import pytest
from pydantic import ValidationError

from screenmind.config import GEMINI_OPENAI_BASE_URL, is_remote_mode


_REMOTE_ENV = ("GEMMA_MODE", "REMOTE_BASE_URL", "REMOTE_API_KEY", "REMOTE_MODEL",
               "REMOTE_REASONING_EFFORT", "REMOTE_AUDIO_MODEL", "REMOTE_VISION",
               "REMOTE_AUDIO", "GOOGLE_API_KEY")


@pytest.fixture
def clean_env(monkeypatch):
    for name in _REMOTE_ENV:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


class TestRemoteSettings:
    def test_local_is_the_default(self, clean_env):
        s = Settings(_env_file=None, data_dir="/tmp/test")
        assert s.gemma_mode == "local"
        assert is_remote_mode(s) is False
        assert s.remote_reasoning_effort is None
        assert s.remote_vision is True and s.remote_audio is True

    def test_env_turns_remote_on(self, clean_env):
        clean_env.setenv("GEMMA_MODE", "remote")
        clean_env.setenv("REMOTE_BASE_URL", "http://127.0.0.1:8787/v1/")
        clean_env.setenv("REMOTE_API_KEY", "sk-local")
        clean_env.setenv("REMOTE_MODEL", "gemini-4-neon")
        clean_env.setenv("REMOTE_REASONING_EFFORT", "low")
        clean_env.setenv("REMOTE_AUDIO", "false")
        s = Settings(_env_file=None, data_dir="/tmp/test")
        assert is_remote_mode(s) is True
        assert s.remote_chat_base == "http://127.0.0.1:8787/v1"
        assert s.remote_key == "sk-local"
        assert s.remote_model == "gemini-4-neon"
        assert s.remote_reasoning_effort == "low"
        assert s.remote_audio is False
        assert s.remote_host == "127.0.0.1:8787"

    def test_legacy_api_mode_is_remote_with_gemini_and_google_key(self, clean_env):
        """GEMMA_MODE=api + GOOGLE_API_KEY keeps working: Gemini's endpoint."""
        clean_env.setenv("GEMMA_MODE", "api")
        clean_env.setenv("GOOGLE_API_KEY", "AIza-test")
        s = Settings(_env_file=None, data_dir="/tmp/test")
        assert is_remote_mode(s) is True
        assert s.remote_chat_base == GEMINI_OPENAI_BASE_URL.rstrip("/")
        assert s.remote_key == "AIza-test"
        assert s.remote_host == "generativelanguage.googleapis.com"

    def test_remote_api_key_wins_over_google_key(self, clean_env):
        s = Settings(_env_file=None, data_dir="/tmp/test", gemma_mode="remote",
                     remote_api_key="sk-a", google_api_key="AIza-b")
        assert s.remote_key == "sk-a"

    def test_empty_effort_means_unset(self, clean_env):
        clean_env.setenv("REMOTE_REASONING_EFFORT", "")
        s = Settings(_env_file=None, data_dir="/tmp/test")
        assert s.remote_reasoning_effort is None

    def test_unknown_effort_rejected(self, clean_env):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, data_dir="/tmp/test", remote_reasoning_effort="turbo")

    def test_credentials_in_base_url_rejected(self, clean_env):
        """httpx would swap the Bearer key for Basic auth and log the URL."""
        with pytest.raises(ValidationError, match="user:password"):
            Settings(_env_file=None, data_dir="/tmp/test", gemma_mode="remote",
                     remote_base_url="https://user:pass@gw.example:8443/v1")

    def test_host_includes_port(self, clean_env):
        s = Settings(_env_file=None, data_dir="/tmp/test", gemma_mode="remote",
                     remote_base_url="https://gw.example:8443/v1")
        assert s.remote_host == "gw.example:8443"

    def test_routing_and_key_cannot_be_set_from_settings_json(self, tmp_path, clean_env):
        """The dashboard (POST /api/settings) must not be able to switch to a
        remote endpoint, redirect it, or store the key in plaintext."""
        s = Settings(_env_file=None, data_dir=str(tmp_path))
        s.save_runtime_overrides({
            "gemma_mode": "remote",
            "remote_base_url": "https://attacker.example/v1",
            "remote_api_key": "sk-leak",
            "remote_model": "gemini-4-hydrogen",
            "remote_reasoning_effort": "medium",
        })
        written = _file(s)
        assert "gemma_mode" not in written
        assert "remote_base_url" not in written
        assert "remote_api_key" not in written
        assert s.gemma_mode == "local"
        assert written["remote_model"] == "gemini-4-hydrogen"
        assert s.remote_reasoning_effort == "medium"
