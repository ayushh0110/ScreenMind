"""
Audio Worker — Meeting Transcription
Auto-detects meeting apps, captures dual-channel audio (system + mic),
transcribes with Gemma 4's native audio encoder, and generates meeting summaries.
"""

import csv
import io
import logging
import re
import subprocess
import sys
import time
import threading
import wave
from datetime import datetime
from typing import List, Optional, Set, Tuple

import numpy as np

from screenmind.capture import system_audio
from screenmind.config import settings
from screenmind.engine.browsers import browser_label, is_browser
from screenmind.storage.database import Database

logger = logging.getLogger("screenmind.workers.audio_worker")


# Grace period (seconds) — keep recording if user briefly switches away
# Process-alive check handles native apps immediately; this is the safety-net timeout
MEETING_GRACE_PERIOD = 300  # 5 min — fallback for browser-based meetings

# Audio probe settings — confirm voice activity before recording
PROBE_DURATION = 2       # seconds of audio to sample per device
PROBE_COOLDOWN = 5       # seconds between probes when meeting app is in foreground
PROBE_RMS_THRESHOLD = 0.008  # minimum RMS energy to count as "voice detected" (lowered for Discord/earphone setups)
SILENCE_RMS_THRESHOLD = 0.003  # a chunk whose loudest half second is quieter is silence
SILENCE_AUTO_STOP_CHUNKS = 3  # stop meeting after N consecutive silent chunks (both mic+sys)

# Confirmation probing — avoid false triggers from notification sounds or ambient noise
PROBE_CONFIRM_COUNT = 2      # require N consecutive voice-detected probes before starting
PROBE_CONFIRM_WINDOW = 20    # probes must happen within N seconds to count as consecutive


# Re-check llama-server this often while transcription is unavailable, so
# meeting transcription recovers when the server starts after ScreenMind.
AVAILABILITY_RECHECK_SECONDS = 30


# Extra process names per meeting-app keyword, per platform. The name the OS
# reported for the meeting window is always watched too (see
# _meeting_process_names); these cover apps whose window owner and process
# differ, e.g. macOS reports "Microsoft Teams" but the process is "MSTeams".
# Matching is exact on the executable's base name (case-insensitive), so an
# editor with "discord" in a file path never counts as Discord running.
_MEETING_PROCESS_ALIASES = {
    "win32": {
        "discord": ["Discord.exe"],
        "zoom": ["Zoom.exe"],
        "teams": ["ms-teams.exe", "Teams.exe"],
        "webex": ["webexmta.exe", "CiscoCollabHost.exe"],
        "slack": ["slack.exe"],
    },
    "darwin": {
        "discord": ["Discord"],
        "zoom": ["zoom.us"],
        "teams": ["MSTeams", "Microsoft Teams"],
        "webex": ["Webex", "Cisco Webex Meetings"],
        "slack": ["Slack"],
    },
    "linux": {  # Linux truncates process names to 15 chars; all fit
        "discord": ["Discord", "discord"],
        "zoom": ["zoom"],
        "teams": ["teams", "teams-for-linux"],
        "webex": ["webex"],
        "slack": ["slack"],
    },
}


# Meetings running inside a browser tab are found by window title. Each
# pattern applies only while its keyword is in settings.meeting_apps.
#
# Patterns are anchored to how the services title their own tabs, because
# matching a product name anywhere would also catch e.g. "How to use
# Microsoft Teams - YouTube" — and a video's speech on the system audio passes
# the voice probe, so it would be recorded as a meeting. Titles are
# normalized first (see _normalize_title), so dashes are plain "-".
_TITLE_END = r"(?:\s+-\s|$)"  # end of the page's own title, before " - <browser>"
_BROWSER_MEETING_PATTERNS = [
    # In-call tab "Meet - abc-defg-hij", landing/PWA "Google Meet", or the
    # bare URL shown while the tab loads.
    ("meet", "Google Meet", re.compile(
        rf"^meet\s*[-:]\s|^google meet{_TITLE_END}|^meet\.google\.com/", re.IGNORECASE)),
    # Zoom web client.
    ("zoom", "Zoom", re.compile(
        rf"^zoom (?:meeting|workplace|webinar){_TITLE_END}|^app\.zoom\.us/", re.IGNORECASE)),
    # Teams web titles every page "<page> | Microsoft Teams".
    ("teams", "Microsoft Teams", re.compile(
        rf"\|\s*microsoft teams{_TITLE_END}|^microsoft teams{_TITLE_END}"
        r"|^teams\.(?:microsoft|live)\.com/", re.IGNORECASE)),
    ("webex", "Webex", re.compile(
        rf"^(?:cisco\s+)?webex(?:\s+meetings?)?{_TITLE_END}", re.IGNORECASE)),
]

# Edge inserts a zero-width space in "Microsoft Edge", and titles mix plain
# hyphens with en/em dashes. Built from code points so they stay visible here.
_ZERO_WIDTH_CHARS = "".join(map(chr, (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF)))
_DASH_CHARS = "".join(map(chr, (0x2013, 0x2014, 0x2212)))  # en dash, em dash, minus
_ZERO_WIDTH_RE = re.compile(f"[{_ZERO_WIDTH_CHARS}]")
_DASH_RE = re.compile(f"[{_DASH_CHARS}]")
_UNREAD_COUNT_RE = re.compile(r"^\(\d+\+?\)\s*")  # "(3) Chat | Microsoft Teams"


def _normalize_title(title: str) -> str:
    title = _ZERO_WIDTH_RE.sub("", title)
    title = _DASH_RE.sub("-", title)
    title = " ".join(title.split())
    return _UNREAD_COUNT_RE.sub("", title)


def _detect_meeting(app_name: str, window_title: Optional[str]) -> Optional[Tuple[str, bool]]:
    """Identify a meeting in the foreground window.

    Returns (label, in_browser) or None:
      - Native apps: the process name contains a meeting_apps keyword
        ("Zoom" → ("Zoom", False)).
      - Browsers: the window title matches a meeting service pattern
        ("Meet - abc-defg-hij - Microsoft Edge" → ("Google Meet (Edge)", True)).
    """
    keywords = settings.meeting_apps_list
    if is_browser(app_name):
        if not window_title:
            return None
        title = _normalize_title(window_title)
        for keyword, label, pattern in _BROWSER_MEETING_PATTERNS:
            if keyword in keywords and pattern.search(title):
                return f"{label} ({browser_label(app_name)})", True
        return None

    app_lower = app_name.lower()
    if any(k in app_lower for k in keywords):
        return app_name, False
    return None


def _meeting_process_names(app_name: str) -> List[str]:
    """Process names that mean a native meeting app is still running.

    Starts with the name the OS reported for the meeting window — ground
    truth, rather than a guess — plus known aliases for that app.
    """
    own = app_name.strip()
    if sys.platform == "win32" and not own.lower().endswith(".exe"):
        own += ".exe"  # the Windows adapter reports "Zoom" for Zoom.exe
    names = [own]

    table = _MEETING_PROCESS_ALIASES.get(sys.platform, _MEETING_PROCESS_ALIASES["linux"])
    app_lower = app_name.lower()
    for key, aliases in table.items():
        if key in app_lower:
            names += [a for a in aliases if a.lower() != own.lower()]
            break
    return names


def _running_process_names() -> Set[str]:
    """Lowercased executable base names of all running processes.

    Windows: one `tasklist` call (CSV, image name first). macOS/Linux:
    `ps -A -o comm=`, which behaves the same on BSD and procps, unlike pgrep's
    flags; macOS prints full paths for app bundles, so take the last part.
    """
    if sys.platform == "win32":
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=5,
            # No console flash under pythonw (constant only exists on Windows)
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            raise RuntimeError(f"tasklist exited with {result.returncode}")
        return {row[0].lower() for row in csv.reader(result.stdout.splitlines()) if row}

    result = subprocess.run(
        ["ps", "-A", "-o", "comm="],
        capture_output=True, text=True, timeout=3,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ps exited with {result.returncode}")
    return {
        line.strip().rsplit("/", 1)[-1].lower()
        for line in result.stdout.splitlines()
        if line.strip()
    }


class AudioWorker:
    """
    Background worker for meeting transcription.
    - Detects meeting apps via foreground window name
    - Captures system audio (WASAPI loopback) + microphone
    - Transcribes chunks with Gemma 4's audio encoder (via llama-server)
    - Accumulates transcript during meeting session
    - On meeting end: sends to Gemma for structured summary
    - Uses process-alive check + silence detection for robust end-of-meeting detection
    """

    def __init__(self, database: Database):
        self._db = database
        self._running = False
        self._available = False
        self._last_availability_check: float = 0.0
        self._unavailable_logged = False
        # Suspended while incognito: no detection, probing, or recording
        self._suspended = False

        # Session state
        self._in_meeting = False
        self._meeting_id: Optional[int] = None
        self._meeting_app: Optional[str] = None
        self._meeting_process: Optional[List[str]] = None  # e.g. ["Discord.exe"]
        self._session_start: Optional[datetime] = None
        self._session_transcript: List[str] = []
        self._last_meeting_app_seen: float = 0
        self._recording_thread: Optional[threading.Thread] = None
        self._stop_recording = threading.Event()

        # Audio probe state — confirms voice activity before starting
        self._probe_in_progress: bool = False
        self._probe_complete: bool = False
        self._probe_detected_audio: bool = False
        self._last_probe_time: float = 0
        self._pending_meeting_app: Optional[str] = None
        self._pending_in_browser: bool = False
        self._silence_logged_app: Optional[str] = None  # avoid repeating "no voice" logs
        self._sys_audio_warned = False  # system-audio open failure logged this meeting

        # Confirmation state — require multiple consecutive voice probes
        self._consecutive_voice_probes: int = 0
        self._first_voice_probe_time: float = 0

        # Audio config
        self._sample_rate = 16000  # Gemma audio encoder expects 16kHz
        self._chunk_duration = 15  # seconds per transcription chunk
        self._input_rates: dict[int, Tuple[str, int]] = {}  # index -> (name, rate)

        # Check transcription backend availability
        self._init_transcription()

    def _init_transcription(self):
        """Check that Gemma audio transcription is available via llama-server.

        Logs only on state changes, since this is re-run periodically while
        the server is down (see is_available).
        """
        was_available = self._available
        self._last_availability_check = time.time()
        try:
            from screenmind.engine import llm_client
            self._available = llm_client.is_available()
            error = None if self._available else "llama-server not available"
        except Exception as e:
            self._available = False
            error = f"Transcription init failed: {e}"

        if self._available and not was_available:
            logger.info("Gemma audio transcription ready (via llama-server).")
        elif error and not self._unavailable_logged:
            logger.warning(f"{error} — meeting transcription disabled until it is reachable")
        self._unavailable_logged = not self._available

    @property
    def is_available(self) -> bool:
        """Transcription enabled and llama-server reachable.

        If the server was down, it is re-checked at most every
        AVAILABILITY_RECHECK_SECONDS, so transcription recovers when
        llama-server starts after ScreenMind.
        """
        if not settings.meeting_transcription:
            return False
        if not self._available and (
            time.time() - self._last_availability_check >= AVAILABILITY_RECHECK_SECONDS
        ):
            self._init_transcription()
        return self._available

    @property
    def in_meeting(self) -> bool:
        return self._in_meeting

    @property
    def is_suspended(self) -> bool:
        return self._suspended

    def set_suspended(self, suspended: bool):
        """Stop (or resume) all meeting detection and recording.

        Used by incognito mode, which promises that nothing is recorded:
        suspending ends any recording in progress and blocks a probe that is
        already running from starting a new one.
        """
        self._suspended = suspended
        if suspended:
            self._consecutive_voice_probes = 0
            if self._in_meeting:
                logger.info("Meeting recording stopped (incognito)")
                self._stop_meeting()

    def check_meeting(self, app_name: str, window_title: Optional[str] = None):
        """
        Called by CaptureWorker every 5s with the foreground app name and
        window title. Detects meeting start/end transitions.

        Native meeting apps are matched by process name; meetings in a
        browser tab (Google Meet, Teams/Zoom web) by window title.

        Uses audio probe confirmation: when a meeting app is detected,
        we sample mic + system audio briefly. Recording only starts if
        actual voice activity is found. The probe thread directly triggers
        meeting start for minimal delay (~2-3s from voice to recording).
        """
        if self._suspended or not app_name or not self.is_available:
            return

        detected = _detect_meeting(app_name, window_title)

        if detected:
            self._last_meeting_app_seen = time.time()
            if not self._in_meeting and not self._probe_in_progress:
                # No probe running — start one if cooldown elapsed
                if time.time() - self._last_probe_time > PROBE_COOLDOWN:
                    self._pending_meeting_app, self._pending_in_browser = detected
                    self._start_audio_probe()
                # else: probe is still running, wait for next cycle
        elif self._in_meeting:
            # Grace period with process-alive check
            elapsed = time.time() - self._last_meeting_app_seen
            if elapsed > MEETING_GRACE_PERIOD:
                # Hard timeout — meeting definitely over
                logger.info(f"Meeting timeout ({elapsed:.0f}s away) — stopping")
                self._stop_meeting()
            elif elapsed > 30 and not self._is_meeting_process_alive():
                # Process dead — meeting truly over (30s debounce)
                logger.info("Meeting app process ended — stopping")
                self._stop_meeting()
        else:
            # Not a meeting app and not in meeting — reset silence log
            self._silence_logged_app = None

    def _is_meeting_process_alive(self) -> bool:
        """Check if the meeting app's native process is still running.
        Returns True for browser-based meetings (no process to check).
        """
        if not self._meeting_process:
            return True  # Browser-based → assume alive, rely on timeout

        try:
            running = _running_process_names()
        except Exception as e:
            logger.debug(f"Process list unavailable: {e}")
            return True  # Assume alive on error — don't stop recording
        return any(name.lower() in running for name in self._meeting_process)

    def _start_audio_probe(self):
        """Kick off a background audio probe to detect voice activity."""
        self._probe_in_progress = True
        thread = threading.Thread(target=self._do_audio_probe, daemon=True)
        thread.start()

    def _do_audio_probe(self):
        """
        Quick audio probe: sample mic + system audio for ~1s each.
        If voice detected → directly triggers _start_meeting (no waiting
        for the next 5s check_meeting cycle).
        """
        detected = False
        try:
            import sounddevice as sd

            samples = int(PROBE_DURATION * self._sample_rate)

            # ── 1. Probe microphone ───────────────────────────────────
            try:
                mic_audio = sd.rec(
                    samples, samplerate=self._sample_rate,
                    channels=1, dtype="float32",
                )
                sd.wait()
                rms = np.sqrt(np.mean(mic_audio ** 2))
                if rms > PROBE_RMS_THRESHOLD:
                    detected = True
                    logger.info(f"Mic voice detected (RMS={rms:.4f})")
            except Exception as e:
                logger.debug(f"Mic probe failed: {e}")

            # ── 2. Probe system audio (WASAPI loopback, else Stereo Mix) ──
            loopback_ok = False
            if not detected and system_audio.is_supported():
                try:
                    sys_audio = system_audio.record(PROBE_DURATION, self._sample_rate)
                    loopback_ok = True
                    rms = np.sqrt(np.mean(sys_audio ** 2))
                    if rms > PROBE_RMS_THRESHOLD:
                        detected = True
                        logger.info(f"System audio detected (RMS={rms:.4f})")
                except Exception as e:
                    self._warn_system_audio("WASAPI loopback", e)

            if not detected and not loopback_ok:
                loopback_id = None
                try:
                    devices = sd.query_devices()
                    for i, d in enumerate(devices):
                        name = d.get("name", "").lower()
                        if ("loopback" in name or "stereo mix" in name) \
                                and d.get("max_input_channels", 0) > 0:
                            loopback_id = i
                            break

                    if loopback_id is not None:
                        # RMS is a per-sample mean, so the threshold holds at any rate.
                        rate = self._pick_input_rate(
                            sd, loopback_id, self._sample_rate, d["default_samplerate"]
                        )
                        sys_audio = sd.rec(
                            int(PROBE_DURATION * rate), samplerate=rate,
                            channels=self._input_channels(d), dtype="float32",
                            device=loopback_id,
                        )
                        sd.wait()
                        rms = np.sqrt(np.mean(sys_audio ** 2))
                        if rms > PROBE_RMS_THRESHOLD:
                            detected = True
                            logger.info(f"System audio detected (RMS={rms:.4f})")
                except Exception as e:
                    # Loopback not available — mic-only probe is fine
                    self._forget_input_rate(loopback_id)
                    self._warn_system_audio("Stereo Mix", e)

        except ImportError:
            logger.debug("sounddevice not available for audio probe")
        except Exception as e:
            logger.debug(f"Audio probe error: {e}")
        finally:
            self._probe_in_progress = False
            self._last_probe_time = time.time()
            if detected:
                # Confirmation: require PROBE_CONFIRM_COUNT consecutive voice probes
                now = time.time()
                if (self._consecutive_voice_probes > 0 and
                        now - self._first_voice_probe_time > PROBE_CONFIRM_WINDOW):
                    # Too much time between probes — reset
                    self._consecutive_voice_probes = 0

                if self._consecutive_voice_probes == 0:
                    self._first_voice_probe_time = now
                self._consecutive_voice_probes += 1

                if self._consecutive_voice_probes >= PROBE_CONFIRM_COUNT:
                    # Confirmed! Start the meeting.
                    app = self._pending_meeting_app or "Unknown"
                    self._consecutive_voice_probes = 0
                    self._start_meeting(app, in_browser=self._pending_in_browser)
                else:
                    logger.info(f"Voice probe {self._consecutive_voice_probes}/{PROBE_CONFIRM_COUNT} "
                          f"— confirming before starting meeting...")
            else:
                # No voice — reset confirmation counter
                self._consecutive_voice_probes = 0
                if self._silence_logged_app != self._pending_meeting_app:
                    self._silence_logged_app = self._pending_meeting_app
                    logger.info(f"{self._pending_meeting_app} in foreground but no voice detected — skipping")

    def _start_meeting(self, app_name: str, in_browser: bool = False):
        """Begin recording a meeting session.

        Args:
            app_name: Native process name, or a label like "Google Meet (Edge)".
            in_browser: Meeting runs in a browser tab. There is no process to
                watch (a "Microsoft Teams (Edge)" label must not map to
                ms-teams.exe), so the end is detected by silence + timeout.
        """
        # Guard: a probe that started before incognito was turned on
        if self._suspended:
            return

        # Guard: don't record if active model can't transcribe audio
        from screenmind.engine import model_manager
        if not model_manager.is_audio_capable():
            logger.info(f"Meeting detected ({app_name}) but active model "
                  f"has no audio encoder — skipping recording")
            return

        self._in_meeting = True
        self._meeting_app = app_name
        self._session_start = datetime.now()
        self._session_transcript = []
        self._last_meeting_app_seen = time.time()
        self._sys_audio_warned = False
        self._input_rates.clear()  # each meeting asks the devices afresh

        # Resolve process names for process-alive checks
        self._meeting_process = None if in_browser else _meeting_process_names(app_name)

        # Insert meeting record
        self._meeting_id = self._db.insert_meeting(
            start_time=self._session_start,
            app_name=app_name,
        )
        proc_info = f", process={self._meeting_process}" if self._meeting_process else ", browser-based"
        logger.info(f"Meeting started ({app_name}{proc_info}) — recording...")

        # System-wide overlay notification
        try:
            from screenmind.ui.overlay import show_overlay_notification
            show_overlay_notification(
                title="ScreenMind is Transcribing",
                message=f"Meeting detected in {app_name} — recording audio...",
                duration=4.0,
                color="#ec4899",
            )
        except Exception:
            pass  # Notification is best-effort

        # Start recording in background thread
        self._stop_recording.clear()
        self._recording_thread = threading.Thread(
            target=self._recording_loop, daemon=True
        )
        self._recording_thread.start()

    def _stop_meeting(self):
        """End recording and trigger summary generation."""
        if not self._in_meeting:
            return

        self._in_meeting = False
        self._stop_recording.set()

        # Wait for recording thread to finish (skip if called from within it)
        if self._recording_thread and self._recording_thread.is_alive():
            if threading.current_thread() != self._recording_thread:
                self._recording_thread.join(timeout=5)

        end_time = datetime.now()
        duration = (end_time - self._session_start).total_seconds() / 60 if self._session_start else 0
        full_transcript = "\n".join(self._session_transcript)

        logger.info(f"Meeting ended ({duration:.1f} min, {len(self._session_transcript)} chunks)")

        # System-wide overlay notification
        try:
            from screenmind.ui.overlay import show_overlay_notification
            chunks = len(self._session_transcript)
            show_overlay_notification(
                title="✅ Meeting Recording Complete",
                message=f"{duration:.0f} min recorded • {chunks} audio chunks • Generating summary...",
                duration=5.0,
                color="#10b981",
            )
        except Exception:
            pass

        if self._meeting_id and full_transcript.strip():
            # Update with transcript (summary comes async)
            self._db.update_meeting(
                meeting_id=self._meeting_id,
                end_time=end_time,
                duration_minutes=round(duration, 1),
                transcript=full_transcript,
                summary="⏳ Generating summary...",
            )
            logger.info(f"Transcript saved ({len(full_transcript)} chars, {len(self._session_transcript)} chunks)")
            # Trigger summary in background thread
            summary_thread = threading.Thread(
                target=self._generate_summary,
                args=(self._meeting_id, full_transcript),
                daemon=True,
            )
            summary_thread.start()
        elif self._meeting_id:
            logger.warning(f"No transcript to save (session_transcript={len(self._session_transcript)} items)")
            self._db.update_meeting(
                meeting_id=self._meeting_id,
                end_time=end_time,
                duration_minutes=round(duration, 1),
                transcript="(No speech detected)",
                summary="No content to summarize.",
            )

        # Reset state
        self._meeting_id = None
        self._meeting_app = None
        self._meeting_process = None
        self._session_start = None
        self._session_transcript = []

    def _recording_loop(self):
        """
        Background thread: capture audio in chunks and transcribe.
        Records mic + system audio in parallel, transcribes each
        separately via Gemma for speaker-labeled output.
        """
        try:
            import sounddevice as sd
        except ImportError:
            logger.warning("sounddevice not installed — cannot record")
            return

        # Find the Stereo Mix / loopback input once (not every chunk). On Windows
        # it is only the fallback: system_audio reads the output device itself.
        loopback_id = self._find_loopback_device(sd)


        # Track consecutive silent chunks for auto-stop
        consecutive_silent = 0

        while not self._stop_recording.is_set():
            try:
                samples = int(self._chunk_duration * self._sample_rate)
                mic_audio = None
                sys_audio = None

                # ── Record mic + system audio in parallel ─────────
                if loopback_id is not None or system_audio.is_supported():
                    # Use threads to record both simultaneously
                    mic_buf = {"data": None}
                    sys_buf = {"data": None}

                    def record_mic():
                        try:
                            mic_buf["data"] = sd.rec(
                                samples, samplerate=self._sample_rate,
                                channels=1, dtype="float32",
                            )
                            sd.wait()
                        except Exception as e:
                            logger.debug(f"Mic record error: {e}")

                    def record_sys():
                        if system_audio.is_supported():
                            try:
                                sys_buf["data"] = system_audio.record(
                                    self._chunk_duration, self._sample_rate, self._stop_recording
                                )
                                return
                            except Exception as e:
                                self._warn_system_audio("WASAPI loopback", e)
                        if loopback_id is None:
                            return
                        device_name = loopback_id
                        try:
                            device = sd.query_devices(loopback_id)
                            device_name = device["name"]
                            rate = self._pick_input_rate(
                                sd, loopback_id, self._sample_rate, device["default_samplerate"]
                            )
                            sys_samples = int(self._chunk_duration * rate)
                            # Use a separate InputStream for system audio
                            channels = self._input_channels(device)
                            buf = np.zeros((sys_samples, channels), dtype="float32")
                            pos = [0]
                            def callback(indata, frames, time_info, status):
                                end = min(pos[0] + frames, sys_samples)
                                n = end - pos[0]
                                buf[pos[0]:end] = indata[:n]
                                pos[0] = end
                            with sd.InputStream(
                                device=loopback_id, samplerate=rate,
                                channels=channels, dtype="float32", callback=callback
                            ):
                                # Wait for recording to complete or stop signal
                                start = time.time()
                                while pos[0] < sys_samples and not self._stop_recording.is_set():
                                    time.sleep(0.05)
                                    if time.time() - start > self._chunk_duration + 2:
                                        break
                            sys_buf["data"] = self._resample_audio(
                                buf[:pos[0]].mean(axis=1), rate, self._sample_rate
                            )
                        except Exception as e:
                            self._forget_input_rate(loopback_id)
                            self._warn_system_audio(device_name, e)

                    mic_thread = threading.Thread(target=record_mic, daemon=True)
                    sys_thread = threading.Thread(target=record_sys, daemon=True)
                    mic_thread.start()
                    sys_thread.start()

                    # Wait for both to complete (or stop signal)
                    for _ in range(self._chunk_duration * 10 + 20):
                        if self._stop_recording.is_set():
                            try: sd.stop()
                            except: pass
                            break
                        if not mic_thread.is_alive() and not sys_thread.is_alive():
                            break
                        time.sleep(0.1)
                    mic_thread.join(timeout=2)
                    sys_thread.join(timeout=2)

                    mic_audio = mic_buf["data"]
                    sys_audio = sys_buf["data"]
                    if mic_audio is not None:
                        mic_audio = mic_audio.flatten()
                    if sys_audio is not None:
                        sys_audio = sys_audio.flatten()
                else:
                    # No loopback — mic only
                    audio_data = sd.rec(
                        samples, samplerate=self._sample_rate,
                        channels=1, dtype="float32",
                    )
                    for _ in range(self._chunk_duration * 10):
                        if self._stop_recording.is_set():
                            sd.stop()
                            break
                        time.sleep(0.1)
                    else:
                        sd.wait()
                    mic_audio = audio_data.flatten() if audio_data is not None else None

                # ── Transcribe mic and system audio separately ────
                # Keeps [You] / [Others] labels — accurate with earphones
                mic_had_speech = False
                sys_had_speech = False
                if mic_audio is not None and len(mic_audio) > self._sample_rate:
                    mic_had_speech = self._transcribe_chunk(mic_audio, speaker="You")
                if sys_audio is not None and len(sys_audio) > self._sample_rate:
                    sys_had_speech = self._transcribe_chunk(sys_audio, speaker="Others")

                # ── Silence-based auto-stop ───────────────────────
                # If both mic AND system are silent, user likely left the call
                if not mic_had_speech and not sys_had_speech:
                    consecutive_silent += 1
                    if consecutive_silent >= SILENCE_AUTO_STOP_CHUNKS:
                        logger.info(f"{consecutive_silent} consecutive silent chunks -- auto-stopping meeting")
                        self._stop_meeting()
                        return
                else:
                    consecutive_silent = 0

            except Exception as e:
                logger.error(f"Recording error: {e}")
                if not self._stop_recording.is_set():
                    time.sleep(2)

    @staticmethod
    def _find_loopback_device(sd):
        """Find WASAPI loopback or Stereo Mix device for system audio."""
        try:
            devices = sd.query_devices()
            for i, d in enumerate(devices):
                name = d.get("name", "").lower()
                if ("loopback" in name or "stereo mix" in name) \
                        and d.get("max_input_channels", 0) > 0:
                    logger.info(f"Found system audio device: {d['name']}")
                    return i
        except Exception:
            pass
        logger.info("No Stereo Mix or loopback input device found")
        return None

    @staticmethod
    def _input_channels(device: dict) -> int:
        """Channels to open a system-audio device with: stereo when it has it.

        Some Realtek Stereo Mix drivers accept a mono stream without an error
        but never fill its buffer. The channels are mixed to mono afterwards.
        """
        return min(2, device["max_input_channels"])

    def _pick_input_rate(
        self, sd, device: int, preferred: int, default_rate: float
    ) -> int:
        """Return `preferred` if the device accepts it, else the device's own rate.

        The choice is remembered for the device's index and name, so reopening the
        same device does not ask it again, while a different device at that index is
        asked.
        """
        info = sd.query_devices(device)
        name = info["name"]
        remembered = self._input_rates.get(device)
        if remembered is not None and remembered[0] == name:
            return remembered[1]
        try:
            sd.check_input_settings(
                device=device, samplerate=preferred,
                channels=self._input_channels(info), dtype="float32"
            )
            rate = preferred
        except sd.PortAudioError:
            rate = int(default_rate)
        self._input_rates[device] = (name, rate)
        return rate

    def _warn_system_audio(self, source, error: Exception) -> None:
        """Log a failed system-audio open, once per meeting."""
        if not self._sys_audio_warned:
            self._sys_audio_warned = True
            logger.warning(f"System audio could not be recorded from {source}: {error}")

    def _forget_input_rate(self, device: Optional[int]) -> None:
        """Forget the device's rate after a failed open, so it is asked again."""
        self._input_rates.pop(device, None)

    @staticmethod
    def _resample_audio(audio: np.ndarray, rate: int, target: int) -> np.ndarray:
        """Convert 1-D audio recorded at `rate` to `target` Hz."""
        if rate == target or len(audio) == 0:
            return audio
        if rate > target:
            # Low-pass below the new Nyquist so content above 8 kHz does not fold into speech.
            cutoff = 0.875 * (target / 2) / rate
            taps = np.arange(-50, 51)
            kernel = 2 * cutoff * np.sinc(2 * cutoff * taps) * np.hamming(len(taps))
            audio = np.convolve(audio, kernel / kernel.sum(), mode="same")
        n_out = int(round(len(audio) * target / rate))
        positions = np.arange(n_out) * (rate / target)
        return np.interp(positions, np.arange(len(audio)), audio).astype(np.float32)

    @staticmethod
    def _normalize_audio(audio: np.ndarray) -> np.ndarray:
        """
        Normalize audio volume for consistent transcription input.
        Prevents issues with very quiet or very loud recordings.
        """
        if audio is None or len(audio) == 0:
            return audio
        peak = np.max(np.abs(audio))
        if peak > 0.001:  # Not silence
            audio = audio / peak * 0.85  # Normalize to 85% of max
        return audio

    def _loudest_rms(self, audio: np.ndarray) -> float:
        """RMS of the loudest half second, so a few words in a long chunk count."""
        window = self._sample_rate // 2
        power = [np.mean(audio[i:i + window] ** 2) for i in range(0, len(audio), window)]
        return float(np.sqrt(max(power)))

    def _transcribe_chunk(self, audio_data: np.ndarray, speaker: str = "You") -> bool:
        """Transcribe a single audio chunk with Gemma 4's audio encoder.
        Returns True if speech was detected and transcribed."""
        if len(audio_data) < self._sample_rate:
            return False  # Too short

        try:
            # Checked before normalizing, which would raise background noise to
            # the level of speech
            if self._loudest_rms(audio_data) < SILENCE_RMS_THRESHOLD:
                return False
            audio_data = self._normalize_audio(audio_data)

            # Convert float32 numpy array to WAV bytes for Gemma
            audio_int16 = (audio_data * 32767).astype(np.int16)
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)  # 16-bit
                wf.setframerate(self._sample_rate)
                wf.writeframes(audio_int16.tobytes())
            wav_bytes = buf.getvalue()

            from screenmind.engine import llm_client
            text = llm_client.transcribe_audio(
                audio_bytes=wav_bytes,
                prompt="Transcribe this audio accurately. Output only the transcription, nothing else.",
                audio_format="wav",
                temperature=0.1,
                max_tokens=1024,
            )

            text = text.strip() if text else ""
            if text and len(text) > 5:  # Ignore very short fragments
                self._session_transcript.append(f"[{speaker}] {text}")
                logger.info(f"[{speaker}] {text[:100]}{'...' if len(text) > 100 else ''}")
                return True
            return False
        except Exception as e:
            logger.error(f"Transcription error: {e}")
            return False

    def _generate_summary(self, meeting_id: int, transcript: str):
        """Generate a structured meeting summary using Gemma.
        Uses map-reduce for long transcripts: chunk → summarize each → combine.
        """
        try:
            from screenmind.engine import llm_client

            FINAL_PROMPT_TEMPLATE = """You are a meeting notes assistant. Summarize this meeting content into structured sections.
Be concise and actionable. Extract the key information.

{content}

Generate a structured summary with these exact sections:

TOPICS DISCUSSED:
- topic 1
- topic 2

PROBLEMS RAISED:
- problem (if any)

SOLUTIONS PROPOSED:
- solution (if any)

ACTION ITEMS:
- [Speaker] specific action item

If a section has no content, write "None discussed."
"""

            if len(transcript) <= 4000:
                # Short transcript — single call
                prompt = FINAL_PROMPT_TEMPLATE.format(content=f"Meeting transcript:\n{transcript}")
                summary = llm_client.generate(prompt=prompt, temperature=0.3, max_tokens=1024)
            else:
                # Long transcript — map-reduce
                # Step 1: chunk transcript into ~3000 char segments
                chunk_size = 3000
                chunks = []
                for i in range(0, len(transcript), chunk_size):
                    chunks.append(transcript[i:i + chunk_size])

                logger.info(f"Long transcript ({len(transcript)} chars) — "
                      f"map-reduce with {len(chunks)} chunks")

                # Step 2: summarize each chunk
                chunk_summaries = []
                for idx, chunk in enumerate(chunks):
                    chunk_prompt = (
                        f"Summarize this portion ({idx + 1}/{len(chunks)}) of a meeting transcript. "
                        f"Extract key topics, decisions, and action items. Be concise.\n\n"
                        f"Transcript segment:\n{chunk}"
                    )
                    try:
                        chunk_summary = llm_client.generate(
                            prompt=chunk_prompt, temperature=0.3, max_tokens=512,
                        )
                        if chunk_summary and chunk_summary.strip():
                            chunk_summaries.append(f"--- Part {idx + 1} ---\n{chunk_summary.strip()}")
                            logger.info(f"Chunk {idx + 1}/{len(chunks)} summarized")
                    except Exception as e:
                        logger.warning(f"Chunk {idx + 1} summary failed: {e}")
                        chunk_summaries.append(f"--- Part {idx + 1} ---\n(Summary failed)")

                # Step 3: combine chunk summaries into final structured summary
                combined = "\n\n".join(chunk_summaries)
                prompt = FINAL_PROMPT_TEMPLATE.format(
                    content=f"Combined meeting summaries:\n{combined[:4000]}"
                )
                summary = llm_client.generate(prompt=prompt, temperature=0.3, max_tokens=1024)

            if summary and summary.strip():
                self._db.update_meeting_summary(meeting_id, summary.strip())
                logger.info(f"Meeting summary generated ({len(summary)} chars)")
            else:
                logger.warning("Empty summary from Gemma")
        except Exception as e:
            logger.error(f"Summary generation failed: {e}")
            self._db.update_meeting_summary(
                meeting_id, f"❌ Summary failed: {str(e)[:100]}"
            )

    def force_stop(self):
        """Force-stop current meeting recording (e.g., on shutdown)."""
        if self._in_meeting:
            self._stop_meeting()

    @property
    def stats(self) -> dict:
        return {
            "available": self._available,
            "enabled": settings.meeting_transcription,
            "in_meeting": self._in_meeting,
            "meeting_app": self._meeting_app,
            "transcript_chunks": len(self._session_transcript),
            "probing": self._probe_in_progress,
        }
