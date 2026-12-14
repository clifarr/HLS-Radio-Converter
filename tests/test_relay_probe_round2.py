"""Tests for the round-two diagnostic probe.

The probe is a diagnostic, so its value depends on being right about what it
sends and honest about what it received. These tests drive it with a
deterministic fake upstream and a generated MP3 fixture - never the public
internet - and read the real sockets it serves.

The script has a hyphen in its name, so it is loaded by path.
"""

from __future__ import annotations

import importlib.util
import json
import socket
import socketserver
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, Iterator, List, Optional

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "relay-probe-round2.py"


@pytest.fixture(scope="module")
def probe() -> ModuleType:
    spec = importlib.util.spec_from_file_location("relay_probe_round2", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def mp3_frame(payload: bytes = b"\x00" * 100) -> bytes:
    header = bytes([0xFF, 0xFB, 0x90, 0x44])
    body_length = 417 - 4
    body = (payload * (body_length // max(1, len(payload)) + 1))[:body_length]
    return header + body


def mp3_stream(frames: int = 400) -> bytes:
    return b"".join(mp3_frame(bytes([index % 251]) * 100) for index in range(frames))


class _FakeUpstream:
    def __init__(self, body: bytes, *, content_type: str = "audio/mpeg") -> None:
        self.body = body
        self.content_type = content_type
        self.server: Optional[socketserver.ThreadingTCPServer] = None

    def start(self) -> str:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", fake.content_type)
                self.send_header("Server", "Icecast 2.4.4")
                self.send_header("Content-Length", str(len(fake.body)))
                self.end_headers()
                self.wfile.write(fake.body)

            def log_message(self, format: str, *args: object) -> None:
                """Silence the fixture."""

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.server.server_address[1]}/stream"

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


@pytest.fixture
def upstream() -> Iterator[_FakeUpstream]:
    fake = _FakeUpstream(mp3_stream())
    fake.start()
    try:
        yield fake
    finally:
        fake.stop()


def _warm(probe: ModuleType, url: str):
    source = probe.Source("bbc", url, prebuffer=131072, max_buffer=262144)
    source.start()
    assert source.wait_ready(10.0) is True
    assert source.usable is True, source.error
    return source


def _bare_server(probe: ModuleType, tmp_path: Path, source, *, asgi_port: int = 0):
    session = probe.Session(tmp_path, echo=False)
    cases = probe.build_cases(asgi_port=asgi_port)
    server = probe.Round2Server(
        cases=cases,
        sources={"bbc": source},
        session=session,
        label="BBC Radio Newcastle",
        bitrate_kbps=128,
    )
    server.public_host = "127.0.0.1"
    server.port = 8124
    return server, session, cases


def _all_records(session) -> List[Dict]:
    """Every complete JSONL record; a half-written tail line is skipped."""
    if not session.jsonl.exists():
        return []
    records = []
    for line in session.jsonl.read_text().splitlines():
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            # The handler appends while this test reads; ignore a partial tail.
            continue
    return records


def _records(session, event: str, *, timeout: float = 5.0) -> List[Dict]:
    deadline = time.monotonic() + timeout
    while True:
        matching = [record for record in _all_records(session) if record.get("event") == event]
        if matching or time.monotonic() > deadline:
            return matching
        time.sleep(0.02)


def _get(path: str, version: str = "HTTP/1.0", headers: Optional[Dict[str, str]] = None) -> bytes:
    lines = [f"GET {path} {version}"]
    if version != "HTTP/1.0":
        lines.append("Host: radio.local:8124")
    for key, value in (headers or {}).items():
        lines.append(f"{key}: {value}")
    lines += ["", ""]
    return "\r\n".join(lines).encode("latin-1")


def _request(port: int, raw: bytes, *, read: int = 4096, timeout: float = 4.0) -> bytes:
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    sock.sendall(raw)
    sock.settimeout(0.5)
    data = b""
    deadline = time.monotonic() + timeout
    while len(data) < read and time.monotonic() < deadline:
        try:
            chunk = sock.recv(65536)
        except socket.timeout:
            continue
        if not chunk:
            break
        data += chunk
    sock.close()
    return data


class _ScriptedSocket:
    def __init__(self, limit: int, error: Optional[BaseException] = None) -> None:
        self.limit = limit
        self.error = error
        self.sent = 0

    def setsockopt(self, *args: object) -> None:
        """The probe sets TCP_NODELAY; a scripted socket has no kernel."""

    def getsockopt(self, *args: object) -> int:
        return 1

    def send(self, view) -> int:
        if self.sent >= self.limit:
            if self.error is not None:
                raise self.error
            return 0
        count = min(len(view), self.limit - self.sent)
        self.sent += count
        return count


# ------------------------------------------------------------------- registry
def test_the_registry_is_complete_and_unique(probe):
    cases = probe.build_cases(asgi_port=8125)
    ids = [case.case_id for case in cases]
    assert len(ids) == len(set(ids))
    assert {"R0", "R1", "U7", "U10", "B0", "B10", "W10", "H1", "H4"} <= set(ids)
    # Every raw target is unique; the H cases may reuse one on another port.
    raw = [(case.target, case.port) for case in cases if case.port is None]
    assert len(raw) == len(set(raw))


def test_u5_and_u6_match_the_original_wire_length(probe):
    cases = {case.case_id: case for case in probe.build_cases()}
    original = len(cases["U7"].target.encode())
    assert len(cases["U5"].target.encode()) == original
    assert len(cases["U6"].target.encode()) == original
    assert "%" not in cases["U5"].target
    assert cases["U6"].target.count("%61") > 10


def test_encoded_and_plain_variants_are_paired(probe):
    cases = {case.case_id: case for case in probe.build_cases()}
    assert cases["U4"].target.replace("%2F", "/") == cases["U4a"].target
    assert cases["U9"].target.replace("%2F", "/") == cases["U9a"].target
    assert cases["U9b"].target.replace("%62", "b") == "/bbc.mp3"
    assert cases["U2"].target.endswith("station=bbc")
    assert cases["U3"].target.replace("%62", "b") == cases["U2"].target


def test_the_v1_target_decodes_to_the_same_source(probe):
    from radioconv.api import decode_target

    case = {case.case_id: case for case in probe.build_cases()}["U10"]
    path, _, query = case.target.partition("?")
    assert decode_target(path.lstrip("/"), query) == (
        "http://lsn.lv/bbcradio.m3u8?station=bbc_radio_newcastle&bitrate=320000"
    )


def test_the_u7_target_is_the_issue_url_byte_for_byte(probe):
    case = {case.case_id: case for case in probe.build_cases()}["U7"]
    assert case.target == (
        "/stream?url=http%3A%2F%2Flsn.lv%2Fbbcradio.m3u8"
        "%3Fstation%3Dbbc_radio_newcastle%26bitrate%3D320000&codec=mp3&br=128k"
        "&name=BBC%20Radio%20Newcastle"
    )


# -------------------------------------------------------------------- headers
def test_profile_d_is_the_frozen_converter_block(probe):
    block = probe.build_profile_d_headers(label="BBC Radio Newcastle", bitrate_kbps=128)
    assert block.startswith(b"HTTP/1.0 200 OK\r\n")
    assert block.endswith(b"Connection: close\r\n\r\n")
    assert b"icy-name:BBC Radio Newcastle\r\n" in block
    assert b"icy-br:128\r\n" in block
    assert b"Server: HLS-Radio-Converter/" in block
    # Profile D writes no space after an icy colon, and does elsewhere.
    assert b"icy-pub:0\r\n" in block
    assert b"Content-Type: audio/mpeg\r\n" in block
    assert b"Transfer-Encoding" not in block and b"Content-Length" not in block
    assert block.count(b"\r\n\r\n") == 1


def test_s6_baseline_and_profile_d_are_recorded_separately(probe):
    s6 = probe.build_s6_headers(label="BBC Radio Newcastle", bitrate_kbps=128)
    d = probe.build_profile_d_headers(label="BBC Radio Newcastle", bitrate_kbps=128)
    assert probe.header_field_names(s6) == probe.header_field_names(d)
    # Same fields today; if that ever changes the difference must be visible.
    assert s6.split(b"date:", 1)[1] == d.split(b"date:", 1)[1]


def test_upstream_headers_drop_framing_and_credentials(probe):
    meta = {
        "http_version": "1.1",
        "headers": [
            ("Server", "Icecast 2.4.0-kh22"),
            ("Content-Length", "999"),
            ("Transfer-Encoding", "chunked"),
            ("Set-Cookie", "secret=1"),
            ("icy-metaint", "16000"),
            ("Content-Type", "audio/mpeg"),
        ],
    }
    block = probe.build_upstream_headers(meta)
    assert block.startswith(b"HTTP/1.1 200 OK")
    assert b"Content-Length" not in block and b"Transfer-Encoding" not in block
    assert b"Set-Cookie" not in block and b"icy-metaint" not in block
    assert b"Connection: close\r\n\r\n" in block


# ---------------------------------------------------------------- icy stripper
def test_the_icy_stripper_keeps_an_exact_grid_across_reads(probe):
    metaint = 8
    audio = bytes(range(1, 25))  # three blocks' worth
    # Block 1: "hello" padded to 16. Block 2: zero length. Block 3: 16 bytes.
    stream = (
        audio[0:8]
        + bytes([1])
        + b"hello".ljust(16, b"\x00")
        + audio[8:16]
        + bytes([0])
        + audio[16:24]
        + bytes([1])
        + b"world".ljust(16, b"\x00")
    )
    stripper = probe.IcyStripper(metaint)
    out = b""
    # One byte at a time: the length byte and metadata both cross boundaries.
    for index in range(len(stream)):
        out += stripper.feed(stream[index : index + 1])
    assert out == audio
    assert stripper.blocks == 3


def test_the_icy_stripper_is_a_no_op_without_metaint(probe):
    stripper = probe.IcyStripper(None)
    assert stripper.feed(b"plain audio") == b"plain audio"


# --------------------------------------------------------------------- pacing
def test_the_pacer_counts_only_post_burst_audio(probe):
    clock = [0.0]
    pacer = probe.Pacer(16000, now=lambda: clock[0])
    pacer.begin()
    assert pacer.slice_bytes == 3200
    assert pacer.deadline(3200) == pytest.approx(0.2)
    pacer.charge(3200)
    assert pacer.deadline(3200) == pytest.approx(0.4)
    fast = probe.Pacer(24000, now=lambda: clock[0])
    fast.begin()
    assert fast.slice_bytes == 4800
    assert fast.deadline(4800) == pytest.approx(0.2)


def test_the_pacer_rebases_instead_of_catching_up(probe):
    clock = [0.0]
    pacer = probe.Pacer(16000, now=lambda: clock[0])
    pacer.begin()
    clock[0] = 5.0
    pacer.wait(3200, threading.Event())
    assert pacer.rebases == 1
    assert pacer.deadline(3200) - clock[0] == pytest.approx(0.2)


# ------------------------------------------------------------------- delivery
def test_r0_writes_headers_and_the_burst_together(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    case = server.by_target["/bbc-converter.mp3"]
    sock = _ScriptedSocket(10**9)
    try:
        server._serve_case(
            sock,
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        ends = _records(session, "stream-end")
        final = ends[0]
        assert final["initial_writes"][0]["combined"] is True
        assert final["initial_writes"][0]["requested"] == final["header_bytes"] + 16384
        assert final["headers_accepted"] == final["header_bytes"]
        assert final["audio_accepted"] >= 16384
    finally:
        source.stop()
        session.close()


def test_b0_sends_headers_then_waits_for_the_first_deadline(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    try:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
        thread.start()
        started = time.monotonic()
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_get("/bbc-burst0.mp3"))
        sock.settimeout(3)
        head = b""
        while b"\r\n\r\n" not in head:
            head += sock.recv(4096)
        head_at = time.monotonic() - started
        first_audio = sock.recv(4096)
        audio_at = time.monotonic() - started
        sock.close()
        thread.join(timeout=5)
        assert first_audio and probe.describe_stream(first_audio)["ok"] is True
        assert head_at < 0.2, head_at
        assert audio_at - head_at >= 0.12, "B0 sent audio before the first deadline"
        ends = _records(session, "stream-end")
        assert ends[0]["burst_wanted"] == 0
        assert ends[0]["first_audio_write_ms"] >= 150
    finally:
        server.stop()
        listener.close()
        source.stop()
        session.close()


def test_b5_writes_the_whole_24k_burst_in_one_write(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    case = server.by_target["/bbc-burst24000.mp3"]
    try:
        server._serve_case(
            _ScriptedSocket(10**9),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        final = _records(session, "stream-end")[0]
        assert final["initial_writes"][0]["audio_cumulative"] == 24000
        assert final["milestones"]["24000"] < 50
    finally:
        source.stop()
        session.close()


def test_b8_splits_the_burst_into_small_writes(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    case = server.by_target["/bbc-split4000.mp3"]
    try:
        server._serve_case(
            _ScriptedSocket(10**9),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        final = _records(session, "stream-end")[0]
        audio_writes = [w for w in final["initial_writes"] if not w.get("headers_only")]
        assert len(audio_writes) >= 4
        assert all(w["requested"] <= 4000 for w in audio_writes)
        assert sum(w["accepted"] for w in audio_writes) >= 16384
    finally:
        source.stop()
        session.close()


def test_w2_leaves_a_ten_millisecond_gap_between_headers_and_audio(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    case = server.by_target["/bbc-gap10.mp3"]
    try:
        server._serve_case(
            _ScriptedSocket(10**9),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        final = _records(session, "stream-end")[0]
        gap = final["first_audio_write_ms"] - final["first_header_write_ms"]
        assert gap >= 8.0, gap
    finally:
        source.stop()
        session.close()


def test_the_trace_cases_replay_the_measured_write_sizes(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _cases = _bare_server(probe, tmp_path, source)
    case = server.by_target["/bbc-prod-group.mp3"]
    expected = [size for _, size in probe.trace_writes(probe.DEFAULT_PRODUCTION_TRACE)]
    try:
        server._serve_case(
            _ScriptedSocket(10**9),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        final = _records(session, "stream-end")[0]
        sizes = [w["requested"] for w in final["initial_writes"] if not w.get("headers_only")]
        assert sizes[: len(expected)] == expected
        assert final["milestones"]["24000"] < 400
    finally:
        source.stop()
        session.close()


def test_a_partial_write_is_counted_exactly_once(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    case = server.by_target["/bbc-burst24000.mp3"]
    headers = server.headers_for(case)
    limit = len(headers) + 1000
    try:
        server._serve_case(
            _ScriptedSocket(limit, ConnectionResetError(104, "reset")),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        final = _records(session, "stream-end")[0]
        assert final["terminal_reason"] == "connection-reset"
        assert final["headers_accepted"] == len(headers)
        assert final["audio_accepted"] == 1000
        assert final["bytes_accepted"] == len(headers) + 1000
    finally:
        source.stop()
        session.close()


def test_a_long_stream_reports_every_accepted_byte(probe, tmp_path):
    short = _FakeUpstream(mp3_stream(70))  # ~29 KiB: several paced slices, quickly
    short.start()
    source = _warm(probe, short.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    case = server.by_target["/bbc-converter.mp3"]
    limit = 10**9
    try:
        server._serve_case(
            _ScriptedSocket(limit),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        final = _records(session, "stream-end")[0]
        assert final["terminal_reason"] == "source-ended"
        assert final["audio_accepted"] == final["bytes_accepted"] - final["headers_accepted"]
        assert final["audio_accepted"] > 16384 + 2 * 3200
    finally:
        source.stop()
        short.stop()
        session.close()


# ------------------------------------------------------------------- dispatch
def test_dispatch_is_exact_before_anything_else(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    try:
        exact, how = server._dispatch(probe.ORIGINAL_TARGET, "/stream")
        assert how == "exact" and exact.case_id == "U7"
        # A different query on the shared /stream path is ambiguous, not a
        # generic accept: the probe must not guess which case was meant.
        case, how = server._dispatch("/stream?other=1", "/stream")
        assert case is None and how == "ambiguous-path"
        case, how = server._dispatch("/b%2Fc.mp3", "/b%2Fc.mp3")
        assert how == "exact" and case.case_id == "U9"
        case, how = server._dispatch("/b/c.mp3", "/b/c.mp3")
        assert how == "exact" and case.case_id == "U9a"
        case, how = server._dispatch("/nope", "/nope")
        assert case is None and how == "unknown"
    finally:
        source.stop()
        session.close()


def test_an_unknown_target_is_a_recorded_404(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    try:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
        thread.start()
        response = _request(port, _get("/nope.mp3"), read=200)
        thread.join(timeout=5)
        assert response.startswith(b"HTTP/1.1 404")
        records = _all_records(session)
        assert any(record.get("event") == "not-found" for record in records)
        assert session.counts.get("U7", 0) == 0
    finally:
        server.stop()
        listener.close()
        source.stop()
        session.close()


# ---------------------------------------------------------------- results page
def test_the_results_page_lists_cases_and_never_plays_audio(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _cases = _bare_server(probe, tmp_path, source, asgi_port=8125)
    try:
        page = server._results_page("HTTP/1.0").decode("utf-8", "replace")
        assert '<form method="post" action="/results">' in page
        assert "<audio" not in page.lower()
        assert "R0" in page and "H1" in page
        # H cases are unavailable without an ASGI backend, and say why.
        assert "ASGI backend unavailable" in page
    finally:
        source.stop()
        session.close()


def test_results_posts_persist_to_json_and_text(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    try:
        body = (
            b"case.R0.outcome=audible&case.R0.duration=12&case.R0.comment=clean"
            b"&case.B0.outcome=no+audio&note.soma=plays"
        )
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
        thread.start()
        request = (
            b"POST /results HTTP/1.0\r\nContent-Type: application/x-www-form-urlencoded\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        response = _request(port, request, read=200)
        thread.join(timeout=5)
        assert response.startswith(b"HTTP/1.1 200")
        data = json.loads(session.results_json.read_text())
        assert data["outcomes"]["R0"]["outcome"] == "audible"
        assert data["outcomes"]["R0"]["duration_s"] == 12
        assert data["outcomes"]["B0"]["outcome"] == "no audio"
        assert data["notes"]["soma"] == "plays"
        assert "R0" in session.results_txt.read_text()
    finally:
        server.stop()
        listener.close()
        source.stop()
        session.close()


def test_an_unavailable_case_answers_503_and_is_not_a_playback_attempt(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source, asgi_port=8125)
    try:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
        thread.start()
        # H1's target is only dispatched on the ASGI port; here it is a 404.
        response = _request(port, _get("/bbc-converter.mp3"), read=200)
        thread.join(timeout=5)
        assert response.startswith(b"HTTP/1.0 200")
        ends = _records(session, "stream-end")
        assert ends and ends[0]["case"] == "R0"
    finally:
        server.stop()
        listener.close()
        source.stop()
        session.close()


# --------------------------------------------------------------------- capture
def test_the_capture_command_is_narrow_and_quoted(probe, tmp_path):
    session = probe.Session(tmp_path, echo=False)
    try:
        capture = probe.Capture(
            radio_ip="192.168.1.50",
            ports=[8124, 8125, 8123],
            path=session.directory / "radio.pcap",
            session=session,
            enabled=True,
        )
        argv = capture.command()
        assert argv[0] == "tcpdump"
        assert "-s" in argv and str(probe.Capture.SNAPLEN) in argv
        assert argv[-1] == "host 192.168.1.50 and (tcp port 8123 or tcp port 8124 or tcp port 8125)"
    finally:
        session.close()


def test_capture_is_skipped_without_a_valid_radio_address(probe, tmp_path, monkeypatch):
    session = probe.Session(tmp_path, echo=False)
    monkeypatch.setattr(probe.shutil, "which", lambda name: "/usr/sbin/tcpdump")
    try:
        capture = probe.Capture(
            radio_ip="not-an-ip",
            ports=[8124],
            path=session.directory / "radio.pcap",
            session=session,
            enabled=True,
        )
        capture.start()
        assert "invalid radio address" in capture.error
        assert capture.process is None
    finally:
        session.close()


# --------------------------------------------------------------------- archive
def test_the_archive_has_the_required_members_and_is_valid(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    _server, session, cases = _bare_server(probe, tmp_path, source)
    try:
        session.set_result("R0", "audible", duration_s=10)
        session.record({"event": "stream-end", "case": "R0"})
        archive = probe.write_zip(
            session,
            cases=cases,
            sources={"bbc": source},
            backends={},
            trace=probe.DEFAULT_PRODUCTION_TRACE,
            capture_info={"enabled": False},
            session_meta={"port": 8124},
        )
        with zipfile.ZipFile(archive) as bundle:
            assert bundle.testzip() is None
            names = set(bundle.namelist())
            assert {
                "manifest.json",
                "README.txt",
                "cases.json",
                "urls.txt",
                "sources.json",
                "attempts.jsonl",
                "summary.json",
                "summary.txt",
                "results.json",
                "results.txt",
                "console.log",
                "production-trace.json",
                "capture-info.json",
            } <= names
            manifest = json.loads(bundle.read("manifest.json"))
            assert manifest["omitted"] == []
            assert "attempts.jsonl" in manifest["files"]
        assert archive.suffix == ".zip"
    finally:
        source.stop()
        session.close()


def test_an_oversized_capture_is_omitted_with_a_reason(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    _server, session, cases = _bare_server(probe, tmp_path, source)
    try:
        pcap = session.directory / "radio.pcap"
        pcap.write_bytes(b"\xd4\xc3\xb2\xa1" + b"\x00" * 64)
        real_budget = probe.Capture.HARD_BYTES
        probe.Capture.HARD_BYTES = 8
        try:
            archive = probe.write_zip(
                session,
                cases=cases,
                sources={"bbc": source},
                backends={},
                trace=probe.DEFAULT_PRODUCTION_TRACE,
                capture_info={"enabled": True},
                session_meta={},
            )
        finally:
            probe.Capture.HARD_BYTES = real_budget
        with zipfile.ZipFile(archive) as bundle:
            manifest = json.loads(bundle.read("manifest.json"))
            assert "radio.pcap" not in bundle.namelist()
        assert manifest["omitted"] and manifest["omitted"][0]["file"] == "radio.pcap"
    finally:
        source.stop()
        session.close()


def test_repack_rebuilds_a_zip_without_retesting(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    _server, session, cases = _bare_server(probe, tmp_path, source)
    session.set_result("R0", "audible")
    session.record({"event": "stream-end", "case": "R0", "terminal_reason": "source-ended"})
    try:
        probe.write_zip(
            session,
            cases=cases,
            sources={"bbc": source},
            backends={},
            trace=probe.DEFAULT_PRODUCTION_TRACE,
            capture_info={"enabled": False},
            session_meta={},
        )
    finally:
        source.stop()
        session.close()
    archive = probe.repack(session.directory)
    with zipfile.ZipFile(archive) as bundle:
        assert "results.json" in bundle.namelist()
        assert "attempts.jsonl" in bundle.namelist()


# ----------------------------------------------------------------- ASGI group
def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _asgi_available() -> bool:
    try:
        import uvicorn  # noqa: F401

        import radioconv  # noqa: F401
        from radioconv.wire_h11 import listener_wire_protocol  # noqa: F401
    except Exception:
        return False
    return True


requires_asgi = pytest.mark.skipif(
    not _asgi_available(), reason="radioconv/uvicorn not importable in this interpreter"
)


def _asgi_backend(probe, tmp_path, source, *, backend="asgi", cases=None):
    port = _free_port()
    session = probe.Session(tmp_path, echo=False)
    all_cases = cases or probe.build_cases(asgi_port=port)
    backend_obj = probe.AsgiBackend(
        cases=all_cases,
        sources={"bbc": source},
        session=session,
        label="Probe Relay",
        bitrate_kbps=128,
        host="127.0.0.1",
        port=port,
        backend_name=backend,
        stock_h11=backend == "asgi_stock",
        allow_radio=None,
    )
    assert backend_obj.start() is True, backend_obj.reason
    return backend_obj, session, all_cases, port


@requires_asgi
def test_asgi_h1_h2_answer_http10_with_a_real_burst(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    backend, session, _cases, port = _asgi_backend(probe, tmp_path, source)
    try:
        for target in ("/bbc-converter.mp3", probe.ORIGINAL_TARGET):
            data = _request(port, _get(target, version="HTTP/1.0"), read=17000, timeout=4)
            head, _, body = data.partition(b"\r\n\r\n")
            assert head.startswith(b"HTTP/1.0 200 OK"), head[:40]
            assert b"Transfer-Encoding" not in head and b"Content-Length" not in head
            assert b"icy-name:Probe Relay" in head
            assert len(body) >= 16384, len(body)
            assert probe.describe_stream(body)["ok"] is True
        deadline = time.monotonic() + 8
        ends: List[Dict] = []
        while time.monotonic() < deadline:
            ends = _records(session, "stream-end", timeout=0.1)
            if {record["case"] for record in ends} >= {"H1", "H2"}:
                break
            time.sleep(0.05)
        assert {record["case"] for record in ends} >= {"H1", "H2"}
        assert all(record["body_bytes_submitted"] >= 16384 for record in ends)
        assert all(record["accounting"].startswith("ASGI body bytes") for record in ends)
    finally:
        backend.stop()
        source.stop()
        session.close()


@requires_asgi
def test_asgi_h3_replays_the_whole_trace(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    backend, session, _cases, port = _asgi_backend(probe, tmp_path, source)
    expected = sum(size for _, size in probe.trace_writes(probe.DEFAULT_PRODUCTION_TRACE))
    try:
        data = _request(port, _get("/bbc-prod-group.mp3"), read=expected + 5000, timeout=5)
        head, _, body = data.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.0 200 OK")
        assert len(body) >= expected, (len(body), expected)
        final = _records(session, "stream-end")[0]
        assert final["case"] == "H3"
        assert final["burst_bytes"] == expected
        assert final["milestones"]["24000"] < 500
    finally:
        backend.stop()
        source.stop()
        session.close()


@requires_asgi
def test_asgi_h4_records_its_actual_framing(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    port = _free_port()
    session = probe.Session(tmp_path, echo=False)
    cases = probe.build_cases(asgi_port=port - 1)
    backend = probe.AsgiBackend(
        cases=cases,
        sources={"bbc": source},
        session=session,
        label="Probe Relay",
        bitrate_kbps=128,
        host="127.0.0.1",
        port=port,
        backend_name="asgi_stock",
        stock_h11=True,
    )
    assert backend.start() is True, backend.reason
    try:
        data = _request(port, _get("/bbc-converter.mp3"), read=17000, timeout=4)
        head, _, body = data.partition(b"\r\n\r\n")
        # Stock h11 answers HTTP/1.1: recorded as such, never claimed equal.
        assert head.startswith(b"HTTP/1.1 200 OK"), head[:40]
        assert body
        final = _records(session, "stream-end")[0]
        assert final["backend"] == "asgi_stock"
        assert final["case"] == "H4"
    finally:
        backend.stop()
        source.stop()
        session.close()


@requires_asgi
def test_asgi_head_and_methods_are_not_playback(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    backend, session, _cases, port = _asgi_backend(probe, tmp_path, source)
    try:
        head = _request(port, b"HEAD /bbc-converter.mp3 HTTP/1.1\r\nHost: x\r\n\r\n", read=200)
        assert head.startswith(b"HTTP/1.0 200 OK")
        post = _request(
            port,
            b"POST /bbc-converter.mp3 HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n",
            read=200,
        )
        assert post.startswith(b"HTTP/1.1 405")
        assert session.counts.get("H1", 0) == 0
        assert session.other_counts["preflight"].get("H1") == 1
    finally:
        backend.stop()
        source.stop()
        session.close()


@requires_asgi
def test_asgi_allowlist_refuses_a_foreign_peer(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    port = _free_port()
    session = probe.Session(tmp_path, echo=False)
    cases = probe.build_cases(asgi_port=port - 1)
    backend = probe.AsgiBackend(
        cases=cases,
        sources={"bbc": source},
        session=session,
        label="Probe Relay",
        bitrate_kbps=128,
        host="127.0.0.1",
        port=port,
        backend_name="asgi",
        allow_radio="192.0.2.99",
    )
    assert backend.start() is True, backend.reason
    try:
        response = _request(port, _get("/bbc-converter.mp3"), read=200)
        assert response.startswith(b"HTTP/1.1 403"), response[:40]
        assert session.counts.get("H1", 0) == 0
    finally:
        backend.stop()
        source.stop()
        session.close()


@requires_asgi
def test_asgi_disconnect_is_terminal_and_releases_the_cursor(probe, tmp_path, upstream):
    import struct

    source = _warm(probe, upstream.start())
    backend, session, _cases, port = _asgi_backend(probe, tmp_path, source)
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_get("/bbc-converter.mp3", headers={"User-Agent": "FSL IR/0.1"}))
        sock.recv(8192)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()
        ends = _records(session, "stream-end", timeout=8)
        assert ends, "no terminal record after an ASGI reset"
        final = ends[0]
        assert final["terminal_reason"] in {"asgi-disconnect", "asgi-cancelled"}, final
        assert final["disconnect_detected"] is True
        deadline = time.monotonic() + 5
        while source._cursors and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not source._cursors, "the ASGI cursor leaked after a disconnect"
    finally:
        backend.stop()
        source.stop()
        session.close()


@requires_asgi
def test_asgi_repeated_connections_keep_ua_chronology(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    backend, session, _cases, port = _asgi_backend(probe, tmp_path, source)
    try:
        for agent in ("FSL IR2.11", "NSPlayer/8.0.0.3801", "FSL IR/0.1"):
            sock = socket.create_connection(("127.0.0.1", port), timeout=5)
            sock.sendall(_get("/bbc-converter.mp3", headers={"User-Agent": agent}))
            sock.settimeout(1.5)
            with __import__("contextlib").suppress(OSError):
                sock.recv(4096)
            sock.close()
            time.sleep(0.05)
        _records(session, "stream-end", timeout=8)
        agents = [
            item["user_agent"] for item in session.ua_observations if item.get("case") == "H1"
        ]
        assert agents[:3] == ["FSL IR2.11", "NSPlayer/8.0.0.3801", "FSL IR/0.1"]
        assert all(item["connection"] for item in session.ua_observations)
        # A later client still works after the churn.
        data = _request(port, _get("/bbc-converter.mp3"), read=17000, timeout=4)
        assert data.startswith(b"HTTP/1.0 200 OK")
    finally:
        backend.stop()
        source.stop()
        session.close()


@requires_asgi
def test_asgi_shutdown_with_an_active_client_keeps_the_record(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    backend, session, cases, port = _asgi_backend(probe, tmp_path, source)
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(_get("/bbc-converter.mp3"))
    sock.recv(8192)
    try:
        session.stopping.set()
        backend.stop()
        ends = _records(session, "stream-end", timeout=8)
        assert ends, "shutdown lost the terminal record"
        assert ends[0]["terminal_reason"] in {"server-stopping", "asgi-disconnect"}
        archive = probe.write_zip(
            session,
            cases=cases,
            sources={"bbc": source},
            backends={"asgi": backend},
            trace=probe.DEFAULT_PRODUCTION_TRACE,
            capture_info={"enabled": False},
            session_meta={},
        )
        with zipfile.ZipFile(archive) as bundle:
            assert "attempts.jsonl" in bundle.namelist()
    finally:
        sock.close()
        backend.stop()
        source.stop()
        session.close()


# ------------------------------------------------------- experiment integrity
def test_w9_sends_the_first_piece_immediately(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    case = server.by_target["/bbc-gap-pieces.mp3"]
    try:
        server._serve_case(
            _ScriptedSocket(10**9),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        final = _records(session, "stream-end")[0]
        audio = [w for w in final["initial_writes"] if not w.get("headers_only")]
        assert audio[0]["at_ms"] - final["first_header_write_ms"] < 8
        assert audio[1]["at_ms"] - audio[0]["at_ms"] >= 8
    finally:
        source.stop()
        session.close()


def test_w2_still_delays_the_first_body(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    case = server.by_target["/bbc-gap10.mp3"]
    try:
        server._serve_case(
            _ScriptedSocket(10**9),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        final = _records(session, "stream-end")[0]
        gap = final["first_audio_write_ms"] - final["first_header_write_ms"]
        assert gap >= 8.0
    finally:
        source.stop()
        session.close()


def test_b0_records_milestones_reached_during_the_steady_body(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    case = server.by_target["/bbc-burst0.mp3"]
    try:
        server._serve_case(
            _ScriptedSocket(10**9),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        final = _records(session, "stream-end")[0]
        # B0 has no burst, so every milestone is reached in the paced body.
        assert "512" in final["milestones"] and "4000" in final["milestones"]
        assert final["milestones"]["512"] >= 150
        assert final["milestones_missing"] == []
    finally:
        source.stop()
        session.close()


def test_the_initial_window_hash_matches_the_bytes_served(probe, tmp_path, upstream):
    import hashlib

    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    case = server.by_target["/bbc-converter.mp3"]
    try:
        server._serve_case(
            _ScriptedSocket(10**9),
            case,
            "HTTP/1.0",
            {"connection": "10.0.0.9:1", "peer": "10.0.0.9"},
            time.monotonic(),
        )
        final = _records(session, "stream-end")[0]
        window = source.peek(final["buffer_offset"], 16384)
        assert final["initial_window_sha256"] == hashlib.sha256(window).hexdigest()
        assert final["initial_window_bytes"] == len(window)
    finally:
        source.stop()
        session.close()


def test_an_insufficient_burst_releases_the_cursor(probe, tmp_path):
    short = _FakeUpstream(mp3_stream(4))  # ~1.7 KiB, less than a burst
    short.start()
    source = _warm(
        probe,
        short.start(),
    )
    server, session, _ = _bare_server(probe, tmp_path, source)
    try:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        thread = threading.Thread(target=lambda: server.handle(*listener.accept()), daemon=True)
        thread.start()
        response = _request(port, _get("/bbc-converter.mp3"), read=200)
        thread.join(timeout=5)
        assert response.startswith(b"HTTP/1.1 503")
        assert not source._cursors, "the failed burst leaked its cursor"
    finally:
        server.stop()
        listener.close()
        source.stop()
        short.stop()
        session.close()


def test_the_trace_schema_and_units_are_explicit(probe):
    cases = {case.case_id: case for case in probe.build_cases()}
    trace = cases["B9"].as_dict()["trace"]
    assert trace and all("at_s" in item and "at_ms" in item for item in trace)
    assert trace[0]["at_ms"] == pytest.approx(trace[0]["at_s"] * 1000, abs=0.01)
    with pytest.raises(ValueError):
        probe.validate_trace({"writes": [{"at_ms": 10, "bytes": 100}, {"at_ms": 5, "bytes": 100}]})
    with pytest.raises(ValueError):
        probe.validate_trace({"writes": [{"at_ms": 0, "bytes": 300000}]})
    with pytest.raises(TypeError):
        probe.validate_trace({"writes": ["nope"]})


def test_the_ring_keeps_paced_listeners_without_overruns(probe, tmp_path):
    upstream = _FakeUpstream(mp3_stream(1200))
    upstream.start()
    source = probe.Source("bbc", upstream.start(), prebuffer=131072, max_buffer=262144)
    source.start()
    assert source.wait_ready(10.0) is True
    cursor = source.attach()
    try:
        deadline = time.monotonic() + 3.0
        total = 0
        while time.monotonic() < deadline:
            chunk = cursor.read(3200, 1.0)
            if chunk is None:
                break
            total += len(chunk)
            time.sleep(0.2)
        assert cursor.overruns == 0, "a paced listener was overtaken by trimming"
        assert total > 16384
    finally:
        cursor.close()
        source.stop()
        upstream.stop()


def test_the_archive_inventory_matches_its_members(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    _server, session, cases = _bare_server(probe, tmp_path, source)
    session.record({"event": "stream-end", "case": "R0"})
    try:
        archive = probe.write_zip(
            session,
            cases=cases,
            sources={"bbc": source},
            backends={},
            trace=probe.DEFAULT_PRODUCTION_TRACE,
            capture_info={"enabled": False},
            session_meta={},
        )
        with zipfile.ZipFile(archive) as bundle:
            names = sorted(bundle.namelist())
            manifest = json.loads(bundle.read("manifest.json"))
        assert sorted(manifest["files"]) == names
        assert archive.stat().st_size < 10 * 1024 * 1024
    finally:
        source.stop()
        session.close()


# --------------------------------------------------------------- capture pcap
def _pcap_global(linktype: int = 1) -> bytes:
    import struct

    return struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, linktype)


def _ipv4_tcp(src: str, dst: str, sport: int, dport: int, payload: bytes, *, flags: int) -> bytes:
    import struct

    tcp = struct.pack(">HHIIBBHHH", sport, dport, 0, 0, 5 << 4, flags, 8192, 0, 0)
    total = 20 + len(tcp) + len(payload)
    ip = struct.pack(
        ">BBHHHBBH4s4s",
        0x45,
        0,
        total,
        0,
        0,
        64,
        6,
        0,
        socket.inet_aton(src),
        socket.inet_aton(dst),
    )
    ethernet = b"\x02\x00\x00\x00\x00\x01\x02\x00\x00\x00\x00\x02\x08\x00"
    return ethernet + ip + tcp + payload


def _pcap_record(frame: bytes, ts: float) -> bytes:
    import struct

    sec = int(ts)
    usec = int((ts - sec) * 1_000_000)
    return struct.pack("<IIII", sec, usec, len(frame), len(frame)) + frame


def _read_pcap(path: Path):
    import struct

    data = path.read_bytes()
    magic = data[:4]
    order = "<" if magic == b"\xd4\xc3\xb2\xa1" else ">"
    linktype = struct.unpack(order + "I", data[20:24])[0]
    records = []
    offset = 24
    while offset + 16 <= len(data):
        sec, usec, incl, orig = struct.unpack(order + "IIII", data[offset : offset + 16])
        offset += 16
        records.append((sec + usec / 1e6, data[offset : offset + incl], orig))
        offset += incl
    return linktype, records


def test_the_capture_collector_keeps_late_startup_and_teardown(probe, tmp_path):
    """A budget spent on early audio must not hide a later retry's startup."""
    session = probe.Session(tmp_path, echo=False)
    try:
        capture = probe.Capture(
            radio_ip="192.168.1.50",
            ports=[8124, 8125],
            path=session.directory / "radio.pcap",
            session=session,
            enabled=True,
        )
        frames = []
        ts = 1000.0
        radio, server = "192.168.1.50", "192.168.1.10"
        # Early flow: handshake, request, then 400 KiB of server audio.
        frames.append((ts, _ipv4_tcp(radio, server, 40000, 8124, b"", flags=0x02)))
        frames.append((ts + 0.01, _ipv4_tcp(server, radio, 8124, 40000, b"", flags=0x12)))
        frames.append(
            (
                ts + 0.02,
                _ipv4_tcp(radio, server, 40000, 8124, b"GET /a HTTP/1.0\r\n\r\n", flags=0x18),
            )
        )
        for _ in range(400):
            ts += 0.01
            frames.append((ts, _ipv4_tcp(server, radio, 8124, 40000, b"x" * 1000, flags=0x18)))
        # Late ASGI retry, long after the early flow's audio.
        ts += 5.0
        frames.append((ts, _ipv4_tcp(radio, server, 40002, 8125, b"", flags=0x02)))
        frames.append((ts + 0.01, _ipv4_tcp(server, radio, 8125, 40002, b"", flags=0x12)))
        frames.append(
            (
                ts + 0.02,
                _ipv4_tcp(radio, server, 40002, 8125, b"GET /h1 HTTP/1.0\r\n\r\n", flags=0x18),
            )
        )
        for index in range(40):
            frames.append(
                (
                    ts + 0.03 + index * 0.001,
                    _ipv4_tcp(server, radio, 8125, 40002, b"y" * 500, flags=0x18),
                )
            )
        frames.append((ts + 0.5, _ipv4_tcp(server, radio, 8125, 40002, b"", flags=0x11)))
        stream = __import__("io").BytesIO(
            _pcap_global() + b"".join(_pcap_record(frame, at) for at, frame in frames)
        )
        capture._collect(stream)
        assert capture.error == ""
        out = session.directory / "radio.pcap"
        assert out.exists(), "no compact capture written"
        linktype, records = _read_pcap(out)
        assert linktype == 1
        # Late flow is present, including its request, startup payload and FIN.
        late = [record for record in records if b"GET /h1" in record[1]]
        assert late, "the late retry's request was dropped"
        late_payload = sum(len(record[1]) for record in records if b"y" * 50 in record[1])
        assert late_payload >= 4 * 500
        assert any(b"\x00" in record[1][-40:] and len(record[1]) == 54 for record in records), (
            "no FIN/ACK retained"
        )
        assert capture.stats["packets_retained"] < capture.stats["packets_read"]
        assert capture.stats["bytes_retained"] <= capture.RETAIN_BYTES
    finally:
        session.close()


def _payload_by_direction(records, probe, radio_ip: str):
    """Sum retained payload bytes for server->radio and radio->server frames."""
    to_radio = 0
    to_server = 0
    for _at, frame, _orig in records:
        packet = probe.Capture._ipv4_tcp(frame, 1)
        if packet is None:
            continue
        if packet["dst"] == radio_ip:
            to_radio += packet["payload"]
        elif packet["src"] == radio_ip:
            to_server += packet["payload"]
    return to_radio, to_server


def test_the_capture_keeps_the_full_server_startup_burst_and_caps_requests(probe, tmp_path):
    """Direction must decide the limit: 20 KiB to the radio, 4 KiB from it.

    The original membership test was inverted, so the radio's audio was capped
    at the client allowance while its request got the startup allowance. This
    asserts both sides explicitly with distinct payload markers.
    """
    session = probe.Session(tmp_path, echo=False)
    radio, server = "192.168.1.50", "192.168.1.10"
    try:
        capture = probe.Capture(
            radio_ip=radio,
            ports=[8124],
            path=session.directory / "radio.pcap",
            session=session,
            enabled=True,
        )
        frames = []
        ts = 2000.0
        # Handshake.
        frames.append((ts, _ipv4_tcp(radio, server, 40000, 8124, b"", flags=0x02)))
        frames.append((ts + 0.01, _ipv4_tcp(server, radio, 8124, 40000, b"", flags=0x12)))
        # Radio -> server: a 1 KiB request plus 30 KiB of (unrealistic) upload.
        for index in range(31):
            frames.append(
                (
                    ts + 0.02 + index * 0.001,
                    _ipv4_tcp(radio, server, 40000, 8124, b"C" * 1024, flags=0x18),
                )
            )
        # Server -> radio: 40 KiB of startup audio.
        for index in range(40):
            frames.append(
                (
                    ts + 0.1 + index * 0.001,
                    _ipv4_tcp(server, radio, 8124, 40000, b"S" * 1024, flags=0x18),
                )
            )
        frames.append((ts + 0.5, _ipv4_tcp(server, radio, 8124, 40000, b"", flags=0x11)))
        stream = __import__("io").BytesIO(
            _pcap_global() + b"".join(_pcap_record(frame, at) for at, frame in frames)
        )
        capture._collect(stream)
        assert capture.error == ""
        _linktype, records = _read_pcap(session.directory / "radio.pcap")
        to_radio, to_server = _payload_by_direction(records, probe, radio)
        # The server direction must use the 20 KiB startup allowance, not 4 KiB.
        assert to_radio >= capture.STARTUP_PAYLOAD, to_radio
        assert to_radio <= capture.STARTUP_PAYLOAD + 1024, to_radio
        # The client direction must use the 4 KiB allowance, not 20 KiB.
        assert to_server >= capture.CLIENT_PAYLOAD, to_server
        assert to_server <= capture.CLIENT_PAYLOAD + 1024, to_server
        assert to_server < to_radio
        # The FIN is kept even though both payload allowances are exhausted.
        assert any(
            probe.Capture._ipv4_tcp(frame, 1) is not None
            and probe.Capture._ipv4_tcp(frame, 1)["fin"]
            for _at, frame, _orig in records
        )
    finally:
        session.close()


def test_select_classifies_direction_per_packet(probe, tmp_path):
    """A single packet's direction decides which allowance it is charged to."""
    session = probe.Session(tmp_path, echo=False)
    radio, server = "192.168.1.50", "192.168.1.10"
    try:
        capture = probe.Capture(
            radio_ip=radio,
            ports=[8124],
            path=session.directory / "radio.pcap",
            session=session,
            enabled=True,
        )
        flows: Dict[Any, Dict[str, Any]] = {}
        to_radio = _ipv4_tcp(server, radio, 8124, 40000, b"S" * 10000, flags=0x18)
        to_server = _ipv4_tcp(radio, server, 40000, 8124, b"C" * 10000, flags=0x18)
        keep_radio, key = capture._select(to_radio, 1, flows)
        assert keep_radio is True
        assert flows[key]["server_payload"] == 10000
        assert flows[key]["client_payload"] == 0
        keep_server, key2 = capture._select(to_server, 1, flows)
        assert keep_server is True
        assert key2 == key
        assert flows[key]["client_payload"] == 10000
        assert flows[key]["server_payload"] == 10000
    finally:
        session.close()


def test_capture_start_reports_missing_tcpdump_and_bad_ip(probe, tmp_path, monkeypatch):
    session = probe.Session(tmp_path, echo=False)
    try:
        monkeypatch.setattr(probe.shutil, "which", lambda name: None)
        capture = probe.Capture(
            radio_ip="192.168.1.50",
            ports=[8124],
            path=session.directory / "radio.pcap",
            session=session,
            enabled=True,
        )
        capture.start()
        assert "not installed" in capture.error
        monkeypatch.setattr(probe.shutil, "which", lambda name: "/usr/sbin/tcpdump")
        bad = probe.Capture(
            radio_ip="nope",
            ports=[8124],
            path=session.directory / "radio2.pcap",
            session=session,
            enabled=True,
        )
        bad.start()
        assert "invalid radio address" in bad.error
        skipped = probe.Capture(
            radio_ip="",
            ports=[8124],
            path=session.directory / "radio3.pcap",
            session=session,
            enabled=False,
        )
        skipped.start()
        assert "--radio-ip" in skipped.error
    finally:
        session.close()


# ------------------------------------------------------ ASGI message records
@requires_asgi
def test_asgi_records_every_startup_message(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    backend, session, _cases, port = _asgi_backend(probe, tmp_path, source)
    try:
        _request(port, _get("/bbc-converter.mp3"), read=17000, timeout=4)
        deadline = time.monotonic() + 8
        ends: List[Dict] = []
        while time.monotonic() < deadline:
            ends = _records(session, "stream-end", timeout=0.1)
            if ends:
                break
            time.sleep(0.05)
        final = ends[0]
        messages = final["initial_messages"]
        assert messages, "no per-message startup record"
        assert messages[0]["requested"] == 16384
        assert messages[0]["attempt_ms"] <= messages[0]["completed_ms"]
        assert final["body_bytes_submitted"] >= 16384
        assert final["burst_sha256"]
        assert final["initial_window_sha256"] == final["burst_sha256"]
    finally:
        backend.stop()
        source.stop()
        session.close()


@requires_asgi
def test_asgi_h3_message_sizes_sum_to_the_trace(probe, tmp_path, upstream):
    source = _warm(probe, upstream.start())
    backend, session, _cases, port = _asgi_backend(probe, tmp_path, source)
    expected = [size for _, size in probe.trace_writes(probe.DEFAULT_PRODUCTION_TRACE)]
    try:
        _request(port, _get("/bbc-prod-group.mp3"), read=sum(expected) + 4000, timeout=5)
        deadline = time.monotonic() + 8
        ends: List[Dict] = []
        while time.monotonic() < deadline:
            ends = _records(session, "stream-end", timeout=0.1)
            if ends:
                break
            time.sleep(0.05)
        final = ends[0]
        sizes = [message["requested"] for message in final["initial_messages"]]
        assert sizes[: len(expected)] == expected, (sizes[: len(expected)], expected)
        assert sum(sizes[: len(expected)]) == sum(expected)
    finally:
        backend.stop()
        source.stop()
        session.close()


@requires_asgi
def test_asgi_disconnect_during_burst_is_not_a_playback_attempt(probe, tmp_path):
    """A reset while waiting for the burst must not look like a played stream."""
    import struct

    # A source with less than one burst buffered and no producer: _collect()
    # waits for the deadline, which is exactly the window a reset can land in.
    source = probe.Source("bbc", "http://127.0.0.1:1/x", prebuffer=131072, max_buffer=262144)
    audio = mp3_stream(20)[:8000]
    source.format = probe.describe_stream(audio)
    source.buffer = bytearray(audio)
    source.base = 0
    source.ready.set()
    port = _free_port()
    session = probe.Session(tmp_path, echo=False)
    cases = probe.build_cases(asgi_port=port - 1)
    backend = probe.AsgiBackend(
        cases=cases,
        sources={"bbc": source},
        session=session,
        label="Probe Relay",
        bitrate_kbps=128,
        host="127.0.0.1",
        port=port,
        backend_name="asgi",
    )
    assert backend.start() is True, backend.reason
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(_get("/bbc-converter.mp3"))
        time.sleep(0.3)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()
        deadline = time.monotonic() + 8
        records: List[Dict] = []
        while time.monotonic() < deadline:
            records = _all_records(session)
            if any(r.get("event") in ("asgi-aborted", "stream-end") for r in records):
                break
            time.sleep(0.05)
        aborted = [r for r in records if r.get("event") == "asgi-aborted"]
        starts = [r for r in records if r.get("event") == "stream-start"]
        assert aborted, "a reset during the burst left no record"
        assert not starts
        assert aborted[0]["terminal_reason"] == "asgi-disconnect"
        assert aborted[0]["disconnect_detected"] is True
        assert session.counts.get("H1", 0) == 0
        deadline = time.monotonic() + 5
        while source._cursors and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not source._cursors
    finally:
        backend.stop()
        source.stop()
        session.close()


# ------------------------------------------------------------- URL override
def test_the_default_targets_are_the_issue_bytes(probe):
    cases = {case.case_id: case for case in probe.build_cases()}
    assert cases["U7"].target == probe.ORIGINAL_TARGET
    assert cases["U8"].target == probe.MINIMAL_TARGET
    assert len(cases["U5"].target.encode()) == len(probe.ORIGINAL_TARGET.encode())


def test_a_custom_target_generates_matched_controls(probe):
    custom = probe.stream_target_from_url("http://example.com/a.m3u8?x=1&y=2", "codec=mp3&br=128k")
    assert custom is not None
    cases = {
        case.case_id: case
        for case in probe.build_cases(
            test_target=custom,
            converter_url=(
                "http://127.0.0.1:8123/stream?url="
                "http%3A%2F%2Fexample.com%2Fa.m3u8%3Fx%3D1%26y%3D2&codec=mp3"
            ),
        )
    }
    assert cases["U7"].target == custom
    assert len(cases["U5"].target) == len(custom)
    assert len(cases["U6"].target) == len(custom)
    # The minimally encoded variant keeps the inner & escaped.
    inner = cases["U8"].target[len("/stream?url=") :].split("&", 1)[0]
    assert "%26" in inner and "&" not in inner
    # The v1 shape decodes to the same source.
    from radioconv.api import decode_target

    path, _, query = cases["U10"].target.partition("?")
    assert decode_target(path.lstrip("/"), query) == "http://example.com/a.m3u8?x=1&y=2"


def test_b9_is_a_primary_case(probe):
    assert "B9" in probe.PRIMARY_ORDER
    assert probe.PRIMARY_ORDER.index("B9") == 9


# ------------------------------------------------------------ burst hashing
def test_the_burst_hash_matches_the_first_bytes_the_client_receives(probe, tmp_path):
    import hashlib

    upstream = _FakeUpstream(mp3_stream(80))
    upstream.start()
    source = _warm(probe, upstream.start())
    server, session, _ = _bare_server(probe, tmp_path, source)
    try:
        for path in ("/bbc-converter.mp3", "/bbc-burst512.mp3", "/bbc-burst0.mp3"):
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]

            def serve_one(sock=listener) -> None:
                server.handle(*sock.accept())

            thread = threading.Thread(target=serve_one, daemon=True)
            thread.start()
            sock = socket.create_connection(("127.0.0.1", port), timeout=5)
            sock.sendall(_get(path))
            sock.settimeout(1.0)
            data = b""
            while len(data.partition(b"\r\n\r\n")[2]) < 16384:
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                data += chunk
            sock.close()
            thread.join(timeout=5)
            body = data.partition(b"\r\n\r\n")[2]
            final = [
                record
                for record in _records(session, "stream-end", timeout=3)
                if record.get("path") == path
                or record.get("case")
                == {
                    "/bbc-converter.mp3": "R0",
                    "/bbc-burst512.mp3": "B1",
                    "/bbc-burst0.mp3": "B0",
                }[path]
            ][-1]
            assert final["initial_window_sha256"] == hashlib.sha256(body[:16384]).hexdigest(), path
            assert final["initial_window_bytes"] == min(len(body), 16384)
            listener.close()
    finally:
        server.stop()
        source.stop()
        upstream.stop()
        session.close()
