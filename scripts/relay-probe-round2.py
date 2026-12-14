#!/usr/bin/env python3
"""Round-two diagnostic probe: why does the real converter fail?

Round one established that the Pure plays *every* raw-socket case - converter
audio, converter headers, HTTP/1.0, simple path - while the real converter URL
still fails. So the remaining difference is not codec, sample rate or ICY
spelling. This probe isolates the three things round one could not: the exact
request target, the startup delivery pattern, and the real ASGI/Uvicorn stack.

It is a development diagnostic, not a feature. It proxies two public radio
streams, it is unauthenticated, and it must never be installed as part of the
service or exposed to the internet.

How a session works
-------------------
One warm connection to the converter's own BBC Newcastle MP3 stream and one to
SomaFM feed every case through a bounded ring buffer. Every case is a fixed
path (plus, for the URL group, a fixed query) served from that same audio with
the same frozen profile-D header block, HTTP/1.0 and a close-delimited body -
exactly as round one's S6 did - except for the one property the case varies.

Each case is a controlled approximation, not a byte-for-byte copy of the real
service. Paths differ, live audio differs, and the production trace is
measured on the maintainer's machine, not the reporter's Pi. A result is
strongest where two cases share the same source, headers and delivery, and
nothing here proves a firmware defect or that a radio decoded anything: only
the filled-in results page says a human heard sound.

Case groups
-----------
R   baseline: R0 reproduces round one's working S6, R1 is an independent
    SomaFM control.
U   request target: path, query, percent-encoding, length, the exact original
    failing URL, and the converter's own v1 URL shape.
B   initial audio burst: 0 to 65,536 bytes, combined or split, including the
    converter's measured 1.5 s burst.
W   write ordering and timing: header/body split, 10-250 ms gaps, delayed
    response, TCP_NODELAY off, and the measured production startup trace.
H   HTTP stack: the real dev3 Uvicorn/h11 adapter and, when available, stock
    h11 and an isolated real converter instance.

Every advertised endpoint is ready at once, so the reporter can test in any
order; the console prints a short primary list and the optional follow-ups.

Usage
-----
::

    python3 scripts/relay-probe-round2.py --port 8124
    python3 scripts/relay-probe-round2.py --port 8124 --radio-ip 192.168.1.50
    python3 scripts/relay-probe-round2.py --port 8124 --capture --radio-ip 192.168.1.50
    python3 scripts/relay-probe-round2.py --repack relay-probe-results/20261213T164759Z

No third-party packages are needed for the raw cases. The ASGI group needs the
converter's own virtualenv (it imports ``radioconv``); it is skipped, with a
recorded reason, when that is unavailable. FFmpeg is not required.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import datetime
import html
import http.client
import ipaddress
import json
import math
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile
from typing import Any, Callable, ClassVar, Dict, Iterable, List, Optional, Tuple

#: The converter's own stream for the issue's station, on loopback. The port is
#: replaced by --converter-url when the service listens elsewhere.
DEFAULT_CONVERTER_URL = (
    "http://127.0.0.1:8123/stream?url=http%3A%2F%2Flsn.lv%2Fbbcradio.m3u8"
    "%3Fstation%3Dbbc_radio_newcastle%26bitrate%3D320000&codec=mp3&br=128k"
    "&name=BBC%20Radio%20Newcastle"
)

#: The reporter-confirmed working control.
DEFAULT_UPSTREAM = "http://ice2.somafm.com/groovesalad-128-mp3"

#: SomaFM answers 403 to the radios' own ``FSL IR*`` signatures and to curl's
#: default, so the probe fetches as a media player. The radio's real User-Agent
#: is what gets logged inbound.
UPSTREAM_AGENT = "VLC/3.0.20 LibVLC/3.0.20"

#: The frozen converter version, used only when pyproject.toml is absent (a bare
#: single-file download). Recorded as ``version_source`` so it is never passed
#: off as a live measurement.
FROZEN_VERSION = "2.4.5.dev3+pr.icecast"

#: The exact original failing request-target from issue #3. Only the host and
#: port differ when the probe serves it.
ORIGINAL_TARGET = (
    "/stream?url=http%3A%2F%2Flsn.lv%2Fbbcradio.m3u8"
    "%3Fstation%3Dbbc_radio_newcastle%26bitrate%3D320000&codec=mp3&br=128k"
    "&name=BBC%20Radio%20Newcastle"
)

#: The same request with only the inner URL's reserved characters encoded.
MINIMAL_TARGET = (
    "/stream?url=http://lsn.lv/bbcradio.m3u8?station=bbc_radio_newcastle"
    "%26bitrate=320000&codec=mp3&br=128k&name=BBC%20Radio%20Newcastle"
)

#: Profile D, frozen from a raw request to the running dev3 converter. The
#: header block is 410 bytes with the BBC label; tests assert the exact fields.
PROFILE_D_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("Content-Type", "audio/mpeg"),
    ("Cache-Control", "no-cache, no-store"),
    ("Expires", "Mon, 26 Jul 1997 05:00:00 GMT"),
    ("Pragma", "no-cache"),
    ("icy-description", "HLS Radio Converter"),
    ("icy-url", "https://github.com/clifarr/HLS-Radio-Converter"),
    ("icy-genre", "Various"),
    ("icy-pub", "0"),
)

#: Round one's S6 header builder is kept as the exact behavioural baseline. Its
#: output is what the reporter's S6 used; the frozen profile-D block above is
#: what the live service sends today. Where they differ, the difference is
#: recorded rather than smoothed over.
S6_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("Content-Type", "audio/mpeg"),
    ("Cache-Control", "no-cache, no-store"),
    ("Expires", "Mon, 26 Jul 1997 05:00:00 GMT"),
    ("Pragma", "no-cache"),
    ("icy-description", "HLS Radio Converter"),
    ("icy-url", "https://github.com/clifarr/HLS-Radio-Converter"),
    ("icy-genre", "Various"),
    ("icy-pub", "0"),
)

#: The default production startup trace, measured on 2026-12-13 against the
#: dev3 converter (macOS arm64, local HLS fixture, 128 kbit/s MP3, 44.1 kHz).
#: It is *emulated* for the reporter: their Pi will differ. Offsets are ms from
#: the request; ``writes`` are application writes after the headers.
DEFAULT_PRODUCTION_TRACE: Dict[str, Any] = {
    "measured_on": "2026-12-13",
    "measured_by": "maintainer",
    "platform": "macOS arm64",
    "source": "local HLS fixture, MP3 128 kbit/s 44.1 kHz stereo",
    "emulated_for_reporter": True,
    "request_to_headers_ms": 135.0,
    "header_bytes": 410,
    "writes": [
        {"at_ms": 138.0, "bytes": 4000},
        {"at_ms": 138.0, "bytes": 4000},
        {"at_ms": 139.0, "bytes": 359},
        {"at_ms": 143.0, "bytes": 4000},
        {"at_ms": 143.0, "bytes": 4000},
        {"at_ms": 143.0, "bytes": 359},
        {"at_ms": 147.0, "bytes": 4000},
        {"at_ms": 147.0, "bytes": 4000},
        {"at_ms": 148.0, "bytes": 359},
    ],
    "cumulative_audio": {
        512: 138.0,
        2048: 138.0,
        4000: 138.0,
        8192: 139.0,
        16384: 143.0,
        24000: 183.0,
    },
    "steady_slice_ms": 250.0,
    "notes": (
        "Headers are a separate write from the first audio. Audio arrives in "
        "4000-byte slices about 4-5 ms apart; the 24 KB burst is complete by "
        "183 ms. Steady state is capped at 250 ms of audio per write."
    ),
}


# --------------------------------------------------------------------- MP3
def frame_length(header: bytes) -> int:
    """Bytes in the MPEG audio frame whose four-byte header this is, or 0."""
    if len(header) < 4 or header[0] != 0xFF or (header[1] & 0xE0) != 0xE0:
        return 0
    version = (header[1] >> 3) & 0x03
    layer = (header[1] >> 1) & 0x03
    bitrate_index = (header[2] >> 4) & 0x0F
    sample_index = (header[2] >> 2) & 0x03
    padding = (header[2] >> 1) & 0x01
    if version == 1 or layer == 0 or bitrate_index in (0, 15) or sample_index == 3:
        return 0
    if version == 3:  # MPEG 1
        bitrates = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]
        rates = [44100, 48000, 32000]
        if layer == 3:
            return (12 * bitrates[bitrate_index] * 1000 // rates[sample_index] + padding) * 4
        return 144 * bitrates[bitrate_index] * 1000 // rates[sample_index] + padding
    if version == 2:
        bitrates = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]
        rates = [22050, 24000, 16000]
    else:
        bitrates = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]
        rates = [11025, 12000, 8000]
    if layer == 3:
        return 72 * bitrates[bitrate_index] * 1000 // rates[sample_index] + padding
    return 144 * bitrates[bitrate_index] * 1000 // rates[sample_index] + padding


def frame_boundary(buf: bytes, start: int = 0) -> Optional[int]:
    """Offset of the first plausible, self-consistent MPEG frame, or None."""
    for index in range(start, max(start, len(buf) - 4)):
        length = frame_length(buf[index : index + 4])
        if not length:
            continue
        following = index + length
        if following + 4 > len(buf):
            return index  # the frame fits only because the buffer ends
        if frame_length(buf[following : following + 4]):
            return index
    return None


def describe_stream(buf: bytes) -> Dict[str, Any]:
    """Validate consecutive MPEG audio frames and describe them."""
    info: Dict[str, Any] = {
        "ok": False,
        "errors": [],
        "frames": 0,
        "offset": 0,
        "bitrate_kbps": None,
        "sample_rate": None,
        "channels": None,
        "mpeg_version": None,
        "layer": None,
    }
    offset = frame_boundary(buf)
    if offset is None:
        info["errors"].append("no MPEG frame sync")
        return info
    info["offset"] = offset
    index = offset
    frames = 0
    bitrates: collections.Counter = collections.Counter()
    while index + 4 <= len(buf):
        length = frame_length(buf[index : index + 4])
        if not length or index + length > len(buf):
            break
        header = buf[index : index + 4]
        version = (header[1] >> 3) & 0x03
        layer = (header[1] >> 1) & 0x03
        bitrate_index = (header[2] >> 4) & 0x0F
        sample_index = (header[2] >> 2) & 0x03
        mode = (header[3] >> 6) & 0x03
        table = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]
        if version != 3:
            table = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]
        rates = (
            [44100, 48000, 32000]
            if version == 3
            else ([22050, 24000, 16000] if version == 2 else [11025, 12000, 8000])
        )
        bitrates[table[bitrate_index]] += 1
        if frames == 0:
            info.update(
                bitrate_kbps=table[bitrate_index],
                sample_rate=rates[sample_index],
                mpeg_version={3: "1", 2: "2", 0: "2.5"}.get(version, "?"),
                layer={1: "III", 2: "II", 3: "I"}.get(layer, "?"),
                channels="mono" if mode == 3 else ("joint stereo" if mode == 1 else "stereo"),
            )
        frames += 1
        index += length
    info["frames"] = frames
    info["ok"] = frames >= 2
    if not info["ok"]:
        info["errors"].append(f"only {frames} consecutive frame(s)")
    if len(bitrates) > 1:
        info["errors"].append("bitrate varies between frames (VBR)")
    return info


class IcyStripper:
    """Remove Shoutcast metadata blocks from an upstream stream.

    The grid is counted in audio bytes and survives chunk boundaries: the
    length byte of a block may arrive in a later read than the audio it
    follows. A zero-length block is legal and means "no metadata".
    """

    def __init__(self, metaint: Optional[int]) -> None:
        self.metaint = int(metaint) if metaint else 0
        self.blocks = 0
        self._audio = 0
        self._need_length = False
        self._remaining = 0

    def feed(self, data: bytes) -> bytes:
        if not self.metaint:
            return data
        out = bytearray()
        index = 0
        while index < len(data):
            if self._remaining:
                take = min(self._remaining, len(data) - index)
                index += take
                self._remaining -= take
                continue
            if self._need_length:
                length = data[index] * 16
                index += 1
                self._need_length = False
                self._audio = 0
                self.blocks += 1
                if length:
                    self._remaining = length
                continue
            take = min(self.metaint - self._audio, len(data) - index)
            out += data[index : index + take]
            index += take
            self._audio += take
            if self._audio >= self.metaint:
                self._need_length = True
        return bytes(out)


# ------------------------------------------------------------------ upstream
class Upstream:
    """One validated HTTP connection to an audio stream."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.connection: Optional[http.client.HTTPConnection] = None
        self.response: Optional[http.client.HTTPResponse] = None
        self.meta: Dict[str, Any] = {}
        self.metaint: Optional[int] = None

    def open(self) -> Dict[str, Any]:
        parts = urllib.parse.urlsplit(self.url)
        if parts.scheme not in ("http", "https"):
            raise ValueError("only http(s) upstreams are supported")
        if not parts.hostname:
            raise ValueError("upstream URL has no host")
        connection_class = (
            http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        )
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        self.connection = connection_class(parts.hostname, parts.port, timeout=15)
        self.connection.request(
            "GET",
            target,
            headers={
                "User-Agent": UPSTREAM_AGENT,
                "Accept": "*/*",
                "Accept-Encoding": "identity",
                "Icy-MetaData": "0",
            },
        )
        self.response = self.connection.getresponse()
        status = self.response.status
        if status != 200:
            raise ValueError(f"upstream answered {status}")
        headers = [(name, value) for name, value in self.response.getheaders()]
        lowered = {name.lower(): value for name, value in headers}
        encoding = lowered.get("content-encoding", "identity").lower()
        if encoding not in ("", "identity"):
            raise ValueError(f"upstream used unsupported content-encoding {encoding!r}")
        content_type = lowered.get("content-type", "")
        if not content_type.startswith("audio/"):
            raise ValueError(f"upstream content-type is not audio ({content_type!r})")
        with contextlib.suppress(ValueError):
            self.metaint = int(lowered.get("icy-metaint", "0")) or None
        self.meta = {
            "status": status,
            "http_version": (self.response.version == 11 and "1.1") or "1.0",
            "content_type": content_type,
            "server": lowered.get("server", ""),
            "icy_metaint": self.metaint,
            "headers": headers,
            "final_url": self.url,
        }
        return self.meta

    def read(self, size: int) -> bytes:
        assert self.response is not None
        return self.response.read(size)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            if self.response is not None:
                self.response.close()
        with contextlib.suppress(Exception):
            if self.connection is not None:
                self.connection.close()


def redact_url(url: str) -> str:
    """Scheme, host, port and path only - no query, fragment or credentials."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or "?"
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<unparseable>"
    return f"{parts.scheme}://{host}{port}{parts.path}"


def _safe_headers(headers: Iterable[Tuple[str, str]]) -> List[Tuple[str, str]]:
    drop = {"set-cookie", "authorization", "proxy-authorization", "www-authenticate", "cookie"}
    return [
        (name, value) for name, value in headers if name.lower() not in drop and len(value) <= 200
    ]


def _safe_target(target: str) -> str:
    """Full target for the known fixture URLs, redacted hash otherwise.

    The reporter's own converter URL carries no secret, so the exact bytes are
    the evidence we need. Anything else could carry a token, so it is reduced to
    its path and the caller records a hash for comparison.
    """
    known = {ORIGINAL_TARGET, MINIMAL_TARGET, "/stream"}
    if target in known or target.startswith("/bbc-") or target.startswith("/soma-"):
        return _clean(target, 512)
    path = target.split("?", 1)[0]
    return _clean(path, 200) + "?<redacted>"


def _clean(value: str, limit: int) -> str:
    text = "".join(ch for ch in value if ch >= " " and ch != "\x7f")
    return text.strip()[:limit]


# -------------------------------------------------------------------- source
class Cursor:
    """One listener's read position in a shared ring buffer."""

    def __init__(self, source: Source, offset: int) -> None:
        self.source = source
        self.offset = offset
        self.overruns = 0
        self.starved_seconds = 0.0

    def read(self, limit: int, timeout: float) -> Optional[bytes]:
        return self.source._read_cursor(self, limit, timeout)

    def close(self) -> None:
        self.source._release(self)


class Source:
    """A warmed, validated ring of audio shared by every case.

    One producer thread owns the upstream connection; listeners read by
    absolute offset. A listener that falls behind is skipped forward to the
    oldest byte still held (counted as an overrun) rather than being allowed to
    grow the buffer or slow anyone else down.
    """

    def __init__(self, name: str, url: str, *, prebuffer: int, max_buffer: int) -> None:
        self.name = name
        self.url = url
        self.prebuffer = max(prebuffer, 131072)
        self.max_buffer = max(max_buffer, 262144)
        self.buffer = bytearray()
        self.base = 0
        self.ended = False
        self.error: Optional[str] = None
        self.meta: Dict[str, Any] = {}
        self.format: Dict[str, Any] = {}
        self.first_audio_sha256: Optional[str] = None
        self.ready = threading.Event()
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        #: Live cursors. Trimming must never overtake one: a paced listener and
        #: a paced producer run at the same rate, so any jitter would otherwise
        #: skip audio out of the ring and manufacture a discontinuity.
        self._cursors: set[Cursor] = set()
        self.bytes_in = 0
        self.stripped_blocks = 0

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"src-{self.name}", daemon=True)
        self._thread.start()

    def wait_ready(self, timeout: float) -> bool:
        return self.ready.wait(timeout)

    @property
    def usable(self) -> bool:
        return self.ready.is_set() and self.error is None

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        upstream = Upstream(self.url)
        try:
            self.meta = upstream.open()
        except Exception as exc:  # noqa: BLE001 - reported, never raised at a listener
            self.error = f"{type(exc).__name__}: {_clean(str(exc), 120)}"
            upstream.close()
            with self._cond:
                self.ended = True
                self.ready.set()
                self._cond.notify_all()
            return
        try:
            stripper = IcyStripper(upstream.metaint)
            pending = bytearray()
            while not self._stop.is_set():
                chunk = upstream.read(8192)
                if not chunk:
                    if not self.ready.is_set() and (not pending or not self._adopt(pending)):
                        self.error = self.error or "upstream ended before any audio"
                    break
                audio = stripper.feed(chunk)
                self.stripped_blocks = stripper.blocks
                if not audio:
                    continue
                self.bytes_in += len(audio)
                if not self.ready.is_set():
                    pending += audio
                    if len(pending) < self.prebuffer:
                        continue
                    if not self._adopt(pending):
                        break
                    pending.clear()
                    continue
                with self._cond:
                    self.buffer += audio
                    # Trim to the ring ceiling, but never past the slowest live
                    # listener. The hard cap only exists so a wedged listener
                    # cannot grow the process without bound.
                    trim_to = self.base + max(0, len(self.buffer) - self.max_buffer)
                    if self._cursors:
                        trim_to = min(trim_to, *(c.offset for c in self._cursors))
                    hard = self.max_buffer * 8
                    if len(self.buffer) > hard:
                        trim_to = max(trim_to, self.base + len(self.buffer) - hard)
                    overflow = trim_to - self.base
                    if overflow > 0:
                        del self.buffer[:overflow]
                        self.base += overflow
                    self._cond.notify_all()
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {_clean(str(exc), 120)}"
        finally:
            upstream.close()
            with self._cond:
                self.ended = True
                self.ready.set()
                self._cond.notify_all()

    def _adopt(self, pending: bytearray) -> bool:
        self.format = describe_stream(bytes(pending))
        if not self.format.get("ok"):
            self.error = "upstream is not MPEG audio: " + "; ".join(
                self.format.get("errors") or ["unknown"]
            )
            return False
        start = int(self.format.get("offset") or 0)
        audio = bytes(pending[start:])
        self.first_audio_sha256 = __import__("hashlib").sha256(audio[:16384]).hexdigest()
        with self._cond:
            self.buffer = bytearray(audio)
            self.base = 0
            self.ready.set()
            self._cond.notify_all()
        return True

    def attach(self) -> Cursor:
        with self._cond:
            offset = frame_boundary(bytes(self.buffer)) or 0
            cursor = Cursor(self, self.base + offset)
            self._cursors.add(cursor)
            return cursor

    def peek(self, offset: int, size: int) -> bytes:
        """Bytes at *offset* without moving any cursor or waiting."""
        with self._cond:
            start = max(offset - self.base, 0)
            return bytes(self.buffer[start : start + size])

    def _release(self, cursor: Cursor) -> None:
        with self._cond:
            self._cursors.discard(cursor)

    def _read_cursor(self, cursor: Cursor, limit: int, timeout: float) -> Optional[bytes]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                if cursor.offset < self.base:
                    cursor.overruns += self.base - cursor.offset
                    cursor.offset = self.base
                available = self.base + len(self.buffer) - cursor.offset
                if available > 0:
                    take = min(available, limit)
                    start = cursor.offset - self.base
                    data = bytes(self.buffer[start : start + take])
                    cursor.offset += take
                    return data
                if self.ended or self._stop.is_set():
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    cursor.starved_seconds += timeout
                    return b""
                self._cond.wait(min(remaining, 1.0))

    def summary(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "url": redact_url(self.url),
            "ready": self.usable,
            "error": self.error,
            "format": self.format,
            "first_audio_sha256_16k": self.first_audio_sha256,
            "bytes_in": self.bytes_in,
            "icy_blocks_stripped": self.stripped_blocks,
            "buffered": len(self.buffer),
            "prebuffer": self.prebuffer,
            "max_buffer": self.max_buffer,
            "upstream": {key: value for key, value in self.meta.items() if key != "headers"},
            "upstream_headers": _safe_headers(self.meta.get("headers") or []),
        }


# ---------------------------------------------------------------- accounting
class ByteTotals:
    """The one authority for bytes accepted by this listener's socket.

    A combined header+body write allocates its accepted prefix to headers
    first, then to audio; every later body write is entirely audio. Each
    accepted byte is counted exactly once. "Accepted" means the local socket API
    took it - not that TCP acknowledged it, and not that the radio decoded or
    played anything.
    """

    def __init__(self) -> None:
        self.headers_accepted = 0
        self.audio_accepted = 0

    def record(self, accepted: int, *, header_bytes: int) -> None:
        remaining = max(header_bytes - self.headers_accepted, 0)
        head = min(accepted, remaining)
        self.headers_accepted += head
        self.audio_accepted += accepted - head

    @property
    def total(self) -> int:
        return self.headers_accepted + self.audio_accepted


class SocketFailure(Exception):
    """A terminal socket error: the response body cannot be completed."""

    def __init__(self, reason: str, written: int, error: Optional[BaseException] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.written = written
        self.error = error

    def detail(self) -> Dict[str, Any]:
        if self.error is None:
            return {"reason": self.reason}
        return {
            "reason": self.reason,
            "exception": type(self.error).__name__,
            "errno": getattr(self.error, "errno", None),
            "message": _clean(str(self.error), 120),
        }


def _send_all(conn: socket.socket, data: bytes) -> int:
    """Send *data* or raise :class:`SocketFailure` with the accepted count."""
    sent = 0
    view = memoryview(data)
    while view:
        try:
            count = conn.send(view)
        except ConnectionResetError as exc:
            raise SocketFailure("connection-reset", sent, exc) from None
        except BrokenPipeError as exc:
            raise SocketFailure("broken-pipe", sent, exc) from None
        except socket.timeout as exc:
            raise SocketFailure("write-timeout", sent, exc) from None
        except OSError as exc:
            raise SocketFailure("socket-error", sent, exc) from None
        if count <= 0:
            raise SocketFailure("zero-write", sent)
        sent += count
        view = view[count:]
    return sent


class Pacer:
    """Monotonic post-burst schedule, measured in audio bytes.

    The initial burst is already delivered, so charging it here would delay the
    next write by a full burst-duration and drain a radio's buffer. Only
    post-burst bytes count. A schedule more than ``MAX_LAG`` behind is rebased
    rather than caught up at LAN speed.
    """

    MAX_LAG = 1.0

    def __init__(
        self,
        rate_bps: int,
        *,
        slice_seconds: float = 0.2,
        now: Optional[Callable[[], float]] = None,
    ) -> None:
        self.rate_bps = max(1, rate_bps)
        self.slice_seconds = slice_seconds
        self.slice_bytes = max(1, int(self.rate_bps * slice_seconds))
        self._now = now or time.monotonic
        self._start: Optional[float] = None
        self._delivered = 0
        self.rebases = 0

    def begin(self) -> None:
        self._start = self._now()
        self._delivered = 0

    def deadline(self, size: int) -> float:
        start = self._start if self._start is not None else self._now()
        return start + (self._delivered + size) / self.rate_bps

    def charge(self, size: int) -> None:
        self._delivered += size

    def rebase(self, now: float) -> None:
        """Re-anchor so the next slice is one interval from *now*."""
        self._start = now - self._delivered / self.rate_bps

    def wait(self, size: int, stopping: threading.Event) -> None:
        target = self.deadline(size)
        while not stopping.is_set():
            now = self._now()
            if now >= target:
                break
            stopping.wait(min(target - now, 0.25))
        now = self._now()
        if now - target > self.MAX_LAG:
            self._start = now - self._delivered / self.rate_bps
            self.rebases += 1


# ------------------------------------------------------------------- headers
def http_date() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")


def probe_version() -> str:
    """The project version, or the frozen dev3 marker for a bare download."""
    try:
        text = (pathlib.Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()
        for line in text.splitlines():
            if line.startswith("version = "):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return FROZEN_VERSION


def probe_version_source() -> str:
    manifest = pathlib.Path(__file__).resolve().parent.parent / "pyproject.toml"
    try:
        for line in manifest.read_text().splitlines():
            if line.startswith("version = "):
                return "pyproject"
    except OSError:
        return "frozen-dev3"
    return "frozen-dev3"


def probe_revision() -> str:
    """Short git revision, read without running git (the Pi may not have it)."""
    root = pathlib.Path(__file__).resolve().parent.parent
    git = root / ".git"
    try:
        if git.is_file():
            pointer = git.read_text().strip()
            if not pointer.startswith("gitdir:"):
                return "unknown"
            git = (root / pointer.split(":", 1)[1].strip()).resolve()
        head = (git / "HEAD").read_text().strip()
        if not head.startswith("ref:"):
            return head[:7]
        ref = head.split(":", 1)[1].strip()
        loose = git / ref
        if loose.is_file():
            return loose.read_text().strip()[:7]
        for line in (git / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line.split()[0][:7]
    except OSError:
        return "unknown"
    return "unknown"


def build_profile_d_headers(*, label: str, bitrate_kbps: int) -> bytes:
    """The frozen profile-D block, byte-shaped like the dev3 converter.

    Only ``date``, ``icy-name`` and ``icy-br`` vary; every other field is the
    constant captured from the running service. ``icy-*`` fields carry no space
    after the colon, as a stock Icecast serialises them.
    """
    out = bytearray(b"HTTP/1.0 200 OK\r\n")
    out += f"date: {http_date()}\r\n".encode()
    out += f"Server: HLS-Radio-Converter/{probe_version()}\r\n".encode()
    out += b"Content-Type: audio/mpeg\r\n"
    out += b"Cache-Control: no-cache, no-store\r\n"
    out += b"Expires: Mon, 26 Jul 1997 05:00:00 GMT\r\n"
    out += b"Pragma: no-cache\r\n"
    out += f"icy-name:{label}\r\n".encode("latin-1", "replace")
    out += b"icy-description:HLS Radio Converter\r\n"
    out += b"icy-url:https://github.com/clifarr/HLS-Radio-Converter\r\n"
    out += b"icy-genre:Various\r\n"
    out += b"icy-pub:0\r\n"
    out += f"icy-br:{bitrate_kbps}\r\n".encode()
    out += b"Connection: close\r\n\r\n"
    return bytes(out)


def build_s6_headers(*, label: str, bitrate_kbps: int) -> bytes:
    """Round one's exact S6 builder, kept as the behavioural baseline."""
    out = bytearray(b"HTTP/1.0 200 OK\r\n")
    out += f"date: {http_date()}\r\n".encode()
    out += f"Server: HLS-Radio-Converter/{probe_version()}\r\n".encode()
    out += b"Content-Type: audio/mpeg\r\n"
    out += b"Cache-Control: no-cache, no-store\r\n"
    out += b"Expires: Mon, 26 Jul 1997 05:00:00 GMT\r\n"
    out += b"Pragma: no-cache\r\n"
    out += f"icy-name:{label}\r\n".encode("latin-1", "replace")
    out += b"icy-description:HLS Radio Converter\r\n"
    out += b"icy-url:https://github.com/clifarr/HLS-Radio-Converter\r\n"
    out += b"icy-genre:Various\r\n"
    out += b"icy-pub:0\r\n"
    out += f"icy-br:{bitrate_kbps}\r\n".encode()
    out += b"Connection: close\r\n\r\n"
    return bytes(out)


_UPSTREAM_DROP = {
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-connection",
    "te",
    "trailer",
    "upgrade",
    "set-cookie",
    "www-authenticate",
    "location",
    "content-encoding",
    "vary",
    "icy-metaint",
}


def build_upstream_headers(meta: Dict[str, Any], *, content_type: str = "audio/mpeg") -> bytes:
    """A block shaped like the live upstream's own response (R1's control)."""
    version = str(meta.get("http_version") or "1.0")
    out = bytearray(f"HTTP/{version} 200 OK\r\n".encode())
    seen_date = False
    for name, value in meta.get("headers") or []:
        lower = name.lower()
        if lower in _UPSTREAM_DROP:
            continue
        if lower == "date":
            out += f"date: {http_date()}\r\n".encode()
            seen_date = True
            continue
        if lower == "content-type":
            out += f"Content-Type: {content_type}\r\n".encode()
            continue
        out += f"{name}: {value}\r\n".encode("latin-1", "replace")
    if not seen_date:
        out += f"date: {http_date()}\r\n".encode()
    out += b"Connection: close\r\n\r\n"
    return bytes(out)


def header_field_names(block: bytes) -> List[str]:
    return [line.split(b":", 1)[0].decode("latin-1") for line in block.split(b"\r\n")[1:] if line]


# --------------------------------------------------------------------- cases
class Case:
    """One fixed endpoint: exact target, source, response and delivery shape.

    ``burst`` is audio-only bytes sent immediately after (or with) the headers.
    ``split`` writes the headers first and then the burst in ``write_cap``-byte
    pieces; ``gap_ms`` sleeps between those pieces. ``response_delay`` delays
    the whole response; ``body_delay`` delays only the audio. ``pacing`` is
    ``paced`` (200 ms), ``paced250`` (production steady state) or ``trace``
    (replay ``trace`` writes, then pace at ``trace_slice``).
    """

    def __init__(
        self,
        case_id: str,
        target: str,
        *,
        group: str,
        source: str = "bbc",
        profile: str = "d",
        burst: int = 16384,
        split: bool = False,
        write_cap: Optional[int] = None,
        gap_ms: float = 0.0,
        first_gap_ms: float = 0.0,
        response_delay: float = 0.0,
        body_delay: float = 0.0,
        pacing: str = "paced",
        slice_seconds: float = 0.2,
        tcp_nodelay: bool = True,
        optional: bool = False,
        intent: str = "",
        trace: Optional[List[Tuple[float, int]]] = None,
        port: Optional[int] = None,
        backend: str = "raw",
        note: str = "",
    ) -> None:
        self.case_id = case_id
        self.target = target
        self.group = group
        self.source = source
        self.profile = profile
        self.burst = burst
        self.split = split
        self.write_cap = write_cap
        #: Delay between burst pieces, and the delay before the *first* body
        #: write. W9 needs no first gap; W2-W5 need only a first gap.
        self.gap_ms = gap_ms
        self.first_gap_ms = first_gap_ms
        self.response_delay = response_delay
        self.body_delay = body_delay
        self.pacing = pacing
        self.slice_seconds = slice_seconds
        self.tcp_nodelay = tcp_nodelay
        self.optional = optional
        self.intent = intent
        self.trace = trace
        #: None means the raw server's port; an int means another backend's.
        self.port = port
        self.backend = backend
        self.note = note

    @property
    def path(self) -> str:
        return urllib.parse.urlsplit(self.target).path

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.case_id,
            "group": self.group,
            "target": self.target,
            "target_bytes": len(self.target.encode("latin-1", "replace")),
            "source": self.source,
            "profile": self.profile,
            "burst": self.burst,
            "split": self.split,
            "write_cap": self.write_cap,
            "gap_ms": self.gap_ms,
            "first_gap_ms": self.first_gap_ms,
            "response_delay_s": self.response_delay,
            "body_delay_s": self.body_delay,
            "pacing": self.pacing,
            "slice_seconds": self.slice_seconds,
            "tcp_nodelay": self.tcp_nodelay,
            "optional": self.optional,
            "intent": self.intent,
            "trace": [
                {"at_s": round(at, 4), "at_ms": round(at * 1000, 2), "bytes": size}
                for at, size in (self.trace or [])
            ],
            "port": self.port,
            "backend": self.backend,
            "note": self.note,
        }


def validate_trace(trace: Dict[str, Any]) -> Dict[str, Any]:
    """Reject a trace that cannot be replayed honestly.

    A trace is receive-chunk data unless it says otherwise: ``socket.recv``
    boundaries are not server application writes, so the replay is an
    approximation and every bundle records that.
    """
    if not isinstance(trace, dict):
        raise TypeError("trace must be an object")
    header_ms = float(trace.get("request_to_headers_ms") or 0.0)
    if not (0.0 <= header_ms <= 60_000.0):
        raise ValueError("request_to_headers_ms is out of range")
    writes = trace.get("writes")
    if not isinstance(writes, list) or not writes:
        raise ValueError("trace has no writes")
    last = -1.0
    total = 0
    cleaned: List[Dict[str, Any]] = []
    for item in writes:
        if not isinstance(item, dict):
            raise TypeError("trace write is not an object")
        at = float(item["at_ms"])
        size = int(item["bytes"])
        if not (math.isfinite(at) and size > 0 and at >= 0):
            raise ValueError("trace write is not finite/positive")
        if at < last:
            raise ValueError("trace writes are not ordered")
        last = at
        total += size
        cleaned.append({"at_ms": at, "bytes": size})
    if total > 256 * 1024:
        raise ValueError("trace burst is larger than 256 KiB")
    out = dict(trace)
    out["writes"] = cleaned
    out.setdefault("provenance", "socket-recv-chunks")
    out.setdefault("emulated_for_reporter", True)
    out["total_burst_bytes"] = total
    return out


def trace_writes(trace: Dict[str, Any]) -> List[Tuple[float, int]]:
    """The trace's writes as (seconds from the first header byte, bytes)."""
    base = float(trace.get("request_to_headers_ms") or 0.0)
    return [
        (max(0.0, (float(item["at_ms"]) - base) / 1000.0), int(item["bytes"]))
        for item in trace.get("writes") or []
    ]


def padded_targets(original: str) -> Tuple[str, str]:
    """U5/U6: equal raw byte length, plain versus percent-escaped."""
    prefix = "/stream?name="
    width = max(0, len(original) - len(prefix))
    plain = prefix + "a" * width
    escaped = prefix + ("%61" * (width // 3)) + "a" * (width % 3)
    assert len(plain.encode()) == len(original.encode()) == len(escaped.encode())
    return plain, escaped


def stream_target_from_url(url: str, controls: str) -> Optional[str]:
    """The raw ``/stream?url=...`` target for *url*, escapes preserved.

    Built by hand rather than with ``urlencode`` so the inner URL's escaping is
    exactly what the caller supplied; re-encoding would silently change the
    bytes under test.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    inner = url
    return "/stream?url=" + urllib.parse.quote(inner, safe="") + "&" + controls


def minimally_encode_stream_target(target: str) -> Optional[str]:
    """Reduce a ``/stream?url=`` target's escaping, keeping the outer query valid.

    Only the inner URL's ``&`` and ``#`` must stay escaped, or they would split
    or terminate the outer query; ``?``, ``:``, ``/`` and ``=`` are safe.
    """
    if not target.startswith("/stream?url="):
        return None
    raw = target[len("/stream?url=") :]
    inner, sep, rest = raw.partition("&")
    decoded = urllib.parse.unquote(inner)
    minimal = urllib.parse.quote(decoded, safe=":/?=%")
    return "/stream?url=" + minimal + (sep + rest if sep else "")


def v1_target(url: str, controls: str) -> str:
    """The converter's original ``/<percent-encoded-url>`` compatibility shape."""
    return "/" + urllib.parse.quote(url, safe="") + "?" + controls


def build_cases(
    *,
    converter_url: str = DEFAULT_CONVERTER_URL,
    upstream_url: str = DEFAULT_UPSTREAM,
    trace: Optional[Dict[str, Any]] = None,
    asgi_port: int = 0,
    test_target: Optional[str] = None,
) -> List[Case]:
    trace = trace or DEFAULT_PRODUCTION_TRACE
    writes = trace_writes(trace)
    burst_total = sum(size for _, size in writes)
    # U7/H2 and the length-matched controls follow --test-target when given.
    # Without it they stay the exact issue URL, even if --converter-url points
    # the *audio source* somewhere else; that difference is recorded.
    target = test_target or ORIGINAL_TARGET
    u5, u6 = padded_targets(target)
    minimal = minimally_encode_stream_target(target)
    inner_url = None
    if target.startswith("/stream?url="):
        inner_url = urllib.parse.unquote(target[len("/stream?url=") :].split("&", 1)[0])
    if inner_url is None:
        parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(converter_url).query)
        inner_url = (parsed.get("url") or [None])[0]
    # The converter's real source URL, as the service itself would receive it.
    source_url = urllib.parse.parse_qs(urllib.parse.urlsplit(converter_url).query).get(
        "url", ["http://lsn.lv/bbcradio.m3u8?station=bbc_radio_newcastle&bitrate=320000"]
    )[0]
    controls = "codec=mp3&br=128k&name=BBC%20Radio%20Newcastle"
    cases: List[Case] = [
        # -- R: baseline ------------------------------------------------------
        Case(
            "R0",
            "/bbc-converter.mp3",
            group="R",
            burst=16384,
            intent="Round one's working S6: converter audio, profile D, combined 16 KiB write.",
        ),
        Case(
            "R1",
            "/soma-control.mp3",
            group="R",
            source="soma",
            profile="upstream",
            burst=16384,
            intent="Independent known-good control: SomaFM audio and headers.",
        ),
        # -- U: request target ------------------------------------------------
        Case("U1", "/stream", group="U", intent="Original path only, no query."),
        Case("U2", "/stream?station=bbc", group="U", intent="Short plain query."),
        Case(
            "U3",
            "/stream?station=b%62c",
            group="U",
            intent="Short query with an unreserved escape (%62 = b).",
        ),
        Case(
            "U4",
            "/stream?station=bbc%2Fone",
            group="U",
            intent="Short query with an encoded reserved slash.",
        ),
        Case(
            "U4a",
            "/stream?station=bbc/one",
            group="U",
            intent="U4's decoded-equivalent plain slash, as a paired control.",
        ),
        Case(
            "U5",
            u5,
            group="U",
            intent="Plain ASCII query padded to the exact original target length.",
        ),
        Case("U6", u6, group="U", intent="Percent-escaped query at the same wire length as U5."),
        Case(
            "U7",
            target,
            group="U",
            optional=False,
            intent="The exact original failing target; only host and port differ.",
        ),
        Case(
            "U8",
            minimal or target,
            group="U",
            intent="The same target with the inner URL only minimally encoded.",
        ),
        Case(
            "U9",
            "/b%2Fc.mp3",
            group="U",
            intent="Percent-escaped reserved slash in the path, not the query.",
        ),
        Case("U9a", "/b/c.mp3", group="U", intent="U9's decoded-equivalent plain path."),
        Case(
            "U9b",
            "/b%62c.mp3",
            group="U",
            optional=True,
            intent="Unreserved escape in the path (decodes to /bbc.mp3).",
        ),
        Case(
            "U10",
            v1_target(source_url, controls),
            group="U",
            intent="The converter's original /<percent-encoded-url> compatibility shape.",
        ),
        Case(
            "U11",
            "/bbc-converter.m3u8",
            group="U",
            intent="MP3 body behind an HLS-looking suffix; no playlist is served.",
        ),
        # -- B: initial burst -------------------------------------------------
        Case(
            "B0",
            "/bbc-burst0.mp3",
            group="B",
            burst=0,
            intent="No ahead-of-realtime burst; first 200 ms slice at its deadline.",
        ),
        Case(
            "B1",
            "/bbc-burst512.mp3",
            group="B",
            burst=512,
            intent="Very small first read, about one MP3 frame.",
        ),
        Case(
            "B2",
            "/bbc-burst2048.mp3",
            group="B",
            burst=2048,
            intent="Approx. 128 ms of audio with the headers.",
        ),
        Case(
            "B3",
            "/bbc-burst4000.mp3",
            group="B",
            burst=4000,
            intent="The converter's maximum nominal single slice at 128 kbit/s.",
        ),
        Case(
            "B4",
            "/bbc-burst8192.mp3",
            group="B",
            burst=8192,
            intent="One nominal converter queue piece.",
        ),
        Case(
            "B5",
            "/bbc-burst24000.mp3",
            group="B",
            burst=24000,
            intent="The converter's nominal 1.5 s burst, in one write.",
        ),
        Case(
            "B6",
            "/bbc-burst32768.mp3",
            group="B",
            burst=32768,
            intent="Larger burst: does more initial credit help or hurt?",
        ),
        Case(
            "B7",
            "/bbc-burst65536.mp3",
            group="B",
            burst=65536,
            optional=True,
            intent="Large threshold/overrun control.",
        ),
        Case(
            "B8",
            "/bbc-split4000.mp3",
            group="B",
            burst=16384,
            split=True,
            write_cap=4000,
            gap_ms=0.0,
            intent="Same 16 KiB as R0, headers first, then ~4000-byte writes.",
        ),
        Case(
            "B9",
            "/bbc-prod-group.mp3",
            group="B",
            burst=burst_total,
            split=True,
            write_cap=4000,
            gap_ms=0.0,
            trace=writes,
            intent="Converter-style initial grouping from the measured trace, then 200 ms pacing.",
        ),
        Case(
            "B10",
            "/bbc-prod-delivery.mp3",
            group="B",
            burst=burst_total,
            split=True,
            write_cap=4000,
            gap_ms=0.0,
            trace=writes,
            pacing="paced250",
            intent="Full production emulation: trace initial writes, then 250 ms slices.",
        ),
        Case(
            "B11",
            "/bbc-slice250.mp3",
            group="B",
            burst=16384,
            pacing="paced250",
            optional=True,
            slice_seconds=0.25,
            intent="R0's burst with the production 250 ms steady-state cadence.",
        ),
        # -- W: ordering and timing ------------------------------------------
        Case(
            "W1",
            "/bbc-hdr-split.mp3",
            group="W",
            burst=16384,
            split=True,
            write_cap=16384,
            gap_ms=0.0,
            intent="Headers separate, then 16 KiB in one write, no deliberate delay.",
        ),
        Case(
            "W2",
            "/bbc-gap10.mp3",
            group="W",
            burst=16384,
            split=True,
            write_cap=16384,
            first_gap_ms=10.0,
            intent="Headers, then 16 KiB after 10 ms.",
        ),
        Case(
            "W3",
            "/bbc-gap25.mp3",
            group="W",
            burst=16384,
            split=True,
            write_cap=16384,
            first_gap_ms=25.0,
            intent="Headers, then 16 KiB after 25 ms, just beyond the old RST median.",
        ),
        Case(
            "W4",
            "/bbc-gap100.mp3",
            group="W",
            burst=16384,
            split=True,
            write_cap=16384,
            first_gap_ms=100.0,
            intent="Headers, then 16 KiB after 100 ms.",
        ),
        Case(
            "W5",
            "/bbc-gap250.mp3",
            group="W",
            burst=16384,
            split=True,
            write_cap=16384,
            first_gap_ms=250.0,
            intent="Headers, then 16 KiB after 250 ms (round one's S9 with BBC audio).",
        ),
        Case(
            "W6",
            "/bbc-resp250.mp3",
            group="W",
            burst=16384,
            response_delay=0.25,
            optional=True,
            intent="The whole response 250 ms later (round one's S8 with BBC audio).",
        ),
        Case(
            "W8",
            "/bbc-nodelay.mp3",
            group="W",
            burst=16384,
            split=True,
            write_cap=16384,
            gap_ms=0.0,
            tcp_nodelay=False,
            intent="W1 with TCP_NODELAY off.",
        ),
        Case(
            "W9",
            "/bbc-gap-pieces.mp3",
            group="W",
            burst=16384,
            split=True,
            write_cap=4000,
            gap_ms=10.0,
            first_gap_ms=0.0,
            intent="4000-byte first write immediately, then 10 ms steps.",
        ),
        Case(
            "W10",
            "/bbc-prod-start.mp3",
            group="W",
            burst=burst_total,
            split=True,
            write_cap=4000,
            gap_ms=0.0,
            trace=writes,
            response_delay=float(trace.get("request_to_headers_ms") or 0.0) / 1000.0,
            intent="Measured header-to-first-audio timing, then R0 cadence.",
        ),
    ]
    if asgi_port:
        cases += [
            Case(
                "H1",
                "/bbc-converter.mp3",
                group="H",
                burst=16384,
                port=asgi_port,
                backend="asgi",
                intent="The real dev3 h11 adapter: 16 KiB first body, then 200 ms cadence.",
            ),
            Case(
                "H2",
                target,
                group="H",
                burst=16384,
                port=asgi_port,
                backend="asgi",
                intent="H1 with the exact original target, dispatched on raw_path.",
            ),
            Case(
                "H3",
                "/bbc-prod-group.mp3",
                group="H",
                burst=burst_total,
                trace=writes,
                port=asgi_port,
                backend="asgi",
                intent="The dev3 adapter with production-style small body messages.",
            ),
            Case(
                "H4",
                "/bbc-converter.mp3",
                group="H",
                burst=16384,
                port=asgi_port + 1,
                backend="asgi_stock",
                optional=True,
                intent="Stock Uvicorn h11 (optional): records actual framing, a multi-variable control.",
            ),
        ]
    return cases


# ------------------------------------------------------------------- session
OUTCOMES = (
    "audible",
    "buffers or intermittent",
    "no audio",
    "station error",
    "not reached",
    "skipped",
    "infrastructure failure",
    "unknown",
)


class Session:
    """One diagnostic run: JSONL attempts, console log, results store."""

    def __init__(self, root: pathlib.Path, *, echo: bool = True) -> None:
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.directory = root / stamp
        self.directory.mkdir(parents=True, exist_ok=True)
        self.jsonl = self.directory / "attempts.jsonl"
        self.console_path = self.directory / "console.log"
        self.results_json = self.directory / "results.json"
        self.results_txt = self.directory / "results.txt"
        self._lock = threading.Lock()
        self._echo = echo
        self._console = self.console_path.open("a", encoding="utf-8")
        self.started = time.monotonic()
        self.counts: Dict[str, int] = collections.Counter()
        self.other_counts: Dict[str, Dict[str, int]] = {
            "preflight": collections.Counter(),
            "infrastructure": collections.Counter(),
            "status": collections.Counter(),
        }
        self._results: Dict[str, Dict[str, Any]] = {}
        self._notes: Dict[str, str] = {}
        #: Set by shutdown so ASGI loops stop sending without guessing.
        self.stopping = threading.Event()
        #: Chronological User-Agent observations, ordered by session time. The
        #: per-case sequence is derived from these, never duplicated into every
        #: terminal record.
        self.ua_observations: List[Dict[str, Any]] = []
        self._write_results()

    def log(self, message: str) -> None:
        line = f"{datetime.datetime.now(datetime.timezone.utc).strftime('%H:%M:%S')} {message}"
        with self._lock:
            self._console.write(line + "\n")
            self._console.flush()
            if self._echo:
                print(line, flush=True)

    def record(
        self,
        payload: Dict[str, Any],
        *,
        count: Optional[str] = None,
        key: Optional[str] = None,
    ) -> None:
        payload = dict(payload)
        payload.setdefault("utc", datetime.datetime.now(datetime.timezone.utc).isoformat())
        payload["t"] = round(time.monotonic() - self.started, 3)
        with self._lock:
            with self.jsonl.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, sort_keys=True) + "\n")
            name = str(key or payload.get("case") or payload.get("event") or "?")
            if count == "attempt":
                self.counts[name] += 1
            elif count in self.other_counts:
                self.other_counts[count][name] += 1

    def observe_ua(
        self,
        connection: str,
        backend: str,
        user_agent: str,
        target: str,
        case_id: Optional[str] = None,
    ) -> None:
        with self._lock:
            if len(self.ua_observations) < 500:
                self.ua_observations.append(
                    {
                        "connection": connection,
                        "backend": backend,
                        "case": case_id,
                        "user_agent": user_agent,
                        "target": _safe_target(target),
                        "at": round(time.monotonic() - self.started, 3),
                        "utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    }
                )

    # -- reporter outcomes -------------------------------------------------
    def set_result(
        self,
        case_id: str,
        outcome: str,
        *,
        duration_s: Optional[float] = None,
        comment: str = "",
    ) -> None:
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {outcome!r}")
        with self._lock:
            self._results[case_id] = {
                "outcome": outcome,
                "duration_s": duration_s,
                "comment": _clean(comment, 500),
                "recorded_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
        self._write_results()

    def set_note(self, name: str, text: str) -> None:
        with self._lock:
            self._notes[name] = _clean(text, 500)
        self._write_results()

    def results(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "updated_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "outcomes": dict(sorted(self._results.items())),
                "notes": dict(sorted(self._notes.items())),
            }

    def _write_results(self) -> None:
        data = self.results()
        self.results_json.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
        lines = [
            "relay-probe round 2 - reporter results",
            "",
            "Outcomes are recorded from the /results page or this file's companion",
            "results.json. An unfilled case is unknown, not failed.",
            "",
        ]
        for case_id, entry in data["outcomes"].items():
            duration = entry.get("duration_s")
            suffix = f", {duration}s" if duration else ""
            comment = entry.get("comment")
            lines.append(
                f"{case_id:<5} {entry['outcome']}{suffix}" + (f"  # {comment}" if comment else "")
            )
        if data["notes"]:
            lines += ["", "Notes:"]
            for name, text in data["notes"].items():
                lines.append(f"  {name}: {text}")
        self.results_txt.write_text("\n".join(lines) + "\n")

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._console.close()


# -------------------------------------------------------------------- server
MILESTONES = (512, 2048, 4000, 8192, 16384, 24000)


class CaseStatus:
    """Whether a case can be served, and why not when it cannot."""

    def __init__(self, *, available: bool, reason: str = "", backend: str = "raw") -> None:
        self.available = available
        self.reason = reason
        self.backend = backend

    def as_dict(self) -> Dict[str, Any]:
        return {"available": self.available, "reason": self.reason, "backend": self.backend}


def case_status(case: Case, sources: Dict[str, Source], backends: Dict[str, Any]) -> CaseStatus:
    source = sources.get(case.source)
    if source is None:
        return CaseStatus(available=False, reason=f"source {case.source!r} not configured")
    if not source.usable:
        return CaseStatus(
            available=False, reason=f"source {case.source!r}: {source.error or 'not ready'}"
        )
    if case.profile == "upstream" and not source.meta.get("headers"):
        return CaseStatus(available=False, reason="no captured upstream header reference")
    if case.backend != "raw":
        backend = backends.get(case.backend)
        if backend is None:
            return CaseStatus(
                available=False,
                reason="ASGI backend unavailable (radioconv/uvicorn not importable here)",
                backend=case.backend,
            )
        if not backend.ready:
            return CaseStatus(
                available=False,
                reason=backend.reason or "ASGI backend failed to start",
                backend="asgi",
            )
    return CaseStatus(available=True)


class Round2Server:
    """The HTTP server: exact targets, one delivery shape per case."""

    MAX_HEADER = 8192
    MAX_BODY = 65536
    MAX_CONNECTIONS = 24

    def __init__(
        self,
        *,
        cases: List[Case],
        sources: Dict[str, Source],
        session: Session,
        label: str,
        bitrate_kbps: int,
        allow_radio: Optional[str] = None,
        backends: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.cases = cases
        raw_cases = [case for case in cases if case.port is None]
        self.by_target = {case.target: case for case in raw_cases}
        self.by_path: Dict[str, List[Case]] = collections.defaultdict(list)
        for case in raw_cases:
            self.by_path[case.path].append(case)
        self.sources = sources
        self.session = session
        self.label = label
        self.bitrate_kbps = bitrate_kbps
        self.allow_radio = allow_radio
        self.backends = backends or {}
        self.public_host = "127.0.0.1"
        self.port = 8124
        self._stopping = threading.Event()
        self._active = 0
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(self.MAX_CONNECTIONS)
        self._handlers: Dict[int, Tuple[socket.socket, str]] = {}
        self._handlers_done = threading.Event()
        self._handlers_done.set()
        self._dispatch_only = False

    # -- lifecycle ---------------------------------------------------------
    def stop(self) -> None:
        self._stopping.set()
        with self._lock:
            live = list(self._handlers.values())
        for conn, _ in live:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)

    def wait_idle(self, timeout: float = 5.0) -> List[str]:
        self._handlers_done.wait(timeout)
        with self._lock:
            return [connection_id for _, connection_id in self._handlers.values()]

    def headers_for(self, case: Case) -> bytes:
        source = self.sources[case.source]
        if case.profile == "upstream":
            return build_upstream_headers(source.meta, content_type="audio/mpeg")
        if case.case_id == "R0":
            return build_s6_headers(label=self.label, bitrate_kbps=self.bitrate_kbps)
        return build_profile_d_headers(label=self.label, bitrate_kbps=self.bitrate_kbps)

    # -- request handling --------------------------------------------------
    def handle(self, conn: socket.socket, addr: Tuple[str, int]) -> None:
        connection_id = f"{addr[0]}:{addr[1]}#{int(time.monotonic() * 1000) % 100000}"
        slot = self._slots.acquire(blocking=False)
        if not slot:
            with contextlib.suppress(OSError):
                conn.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n"
                    b"Retry-After: 5\r\nConnection: close\r\n\r\n"
                )
            self.session.record(
                {"event": "busy", "connection": connection_id, "peer": addr[0]},
                count="infrastructure",
                key="busy",
            )
            with contextlib.suppress(OSError):
                conn.close()
            return
        with self._lock:
            self._active += 1
            active = self._active
            self._handlers[id(conn)] = (conn, connection_id)
            self._handlers_done.clear()
        started = time.monotonic()
        record: Dict[str, Any] = {
            "connection": connection_id,
            "peer": addr[0],
            "active": active,
            "request_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        try:
            request = self._read_request(conn)
            if request is None:
                record.update(event="bad-request")
                self.session.record(record, count="infrastructure", key="bad-request")
                return
            method, raw_target, version, headers, body = request
            path = raw_target.split("?", 1)[0]
            record.update(
                method=method,
                raw_target=_safe_target(raw_target),
                raw_target_sha256=__import__("hashlib")
                .sha256(raw_target.encode("latin-1", "replace"))
                .hexdigest()[:16],
                http_version=version,
                user_agent=_clean(headers.get("user-agent", ""), 48),
                request_headers={
                    key: _clean(headers[key], 80)
                    for key in (
                        "accept",
                        "host",
                        "connection",
                        "range",
                        "icy-metadata",
                        "pragma",
                        "x-wap-profile",
                    )
                    if key in headers
                },
            )
            if method == "POST" and path == "/results":
                self._handle_results_post(conn, record, body)
                return
            if path in ("/", "/status"):
                conn.sendall(self._status_page(version))
                record.update(event="status-page")
                self.session.record(record, count="status", key="status")
                return
            if path == "/results":
                conn.sendall(self._results_page(version))
                record.update(event="results-page")
                self.session.record(record, count="status", key="results")
                return
            if path == "/urls.txt":
                body_bytes = self._urls_text().encode()
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
                    + f"Content-Length: {len(body_bytes)}\r\n".encode()
                    + b"Connection: close\r\n\r\n"
                    + body_bytes
                )
                record.update(event="urls")
                self.session.record(record, count="status", key="urls")
                return
            case, classification = self._dispatch(raw_target, path)
            record.update(
                case=case.case_id if case else None,
                target_classification=classification,
            )
            if case is None:
                conn.sendall(
                    b"HTTP/1.1 404 Not Found\r\nContent-Type: text/plain\r\n"
                    b"Content-Length: 31\r\nConnection: close\r\n\r\n"
                    b"unknown target; see /urls.txt\n"
                )
                record.update(event="not-found")
                self.session.log(f"[{connection_id}] {_safe_target(raw_target)} -> 404")
                self.session.record(record, count="infrastructure", key="not-found")
                return
            if self.allow_radio and addr[0] != self.allow_radio:
                conn.sendall(
                    b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
                record.update(event="refused", reason="not the allowed radio")
                self.session.log(f"[{connection_id}] refused {addr[0]} (allowlist)")
                self.session.record(record, count="infrastructure", key="refused")
                return
            status = case_status(case, self.sources, self.backends)
            if method == "HEAD":
                if not status.available:
                    conn.sendall(self._unavailable_response(status))
                    record.update(event="head-unavailable", reason=status.reason)
                    self.session.record(record, count="preflight", key=case.case_id)
                    return
                block = self.headers_for(case)
                conn.sendall(block.replace(b"\r\n\r\n", b"\r\nContent-Length: 0\r\n\r\n", 1))
                record.update(event="head")
                self.session.log(f"[{connection_id}] HEAD {case.case_id} (preflight)")
                self.session.record(record, count="preflight", key=case.case_id)
                return
            if method != "GET":
                conn.sendall(
                    b"HTTP/1.1 405 Method Not Allowed\r\nAllow: GET, HEAD\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                record.update(event="method-not-allowed")
                self.session.record(record, count="infrastructure", key="method-not-allowed")
                return
            if not status.available:
                conn.sendall(self._unavailable_response(status))
                record.update(event="unavailable", infrastructure=True, reason=status.reason)
                self.session.log(f"[{case.case_id}] -> 503 ({status.reason})")
                self.session.record(record, count="infrastructure", key=case.case_id)
                return
            self._serve_case(conn, case, version, record, started)
        except Exception as exc:  # noqa: BLE001 - a probe must never crash
            record.update(event="error", error=f"{type(exc).__name__}: {_clean(str(exc), 120)}")
            self.session.log(f"[{connection_id}] error: {type(exc).__name__}: {exc}")
            with contextlib.suppress(Exception):
                self.session.record(record, count="infrastructure", key="error")
        finally:
            with self._lock:
                self._active -= 1
                self._handlers.pop(id(conn), None)
                if not self._handlers:
                    self._handlers_done.set()
            with contextlib.suppress(OSError):
                conn.close()
            if slot:
                self._slots.release()

    def _read_request(
        self, conn: socket.socket
    ) -> Optional[Tuple[str, str, str, Dict[str, str], bytes]]:
        conn.settimeout(10.0)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(2048)
            if not chunk:
                return None
            data += chunk
            if len(data) > self.MAX_HEADER:
                conn.sendall(
                    b"HTTP/1.1 431 Request Header Fields Too Large\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                return None
        head, _, rest = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1", "replace").split("\r\n")
        parts = lines[0].split()
        if len(parts) < 3:
            return None
        headers: Dict[str, str] = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        body = rest
        length = int(headers.get("content-length", "0") or 0)
        if length:
            if length > self.MAX_BODY:
                conn.sendall(
                    b"HTTP/1.1 413 Payload Too Large\r\nContent-Length: 0\r\n"
                    b"Connection: close\r\n\r\n"
                )
                return None
            while len(body) < length:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                body += chunk
        return parts[0].upper(), parts[1], parts[2], headers, body

    def _dispatch(self, raw_target: str, path: str) -> Tuple[Optional[Case], str]:
        exact = self.by_target.get(raw_target)
        if exact is not None:
            return exact, "exact"
        decoded = urllib.parse.unquote(raw_target)
        if decoded != raw_target and decoded in self.by_target:
            return self.by_target[decoded], "decoded-equivalent"
        same_path = self.by_path.get(path)
        if same_path:
            if len(same_path) == 1:
                return same_path[0], "path-only"
            return None, "ambiguous-path"
        return None, "unknown"

    # -- delivery ----------------------------------------------------------
    def _take_burst(self, cursor: Cursor, wanted: int) -> Tuple[bytes, bool]:
        burst = b""
        deadline = time.monotonic() + 5.0
        while len(burst) < wanted and time.monotonic() < deadline:
            chunk = cursor.read(wanted - len(burst), timeout=2.0)
            if chunk is None:
                break
            burst += chunk
        return burst, len(burst) >= wanted

    def _sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not self._stopping.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._stopping.wait(min(remaining, 0.05))

    def _serve_case(
        self,
        conn: socket.socket,
        case: Case,
        request_version: str,
        record: Dict[str, Any],
        started: float,
    ) -> None:
        source = self.sources[case.source]
        headers = self.headers_for(case)
        header_bytes = len(headers)
        cursor = source.attach()
        start_offset = cursor.offset
        # Snapshot the audio this connection is about to receive, before the
        # burst advances the cursor. One peek, never two racing ones.
        prefix_snapshot = source.peek(start_offset, 16384)
        burst, complete = self._take_burst(cursor, case.burst)
        if case.burst and not complete:
            reason = (
                "source ended before a full burst"
                if source.ended
                else "source produced less than the requested burst"
            )
            conn.sendall(self._unavailable_response(CaseStatus(available=False, reason=reason)))
            record.update(
                event="insufficient-audio",
                infrastructure=True,
                reason=reason,
                burst_bytes=len(burst),
                burst_wanted=case.burst,
            )
            cursor.close()
            self.session.log(f"[{case.case_id}] -> 503 ({reason})")
            self.session.record(record, count="infrastructure", key=case.case_id)
            return
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1 if case.tcp_nodelay else 0)
            actual_nodelay = int(conn.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
        except OSError:
            actual_nodelay = -1
        rate_bps = 16000
        measured = source.format.get("bitrate_kbps")
        if isinstance(measured, int) and measured > 0:
            rate_bps = measured * 1000 // 8
        slice_seconds = 0.25 if case.pacing == "paced250" else case.slice_seconds
        record.update(
            case=case.case_id,
            group=case.group,
            target=case.target,
            source=case.source,
            profile=case.profile,
            request_version=request_version,
            header_bytes=header_bytes,
            header_block=headers.decode("latin-1").replace("\r\n", " | "),
            burst_bytes=len(burst),
            burst_wanted=case.burst,
            response_delay_s=case.response_delay or None,
            body_delay_s=case.body_delay or None,
            pacing=case.pacing,
            slice_seconds=slice_seconds,
            rate_bps=rate_bps,
            tcp_nodelay=actual_nodelay,
            format=source.format,
            first_audio_sha256_16k=source.first_audio_sha256,
            buffer_offset=start_offset,
            burst_sha256=__import__("hashlib").sha256(burst).hexdigest(),
            #: Hash of the bytes this connection actually starts with, not the
            #: source's warm-up window: live audio differs between trials.
            initial_window_sha256=__import__("hashlib")
            .sha256(burst[:16384] if len(burst) >= 16384 else prefix_snapshot[:16384])
            .hexdigest(),
            initial_window_bytes=len(
                burst[:16384] if len(burst) >= 16384 else prefix_snapshot[:16384]
            ),
            initial_window_complete=(
                len(burst[:16384] if len(burst) >= 16384 else prefix_snapshot[:16384]) >= 16384
            ),
        )
        record.update(
            event="stream-start", time_to_headers_ms=round((time.monotonic() - started) * 1000, 2)
        )
        self.session.record(dict(record))
        self.session.observe_ua(
            str(record.get("connection")),
            "raw",
            str(record.get("user_agent")),
            case.target,
            case.case_id,
        )

        totals = ByteTotals()
        terminal: Dict[str, Any] = {}
        reason = "internal-error"
        milestones: Dict[str, float] = {}
        initial_writes: List[Dict[str, Any]] = []
        first_header_write: Optional[float] = None
        first_audio_write: Optional[float] = None

        def milestone() -> None:
            for value in MILESTONES:
                key = str(value)
                if totals.audio_accepted >= value and key not in milestones:
                    milestones[key] = round((time.monotonic() - started) * 1000, 2)

        def write_audio(payload: bytes) -> None:
            nonlocal first_audio_write
            at = time.monotonic()
            if first_audio_write is None:
                first_audio_write = (at - started) * 1000.0
            entry = {
                "at_ms": round((at - started) * 1000, 2),
                "requested": len(payload),
                "accepted": None,
                "audio_cumulative": totals.audio_accepted,
            }
            initial_writes.append(entry)
            try:
                accepted = _send_all(conn, payload)
            except SocketFailure as exc:
                entry["accepted"] = exc.written
                entry["failed"] = exc.reason
                totals.record(exc.written, header_bytes=header_bytes)
                milestone()
                raise
            entry["accepted"] = accepted
            totals.record(accepted, header_bytes=header_bytes)
            entry["audio_cumulative"] = totals.audio_accepted
            milestone()

        try:
            if case.response_delay:
                self._sleep(case.response_delay)
            if not case.split:
                at = time.monotonic()
                accepted = _send_all(conn, headers + burst)
                first_header_write = (at - started) * 1000.0
                if burst:
                    first_audio_write = first_header_write
                totals.record(accepted, header_bytes=header_bytes)
                initial_writes.append(
                    {
                        "at_ms": round(first_header_write, 2),
                        "requested": len(headers) + len(burst),
                        "accepted": accepted,
                        "combined": True,
                        "audio_cumulative": totals.audio_accepted,
                    }
                )
                milestone()
            else:
                at = time.monotonic()
                accepted = _send_all(conn, headers)
                first_header_write = (at - started) * 1000.0
                totals.record(accepted, header_bytes=header_bytes)
                initial_writes.append(
                    {
                        "at_ms": round(first_header_write, 2),
                        "requested": len(headers),
                        "accepted": accepted,
                        "headers_only": True,
                        "audio_cumulative": 0,
                    }
                )
                if case.body_delay:
                    self._sleep(case.body_delay)
                if case.first_gap_ms:
                    self._sleep(case.first_gap_ms / 1000.0)
                remaining = memoryview(burst)
                if case.trace:
                    headers_done = time.monotonic()
                    for delay, size in case.trace:
                        if not remaining:
                            break
                        target = headers_done + delay
                        wait = target - time.monotonic()
                        if wait > 0:
                            self._sleep(wait)
                        piece = bytes(remaining[: min(size, len(remaining))])
                        remaining = remaining[len(piece) :]
                        write_audio(piece)
                    if remaining:
                        write_audio(bytes(remaining))
                elif case.write_cap:
                    first = True
                    while remaining:
                        if case.gap_ms and not first:
                            self._sleep(case.gap_ms / 1000.0)
                        first = False
                        piece = bytes(remaining[: case.write_cap])
                        remaining = remaining[len(piece) :]
                        write_audio(piece)
                elif remaining:
                    write_audio(bytes(remaining))
            record.update(
                headers_accepted=totals.headers_accepted,
                audio_accepted=totals.audio_accepted,
                first_header_write_ms=(
                    round(first_header_write, 2) if first_header_write is not None else None
                ),
                first_audio_write_ms=(
                    round(first_audio_write, 2) if first_audio_write is not None else None
                ),
                initial_writes=list(initial_writes),
                milestones=dict(milestones),
            )
            self.session.log(
                f"[{case.case_id}] {case.target[:48]} ua={record.get('user_agent') or '-'} "
                f"hdr={totals.headers_accepted}B audio={totals.audio_accepted}B "
                f"first_audio={record.get('first_audio_write_ms')}ms"
            )
            reason = self._stream_body(
                conn,
                case,
                cursor,
                burst=burst,
                rate_bps=rate_bps,
                slice_seconds=slice_seconds,
                record=record,
                totals=totals,
                header_bytes=header_bytes,
                started=started,
            )
        except SocketFailure as exc:
            reason = "server-stopping" if self._stopping.is_set() else exc.reason
            totals.record(exc.written, header_bytes=header_bytes)
            terminal.update(exc.detail())
            if reason != exc.reason:
                terminal["socket_reason"] = exc.reason
            terminal["failure_detected_ms"] = round((time.monotonic() - started) * 1000, 2)
            self.session.log(
                f"[{case.case_id}] socket failed: {exc.reason}"
                + (f" ({type(exc.error).__name__})" if exc.error else "")
                + f" after {totals.headers_accepted}B headers, {totals.audio_accepted}B audio"
            )
        except Exception as exc:  # noqa: BLE001
            reason = "internal-error"
            terminal.update({"exception": type(exc).__name__, "message": _clean(str(exc), 120)})
            self.session.log(f"[{case.case_id}] internal error: {type(exc).__name__}: {exc}")
        finally:
            final = dict(record)
            final.update(terminal)
            final.update(
                event="stream-end",
                terminal_reason=reason,
                milestones_missing=[
                    value
                    for value in MILESTONES
                    if str(value) not in (final.get("milestones") or {})
                ],
                headers_accepted=totals.headers_accepted,
                audio_accepted=totals.audio_accepted,
                bytes_accepted=totals.total,
                duration_s=round(time.monotonic() - started, 3),
                overruns=cursor.overruns,
                starved_s=round(cursor.starved_seconds, 3),
            )
            cursor.close()
            self.session.record(final, count="attempt", key=case.case_id)
            self.session.log(
                f"[{case.case_id}] closed after {final['duration_s']}s, "
                f"{final['bytes_accepted'] // 1024} KiB accepted: {reason}"
            )

    def _stream_body(
        self,
        conn: socket.socket,
        case: Case,
        cursor: Cursor,
        *,
        burst: bytes,
        rate_bps: int,
        slice_seconds: float,
        record: Dict[str, Any],
        totals: ByteTotals,
        header_bytes: int,
        started: float,
    ) -> str:
        pacer = Pacer(rate_bps, slice_seconds=slice_seconds)
        pacer.begin()
        seen_overruns = cursor.overruns
        resync = False
        carry = b""
        skipped = 0
        discontinuities = 0
        delivered = 0
        last_log = time.monotonic()
        record.update(
            delivery_slice_bytes=pacer.slice_bytes,
            pacer_rebases=0,
            skipped_bytes=0,
            discontinuities=0,
            audio_delivered=0,
        )
        while not self._stopping.is_set():
            chunk = cursor.read(pacer.slice_bytes, timeout=10.0)
            if chunk is None:
                break
            if not chunk:
                if self._stopping.is_set():
                    break
                if time.monotonic() - last_log > 5.0:
                    last_log = time.monotonic()
                    self.session.log(f"[{case.case_id}] waiting for source data")
                continue
            if cursor.overruns > seen_overruns:
                seen_overruns = cursor.overruns
                resync = True
            if resync:
                boundary = frame_boundary(carry + chunk)
                if boundary is None:
                    skipped += len(chunk)
                    carry = (carry + chunk)[-3:]
                    continue
                skipped += boundary - len(carry) if boundary >= len(carry) else 0
                chunk = (carry + chunk)[boundary:]
                carry = b""
                resync = False
                discontinuities += 1
                if not chunk:
                    continue
            pacer.wait(len(chunk), self._stopping)
            if self._stopping.is_set():
                break
            accepted = _send_all(conn, chunk)
            if record.get("first_audio_write_ms") is None:
                record["first_audio_write_ms"] = round((time.monotonic() - started) * 1000, 2)
            totals.record(accepted, header_bytes=header_bytes)
            # Milestones belong to the connection, not to the burst: B0/B1 reach
            # them here, during the paced body.
            reached = record.setdefault("milestones", {})
            for value in MILESTONES:
                key = str(value)
                if totals.audio_accepted >= value and key not in reached:
                    reached[key] = round((time.monotonic() - started) * 1000, 2)
            pacer.charge(len(chunk))
            delivered += len(chunk)
            record.update(
                skipped_bytes=skipped,
                discontinuities=discontinuities,
                audio_delivered=delivered,
                pacer_rebases=pacer.rebases,
            )
            if time.monotonic() - last_log > 10.0:
                last_log = time.monotonic()
                self.session.log(f"[{case.case_id}] {delivered // 1024} KiB delivered")
        record.update(
            skipped_bytes=skipped,
            discontinuities=discontinuities,
            audio_delivered=delivered,
            pacer_rebases=pacer.rebases,
        )
        return "server-stopping" if self._stopping.is_set() else "source-ended"

    def _unavailable_response(self, status: CaseStatus) -> bytes:
        body = f"case unavailable: {status.reason}\n".encode("latin-1", "replace")
        return (
            b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: text/plain\r\n"
            + f"Content-Length: {len(body)}\r\n".encode()
            + b"Retry-After: 10\r\nConnection: close\r\n\r\n"
            + body
        )

    # -- pages -------------------------------------------------------------
    def _status_page(self, version: str) -> bytes:
        status_version = "1.1" if version.endswith("1.1") else "1.0"
        lines = [
            "relay-probe round 2 - local diagnostic relay. Not part of the converter.",
            "",
            "Results page: /results    URL manifest: /urls.txt",
            "",
            "case group target                                              status",
        ]
        for case in self.cases:
            status = case_status(case, self.sources, self.backends)
            state = "ready" if status.available else f"unavailable: {status.reason}"
            lines.append(f"{case.case_id:<5}{case.group:<6}{case.target[:50]:<52}{state}")
        body = "\n".join(lines) + "\n"
        return (
            f"HTTP/{status_version} 200 OK\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n" + body
        ).encode()

    def _urls_text(self) -> str:
        host = self.public_host
        lines = [
            "relay-probe round 2 - station URLs",
            "",
            "Add each URL in Airable. The case ID in the name keeps old entries apart.",
            "",
        ]
        for case in self.cases:
            status = case_status(case, self.sources, self.backends)
            suffix = "" if status.available else f"   [unavailable: {status.reason}]"
            port = case.port or self.port
            marker = "primary" if case.case_id in PRIMARY_ORDER else "optional"
            lines.append(f"{case.case_id:<5} http://{host}:{port}{case.target}{suffix}")
            lines.append(f"      [{marker}] {case.intent}")
        lines += ["", "Results page:", f"  http://{host}:{self.port}/results", ""]
        return "\n".join(lines)

    def _results_page(self, version: str) -> bytes:
        rows = []
        for case in self.cases:
            status = case_status(case, self.sources, self.backends)
            if status.available:
                options = "".join(
                    f'<option value="{html.escape(outcome)}">{html.escape(outcome)}</option>'
                    for outcome in OUTCOMES
                )
                marker = "primary" if case.case_id in PRIMARY_ORDER else "optional"
                rows.append(
                    "<tr>"
                    f"<td><code>{html.escape(case.case_id)}</code><br>"
                    f"<small>{marker}</small></td>"
                    f"<td>{html.escape(case.intent)}</td>"
                    f'<td><select name="case.{html.escape(case.case_id)}.outcome">'
                    f'<option value="">not tested</option>{options}</select></td>'
                    f'<td><input name="case.{html.escape(case.case_id)}.duration" '
                    'size="4" inputmode="numeric" placeholder="s"></td>'
                    f'<td><input name="case.{html.escape(case.case_id)}.comment" size="24"></td>'
                    "</tr>"
                )
            else:
                rows.append(
                    '<tr class="off">'
                    f"<td><code>{html.escape(case.case_id)}</code></td>"
                    f"<td>{html.escape(case.intent)}</td>"
                    f'<td colspan="3">unavailable: {html.escape(status.reason)}</td>'
                    "</tr>"
                )
        page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>relay-probe round 2 results</title>
<style>
 body {{ font: 15px/1.4 system-ui, sans-serif; margin: 24px; max-width: 1100px; }}
 table {{ border-collapse: collapse; width: 100%; }}
 th, td {{ border-bottom: 1px solid #ccc; padding: 6px; text-align: left; vertical-align: top; }}
 tr.off td {{ color: #777; }}
 code {{ font-size: 13px; }}
 .note {{ margin-top: 18px; }}
 label {{ display: block; margin-top: 8px; }}
</style></head><body>
<h1>relay-probe round 2</h1>
<p>Play a station on the radio, then record what you actually heard here and press
Save. An unfilled case stays <em>unknown</em>; it is not counted as a failure.
This page never plays audio.</p>
<form method="post" action="/results">
<table>
<tr><th>Case</th><th>What it tests</th><th>Outcome</th><th>Duration</th><th>Comment</th></tr>
{"".join(rows)}
</table>
<div class="note">
<label>Direct SomaFM on the radio (the known-good control):
<input name="note.soma" size="60" value="{html.escape(self.session.results()["notes"].get("soma", ""))}"></label>
<label>Your normal converter URL, as before this test:
<input name="note.converter" size="60" value="{html.escape(self.session.results()["notes"].get("converter", ""))}"></label>
<label>Radio model and firmware, if you know it:
<input name="note.radio" size="60" value="{html.escape(self.session.results()["notes"].get("radio", ""))}"></label>
<label>Anything else you noticed:
<input name="note.other" size="80" value="{html.escape(self.session.results()["notes"].get("other", ""))}"></label>
</div>
<p><button type="submit">Save results</button></p>
</form>
<p><a href="/urls.txt">URL manifest</a> &middot; <a href="/status">status</a></p>
</body></html>
"""
        body = page.encode("utf-8")
        return (
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
            + f"Content-Length: {len(body)}\r\n".encode()
            + b"Cache-Control: no-store\r\nConnection: close\r\n\r\n"
            + body
        )

    def _handle_results_post(
        self, conn: socket.socket, record: Dict[str, Any], body: bytes
    ) -> None:
        try:
            fields = urllib.parse.parse_qs(
                body.decode("utf-8", "replace"), keep_blank_values=True, max_num_fields=400
            )
        except ValueError:
            fields = {}
        saved = 0
        for key, values in fields.items():
            value = (values or [""])[0]
            if key.startswith("case.") and key.endswith(".outcome"):
                case_id = key.split(".")[1]
                if not value:
                    continue
                duration_raw = (fields.get(f"case.{case_id}.duration") or [""])[0]
                comment = (fields.get(f"case.{case_id}.comment") or [""])[0]
                try:
                    duration = float(duration_raw) if duration_raw.strip() else None
                except ValueError:
                    duration = None
                with contextlib.suppress(ValueError):
                    self.session.set_result(case_id, value, duration_s=duration, comment=comment)
                    saved += 1
            elif key.startswith("note."):
                self.session.set_note(key.split(".", 1)[1], value)
        record.update(event="results-post", saved=saved)
        self.session.record(record, count="status", key="results")
        page = (
            b"<!doctype html><meta charset='utf-8'><title>saved</title>"
            b"<p>Saved. You can keep testing and save again, or go back to "
            b"<a href='/results'>the results page</a>.</p>"
        )
        conn.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
            + f"Content-Length: {len(page)}\r\n".encode()
            + b"Connection: close\r\n\r\n"
            + page
        )


# --------------------------------------------------------------- ASGI backend
class AsgiBackend:
    """An isolated Uvicorn listener using the real dev3 h11 adapter.

    It serves the *same* ring buffer and the *same* case registry as the raw
    server, so only the HTTP stack and the unavoidable header/body message
    separation differ. Nothing here touches the running service: it is a
    separate process-local listener on its own port, started and stopped by
    this script, and skipped with a recorded reason when ``radioconv`` or
    uvicorn cannot be imported.

    Accounting is deliberately different from the raw server. ``await send()``
    means the body bytes were submitted to the server, not that the socket
    accepted or delivered them; ASGI records ``body_bytes_submitted`` and never
    claims TCP acknowledgement, reset direction or playback.
    """

    #: Longest wait for the initial burst before answering 503.
    BURST_DEADLINE = 5.0
    MAX_CONNECTIONS = 12

    def __init__(
        self,
        *,
        cases: List[Case],
        sources: Dict[str, Source],
        session: Session,
        label: str,
        bitrate_kbps: int,
        host: str,
        port: int,
        backend_name: str,
        stock_h11: bool = False,
        allow_radio: Optional[str] = None,
    ) -> None:
        self.cases = [case for case in cases if case.backend == backend_name]
        self.by_target = {case.target: case for case in self.cases}
        self.sources = sources
        self.session = session
        self.label = label
        self.bitrate_kbps = bitrate_kbps
        self.host = host
        self.port = port
        self.backend_name = backend_name
        self.stock_h11 = stock_h11
        self.allow_radio = allow_radio
        self.ready = False
        self.reason = ""
        self.error = ""
        self.versions: Dict[str, Any] = {}
        self._server: Any = None
        self._thread: Optional[threading.Thread] = None
        self._slots: Optional[Any] = None
        self._counter = 0
        self._counter_lock = threading.Lock()

    # -- lifecycle ---------------------------------------------------------
    def start(self, timeout: float = 15.0) -> bool:
        try:
            import uvicorn

            import radioconv
            from radioconv.wire import (  # noqa: F401
                ICY_FORMAT_LEGACY,
                WIRE_ICY_FORMAT_SCOPE_KEY,
                WIRE_PROFILE_ICECAST,
                WIRE_PROFILE_SCOPE_KEY,
            )
            from radioconv.wire_h11 import listener_wire_protocol
        except Exception as exc:  # noqa: BLE001 - reported, never raised outward
            self.reason = f"{type(exc).__name__}: {_clean(str(exc), 120)}"
            return False
        self.versions = {
            "radioconv": getattr(radioconv, "__version__", "unknown"),
            "radioconv_module": getattr(radioconv, "__file__", "unknown"),
            "uvicorn": getattr(uvicorn, "__version__", "unknown"),
            "h11": _module_version("h11"),
            "python": sys.version.split()[0],
            "http": "h11-stock" if self.stock_h11 else "radioconv.wire_h11.IcecastH11Protocol",
            "server_header": False,
            "date_header": False,
            "lifespan": "off",
            "access_log": False,
        }
        app = self._build_app()
        config = uvicorn.Config(
            app,
            host=self.host,
            port=self.port,
            log_config=None,
            log_level="warning",
            access_log=False,
            workers=1,
            loop="asyncio",
            lifespan="off",
            timeout_graceful_shutdown=2,
            server_header=False,
            date_header=False,
            http=("h11" if self.stock_h11 else listener_wire_protocol()),
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._run, name=f"{self.backend_name}-backend", daemon=True
        )
        self._thread.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if getattr(self._server, "started", False):
                self.ready = True
                return True
            if not self._thread.is_alive():
                break
            time.sleep(0.05)
        self.reason = "ASGI listener did not start (port busy or import failure)"
        return False

    def _run(self) -> None:
        try:
            assert self._server is not None
            self._server.run()
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {_clean(str(exc), 120)}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5)

    def summary(self) -> Dict[str, Any]:
        return {
            "backend": self.backend_name,
            "ready": self.ready,
            "reason": self.reason,
            "error": self.error,
            "host": self.host,
            "port": self.port,
            "stock_h11": self.stock_h11,
            "versions": self.versions,
            "cases": [case.case_id for case in self.cases],
        }

    # -- app ---------------------------------------------------------------
    def _build_app(self) -> Any:
        backend = self

        async def app(scope: Dict[str, Any], receive: Any, send: Any) -> None:
            if scope["type"] != "http":
                return
            await backend._handle(scope, receive, send)

        return app

    def _next_connection_id(self, peer: str) -> str:
        with self._counter_lock:
            self._counter += 1
            return f"{peer}#asgi{self._counter}"

    def _dispatch(self, target: str) -> Tuple[Optional[Case], str]:
        exact = self.by_target.get(target)
        if exact is not None:
            return exact, "exact"
        decoded = urllib.parse.unquote(target)
        if decoded != target and decoded in self.by_target:
            return self.by_target[decoded], "decoded-equivalent"
        return None, "unknown"

    async def _handle(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        import asyncio

        if self._slots is None:
            self._slots = asyncio.Semaphore(self.MAX_CONNECTIONS)
        # The dev3 adapter reads these scope keys to emit the HTTP/1.0 status
        # line and the no-space icy-* form. Without them h11 would answer 1.1.
        from radioconv.wire import (
            ICY_FORMAT_LEGACY,
            WIRE_ICY_FORMAT_SCOPE_KEY,
            WIRE_PROFILE_ICECAST,
            WIRE_PROFILE_SCOPE_KEY,
        )

        if not self.stock_h11:
            scope[WIRE_PROFILE_SCOPE_KEY] = WIRE_PROFILE_ICECAST
            scope[WIRE_ICY_FORMAT_SCOPE_KEY] = ICY_FORMAT_LEGACY
        peer_ip = str((scope.get("client") or ("?", 0))[0])
        connection_id = self._next_connection_id(peer_ip)
        method = str(scope.get("method", "GET")).upper()
        version = "1.1" if scope.get("http_version") == "1.1" else "1.0"
        raw_path = (scope.get("raw_path") or b"").decode("latin-1")
        query = (scope.get("query_string") or b"").decode("latin-1")
        target = raw_path + ("?" + query if query else "")
        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in (scope.get("headers") or [])
        }
        record: Dict[str, Any] = {
            "event": "asgi-request",
            "backend": self.backend_name,
            "transport": "asgi",
            "connection": connection_id,
            "peer": peer_ip,
            "method": method,
            "http_version": version,
            "raw_target": _safe_target(target),
            "raw_target_bytes": len(target.encode("latin-1", "replace")),
            "raw_target_sha256": __import__("hashlib")
            .sha256(target.encode("latin-1", "replace"))
            .hexdigest()[:16],
            "user_agent": _clean(headers.get("user-agent", ""), 48),
            "request_headers": {
                key: _clean(headers[key], 80)
                for key in ("accept", "host", "connection", "range", "icy-metadata", "pragma")
                if key in headers
            },
            "request_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        resolved, _ = self._dispatch(target)
        self.session.observe_ua(
            connection_id,
            self.backend_name,
            str(record["user_agent"]),
            target,
            resolved.case_id if resolved else None,
        )
        case, classification = self._dispatch(target)
        record["target_classification"] = classification
        record["case"] = case.case_id if case else None
        if case is None:
            await self._plain(send, 404, b"unknown target; see /urls.txt\n", record, "not-found")
            return
        if self.allow_radio and peer_ip != self.allow_radio:
            await self._plain(send, 403, b"", record, "refused")
            return
        status = case_status(case, self.sources, {self.backend_name: self})
        if method == "HEAD":
            if not status.available:
                await self._plain(
                    send,
                    503,
                    f"case unavailable: {status.reason}\n".encode(),
                    record,
                    "head-unavailable",
                    count="preflight",
                )
                return
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [*self._header_pairs(case), (b"Content-Length", b"0")],
                }
            )
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            record["event"] = "head"
            self.session.record(record, count="preflight", key=case.case_id)
            return
        if method != "GET":
            await self._plain(send, 405, b"", record, "method-not-allowed")
            return
        if not status.available:
            await self._plain(
                send,
                503,
                f"case unavailable: {status.reason}\n".encode(),
                record,
                "unavailable",
                count="infrastructure",
            )
            return
        async with self._slots:
            await self._serve(case, scope, receive, send, record)

    async def _plain(
        self,
        send: Any,
        status: int,
        body: bytes,
        record: Dict[str, Any],
        event: str,
        *,
        count: str = "infrastructure",
    ) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"Content-Type", b"text/plain"),
                    (b"Content-Length", str(len(body)).encode()),
                    (b"Connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})
        record["event"] = event
        self.session.record(record, count=count, key=record.get("case") or event)

    def _header_pairs(self, case: Case) -> List[Tuple[bytes, bytes]]:
        source = self.sources[case.source]
        if case.profile == "upstream" and source.meta.get("headers"):
            pairs: List[Tuple[bytes, bytes]] = []
            for name, value in source.meta["headers"]:
                lower = name.lower()
                if lower in _UPSTREAM_DROP:
                    continue
                if lower == "date":
                    continue
                if lower == "content-type":
                    pairs.append((b"Content-Type", b"audio/mpeg"))
                    continue
                pairs.append(
                    (name.encode("latin-1", "replace"), value.encode("latin-1", "replace"))
                )
            pairs.insert(0, (b"date", http_date().encode()))
            pairs.append((b"Connection", b"close"))
            return pairs
        return [
            (b"date", http_date().encode()),
            (b"Server", f"HLS-Radio-Converter/{probe_version()}".encode()),
            (b"Content-Type", b"audio/mpeg"),
            (b"Cache-Control", b"no-cache, no-store"),
            (b"Expires", b"Mon, 26 Jul 1997 05:00:00 GMT"),
            (b"Pragma", b"no-cache"),
            (b"icy-name", self.label.encode("latin-1", "replace")),
            (b"icy-description", b"HLS Radio Converter"),
            (b"icy-url", b"https://github.com/clifarr/HLS-Radio-Converter"),
            (b"icy-genre", b"Various"),
            (b"icy-pub", b"0"),
            (b"icy-br", str(self.bitrate_kbps).encode()),
            (b"Connection", b"close"),
        ]

    async def _collect(self, cursor: Cursor, wanted: int, deadline: float) -> Tuple[bytes, bool]:
        """Collect the initial burst with a finite deadline, cancellation-aware."""
        import asyncio

        loop = asyncio.get_event_loop()
        data = b""
        end = time.monotonic() + deadline
        while len(data) < wanted and time.monotonic() < end:
            chunk = await loop.run_in_executor(None, cursor.read, wanted - len(data), 0.25)
            if chunk is None:
                break
            data += chunk
        return data, len(data) >= wanted

    async def _serve(
        self,
        case: Case,
        scope: Dict[str, Any],
        receive: Any,
        send: Any,
        record: Dict[str, Any],
    ) -> None:
        import asyncio

        loop = asyncio.get_event_loop()
        source = self.sources[case.source]
        started = time.monotonic()
        cursor = source.attach()
        start_offset = cursor.offset
        # One snapshot, before the burst advances the cursor: this is the audio
        # the radio is actually about to be sent, not the window after it.
        prefix_snapshot = source.peek(start_offset, 16384)
        terminal: Dict[str, Any] = {}
        reason = "internal-error"
        body_bytes = 0
        body_messages = 0
        initial_messages: List[Dict[str, Any]] = []
        milestones: Dict[str, float] = {}
        disconnect = asyncio.Event()
        disconnect_at: Dict[str, Optional[float]] = {"ms": None}
        watcher: Optional[Any] = None
        started_recorded = False
        peer = scope.get("client") or ("?", 0)
        record["peer_port"] = int(peer[1]) if len(peer) > 1 else None

        async def watch_disconnect() -> None:
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    disconnect_at["ms"] = round((time.monotonic() - started) * 1000, 2)
                    disconnect.set()
                    return

        def final_reason() -> str:
            # A disconnect is never relabelled as a source EOF. If several end
            # at once, the local cause wins: shutdown, then disconnect, then the
            # source's own state.
            if self.session.stopping.is_set():
                return "server-stopping"
            if disconnect.is_set():
                return "asgi-disconnect"
            if source.error is not None:
                return "source-error"
            return "source-ended"

        try:
            watcher = asyncio.create_task(watch_disconnect())
            wanted = sum(size for _, size in case.trace) if case.trace else case.burst
            burst = b""
            deadline = time.monotonic() + self.BURST_DEADLINE
            while len(burst) < wanted and time.monotonic() < deadline:
                if disconnect.is_set():
                    reason = "asgi-disconnect"
                    return
                chunk = await loop.run_in_executor(None, cursor.read, wanted - len(burst), 0.25)
                if chunk is None:
                    break
                burst += chunk
            if disconnect.is_set():
                reason = "asgi-disconnect"
                return
            if len(burst) < wanted:
                terminal = {
                    "reason": "insufficient-audio",
                    "burst_bytes": len(burst),
                    "burst_wanted": wanted,
                }
                reason = "insufficient-audio"
                await self._plain(
                    send,
                    503,
                    b"insufficient source audio for a baseline trial\n",
                    record,
                    "insufficient-audio",
                    count="infrastructure",
                )
                return
            rate_bps = 16000
            measured = source.format.get("bitrate_kbps")
            if isinstance(measured, int) and measured > 0:
                rate_bps = measured * 1000 // 8
            slice_seconds = 0.25 if case.pacing == "paced250" else case.slice_seconds
            initial_window = burst[:16384] if len(burst) >= 16384 else prefix_snapshot[:16384]
            record.update(
                case=case.case_id,
                group=case.group,
                target=case.target,
                source=case.source,
                profile=case.profile,
                burst_wanted=wanted,
                burst_bytes=len(burst),
                burst_sha256=__import__("hashlib").sha256(burst).hexdigest(),
                initial_window_sha256=__import__("hashlib").sha256(initial_window).hexdigest(),
                initial_window_bytes=len(initial_window),
                initial_window_complete=len(initial_window) >= 16384,
                buffer_offset=start_offset,
                pacing=case.pacing,
                slice_seconds=slice_seconds,
                rate_bps=rate_bps,
                format=source.format,
                intended_headers=[
                    (name.decode("latin-1"), value.decode("latin-1"))
                    for name, value in self._header_pairs(case)
                ],
                framing=(
                    "stock h11 (may chunk or differ)"
                    if self.stock_h11
                    else "close-delimited (adapter)"
                ),
                event="stream-start",
                time_to_headers_ms=round((time.monotonic() - started) * 1000, 2),
            )
            self.session.record(dict(record))
            started_recorded = True

            header_at = round((time.monotonic() - started) * 1000, 2)
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": self._header_pairs(case),
                }
            )
            record["first_header_send_ms"] = header_at
            record["header_message"] = {
                "attempt_ms": header_at,
                "completed_ms": round((time.monotonic() - started) * 1000, 2),
            }

            def milestone() -> None:
                for value in MILESTONES:
                    key = str(value)
                    if body_bytes >= value and key not in milestones:
                        milestones[key] = round((time.monotonic() - started) * 1000, 2)

            async def body(payload: bytes) -> None:
                nonlocal body_bytes, body_messages
                attempt = round((time.monotonic() - started) * 1000, 2)
                entry = {
                    "attempt_ms": attempt,
                    "requested": len(payload),
                    "cumulative_before": body_bytes,
                    "completed_ms": None,
                }
                if len(initial_messages) < 32:
                    # Startup groups plus a bounded amount of early body; after
                    # that only aggregate counters grow.
                    initial_messages.append(entry)
                await send({"type": "http.response.body", "body": payload, "more_body": True})
                entry["completed_ms"] = round((time.monotonic() - started) * 1000, 2)
                body_bytes += len(payload)
                body_messages += 1
                entry["cumulative_after"] = body_bytes
                if "first_body_send_ms" not in record:
                    record["first_body_send_ms"] = entry["completed_ms"]
                milestone()

            if case.trace:
                # Replay every trace group, including the part beyond 16 KiB.
                remaining = memoryview(burst)
                trace_started = time.monotonic()
                for delay, size in case.trace:
                    if disconnect.is_set():
                        break
                    wait = trace_started + delay - time.monotonic()
                    while wait > 0 and not disconnect.is_set():
                        await asyncio.sleep(min(wait, 0.05))
                        wait = trace_started + delay - time.monotonic()
                    if disconnect.is_set():
                        break
                    piece = bytes(remaining[: min(size, len(remaining))])
                    remaining = remaining[len(piece) :]
                    if piece:
                        await body(piece)
                if remaining and not disconnect.is_set():
                    await body(bytes(remaining))
            elif burst and not disconnect.is_set():
                await body(burst)
            if not disconnect.is_set() and not self.session.stopping.is_set():
                pacer = Pacer(rate_bps, slice_seconds=slice_seconds)
                pacer.begin()
                rebases = 0
                while not disconnect.is_set() and not self.session.stopping.is_set():
                    chunk = await loop.run_in_executor(None, cursor.read, pacer.slice_bytes, 0.25)
                    if chunk is None:
                        break
                    if not chunk:
                        continue
                    target = pacer.deadline(len(chunk))
                    while True:
                        now = time.monotonic()
                        if now >= target or disconnect.is_set():
                            break
                        await asyncio.sleep(min(target - now, 0.05))
                    if disconnect.is_set():
                        break
                    if time.monotonic() - target > Pacer.MAX_LAG:
                        pacer.rebase(time.monotonic())
                        rebases += 1
                    await body(chunk)
                    pacer.charge(len(chunk))
                    record["pacer_rebases"] = rebases
                    record["audio_delivered"] = body_bytes - len(burst)
            if not disconnect.is_set():
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            reason = final_reason()
        except asyncio.CancelledError:
            reason = "asgi-cancelled"
            raise
        except Exception as exc:  # noqa: BLE001 - recorded, never raised outward
            reason = "internal-error"
            terminal.update({"exception": type(exc).__name__, "message": _clean(str(exc), 120)})
            self.session.log(f"[{case.case_id}] ASGI error: {type(exc).__name__}: {exc}")
        finally:
            if watcher is not None:
                watcher.cancel()
                with contextlib.suppress(BaseException):
                    await watcher
            cursor.close()
            final = dict(record)
            final.update(terminal)
            final.update(
                event="stream-end",
                terminal_reason=reason,
                body_messages=body_messages,
                body_bytes_submitted=body_bytes,
                initial_messages=initial_messages,
                milestones=milestones,
                milestones_missing=[value for value in MILESTONES if str(value) not in milestones],
                duration_s=round(time.monotonic() - started, 3),
                overruns=cursor.overruns,
                starved_s=round(cursor.starved_seconds, 3),
                disconnect_detected=disconnect.is_set(),
                disconnect_detected_ms=disconnect_at["ms"],
                source_error=source.error,
                accounting="ASGI body bytes submitted, not socket-accepted",
            )
            if started_recorded:
                self.session.record(final, count="attempt", key=case.case_id)
            else:
                # A disconnect or 503 before the start event is infrastructure,
                # not a playback attempt: never count it as one.
                final["event"] = "asgi-aborted"
                self.session.record(final, count="infrastructure", key=case.case_id)
            self.session.log(
                f"[{case.case_id}] ASGI closed after {final['duration_s']}s, "
                f"{body_bytes // 1024} KiB submitted: {reason}"
            )


def _module_version(name: str) -> str:
    try:
        module = __import__(name)
    except Exception:  # noqa: BLE001
        return "unavailable"
    return str(getattr(module, "__version__", "unknown"))


# -------------------------------------------------------------------- capture
class Capture:
    """A bounded, evidence-preserving capture of the whole session.

    A continuous full-payload capture cannot work: 128 kbit/s of audio alone is
    ~16 kB/s, so a 5 MiB budget is gone after a few early tests and the cases
    that matter - the failures and retries - have no wire evidence at all.

    So tcpdump streams pcap to this process and the collector keeps a *valid
    subset* of complete original records: handshake, request/response headers,
    the first ~20 KiB of each direction (enough for the 16-24 KiB startup
    milestones), every FIN/RST, and a few sampled later packets per flow. Long
    steady audio is dropped, and the drop is counted rather than pretended
    away. The output is a normal pcap with the original global header, so it
    opens in Wireshark; it has gaps, and ``capture-info.json`` says so.
    """

    #: Full snaplen: the collector decides what to keep, not tcpdump.
    SNAPLEN = 65535
    #: Retained bytes ceiling for the compact capture.
    RETAIN_BYTES = 3 * 1024 * 1024
    #: Per-direction startup payload kept in full.
    STARTUP_PAYLOAD = 20 * 1024
    #: Client requests are small; a few KiB is plenty.
    CLIENT_PAYLOAD = 4 * 1024
    #: Later packets sampled per flow, to show the stream continued and ended.
    LATE_PACKETS = 6
    #: A capture larger than this cannot be attached sensibly.
    HARD_BYTES = 9 * 1024 * 1024

    #: pcap magic -> (struct byte order, timestamp divisor)
    MAGIC: ClassVar[Dict[bytes, Tuple[str, int]]] = {
        b"\xa1\xb2\xc3\xd4": (">", 1_000_000),
        b"\xd4\xc3\xb2\xa1": ("<", 1_000_000),
        b"\xa1\xb2\x3c\x4d": (">", 1_000_000_000),
        b"\x4d\x3c\xb2\xa1": ("<", 1_000_000_000),
    }

    def __init__(
        self,
        *,
        radio_ip: str,
        ports: List[int],
        path: pathlib.Path,
        session: Session,
        enabled: bool,
    ) -> None:
        self.radio_ip = radio_ip
        self.ports = sorted({port for port in ports if port})
        self.path = path
        self.session = session
        self.enabled = enabled
        self.process: Optional[subprocess.Popen] = None
        self.error = ""
        self.used_sudo = False
        self._reader: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._stderr_path = path.with_suffix(".tcpdump.log")
        self._raw_path = path.with_suffix(".raw.pcap")
        self._lock = threading.Lock()
        #: Stats, updated by the collector thread.
        self.stats: Dict[str, Any] = {
            "packets_read": 0,
            "packets_retained": 0,
            "bytes_retained": 0,
            "packets_dropped_budget": 0,
            "flows": 0,
            "unsupported": 0,
            "linktype": None,
            "first_ts": None,
            "last_ts": None,
            "started_utc": None,
            "stopped_utc": None,
            "policy": (
                f"handshake+headers, first {self.STARTUP_PAYLOAD} B server / "
                f"{self.CLIENT_PAYLOAD} B client payload per flow, all FIN/RST, "
                f"{self.LATE_PACKETS} sampled later packets per flow"
            ),
        }

    # -- command -----------------------------------------------------------
    def command(self) -> List[str]:
        ports = " or ".join(f"tcp port {port}" for port in self.ports)
        expr = f"host {self.radio_ip} and ({ports})"
        return [
            "tcpdump",
            "-ni",
            "any",
            "-s",
            str(self.SNAPLEN),
            "-U",
            "-w",
            "-",
            expr,
        ]

    def _display_command(self) -> str:
        ports = " or ".join(f"tcp port {port}" for port in self.ports)
        expr = f"host {self.radio_ip} and ({ports})"
        return f"tcpdump -ni any -s {self.SNAPLEN} -U -w <compact> '{expr}'"

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if not self.enabled:
            if not self.radio_ip:
                self.error = "no --radio-ip supplied, so capture was not started"
            return
        if shutil.which("tcpdump") is None:
            self.error = "tcpdump is not installed"
            self.session.log(f"capture: {self.error}; continuing without it")
            return
        try:
            ipaddress.ip_address(self.radio_ip)
        except ValueError:
            self.error = f"invalid radio address {self.radio_ip!r}"
            self.session.log(f"capture: {self.error}; continuing without it")
            return
        if not self.ports:
            self.error = "no ports to capture"
            return
        argv = self.command()
        attempts: List[Tuple[List[str], bool]] = [(argv, False)]
        if os.geteuid() != 0:
            attempts.append((["sudo", "-n", *argv], True))
        for command, sudo in attempts:
            with self._stderr_path.open("wb") as err:
                try:
                    # argv list, no shell, validated address: no interpolation.
                    process = subprocess.Popen(  # noqa: S603
                        command,
                        stdout=subprocess.PIPE,
                        stderr=err,
                        bufsize=0,
                    )
                except OSError as exc:
                    self.error = f"{type(exc).__name__}: {_clean(str(exc), 100)}"
                    continue
            time.sleep(0.6)
            if process.poll() is None and process.stdout is not None:
                self.process = process
                self.used_sudo = sudo
                self.stats["started_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                self.session.log(
                    f"capture: started (snaplen {self.SNAPLEN}, retain "
                    f"{self.RETAIN_BYTES // (1024 * 1024)} MiB, sudo={sudo})"
                )
                self._reader = threading.Thread(
                    target=self._collect, args=(process.stdout,), daemon=True
                )
                self._reader.start()
                return
            detail = ""
            with contextlib.suppress(OSError):
                detail = _clean(
                    self._stderr_path.read_text(encoding="utf-8", errors="replace")[-300:],
                    200,
                )
            self.error = f"tcpdump exited immediately (code {process.returncode}): {detail}"
            if process.stdout is not None:
                with contextlib.suppress(OSError):
                    process.stdout.close()
        self.session.log(f"capture: {self.error}; continuing without it")

    def _collect(self, stream: Any) -> None:
        """Read pcap records and write the selected subset."""
        try:
            global_header = self._read_exact(stream, 24)
            if len(global_header) < 24:
                self.error = "tcpdump produced no pcap header"
                return
            magic = global_header[:4]
            if magic not in self.MAGIC:
                self.error = f"unsupported pcap magic {magic.hex()}"
                return
            order, divisor = self.MAGIC[magic]
            linktype = int.from_bytes(global_header[20:24], "little" if order == "<" else "big")
            with self._lock:
                self.stats["linktype"] = linktype
            flows: Dict[Any, Dict[str, Any]] = {}
            with self._raw_path.open("wb") as out:
                out.write(global_header)
                while not self._stop.is_set():
                    record_header = self._read_exact(stream, 16)
                    if len(record_header) < 16:
                        break
                    incl_len = int.from_bytes(
                        record_header[8:12], "little" if order == "<" else "big"
                    )
                    if incl_len > 262_144:
                        self.error = f"implausible pcap record length {incl_len}"
                        break
                    payload = self._read_exact(stream, incl_len)
                    if len(payload) < incl_len:
                        break
                    self.stats["packets_read"] += 1
                    ts_sec = int.from_bytes(record_header[0:4], "little" if order == "<" else "big")
                    ts_frac = int.from_bytes(
                        record_header[4:8], "little" if order == "<" else "big"
                    )
                    timestamp = ts_sec + ts_frac / divisor
                    with self._lock:
                        if self.stats["first_ts"] is None:
                            self.stats["first_ts"] = timestamp
                        self.stats["last_ts"] = timestamp
                    keep, flow_key = self._select(payload, linktype, flows)
                    if not keep:
                        continue
                    if self.stats["bytes_retained"] + 16 + incl_len > self.RETAIN_BYTES:
                        self.stats["packets_dropped_budget"] += 1
                        continue
                    out.write(record_header + payload)
                    self.stats["packets_retained"] += 1
                    self.stats["bytes_retained"] += 16 + incl_len
                    if flow_key is not None:
                        flows[flow_key]["retained"] += 1
            with self._lock:
                self.stats["flows"] = len(flows)
                self.stats["stopped_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        except Exception as exc:  # noqa: BLE001 - capture must never crash the probe
            self.error = f"{type(exc).__name__}: {_clean(str(exc), 120)}"
        finally:
            with contextlib.suppress(OSError):
                stream.close()
            with contextlib.suppress(OSError):
                if self._raw_path.exists() and self._raw_path.stat().st_size > 24:
                    self._raw_path.replace(self.path)

    @staticmethod
    def _read_exact(stream: Any, size: int) -> bytes:
        chunks = b""
        while len(chunks) < size:
            piece = stream.read(size - len(chunks))
            if not piece:
                break
            chunks += piece
        return chunks

    # -- packet parsing and selection --------------------------------------
    @staticmethod
    def _ipv4_tcp(payload: bytes, linktype: int) -> Optional[Dict[str, Any]]:
        """Parse enough of an Ethernet/SLL/SLL2 frame to classify its TCP packet."""
        offset = 0
        if linktype == 1:  # Ethernet
            if len(payload) < 14:
                return None
            ethertype = int.from_bytes(payload[12:14], "big")
            offset = 14
            while ethertype == 0x8100 and len(payload) >= offset + 4:
                ethertype = int.from_bytes(payload[offset + 2 : offset + 4], "big")
                offset += 4
            if ethertype != 0x0800:
                return None
        elif linktype == 113:  # Linux cooked v1
            if len(payload) < 16:
                return None
            if int.from_bytes(payload[14:16], "big") != 0x0800:
                return None
            offset = 16
        elif linktype == 276:  # Linux cooked v2
            if len(payload) < 20:
                return None
            if int.from_bytes(payload[0:2], "big") != 0x0800:
                return None
            offset = 20
        else:
            return None
        if len(payload) < offset + 20:
            return None
        ihl = (payload[offset] & 0x0F) * 4
        if ihl < 20 or len(payload) < offset + ihl + 20:
            return None
        if payload[offset + 9] != 6:  # TCP
            return None
        src = ".".join(str(byte) for byte in payload[offset + 12 : offset + 16])
        dst = ".".join(str(byte) for byte in payload[offset + 16 : offset + 20])
        tcp = offset + ihl
        sport = int.from_bytes(payload[tcp : tcp + 2], "big")
        dport = int.from_bytes(payload[tcp + 2 : tcp + 4], "big")
        flags = payload[tcp + 13]
        total_length = int.from_bytes(payload[offset + 2 : offset + 4], "big")
        header_length = ihl + (payload[tcp + 12] >> 4) * 4
        payload_len = max(0, total_length - header_length)
        return {
            "src": src,
            "dst": dst,
            "sport": sport,
            "dport": dport,
            "flags": flags,
            "payload": payload_len,
            "syn": bool(flags & 0x02),
            "fin": bool(flags & 0x01),
            "rst": bool(flags & 0x04),
        }

    def _select(
        self, payload: bytes, linktype: int, flows: Dict[Any, Dict[str, Any]]
    ) -> Tuple[bool, Any]:
        packet = self._ipv4_tcp(payload, linktype)
        if packet is None:
            with self._lock:
                self.stats["unsupported"] += 1
            # Non-IPv4 or non-TCP on the filtered ports is rare; keep flags only
            # if it is IPv6, so the file still shows the attempt.
            return False, None
        endpoints = tuple(
            sorted(
                [
                    (packet["src"], packet["sport"]),
                    (packet["dst"], packet["dport"]),
                ]
            )
        )
        key = endpoints
        # A packet whose *destination* is the radio is server-to-radio traffic.
        # The earlier membership test was inverted, so the audio the radio
        # receives was capped at the 4 KiB client allowance while its small
        # request got the 20 KiB startup allowance - exactly backwards for the
        # burst evidence this capture exists to keep.
        server_side = packet["dst"] == self.radio_ip
        flow = flows.get(key)
        if flow is None:
            flow = {
                "packets": 0,
                "retained": 0,
                "server_payload": 0,
                "client_payload": 0,
                "late": 0,
                "seen_radio": False,
            }
            flows[key] = flow
        flow["packets"] += 1
        if self.radio_ip in (packet["src"], packet["dst"]):
            flow["seen_radio"] = True
        control = packet["syn"] or packet["fin"] or packet["rst"]
        if control:
            return True, key
        if packet["payload"] <= 0:
            # Bare ACKs matter for delivery/ack progress near the start only.
            return flow["packets"] <= 24, key
        if server_side:
            if flow["server_payload"] < self.STARTUP_PAYLOAD:
                flow["server_payload"] += packet["payload"]
                return True, key
        elif flow["client_payload"] < self.CLIENT_PAYLOAD:
            flow["client_payload"] += packet["payload"]
            return True, key
        # Later steady traffic: sample a few packets per flow.
        if flow["late"] < self.LATE_PACKETS and flow["packets"] % 64 == 0:
            flow["late"] += 1
            return True, key
        return False, key

    # -- shutdown ----------------------------------------------------------
    def stop(self) -> None:
        self._stop.set()
        process = self.process
        if process is not None and process.poll() is None:
            with contextlib.suppress(OSError):
                process.send_signal(2)  # SIGINT flushes and exits
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    process.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=3)
        if self._reader is not None:
            self._reader.join(timeout=5)
        self.process = None

    def info(self) -> Dict[str, Any]:
        size = 0
        with contextlib.suppress(OSError):
            size = self.path.stat().st_size
        tail = ""
        with contextlib.suppress(OSError):
            tail = _clean(
                self._stderr_path.read_text(encoding="utf-8", errors="replace")[-400:], 300
            )
        with self._lock:
            stats = dict(self.stats)
        return {
            "enabled": self.enabled,
            "started": self.used_sudo or self.path.exists(),
            "error": self.error,
            "snaplen": self.SNAPLEN,
            "retain_bytes": self.RETAIN_BYTES,
            "hard_bytes": self.HARD_BYTES,
            "radio_ip": self.radio_ip,
            "ports": self.ports,
            "bpf": self._display_command() if self.enabled else "",
            "file": self.path.name if self.path.exists() else "",
            "bytes": size,
            "mode": "streaming-selective",
            "stats": stats,
            "tcpdump_tail": tail,
        }


# -------------------------------------------------------------------- archive
def write_summary(
    session: Session,
    cases: List[Case],
    sources: Dict[str, Source],
    backends: Dict[str, Any],
) -> Tuple[pathlib.Path, pathlib.Path]:
    """Per-case counts, UA sequences and timings, plus a human overview."""
    summary_json = session.directory / "summary.json"
    records: List[Dict[str, Any]] = []
    with contextlib.suppress(OSError):
        for line in session.jsonl.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                # A killed process can leave a half-written final line; keep
                # every earlier record rather than losing the session.
                continue
    observations = list(session.ua_observations)
    per_case: Dict[str, Any] = {}
    for case in cases:
        attempts = [
            record
            for record in records
            if record.get("event") == "stream-end" and record.get("case") == case.case_id
        ]
        status = case_status(case, sources, backends)
        per_case[case.case_id] = {
            "group": case.group,
            "target": case.target,
            "available": status.available,
            "unavailable_reason": "" if status.available else status.reason,
            "attempts": len(attempts),
            "attempts_by_backend": dict(
                collections.Counter(str(a.get("backend", "raw")) for a in attempts)
            ),
            "terminal_reasons": [attempt.get("terminal_reason") for attempt in attempts],
            # Raw records count socket-accepted bytes and first audio writes;
            # ASGI records submitted body bytes and first body sends. They are
            # exposed under distinct keys rather than averaged together.
            "first_audio_ms": [
                attempt.get("first_audio_write_ms")
                if attempt.get("backend", "raw") == "raw"
                else attempt.get("first_body_send_ms")
                for attempt in attempts
            ],
            "bytes_accepted": [
                attempt.get("bytes_accepted")
                for attempt in attempts
                if attempt.get("backend", "raw") == "raw"
            ],
            "body_bytes_submitted": [
                attempt.get("body_bytes_submitted")
                for attempt in attempts
                if attempt.get("backend", "raw") != "raw"
            ],
            # Chronological, derived once from session observations. A
            # connection is identified by its ID, never by per-request elapsed
            # time.
            "ua_sequence": [
                {
                    "connection": item["connection"],
                    "user_agent": item["user_agent"],
                    "at": item["at"],
                    "backend": item["backend"],
                }
                for item in observations
                if item.get("case") == case.case_id
            ][:20],
        }
    data = {
        "session": str(session.directory),
        "counts": {
            "attempts": dict(sorted(session.counts.items())),
            **{
                kind: dict(sorted(counter.items()))
                for kind, counter in session.other_counts.items()
            },
        },
        "cases": per_case,
        "reporter_outcomes": session.results()["outcomes"],
    }
    summary_json.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    lines = [
        "relay-probe round 2 summary",
        "",
        "Server-side observations only. A connection, an elapsed time or a byte",
        "count is not evidence that the radio decoded or played audio; only",
        "results.json says a human heard sound.",
        "",
        f"terminal stream attempts: {json.dumps(dict(sorted(session.counts.items())))}",
        f"preflights: {json.dumps(dict(sorted(session.other_counts['preflight'].items())))}",
        f"infrastructure: {json.dumps(dict(sorted(session.other_counts['infrastructure'].items())))}",
        "",
        "case  attempts  first_audio_ms  terminal",
    ]
    for case_id, info in per_case.items():
        first = [value for value in info["first_audio_ms"] if value is not None]
        lines.append(
            f"{case_id:<5} {info['attempts']:>8}  "
            f"{(round(min(first), 1) if first else '-'):>14}  "
            f"{','.join(str(reason) for reason in info['terminal_reasons']) or '-'}"
        )
    summary_txt = session.directory / "summary.txt"
    summary_txt.write_text("\n".join(lines) + "\n")
    return summary_json, summary_txt


def write_zip(
    session: Session,
    *,
    cases: List[Case],
    sources: Dict[str, Source],
    backends: Dict[str, Any],
    trace: Dict[str, Any],
    capture_info: Dict[str, Any],
    session_meta: Dict[str, Any],
    regenerate: bool = True,
) -> pathlib.Path:
    """One ordinary ZIP, atomically written, verified and size-bounded.

    Text diagnostics and the reporter's outcomes are never dropped for size; a
    capture that would push the archive over the hard ceiling is omitted with a
    recorded reason instead, because a truncated pcap is worse than none.
    """
    if regenerate:
        write_summary(session, cases, sources, backends)
        (session.directory / "cases.json").write_text(
            json.dumps([case.as_dict() for case in cases], indent=2, sort_keys=True) + "\n"
        )
        (session.directory / "sources.json").write_text(
            json.dumps(
                {
                    "sources": [source.summary() for source in sources.values()],
                    "backends": {
                        name: (backend.summary() if hasattr(backend, "summary") else backend)
                        for name, backend in backends.items()
                    },
                    "trace": trace,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    if regenerate or not (session.directory / "production-trace.json").exists():
        (session.directory / "production-trace.json").write_text(
            json.dumps(trace, indent=2, sort_keys=True) + "\n"
        )
    (session.directory / "capture-info.json").write_text(
        json.dumps(capture_info, indent=2, sort_keys=True) + "\n"
    )
    urls_path = session.directory / "urls.txt"
    if not urls_path.exists():
        urls_path.write_text("URL manifest unavailable\n")

    # A session with no requests (every source failed) still needs the file so
    # the bundle is structurally complete.
    (session.directory / "attempts.jsonl").touch()
    required = [
        "attempts.jsonl",
        "console.log",
        "cases.json",
        "urls.txt",
        "sources.json",
        "summary.json",
        "summary.txt",
        "results.json",
        "results.txt",
        "production-trace.json",
        "capture-info.json",
        "README.txt",
    ]
    readme = session.directory / "README.txt"
    readme.write_text(
        "relay-probe round 2 results\n"
        "==========================\n\n"
        "Start with summary.txt, then results.json (what the reporter heard).\n"
        "attempts.jsonl is the per-connection evidence: raw request target,\n"
        "response header block, write timings, byte counts and terminal reason.\n"
        "Raw records count bytes accepted by the local socket; ASGI records count\n"
        "body bytes submitted to the server. Neither is a TCP acknowledgement,\n"
        "and neither proves that the radio decoded or played anything.\n\n"
        "sources.json records the validated audio, the ASGI versions and the\n"
        "production trace this probe emulated (measured on the maintainer's\n"
        "machine, not on this Pi). A packet capture may contain IP addresses,\n"
        "public URLs and audio fragments.\n\n"
        "Caveats:\n"
        "  * Different paths, live audio and timestamps remain confounds.\n"
        "  * Cases marked unavailable were never served; a 503 for them is an\n"
        "    infrastructure result, not a radio result.\n"
        "  * The ASGI cases use a synthetic app on separate ports; the port and\n"
        "    header/body-message differences are acknowledged confounds.\n"
        "  * H4 uses stock h11 and may differ in status line and framing.\n"
    )

    members = [name for name in required if (session.directory / name).exists()]
    omitted: List[Dict[str, Any]] = []
    captures = sorted(session.directory.glob("radio*.pcap"))
    for pcap in captures:
        size = pcap.stat().st_size
        if size <= Capture.HARD_BYTES:
            members.append(pcap.name)
        else:
            omitted.append(
                {
                    "file": pcap.name,
                    "reason": "larger than the hard capture ceiling",
                    "bytes": size,
                }
            )
    archive = session.directory / "relay-probe-round2-results.zip"
    temp = archive.with_suffix(".zip.tmp")

    def build(selected: List[str]) -> Dict[str, Any]:
        manifest: Dict[str, Any] = {
            "session": session.directory.name,
            "created_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "revision": probe_revision(),
            "version": probe_version(),
            "version_source": probe_version_source(),
            "platform": sys.platform,
            "python": sys.version.split()[0],
            "options": session_meta,
            "files": {
                name: (session.directory / name).stat().st_size
                for name in selected
                if (session.directory / name).exists()
            },
            "capture": capture_info,
            "omitted": list(omitted),
            "limits": {
                "target_bytes": 8 * 1024 * 1024,
                "hard_bytes": 10 * 1024 * 1024,
                "capture_retain_bytes": Capture.RETAIN_BYTES,
                "capture_hard_bytes": Capture.HARD_BYTES,
            },
        }
        # The inventory includes the manifest itself, at its exact written size.
        payload = json.dumps(manifest, indent=2, sort_keys=True).encode() + b"\n"
        manifest["files"]["manifest.json"] = len(payload)
        payload = json.dumps(manifest, indent=2, sort_keys=True).encode() + b"\n"
        manifest["files"]["manifest.json"] = len(payload)
        payload = json.dumps(manifest, indent=2, sort_keys=True).encode() + b"\n"
        with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for name in selected:
                path = session.directory / name
                if path.exists() and path.is_file():
                    bundle.write(path, arcname=name)
            bundle.writestr("manifest.json", payload)
        return manifest

    build(members)
    if temp.stat().st_size > 10 * 1024 * 1024 and any(name.endswith(".pcap") for name in members):
        # Retry without the capture rather than shipping an unuploadable file.
        dropped = [name for name in members if name.endswith(".pcap")]
        members = [name for name in members if not name.endswith(".pcap")]
        omitted.extend(
            {"file": name, "reason": "archive would exceed the hard size ceiling"}
            for name in dropped
        )
        build(members)
    with zipfile.ZipFile(temp) as check:
        if check.testzip() is not None:
            raise RuntimeError("the archive failed its own integrity check")
        present = set(check.namelist())
    missing = [name for name in required if name not in present]
    if missing:
        raise RuntimeError(f"archive is missing required members: {', '.join(missing)}")
    temp.replace(archive)
    return archive


# ----------------------------------------------------------------------- CLI
PRIMARY_ORDER = (
    "R0",
    "U7",
    "U3",
    "U5",
    "B0",
    "B3",
    "B5",
    "B8",
    "W1",
    "B9",
    "H1",
    "H2",
    "H3",
)


def detect_addresses() -> List[str]:
    found: List[str] = []
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = str(info[4][0])
            if not address.startswith("127.") and address not in found:
                found.append(address)
    if not found:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        with contextlib.suppress(OSError):
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
            if not address.startswith("127."):
                found.append(address)
        probe.close()
    return found


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Round-two diagnostic: isolate URL, startup delivery and HTTP stack.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8124)
    parser.add_argument("--converter-url", default=DEFAULT_CONVERTER_URL)
    parser.add_argument(
        "--test-target",
        help="override the U7/H2 request target (default: the exact issue URL)",
    )
    parser.add_argument("--upstream", default=DEFAULT_UPSTREAM)
    parser.add_argument("--radio-ip", help="only serve this client address for stream requests")
    parser.add_argument("--results-dir", default="relay-probe-results")
    parser.add_argument("--capture", action="store_true", help="start a bounded tcpdump child")
    parser.add_argument("--asgi-port", type=int, default=8125, help="0 disables the ASGI group")
    parser.add_argument("--label", default="Probe Relay")
    parser.add_argument("--bitrate", type=int, default=128)
    parser.add_argument("--prebuffer", type=int, default=128 * 1024)
    parser.add_argument("--max-buffer", type=int, default=512 * 1024)
    parser.add_argument("--ready-timeout", type=float, default=30.0)
    parser.add_argument("--production-trace", help="JSON file overriding the built-in trace")
    parser.add_argument(
        "--measure-production",
        action="store_true",
        help="measure the local converter's startup delivery and exit",
    )
    parser.add_argument("--repack", metavar="SESSION_DIR", help="rebuild the ZIP and exit")
    parser.add_argument("--quiet", action="store_true")
    return parser


def load_trace(path: Optional[str]) -> Dict[str, Any]:
    if not path:
        return validate_trace(dict(DEFAULT_PRODUCTION_TRACE))
    data = json.loads(pathlib.Path(path).expanduser().read_text())
    data.setdefault("measured_on", "unknown")
    data.setdefault("emulated_for_reporter", True)
    data.setdefault("provenance", "socket-recv-chunks")
    return validate_trace(data)


def measure_production(
    url: str, *, version: str = "HTTP/1.0", agent: str = "FSL IR2.11"
) -> Dict[str, Any]:
    """Measure the local converter's startup delivery as *received* chunks.

    This is development evidence, not something the reporter runs. ``recv``
    boundaries are not guaranteed server application-write boundaries - the
    kernel may split or coalesce them - so the result is labelled as receive
    chunks and replayed as an approximation, never as an exact reproduction of
    the Uvicorn transport.
    """
    parts = urllib.parse.urlsplit(url)
    target = parts.path + ("?" + parts.query if parts.query else "")
    headers = [f"GET {target} {version}", f"User-Agent: {agent}", "Accept: */*"]
    if version.endswith("1.1"):
        headers.append(f"Host: {parts.hostname}:{parts.port or 80}")
        headers.append("Connection: close")
    headers += ["", ""]
    sock = socket.create_connection((parts.hostname or "127.0.0.1", parts.port or 80), timeout=10)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        started = time.monotonic()
        sock.sendall("\r\n".join(headers).encode())
        sock.settimeout(10)
        head = b""
        header_at: Optional[float] = None
        status_line = ""
        writes: List[Dict[str, Any]] = []
        cumulative: Dict[str, Optional[float]] = {str(mark): None for mark in MILESTONES}
        audio_seen = 0
        first_audio = b""
        while time.monotonic() - started < 5.0:
            chunk = sock.recv(65536)
            if not chunk:
                break
            at = (time.monotonic() - started) * 1000.0
            if header_at is None:
                head += chunk
                if b"\r\n\r\n" in head:
                    header_at = at
                    status_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
                    body = head.split(b"\r\n\r\n", 1)[1]
                    if body:
                        audio_seen += len(body)
                        first_audio += body
                        writes.append({"at_ms": round(at, 1), "bytes": len(body)})
            else:
                audio_seen += len(chunk)
                first_audio += chunk
                writes.append({"at_ms": round(at, 1), "bytes": len(chunk)})
            for mark in MILESTONES:
                if audio_seen >= mark and cumulative[str(mark)] is None:
                    cumulative[str(mark)] = round(at, 1)
            if audio_seen >= 24000 and len(writes) >= 9:
                break
    finally:
        sock.close()
    if header_at is None:
        raise RuntimeError("no response headers arrived from the converter")
    if not status_line.startswith("HTTP/"):
        raise RuntimeError(f"unexpected status line: {status_line!r}")
    if not first_audio:
        raise RuntimeError("the converter sent no audio")
    info = describe_stream(first_audio)
    if not info.get("ok"):
        raise RuntimeError(
            "the converter response is not consecutive MPEG audio: "
            + "; ".join(info.get("errors") or ["unknown"])
        )
    trace = {
        "measured_on": datetime.date.today().isoformat(),
        "measured_by": "maintainer",
        "platform": f"{sys.platform} {sys.version.split()[0]}",
        "source": redact_url(url),
        "emulated_for_reporter": True,
        "provenance": "socket-recv-chunks",
        "client": {"version": version, "user_agent": agent},
        "status_line": status_line,
        "format": info,
        "request_to_headers_ms": round(header_at, 1),
        "header_bytes": len(head.split(b"\r\n\r\n")[0]) + 4,
        "writes": writes,
        "cumulative_audio": {int(k): v for k, v in cumulative.items()},
        "steady_slice_ms": 250.0,
        "notes": (
            "Receive-chunk boundaries, not server application writes; replayed "
            "as an approximation. Measured on this machine, not the reporter's Pi."
        ),
    }
    return validate_trace(trace)


def repack(session_dir: pathlib.Path) -> pathlib.Path:
    """Rebuild the ZIP from an existing session directory without re-testing."""
    session = Session.__new__(Session)
    session.directory = session_dir
    session.jsonl = session_dir / "attempts.jsonl"
    session.console_path = session_dir / "console.log"
    session.results_json = session_dir / "results.json"
    session.results_txt = session_dir / "results.txt"
    session._lock = threading.Lock()
    session._echo = False
    session._console = session.console_path.open("a", encoding="utf-8")
    session.started = time.monotonic()
    session.counts = collections.Counter()
    session.other_counts = {
        "preflight": collections.Counter(),
        "infrastructure": collections.Counter(),
        "status": collections.Counter(),
    }
    session._results = {}
    session._notes = {}
    session.stopping = threading.Event()
    session.ua_observations = []
    if session.results_json.exists():
        data = json.loads(session.results_json.read_text())
        session._results = dict(data.get("outcomes") or {})
        session._notes = dict(data.get("notes") or {})
    cases_data = []
    if (session_dir / "cases.json").exists():
        cases_data = json.loads((session_dir / "cases.json").read_text())
    cases = build_cases()
    by_id = {case.case_id: case for case in cases}
    ordered = [by_id[item["id"]] for item in cases_data if item.get("id") in by_id] or cases
    sources: Dict[str, Source] = {}
    backends: Dict[str, Any] = {}
    trace = DEFAULT_PRODUCTION_TRACE
    if (session_dir / "production-trace.json").exists():
        trace = json.loads((session_dir / "production-trace.json").read_text())
    capture_info = {}
    if (session_dir / "capture-info.json").exists():
        capture_info = json.loads((session_dir / "capture-info.json").read_text())
    archive = write_zip(
        session,
        cases=ordered,
        sources=sources,
        backends=backends,
        trace=trace,
        capture_info=capture_info,
        session_meta={"repacked": True},
        regenerate=False,
    )
    session.close()
    return archive


def _install_signal_handlers() -> None:
    """Turn SIGTERM into an orderly shutdown so the ZIP is still written.

    SIGKILL and power loss cannot be handled; the session directory stays on
    disk for --repack in that case.
    """

    def terminate(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    with contextlib.suppress(ValueError, OSError):
        signal.signal(signal.SIGTERM, terminate)


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.repack:
        archive = repack(pathlib.Path(args.repack).expanduser().resolve())
        print(f"Repacked: {archive} ({archive.stat().st_size} bytes)")
        return 0
    trace = load_trace(args.production_trace)
    if args.measure_production:
        measured = measure_production(args.converter_url)
        print(json.dumps(measured, indent=2))
        return 0

    _install_signal_handlers()
    root = pathlib.Path(args.results_dir).expanduser().resolve()
    session = Session(root, echo=not args.quiet)
    cases = build_cases(converter_url=args.converter_url, trace=trace, asgi_port=args.asgi_port)
    sources: Dict[str, Source] = {}
    backends: Dict[str, Any] = {}
    capture: Optional[Capture] = None
    archive: Optional[pathlib.Path] = None
    print(
        "\nrelay-probe round 2 is an unauthenticated local diagnostic. "
        "Do not expose it to the internet.\n",
        flush=True,
    )
    session.log(f"results: {session.directory}")
    session.record(
        {
            "event": "session",
            "revision": probe_revision(),
            "version": probe_version(),
            "version_source": probe_version_source(),
            "python": sys.version.split()[0],
            "platform": sys.platform,
            "options": {
                key: value
                for key, value in vars(args).items()
                if key not in {"quiet"} and not (key.endswith("url") and value)
            },
            "converter_url": redact_url(args.converter_url),
            "upstream": redact_url(args.upstream),
        }
    )
    try:
        sources["bbc"] = Source(
            "bbc", args.converter_url, prebuffer=args.prebuffer, max_buffer=args.max_buffer
        )
        sources["soma"] = Source(
            "soma", args.upstream, prebuffer=args.prebuffer, max_buffer=args.max_buffer
        )
        for source in sources.values():
            source.start()
        session.log(f"warming {len(sources)} source(s) ...")
        for name, source in sources.items():
            source.wait_ready(args.ready_timeout)
            if not source.usable:
                session.log(f"source {name}: NOT READY ({source.error or 'timeout'})")
            else:
                info = source.format
                session.log(
                    f"source {name}: ready - {info.get('bitrate_kbps')} kbit/s, "
                    f"{info.get('sample_rate')} Hz, {info.get('channels')}, "
                    f"{info.get('frames')} frames validated, "
                    f"{len(source.buffer) // 1024} KiB buffered, "
                    f"first16k={str(source.first_audio_sha256)[:12]}"
                )
            session.record({"event": "source", **source.summary()})

        if args.asgi_port and sources["bbc"].usable:
            backend = AsgiBackend(
                cases=cases,
                sources=sources,
                session=session,
                label=args.label,
                bitrate_kbps=args.bitrate,
                host="0.0.0.0",
                port=args.asgi_port,
                backend_name="asgi",
                allow_radio=args.radio_ip,
            )
            if backend.start():
                backends["asgi"] = backend
                session.log(
                    f"ASGI backend ready on port {args.asgi_port} "
                    f"(radioconv {backend.versions.get('radioconv')}, "
                    f"uvicorn {backend.versions.get('uvicorn')}, "
                    f"h11 {backend.versions.get('h11')})"
                )
            else:
                session.log(f"ASGI backend unavailable: {backend.reason}")
                session.record({"event": "asgi", **backend.summary()})
            stock = AsgiBackend(
                cases=cases,
                sources=sources,
                session=session,
                label=args.label,
                bitrate_kbps=args.bitrate,
                host="0.0.0.0",
                port=args.asgi_port + 1,
                backend_name="asgi_stock",
                stock_h11=True,
                allow_radio=args.radio_ip,
            )
            if stock.start():
                backends["asgi_stock"] = stock
                session.log(f"stock h11 backend ready on port {args.asgi_port + 1} (H4)")
            else:
                session.log(f"stock h11 backend unavailable: {stock.reason}")
                session.record({"event": "asgi_stock", **stock.summary()})
        elif args.asgi_port:
            session.log("ASGI backend skipped: the converter source is not usable")
        else:
            session.log("ASGI backend disabled (--asgi-port 0)")

        server = Round2Server(
            cases=cases,
            sources=sources,
            session=session,
            label=args.label,
            bitrate_kbps=args.bitrate,
            allow_radio=args.radio_ip,
            backends=backends,
        )
        addresses = detect_addresses() or ["127.0.0.1"]
        server.public_host = addresses[0]
        server.port = args.port
        (session.directory / "urls.txt").write_text(server._urls_text())
        (session.directory / "cases.json").write_text(
            json.dumps([case.as_dict() for case in cases], indent=2, sort_keys=True) + "\n"
        )

        ready = [case for case in cases if case_status(case, sources, backends).available]
        missing = [case for case in cases if case not in ready]
        primary = [case for case in ready if case.case_id in PRIMARY_ORDER]
        optional = [case for case in ready if case not in primary]
        print("\nReady. Add these in Airable; the case ID in the name keeps them apart.\n")
        print("  Primary cases, in this order:")
        for case in sorted(primary, key=lambda c: PRIMARY_ORDER.index(c.case_id)):
            print(
                f"    {case.case_id:<4} http://{addresses[0]}:{case.port or args.port}{case.target}"
            )
        if optional:
            print("\n  Optional follow-ups - only if a primary case plays, or the result")
            print("  is ambiguous. Test in any order:")
            for case in optional:
                print(
                    f"    {case.case_id:<4} http://{addresses[0]}:{case.port or args.port}{case.target}"
                )
        if missing:
            print("\n  Not available this session (503, never a radio result):")
            for case in missing:
                print(f"    {case.case_id:<4} {case_status(case, sources, backends).reason}")
        if len(addresses) > 1:
            print("\n  Other addresses on this machine (the radio must share one):")
            for address in addresses[1:]:
                print(f"    http://{address}:{args.port}/")
        print(
            f"\n  Results page (fill this in as you go): http://{addresses[0]}:{args.port}/results"
        )
        print(f"  URL manifest: {session.directory / 'urls.txt'}")
        print(f"  Status: http://{addresses[0]}:{args.port}/status")
        if args.capture:
            capture_ports = [
                args.port,
                urllib.parse.urlsplit(args.converter_url).port or 8123,
            ]
            for backend_obj in backends.values():
                capture_ports.append(int(getattr(backend_obj, "port", 0) or 0))
            capture = Capture(
                radio_ip=args.radio_ip or "",
                ports=capture_ports,
                path=session.directory / "radio.pcap",
                session=session,
                enabled=bool(args.radio_ip),
            )
            capture.start()
            if capture.error:
                print(f"\n  Capture: {capture.error} (continuing without it)")
            elif capture.process is not None:
                print(f"\n  Capture active: {capture.path} (stop it before Ctrl+C)")
        print(
            "\nTest each station for 8-15 s, or long enough for two retries. Record what you"
            "\nactually heard on the results page, then press Ctrl+C; one ZIP is written.\n",
            flush=True,
        )
        session.record(
            {
                "event": "matrix",
                "port": args.port,
                "addresses": addresses,
                "cases": [case.as_dict() for case in cases],
                "readiness": {
                    case.case_id: case_status(case, sources, backends).as_dict() for case in cases
                },
            }
        )

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((args.host, args.port))
        listener.listen(24)
        listener.settimeout(0.5)
        try:
            while True:
                try:
                    conn, addr = listener.accept()
                except socket.timeout:
                    continue
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                threading.Thread(target=server.handle, args=(conn, addr), daemon=True).start()
        except KeyboardInterrupt:
            print("\nstopping ...", flush=True)
        finally:
            server.stop()
            listener.close()
            stuck = server.wait_idle(5.0)
            if stuck:
                session.log(f"handlers still running at shutdown: {', '.join(stuck)}")
            session.stopping.set()
            if capture is not None:
                capture.stop()
            for source in sources.values():
                source.stop()
            for backend in backends.values():
                backend.stop()
    finally:
        capture_info = capture.info() if capture is not None else {"enabled": False}
        archive = write_zip(
            session,
            cases=cases,
            sources=sources,
            backends=backends,
            trace=trace,
            capture_info=capture_info,
            session_meta={
                "host": args.host,
                "port": args.port,
                "asgi_port": args.asgi_port,
                "radio_ip": args.radio_ip,
                "capture": bool(args.capture),
            },
        )
        session.log(f"results archive: {archive}")
        print(f"\nResults ZIP: {archive} ({archive.stat().st_size} bytes)", flush=True)
        session.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
