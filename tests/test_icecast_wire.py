"""Raw-socket tests for the listener-facing Icecast wire profile.

These deliberately do not use ``httpx`` or ``TestClient`` for the live
responses.  Both hide the two things this change is about: the status line and
the body framing.  A response can look perfect through a decoded client while
still being ``HTTP/1.1`` + ``Transfer-Encoding: chunked`` on the wire, which is
exactly what the Pure Elan Connect+ report is about.

The fixtures are real: ``hls_server`` generates genuine MP3/ADTS HLS with
FFmpeg, ``live_server`` runs the real app under the real protocol adapter, and
the reference values in the assertions come from a stock Icecast 2.4.4 capture
(see ``scripts/capture-icecast-reference.py`` and the PR description).
"""

from __future__ import annotations

import http.server
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import ClassVar, Dict, List, Optional, Tuple
from urllib.parse import quote, urlsplit

import h11
import httpx
import pytest
from conftest import build_hls, canned_station, ffmpeg_binary, serving

from radioconv import __version__
from radioconv.api import decode_target
from radioconv.config import Settings
from radioconv.wire import WIRE_PROFILE_ICECAST, WIRE_PROFILE_SCOPE_KEY
from radioconv.wire_h11 import _IcecastConnection, listener_wire_protocol


# --------------------------------------------------------------- raw client
@dataclass
class RawResponse:
    status_line: str
    headers: List[Tuple[str, str]]
    body: bytes
    closed: bool
    raw_header: bytes = b""

    def header(self, name: str) -> Optional[str]:
        wanted = name.lower()
        for key, value in self.headers:
            if key.lower() == wanted:
                return value
        return None

    def header_names(self) -> List[str]:
        return [key for key, _ in self.headers]


def _port(base_url: str) -> int:
    return urlsplit(base_url).port or 0


def _read_until(sock: socket.socket, data: bytes, marker: bytes, deadline: float) -> bytes:
    while marker not in data and time.monotonic() < deadline:
        try:
            chunk = sock.recv(65536)
        except socket.timeout:
            continue
        if not chunk:
            break
        data += chunk
    return data


def raw_request(
    port: int,
    request: bytes,
    *,
    body_at_least: Optional[int] = None,
    timeout: float = 20.0,
    close_after: bool = True,
) -> RawResponse:
    """Send *request* and read the response as bytes.

    ``body_at_least`` stops reading a live response once enough body has
    arrived (the stream is indefinite by design); without it the function
    reads to EOF, which is what the lifecycle tests need.
    """
    deadline = time.monotonic() + timeout
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    sock.settimeout(0.5)
    try:
        sock.sendall(request)
        data = _read_until(sock, b"", b"\r\n\r\n", deadline)
        head, sep, body = data.partition(b"\r\n\r\n")
        if not sep:
            return RawResponse("", [], b"", False)

        lines = head.decode("latin-1").split("\r\n")
        headers: List[Tuple[str, str]] = []
        for line in lines[1:]:
            if not line:
                continue
            name, _, value = line.partition(":")
            headers.append((name, value.strip()))

        def value_of(name: str) -> Optional[str]:
            wanted = name.lower()
            for key, item in headers:
                if key.lower() == wanted:
                    return item
            return None

        is_head = request.lstrip().upper().startswith(b"HEAD ")
        content_length = value_of("content-length")
        transfer_encoding = (value_of("transfer-encoding") or "").lower()
        closed = False
        while True:
            if body_at_least is not None and len(body) >= body_at_least:
                break
            if is_head:
                break
            if content_length is not None and len(body) >= int(content_length):
                break
            if transfer_encoding == "chunked" and body.endswith(b"0\r\n\r\n"):
                break
            if time.monotonic() >= deadline:
                break
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                closed = True
                break
            body += chunk
        return RawResponse(lines[0], headers, body, closed, head + sep)
    finally:
        if close_after:
            sock.close()


def _get(path: str, version: str = "HTTP/1.1", headers: Optional[Dict[str, str]] = None) -> bytes:
    lines = [f"GET {path} {version}"]
    if version != "HTTP/1.0":
        lines.append("Host: radio.local:8123")
    for key, value in (headers or {}).items():
        lines.append(f"{key}: {value}")
    lines.append("")
    lines.append("")
    return "\r\n".join(lines).encode("latin-1")


def _stream_path(url: str, **params: str) -> str:
    query = f"url={quote(url, safe='')}"
    for key, value in params.items():
        query += f"&{key}={quote(value, safe='')}"
    return f"/stream?{query}"


def _audio_starts_on_a_frame(body: bytes) -> bool:
    # MP3 and ADTS both begin with an 11-bit frame sync. A chunk-size line
    # ("1a2b\r\n") can never look like this, which is the point.
    return len(body) >= 2 and body[0] == 0xFF and (body[1] & 0xE0) == 0xE0


def _decode_audio(data: bytes, suffix: str) -> None:
    with tempfile.NamedTemporaryFile(suffix=suffix) as handle:
        handle.write(data)
        handle.flush()
        result = subprocess.run(
            [
                ffmpeg_binary(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                handle.name,
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            timeout=60,
        )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert b"Invalid data" not in result.stderr, result.stderr.decode("utf-8", "replace")


def _split_icy(body: bytes, metaint: int) -> Tuple[bytes, List[bytes]]:
    """Strip ICY blocks from *body*, returning the audio and the raw blocks."""
    audio = bytearray()
    blocks: List[bytes] = []
    offset = 0
    while offset < len(body):
        take = min(metaint, len(body) - offset)
        audio += body[offset : offset + take]
        offset += take
        if offset >= len(body):
            break
        length = body[offset]
        offset += 1
        end = offset + length * 16
        if end > len(body):
            break
        blocks.append(body[offset:end])
        offset = end
    return bytes(audio), blocks


# ------------------------------------------------------------------- wire shape
def test_live_response_is_http10_and_connection_delimited(live_server, hls_server):
    aac_url, _ = hls_server
    response = raw_request(
        _port(live_server),
        _get(_stream_path(aac_url), headers={"Connection": "close"}),
        body_at_least=80_000,
    )

    assert response.status_line == "HTTP/1.0 200 OK"
    # Conventional spelling, not Starlette's lower-cased dict keys.
    names = response.header_names()
    for expected in (
        "Content-Type",
        "Connection",
        "Cache-Control",
        "Expires",
        "Pragma",
        "icy-name",
        "icy-description",
    ):
        assert expected in names, f"missing {expected}: {names}"

    assert response.header("content-type") == "audio/mpeg"
    assert response.header("cache-control") == "no-cache, no-store"
    assert response.header("expires") == "Mon, 26 Jul 1997 05:00:00 GMT"
    assert response.header("pragma") == "no-cache"
    connection = response.header("connection")
    assert connection is not None and connection.lower() == "close"
    server_headers = [name for name in names if name.lower() == "server"]
    assert server_headers == ["Server"], f"expected exactly one Server header, got {server_headers}"
    assert response.header("server") == f"HLS-Radio-Converter/{__version__}"

    # Nothing that would turn the audio into an HTTP message body.
    assert response.header("transfer-encoding") is None
    assert response.header("content-length") is None
    assert response.header("trailer") is None
    assert response.header("accept-ranges") is None

    # Profile D is the default: the full station header set, written with
    # Icecast's no-space formatting. `icy-url` is converter information, not a
    # claimed station website - see docs/icecast-wire.md.
    assert response.header("icy-url") == "https://github.com/clifarr/HLS-Radio-Converter"
    assert response.header("icy-genre") == "Various"
    assert response.header("icy-pub") == "0"
    raw = response.raw_header
    assert b"\r\nicy-name:" in raw and b"\r\nicy-name: " not in raw, (
        "the ICY fields are not in Icecast's no-space form"
    )
    assert b"\r\nContent-Type: " in raw, "an ordinary field lost its standard spacing"

    assert _audio_starts_on_a_frame(response.body)
    assert b"\r\n0\r\n\r\n" not in response.body, "an HTTP chunk terminator reached the radio"
    _decode_audio(response.body, ".mp3")


@pytest.mark.parametrize(
    "version,route,with_host",
    [
        ("HTTP/1.1", "query", True),
        ("HTTP/1.1", "compat", True),
        ("HTTP/1.0", "query", False),
        ("HTTP/1.0", "compat", True),
    ],
)
def test_both_url_shapes_work_on_http10_and_http11(
    live_server, hls_server, version, route, with_host
):
    aac_url, mp3_url = hls_server
    url = mp3_url or aac_url
    if route == "query":
        path = _stream_path(url)
    else:
        path = "/" + quote(url, safe="")

    lines = [f"GET {path} {version}"]
    if with_host:
        lines.append("Host: radio.local:8123")
    lines.append("")
    lines.append("")
    response = raw_request(_port(live_server), "\r\n".join(lines).encode(), body_at_least=40_000)

    assert response.status_line == "HTTP/1.0 200 OK"
    assert response.header("content-type") in ("audio/mpeg", "audio/aac")
    assert response.header("transfer-encoding") is None
    assert response.header("content-length") is None
    assert _audio_starts_on_a_frame(response.body)


def test_aac_passthrough_is_announced_as_audio_aac(live_server, hls_server):
    aac_url, _ = hls_server
    response = raw_request(
        _port(live_server),
        _get(_stream_path(aac_url, codec="adts"), headers={"Connection": "close"}),
        body_at_least=40_000,
    )
    assert response.status_line == "HTTP/1.0 200 OK"
    assert response.header("content-type") == "audio/aac"
    assert response.header("transfer-encoding") is None
    assert response.header("content-length") is None
    assert _audio_starts_on_a_frame(response.body)
    _decode_audio(response.body, ".aac")


def test_a_meaningful_icy_br_is_advertised_or_omitted(live_server, hls_server):
    """Never the configured transcode rate on a forwarded stream."""
    _, mp3_url = hls_server
    if not mp3_url:
        pytest.skip("this ffmpeg build has no libmp3lame")  # ty: ignore[too-many-positional-arguments]

    response = raw_request(
        _port(live_server),
        _get(_stream_path(mp3_url), headers={"Connection": "close"}),
        body_at_least=40_000,
    )
    value = response.header("icy-br")
    # A 192 kbit/s source forwarded untouched; the shipped default is also 192,
    # so the test can only prove the header is a sane number, not that it came
    # from the measurement rather than the setting.
    assert value is None or value.isdigit()
    if value is not None:
        assert 32 <= int(value) <= 512


# --------------------------------------------------------------------- metadata
def test_metadata_requested_declares_a_grid_and_inserts_on_it(live_server, hls_server):
    aac_url, _ = hls_server
    response = raw_request(
        _port(live_server),
        _get(
            _stream_path(aac_url),
            headers={
                "Icy-MetaData": "1",
                "User-Agent": "NSPlayer/8.0.0.3801",
                "Connection": "close",
            },
        ),
        body_at_least=40_000,
    )
    metaint_text = response.header("icy-metaint")
    assert metaint_text is not None
    metaint = int(metaint_text)
    assert metaint > 0

    audio, blocks = _split_icy(response.body, metaint)
    assert len(audio) >= metaint
    assert blocks, "the declared grid carried no metadata block"
    for block in blocks:
        assert block.startswith(b"StreamTitle='")
        assert block.rstrip(b"\x00").endswith(b"';")
    _decode_audio(audio, ".mp3")


def test_metadata_not_requested_is_plain_audio(live_server, hls_server):
    aac_url, _ = hls_server
    response = raw_request(
        _port(live_server),
        _get(
            _stream_path(aac_url),
            headers={"User-Agent": "FSL IR2.10", "Connection": "close"},
        ),
        body_at_least=80_000,
    )
    assert response.header("icy-metaint") is None
    assert b"StreamTitle='" not in response.body
    _decode_audio(response.body, ".mp3")


def test_metadata_off_in_settings_beats_the_request(hls_server):
    aac_url, _ = hls_server
    with serving(
        Settings(
            host="127.0.0.1",
            log_level="WARNING",
            icy_song_metadata=False,
            linger_seconds=0.3,
            stall_timeout=15.0,
        )
    ) as base:
        response = raw_request(
            _port(base),
            _get(
                _stream_path(aac_url),
                headers={"Icy-MetaData": "1", "Connection": "close"},
            ),
            body_at_least=40_000,
        )
    assert response.status_line == "HTTP/1.0 200 OK"
    assert response.header("icy-metaint") is None
    assert b"StreamTitle='" not in response.body


def test_two_listeners_can_disagree_about_metadata(live_server, hls_server):
    """One station, two sockets: the grid is per request, not per session."""
    aac_url, _ = hls_server
    port = _port(live_server)
    with_meta = socket.create_connection(("127.0.0.1", port), timeout=20)
    without = socket.create_connection(("127.0.0.1", port), timeout=20)
    try:
        with_meta.sendall(
            _get(
                _stream_path(aac_url),
                headers={"Icy-MetaData": "1", "Connection": "close"},
            )
        )
        without.sendall(_get(_stream_path(aac_url), headers={"Connection": "close"}))

        def read_some(sock: socket.socket, amount: int) -> bytes:
            data = b""
            sock.settimeout(10)
            while len(data) < amount:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
            return data

        meta_data = read_some(with_meta, 50_000)
        plain_data = read_some(without, 50_000)
    finally:
        with_meta.close()
        without.close()

    meta_head, _, meta_body = meta_data.partition(b"\r\n\r\n")
    plain_head, _, plain_body = plain_data.partition(b"\r\n\r\n")
    assert b"icy-metaint" in meta_head
    assert b"icy-metaint" not in plain_head
    assert b"StreamTitle='" in meta_body
    assert b"StreamTitle='" not in plain_body


# -------------------------------------------------------------------- lifecycle
def test_client_disconnect_releases_the_listener(hls_server):
    aac_url, _ = hls_server
    with serving(
        Settings(
            host="127.0.0.1",
            log_level="WARNING",
            linger_seconds=0.2,
            stall_timeout=15.0,
            max_sessions=2,
        )
    ) as base:
        port = _port(base)
        sock = socket.create_connection(("127.0.0.1", port), timeout=20)
        sock.sendall(_get(_stream_path(aac_url), headers={"Connection": "close"}))
        sock.settimeout(10)
        assert sock.recv(4096)
        sock.close()

        deadline = time.time() + 15
        while time.time() < deadline:
            body = httpx.get(base + "/health", timeout=5).json()
            if body["streams"]["listeners"] == 0 and body["streams"]["sessions"] == 0:
                break
            time.sleep(0.25)
        assert body["streams"]["listeners"] == 0
        assert body["streams"]["sessions"] == 0


def test_service_shutdown_closes_a_live_connection(hls_server):
    """A shutdown must end the body and close the socket, not leave it open."""
    aac_url, _ = hls_server
    import threading

    import uvicorn

    from radioconv.api import create_app

    # `port=0` is rejected by the settings validator; ask for a free one first.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    settings = Settings(host="127.0.0.1", port=port, log_level="WARNING", linger_seconds=0.2)
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(settings),
            host="127.0.0.1",
            port=port,
            # The graceful-shutdown timeout deliberately cancels the live task;
            # Uvicorn logs that cancellation as an ASGI error. It is the
            # expected mechanism here, not a failure, so keep it out of the
            # test output.
            log_level="critical",
            loop="asyncio",
            http=listener_wire_protocol(),
            server_header=False,
            # A live response never completes on its own, so Uvicorn's graceful
            # shutdown has to cancel it. The shipped service uses 10s; the test
            # does not need to wait that long to prove the socket closes.
            timeout_graceful_shutdown=2,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while time.time() < deadline and not server.started:
        time.sleep(0.05)
    assert server.started

    sock = socket.create_connection(("127.0.0.1", port), timeout=20)
    try:
        sock.sendall(_get(_stream_path(aac_url), headers={"Connection": "close"}))
        sock.settimeout(10)
        first = sock.recv(65536)
        assert first
        server.should_exit = True
        rest = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            rest += chunk
        assert b"\r\n0\r\n\r\n" not in rest
    finally:
        sock.close()
        server.should_exit = True
        thread.join(timeout=15)


def test_pipelined_second_request_cannot_contaminate_the_body(live_server, hls_server):
    aac_url, _ = hls_server
    port = _port(live_server)
    request = (
        _get(_stream_path(aac_url), headers={"Connection": "close"})
        + b"GET /health HTTP/1.1\r\nHost: radio.local:8123\r\n\r\n"
    )
    response = raw_request(port, request, body_at_least=40_000)
    assert response.status_line == "HTTP/1.0 200 OK"
    assert b"HTTP/1.1" not in response.body
    assert b'"status"' not in response.body
    assert _audio_starts_on_a_frame(response.body)


def test_a_server_injected_header_cannot_duplicate_the_live_one():
    """Uvicorn's own `Server: uvicorn` is removed from the marked response."""

    class _Protocol:
        scope: ClassVar[Dict[str, str]] = {WIRE_PROFILE_SCOPE_KEY: WIRE_PROFILE_ICECAST}

    conn = _IcecastConnection(h11.SERVER, 16_384, protocol=_Protocol())
    conn.their_http_version = b"1.1"
    conn._request_method = b"GET"
    response = h11.Response(
        status_code=200,
        headers=[
            (b"server", b"uvicorn"),
            (b"Server", f"HLS-Radio-Converter/{__version__}".encode()),
            (b"Content-Type", b"audio/mpeg"),
        ],
        reason=b"OK",
    )
    cleaned = conn._clean_up_response_headers_for_sending(response)
    server_values = [value for name, value in cleaned.headers if name == b"server"]
    assert server_values == [f"HLS-Radio-Converter/{__version__}".encode()]


def test_ordinary_api_stays_on_http11(live_server):
    response = raw_request(
        _port(live_server),
        b"GET /health HTTP/1.1\r\nHost: radio.local:8123\r\nConnection: close\r\n\r\n",
    )
    assert response.status_line == "HTTP/1.1 200 OK"
    assert response.header("transfer-encoding") in (None, "chunked")
    assert b'"status"' in response.body


def test_concurrent_api_requests_are_unaffected_by_a_live_stream(live_server, hls_server):
    aac_url, _ = hls_server
    port = _port(live_server)
    sock = socket.create_connection(("127.0.0.1", port), timeout=20)
    try:
        sock.sendall(_get(_stream_path(aac_url), headers={"Connection": "close"}))
        sock.settimeout(10)
        assert sock.recv(4096)
        assert httpx.get(live_server + "/health", timeout=10).status_code == 200
        metrics = httpx.get(live_server + "/metrics", timeout=10)
        assert metrics.status_code == 200
        assert "radioconv_up 1" in metrics.text
        page = httpx.get(live_server + "/", timeout=10)
        assert page.status_code == 200
        assert "HLS Radio Converter" in page.text
    finally:
        sock.close()


# ---------------------------------------------------------------- methods/errors
def test_head_does_not_allocate_a_pipeline(live_server, hls_server):
    aac_url, _ = hls_server
    # `live_server` is module-scoped, so an earlier test may still be lingering.
    # Compare with the baseline rather than requiring a globally empty server.
    before = httpx.get(live_server + "/health", timeout=10).json()["streams"]
    response = raw_request(
        _port(live_server),
        b"HEAD "
        + _stream_path(aac_url).encode()
        + b" HTTP/1.1\r\nHost: radio.local:8123\r\nConnection: close\r\n\r\n",
        body_at_least=0,
    )
    assert response.status_line.split()[1] in ("400", "405")
    after = httpx.get(live_server + "/health", timeout=10).json()["streams"]
    assert after["sessions"] == before["sessions"]
    assert after["listeners"] == before["listeners"]


def test_range_is_ignored_like_icecast(live_server, hls_server):
    aac_url, _ = hls_server
    for value in ("bytes=0-", "bytes=100-200"):
        response = raw_request(
            _port(live_server),
            _get(_stream_path(aac_url), headers={"Range": value, "Connection": "close"}),
            body_at_least=40_000,
        )
        assert response.status_line == "HTTP/1.0 200 OK"
        assert response.header("content-range") is None
        assert response.header("accept-ranges") is None
        assert _audio_starts_on_a_frame(response.body)


def test_invalid_url_is_400_not_a_stream(live_server):
    response = raw_request(
        _port(live_server),
        _get("/stream?url=not-a-url", headers={"Connection": "close"}),
    )
    assert response.status_line.split()[1] == "400"
    assert response.header("icy-metaint") is None


def test_post_is_rejected_without_a_pipeline(live_server, hls_server):
    aac_url, _ = hls_server
    before = httpx.get(live_server + "/health", timeout=10).json()["streams"]
    response = raw_request(
        _port(live_server),
        b"POST "
        + _stream_path(aac_url).encode()
        + b" HTTP/1.1\r\nHost: radio.local:8123\r\nContent-Length: 0\r\n"
        b"Connection: close\r\n\r\n",
    )
    assert response.status_line.split()[1] in ("400", "405")
    after = httpx.get(live_server + "/health", timeout=10).json()["streams"]
    assert after["sessions"] == before["sessions"]
    assert after["listeners"] == before["listeners"]


def test_capacity_is_503_not_a_stream(hls_server):
    aac_url, mp3_url = hls_server
    if not mp3_url:
        pytest.skip("this ffmpeg build has no libmp3lame")  # ty: ignore[too-many-positional-arguments]
    with serving(
        Settings(
            host="127.0.0.1",
            log_level="WARNING",
            max_sessions=1,
            linger_seconds=2.0,
            stall_timeout=15.0,
        )
    ) as base:
        port = _port(base)
        first = socket.create_connection(("127.0.0.1", port), timeout=20)
        try:
            first.sendall(_get(_stream_path(aac_url), headers={"Connection": "close"}))
            first.settimeout(10)
            assert first.recv(4096)
            second = raw_request(port, _get(_stream_path(mp3_url), headers={"Connection": "close"}))
            assert second.status_line.split()[1] == "503"
            assert second.header("retry-after") == "15"
            assert second.header("icy-metaint") is None
        finally:
            first.close()


def test_the_issue_url_nested_percent_encoding_is_decoded_once():
    """The reporter's `%253d` path must reach the origin as `%3d`."""
    upstream = (
        "http://as-hls-uk-live.akamaized.net/pool_46887953/live/uk/bbc_radio_newcastle/"
        "bbc_radio_newcastle.isml/bbc_radio_newcastle-audio%3d96000.norewind.m3u8"
    )
    encoded = quote(upstream, safe="")
    assert "%253d" in encoded
    assert decode_target(encoded) == upstream


def test_the_nested_percent_encoding_reaches_the_origin(tmp_path: Path):
    """Integration: the compat route must not double-decode the path."""
    root = tmp_path / "weird=96000"
    build_hls(root, "mp3")
    seen: List[str] = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.path)
            super().do_GET()

        def log_message(self, format: str, *args: object) -> None:
            """Silence the fixture's access log."""

    server = socketserver.ThreadingTCPServer(
        ("127.0.0.1", 0), partial(Handler, directory=str(tmp_path))
    )
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        upstream = f"http://127.0.0.1:{server.server_address[1]}/weird%3d96000/index.m3u8"
        encoded = quote(upstream, safe="")
        with serving(
            Settings(
                host="127.0.0.1",
                log_level="WARNING",
                linger_seconds=0.2,
                stall_timeout=15.0,
            )
        ) as base:
            response = raw_request(
                _port(base),
                _get("/" + encoded, headers={"Connection": "close"}),
                body_at_least=40_000,
            )
        assert response.status_line == "HTTP/1.0 200 OK"
        assert _audio_starts_on_a_frame(response.body)
    finally:
        server.shutdown()
        server.server_close()
    assert seen, "the origin was never asked for the playlist"
    assert any("weird%3d96000" in path or "weird=96000" in path for path in seen), seen


def test_malformed_request_is_rejected(live_server):
    response = raw_request(
        _port(live_server),
        b"GET /stream HTTP/1.1\r\nHost: radio.local:8123\r\nBad: a\rb\r\n\r\n",
    )
    assert response.status_line.split()[1] == "400"


def test_a_label_cannot_inject_a_header(live_server, hls_server):
    aac_url, _ = hls_server
    path = _stream_path(aac_url, name="evil\r\nX-Evil: yes")
    response = raw_request(
        _port(live_server), _get(path, headers={"Connection": "close"}), body_at_least=20_000
    )
    assert response.status_line == "HTTP/1.0 200 OK"
    assert response.header("x-evil") is None
    assert "\r" not in (response.header("icy-name") or "")
    assert "\n" not in (response.header("icy-name") or "")


def test_upstream_failure_is_a_real_error():
    # A playlist that is not HLS: the pipeline fails fatally before producing a
    # byte, so the response can still be an honest 503 rather than a 200 that
    # delivers nothing.
    with canned_station({"/index.m3u8": b"not a playlist\n"}) as station:
        with serving(
            Settings(
                host="127.0.0.1",
                log_level="WARNING",
                linger_seconds=0.2,
                stall_timeout=5.0,
                segment_retries=1,
            )
        ) as base:
            response = raw_request(
                _port(base),
                _get(_stream_path(station + "/index.m3u8"), headers={"Connection": "close"}),
            )
            assert response.status_line.split()[1] in ("503", "504")
            assert response.header("icy-metaint") is None
            health = httpx.get(base + "/health", timeout=10).json()
            assert health["streams"]["sessions"] == 0


def test_mime_override_reaches_the_wire(hls_server):
    _, mp3_url = hls_server
    if not mp3_url:
        pytest.skip("this ffmpeg build has no libmp3lame")  # ty: ignore[too-many-positional-arguments]
    with serving(
        Settings(
            host="127.0.0.1",
            log_level="WARNING",
            mime_override="audio/aacp",
            linger_seconds=0.2,
            stall_timeout=15.0,
        )
    ) as base:
        response = raw_request(
            _port(base),
            _get(_stream_path(mp3_url), headers={"Connection": "close"}),
            body_at_least=40_000,
        )
    assert response.header("content-type") == "audio/aacp"


# --------------------------------------------------------------------- versions
def test_experimental_version_is_visible_everywhere(live_server):
    # Pinned deliberately: a version bump should be a conscious edit here too.
    assert __version__ == "2.4.5.dev4+pr.icecast"

    health = httpx.get(live_server + "/health", timeout=10).json()
    assert health["version"] == __version__
    metrics = httpx.get(live_server + "/metrics.json", timeout=10).json()
    assert metrics["version"] == __version__
    page = httpx.get(live_server + "/", timeout=10).text
    assert __version__ in page

    cli = subprocess.run(
        [__import__("sys").executable, "-m", "radioconv", "--version"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert cli.returncode == 0
    assert __version__ in cli.stdout


def test_startup_log_names_the_version_and_wire_profile():
    import sys

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "radioconv",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "INFO",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:  # pragma: no cover - only on a broken environment
            raise AssertionError("the server did not start")
    finally:
        process.terminate()
        output = process.communicate(timeout=20)[0]
    assert __version__ in output
    assert "Icecast-compatible HTTP/1.0" in output


# ------------------------------------------------------- live-cadence regression
@dataclass
class _LiveStation:
    """A playlist that grows one segment per cadence, like a real live station.

    A VOD fixture cannot reproduce this bug: it is consumed far faster than
    realtime, so its listeners never see the burst-then-wait pattern that makes
    a queue legitimately empty. This one advances in real time, which is what
    puts a listener at the edge exactly once per cadence.
    """

    directory: Path
    cadence: int
    segments: int

    def __post_init__(self) -> None:
        self.started = time.time()
        self._server: Optional[socketserver.ThreadingTCPServer] = None
        self._thread: Optional[threading.Thread] = None

    def _playlist(self) -> str:
        published = int((time.time() - self.started) // self.cadence) + 3
        published = min(published, self.segments)
        first = max(0, published - 3)
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            f"#EXT-X-TARGETDURATION:{self.cadence}",
            f"#EXT-X-MEDIA-SEQUENCE:{first}",
        ]
        for index in range(first, published):
            lines.append(f"#EXTINF:{self.cadence}.000,")
            lines.append(f"seg{index}.ts")
        return "\n".join(lines) + "\n"

    def start(self) -> str:
        station = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path.endswith(".m3u8"):
                    body = station._playlist().encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                super().do_GET()

            def log_message(self, format: str, *args: object) -> None:
                """Silence the fixture's access log."""

        self._server = socketserver.ThreadingTCPServer(
            ("127.0.0.1", 0), partial(Handler, directory=str(self.directory))
        )
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{self._server.server_address[1]}/index.m3u8"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


def test_a_re_anchored_radio_keeps_its_cushion_and_is_not_closed(tmp_path):
    """The 2026-12-11 regression, end to end: re-anchor must not start a loop.

    Reported after the microwave test: once interference had forced a
    re-anchor, the radio buffered, played, and stopped over and over, and no
    channel restart cleared it. Three things combined:

    1. the reserve collapsed to ``preroll_seconds`` once a wall-clock window
       closed, although the listener's start-up lag was still real, so a rejoin
       was primed ~20 s further forward than where the radio had stopped;
    2. on a station whose cadence is longer than the reserve, the queue then
       emptied at the burst boundary - legitimately;
    3. the listener watchdog fired at 1.0 s of *release* gap, below the
       cadence, and even with pieces still queued. Each reconnect reproduced
       the same shortfall, so it never recovered.

    This test runs the real server against a live-cadence playlist, forces the
    same re-anchor the retransmission watchdog forces, and requires the
    listener to survive with a cushion. The re-anchor is triggered directly so
    the test does not have to wait out a real interference event.
    """
    import uvicorn

    from radioconv.api import create_app

    cadence = 4
    station = _LiveStation(tmp_path / "live", cadence=cadence, segments=24)
    build_hls(station.directory, "mp3", seconds=cadence * 24, hls_time=cadence)
    # build_hls writes an ENDLIST playlist; the handler ignores that file and
    # generates a sliding one, so only the segments matter.
    url = station.start()
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    settings = Settings(
        host="127.0.0.1",
        port=port,
        log_level="WARNING",
        linger_seconds=0.2,
        stall_timeout=20.0,
        preroll_seconds=float(cadence),
        # The shipped default, deliberately: this is the threshold that fired
        # at every burst boundary.
        stall_reconnect_seconds=1.0,
    )
    app = create_app(settings)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="critical",
            loop="asyncio",
            http=listener_wire_protocol(),
            server_header=False,
            timeout_graceful_shutdown=2,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while time.time() < deadline and not server.started:
        time.sleep(0.05)
    assert server.started

    def buffered() -> Optional[float]:
        try:
            body = httpx.get(f"http://127.0.0.1:{port}/metrics.json", timeout=5).json()
        except httpx.HTTPError:
            return None
        for detail in body["streams"]["details"]:
            if detail.get("subscribers"):
                return detail.get("buffered_seconds")
        return None

    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=20)
        try:
            sock.sendall(_get(_stream_path(url), headers={"Connection": "close"}))
            sock.settimeout(0.5)

            def read_for(seconds: float) -> tuple:
                """Return (bytes, closed, zero_samples, samples)."""
                got = 0
                zero = 0
                samples = 0
                end = time.time() + seconds
                while time.time() < end:
                    try:
                        chunk = sock.recv(65536)
                    except socket.timeout:
                        chunk = None
                    if chunk == b"":
                        return got, True, zero, samples
                    if chunk:
                        got += len(chunk)
                    value = buffered()
                    if value is not None:
                        samples += 1
                        if value == 0:
                            zero += 1
                    time.sleep(0.4)
                return got, False, zero, samples

            got_before, closed_before, _, _ = read_for(8)
            assert not closed_before, "closed before any re-anchor: nothing was wrong yet"
            assert got_before > 0

            # What the retransmission watchdog does after interference: end
            # the listener's response so the radio opens a fresh connection.
            session = next(iter(app.state.manager.sessions.values()))
            assert session.reanchor_listeners() >= 1
            time.sleep(0.5)

            # The radio reconnects by itself; this client does the same.
            sock.close()
            sock = socket.create_connection(("127.0.0.1", port), timeout=20)
            sock.sendall(_get(_stream_path(url), headers={"Connection": "close"}))
            sock.settimeout(0.5)
            _, closed_after, zero_after, samples_after = read_for(16)
        finally:
            sock.close()

        assert not closed_after, (
            "the server closed the listener after the re-anchor, which is the "
            "reconnect loop this test exists to prevent"
        )
        assert samples_after > 0, "no metrics were sampled after the re-anchor"
        assert zero_after * 2 < samples_after, (
            f"the rejoin's queue was empty in {zero_after} of {samples_after} "
            f"samples on a {cadence} s-cadence station: the reserve is not "
            "covering the cadence"
        )
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        station.stop()


# ------------------------------------------------------------ A/B wire profiles
#: The two firmware User-Agents observed on the wire in issue #3's captures.
FIRMWARE_USER_AGENTS = ("FSL IR2.11", "FSL IR/0.1")

#: ``(extended, legacy) -> (letter, icy-url present, no-space ICY)``
PROFILES = {
    (False, False): ("A", False, False),
    (True, False): ("B", True, False),
    (False, True): ("C", False, True),
    (True, True): ("D", True, True),
}


def _profile_settings(extended: bool, legacy: bool) -> Settings:
    return Settings(
        host="127.0.0.1",
        log_level="WARNING",
        linger_seconds=0.2,
        stall_timeout=15.0,
        icy_extended_headers=extended,
        icy_legacy_format=legacy,
        # A plain HTTP homepage, so the fallback and an explicit override are
        # both exercised rather than only the https default.
        icy_url="http://example.com/radio",
    )


@pytest.mark.parametrize("extended,legacy", list(PROFILES))
@pytest.mark.parametrize("version,with_host", [("HTTP/1.0", False), ("HTTP/1.1", True)])
@pytest.mark.parametrize("route", ["query", "compat"])
def test_each_ab_profile_writes_the_expected_wire_bytes(  # noqa: PLR0917 - pytest fixtures
    hls_server, extended, legacy, version, with_host, route
):
    """All four profiles, both URL shapes, both HTTP versions, both firmwares.

    The assertions are on raw bytes, not on a parsed header dictionary: the
    whole point of the formatting switch is the byte between the colon and the
    value, and every normal client hides it.
    """
    aac_url, _ = hls_server
    letter, expect_url, expect_compact = PROFILES[(extended, legacy)]
    path = _stream_path(aac_url) if route == "query" else "/" + quote(aac_url, safe="")

    with serving(_profile_settings(extended, legacy)) as base:
        for agent in FIRMWARE_USER_AGENTS:
            lines = [f"GET {path} {version}"]
            if with_host:
                lines.append("Host: radio.local:8123")
            lines.append(f"User-Agent: {agent}")
            lines.append("")
            lines.append("")
            response = raw_request(
                _port(base), "\r\n".join(lines).encode("latin-1"), body_at_least=20_000
            )

            assert response.status_line == "HTTP/1.0 200 OK", f"profile {letter}"
            raw = response.raw_header
            assert raw.endswith(b"\r\n\r\n") and raw.count(b"\r\n\r\n") == 1, (
                f"profile {letter}: expected exactly one header terminator"
            )

            # The new station fields appear only in the extended profiles.
            assert (response.header("icy-url") is not None) is expect_url, (
                f"profile {letter}: icy-url presence is wrong"
            )
            assert (response.header("icy-genre") is not None) is expect_url
            assert (response.header("icy-pub") is not None) is expect_url
            if expect_url:
                assert response.header("icy-url") == "http://example.com/radio"
                assert response.header("icy-genre") == "Various"
                assert response.header("icy-pub") == "0"
            # Pre-existing fields are never suppressed by the extended switch.
            assert response.header("icy-name")
            assert response.header("icy-description") == "HLS Radio Converter"

            # The separator is the experiment: byte-exact, per field.
            icy_lines = [ln for ln in raw.split(b"\r\n") if ln.lower().startswith(b"icy-")]
            assert icy_lines, f"profile {letter}: no ICY fields at all"
            for line in icy_lines:
                if expect_compact:
                    assert b": " not in line, (
                        f"profile {letter}: {line!r} has a space after the colon "
                        "in legacy formatting mode"
                    )
                else:
                    assert b": " in line, f"profile {letter}: {line!r} lacks the standard space"
            ordinary = [ln for ln in raw.split(b"\r\n") if ln.lower().startswith(b"content-type")]
            assert ordinary and all(b": " in ln for ln in ordinary), (
                f"profile {letter}: an ordinary header lost its standard spacing"
            )

            # Framing is identical in every profile.
            assert response.header("transfer-encoding") is None
            assert response.header("content-length") is None
            assert b"0\r\n\r\n" not in response.body[-8:]
            assert _audio_starts_on_a_frame(response.body)
            # The internal markers never reach a client.
            assert b"radioconv.wire_profile" not in raw
            assert b"radioconv.icy_format" not in raw
            assert b"legacy" not in raw.lower()


def test_the_default_profile_is_d_and_the_startup_log_names_it():
    """The shipped default is the combined profile, and it says so.

    A tester's journal excerpt has to answer "which profile was that?" without
    cross-referencing a config file.
    """
    assert Settings().icy_extended_headers is True
    assert Settings().icy_legacy_format is True

    import sys

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "radioconv",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "INFO",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:  # pragma: no cover
            raise AssertionError("the server did not start")
    finally:
        process.terminate()
        output = process.communicate(timeout=20)[0]

    assert "profile D" in output
    assert "icy_extended_headers=on" in output
    assert "icy_legacy_format=on" in output
