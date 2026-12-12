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
    records = _records(probe_server, "stream") + _records(probe_server, "not-found")
    stream = next(r for r in records if r.get("event") == "stream")
    assert stream["case"] == "S1"
    assert stream["user_agent"] == "FSL IR/0.1"
    assert stream["header_bytes"] > 0
    assert "time_to_first_write_ms" in stream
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
        assert any(record.get("event") == "not-ready" for record in records)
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
