#!/usr/bin/env python3
"""A local relay that isolates *which* part of a stream a radio rejects.

Why this exists
---------------
A radio that plays a conventional Icecast station but not this converter gives
two candidate causes: the HTTP response, or the audio. Comparing headers by eye
has already been tried and did not settle it, so this tool varies one thing at
a time and serves each variant at its own fixed path.

It is a **development diagnostic**, not a feature: it proxies somebody else's
stream, it is unauthenticated, and it must not be installed as part of the
service.

What the comparison can and cannot say
--------------------------------------
The cases are controlled approximations, not every property of the public
stream or of the converter. Different paths, live audio samples, header fields,
TCP stacks and delivery policies remain confounds; a single-variable result is
strongest where both cases share the same validated source, framing and
delivery. Nothing here proves a firmware defect, and no server-side observation
proves that a radio decoded or played anything - only a filled-in
``results.txt`` says that.

What makes a result trustworthy
-------------------------------
* The upstream is fetched, validated and buffered **before** any listener is
  told the endpoint exists. A ``200`` with no audio behind it is the exact
  failure this project keeps trying to avoid, so a cold or broken source
  answers ``503`` and the trial is recorded as infrastructure, not as a radio
  incompatibility. The same applies to a source that stops later: a case needs
  usable audio *and*, for an upstream-style profile, a captured header
  reference. A captured reference may outlive its own source, but that is
  logged as frozen.
* One upstream connection feeds every case, through a bounded ring buffer with
  a per-listener cursor. A slow radio falls behind and is skipped forward; it
  can never stall the producer or another listener.
* The response header block and the first burst of audio leave in a single
  application write, so a millisecond-scale rejection cannot be blamed on
  header-then-body latency. (That is one write, not one TCP segment.) S8 moves
  that whole write later; S9 keeps the headers immediate and delays only the
  audio, so the two are different questions.
* After the burst, audio is paced at the source's measured rate. A 256 KiB
  backlog must not follow the burst at LAN speed as an uncontrolled second
  burst, or the comparison would measure delivery policy instead of the radio.
* A socket error is terminal. A dead listener is never fed a live source, and
  every accepted request ends in exactly one terminal record that says how many
  bytes the *local socket* accepted - not how many the radio received, decoded
  or played.

Cases
-----
The paths are fixed and printed at startup, and listed at ``/status``:

======  ==========================  =========================================
Case    Path                        Question
======  ==========================  =========================================
S1      ``/soma.mp3``               does a plain local relay of the
                                    known-good station play at all?
S2      ``/converter.mp3``          do converter-style headers alone break it?
S3      ``/soma``                   does the ``.mp3`` suffix matter?
S4      ``/converter11.mp3``        does the status-line HTTP version matter?
S5      ``/bbc.mp3``                does converter *audio* work behind
                                    known-good-style headers?
S6      ``/bbc-converter.mp3``      converter audio behind converter headers?
S7      ``/tone.mp3``               does an independent clean MP3 play?
                                    (optional)
S8      ``/soma-delay.mp3``         does 250 ms before the response matter?
                                    (optional)
S9      ``/soma-body-delay.mp3``    does 250 ms between headers and first
                                    audio matter? (optional)
======  ==========================  =========================================

``docs/icecast-wire.md`` explains how to read each outcome, including the
cases where a failure is the *probe's* fault rather than the radio's.

Usage
-----
::

    python3 scripts/relay-probe.py --port 8124
    python3 scripts/relay-probe.py --port 8124 --converter-url 'http://127.0.0.1:8123/stream?url=...'

No third-party packages are needed. FFmpeg is optional (S7) and tcpdump is
optional (the suggested capture command is printed, never run).
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import datetime
import http.client
import json
import pathlib
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Tuple

#: The known-working control the reporter confirmed on the Pure.
DEFAULT_UPSTREAM = "http://ice2.somafm.com/groovesalad-128-mp3"

#: SomaFM answers 403 to the radios' own ``FSL IR*`` signatures and to curl's
#: default, so the probe identifies itself as a media player. The radio's real
#: User-Agent is what gets logged, inbound.
UPSTREAM_AGENT = "VLC/3.0.20 LibVLC/3.0.20"

#: The converter URL from the issue, with the inner URL still encoded. S5/S6
#: use it to isolate the audio from its original transport; ``--converter-url``
#: overrides it, and a non-200 or non-MP3 answer disables those two cases
#: rather than reporting a compatibility failure.
DEFAULT_CONVERTER_URL = (
    "http://127.0.0.1:8123/stream?url=http%3A%2F%2Flsn.lv%2Fbbcradio.m3u8"
    "%3Fstation%3Dbbc_radio_newcastle%26bitrate%3D320000&codec=mp3&br=128k"
    "&name=BBC%20Radio%20Newcastle"
)

DEFAULT_LABEL = "Probe Relay"

#: Profile D of the dev3 converter, frozen from a raw request.
CONVERTER_ICY_URL = "https://github.com/clifarr/HLS-Radio-Converter"
CONVERTER_ICY_GENRE = "Various"
CONVERTER_EXPIRES = "Mon, 26 Jul 1997 05:00:00 GMT"


# --------------------------------------------------------------------- MP3
#: Layer III bitrates in kbit/s, indexed by the header's bitrate index.
_BITRATES_V1_L3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_BITRATES_V2_L3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
_SAMPLE_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}
_CHANNEL_MODES = ("stereo", "joint stereo", "dual channel", "mono")


def frame_length(header: bytes) -> int:
    """Total length of the MPEG Layer III frame starting at *header*, or 0.

    Returns 0 for anything that is not a valid Layer III header, so a caller can
    walk a buffer looking for the first frame boundary.
    """
    if len(header) < 4:
        return 0
    if header[0] != 0xFF or (header[1] & 0xE0) != 0xE0:
        return 0
    version = (header[1] >> 3) & 0x03  # 3 = MPEG1, 2 = MPEG2, 0 = MPEG2.5
    layer = (header[1] >> 1) & 0x03  # 1 = Layer III
    if version == 1 or layer != 1:
        return 0
    bitrate_index = (header[2] >> 4) & 0x0F
    sample_index = (header[2] >> 2) & 0x03
    if bitrate_index in (0, 15) or sample_index == 3:
        return 0
    table = _BITRATES_V1_L3 if version == 3 else _BITRATES_V2_L3
    bitrate = table[bitrate_index]
    sample_rate = _SAMPLE_RATES[version][sample_index]
    if not bitrate or not sample_rate:
        return 0
    padding = (header[2] >> 1) & 0x01
    if version == 3:
        return (144 * bitrate * 1000) // sample_rate + padding
    return (72 * bitrate * 1000) // sample_rate + padding


def frame_boundary(buf: bytes, start: int = 0) -> Optional[int]:
    """Offset of the first byte that begins a run of two valid frames."""
    limit = len(buf) - 4
    index = start
    while index <= limit:
        length = frame_length(buf[index : index + 4])
        if length:
            following = index + length
            if following + 4 > len(buf):
                return index  # a single complete frame is enough to start on
            if frame_length(buf[following : following + 4]):
                return index
        index += 1
    return None


def describe_stream(buf: bytes) -> Dict[str, Any]:
    """Validate *buf* as consecutive Layer III frames and describe the format.

    ``ok`` is false unless at least three consecutive frames parse. That is what
    distinguishes real audio from an HTML error page served as ``audio/mpeg`` -
    a failure mode this project has shipped before.
    """
    info: Dict[str, Any] = {"ok": False, "frames": 0, "errors": []}
    start = frame_boundary(buf)
    if start is None:
        info["errors"].append("no MPEG audio frame found")
        return info
    index = start
    frames = 0
    first: Optional[Tuple[int, int, int, int]] = None
    while index + 4 <= len(buf):
        length = frame_length(buf[index : index + 4])
        if not length or index + length > len(buf):
            break
        header = buf[index : index + 4]
        version = (header[1] >> 3) & 0x03
        bitrate_index = (header[2] >> 4) & 0x0F
        sample_index = (header[2] >> 2) & 0x03
        table = _BITRATES_V1_L3 if version == 3 else _BITRATES_V2_L3
        signature = (
            table[bitrate_index],
            _SAMPLE_RATES[version][sample_index],
            version,
            header[3] >> 6,
        )
        if first is None:
            first = signature
        elif (signature[1], signature[2], signature[3]) != (first[1], first[2], first[3]):
            # A bitrate change mid-stream is legal (VBR); version, sample rate
            # and channel mode are not.
            info["errors"].append("frame parameters changed mid-stream")
            break
        frames += 1
        index += length
    if first is not None:
        bitrate, sample_rate, version, channel = first
        info.update(
            bitrate_kbps=bitrate,
            sample_rate=sample_rate,
            mpeg_version={3: "1", 2: "2", 0: "2.5"}[version],
            channels=_CHANNEL_MODES[channel],
            layer="III",
        )
    info["frames"] = frames
    info["offset"] = start
    info["ok"] = frames >= 3
    if not info["ok"]:
        info["errors"].append(f"only {frames} consecutive frame(s)")
    return info


class IcyStripper:
    """Remove in-band ICY metadata from a stream that announced a grid.

    The probe asks upstream *not* to send metadata. If it does anyway (some
    relays ignore the request) the blocks must be removed before the bytes can
    be called audio: relaying them would corrupt the MP3 and make every case
    fail for a reason that has nothing to do with the radio.
    """

    def __init__(self, metaint: Optional[int]) -> None:
        self.metaint = metaint
        self._since = 0
        self._remaining = 0
        self.blocks = 0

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
            if self._since == self.metaint:
                length = data[index] * 16
                index += 1
                self.blocks += 1
                self._since = 0
                self._remaining = length
                continue
            take = min(self.metaint - self._since, len(data) - index)
            out += data[index : index + take]
            index += take
            self._since += take
        return bytes(out)


# ------------------------------------------------------------------ upstream
class Upstream:
    """One HTTP fetch of an audio stream, validated and described.

    ``http.client`` rather than ``urllib`` so the status-line version, the
    ordered headers and chunked transfer decoding are all explicit. Only
    ``http``/``https`` are accepted, redirects are bounded, and compression is
    refused rather than silently relayed.
    """

    MAX_REDIRECTS = 3

    def __init__(self, url: str, timeout: float = 15.0) -> None:
        self.url = url
        self.timeout = timeout
        self.connection: Optional[http.client.HTTPConnection] = None
        self.response: Optional[http.client.HTTPResponse] = None
        self.meta: Dict[str, Any] = {}
        self.metaint: Optional[int] = None

    def open(self) -> Dict[str, Any]:
        """Connect, validate the response and describe it. Raises on failure."""
        url = self.url
        original = url
        for _ in range(self.MAX_REDIRECTS + 1):
            parts = urllib.parse.urlsplit(url)
            if parts.scheme not in ("http", "https"):
                raise ValueError(f"unsupported scheme {parts.scheme!r}")
            if not parts.hostname:
                raise ValueError("upstream URL has no host")
            connection_class = (
                http.client.HTTPSConnection
                if parts.scheme == "https"
                else http.client.HTTPConnection
            )
            connection = connection_class(parts.hostname, parts.port, timeout=self.timeout)
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            connection.request(
                "GET",
                path,
                headers={
                    "User-Agent": UPSTREAM_AGENT,
                    "Accept": "*/*",
                    "Accept-Encoding": "identity",
                    # Ask for no in-stream metadata: the captured radio never
                    # requested it, and the primary matrix keeps it off.
                    "Icy-MetaData": "0",
                    "Connection": "close",
                },
            )
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("location")
                response.close()
                connection.close()
                if not location:
                    raise ValueError(f"HTTP {response.status} without a Location")
                url = urllib.parse.urljoin(url, location)
                continue
            if response.status != 200:
                raise ValueError(f"HTTP {response.status} {response.reason}")
            encoding = (response.getheader("content-encoding") or "identity").lower()
            if encoding not in ("identity", ""):
                raise ValueError(f"upstream used content-encoding {encoding!r}")
            self.connection = connection
            self.response = response
            self.url = url
            raw_metaint = response.getheader("icy-metaint")
            if raw_metaint and raw_metaint.isdigit():
                self.metaint = int(raw_metaint)
            self.meta = {
                "final_url": redact_url(url),
                "status": response.status,
                "http_version": {10: "1.0", 11: "1.1"}.get(response.version, "?"),
                "content_type": (response.getheader("content-type") or "").split(";")[0].strip(),
                "server": response.getheader("server"),
                "headers": [(name, value) for name, value in response.getheaders()],
                "icy_metaint": self.metaint,
                "redirected": url != original,
            }
            return self.meta
        raise ValueError("too many redirects")

    def read(self, size: int) -> bytes:
        if self.response is None:
            raise RuntimeError("upstream is not open")
        return self.response.read(size)

    def close(self) -> None:
        for closer in (self.response, self.connection):
            if closer is not None:
                with contextlib.suppress(Exception):
                    closer.close()


def redact_url(url: str) -> str:
    """Scheme, host, port and path only - no query, fragment or credentials."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or "?"
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<unparseable>"
    else:
        return f"{parts.scheme}://{host}{port}{parts.path}"


# -------------------------------------------------------------------- source
class Cursor:
    """One listener's read position in a shared ring buffer."""

    def __init__(self, source: Source, offset: int) -> None:
        self.source = source
        self.offset = offset
        self.overruns = 0
        self.starved_seconds = 0.0

    def read(self, limit: int, timeout: float) -> Optional[bytes]:
        """Up to *limit* bytes from the current position, waiting if needed.

        ``None`` means the source has ended and nothing is left; ``b""`` means
        this listener waited *timeout* and the producer is behind.
        """
        return self.source._read_cursor(self, limit, timeout)


class Source:
    """A warmed, validated audio buffer shared by every listener of one URL.

    A single producer thread owns the upstream connection; listeners read from
    a bounded ring by absolute offset. A listener that falls behind is skipped
    forward to the oldest byte still held (counted as an overrun) rather than
    being allowed to grow the buffer or slow anyone else down.
    """

    def __init__(
        self,
        name: str,
        url: str,
        *,
        prebuffer: int,
        max_buffer: int,
    ) -> None:
        self.name = name
        self.url = url
        self.prebuffer = max(prebuffer, 8192)
        self.max_buffer = max(max_buffer, self.prebuffer * 2)
        self.buffer = bytearray()
        self.base = 0
        self.ended = False
        self.error: Optional[str] = None
        self.meta: Dict[str, Any] = {}
        self.format: Dict[str, Any] = {}
        self.ready = threading.Event()
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.bytes_in = 0
        self.stripped_blocks = 0

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"src-{self.name}", daemon=True)
        self._thread.start()

    def wait_ready(self, timeout: float) -> bool:
        return self.ready.wait(timeout)

    @property
    def usable(self) -> bool:
        """Warmed *and* validated - the only state in which its cases can be tried.

        ``ready`` is also set when the producer gives up, so that waiters wake;
        it says "the decision is made", not "there is audio". An error page
        served as ``audio/mpeg`` fails validation the same way.
        """
        return self.ready.is_set() and self.error is None

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=5)

    # -- producer ----------------------------------------------------------
    def _run(self) -> None:
        upstream = Upstream(self.url)
        try:
            self.meta = upstream.open()
        except Exception as exc:  # noqa: BLE001 - reported, never raised at a listener
            self.error = f"{type(exc).__name__}: {exc}"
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
                    # A live station never ends, but a finite fixture (and a
                    # converter whose playlist ran out) does. Whatever valid
                    # audio arrived is still good: adopt it rather than
                    # discarding a short but perfectly playable stream.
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
                    excess = len(self.buffer) - self.max_buffer
                    if excess > 0:
                        del self.buffer[:excess]
                        self.base += excess
                    self._cond.notify_all()
            if not self.ready.is_set() and not self.error:
                self.error = "upstream produced no usable audio"
        except Exception as exc:  # noqa: BLE001 - reported, never raised at a listener
            self.error = f"{type(exc).__name__}: {exc}"
        finally:
            upstream.close()
            with self._cond:
                self.ended = True
                self.ready.set()
                self._cond.notify_all()

    def _adopt(self, pending: bytearray) -> bool:
        """Validate *pending* and publish it as this source's audio.

        Returns false when the bytes are not MPEG audio - which is what stops an
        HTML error page served as ``audio/mpeg`` from being relayed as if it
        were a stream.
        """
        self.format = describe_stream(bytes(pending))
        if not self.format.get("ok"):
            self.error = "upstream is not MPEG audio: " + "; ".join(
                self.format.get("errors") or ["unknown"]
            )
            return False
        start = int(self.format.get("offset") or 0)
        with self._cond:
            self.buffer = bytearray(pending[start:])
            self.base = 0
            self.ready.set()
            self._cond.notify_all()
        return True

    # -- consumer ----------------------------------------------------------
    def attach(self) -> Cursor:
        """A cursor at the oldest complete frame currently held."""
        with self._cond:
            offset = frame_boundary(bytes(self.buffer)) or 0
            return Cursor(self, self.base + offset)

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
        """A record safe to attach to a public issue."""
        return {
            "name": self.name,
            "url": redact_url(self.url),
            "ready": self.usable,
            "error": self.error,
            "format": self.format,
            "bytes_in": self.bytes_in,
            "icy_blocks_stripped": self.stripped_blocks,
            "buffered": len(self.buffer),
            "upstream": {key: value for key, value in self.meta.items() if key != "headers"},
            "upstream_headers": _safe_headers(self.meta.get("headers") or []),
        }


class ToneSource(Source):
    """A finite, locally generated MP3.

    A tone answers "can this radio play *any* stream from this machine" without
    the upstream's variability. It is generated once with the installed FFmpeg,
    so there is no new dependency and no audio file in the repository.
    """

    def __init__(self, name: str, path: pathlib.Path) -> None:
        super().__init__(name, f"file://{path}", prebuffer=8192, max_buffer=1 << 20)
        self.path = path

    def _run(self) -> None:
        try:
            data = self.path.read_bytes()
            start = frame_boundary(data) or 0
            data = data[start:]
            self.format = describe_stream(data)
            if not self.format.get("ok"):
                self.error = "generated tone is not MPEG audio"
                return
            with self._cond:
                self.buffer = bytearray(data)
                self.base = 0
                self.ready.set()
                self._cond.notify_all()
        finally:
            with self._cond:
                self.ended = True
                self.ready.set()
                self._cond.notify_all()


def _safe_headers(headers: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """Upstream headers minus anything that must not reach a public log."""
    drop = {"set-cookie", "authorization", "proxy-authorization", "www-authenticate", "cookie"}
    return [
        (name, value) for name, value in headers if name.lower() not in drop and len(value) <= 200
    ]


# ------------------------------------------------------------------- headers
def http_date() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")


#: The converter build whose header block the converter-style profile mirrors.
#: Used when ``pyproject.toml`` is absent (a bare single-file download), so the
#: diagnostic profile still claims the version it was frozen from rather than an
#: invented one. It is recorded in the bundle as ``version_source``.
DEV3_VERSION = "2.4.5.dev3+pr.icecast"


def probe_version() -> str:
    """The project version, read without importing the package.

    The probe runs from a checkout, often without the package installed, so the
    version comes from ``pyproject.toml``. A bare download has no manifest and
    falls back to the frozen dev3 marker, which is what this profile mirrors.
    """
    try:
        text = (pathlib.Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()
        for line in text.splitlines():
            if line.startswith("version = "):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return DEV3_VERSION


def probe_version_source() -> str:
    """Where :func:`probe_version` got its number, for the bundle."""
    manifest = pathlib.Path(__file__).resolve().parent.parent / "pyproject.toml"
    try:
        for line in manifest.read_text().splitlines():
            if line.startswith("version = "):
                return "pyproject"
    except OSError:
        return "frozen-dev3"
    return "frozen-dev3"


def probe_revision() -> str:
    """Short git revision of the checkout, or ``unknown`` for a bare download.

    Read from the git directory rather than by running git: the probe must work
    on a machine with no git installed, which is exactly the reporter's Pi.
    """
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


def build_converter_headers(
    *,
    content_type: str,
    label: str,
    bitrate_kbps: int,
    version: str = "1.0",
    extended: bool = True,
    legacy: bool = True,
    metaint: Optional[int] = None,
) -> bytes:
    """Profile D of the dev3 converter, with A/B/C available internally.

    Frozen from a raw request to the running converter, so any difference
    between this and the real service is a bug in the probe. ``legacy`` writes
    the ``icy-*`` fields with no space after the colon; ``extended`` adds
    ``icy-url``/``icy-genre``/``icy-pub``.
    """
    sep = b":" if legacy else b": "
    out = bytearray()
    out += f"HTTP/{version} 200 OK\r\n".encode()
    out += f"date: {http_date()}\r\n".encode()
    out += f"Server: HLS-Radio-Converter/{probe_version()}\r\n".encode()
    out += f"Content-Type: {content_type}\r\n".encode()
    out += b"Cache-Control: no-cache, no-store\r\n"
    out += f"Expires: {CONVERTER_EXPIRES}\r\n".encode()
    out += b"Pragma: no-cache\r\n"
    icy: List[Tuple[bytes, bytes]] = [
        (b"icy-name", label.encode("latin-1", "replace")),
        (b"icy-description", b"HLS Radio Converter"),
    ]
    if extended:
        icy += [
            (b"icy-url", CONVERTER_ICY_URL.encode()),
            (b"icy-genre", CONVERTER_ICY_GENRE.encode()),
            (b"icy-pub", b"0"),
        ]
    icy.append((b"icy-br", str(bitrate_kbps).encode()))
    if metaint:
        icy.append((b"icy-metaint", str(metaint).encode()))
    for key, value in icy:
        out += key + sep + value + b"\r\n"
    out += b"Connection: close\r\n\r\n"
    return bytes(out)


#: Upstream headers that must not be reproduced: framing, hop-by-hop,
#: credentials, and anything wrong for an EOF-delimited body.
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


def build_upstream_headers(
    meta: Dict[str, Any],
    *,
    version: Optional[str] = None,
    content_type: str = "audio/mpeg",
) -> bytes:
    """A header block shaped like the live upstream's own response.

    Names, order and values come from the actual response, minus fields that
    cannot be relayed honestly (framing, cookies, authentication). ``Date`` is
    regenerated. ``version`` overrides the status-line version.

    This is *upstream-style*, not byte-identical: ``http.client`` parses the
    headers and discards the original colon whitespace, so the spacing here is
    the ordinary ``name: value`` form.
    """
    status_version = version or str(meta.get("http_version") or "1.0")
    out = bytearray(f"HTTP/{status_version} 200 OK\r\n".encode())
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


# --------------------------------------------------------------------- cases
class Case:
    """One fixed endpoint: path, source, header profile and delivery shape."""

    def __init__(
        self,
        case_id: str,
        path: str,
        source_name: str,
        profile: str,
        *,
        header_source: Optional[str] = None,
        version: Optional[str] = None,
        delay: float = 0.0,
        body_delay: float = 0.0,
        optional: bool = False,
        note: str = "",
    ) -> None:
        self.case_id = case_id
        self.path = path
        self.source_name = source_name
        #: Which source's upstream response shapes the header block. S5 carries
        #: converter audio but must look like the known-good station, so the two
        #: are deliberately separate.
        self.header_source = header_source or source_name
        self.profile = profile
        self.version = version
        #: Seconds to wait before the combined header+burst write (S8).
        self.delay = delay
        #: Seconds to wait *after* the headers, before the burst (S9).
        self.body_delay = body_delay
        #: Secondary tests: useful, but not needed when the primary split is clear.
        self.optional = optional
        self.note = note

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.case_id,
            "path": self.path,
            "source": self.source_name,
            "header_source": self.header_source,
            "profile": self.profile,
            "version": self.version,
            "delay": self.delay,
            "body_delay": self.body_delay,
            "optional": self.optional,
            "note": self.note,
        }


class CaseStatus:
    """Whether one case can be served, and why not when it cannot.

    Audio and header reference are separate because they can come from
    different sources: S5 is converter audio behind SomaFM's header block, so
    a working converter is not enough if the header reference never arrived.
    """

    def __init__(
        self,
        *,
        audio_ready: bool,
        header_ready: bool,
        audio_reason: str = "",
        header_reason: str = "",
        frozen_header: bool = False,
    ) -> None:
        self.audio_ready = audio_ready
        self.header_ready = header_ready
        self.audio_reason = audio_reason
        self.header_reason = header_reason
        #: True when the header reference was captured earlier and its live
        #: source has since failed. Usable, but it must be stated in the log.
        self.frozen_header = frozen_header

    @property
    def available(self) -> bool:
        return self.audio_ready and self.header_ready

    @property
    def reason(self) -> str:
        parts = []
        if not self.audio_ready:
            parts.append("audio: " + (self.audio_reason or "not ready"))
        if not self.header_ready:
            parts.append("headers: " + (self.header_reason or "no upstream reference"))
        return "; ".join(parts)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "available": self.available,
            "audio_ready": self.audio_ready,
            "header_ready": self.header_ready,
            "audio_reason": self.audio_reason,
            "header_reason": self.header_reason,
            "frozen_header": self.frozen_header,
            "reason": self.reason,
        }


def case_status(case: Case, sources: Dict[str, Source]) -> CaseStatus:
    """One readiness rule, used by the banner, /status, HEAD and GET alike."""
    audio = sources.get(case.source_name)
    audio_ready = audio is not None and audio.usable
    audio_reason = (
        "" if audio_ready else str((audio.error if audio is not None else None) or "not configured")
    )
    if case.profile != "upstream":
        # Converter-style cases need only their own audio.
        return CaseStatus(audio_ready=audio_ready, header_ready=True, audio_reason=audio_reason)

    header = sources.get(case.header_source)
    captured = bool(header is not None and header.meta.get("headers"))
    header_ready = captured
    frozen = captured and not (header is not None and header.usable)
    header_reason = ""
    if not captured:
        header_reason = str(
            (header.error if header is not None else None) or "no upstream reference"
        )
    return CaseStatus(
        audio_ready=audio_ready,
        header_ready=header_ready,
        audio_reason=audio_reason,
        header_reason=header_reason,
        frozen_header=frozen,
    )


def build_cases() -> List[Case]:
    return [
        Case(
            "S1", "/soma.mp3", "soma", "upstream", note="known-good station, upstream-style headers"
        ),
        Case(
            "S2", "/converter.mp3", "soma", "converter", note="same audio, dev3 profile D headers"
        ),
        Case("S3", "/soma", "soma", "upstream", note="S1 without the .mp3 suffix"),
        Case(
            "S4",
            "/converter11.mp3",
            "soma",
            "converter",
            version="1.1",
            note="S2 with an HTTP/1.1 status line",
        ),
        Case(
            "S5",
            "/bbc.mp3",
            "bbc",
            "upstream",
            header_source="soma",
            note="converter audio, known-good-style headers",
        ),
        Case("S6", "/bbc-converter.mp3", "bbc", "converter", note="converter audio, dev3 headers"),
        Case(
            "S7",
            "/tone.mp3",
            "tone",
            "upstream",
            header_source="soma",
            optional=True,
            note="locally generated clean MP3",
        ),
        Case(
            "S8",
            "/soma-delay.mp3",
            "soma",
            "upstream",
            delay=0.25,
            optional=True,
            note="S1 plus 250 ms before the response",
        ),
        Case(
            "S9",
            "/soma-body-delay.mp3",
            "soma",
            "upstream",
            body_delay=0.25,
            optional=True,
            note="S1, but 250 ms between headers and first audio",
        ),
    ]


# ------------------------------------------------------------------- logging
class Session:
    """One diagnostic run: JSONL attempts, a console log and an archive."""

    def __init__(self, root: pathlib.Path, *, echo: bool = True) -> None:
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.directory = root / stamp
        self.directory.mkdir(parents=True, exist_ok=True)
        self.jsonl = self.directory / "attempts.jsonl"
        self.console_path = self.directory / "console.log"
        self._lock = threading.Lock()
        self._echo = echo
        self._console = self.console_path.open("a", encoding="utf-8")
        self.started = time.monotonic()
        #: Terminal stream attempts per case. One connection produces several
        #: records (start, then exactly one terminal), so counting every record
        #: would double-count a normal attempt.
        self.counts: Dict[str, int] = collections.Counter()
        #: Preflights, infrastructure failures and status requests, kept apart so
        #: a HEAD or a 503 can never be read as a failed playback attempt.
        self.other_counts: Dict[str, Dict[str, int]] = {
            "preflight": collections.Counter(),
            "infrastructure": collections.Counter(),
            "status": collections.Counter(),
        }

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
        """Append one JSONL record.

        ``count`` is set only by the single terminal path of a request, so the
        summary counts attempts rather than log lines.
        """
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

    def counted(self) -> Dict[str, Any]:
        return {
            "attempts": dict(sorted(self.counts.items())),
            **{kind: dict(sorted(counter.items())) for kind, counter in self.other_counts.items()},
        }

    def archive(self, extra: List[pathlib.Path]) -> pathlib.Path:
        target = self.directory / "relay-probe-results.tar.gz"
        captures = sorted(self.directory.glob("*.pcap*"))
        with tarfile.open(target, "w:gz") as tar:
            for path in [self.jsonl, self.console_path, *extra, *captures]:
                if path.exists():
                    tar.add(path, arcname=path.name)
        return target

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._console.close()


# -------------------------------------------------------------------- server
class ProbeServer:
    """The HTTP server: fixed paths, one profile each, EOF-delimited bodies."""

    MAX_HEADER = 8192
    BURST = 16 * 1024
    MAX_CONNECTIONS = 16

    def __init__(
        self,
        *,
        cases: Dict[str, Case],
        sources: Dict[str, Source],
        session: Session,
        label: str,
        bitrate_kbps: int,
        burst: int = BURST,
        allow_radio: Optional[str] = None,
    ) -> None:
        self.cases = cases
        self.sources = sources
        self.session = session
        self.label = label
        self.bitrate_kbps = bitrate_kbps
        self.burst = burst
        self.allow_radio = allow_radio
        self._stopping = threading.Event()
        self._active = 0
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(self.MAX_CONNECTIONS)
        #: Live handlers, so shutdown can close their sockets and wait for their
        #: terminal records instead of archiving a moving target.
        self._handlers: Dict[int, Tuple[socket.socket, str]] = {}
        self._handlers_done = threading.Event()
        self._handlers_done.set()

    # -- lifecycle ---------------------------------------------------------
    def stop(self) -> None:
        """Stop accepting and make live handlers finish their final record.

        Sockets are shut down rather than closed so a handler blocked in
        ``send`` or ``recv`` returns, writes its terminal record, and closes.
        """
        self._stopping.set()
        with self._lock:
            live = list(self._handlers.values())
        for conn, _ in live:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)

    def wait_idle(self, timeout: float = 5.0) -> List[str]:
        """Wait for handlers to finish; return the identifiers that did not."""
        self._handlers_done.wait(timeout)
        with self._lock:
            return [connection_id for _, connection_id in self._handlers.values()]

    # -- request handling --------------------------------------------------
    def handle(self, conn: socket.socket, addr: Tuple[str, int]) -> None:
        connection_id = f"{addr[0]}:{addr[1]}"
        slot = self._slots.acquire(blocking=False)
        if not slot:
            # Bounded concurrency: a reconnecting radio must not exhaust the
            # process or make the timing of another case meaningless.
            with contextlib.suppress(OSError):
                conn.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n"
                    b"Retry-After: 5\r\nConnection: close\r\n\r\n"
                )
            self.session.log(f"[{connection_id}] refused: {self.MAX_CONNECTIONS} connections busy")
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
        request_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
        record: Dict[str, Any] = {
            "connection": connection_id,
            "peer": addr[0],
            "active": active,
            "request_utc": request_utc,
        }
        try:
            request = self._read_request(conn)
            if request is None:
                record.update(event="bad-request")
                self.session.record(record, count="infrastructure", key="bad-request")
                return
            method, target, version, headers = request
            path = urllib.parse.urlsplit(target).path
            record.update(
                method=method,
                path=path,
                http_version=version,
                user_agent=_clean(headers.get("user-agent", ""), 48),
                request_headers={
                    key: _clean(headers[key], 80)
                    for key in ("accept", "host", "connection", "range", "icy-metadata")
                    if key in headers
                },
            )
            if path in ("/", "/status"):
                conn.sendall(self._status_page(version))
                record.update(event="status-page")
                self.session.record(record, count="status", key="status")
                return
            case = self.cases.get(path)
            if case is None:
                record.update(event="not-found")
                conn.sendall(
                    b"HTTP/1.1 404 Not Found\r\nContent-Length: 10\r\n"
                    b"Connection: close\r\n\r\nnot found\n"
                )
                self.session.log(f"[{connection_id}] {path} -> 404")
                self.session.record(record, count="infrastructure", key="not-found")
                return
            if self.allow_radio and addr[0] != self.allow_radio:
                conn.sendall(
                    b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
                record.update(event="refused", case=case.case_id, reason="not the allowed radio")
                self.session.log(f"[{connection_id}] refused {addr[0]} (allowlist)")
                self.session.record(record, count="infrastructure", key="refused")
                return
            if method == "HEAD":
                # A HEAD is a preflight, not a playback attempt: no audio, and
                # it is recorded separately so it cannot look like a failure.
                status = case_status(case, self.sources)
                if not status.available:
                    conn.sendall(self._unavailable_response(status))
                    record.update(event="head-unavailable", case=case.case_id, reason=status.reason)
                    self.session.log(f"[{connection_id}] HEAD {case.path} -> 503 (preflight)")
                    self.session.record(record, count="preflight", key=case.case_id)
                    return
                conn.sendall(self._head_response(case, version))
                record.update(event="head", case=case.case_id)
                self.session.log(f"[{connection_id}] HEAD {case.path} (preflight, no audio)")
                self.session.record(record, count="preflight", key=case.case_id)
                return
            if method != "GET":
                conn.sendall(
                    b"HTTP/1.1 405 Method Not Allowed\r\nAllow: GET\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                record.update(event="method-not-allowed", case=case.case_id)
                self.session.log(f"[{connection_id}] {method} {path} -> 405")
                self.session.record(record, count="infrastructure", key="method-not-allowed")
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

    def _read_request(self, conn: socket.socket) -> Optional[Tuple[str, str, str, Dict[str, str]]]:
        conn.settimeout(10.0)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(1024)
            if not chunk:
                return None
            data += chunk
            if len(data) > self.MAX_HEADER:
                conn.sendall(
                    b"HTTP/1.1 431 Request Header Fields Too Large\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                return None
        head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1", "replace")
        lines = head.split("\r\n")
        parts = lines[0].split()
        if len(parts) < 3:
            return None
        headers: Dict[str, str] = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        return parts[0].upper(), parts[1], parts[2], headers

    def _head_response(self, case: Case, request_version: str) -> bytes:
        block = self._headers_for(case, request_version)
        return block.replace(b"\r\n\r\n", b"\r\nContent-Length: 0\r\n\r\n", 1)

    def _unavailable_response(self, status: CaseStatus) -> bytes:
        body = f"case unavailable: {status.reason}\n".encode("latin-1", "replace")
        return (
            b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: text/plain\r\n"
            + f"Content-Length: {len(body)}\r\n".encode()
            + b"Retry-After: 10\r\nConnection: close\r\n\r\n"
            + body
        )

    def _headers_for(self, case: Case, request_version: str) -> bytes:
        header_source = self.sources[case.header_source]
        content_type = self._content_type(self.sources[case.source_name])
        if case.profile == "upstream":
            return build_upstream_headers(
                header_source.meta, version=case.version, content_type=content_type
            )
        return build_converter_headers(
            content_type=content_type,
            label=self.label,
            bitrate_kbps=self.bitrate_kbps,
            version=case.version or "1.0",
        )

    def _content_type(self, source: Source) -> str:
        upstream = str(source.meta.get("content_type") or "")
        if upstream.startswith("audio/"):
            return upstream
        return "audio/mpeg"

    def _delivery_rate(self, source: Source) -> Tuple[int, str]:
        """Audio bytes per second to pace at, and where that number came from."""
        measured = source.format.get("bitrate_kbps")
        if isinstance(measured, int) and measured > 0:
            return measured * 1000 // 8, "measured-frame-header"
        return self.bitrate_kbps * 1000 // 8, "configured"

    def _take_burst(self, cursor: Cursor, wanted: int) -> Tuple[bytes, bool]:
        """Collect the baseline burst; false when the source could not supply it."""
        burst = b""
        deadline = time.monotonic() + 5.0
        while len(burst) < wanted and time.monotonic() < deadline:
            chunk = cursor.read(wanted - len(burst), timeout=2.0)
            if chunk is None:
                break
            burst += chunk
        return burst, len(burst) >= wanted

    def _sleep(self, seconds: float) -> None:
        """Shutdown-aware sleep for the deliberate delay cases."""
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
        """Serve one live case, ending in exactly one terminal record.

        Bytes are counted as *accepted by the local socket*, never as received,
        decoded or played by the radio: one application write can span several
        TCP segments, and only a capture can show ACKs and reset direction.
        """
        status = case_status(case, self.sources)
        source = self.sources[case.source_name]
        record.update(
            case=case.case_id,
            profile=case.profile,
            source=case.source_name,
            header_source=case.header_source,
            audio_ready=status.audio_ready,
            header_ready=status.header_ready,
            request_version=request_version,
            format=source.format,
            delivery_policy="cbr-paced",
        )
        if not status.available:
            conn.sendall(self._unavailable_response(status))
            record.update(event="unavailable", infrastructure=True, reason=status.reason)
            self.session.log(f"[{case.case_id}] {case.path} -> 503 ({status.reason})")
            self.session.record(record, count="infrastructure", key=case.case_id)
            return
        if status.frozen_header:
            # The audio source is fine but the header reference's live source
            # has failed since it was captured. Say so: the trial is still
            # valid, but it is not a live SomaFM header sample.
            record["frozen_header_reference"] = True
            self.session.log(
                f"[{case.case_id}] header reference frozen: "
                f"{case.header_source} no longer live, headers captured earlier"
            )

        headers = self._headers_for(case, request_version)
        cursor = source.attach()
        burst, complete = self._take_burst(cursor, self.burst)
        if not complete:
            # Never commit a 200 with no (or a token) body: that is exactly the
            # shape that made this project's earlier failures unreadable.
            reason = (
                "source ended before a full burst"
                if source.ended
                else "source produced less than one burst"
            )
            body = b"insufficient source audio for a baseline trial\n"
            conn.sendall(
                b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: text/plain\r\n"
                + f"Content-Length: {len(body)}\r\n".encode()
                + b"Retry-After: 10\r\nConnection: close\r\n\r\n"
                + body
            )
            record.update(
                event="insufficient-audio",
                infrastructure=True,
                reason=reason,
                burst_bytes=len(burst),
                burst_wanted=self.burst,
            )
            self.session.log(
                f"[{case.case_id}] {case.path} -> 503 ({reason}: {len(burst)}/{self.burst} bytes)"
            )
            self.session.record(record, count="infrastructure", key=case.case_id)
            return

        rate_bps, rate_source = self._delivery_rate(source)
        record.update(
            header_bytes=len(headers),
            header_block=headers.decode("latin-1").replace("\r\n", " | "),
            burst_bytes=len(burst),
            burst_wanted=self.burst,
            buffer_offset=cursor.offset,
            rate_bps=rate_bps,
            rate_source=rate_source,
            delay_s=case.delay or None,
            body_delay_s=case.body_delay or None,
        )

        # The start is recorded *before* the first write, so a reset during that
        # write still leaves the case ID, request and exact headers behind.
        record.update(
            event="stream-start",
            time_to_headers_ms=round((time.monotonic() - started) * 1000, 2),
        )
        self.session.record(dict(record))

        terminal: Dict[str, Any] = {}
        reason = "internal-error"
        # One authority for accepted bytes: the initial write, every body write
        # and the partial count carried by a failure all pass through it, so a
        # long clean stream cannot end up reporting only its burst.
        totals = ByteTotals()
        header_bytes = len(headers)
        try:
            if case.delay:
                # S8: delay the whole response, headers included.
                self._sleep(case.delay)
            if case.body_delay:
                # S9: headers now, no body byte before the delay expires.
                write_at = time.monotonic()
                totals.record(_send_all(conn, headers), header_bytes=header_bytes)
                record["first_header_write_ms"] = round((write_at - started) * 1000, 2)
                self._sleep(case.body_delay)
                write_at = time.monotonic()
                totals.record(_send_all(conn, burst), header_bytes=header_bytes)
                record["first_audio_write_ms"] = round((write_at - started) * 1000, 2)
            else:
                write_at = time.monotonic()
                totals.record(_send_all(conn, headers + burst), header_bytes=header_bytes)
                # One application write: the header and audio attempt times are
                # the same instant by construction, and recorded as such.
                record["first_header_write_ms"] = round((write_at - started) * 1000, 2)
                record["first_audio_write_ms"] = record["first_header_write_ms"]
            record.update(
                headers_accepted=totals.headers_accepted,
                audio_accepted=totals.audio_accepted,
                write_complete_ms=round((time.monotonic() - started) * 1000, 2),
            )
            self.session.log(
                f"[{case.case_id}] {case.path} ua={record.get('user_agent') or '-'} "
                f"hdr={totals.headers_accepted}B audio={totals.audio_accepted}B "
                f"in {record['first_audio_write_ms']:.1f}ms"
            )
            reason = self._stream_body(
                conn,
                case,
                cursor,
                burst=burst,
                rate_bps=rate_bps,
                record=record,
                totals=totals,
                header_bytes=header_bytes,
            )
        except SocketFailure as exc:
            # A local shutdown closes the socket under the handler, so the write
            # fails with a socket error that is ours, not the radio's.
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
        except Exception as exc:  # noqa: BLE001 - recorded, never raised outward
            reason = "internal-error"
            terminal.update({"exception": type(exc).__name__, "message": _clean(str(exc), 120)})
            self.session.log(f"[{case.case_id}] internal error: {type(exc).__name__}: {exc}")
        finally:
            failure = dict(terminal)
            final = dict(record)
            final.update(failure)
            final.update(
                event="stream-end",
                terminal_reason=reason,
                headers_accepted=totals.headers_accepted,
                audio_accepted=totals.audio_accepted,
                bytes_accepted=totals.total,
                duration_s=round(time.monotonic() - started, 3),
                overruns=cursor.overruns,
                starved_s=round(cursor.starved_seconds, 3),
            )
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
        record: Dict[str, Any],
        totals: ByteTotals,
        header_bytes: int,
    ) -> str:
        """Paced delivery after the burst. Returns the terminal reason.

        The burst is already on the wire, so the pacer's clock starts when it
        completes and only post-burst audio is charged to it. A small slice is
        sent at each cumulative deadline, which is what a live 128 kbit/s
        station looks like; charging the burst here instead would delay the
        first slice by a full second and drain the radio's buffer.
        """
        pacer = Pacer(rate_bps)
        pacer.begin()
        seen_overruns = cursor.overruns
        resync = False
        carry = b""
        skipped = 0
        discontinuities = 0
        delivered = 0
        last_log = time.monotonic()
        # Present from the start, so a failure during the first slice still
        # leaves a complete, comparable record.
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
            # Compare the *change* in the overrun counter. Treating the
            # cumulative value as a fresh discontinuity would keep discarding
            # valid audio after a single skip.
            if cursor.overruns > seen_overruns:
                seen_overruns = cursor.overruns
                resync = True
            if resync:
                # The ring may resume mid-frame. Realign to a frame boundary,
                # carrying the last few bytes so a header split across two reads
                # is still found, and record the discontinuity once.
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
            totals.record(_send_all(conn, chunk), header_bytes=header_bytes)
            pacer.charge(len(chunk))
            delivered += len(chunk)
            # Published as it changes: a socket failure unwinds through the
            # caller's finalisation, which must not lose the discontinuity data.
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

    def _status_page(self, version: str) -> bytes:
        status_version = "1.1" if version.endswith("1.1") else "1.0"
        lines = [
            "relay-probe - local diagnostic relay. Not part of the converter.",
            "",
            "case  path                   source  audio  header  profile      note",
        ]
        for case in self.cases.values():
            status = case_status(case, self.sources)
            audio = "yes" if status.audio_ready else "NO"
            header = (
                "n/a" if case.profile != "upstream" else ("yes" if status.header_ready else "NO")
            )
            lines.append(
                f"{case.case_id:<5} {case.path:<22} {case.source_name:<7} {audio:<6} "
                f"{header:<7} {case.profile:<12} {case.note}"
            )
        unavailable = [
            (case, case_status(case, self.sources))
            for case in self.cases.values()
            if not case_status(case, self.sources).available
        ]
        if unavailable:
            lines += ["", "unavailable in this session (503, not a radio result):"]
            for case, status in unavailable:
                lines.append(f"  {case.case_id}  {status.reason}")
        lines += [
            "",
            "A connection, an elapsed time or a byte count is not proof that the",
            "radio decoded or played audio. Only a filled-in results.txt says that.",
        ]
        body = "\n".join(lines) + "\n"
        return (
            f"HTTP/{status_version} 200 OK\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n" + body
        ).encode()


class ByteTotals:
    """The one authority for bytes accepted by this listener's socket.

    A combined header+body write allocates its accepted prefix to headers
    first, then to audio; every later body write is entirely audio. Each
    accepted byte is counted exactly once, whether the write completed, failed
    part-way, or ended at EOF or shutdown. "Accepted" means the local socket API
    took the bytes - not that TCP acknowledged them, and not that the radio
    decoded or played anything.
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


class Pacer:
    """Monotonic post-burst schedule, measured in audio bytes, not wall clock.

    The initial burst is deliberately immediate. Its audio is *already
    delivered*, so charging it to this clock would schedule the next write a
    full burst-duration later and drain a radio's buffer - manufacturing the
    very failure a diagnostic is trying to observe. Only post-burst bytes count
    here; totals live in :class:`ByteTotals`.

    Slices are small (a fraction of a second of audio) so delivery looks like a
    live station rather than a series of 16 KiB bursts. If the schedule falls
    more than ``MAX_LAG`` behind - a starved source or a long blocking write -
    it is rebased instead of catching up at LAN speed.
    """

    #: Longest allowed catch-up. Anything beyond this is dropped, not dumped.
    MAX_LAG = 1.0

    def __init__(
        self,
        rate_bps: int,
        *,
        slice_seconds: float = 0.2,
        now: Optional[Callable[[], float]] = None,
    ) -> None:
        self.rate_bps = max(1, rate_bps)
        self.slice_bytes = max(1, int(self.rate_bps * slice_seconds))
        self._now = now or time.monotonic
        self._start: Optional[float] = None
        self._delivered = 0
        self.rebases = 0

    def begin(self) -> None:
        self._start = self._now()
        self._delivered = 0

    def deadline(self, size: int) -> float:
        """When the slice that takes the total to ``_delivered + size`` is due."""
        start = self._start if self._start is not None else self._now()
        return start + (self._delivered + size) / self.rate_bps

    def charge(self, size: int) -> None:
        self._delivered += size

    def wait(self, size: int, stopping: threading.Event) -> None:
        """Wait for the slice's deadline, rebasing rather than catching up."""
        target = self.deadline(size)
        while not stopping.is_set():
            now = self._now()
            if now >= target:
                break
            stopping.wait(min(target - now, 0.25))
        now = self._now()
        if now - target > self.MAX_LAG:
            # Rebase so this slice is delivered now and the next one is a full
            # interval away, instead of dumping the backlog at LAN speed.
            self._start = now - self._delivered / self.rate_bps
            self.rebases += 1


class SocketFailure(Exception):
    """A terminal socket error: the response body cannot be completed.

    Carries how much the local socket accepted before the failure, because a
    partial burst is the normal shape of a radio that resets, and the caller
    must account for those bytes rather than assume the write succeeded.
    """

    def __init__(self, reason: str, written: int, error: Optional[BaseException] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.written = written
        self.error = error

    def detail(self) -> Dict[str, Any]:
        """Bounded, safe fields for the JSONL record."""
        if self.error is None:
            return {"reason": self.reason}
        return {
            "reason": self.reason,
            "exception": type(self.error).__name__,
            "errno": getattr(self.error, "errno", None),
            "message": _clean(str(self.error), 120),
        }


def _send_all(conn: socket.socket, data: bytes) -> int:
    """Send *data* or raise :class:`SocketFailure` with the accepted count.

    ``sendall`` cannot report partial progress when it raises, and a radio that
    resets mid-burst is the normal case here, so the count is accumulated per
    successful ``send``. A short write is never reported as success: a dead
    listener must not keep consuming a live source.
    """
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


def _clean(value: str, limit: int) -> str:
    """Bounded, single-line, printable - safe for a public log."""
    text = "".join(ch for ch in value if ch >= " " and ch != "\x7f")
    return text.strip()[:limit]


# ---------------------------------------------------------------------- tone
def generate_tone(directory: pathlib.Path, seconds: int = 120) -> Optional[pathlib.Path]:
    """A clean CBR MP3 tone, or ``None`` when FFmpeg is unavailable."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    target = directory / "tone.mp3"
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=44100:duration={seconds}",
        "-ac",
        "2",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "128k",
        "-write_xing",
        "0",
        "-id3v2_version",
        "0",
        str(target),
    ]
    try:
        subprocess.run(  # noqa: S603 - argv list, no shell, ffmpeg from PATH
            command, check=True, timeout=180, capture_output=True
        )
    except (subprocess.SubprocessError, OSError):
        return None
    return target if target.exists() else None


# ----------------------------------------------------------------------- CLI
def advertisable(cases: Dict[str, Case], sources: Dict[str, Source]) -> List[Case]:
    """The cases worth printing: audio *and* header reference ready.

    A case whose source failed is still served, so a stale URL answers ``503``
    with a reason instead of ``404``, but it is not advertised - a reporter
    should never be invited to test something that cannot work, because the
    failure would be recorded as if the radio had rejected it.
    """
    return [case for case in cases.values() if case_status(case, sources).available]


def detect_addresses() -> List[str]:
    """Best-effort LAN addresses, so the printed URLs are usable."""
    found: List[str] = []
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = str(info[4][0])
            if not address.startswith("127.") and address not in found:
                found.append(address)
    if not found:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        with contextlib.suppress(OSError):
            probe.connect(("192.0.2.1", 9))  # no packet is sent
            address = probe.getsockname()[0]
            if not address.startswith("127."):
                found.append(address)
        probe.close()
    return found


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Local diagnostic relay: isolate HTTP, URL and audio variables.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8124)
    parser.add_argument("--upstream", default=DEFAULT_UPSTREAM, help="the known-good station")
    parser.add_argument(
        "--converter-url",
        default=DEFAULT_CONVERTER_URL,
        help="the running converter's MP3 stream, used by S5/S6",
    )
    parser.add_argument("--no-converter", action="store_true", help="skip S5/S6")
    parser.add_argument("--no-tone", action="store_true", help="skip S7")
    parser.add_argument("--label", default=DEFAULT_LABEL, help="icy-name for converter-style cases")
    parser.add_argument("--bitrate", type=int, default=128, help="icy-br to advertise")
    parser.add_argument(
        "--prebuffer", type=int, default=64 * 1024, help="audio buffered before ready"
    )
    parser.add_argument("--max-buffer", type=int, default=256 * 1024, help="ring buffer ceiling")
    parser.add_argument("--burst", type=int, default=ProbeServer.BURST, help="initial audio burst")
    parser.add_argument("--ready-timeout", type=float, default=30.0)
    parser.add_argument("--radio-ip", help="only serve this client address")
    parser.add_argument(
        "--results-dir", default="relay-probe-results", help="where the session bundle is written"
    )
    parser.add_argument("--quiet", action="store_true", help="write logs to the bundle only")
    return parser


def _write_questionnaire(
    session: Session, cases: List[Case], sources: Dict[str, Source]
) -> pathlib.Path:
    """The form the reporter fills in *while* testing, not inside the archive.

    Written before the first URL is printed so it can be edited in place; the
    archive picks up the edited copy at shutdown. Asking someone to edit a file
    that is already inside a finished archive loses their answers.
    """
    available = [case for case in cases if case_status(case, sources).available]
    missing = [case for case in cases if case not in available]
    lines = [
        "relay-probe results - fill this in as you go, then send it with the archive.",
        "",
        "For each case mark one:",
        "  plays (audible) / fails / skipped / invalid (infrastructure)",
        "Add an approximate duration only when you actually heard sound.",
        "",
        "Available cases:",
        "",
    ]
    for case in available:
        kind = "optional" if case.optional else "primary "
        lines.append(f"{case.case_id}  {kind}  {case.path:<24} ______________________")
    if missing:
        lines += [
            "",
            "Not available in this session (do not test these; the probe will",
            "answer 503 and it is not a radio result):",
            "",
        ]
        for case in missing:
            reason = case_status(case, sources).reason
            lines.append(f"{case.case_id}  {case.path:<24} unavailable: {reason}")
    lines += [
        "",
        "Direct SomaFM on the radio (the known-good control): plays / fails / not tried",
        "  ",
        "Your own converter URL on the radio (same as before this test): plays / fails / not tried",
        "  ",
        "Did Airable even reach the probe? (yes / no / unsure): ",
        "Radio model and firmware, if you know it: ",
        "Did you make a tcpdump capture? (the .pcap is added to the archive): ",
        "",
        "Anything else you noticed (when it stopped, what the display said):",
        "",
    ]
    path = session.directory / "results.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_summary(session: Session, cases: List[Case], sources: Dict[str, Source]) -> pathlib.Path:
    """Counts that cannot be mistaken for audible playback."""
    summary = session.directory / "summary.txt"
    lines = [
        "relay-probe summary",
        "",
        "These are server-side observations only. A connection, an elapsed time",
        "or a byte count is not evidence that the radio decoded or played audio.",
        "",
        "terminal stream attempts (one per connection):",
        json.dumps(dict(sorted(session.counts.items())), indent=2),
        "",
        "preflights (HEAD), never counted as playback:",
        json.dumps(dict(sorted(session.other_counts["preflight"].items())), indent=2),
        "",
        "infrastructure failures (503, 404, refused, errors):",
        json.dumps(dict(sorted(session.other_counts["infrastructure"].items())), indent=2),
        "",
        "status page requests:",
        json.dumps(dict(sorted(session.other_counts["status"].items())), indent=2),
        "",
        "case readiness at shutdown:",
    ]
    for case in cases:
        status = case_status(case, sources)
        lines.append(
            f"  {case.case_id} {case.path:<24} "
            f"{'available' if status.available else 'unavailable: ' + status.reason}"
        )
    summary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


def _print_matrix(
    args: argparse.Namespace,
    cases: List[Case],
    sources: Dict[str, Source],
    session: Session,
    addresses: List[str],
) -> None:
    """Print exactly what to type, split into primary and optional tests."""
    ready = [case for case in cases if case_status(case, sources).available]
    primary = [case for case in ready if not case.optional]
    optional = [case for case in ready if case.optional]
    missing = [case for case in cases if case not in ready]

    print("\nReady. Add these to Airable, one station each.\n")
    print("  Primary cases - test these first, in this order:")
    for case in primary:
        print(f"    {case.case_id}  http://{addresses[0]}:{args.port}{case.path}")
    if optional:
        print("\n  Optional follow-ups - only if a primary case already plays,")
        print("  or if the primary results are ambiguous:")
        for case in optional:
            print(f"    {case.case_id}  http://{addresses[0]}:{args.port}{case.path}")
    if missing:
        print("\n  Not available in this session (the probe answers 503; not a radio result):")
        for case in missing:
            print(f"    {case.case_id}  {case.path:<24} {case_status(case, sources).reason}")
    if len(addresses) > 1:
        print("\n  This machine has several addresses; the radio must use one on the same LAN:")
        for address in addresses:
            print(f"    http://{address}:{args.port}/")
    print(f"\n  status page: http://{addresses[0]}:{args.port}/status")
    print(f"  questionnaire: {session.directory / 'results.txt'} (fill it in as you go)")

    radio = args.radio_ip or "RADIO_IP"
    if sys.platform.startswith("linux"):
        capture = (
            f"  sudo tcpdump -ni any -s 0 -w '{session.directory / 'radio.pcap'}' "
            f"'host {radio} and (tcp port {args.port} or tcp port 8123)'"
        )
    else:
        capture = (
            f"  sudo tcpdump -ni en0 -s 0 -w '{session.directory / 'radio.pcap'}' "
            f"'host {radio} and (tcp port {args.port} or tcp port 8123)'"
        )
    print("\nOptional packet capture, in a second terminal (tcpdump needs root):")
    print(capture)
    print("  Replace RADIO_IP with the radio's address. Not required, and nothing")
    print("  breaks without it. It captures this port and the converter's, nothing")
    print("  else. It contains the radio's requests, this machine's IP and some")
    print("  audio, so check it before attaching it to a public issue.")
    print("  Stop the capture (Ctrl+C in its terminal) BEFORE stopping the probe,")
    print("  so the complete file is included in the archive.")
    if args.radio_ip:
        print(f"\n  Only {args.radio_ip} may fetch a case (HEAD or GET); the status")
        print("  page and 404s are not restricted, so you can check the probe yourself.\n")
    else:
        print("\n  Any device on this LAN may fetch a case; the status page and 404s are")
        print("  not restricted. Pass --radio-ip to accept only the radio.\n")
    print("Stop the probe with Ctrl+C; a results archive is written on exit.\n", flush=True)


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    root = pathlib.Path(args.results_dir).expanduser().resolve()
    session = Session(root, echo=not args.quiet)
    all_cases = build_cases()
    cases = {case.path: case for case in all_cases}
    sources: Dict[str, Source] = {}
    archive: Optional[pathlib.Path] = None

    print(
        "\nrelay-probe is an unauthenticated local diagnostic. Do not expose it to the internet.\n",
        flush=True,
    )
    session.log(f"results: {session.directory}")
    session.record(
        {
            "event": "session",
            "revision": probe_revision(),
            "version": probe_version(),
            "version_source": probe_version_source(),
            "options": {
                key: value
                for key, value in vars(args).items()
                if key not in {"quiet"} and not (key.endswith("url") and value)
            },
            "upstream": redact_url(args.upstream),
            "converter_url": redact_url(args.converter_url),
            "python": sys.version.split()[0],
            "platform": sys.platform,
        }
    )
    try:
        with tempfile.TemporaryDirectory(prefix="relay-probe-") as temp:
            tempdir = pathlib.Path(temp)
            if args.no_tone:
                cases.pop("/tone.mp3", None)
            else:
                tone = generate_tone(tempdir)
                if tone is None:
                    session.log("S7 tone: skipped (ffmpeg not available)")
                    cases.pop("/tone.mp3", None)
                else:
                    sources["tone"] = ToneSource("tone", tone)

            sources["soma"] = Source(
                "soma", args.upstream, prebuffer=args.prebuffer, max_buffer=args.max_buffer
            )
            if args.no_converter:
                cases.pop("/bbc.mp3", None)
                cases.pop("/bbc-converter.mp3", None)
            else:
                sources["bbc"] = Source(
                    "bbc", args.converter_url, prebuffer=args.prebuffer, max_buffer=args.max_buffer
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
                        f"{len(source.buffer) // 1024} KiB buffered"
                    )
                session.record({"event": "source", **source.summary()})

            # Written before any URL is printed: the reporter edits it in place
            # and the archive picks up the edited copy.
            _write_questionnaire(session, list(cases.values()), sources)

            if not advertisable(cases, sources):
                session.log("no usable case: check the upstream and converter URLs")
                print(
                    "\nNo case can be served: every source failed to warm.\n"
                    f"The reasons are in {session.directory / 'console.log'}; the archive\n"
                    "still contains the source errors, which is what to send.\n",
                    flush=True,
                )
                return 1

            server = ProbeServer(
                cases=cases,
                sources=sources,
                session=session,
                label=args.label,
                bitrate_kbps=args.bitrate,
                burst=args.burst,
                allow_radio=args.radio_ip,
            )

            addresses = detect_addresses() or ["127.0.0.1"]
            _print_matrix(args, list(cases.values()), sources, session, addresses)
            session.record(
                {
                    "event": "matrix",
                    "port": args.port,
                    "addresses": addresses,
                    "cases": [case.as_dict() for case in cases.values()],
                    "readiness": {
                        case.case_id: case_status(case, sources).as_dict()
                        for case in cases.values()
                    },
                    "sources": [source.summary() for source in sources.values()],
                }
            )

            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((args.host, args.port))
            listener.listen(16)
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
                # Order matters: stop accepting, let live handlers write their
                # terminal record, then stop the sources and archive.
                server.stop()
                listener.close()
                stuck = server.wait_idle(5.0)
                if stuck:
                    session.log(f"handlers still running at shutdown: {', '.join(stuck)}")
                for source in sources.values():
                    source.stop()
    finally:
        # Written even when startup failed: an archive with the source errors is
        # the evidence, and a bare console log is not something to send.
        summary = _write_summary(session, list(cases.values()), sources)
        archive = session.archive([summary, session.directory / "results.txt"])
        session.log(f"results archive: {archive}")
        print(f"\nResults archive: {archive}", flush=True)
        session.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
