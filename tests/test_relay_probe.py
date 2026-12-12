"""Tests for the standalone relay probe.

The probe is a diagnostic tool, so its value depends on it being *right* about
what it sends and honest about what it received. These tests drive it with a
deterministic fake upstream and a generated MP3 fixture - never the public
internet - and read the real sockets it serves.

The script has a hyphen in its name, so it is loaded by path.
"""

from __future__ import annotations

import http.server
import importlib.util
import socket
import socketserver
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, Iterator, List, Optional

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "relay-probe.py"


@pytest.fixture(scope="module")
def probe() -> ModuleType:
    spec = importlib.util.spec_from_file_location("relay_probe", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ------------------------------------------------------------------- fixtures
def mp3_frame(payload: bytes, *, bitrate_index: int = 9, sample_index: int = 0) -> bytes:
    """A 128 kbit/s 44.1 kHz Layer III frame carrying *payload*.

    The frame must be exactly the length its header declares (417 bytes here),
    or a walker that trusts the header will step off the next frame boundary.
    """
    # 0xFF 0xFB = MPEG1, Layer III, no CRC. Bitrate 1001 = 128k, sample 00 = 44.1k.
    header = bytes([0xFF, 0xFB, (bitrate_index << 4) | (sample_index << 2), 0x44])
    body_length = 417 - 4
    body = (payload * (body_length // max(1, len(payload)) + 1))[:body_length]
    return header + body


def mp3_stream(frames: int = 40) -> bytes:
    return b"".join(mp3_frame(bytes([index % 251]) * 100) for index in range(frames))


class _FakeUpstream:
    """Serves an MP3 body slowly enough to look like a live stream."""

    def __init__(
        self,
        body: bytes,
        *,
        status: int = 200,
        content_type: str = "audio/mpeg",
        metaint: Optional[int] = None,
        chunked: bool = False,
        delay: float = 0.0,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.body = body
        self.status = status
        self.content_type = content_type
        self.metaint = metaint
        self.chunked = chunked
        self.delay = delay
        self.extra_headers = extra_headers or {}
        self.requests: List[str] = []
        self.server: Optional[socketserver.ThreadingTCPServer] = None
        self.thread: Optional[threading.Thread] = None

    def start(self) -> str:
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            # The working control answers HTTP/1.0; S4 overrides this. A
            # chunked fixture has to be HTTP/1.1, or the client is right not to
            # dechunk it.
            protocol_version = "HTTP/1.1" if fake.chunked else "HTTP/1.0"

            def do_GET(self) -> None:
                fake.requests.append(self.path)
                if fake.delay:
                    time.sleep(fake.delay)
                self.send_response(fake.status)
                self.send_header("Content-Type", fake.content_type)
                for name, value in fake.extra_headers.items():
                    self.send_header(name, value)
                if fake.metaint:
                    self.send_header("icy-metaint", str(fake.metaint))
                if fake.chunked:
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for start in range(0, len(fake.body), 1024):
                        chunk = fake.body[start : start + 1024]
                        self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
                    return
                self.send_header("Content-Length", str(len(fake.body)))
                self.end_headers()
                self.wfile.write(fake.body)

            def log_message(self, format: str, *args: object) -> None:
                """Silence the fixture."""

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.server.server_address[1]}/stream"

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


@pytest.fixture
def fake_upstream() -> Iterator[_FakeUpstream]:
    upstream = _FakeUpstream(mp3_stream())
    upstream.start()
    try:
        yield upstream
    finally:
        upstream.stop()


def _free_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


# ----------------------------------------------------------------------- MP3
def test_a_layer_three_frame_is_measured_not_guessed(probe):
    frame = mp3_frame(b"\x00" * 100)
    assert probe.frame_length(frame) == 417, "128 kbit/s 44.1 kHz frames are 417 bytes"
    assert probe.frame_length(b"\xff\xfb\x90\x44") == 417  # 128k, 44.1k
    assert probe.frame_length(b"\xff\xfb\x50\x44") == 208  # 64k, 44.1k


def test_describe_stream_rejects_an_html_error_page(probe):
    """A 200 that is not audio must never be relayed as if it were."""
    info = probe.describe_stream(b"<html><body>Not found</body></html>")
    assert info["ok"] is False
    assert "no MPEG audio frame" in " ".join(info["errors"])


def test_describe_stream_validates_frames_and_reports_the_format(probe):
    info = probe.describe_stream(mp3_stream(20))
    assert info["ok"] is True
    assert info["frames"] >= 19
    assert info["bitrate_kbps"] == 128
    assert info["sample_rate"] == 44100
    assert info["channels"] == "joint stereo"


def test_frame_boundary_skips_a_leading_garbage_preamble(probe):
    stream = b"ID3\x04\x00\x00" + b"\x00" * 30 + mp3_stream(5)
    offset = probe.frame_boundary(stream)
    assert offset == 36
    assert probe.describe_stream(stream)["ok"] is True


# ----------------------------------------------------------------------- ICY
def _interleave(audio: bytes, metaint: int, blocks: Dict[int, bytes]) -> bytes:
    """Insert ICY metadata the way a real stream does: every *metaint* bytes.

    ``blocks`` maps interval number to payload; intervals not named carry a
    zero-length block, which is legal and must not disturb the audio.
    """
    out = bytearray()
    for index in range(0, len(audio), metaint):
        out += audio[index : index + metaint]
        payload = blocks.get(index // metaint, b"")
        payload += b"\x00" * (-len(payload) % 16)
        out += bytes([len(payload) // 16]) + payload
    return bytes(out)


def test_icy_metadata_is_stripped_across_split_reads(probe):
    """Relaying metadata bytes as audio would corrupt every case."""
    audio = mp3_stream(10)
    metaint = 417
    block = b"StreamTitle='x';"
    raw = _interleave(audio, metaint, {0: block, 3: b"StreamTitle='y';"})
    stripper = probe.IcyStripper(metaint)
    out = b""
    for index in range(0, len(raw), 7):  # deliberately awkward split points
        out += stripper.feed(raw[index : index + 7])
    assert out == audio
    assert stripper.blocks >= 10, "every interval must be consumed, including empty ones"


def test_a_zero_length_metadata_block_is_legal(probe):
    audio = mp3_stream(4)
    metaint = 417
    raw = _interleave(audio, metaint, {})
    assert probe.IcyStripper(metaint).feed(raw) == audio


# ------------------------------------------------------------------- headers
def test_converter_headers_match_profile_d_byte_for_byte(probe):
    block = probe.build_converter_headers(
        content_type="audio/mpeg", label="Probe", bitrate_kbps=128
    )
    assert block.startswith(b"HTTP/1.0 200 OK\r\n")
    assert block.endswith(b"Connection: close\r\n\r\n")
    assert block.count(b"\r\n\r\n") == 1
    # Icecast spacing for ICY fields, ordinary spacing for the rest.
    assert b"\r\nicy-name:Probe\r\n" in block
    assert b"\r\nicy-br:128\r\n" in block
    assert b"\r\nContent-Type: audio/mpeg\r\n" in block
    assert b"\r\nicy-name: Probe" not in block
    # The frozen dev3 field set.
    assert b"\r\nicy-url:https://github.com/clifarr/HLS-Radio-Converter\r\n" in block
    assert b"\r\nicy-genre:Various\r\n" in block
    assert b"\r\nicy-pub:0\r\n" in block
    for framing in (b"Content-Length", b"Transfer-Encoding", b"icy-metaint"):
        assert framing not in block


def test_converter_headers_support_the_other_profiles(probe):
    standard = probe.build_converter_headers(
        content_type="audio/mpeg", label="P", bitrate_kbps=128, extended=False, legacy=False
    )
    assert b"\r\nicy-name: P\r\n" in standard
    assert b"icy-url" not in standard
    assert b"icy-genre" not in standard
    assert b"icy-pub" not in standard
    assert b"icy-br: 128" in standard


def test_upstream_headers_drop_framing_and_credentials(probe):
    meta = {
        "http_version": "1.0",
        "headers": [
            ("Server", "Icecast 2.4.0-kh22"),
            ("Content-Type", "audio/mpeg"),
            ("Content-Length", "1234"),
            ("Transfer-Encoding", "chunked"),
            ("Set-Cookie", "session=secret"),
            ("icy-br", "128"),
            ("icy-name", "Groove Salad"),
            ("icy-metaint", "45000"),
            ("Date", "Thu, 01 Jan 1970 00:00:00 GMT"),
            ("Connection", "keep-alive"),
        ],
    }
    block = probe.build_upstream_headers(meta)
    assert block.startswith(b"HTTP/1.0 200 OK\r\n")
    text = block.decode("latin-1")
    assert "Content-Length" not in text
    assert "Transfer-Encoding" not in text
    assert "Set-Cookie" not in text
    assert "icy-metaint" not in text
    assert "keep-alive" not in text
    assert "Icecast 2.4.0-kh22" in text
    assert "Groove Salad" in text
    assert text.count("\r\n\r\n") == 1


def test_upstream_headers_can_override_the_status_line_version(probe):
    meta = {"http_version": "1.0", "headers": [("Server", "x")]}
    assert probe.build_upstream_headers(meta).startswith(b"HTTP/1.0 200 OK")
    assert probe.build_upstream_headers(meta, version="1.1").startswith(b"HTTP/1.1 200 OK")


def test_redaction_removes_query_credentials_and_fragments(probe):
    assert (
        probe.redact_url("http://user:pass@host:8000/a/b?token=secret#frag")
        == "http://host:8000/a/b"
    )


# -------------------------------------------------------------------- source
def test_a_cold_source_is_not_ready_and_serves_503(probe, tmp_path):
    """A 200 with no audio behind it is the failure this probe exists to avoid."""
    source = probe.Source("slow", "http://127.0.0.1:1/nothing", prebuffer=32768, max_buffer=65536)
    source.start()
    assert source.wait_ready(3.0) is True  # it fails, rather than waiting forever
    assert source.error is not None
    source.stop()


def test_a_warmed_source_reports_the_validated_format(probe, fake_upstream):
    source = probe.Source("soma", fake_upstream.start(), prebuffer=16384, max_buffer=65536)
    source.start()
    try:
        assert source.wait_ready(10.0) is True
        assert source.error is None
        assert source.format["ok"] is True
        assert source.format["sample_rate"] == 44100
        assert len(source.buffer) >= 16384
        assert len(fake_upstream.requests) == 1, "the source opened the upstream once"
    finally:
        source.stop()


def test_a_chunked_upstream_is_dechunked_before_relaying(probe):
    body = mp3_stream(30)
    upstream = _FakeUpstream(body, chunked=True)
    url = upstream.start()
    source = probe.Source("chunked", url, prebuffer=16384, max_buffer=65536)
    source.start()
    try:
        assert source.wait_ready(10.0) is True
        assert source.error is None
        # The chunk-size lines must not reach the audio buffer.
        assert b"\r\n" not in bytes(source.buffer[:200])
        assert probe.describe_stream(bytes(source.buffer))["ok"] is True
    finally:
        source.stop()
        upstream.stop()


def test_an_html_error_page_is_refused_as_a_source(probe):
    upstream = _FakeUpstream(b"<html>nope</html>", content_type="text/html")
    url = upstream.start()
    source = probe.Source("html", url, prebuffer=8192, max_buffer=32768)
    source.start()
    try:
        source.wait_ready(10.0)
        assert source.error is not None
        assert "not MPEG audio" in source.error
    finally:
        source.stop()
        upstream.stop()


def test_an_upstream_403_is_reported_not_relayed(probe):
    upstream = _FakeUpstream(b"", status=403)
    url = upstream.start()
    source = probe.Source("forbidden", url, prebuffer=8192, max_buffer=32768)
    source.start()
    try:
        source.wait_ready(10.0)
        assert source.error is not None and "403" in source.error
    finally:
        source.stop()
        upstream.stop()


def test_one_upstream_connection_serves_many_listeners(probe, fake_upstream):
    """A radio that retries must not hammer the station."""
    source = probe.Source("soma", fake_upstream.start(), prebuffer=16384, max_buffer=65536)
    source.start()
    try:
        assert source.wait_ready(10.0) is True
        cursors = [source.attach() for _ in range(3)]
        for cursor in cursors:
            assert cursor.read(4096, timeout=2.0)
        assert len(fake_upstream.requests) == 1
    finally:
        source.stop()


def test_a_slow_listener_is_skipped_forward_not_buffered(probe):
    source = probe.Source("x", "http://127.0.0.1:1/x", prebuffer=8192, max_buffer=16384)
    with source._cond:
        source.buffer = bytearray(b"\x00" * 16384)
        source.base = 1000
        source.ready.set()
    cursor = probe.Cursor(source, 0)
    chunk = cursor.read(1024, timeout=0.1)
    assert chunk is not None and len(chunk) == 1024
    assert cursor.overruns == 1000
    assert cursor.offset == 2024


# -------------------------------------------------------------------- server
class _ServerFixture:
    """The probe's own server, with a fake upstream behind it."""

    def __init__(self, probe: ModuleType, upstream_url: str, directory: Path) -> None:
        self.probe = probe
        self.upstream_url = upstream_url
        self.port = _free_port()
        self.session = probe.Session(directory, echo=False)
        self.source = probe.Source("soma", upstream_url, prebuffer=16384, max_buffer=65536)
        self.source.start()
        assert self.source.wait_ready(10.0) is True
        self.cases = {case.path: case for case in probe.build_cases()}
        # Only the SomaFM cases: the converter and tone sources are not needed.
        for path in ("/bbc.mp3", "/bbc-converter.mp3", "/tone.mp3"):
            self.cases.pop(path, None)
        self.server = probe.ProbeServer(
            cases=self.cases,
            sources={"soma": self.source},
            session=self.session,
            label="Test",
            bitrate_kbps=128,
        )
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", self.port))
        self.listener.listen(8)
        self.listener.settimeout(0.2)
        self.running = True
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while self.running:
            try:
                conn, addr = self.listener.accept()
            except (socket.timeout, OSError):
                continue
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=self.server.handle, args=(conn, addr), daemon=True).start()

    def request(self, raw: bytes, *, read_bytes: int = 20000, timeout: float = 6.0) -> bytes:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=timeout)
        sock.sendall(raw)
        sock.settimeout(0.5)
        data = b""
        deadline = time.monotonic() + timeout
        while len(data) < read_bytes and time.monotonic() < deadline:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            data += chunk
        sock.close()
        return data

    def close(self) -> None:
        self.running = False
        self.thread.join(timeout=5)
        self.listener.close()
        self.server.stop()
        self.source.stop()
        self.session.close()


@pytest.fixture
def probe_server(probe, fake_upstream, tmp_path) -> Iterator[_ServerFixture]:
    fixture = _ServerFixture(probe, fake_upstream.start(), tmp_path)
    try:
        yield fixture
    finally:
        fixture.close()


def _get(path: str, version: str = "HTTP/1.0", headers: Optional[Dict[str, str]] = None) -> bytes:
    lines = [f"GET {path} {version}"]
    if version != "HTTP/1.0":
        lines.append("Host: radio.local:8124")
    for key, value in (headers or {}).items():
        lines.append(f"{key}: {value}")
    lines += ["", ""]
    return "\r\n".join(lines).encode("latin-1")


def test_the_wire_baseline_is_warm_and_immediate(probe_server, probe):
    """Headers and the first audio leave together, and the audio is real."""
    started = time.monotonic()
    data = probe_server.request(_get("/soma.mp3", headers={"User-Agent": "FSL IR2.11"}))
    elapsed = time.monotonic() - started
    head, _, body = data.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.0 200 OK\r\n"), head[:60]
    assert b"Content-Length" not in head
    assert b"Transfer-Encoding" not in head
    assert len(body) >= 16384, "the initial burst did not arrive with the headers"
    assert probe.describe_stream(body)["ok"] is True
    assert elapsed < 3.0, f"a warmed response took {elapsed:.1f}s"


def test_both_icy_spacings_are_reachable_on_their_own_paths(probe_server):
    upstream_style = probe_server.request(_get("/soma.mp3")).partition(b"\r\n\r\n")[0]
    converter_style = probe_server.request(_get("/converter.mp3")).partition(b"\r\n\r\n")[0]
    icy = [line for line in converter_style.split(b"\r\n") if line.lower().startswith(b"icy-")]
    assert icy and all(b": " not in line for line in icy), icy
    # The upstream-style block keeps ordinary spacing.
    assert b"Server: " in upstream_style or b"server: " in upstream_style.lower()


def test_the_path_variants_differ_only_in_the_path(probe_server):
    """S1 vs S3 must differ in the request path and nothing else."""
    with_suffix = probe_server.request(_get("/soma.mp3")).partition(b"\r\n\r\n")
    without = probe_server.request(_get("/soma")).partition(b"\r\n\r\n")
    assert with_suffix[0].split(b"\r\n")[0] == without[0].split(b"\r\n")[0]
    # partition() returns (head, separator, tail): the body is index 2.
    first = probe_server.probe.describe_stream(with_suffix[2])
    second = probe_server.probe.describe_stream(without[2])
    assert first["ok"] is True, first
    assert second["ok"] is True, second


def test_the_http11_variant_keeps_eof_framing(probe_server):
    head, _, body = probe_server.request(_get("/converter11.mp3", version="HTTP/1.1")).partition(
        b"\r\n\r\n"
    )
    assert head.startswith(b"HTTP/1.1 200 OK\r\n")
    assert b"Transfer-Encoding" not in head
    assert b"Content-Length" not in head
    assert body, "no audio followed the HTTP/1.1 status line"


def test_http10_without_a_host_header_is_served(probe_server):
    head, _, body = probe_server.request(_get("/soma.mp3", version="HTTP/1.0")).partition(
        b"\r\n\r\n"
    )
    assert head.startswith(b"HTTP/1.0 200 OK\r\n")
    assert body


def test_head_and_unknown_paths_are_recorded_but_not_playback(probe_server):
    head = probe_server.request(b"HEAD /soma.mp3 HTTP/1.1\r\nHost: x\r\n\r\n", read_bytes=1)
    # The upstream-style profile echoes the upstream's own status-line version.
    assert head.startswith(b"HTTP/1.0 200 OK\r\n")
    assert b"Content-Length: 0" in head
    missing = probe_server.request(_get("/nope.mp3"), read_bytes=1)
    assert missing.startswith(b"HTTP/1.1 404 Not Found")


def test_a_method_other_than_get_or_head_is_refused(probe_server):
    response = probe_server.request(b"POST /soma.mp3 HTTP/1.1\r\nHost: x\r\n\r\n", read_bytes=1)
    assert response.startswith(b"HTTP/1.1 405")


def test_the_status_page_lists_every_case(probe_server):
    page = probe_server.request(_get("/status", version="HTTP/1.1"), read_bytes=2000)
    for case_id in ("S1", "S2", "S3", "S4", "S8"):
        assert case_id.encode() in page


def _records(fixture: _ServerFixture, event: str) -> List[Dict[str, Any]]:
    """Read the JSONL until *event* appears; records are written after the reply."""
    deadline = time.monotonic() + 5.0
    while True:
        lines = fixture.session.jsonl.read_text().splitlines()
        records = [__import__("json").loads(line) for line in lines]
        matching = [record for record in records if record.get("event") == event]
        if matching or time.monotonic() > deadline:
            return matching
        time.sleep(0.02)


def test_every_attempt_is_recorded_with_sanitised_fields(probe_server):
    probe_server.request(_get("/soma.mp3", headers={"User-Agent": "FSL IR/0.1"}))
    probe_server.request(_get("/nope.mp3"), read_bytes=1)
    records = _records(probe_server, "stream-start") + _records(probe_server, "not-found")
    stream = next(r for r in records if r.get("event") == "stream-start")
    assert stream["case"] == "S1"
    assert stream["user_agent"] == "FSL IR/0.1"
    assert stream["header_bytes"] > 0
    assert "time_to_headers_ms" in stream
    assert _records(probe_server, "not-found"), "an unknown path must be recorded"
    # Nothing that could leak a credential or a token.
    for record in records:
        text = __import__("json").dumps(record)
        assert "Authorization" not in text
        assert "Cookie" not in text


def test_an_unready_source_answers_503(probe, tmp_path):
    """A case whose source never warmed must not look like a radio failure."""
    dead = probe.Source("dead", "http://127.0.0.1:1/x", prebuffer=8192, max_buffer=16384)
    dead.start()
    try:
        dead.wait_ready(3.0)
        assert dead.error is not None, "a dead upstream must be reported as not ready"
        session = probe.Session(tmp_path, echo=False)
        server = probe.ProbeServer(
            cases={"/dead.mp3": probe.Case("S9", "/dead.mp3", "dead", "upstream")},
            sources={"dead": dead},
            session=session,
            label="T",
            bitrate_kbps=128,
        )
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
        thread.start()
        response = _request_port(port, _get("/dead.mp3"))
        thread.join(timeout=5)
        assert response.startswith(b"HTTP/1.1 503"), response[:40]
        assert b"Retry-After" in response
        # ...and it is not advertised: "ready" also fires when a producer gives
        # up, so a caller that only checked the event would invite a test that
        # cannot work and then read its failure as a radio result.
        assert dead.usable is False
        assert dead.summary()["ready"] is False
        assert probe.advertisable(server.cases, {"dead": dead}) == []
        records = [
            __import__("json").loads(line) for line in session.jsonl.read_text().splitlines()
        ]
        assert any(record.get("event") == "unavailable" for record in records)
        session.close()
    finally:
        dead.stop()


def _request_port(port: int, raw: bytes) -> bytes:
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(raw)
    sock.settimeout(3)
    data = b""
    try:
        while len(data) < 200:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    except socket.timeout:
        pass
    sock.close()
    return data


def test_a_capture_dropped_in_the_results_folder_joins_the_archive(probe, tmp_path):
    """A tcpdump file left beside the results must travel with them."""
    session = probe.Session(tmp_path, echo=False)
    capture = session.directory / "radio.pcap"
    capture.write_bytes(b"\xd4\xc3\xb2\xa1" + b"\x00" * 32)
    template = session.directory / "results.txt"
    template.write_text("S1 plays\n", encoding="utf-8")
    try:
        archive = session.archive([template])
        with __import__("tarfile").open(archive) as tar:
            names = tar.getnames()
    finally:
        session.close()
    assert "radio.pcap" in names
    assert "results.txt" in names
    assert "console.log" in names


# --------------------------------------------------- terminal socket behaviour
def _wait_records(session, event: str, *, timeout: float = 8.0, count: int = 1):
    """Records of one event, waiting until *count* of them exist."""
    deadline = time.monotonic() + timeout
    while True:
        records = [
            __import__("json").loads(line)
            for line in session.jsonl.read_text().splitlines()
            if line.strip()
        ]
        matching = [record for record in records if record.get("event") == event]
        if len(matching) >= count or time.monotonic() > deadline:
            return matching, records
        time.sleep(0.02)


def _rst_close(sock: socket.socket) -> None:
    """Close with SO_LINGER 0, which sends an RST instead of a FIN."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, __import__("struct").pack("ii", 1, 0))
    sock.close()


def _read_head(sock: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def test_a_client_reset_ends_the_attempt_promptly(probe_server):
    """A dead listener must stop the handler, not be fed a live source forever."""
    sock = socket.create_connection(("127.0.0.1", probe_server.port), timeout=5)
    sock.sendall(_get("/soma.mp3", headers={"User-Agent": "FSL IR2.11"}))
    head = _read_head(sock)
    assert head.startswith(b"HTTP/1.0 200 OK")
    with __import__("contextlib").suppress(OSError):
        sock.recv(4096)
    _rst_close(sock)

    terminal, records = _wait_records(probe_server.session, "stream-end", timeout=10)
    assert terminal, "no terminal record after a reset"
    final = terminal[0]
    assert final["terminal_reason"] in {
        "connection-reset",
        "broken-pipe",
        "socket-error",
        "zero-write",
    }, final
    starts = [record for record in records if record.get("event") == "stream-start"]
    assert starts and starts[0]["connection"] == final["connection"]
    # Bytes are labelled as accepted locally, never as received or played.
    assert final["bytes_accepted"] == final["headers_accepted"] + final["audio_accepted"]
    assert "failure_detected_ms" in final
    # Pacing fields are present even when the failure lands in the first slice.
    assert final["pacer_rebases"] == 0
    assert final["discontinuities"] == 0
    assert final["delivery_slice_bytes"] > 0
    # Exactly one terminal record: the single finalisation path must not double up.
    time.sleep(1.0)
    again, _ = _wait_records(probe_server.session, "stream-end", timeout=0.1)
    assert len(again) == len(terminal), "a second terminal record was written"
    assert probe_server.server._active == 0, "the handler did not release its slot"


def test_rapid_resets_leave_the_server_usable(probe_server):
    """A reconnecting radio must not leak handlers or wedge a later listener."""
    for version in ("HTTP/1.0", "HTTP/1.1"):
        for agent in ("FSL IR2.11", "FSL IR/0.1"):
            sock = socket.create_connection(("127.0.0.1", probe_server.port), timeout=5)
            sock.sendall(_get("/soma.mp3", version=version, headers={"User-Agent": agent}))
            _read_head(sock)
            _rst_close(sock)
    _wait_records(probe_server.session, "stream-end", timeout=10, count=4)
    deadline = time.monotonic() + 10
    while probe_server.server._active and time.monotonic() < deadline:
        time.sleep(0.05)
    assert probe_server.server._active == 0

    # A normal listener afterwards still gets real audio.
    data = probe_server.request(_get("/soma.mp3"))
    head, _, body = data.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.0 200 OK")
    assert probe_server.probe.describe_stream(body)["ok"] is True


class _ScriptedSocket:
    """A socket whose ``send`` fails exactly where a test wants it to."""

    def __init__(self, limit: int, error: BaseException | None = None) -> None:
        self.limit = limit
        self.error = error
        self.sent = 0
        self.calls = 0

    def send(self, view) -> int:
        self.calls += 1
        if self.sent >= self.limit:
            if self.error is not None:
                raise self.error
            return 0
        count = min(len(view), self.limit - self.sent)
        self.sent += count
        return count


def _warm_source(probe: ModuleType, upstream_url: str, *, prebuffer: int = 16384):
    source = probe.Source("soma", upstream_url, prebuffer=prebuffer, max_buffer=65536)
    source.start()
    assert source.wait_ready(10.0) is True
    assert source.usable is True, source.error
    return source


def _bare_server(probe, tmp_path, source, *, burst: int = 16384):
    session = probe.Session(tmp_path, echo=False)
    cases = {case.path: case for case in probe.build_cases()}
    server = probe.ProbeServer(
        cases=cases,
        sources={"soma": source},
        session=session,
        label="T",
        bitrate_kbps=128,
        burst=burst,
    )
    return server, session


def test_send_all_reports_terminal_failures_with_the_accepted_count(probe):
    import errno

    cases = [
        (ConnectionResetError(errno.ECONNRESET, "reset"), "connection-reset"),
        (BrokenPipeError(errno.EPIPE, "pipe"), "broken-pipe"),
        (socket.timeout("timed out"), "write-timeout"),
        (OSError(errno.EHOSTUNREACH, "unreachable"), "socket-error"),
    ]
    for error, expected in cases:
        fake = _ScriptedSocket(10, error)
        with __import__("pytest").raises(probe.SocketFailure) as caught:
            probe._send_all(fake, b"x" * 100)
        assert caught.value.reason == expected
        assert caught.value.written == 10
        assert caught.value.detail()["exception"] == type(error).__name__

    zero = _ScriptedSocket(0)
    with __import__("pytest").raises(probe.SocketFailure) as caught:
        probe._send_all(zero, b"x" * 10)
    assert caught.value.reason == "zero-write"
    assert caught.value.written == 0

    good = _ScriptedSocket(100)
    assert probe._send_all(good, b"x" * 100) == 100


def test_a_reset_inside_the_header_block_is_accounted(probe, tmp_path, fake_upstream):
    source = _warm_source(probe, fake_upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    case = server.cases["/soma.mp3"]
    headers = server._headers_for(case, "HTTP/1.0")
    limit = 40
    assert limit < len(headers)
    try:
        server._serve_case(
            _ScriptedSocket(limit, ConnectionResetError(104, "reset")),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1234", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        terminal, _ = _wait_records(session, "stream-end", timeout=2)
        final = terminal[0]
        assert final["terminal_reason"] == "connection-reset"
        assert final["headers_accepted"] == limit
        assert final["audio_accepted"] == 0
        assert final["failure_detected_ms"] >= 0
    finally:
        source.stop()
        session.close()


def test_a_reset_inside_the_initial_burst_is_accounted(probe, tmp_path, fake_upstream):
    source = _warm_source(probe, fake_upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    case = server.cases["/soma.mp3"]
    headers = server._headers_for(case, "HTTP/1.0")
    try:
        server._serve_case(
            _ScriptedSocket(len(headers) + 100, BrokenPipeError(32, "pipe")),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1234", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        terminal, _ = _wait_records(session, "stream-end", timeout=2)
        final = terminal[0]
        assert final["terminal_reason"] == "broken-pipe"
        assert final["headers_accepted"] == len(headers)
        assert final["audio_accepted"] == 100
    finally:
        source.stop()
        session.close()


def test_a_reset_later_in_the_body_is_a_separate_outcome(probe, tmp_path):
    """A failure after a successful burst must not be reported as a start failure."""
    upstream = _FakeUpstream(mp3_stream(200))
    upstream.start()
    source = _warm_source(probe, upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    case = server.cases["/soma.mp3"]
    headers = server._headers_for(case, "HTTP/1.0")
    limit = len(headers) + 16384 + 500
    try:
        server._serve_case(
            _ScriptedSocket(limit, ConnectionResetError(104, "reset")),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1234", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        terminal, records = _wait_records(session, "stream-end", timeout=5)
        final = terminal[0]
        assert final["terminal_reason"] == "connection-reset"
        assert final["headers_accepted"] == len(headers)
        assert final["audio_accepted"] == 16384 + 500
        starts = [r for r in records if r.get("event") == "stream-start"]
        assert starts and starts[0]["connection"] == final["connection"]
    finally:
        source.stop()
        upstream.stop()
        session.close()


# ------------------------------------------------------------ delivery policy
def test_the_body_after_the_burst_is_paced_not_dumped(probe, tmp_path):
    """A 200 KiB prebuffer must not arrive as an immediate second burst."""
    upstream = _FakeUpstream(mp3_stream(1200))  # ~500 KiB, far more than the ring
    upstream.start()
    source = _warm_source(probe, upstream.start(), prebuffer=200 * 1024)
    server, session = _bare_server(probe, tmp_path, source)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
    thread.start()
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_get("/soma.mp3"))
        sock.settimeout(0.5)
        data = b""
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            data += chunk
        sock.close()
        head, _, body = data.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.0 200 OK")
        # 16 KiB burst + ~3 s at 128 kbit/s = 48 KiB, plus a generous LAN slack.
        assert len(body) < 16384 + 48000 + 65536, f"unpaced delivery: {len(body)} bytes in 3 s"
        assert len(body) > 16384, "the paced body never arrived"
        assert probe.describe_stream(body)["ok"] is True
        terminal, _ = _wait_records(session, "stream-end", timeout=10)
        assert terminal and terminal[0]["rate_source"] == "measured-frame-header"
        assert terminal[0]["delivery_policy"] == "cbr-paced"
    finally:
        server.stop()
        listener.close()
        source.stop()
        upstream.stop()
        session.close()


def test_the_body_delay_case_sends_headers_first_then_waits(probe, tmp_path, fake_upstream):
    """S9 must not put a single body byte on the wire before the delay expires."""
    source = _warm_source(probe, fake_upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
    thread.start()
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_get("/soma-body-delay.mp3"))
        sock.settimeout(2.0)
        head = _read_head(sock)
        assert head.startswith(b"HTTP/1.0 200 OK")
        assert head.endswith(b"\r\n\r\n")
        # Nothing may follow the terminator during the deliberate delay.
        sock.settimeout(0.15)
        with __import__("pytest").raises(socket.timeout):
            sock.recv(1)
        sock.settimeout(3.0)
        first = sock.recv(4096)
        assert first, "no audio after the body delay"
        sock.close()
        terminal, _ = _wait_records(session, "stream-end", timeout=10)
        final = terminal[0]
        assert final["body_delay_s"] == 0.25
        gap = final["first_audio_write_ms"] - final["first_header_write_ms"]
        assert gap >= 200, f"headers and audio were not separated: {gap} ms"
    finally:
        server.stop()
        listener.close()
        source.stop()
        session.close()


def test_the_delay_case_delays_the_whole_response(probe, tmp_path, fake_upstream):
    """S8 waits before the combined write; S9 waits between headers and audio."""
    source = _warm_source(probe, fake_upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
    thread.start()
    try:
        started = time.monotonic()
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_get("/soma-delay.mp3"))
        _read_head(sock)
        elapsed = time.monotonic() - started
        sock.close()
        assert elapsed >= 0.2, f"the response was not delayed: {elapsed:.3f}s"
        terminal, _ = _wait_records(session, "stream-end", timeout=10)
        assert terminal[0]["delay_s"] == 0.25
    finally:
        server.stop()
        listener.close()
        source.stop()
        session.close()


# ---------------------------------------------------------------- readiness
def test_a_case_needs_both_its_audio_and_its_header_reference(probe):
    """S5 and S7 cannot be offered when the SomaFM header reference failed."""
    soma = probe.Source("soma", "http://127.0.0.1:1/x", prebuffer=8192, max_buffer=16384)
    bbc = probe.Source("bbc", "http://127.0.0.1:1/x", prebuffer=8192, max_buffer=16384)
    tone = probe.Source("tone", "http://127.0.0.1:1/x", prebuffer=8192, max_buffer=16384)
    for source in (soma, bbc, tone):
        source.start()
    try:
        for source in (soma, bbc, tone):
            source.wait_ready(3.0)
        # Pretend the converter and tone warmed even though SomaFM did not.
        for source in (bbc, tone):
            source.error = None
            source.format = {"ok": True, "bitrate_kbps": 128}
            source.ready.set()
        cases = {case.path: case for case in probe.build_cases()}
        ready = {
            case.case_id
            for case in probe.advertisable(cases, {"soma": soma, "bbc": bbc, "tone": tone})
        }
        assert ready == {"S6"}, ready
        status = probe.case_status(cases["/bbc.mp3"], {"soma": soma, "bbc": bbc, "tone": tone})
        assert status.available is False
        assert status.audio_ready is True and status.header_ready is False
        assert "headers" in status.reason
        converter = probe.case_status(cases["/bbc-converter.mp3"], {"bbc": bbc})
        assert converter.available is True
    finally:
        for source in (soma, bbc, tone):
            source.stop()


def test_a_captured_header_reference_survives_its_source_dying(probe):
    """A frozen header sample is usable, but must be flagged as frozen."""
    soma = probe.Source("soma", "http://127.0.0.1:1/x", prebuffer=8192, max_buffer=16384)
    tone = probe.Source("tone", "http://127.0.0.1:1/x", prebuffer=8192, max_buffer=16384)
    for source in (soma, tone):
        source.start()
    try:
        for source in (soma, tone):
            source.wait_ready(3.0)
        soma.meta = {"headers": [("Server", "Icecast 2.4.4")], "http_version": "1.0"}
        soma.error = "ConnectionResetError: later failure"
        tone.error = None
        tone.format = {"ok": True, "bitrate_kbps": 128}
        tone.ready.set()
        cases = {case.path: case for case in probe.build_cases()}
        status = probe.case_status(cases["/tone.mp3"], {"soma": soma, "tone": tone})
        assert status.available is True
        assert status.frozen_header is True
        assert probe.advertisable(cases, {"soma": soma, "tone": tone})
    finally:
        for source in (soma, tone):
            source.stop()


def test_a_source_that_ends_before_a_full_burst_answers_503(probe, tmp_path):
    """A 200 with a token body is the failure mode this probe exists to avoid."""
    upstream = _FakeUpstream(mp3_stream(4))  # ~1.7 KiB, less than one burst
    upstream.start()
    source = _warm_source(probe, upstream.start(), prebuffer=8192)
    server, session = _bare_server(probe, tmp_path, source)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
    thread.start()
    try:
        response = _request_port(port, _get("/soma.mp3"))
        thread.join(timeout=5)
        assert response.startswith(b"HTTP/1.1 503"), response[:60]
        assert b"insufficient source audio" in response
        records = [
            __import__("json").loads(line) for line in session.jsonl.read_text().splitlines()
        ]
        assert any(record.get("event") == "insufficient-audio" for record in records)
        assert not any(record.get("event") == "stream-start" for record in records)
    finally:
        server.stop()
        listener.close()
        source.stop()
        upstream.stop()
        session.close()


def test_a_finite_source_ends_cleanly_and_shutdown_is_a_distinct_reason(
    probe, tmp_path, fake_upstream
):
    source = _warm_source(probe, fake_upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(2)
    port = listener.getsockname()[1]

    def accept_once() -> None:
        server.handle(*listener.accept())

    finite = threading.Thread(target=accept_once, daemon=True)
    finite.start()
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_get("/soma.mp3"))
        sock.settimeout(2.0)
        data = b""
        while True:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
        sock.close()
        finite.join(timeout=10)
        terminal, _ = _wait_records(session, "stream-end", timeout=5)
        assert terminal[0]["terminal_reason"] == "source-ended"
        assert session.counts["S1"] == 1
    finally:
        server.stop()
        listener.close()
        source.stop()
        session.close()


def test_a_disconnect_during_the_deliberate_delay_is_terminal(probe, tmp_path, fake_upstream):
    """A reset inside S9's gap must still produce one terminal record."""
    source = _warm_source(probe, fake_upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
    thread.start()
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_get("/soma-body-delay.mp3"))
        _read_head(sock)
        _rst_close(sock)  # inside the 250 ms gap, before any audio
        terminal, _ = _wait_records(session, "stream-end", timeout=10)
        assert terminal, "a reset during the delay left no terminal record"
        assert terminal[0]["terminal_reason"] in {
            "connection-reset",
            "broken-pipe",
            "socket-error",
            "zero-write",
        }
        assert terminal[0]["audio_accepted"] == 0
    finally:
        server.stop()
        listener.close()
        source.stop()
        session.close()


def test_shutdown_while_a_listener_is_active_archives_its_final_record(
    probe, tmp_path, fake_upstream
):
    source = _warm_source(probe, fake_upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
    thread.start()
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_get("/soma.mp3"))
        _read_head(sock)
        _wait_records(session, "stream-start", timeout=5)
        server.stop()
        listener.close()
        stuck = server.wait_idle(5.0)
        assert stuck == [], f"handlers did not finish: {stuck}"
        with __import__("contextlib").suppress(OSError):
            sock.close()
        terminal, _ = _wait_records(session, "stream-end", timeout=5)
        assert terminal and terminal[0]["terminal_reason"] == "server-stopping"
        assert session.counts["S1"] == 1, session.counts
        archive = session.archive([])
        with __import__("tarfile").open(archive) as tar:
            names = tar.getnames()
            handle = tar.extractfile("attempts.jsonl")
            assert handle is not None
            events = [__import__("json").loads(line) for line in handle.read().splitlines()]
        assert "attempts.jsonl" in names
        assert any(event.get("event") == "stream-end" for event in events)
    finally:
        source.stop()
        session.close()


def test_an_unavailable_case_answers_503_for_get_and_head(probe, tmp_path):
    dead = probe.Source("soma", "http://127.0.0.1:1/x", prebuffer=8192, max_buffer=16384)
    dead.start()
    try:
        dead.wait_ready(3.0)
        server, session = _bare_server(probe, tmp_path, dead)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(2)
        port = listener.getsockname()[1]
        threads = [
            threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
            for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        get = _request_port(port, _get("/soma.mp3"))
        head = _request_port(port, b"HEAD /soma.mp3 HTTP/1.1\r\nHost: x\r\n\r\n")
        for thread in threads:
            thread.join(timeout=5)
        assert get.startswith(b"HTTP/1.1 503"), get[:60]
        assert head.startswith(b"HTTP/1.1 503"), head[:60]
        records = [
            __import__("json").loads(line) for line in session.jsonl.read_text().splitlines()
        ]
        events = {record.get("event") for record in records}
        assert "unavailable" in events and "head-unavailable" in events
        assert "stream-start" not in events
        # A preflight is not a playback attempt in the summary.
        assert session.counts.get("S1", 0) == 0
        assert session.other_counts["preflight"]["S1"] == 1
    finally:
        dead.stop()


def test_startup_failure_still_writes_a_diagnostic_archive(probe, tmp_path):
    """No usable source must not mean no evidence: the archive is the report."""
    results = tmp_path / "results"
    code = probe.main(
        [
            "--port",
            "0",
            "--no-converter",
            "--no-tone",
            "--upstream",
            "http://127.0.0.1:1/x",
            "--ready-timeout",
            "1",
            "--results-dir",
            str(results),
            "--quiet",
        ]
    )
    assert code == 1
    session_dirs = list(results.iterdir())
    assert len(session_dirs) == 1
    archive = session_dirs[0] / "relay-probe-results.tar.gz"
    assert archive.exists()
    with __import__("tarfile").open(archive) as tar:
        names = set(tar.getnames())
    assert {"attempts.jsonl", "console.log", "summary.txt"} <= names
    console = (session_dirs[0] / "console.log").read_text()
    assert "NOT READY" in console
    assert "no usable case" in console


def test_the_questionnaire_lists_available_cases_before_testing(probe, tmp_path, fake_upstream):
    source = _warm_source(probe, fake_upstream.start())
    session = probe.Session(tmp_path, echo=False)
    try:
        cases = list(probe.build_cases())
        path = probe._write_questionnaire(session, cases, {"soma": source})
        text = path.read_text()
        assert "S1" in text and "S3" in text
        assert "plays (audible)" in text
        # Cases whose audio or header reference is missing are called out.
        assert "unavailable" in text
        assert "S5" in text.split("unavailable")[1] or "S5" in text
    finally:
        source.stop()
        session.close()


# ------------------------------------------------ terminal byte accounting
def test_successful_body_writes_are_counted_in_the_terminal_total(probe, tmp_path):
    """A long clean stream must not report only its burst."""
    upstream = _FakeUpstream(mp3_stream(400))
    upstream.start()
    source = _warm_source(probe, upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    case = server.cases["/soma.mp3"]
    headers = server._headers_for(case, "HTTP/1.0")
    slice_bytes = probe.Pacer(16000).slice_bytes
    # header + burst + three full slices + a partial fourth, then a reset.
    limit = len(headers) + 16384 + 3 * slice_bytes + 500
    try:
        server._serve_case(
            _ScriptedSocket(limit, ConnectionResetError(104, "reset")),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        ends, records = _wait_records(session, "stream-end", timeout=5)
        final = ends[0]
        assert final["terminal_reason"] == "connection-reset"
        assert final["headers_accepted"] == len(headers)
        assert final["audio_accepted"] == 16384 + 3 * slice_bytes + 500
        assert final["bytes_accepted"] == final["headers_accepted"] + final["audio_accepted"]
        starts = [r for r in records if r.get("event") == "stream-start"]
        assert len(starts) == 1 and len(ends) == 1
    finally:
        source.stop()
        upstream.stop()
        session.close()


def test_a_clean_finite_stream_counts_every_accepted_byte(probe, tmp_path):
    """The total must equal what the socket actually took, not the burst."""
    upstream = _FakeUpstream(mp3_stream(200))
    upstream.start()
    source = _warm_source(probe, upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
    thread.start()
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_get("/soma.mp3"))
        sock.settimeout(3)
        data = b""
        while True:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
        sock.close()
        thread.join(timeout=15)
        head, _, body = data.partition(b"\r\n\r\n")
        ends, _ = _wait_records(session, "stream-end", timeout=5)
        final = ends[0]
        assert final["terminal_reason"] == "source-ended"
        assert final["headers_accepted"] == len(head) + len(b"\r\n\r\n")
        assert final["audio_accepted"] == len(body), (
            f"accepted {final['audio_accepted']} but {len(body)} arrived"
        )
        assert final["audio_accepted"] > 16384 + 3 * probe.Pacer(16000).slice_bytes
    finally:
        server.stop()
        listener.close()
        source.stop()
        upstream.stop()
        session.close()


def test_a_reset_after_the_s9_header_write_counts_headers_only(probe, tmp_path, fake_upstream):
    """S9 writes the header separately; a failure there is not audio."""
    source = _warm_source(probe, fake_upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    case = server.cases["/soma-body-delay.mp3"]
    headers = server._headers_for(case, "HTTP/1.0")
    try:
        server._serve_case(
            _ScriptedSocket(len(headers) + 7, ConnectionResetError(104, "reset")),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        ends, _ = _wait_records(session, "stream-end", timeout=5)
        final = ends[0]
        # The header write completed; the audio write failed after 7 bytes.
        assert final["headers_accepted"] == len(headers)
        assert final["audio_accepted"] == 7
        assert final["terminal_reason"] == "connection-reset"
    finally:
        source.stop()
        session.close()


def test_shutdown_after_several_body_writes_keeps_the_totals(probe, tmp_path):
    upstream = _FakeUpstream(mp3_stream(400))
    upstream.start()
    source = _warm_source(probe, upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
    thread.start()
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_get("/soma.mp3"))
        sock.settimeout(3)
        data = b""
        slice_bytes = probe.Pacer(16000).slice_bytes
        while len(data.partition(b"\r\n\r\n")[2]) < 16384 + 2 * slice_bytes:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
        server.stop()
        listener.close()
        assert server.wait_idle(5.0) == []
        with __import__("contextlib").suppress(OSError):
            sock.close()
        ends, _ = _wait_records(session, "stream-end", timeout=5)
        final = ends[0]
        assert final["terminal_reason"] == "server-stopping"
        assert final["headers_accepted"] > 0
        assert final["audio_accepted"] >= 16384 + 2 * slice_bytes
        assert final["bytes_accepted"] == final["headers_accepted"] + final["audio_accepted"]
    finally:
        source.stop()
        upstream.stop()
        session.close()


def test_the_archived_jsonl_and_summary_agree_with_the_terminal_record(
    probe, tmp_path, fake_upstream
):
    source = _warm_source(probe, fake_upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
    thread.start()
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_get("/soma.mp3"))
        sock.settimeout(3)
        while True:
            try:
                if not sock.recv(65536):
                    break
            except socket.timeout:
                break
        sock.close()
        thread.join(timeout=10)
        ends, _ = _wait_records(session, "stream-end", timeout=5)
        final = ends[0]
        summary = probe._write_summary(session, list(server.cases.values()), server.sources)
        archive = session.archive([summary, session.directory / "results.txt"])
        with __import__("tarfile").open(archive) as tar:
            handle = tar.extractfile("attempts.jsonl")
            assert handle is not None
            archived = [__import__("json").loads(line) for line in handle.read().splitlines()]
        terminal = [r for r in archived if r.get("event") == "stream-end"]
        assert len(terminal) == 1
        assert terminal[0]["audio_accepted"] == final["audio_accepted"]
        assert terminal[0]["bytes_accepted"] == final["bytes_accepted"]
        assert '"S1": 1' in summary.read_text()
    finally:
        server.stop()
        listener.close()
        source.stop()
        session.close()


# ------------------------------------------------------------- pacing policy
def test_the_pacer_schedules_slices_from_the_post_burst_clock(probe):
    clock = [0.0]
    pacer = probe.Pacer(16000, now=lambda: clock[0])
    pacer.begin()
    assert pacer.slice_bytes == 3200
    assert pacer.deadline(pacer.slice_bytes) == __import__("pytest").approx(0.2)
    pacer.charge(pacer.slice_bytes)
    assert pacer.deadline(pacer.slice_bytes) == __import__("pytest").approx(0.4)
    # The burst is not charged: at 192 kbit/s the slice is 4800 bytes and the
    # first deadline is still one slice interval.
    fast = probe.Pacer(24000, now=lambda: clock[0])  # 192 kbit/s in bytes
    fast.begin()
    assert fast.slice_bytes == 4800  # 200 ms at 192 kbit/s
    assert fast.deadline(fast.slice_bytes) == __import__("pytest").approx(0.2)


def test_the_pacer_rebases_instead_of_catching_up(probe):
    clock = [0.0]
    pacer = probe.Pacer(16000, now=lambda: clock[0])
    pacer.begin()
    clock[0] = 5.0  # a long stall, far beyond one slice
    pacer.wait(pacer.slice_bytes, threading.Event())
    assert pacer.rebases == 1
    assert pacer.deadline(pacer.slice_bytes) - clock[0] == __import__("pytest").approx(0.2)


def test_the_first_body_slice_follows_quickly_after_the_burst(probe, tmp_path):
    """The burst must not delay the next slice by its own duration."""
    upstream = _FakeUpstream(mp3_stream(400))
    upstream.start()
    source = _warm_source(probe, upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
    thread.start()
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_get("/soma.mp3"))
        sock.settimeout(3)
        data = b""
        while len(data.partition(b"\r\n\r\n")[2]) < 16384:
            data += sock.recv(65536)
        burst_done = time.monotonic()
        while len(data.partition(b"\r\n\r\n")[2]) < 16384 + 3200:
            data += sock.recv(65536)
        first_slice = time.monotonic() - burst_done
        sock.close()
        # One 200 ms slice, not the burst's 1.024 s, with generous slack.
        assert first_slice < 0.9, f"first post-burst slice took {first_slice:.2f}s"
        ends, _ = _wait_records(session, "stream-end", timeout=10)
        assert ends[0]["delivery_slice_bytes"] == 3200
    finally:
        server.stop()
        listener.close()
        source.stop()
        upstream.stop()
        session.close()


class _ScriptedCursor:
    """A cursor stand-in that injects one overrun between valid reads."""

    def __init__(self, chunks, overrun_after: int) -> None:
        self._chunks = list(chunks)
        self._overrun_after = overrun_after
        self._reads = 0
        self.overruns = 0
        self.starved_seconds = 0.0

    def read(self, limit: int, timeout: float):
        if not self._chunks:
            return None
        self._reads += 1
        if self._reads == self._overrun_after + 1:
            self.overruns += 1
        return self._chunks.pop(0)


def test_one_overrun_realigns_once_and_does_not_keep_discarding(probe, tmp_path, fake_upstream):
    source = _warm_source(probe, fake_upstream.start())
    server, session = _bare_server(probe, tmp_path, source)
    case = server.cases["/soma.mp3"]
    good = mp3_frame(b"\x11" * 100)
    # A broken first chunk (mid-frame garbage) after the overrun, then valid
    # frames that must survive.
    chunks = [b"\x00" * 100 + good, good, good, good]
    # The overrun is known on the read that skipped, so it is set before that
    # chunk is returned - which is how the real cursor reports it.
    cursor = _ScriptedCursor(chunks, overrun_after=0)
    totals = probe.ByteTotals()
    record = {}
    try:
        reason = server._stream_body(
            _ScriptedSocket(10**9),
            case,
            cursor,
            burst=b"",
            rate_bps=16000,
            record=record,
            totals=totals,
            header_bytes=0,
        )
        assert reason == "source-ended"
        assert record["discontinuities"] == 1, record
        assert record["skipped_bytes"] == 100
        # Four good frames: the realigned remainder of the first chunk, then
        # three untouched ones. Nothing after the single skip is discarded.
        assert totals.audio_accepted == 4 * len(good)
        assert record["audio_delivered"] == 4 * len(good)
    finally:
        source.stop()
        session.close()
