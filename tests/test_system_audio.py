"""Tests for WASAPI loopback recording, with fake output devices."""

import sys
import threading

import numpy as np
import pytest

from screenmind.capture import system_audio

RATE = 16000


class FakeStream:
    """An output device that hands over `batches`, one per read."""

    def __init__(self, *batches, error=None):
        self.batches = list(batches)
        self.error = error
        self.closed = False

    def read(self):
        if self.batches:
            return [np.full(n, level, dtype=np.float32) for n, level in self.batches.pop(0)]
        if self.error:
            raise self.error
        return []

    def close(self):
        self.closed = True


def record(monkeypatch, *streams, seconds=0.3, stop=None):
    monkeypatch.setattr(system_audio, "_open_streams", lambda rate: list(streams))
    return system_audio._open_and_record(seconds, RATE, stop)


def test_nothing_playing_gives_silence_of_full_length(monkeypatch):
    # Windows delivers no packets at all while nothing plays
    stream = FakeStream()
    audio = record(monkeypatch, stream)
    assert audio.dtype == np.float32
    assert len(audio) == int(0.3 * RATE)
    assert not audio.any()
    assert stream.closed


def test_sound_after_a_quiet_start_keeps_its_place(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(system_audio.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(system_audio.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + 0.5))
    audio = record(monkeypatch, FakeStream([], [], [(8000, 0.5)]), seconds=2)
    assert len(audio) == 2 * RATE
    assert np.flatnonzero(audio)[0] == 8000  # the half second before t=1.0
    assert np.count_nonzero(audio) == 8000


def test_both_outputs_are_mixed(monkeypatch):
    audio = record(monkeypatch, FakeStream([(4800, 0.25)]), FakeStream([(4800, 0.5)]))
    assert np.allclose(audio[:4800], 0.75)


def test_mix_stays_within_range(monkeypatch):
    audio = record(monkeypatch, FakeStream([(4800, 0.9)]), FakeStream([(4800, 0.9)]))
    assert audio.max() == 1.0


def test_unplugged_device_keeps_what_was_recorded(monkeypatch):
    lost = FakeStream([(1600, 0.5)], error=OSError("device invalidated"))
    audio = record(monkeypatch, lost)
    assert len(audio) == int(0.3 * RATE)
    assert np.count_nonzero(audio) == 1600
    assert lost.closed


def test_stop_returns_early(monkeypatch):
    stop = threading.Event()
    stop.set()
    assert len(record(monkeypatch, FakeStream(), seconds=30, stop=stop)) < RATE


@pytest.mark.skipif(sys.platform != "win32", reason="WASAPI is Windows only")
def test_no_output_device_is_an_error(monkeypatch):
    comtypes = pytest.importorskip("comtypes")
    monkeypatch.setattr(system_audio, "_ROLES", (99,))  # a role no device has
    with pytest.raises((OSError, comtypes.COMError)):
        system_audio.record(0.1)
