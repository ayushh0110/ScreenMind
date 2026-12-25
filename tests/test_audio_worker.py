"""Tests for the meeting AudioWorker — availability, process checks, meeting detection."""

import contextlib
import logging
import subprocess
import sys
from unittest.mock import ANY, MagicMock, patch

import numpy as np
import pytest

import screenmind.workers.audio_worker as aw

# Real browser title fragments, built from code points so they stay visible in source:
# Edge's window titles contain a zero-width space in "Microsoft Edge".
EDGE = "Microsoft" + chr(0x200B) + " Edge"
EN_DASH = chr(0x2013)


@pytest.fixture
def worker():
    """An AudioWorker whose startup llama-server check found nothing."""
    with patch("screenmind.engine.llm_client.is_available", return_value=False):
        w = aw.AudioWorker(database=MagicMock())
    return w


@pytest.fixture
def transcription_on(monkeypatch):
    monkeypatch.setattr(aw.settings, "meeting_transcription", True)


# ── Availability recovery ──────────────────────────────────────────────

class TestAvailability:
    def test_disabled_setting_never_checks_server(self, worker, monkeypatch):
        monkeypatch.setattr(aw.settings, "meeting_transcription", False)
        with patch("screenmind.engine.llm_client.is_available") as health:
            assert worker.is_available is False
            health.assert_not_called()

    def test_recovers_when_server_comes_up(self, worker, transcription_on, monkeypatch):
        now = [worker._last_availability_check]
        monkeypatch.setattr(aw.time, "time", lambda: now[0])

        with patch("screenmind.engine.llm_client.is_available", return_value=True) as health:
            # Within the re-check window: no new health request
            now[0] += aw.AVAILABILITY_RECHECK_SECONDS - 1
            assert worker.is_available is False
            health.assert_not_called()

            # After the window: re-checked and recovered
            now[0] += 2
            assert worker.is_available is True
            health.assert_called_once()

    def test_rechecks_at_most_once_per_window(self, worker, transcription_on, monkeypatch):
        now = [worker._last_availability_check + aw.AVAILABILITY_RECHECK_SECONDS]
        monkeypatch.setattr(aw.time, "time", lambda: now[0])

        with patch("screenmind.engine.llm_client.is_available", return_value=False) as health:
            for _ in range(5):
                assert worker.is_available is False
            assert health.call_count == 1

    def test_available_server_not_rechecked(self, transcription_on):
        with patch("screenmind.engine.llm_client.is_available", return_value=True):
            w = aw.AudioWorker(database=MagicMock())
        with patch("screenmind.engine.llm_client.is_available") as health:
            assert w.is_available is True
            health.assert_not_called()


# ── Process-alive check ────────────────────────────────────────────────

def _ps(*names):
    return subprocess.CompletedProcess(args=[], returncode=0, stdout="\n".join(names) + "\n")


def _tasklist_csv(*names):
    """`tasklist /FO CSV /NH` output listing the given image names."""
    rows = [f'"{n}","1234","Console","1","9,000 K"' for n in names]
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=chr(10).join(rows) + chr(10))


class TestMeetingProcessNames:
    """The OS-reported name is always watched, plus known aliases."""

    @pytest.mark.parametrize("platform,app,expected", [
        # Windows adapter reports the exe stem
        ("win32", "Zoom", ["Zoom.exe"]),
        ("win32", "Teams", ["Teams.exe", "ms-teams.exe"]),  # classic Teams
        ("win32", "ms-teams", ["ms-teams.exe", "Teams.exe"]),
        ("darwin", "zoom.us", ["zoom.us"]),
        ("darwin", "Microsoft Teams", ["Microsoft Teams", "MSTeams"]),
        ("linux", "teams-for-linux", ["teams-for-linux", "teams"]),
        # Unknown app (custom keyword): still watched by its own name
        ("linux", "jitsi-meet", ["jitsi-meet"]),
    ])
    def test_lookup(self, monkeypatch, platform, app, expected):
        monkeypatch.setattr(aw.sys, "platform", platform)
        assert aw._meeting_process_names(app) == expected


class TestProcessAlive:
    def test_browser_meeting_assumed_alive(self, worker):
        worker._meeting_process = None
        assert worker._is_meeting_process_alive() is True

    def test_windows_tasklist(self, worker, monkeypatch):
        monkeypatch.setattr(aw.sys, "platform", "win32")
        worker._meeting_process = ["Zoom.exe"]
        out = _tasklist_csv("System Idle Process", "Zoom.exe")
        with patch.object(aw.subprocess, "run", return_value=out) as run:
            assert worker._is_meeting_process_alive() is True
            assert run.call_args[0][0] == ["tasklist", "/FO", "CSV", "/NH"]
            assert run.call_count == 1  # one call, not one per name

    def test_windows_not_running(self, worker, monkeypatch):
        monkeypatch.setattr(aw.sys, "platform", "win32")
        worker._meeting_process = ["Zoom.exe"]
        with patch.object(aw.subprocess, "run", return_value=_tasklist_csv("ZoomIt64.exe")):
            assert worker._is_meeting_process_alive() is False  # exact name, not prefix

    def test_macos_app_bundle_path(self, worker, monkeypatch):
        """macOS ps prints full paths for app bundles."""
        monkeypatch.setattr(aw.sys, "platform", "darwin")
        worker._meeting_process = ["zoom.us"]
        out = _ps("/sbin/launchd", "/Applications/zoom.us.app/Contents/MacOS/zoom.us")
        with patch.object(aw.subprocess, "run", return_value=out) as run:
            assert worker._is_meeting_process_alive() is True
            assert run.call_args[0][0] == ["ps", "-A", "-o", "comm="]

    def test_new_teams_on_macos(self, worker, monkeypatch):
        monkeypatch.setattr(aw.sys, "platform", "darwin")
        worker._meeting_process = ["MSTeams", "Microsoft Teams"]
        out = _ps("/Applications/Microsoft Teams.app/Contents/MacOS/MSTeams")
        with patch.object(aw.subprocess, "run", return_value=out):
            assert worker._is_meeting_process_alive() is True

    def test_linux_case_insensitive_exact(self, worker, monkeypatch):
        monkeypatch.setattr(aw.sys, "platform", "linux")
        worker._meeting_process = ["Discord", "discord"]
        with patch.object(aw.subprocess, "run", return_value=_ps("systemd", "Discord")):
            assert worker._is_meeting_process_alive() is True

    def test_no_substring_false_positive(self, worker, monkeypatch):
        """An editor or helper with 'discord' in its name/path is not Discord."""
        monkeypatch.setattr(aw.sys, "platform", "linux")
        worker._meeting_process = ["Discord", "discord"]
        out = _ps("nvim", "discord-rpc-helper", "/home/me/discord-bot/run.sh")
        with patch.object(aw.subprocess, "run", return_value=out):
            assert worker._is_meeting_process_alive() is False

    def test_ps_failure_assumes_alive(self, worker, monkeypatch):
        monkeypatch.setattr(aw.sys, "platform", "linux")
        worker._meeting_process = ["zoom"]
        with patch.object(aw.subprocess, "run", side_effect=FileNotFoundError("ps")):
            assert worker._is_meeting_process_alive() is True


# ── Meeting detection (native apps + browser tabs) ─────────────────────

@pytest.fixture
def default_meeting_apps(monkeypatch):
    monkeypatch.setattr(aw.settings, "meeting_apps", "zoom,teams,meet,webex,slack,discord")


@pytest.mark.usefixtures("default_meeting_apps")
class TestDetectMeeting:
    @pytest.mark.parametrize("app,title,label", [
        # Google Meet in Edge — Edge's zero-width space and "and N more pages" suffix
        ("msedge", "Meet - abc-defg-hij and 2 more pages - Personal - " + EDGE,
         "Google Meet (Edge)"),
        ("msedge", "Meet " + EN_DASH + " abc-defg-hij - " + EDGE, "Google Meet (Edge)"),
        ("chrome", "Meet - abc-defg-hij - Google Chrome", "Google Meet (Chrome)"),
        ("chrome", "Google Meet - Google Chrome", "Google Meet (Chrome)"),
        ("firefox", "meet.google.com/abc-defg-hij — Mozilla Firefox", "Google Meet (Firefox)"),
        # Other services on the web
        ("msedge", "Meeting with Priya | Microsoft Teams - " + EDGE, "Microsoft Teams (Edge)"),
        ("chrome", "Zoom Meeting - Google Chrome", "Zoom (Chrome)"),
        ("brave", "Cisco Webex Meetings - Brave", "Webex (Brave)"),
        # Unread counts prefixed by web apps
        ("chrome", "(3) Chat | Microsoft Teams - Google Chrome", "Microsoft Teams (Chrome)"),
        # Linux Wayland app IDs
        ("google-chrome", "Meet - abc-defg-hij", "Google Meet (Chrome)"),
        ("microsoft-edge", "Meet - abc-defg-hij", "Google Meet (Edge)"),
        # macOS app names
        ("Google Chrome", "Meet - abc-defg-hij", "Google Meet (Chrome)"),
        ("Microsoft Edge", "Meet - abc-defg-hij", "Google Meet (Edge)"),
        ("Arc", "Meet - abc-defg-hij", "Google Meet (Arc)"),
        ("Firefox", "Meet - abc-defg-hij", "Google Meet (Firefox)"),
    ])
    def test_browser_meetings(self, app, title, label):
        assert aw._detect_meeting(app, title) == (label, True)

    @pytest.mark.parametrize("app,title", [
        # Videos/searches *about* a meeting service: their speech would pass the
        # voice probe, so these must never count as meetings
        ("chrome", "Google Meet tips and tricks 2026 - YouTube - Google Chrome"),
        ("msedge", "How to use Microsoft Teams for beginners - YouTube - " + EDGE),
        ("chrome", "How to Record a Zoom Meeting - YouTube - Google Chrome"),
        ("chrome", "webex login - Google Search - Google Chrome"),
        ("chrome", "Microsoft Teams vs Slack: which is better? - Google Chrome"),
        ("chrome", "Zoom Meeting tutorial - YouTube - Google Chrome"),
        ("chrome", "Meeting notes.docx - Google Docs - Google Chrome"),
        ("msedge", "Meet the team - Google Docs - " + EDGE),
        ("chrome", "How to zoom in on photos - Google Search - Google Chrome"),
        ("firefox", "Inbox (3) - Gmail — Mozilla Firefox"),
        ("chrome", None),
    ])
    def test_ordinary_browser_tabs_ignored(self, app, title):
        assert aw._detect_meeting(app, title) is None

    def test_native_apps_unchanged(self):
        assert aw._detect_meeting("Zoom", "Zoom Meeting") == ("Zoom", False)
        assert aw._detect_meeting("ms-teams", None) == ("ms-teams", False)
        assert aw._detect_meeting("Code", "Meet - abc - Visual Studio Code") is None

    def test_keyword_removed_disables_browser_pattern(self, monkeypatch):
        monkeypatch.setattr(aw.settings, "meeting_apps", "zoom,teams")
        assert aw._detect_meeting("chrome", "Meet - abc-defg-hij - Google Chrome") is None
        assert aw._detect_meeting("chrome", "Zoom Meeting - Google Chrome") == ("Zoom (Chrome)", True)


@pytest.mark.usefixtures("default_meeting_apps", "transcription_on")
class TestCheckMeeting:
    @pytest.fixture
    def live_worker(self, worker):
        worker._available = True
        worker._start_audio_probe = MagicMock()
        return worker

    def test_meet_in_edge_starts_probe(self, live_worker):
        live_worker.check_meeting("msedge", "Meet - abc-defg-hij - " + EDGE)
        live_worker._start_audio_probe.assert_called_once()
        assert live_worker._pending_meeting_app == "Google Meet (Edge)"
        assert live_worker._pending_in_browser is True

    def test_process_name_only_still_works(self, live_worker):
        """Older callers pass only the app name."""
        live_worker.check_meeting("Zoom")
        live_worker._start_audio_probe.assert_called_once()
        assert live_worker._pending_in_browser is False

    def test_plain_browser_tab_no_probe(self, live_worker):
        live_worker.check_meeting("msedge", "GitHub - " + EDGE)
        live_worker._start_audio_probe.assert_not_called()


class TestStartMeetingProcess:
    @pytest.fixture
    def started(self, worker, monkeypatch):
        worker._recording_loop = lambda: None
        monkeypatch.setattr("screenmind.engine.model_manager.is_audio_capable", lambda: True)
        monkeypatch.setattr("screenmind.ui.overlay.show_overlay_notification", lambda *a, **k: None)
        yield worker
        worker._stop_recording.set()

    def test_browser_meeting_has_no_process(self, started, monkeypatch):
        """A "Microsoft Teams (Edge)" label must not map to ms-teams.exe."""
        monkeypatch.setattr(aw.sys, "platform", "win32")
        started._start_meeting("Microsoft Teams (Edge)", in_browser=True)
        assert started._meeting_process is None
        started._db.insert_meeting.assert_called_once()
        assert started._db.insert_meeting.call_args.kwargs["app_name"] == "Microsoft Teams (Edge)"

    def test_native_meeting_maps_process(self, started, monkeypatch):
        monkeypatch.setattr(aw.sys, "platform", "win32")
        started._start_meeting("Zoom")
        assert started._meeting_process == ["Zoom.exe"]


# ── Incognito suspension ───────────────────────────────────────────────

class TestSuspended:
    def test_check_meeting_ignored_while_suspended(self, worker, transcription_on, default_meeting_apps):
        worker._available = True
        worker._start_audio_probe = MagicMock()
        worker.set_suspended(True)
        worker.check_meeting("Zoom")
        worker._start_audio_probe.assert_not_called()

    def test_suspending_stops_recording(self, worker):
        worker._in_meeting = True
        worker._stop_meeting = MagicMock()
        worker.set_suspended(True)
        worker._stop_meeting.assert_called_once()

    def test_probe_cannot_start_meeting_while_suspended(self, worker, monkeypatch):
        """A probe already running when incognito turns on must not start recording."""
        monkeypatch.setattr("screenmind.engine.model_manager.is_audio_capable", lambda: True)
        worker.set_suspended(True)
        worker._start_meeting("Zoom")
        assert worker.in_meeting is False
        worker._db.insert_meeting.assert_not_called()

    def test_resume_detection(self, worker, transcription_on, default_meeting_apps):
        worker._available = True
        worker._start_audio_probe = MagicMock()
        worker.set_suspended(True)
        worker.set_suspended(False)
        worker.check_meeting("Zoom")
        worker._start_audio_probe.assert_called_once()


# ── System audio sample rate ───────────────────────────────────────────

@pytest.fixture(autouse=True)
def no_real_loopback(monkeypatch):
    """Never record this computer's sound; TestLoopback turns a fake one on."""
    monkeypatch.setattr(aw.system_audio, "is_supported", lambda: False)


SYS_DEVICE = 1
CHUNK_SECONDS = 2


class FakePortAudioError(Exception):
    pass


class FakeSoundDevice:
    """Stands in for the sounddevice module: a microphone and a Stereo Mix device."""

    PortAudioError = FakePortAudioError

    def __init__(self, sys_rates, default_rate):
        self.sys_rates = sys_rates  # rates the Stereo Mix device accepts
        self.default_rate = default_rate
        self.streams = []
        self.recs = []

    def query_devices(self, device=None):
        devices = [
            {"name": "Microphone", "max_input_channels": 1, "default_samplerate": 16000.0},
            {"name": "Stereo Mix", "max_input_channels": 2,
             "default_samplerate": float(self.default_rate)},
        ]
        return devices if device is None else devices[device]

    def _check(self, device, samplerate):
        if device == SYS_DEVICE and samplerate not in self.sys_rates:
            raise FakePortAudioError("Invalid sample rate")

    def check_input_settings(self, device=None, samplerate=None, **kwargs):
        self._check(device, samplerate)

    def rec(self, frames, samplerate=None, channels=1, dtype=None, device=None):
        self.recs.append({"frames": frames, "samplerate": samplerate, "device": device})
        self._check(device, samplerate)
        level = 0.5 if device == SYS_DEVICE and channels == 2 else 0.0
        return np.full((frames, channels), level, dtype="float32")

    def wait(self):
        pass

    def stop(self):
        pass

    @contextlib.contextmanager
    def InputStream(self, **kwargs):
        self.streams.append(kwargs)
        self._check(kwargs["device"], kwargs["samplerate"])
        # Like some Realtek drivers: a mono stream opens but delivers silence
        level = 0.5 if kwargs["channels"] == 2 else 0.0
        block = np.full((1024, kwargs["channels"]), level, dtype="float32")
        for _ in range(0, int(kwargs["samplerate"] * CHUNK_SECONDS) + 1024, 1024):
            kwargs["callback"](block, len(block), None, None)
        yield


def record_chunks(worker, fake, monkeypatch, chunks=1):
    """Run the recording loop for `chunks` chunks; return the audio delivered as [Others]."""
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    worker._chunk_duration = CHUNK_SECONDS
    others, mic_chunks = [], [0]

    def transcribe(audio, speaker="You"):
        if speaker == "Others":
            others.append(audio)
        else:
            mic_chunks[0] += 1
            if mic_chunks[0] >= chunks:
                worker._stop_recording.set()
        return False

    worker._transcribe_chunk = transcribe
    worker._recording_loop()
    return others


class TestSystemAudioRate:
    def test_device_refusing_16k_is_recorded_at_its_own_rate(self, worker, monkeypatch):
        fake = FakeSoundDevice(sys_rates={48000}, default_rate=48000)
        others = record_chunks(worker, fake, monkeypatch)
        assert fake.streams[-1]["samplerate"] == 48000
        assert len(others) == 1
        assert np.abs(others[0]).max() > 0.1  # stereo open; mono would be silent

    def test_reopened_device_is_not_asked_for_its_rate_again(self, worker, monkeypatch):
        fake = FakeSoundDevice(sys_rates={48000}, default_rate=48000)
        fake.check_input_settings = MagicMock(wraps=fake.check_input_settings)
        others = record_chunks(worker, fake, monkeypatch, chunks=3)
        assert [stream["samplerate"] for stream in fake.streams] == [48000] * 3
        assert len(others) == 3
        fake.check_input_settings.assert_called_once_with(
            device=SYS_DEVICE, samplerate=16000, channels=2, dtype="float32"
        )

    def test_rate_that_stops_working_is_asked_for_again(self, worker, monkeypatch):
        fake = FakeSoundDevice(sys_rates={48000}, default_rate=48000)
        record_chunks(worker, fake, monkeypatch)
        fake.sys_rates, fake.default_rate = {44100}, 44100  # device now at 44.1 kHz
        worker._stop_recording.clear()
        others = record_chunks(worker, fake, monkeypatch, chunks=2)
        rates = [stream["samplerate"] for stream in fake.streams]
        assert rates == [48000, 48000, 44100]
        assert len(others) == 1

    def test_probe_asks_again_after_remembered_rate_fails(self, worker, monkeypatch):
        fake = FakeSoundDevice(sys_rates={48000}, default_rate=48000)
        monkeypatch.setitem(sys.modules, "sounddevice", fake)
        worker._do_audio_probe()
        fake.sys_rates, fake.default_rate = {44100}, 44100
        worker._do_audio_probe()
        worker._do_audio_probe()
        rates = [rec["samplerate"] for rec in fake.recs if rec["device"] == SYS_DEVICE]
        assert rates == [48000, 48000, 44100]

    def test_other_device_at_same_index_is_asked_for_its_rate(
        self, worker, monkeypatch
    ):
        fake = FakeSoundDevice(sys_rates={48000}, default_rate=48000)
        record_chunks(worker, fake, monkeypatch)
        docked = FakeSoundDevice(sys_rates={16000}, default_rate=44100)
        devices = docked.query_devices()
        devices[SYS_DEVICE]["name"] = "Stereo Mix (USB dock)"
        docked.query_devices = lambda device=None: (
            devices if device is None else devices[device]
        )
        worker._stop_recording.clear()
        others = record_chunks(worker, docked, monkeypatch)
        assert docked.streams[-1]["samplerate"] == 16000
        assert len(others) == 1

    def test_new_meeting_asks_device_for_its_rate_again(self, worker, monkeypatch):
        fake = FakeSoundDevice(sys_rates={48000}, default_rate=48000)
        record_chunks(worker, fake, monkeypatch)
        fake.sys_rates = {16000, 48000}  # device now accepts 16 kHz as well
        monkeypatch.setattr("screenmind.engine.model_manager.is_audio_capable", lambda: True)
        monkeypatch.setattr("screenmind.ui.overlay.show_overlay_notification", lambda *a, **k: None)
        with patch.object(aw.threading, "Thread"):
            worker._start_meeting("Zoom")
        others = record_chunks(worker, fake, monkeypatch)
        assert [stream["samplerate"] for stream in fake.streams] == [48000, 16000]
        assert len(others) == 1

    @pytest.mark.parametrize("rate", [48000, 44100])
    def test_delivered_audio_is_16k_for_its_duration(self, worker, monkeypatch, rate):
        fake = FakeSoundDevice(sys_rates={rate}, default_rate=rate)
        others = record_chunks(worker, fake, monkeypatch)
        assert len(others) == 1
        assert others[0].ndim == 1
        assert others[0].dtype == np.float32
        assert len(others[0]) == CHUNK_SECONDS * 16000

    @staticmethod
    def level_ratio_after_conversion(freq, rate):
        tone = np.sin(2 * np.pi * freq * np.arange(rate) / rate).astype(np.float32)
        out = aw.AudioWorker._resample_audio(tone, rate, 16000)
        # The middle half keeps the filter's edge effects out of the measurement.
        middle = [x[len(x) // 4:3 * len(x) // 4] for x in (tone, out)]
        return np.sqrt(np.mean(middle[1] ** 2) / np.mean(middle[0] ** 2))

    @pytest.mark.parametrize("rate", [48000, 44100])
    def test_tone_above_8k_is_filtered_out(self, rate):
        # Unfiltered, a 12 kHz tone folds back to 4 kHz, in the middle of speech.
        assert self.level_ratio_after_conversion(12000, rate) < 0.01

    @pytest.mark.parametrize("rate", [48000, 44100])
    def test_speech_band_tone_keeps_its_level(self, rate):
        assert 0.95 < self.level_ratio_after_conversion(1000, rate) < 1.05

    def test_device_accepting_16k_is_opened_as_today(self, worker, monkeypatch):
        fake = FakeSoundDevice(sys_rates={16000, 48000}, default_rate=48000)
        others = record_chunks(worker, fake, monkeypatch)
        assert fake.streams == [{"device": SYS_DEVICE, "samplerate": 16000, "channels": 2,
                                 "dtype": "float32", "callback": ANY}]
        assert len(others[0]) == CHUNK_SECONDS * 16000

    def test_16k_mono_input_is_returned_unchanged(self):
        audio = np.linspace(-1, 1, 16000, dtype="float32")
        assert aw.AudioWorker._resample_audio(audio, 16000, 16000) is audio

    def test_probe_falls_back_to_device_rate(self, worker, monkeypatch):
        fake = FakeSoundDevice(sys_rates={48000}, default_rate=48000)
        monkeypatch.setitem(sys.modules, "sounddevice", fake)
        worker._do_audio_probe()
        assert fake.recs[-1] == {"frames": aw.PROBE_DURATION * 48000,
                                 "samplerate": 48000, "device": SYS_DEVICE}
        assert worker._consecutive_voice_probes == 1

    def test_failed_open_warns_once_per_meeting(self, worker, monkeypatch, caplog):
        fake = FakeSoundDevice(sys_rates=set(), default_rate=48000)
        with caplog.at_level(logging.WARNING, logger="screenmind.workers.audio_worker"):
            record_chunks(worker, fake, monkeypatch, chunks=2)
        assert len(fake.streams) == 2
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "Stereo Mix" in warnings[0]
        assert "Invalid sample rate" in warnings[0]


class TestLoopback:
    """Windows reads the output device itself; Stereo Mix is only the fallback."""

    @pytest.fixture
    def fake(self, monkeypatch):
        fake = FakeSoundDevice(sys_rates={48000}, default_rate=48000)
        monkeypatch.setitem(sys.modules, "sounddevice", fake)
        monkeypatch.setattr(aw.system_audio, "is_supported", lambda: True)
        return fake

    @staticmethod
    def played(level):
        return lambda seconds, rate=16000, stop=None: np.full(int(seconds * rate), level, "float32")

    def test_call_sound_is_recorded_without_stereo_mix(self, worker, fake, monkeypatch):
        monkeypatch.setattr(aw.system_audio, "record", self.played(0.3))
        monkeypatch.setattr(worker, "_find_loopback_device", lambda sd: None)
        others = record_chunks(worker, fake, monkeypatch)
        assert [len(a) for a in others] == [CHUNK_SECONDS * 16000]
        assert fake.streams == []

    def test_probe_hears_the_call(self, worker, fake, monkeypatch):
        monkeypatch.setattr(aw.system_audio, "record", self.played(0.3))
        worker._do_audio_probe()
        assert worker._consecutive_voice_probes == 1

    def test_probe_trusts_a_silent_loopback(self, worker, fake, monkeypatch):
        monkeypatch.setattr(aw.system_audio, "record", self.played(0.0))
        worker._do_audio_probe()
        assert worker._consecutive_voice_probes == 0
        assert all(rec["device"] != SYS_DEVICE for rec in fake.recs)

    def test_failed_loopback_falls_back_to_stereo_mix(self, worker, fake, monkeypatch, caplog):
        monkeypatch.setattr(aw.system_audio, "record", MagicMock(side_effect=OSError("no output")))
        with caplog.at_level(logging.WARNING, logger="screenmind.workers.audio_worker"):
            others = record_chunks(worker, fake, monkeypatch, chunks=2)
        assert len(others) == 2
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "no output" in warnings[0]


class TestSilence:
    """Background noise must not reach the model, which would answer it with made-up text."""

    NOISE = 0.0011  # a quiet room on a real headset mic

    @pytest.fixture
    def heard(self, worker, monkeypatch):
        """The WAV clips sent to the model."""
        clips = []

        def transcribe(audio_bytes, **kwargs):
            clips.append(audio_bytes)
            return "(No audio provided for transcription.)"

        monkeypatch.setattr("screenmind.engine.llm_client.transcribe_audio", transcribe)
        return clips

    def noise(self, seconds=15):
        rng = np.random.default_rng(0)
        return rng.normal(0, self.NOISE, seconds * 16000).astype("float32")

    def test_background_noise_is_silence(self, worker, heard):
        assert worker._transcribe_chunk(self.noise()) is False
        assert heard == []
        assert worker._session_transcript == []

    def test_a_few_quiet_words_are_kept(self, worker, heard):
        audio = self.noise()
        t = np.arange(16000) / 16000
        audio[80000:96000] += (0.007 * np.sin(2 * np.pi * 200 * t)).astype("float32")
        assert worker._transcribe_chunk(audio) is True
        assert len(heard) == 1

    def test_quiet_speech_is_still_raised_for_the_model(self, worker, heard):
        t = np.arange(32000) / 16000
        worker._transcribe_chunk((0.01 * np.sin(2 * np.pi * 200 * t)).astype("float32"))
        samples = np.frombuffer(heard[0][44:], dtype="<i2")
        assert np.abs(samples).max() == pytest.approx(0.85 * 32767, rel=0.01)

    def test_noise_does_not_keep_a_meeting_going(self, worker, heard, monkeypatch):
        fake = FakeSoundDevice(sys_rates={48000}, default_rate=48000)
        fake.rec = lambda frames, **kwargs: self.noise(2)[:frames].reshape(-1, 1)
        monkeypatch.setitem(sys.modules, "sounddevice", fake)
        monkeypatch.setattr(worker, "_find_loopback_device", lambda sd: None)
        monkeypatch.setattr(aw.time, "sleep", lambda seconds: None)
        worker._chunk_duration = 2
        stopped = []
        monkeypatch.setattr(worker, "_stop_meeting", lambda: stopped.append(True))
        worker._recording_loop()
        assert stopped == [True]
        assert heard == []
