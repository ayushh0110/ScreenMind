"""Record what the computer is playing, on Windows, through WASAPI loopback.

Loopback reads the output device directly. A "Stereo Mix" input is not needed,
and unlike Stereo Mix it keeps working while a call holds the microphone.
"""

import ctypes
import logging
import struct
import sys
import threading
import time
from typing import Optional

import numpy as np

logger = logging.getLogger("screenmind.capture.system_audio")

_CLSCTX_ALL = 23
_RENDER = 0
_ROLES = (0, 2)  # default output, communications output (native call apps use it)
_SHARED = 0
# Loopback, with Windows converting (and filtering) to the format we ask for
_STREAM_FLAGS = 0x00020000 | 0x80000000 | 0x08000000
_BUFFER_100NS = 10_000_000  # 1 second
_SILENT = 0x2
_POLL_SECONDS = 0.01
_GAP_SECONDS = 0.1

_com = None  # the COM interfaces, once defined


def is_supported() -> bool:
    return sys.platform == "win32"


def _interfaces():
    """COM interfaces, defined on first use: comtypes exists only on Windows."""
    global _com
    if _com is not None:
        return _com
    from ctypes import POINTER, c_int, c_int64, c_uint32, c_void_p, c_wchar_p
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    def method(name, *args):
        return COMMETHOD([], HRESULT, name, *args)

    class IMMDevice(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [
            method("Activate", (["in"], POINTER(GUID)), (["in"], c_uint32),
                   (["in"], c_void_p), (["out"], POINTER(c_void_p))),
            method("OpenPropertyStore", (["in"], c_uint32), (["in"], c_void_p)),
            method("GetId", (["out"], POINTER(c_void_p))),
        ]

    class IMMDeviceEnumerator(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [
            method("EnumAudioEndpoints", (["in"], c_int), (["in"], c_uint32), (["in"], c_void_p)),
            method("GetDefaultAudioEndpoint", (["in"], c_int), (["in"], c_int),
                   (["out"], POINTER(POINTER(IMMDevice)))),
        ]

    class IAudioClient(IUnknown):
        _iid_ = GUID("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
        _methods_ = [
            method("Initialize", (["in"], c_int), (["in"], c_uint32), (["in"], c_int64),
                   (["in"], c_int64), (["in"], c_void_p), (["in"], c_void_p)),
            method("GetBufferSize", (["in"], c_void_p)),
            method("GetStreamLatency", (["in"], c_void_p)),
            method("GetCurrentPadding", (["in"], c_void_p)),
            method("IsFormatSupported", (["in"], c_int), (["in"], c_void_p), (["in"], c_void_p)),
            method("GetMixFormat", (["in"], c_void_p)),
            method("GetDevicePeriod", (["in"], c_void_p), (["in"], c_void_p)),
            method("Start"),
            method("Stop"),
            method("Reset"),
            method("SetEventHandle", (["in"], c_void_p)),
            method("GetService", (["in"], POINTER(GUID)), (["out"], POINTER(c_void_p))),
        ]

    class IAudioCaptureClient(IUnknown):
        _iid_ = GUID("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
        _methods_ = [
            method("GetBuffer", (["in"], POINTER(c_void_p)), (["in"], POINTER(c_uint32)),
                   (["in"], POINTER(c_uint32)), (["in"], c_void_p), (["in"], c_void_p)),
            method("ReleaseBuffer", (["in"], c_uint32)),
            method("GetNextPacketSize", (["out"], POINTER(c_uint32))),
        ]

    _com = (IMMDevice, IMMDeviceEnumerator, IAudioClient, IAudioCaptureClient, c_wchar_p)
    return _com


class _LoopbackStream:
    """One output device, read as mono float32."""

    def __init__(self, device, rate: int):
        _, _, IAudioClient, IAudioCaptureClient, _ = _interfaces()
        raw = device.Activate(ctypes.byref(IAudioClient._iid_), _CLSCTX_ALL, None)
        self._client = ctypes.cast(raw, ctypes.POINTER(IAudioClient))
        # WAVEFORMATEX: IEEE float, 1 channel, 32 bits
        fmt = ctypes.create_string_buffer(struct.pack("<HHIIHHH", 3, 1, rate, rate * 4, 4, 32, 0), 18)
        self._client.Initialize(_SHARED, _STREAM_FLAGS, _BUFFER_100NS, 0,
                                ctypes.cast(fmt, ctypes.c_void_p), None)
        raw = self._client.GetService(ctypes.byref(IAudioCaptureClient._iid_))
        self._capture = ctypes.cast(raw, ctypes.POINTER(IAudioCaptureClient))
        self._client.Start()

    def read(self):
        """Return the packets waiting now, as a list of arrays."""
        packets = []
        while self._capture.GetNextPacketSize():
            data, frames, flags = ctypes.c_void_p(), ctypes.c_uint32(), ctypes.c_uint32()
            self._capture.GetBuffer(ctypes.byref(data), ctypes.byref(frames),
                                    ctypes.byref(flags), None, None)
            if flags.value & _SILENT:
                packets.append(np.zeros(frames.value, dtype=np.float32))
            else:
                packets.append(np.frombuffer(
                    ctypes.string_at(data, frames.value * 4), dtype=np.float32))
            self._capture.ReleaseBuffer(frames.value)
        return packets

    def close(self):
        try:
            self._client.Stop()
        except Exception:
            pass  # the device may be gone


def _open_streams(rate: int) -> list:
    """Open the default output, and the communications output if it is another device."""
    from comtypes import GUID, CoCreateInstance
    _, IMMDeviceEnumerator, _, _, c_wchar_p = _interfaces()
    enumerator = CoCreateInstance(
        GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"), IMMDeviceEnumerator, _CLSCTX_ALL)
    streams, seen, error = [], set(), ""
    for role in _ROLES:
        try:
            device = enumerator.GetDefaultAudioEndpoint(_RENDER, role)
            raw_id = device.GetId()
            device_id = ctypes.cast(raw_id, c_wchar_p).value
            ctypes.windll.ole32.CoTaskMemFree(ctypes.c_void_p(raw_id))
            if device_id in seen:
                continue
            seen.add(device_id)
            streams.append(_LoopbackStream(device, rate))
        except Exception as e:
            error = str(e)  # not e: its traceback would keep COM objects alive
    if not streams:
        raise OSError(f"no output device could be opened: {error}")
    return streams


def _record(streams: list, seconds: float, rate: int, stop) -> np.ndarray:
    parts = [[] for _ in streams]
    counts = [0] * len(streams)
    alive = [True] * len(streams)
    start = time.monotonic()
    while True:
        elapsed = min(time.monotonic() - start, seconds)
        for i, stream in enumerate(streams):
            packets = []
            if alive[i]:
                try:
                    packets = stream.read()
                except Exception as e:
                    alive[i] = False  # e.g. headphones unplugged; the next call reopens
                    logger.debug(f"Output device lost while recording: {e}")
            # Windows sends nothing while nothing plays: fill the gap, to keep time
            gap = int(elapsed * rate) - counts[i] - sum(map(len, packets))
            if gap > _GAP_SECONDS * rate:
                packets.insert(0, np.zeros(gap, dtype=np.float32))
            for packet in packets:
                parts[i].append(packet)
                counts[i] += len(packet)
        if elapsed >= seconds or (stop is not None and stop.is_set()):
            break
        time.sleep(_POLL_SECONDS)

    total = int(elapsed * rate)
    mixed = np.zeros(total, dtype=np.float32)
    for device_parts in parts:
        if device_parts:
            audio = np.concatenate(device_parts)[:total]
            mixed[:len(audio)] += audio
    return np.clip(mixed, -1.0, 1.0)


def _open_and_record(seconds: float, rate: int, stop) -> np.ndarray:
    streams = _open_streams(rate)
    try:
        return _record(streams, seconds, rate, stop)
    finally:
        for stream in streams:
            stream.close()


def record(seconds: float, rate: int = 16000,
           stop: Optional[threading.Event] = None) -> np.ndarray:
    """Record the computer's sound as mono float32 at `rate`; blocks for `seconds`.

    Returns early, with what was recorded, when `stop` is set. Raises when no
    output device can be read.
    """
    import comtypes
    comtypes.CoInitialize()
    try:
        return _open_and_record(seconds, rate, stop)
    finally:
        comtypes.CoUninitialize()  # every COM object is released by now
