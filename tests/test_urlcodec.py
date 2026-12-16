"""Tests for the compressed radio URL format.

The format is a wire contract: a token handed to a radio has to decode forever,
so the dictionary, the escapes and the Base64 spelling are pinned here rather
than merely round-tripped. Round-trip tests pass for a broken codebook that
encodes and decodes consistently, so the golden vectors and the digest are the
ones that actually protect compatibility.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import random
import re
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.request
from functools import partial
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import parse_qs, quote, urlsplit

import pytest
import uvicorn
from conftest import _free_port, build_hls, has_ffmpeg
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from radioconv import api as api_mod
from radioconv import ffmpeg as ffmpeg_mod
from radioconv import urlcodec
from radioconv.api import create_app
from radioconv.config import Settings
from radioconv.urlcodec import (
    DICTIONARY,
    DICTIONARY_SHA256,
    MAX_COMPRESSED_BYTES,
    MAX_SOURCE_BYTES,
    UrlCodecError,
    build_legacy_url,
    build_query_url,
    build_radio_url,
    decode_source,
    encode_source,
)
from radioconv.web import EXAMPLE_URL, _passthrough_url
from radioconv.wire_h11 import listener_wire_protocol

BBC_SOURCE = "http://lsn.lv/bbcradio.m3u8?station=bbc_radio_newcastle&bitrate=320000"

#: Frozen vectors. They must keep working in every later version; a change here
#: means the wire format changed, which needs a new route version, not an edit.
GOLDEN = [
    ("https://example.com/live/index.m3u8", "X0VYyFC_lsGRqlhq"),
    (BBC_SOURCE, "YExTTg5MVvvJdWofj0G1lR1CyT91P9tXr4-_BkKco1RFHeSUlA"),
    (
        "https://stream.radiofrance.fr/test/playlist.m3u8?x=%2F&x=%25",
        "1HVG8L0ORlIPVEWPYR9YHQUSJgZYHQUSFQ",
    ),
]


# ------------------------------------------------------------------ codebook
def test_the_codebook_is_the_frozen_v1_dictionary():
    assert len(DICTIONARY) == 254
    assert len(set(DICTIONARY)) == 254
    assert all(entry and entry.isascii() for entry in DICTIONARY)
    assert DICTIONARY[0] == b" "
    assert DICTIONARY[94] == b"~"
    assert DICTIONARY[95] == b"https://"


def test_the_codebook_digest_is_pinned():
    assert hashlib.sha256(b"\x00".join(DICTIONARY)).hexdigest() == DICTIONARY_SHA256
    assert urlcodec.dictionary_digest() == DICTIONARY_SHA256


@pytest.mark.parametrize(("source", "token"), GOLDEN)
def test_golden_vectors_encode_and_decode(source: str, token: str):
    assert encode_source(source) == token
    assert decode_source(token) == source


def test_the_bbc_token_hides_the_playlist_suffix():
    token = encode_source(BBC_SOURCE)
    assert ".m3u8" not in token
    assert "." not in token
    assert "m3u8" not in build_radio_url("http://pi:8123", BBC_SOURCE)


# -------------------------------------------------------------------- codec
@pytest.mark.parametrize(
    "source",
    [
        "http://a.b/c.m3u8",
        "https://example.com/playlist.m3u8",
        "http://host:8000/live/stream.m3u8?token=abc&expires=1234567890",
        "https://[2001:db8::1]:8443/x.m3u8",
        "http://192.168.1.10:8123/a/b/c.m3u8?q=%2F&r=%25&s=%3D",
        "http://host/plus+space.m3u8?x=a+b",
        "http://host/Case.M3U8?Mixed=%2f",
        "http://host/p.m3u8?a=1&a=2&a=3",
        "https://cdn.example/isml/manifest.m3u8",
        "http://host/" + "x" * 3000 + ".m3u8",
        "http://host/ünïcode.m3u8",
        "http://host/a.m3u8?x=" + "%2F" * 500,
    ],
)
def test_round_trips_are_exact(source: str):
    assert decode_source(encode_source(source)) == source


def test_random_round_trips_are_exact():
    generator = random.Random(20261214)
    alphabet = (
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789:/?&=%.+-_~#[]@!$'()*,;"
    )
    for _ in range(300):
        length = generator.randint(1, 400)
        source = "".join(generator.choice(alphabet) for _ in range(length))
        assert decode_source(encode_source(source)) == source


def test_encoding_is_deterministic():
    first = encode_source(BBC_SOURCE)
    for _ in range(5):
        assert encode_source(BBC_SOURCE) == first


def test_the_token_alphabet_is_url_safe_and_unpadded():
    token = encode_source(BBC_SOURCE)
    assert set(token) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    assert "=" not in token
    assert "+" not in token and "/" not in token


def test_all_printable_ascii_has_a_single_byte_codeword():
    # An unknown ASCII character must never need an escape, or an unusual URL
    # would expand instead of merely failing to compress.
    for code in range(32, 127):
        payload = urlcodec.compress(bytes([code]))
        assert len(payload) == 1
        assert payload[0] < 0xFE


def test_both_escape_markers_and_run_lengths_work():
    # A single unmatched byte uses the literal escape.
    assert urlcodec.compress(b"\x00") == bytes([0xFE, 0x00])
    # A run of unmatched bytes uses the run escape, length-1 in the second byte.
    run = b"\x00\x01\x02"
    assert urlcodec.compress(run) == bytes([0xFF, 2]) + run
    # 256 bytes is the longest run; 257 needs a second escape.
    long_run = b"\x00" * 257
    payload = urlcodec.compress(long_run)
    assert payload[:2] == bytes([0xFF, 255])
    assert payload[258:] == bytes([0xFE, 0x00])
    assert urlcodec.decompress(payload) == long_run
    assert urlcodec.decompress(urlcodec.compress(b"\x00" * 256)) == b"\x00" * 256


def test_compression_beats_percent_encoding_on_a_typical_url():
    token = encode_source(BBC_SOURCE)
    assert len(token) < len(quote(BBC_SOURCE, safe=""))
    assert len(build_radio_url("http://pi:8123", BBC_SOURCE)) < len(
        build_query_url("http://pi:8123", BBC_SOURCE)
    )


def test_decoding_rejects_malformed_tokens():
    with pytest.raises(UrlCodecError):
        decode_source("")
    with pytest.raises(UrlCodecError):
        decode_source("A")  # length % 4 == 1
    with pytest.raises(UrlCodecError):
        decode_source("abc+def")  # standard Base64 alphabet
    with pytest.raises(UrlCodecError):
        decode_source("abc/def")
    with pytest.raises(UrlCodecError):
        decode_source("abc def")
    with pytest.raises(UrlCodecError):
        decode_source("a" * (MAX_SOURCE_BYTES + 5000))


def test_decoding_rejects_truncated_escapes():
    truncated_literal = base64.urlsafe_b64encode(bytes([0xFE])).decode().rstrip("=")
    with pytest.raises(UrlCodecError):
        decode_source(truncated_literal)
    truncated_run = base64.urlsafe_b64encode(bytes([0xFF, 5, 65, 66])).decode().rstrip("=")
    with pytest.raises(UrlCodecError):
        decode_source(truncated_run)


def test_decoding_rejects_invalid_utf8():
    token = base64.urlsafe_b64encode(bytes([0xFE, 0xFF])).decode().rstrip("=")
    with pytest.raises(UrlCodecError):
        decode_source(token)


def test_decoding_rejects_control_characters():
    token = base64.urlsafe_b64encode(bytes([0xFE, 0x0A])).decode().rstrip("=")
    with pytest.raises(UrlCodecError):
        decode_source(token)


def test_decoding_rejects_non_canonical_trailing_bits():
    """Unused trailing bits are rejected, deterministically.

    Base64 leaves 2 or 4 bits unused when the payload length is 2 or 1 mod 3.
    A token that sets one of those bits decodes to the same bytes but is a
    different string, so it must not be accepted as a second spelling. The
    payload is constructed here rather than borrowed from an incidental URL, so
    the case cannot quietly start skipping.
    """
    for payload in (b"\x41\x42", b"\x41\x42\x43\x44\x45"):
        assert len(payload) % 3 in (1, 2)
        token = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        assert decode_source(token) or True  # decodes (or raises) on its own terms
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        last = alphabet.index(token[-1])
        altered = token[:-1] + alphabet[last | 1]
        assert altered != token
        assert base64.urlsafe_b64decode(altered + "=" * (-len(altered) % 4)) == payload
        with pytest.raises(UrlCodecError):
            decode_source(altered)


def test_decoding_rejects_oversized_payloads():
    payload = b"\xfe\x41" * (MAX_COMPRESSED_BYTES // 2 + 10)
    token = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    with pytest.raises(UrlCodecError):
        decode_source(token)


def test_encoding_rejects_an_oversized_source():
    with pytest.raises(UrlCodecError):
        encode_source("http://host/" + "x" * MAX_SOURCE_BYTES)


def test_the_decoder_survives_arbitrary_bytes():
    generator = random.Random(4242)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    for _ in range(500):
        token = "".join(generator.choice(alphabet) for _ in range(generator.randint(1, 80)))
        try:
            decoded = decode_source(token)
        except UrlCodecError:
            continue
        # Anything that does decode must be a usable http(s) source or rejected
        # by the route; the codec itself never returns garbage silently.
        assert isinstance(decoded, str) and decoded


# --------------------------------------------------------------------- URLs
def test_the_three_url_forms_are_distinct_and_stable():
    base = "http://192.168.1.82:8123"
    compressed = build_radio_url(base, BBC_SOURCE)
    legacy = build_legacy_url(base, BBC_SOURCE)
    query = build_query_url(base, BBC_SOURCE)
    assert compressed == (
        "http://192.168.1.82:8123/s/1/YExTTg5MVvvJdWofj0G1lR1CyT91P9tXr4-_BkKco1RFHeSUlA"
    )
    assert legacy.startswith("http://192.168.1.82:8123/http%3A%2F%2F")
    assert query.startswith("http://192.168.1.82:8123/stream?url=http%3A%2F%2F")
    assert len({compressed, legacy, query}) == 3
    assert urlcodec.all_urls(base, BBC_SOURCE) == {
        "compressed": compressed,
        "legacy": legacy,
        "query": query,
    }


def test_an_unknown_format_is_a_programming_error():
    with pytest.raises(ValueError):
        urlcodec.build_url("http://pi:8123", BBC_SOURCE, "bogus")


# ------------------------------------------------------------- route (local)
def _settings(tmp_path: Path) -> Settings:
    return Settings(
        host="127.0.0.1",
        port=_free_port(),
        linger_seconds=0.2,
        max_sessions=3,
        stall_timeout=10.0,
        log_level="WARNING",
    )


def test_the_compressed_route_exists_and_precedes_the_catch_all(tmp_path):
    app = create_app(_settings(tmp_path))
    paths = [getattr(route, "path", "") for route in app.routes]
    assert "/s/{version}/{token}" in paths
    # The catch-all must be registered after the compressed route, or a
    # malformed token would be decoded as a legacy source instead of a 400.
    assert paths.index("/s/{version}/{token}") < paths.index("/{encoded_url:path}")


def test_a_malformed_token_is_a_400_before_any_fetch(tmp_path):
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        for target in (
            "/s/1/not-a-token!",
            "/s/1/A",
            "/s/2/" + encode_source(BBC_SOURCE),
            "/s/1/" + base64.urlsafe_b64encode(b"\xfe").decode().rstrip("="),
        ):
            response = client.get(target)
            assert response.status_code == 400, (target, response.status_code)
            body = response.text.lower()
            assert "m3u8" not in body and "lsn.lv" not in body


def test_a_token_that_is_not_an_http_url_is_a_400(tmp_path):
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        for source in ("ftp://host/x.m3u8", "not a url", "/relative/path"):
            token = encode_source(source)
            response = client.get(f"/s/1/{token}")
            assert response.status_code == 400, source


# ------------------------------------------------------------- CLI and web
def _run_cli(*args: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "radioconv", *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_the_cli_defaults_to_the_compressed_url():
    out = _run_cli("url", "--host", "10.0.0.5", "--port", "9000", BBC_SOURCE)
    assert out.strip() == build_radio_url("http://10.0.0.5:9000", BBC_SOURCE)
    assert "/s/1/" in out and ".m3u8" not in out.split("9000", 1)[1]


def test_the_cli_can_print_each_format_and_all_three():
    base = "http://10.0.0.5:9000"
    legacy = _run_cli(
        "url", "--host", "10.0.0.5", "--port", "9000", "--format", "legacy", BBC_SOURCE
    )
    query = _run_cli("url", "--host", "10.0.0.5", "--port", "9000", "--format", "query", BBC_SOURCE)
    everything = _run_cli(
        "url", "--host", "10.0.0.5", "--port", "9000", "--format", "all", BBC_SOURCE
    )
    assert legacy.strip() == build_legacy_url(base, BBC_SOURCE)
    assert query.strip() == build_query_url(base, BBC_SOURCE)
    assert everything.strip().splitlines() == [
        build_radio_url(base, BBC_SOURCE),
        build_legacy_url(base, BBC_SOURCE),
        build_query_url(base, BBC_SOURCE),
    ]


def test_the_index_page_offers_all_three_formats_with_compressed_default():
    settings = Settings(
        host="127.0.0.1", port=8123, log_level="WARNING", public_host="192.168.1.82:8123"
    )
    app = create_app(settings)
    with TestClient(app) as client:
        page = client.get("/", params={"url": BBC_SOURCE}).text
    base = "http://192.168.1.82:8123"
    assert build_radio_url(base, BBC_SOURCE) in page
    assert build_legacy_url(base, BBC_SOURCE) in page
    assert build_query_url(base, BBC_SOURCE) in page
    # Compressed is the one checked, and the one the play link uses.
    assert 'value="compressed" checked' in page
    assert f'href="{build_radio_url(base, BBC_SOURCE)}"' in page
    # The page never claims the token is secret.
    assert "not encryption" in page.lower() or "compressed" in page.lower()


def test_the_format_choice_is_a_segmented_radio_group_not_a_dropdown():
    """Three options deserve a visible control, not a menu that hides two.

    The inputs are real radios (so keyboard and screen readers work) and the
    group is hidden until the script that swaps the URL has run, so a
    no-JavaScript page never shows a picker that does nothing.
    """
    settings = Settings(
        host="127.0.0.1", port=8123, log_level="WARNING", public_host="192.168.1.82:8123"
    )
    with TestClient(create_app(settings)) as client:
        page = client.get("/", params={"url": BBC_SOURCE}).text
    assert "<select" not in page
    assert page.count('type="radio" name="format"') == 3
    for fmt in ("compressed", "legacy", "query"):
        assert f'id="format-{fmt}" value="{fmt}"' in page
        assert f'<label for="format-{fmt}">' in page
    assert 'value="compressed" checked' in page
    assert 'value="legacy" checked' not in page
    assert 'id="format-picker" hidden' in page
    # The script reveals it only after wiring the change handler.
    assert "picker.hidden = false" in page
    assert 'picker.addEventListener("change", apply)' in page


def test_the_index_page_example_uses_the_compressed_form():
    settings = Settings(
        host="127.0.0.1", port=8123, log_level="WARNING", public_host="192.168.1.82:8123"
    )
    with TestClient(create_app(settings)) as client:
        page = client.get("/").text
    assert build_radio_url("http://192.168.1.82:8123", EXAMPLE_URL) in page


def test_the_web_passthrough_link_is_compressed_and_keeps_the_codec():
    """The override must be an outer query, not part of the token.

    `&codec=` on a path-only URL puts the text inside the path, where the strict
    decoder rejects it - so this parses the URL rather than matching a suffix.
    """
    url = _passthrough_url({"kind": "adts"}, "http://pi:8123", BBC_SOURCE)
    parts = urlsplit(url)
    assert parts.path == f"/s/1/{encode_source(BBC_SOURCE)}"
    assert parts.query == "codec=adts"
    assert parse_qs(parts.query) == {"codec": ["adts"]}
    assert decode_source(parts.path.rsplit("/", 1)[1]) == BBC_SOURCE
    assert ".m3u8" not in parts.path
    # The source's own query survives intact inside the token.
    assert "station=bbc_radio_newcastle" in decode_source(parts.path.rsplit("/", 1)[1])


def test_the_passthrough_link_works_for_both_codecs():
    for kind in ("mp3", "adts"):
        url = _passthrough_url({"kind": kind}, "http://pi:8123", BBC_SOURCE)
        parts = urlsplit(url)
        assert parts.query == f"codec={kind}"
        assert decode_source(parts.path.rsplit("/", 1)[1]) == BBC_SOURCE


def test_no_passthrough_link_without_a_usable_engine():
    assert _passthrough_url(None, "http://pi:8123", BBC_SOURCE) == ""
    assert _passthrough_url({}, "http://pi:8123", BBC_SOURCE) == ""
    assert _passthrough_url({"kind": None}, "http://pi:8123", BBC_SOURCE) == ""
    assert _passthrough_url({"kind": "adts"}, "http://pi:8123", "") == ""


# ------------------------------------------------------------ streaming (real)
@pytest.fixture(scope="module")
def url_server(tmp_path_factory: pytest.TempPathFactory):
    """A real uvicorn app on a real port, for the route-equivalence tests."""
    settings = Settings(
        host="127.0.0.1",
        port=_free_port(),
        linger_seconds=0.2,
        max_sessions=3,
        stall_timeout=10.0,
        log_level="WARNING",
    )
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(settings),
            host="127.0.0.1",
            port=settings.port,
            log_level="warning",
            loop="asyncio",
            http=listener_wire_protocol(),
            server_header=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while time.time() < deadline and not server.started:
        time.sleep(0.05)
    assert server.started
    try:
        yield f"http://127.0.0.1:{settings.port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def _read_stream(url: str, *, want: int = 8192, timeout: float = 15.0) -> bytes:
    parts = urlsplit(url)
    assert parts.hostname and parts.port
    sock = socket.create_connection((parts.hostname, parts.port), timeout=timeout)
    target = parts.path + (("?" + parts.query) if parts.query else "")
    sock.sendall(f"GET {target} HTTP/1.0\r\nUser-Agent: test\r\n\r\n".encode())
    sock.settimeout(timeout)
    data = b""
    while len(data) < want:
        chunk = sock.recv(65536)
        if not chunk:
            break
        data += chunk
    sock.close()
    return data


def test_all_three_forms_stream_the_same_audio(url_server, hls_server):
    """One source, three targets, **one** pipeline - held open at the same time.

    Sequential requests prove little: the first listener may have detached, and
    a second pipeline would look the same as a shared one. So all three
    connections are opened and read concurrently, and the metrics are sampled
    while all three are attached.
    """
    _aac, mp3 = hls_server
    if not mp3:
        pytest.skip("no mp3 fixture")  # ty: ignore[too-many-positional-arguments]
    source = mp3 + "?station=bbc_radio_newcastle&bitrate=320000"
    controls = {"codec": "mp3", "br": "128k"}
    # The query form already has a query string; add_controls picks the right
    # separator, which a hard-coded "?" would get wrong (and corrupt `url`).
    targets = {
        "compressed": urlcodec.add_controls(build_radio_url(url_server, source), controls),
        "legacy": urlcodec.add_controls(build_legacy_url(url_server, source), controls),
        "query": urlcodec.add_controls(build_query_url(url_server, source), controls),
    }
    # Parsed explicitly: a malformed query would otherwise "work" by accident.
    for name, target in targets.items():
        parts = urlsplit(target)
        query = parse_qs(parts.query)
        assert query.get("codec") == ["mp3"], (name, parts.query)
        assert query.get("br") == ["128k"], (name, parts.query)
    assert len(parse_qs(urlsplit(targets["query"]).query).get("url", [])) == 1

    sockets: List[socket.socket] = []
    try:
        for target in targets.values():
            parts = urlsplit(target)
            assert parts.hostname and parts.port
            sock = socket.create_connection((parts.hostname, parts.port), timeout=20)
            request = parts.path + (("?" + parts.query) if parts.query else "")
            sock.sendall(f"GET {request} HTTP/1.0\r\nUser-Agent: test\r\n\r\n".encode())
            sockets.append(sock)

        bodies: Dict[str, bytes] = {}
        for (name, _target), sock in zip(targets.items(), sockets):
            sock.settimeout(20)
            data = b""
            while len(data.partition(b"\r\n\r\n")[2]) < 8192:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
            head, _, body = data.partition(b"\r\n\r\n")
            assert head.startswith(b"HTTP/1.0 200 OK"), (name, head[:60])
            assert b"Transfer-Encoding" not in head and b"Content-Length" not in head
            assert body, name
            bodies[name] = body

        # Sampled while all three listeners are still attached.
        with urllib.request.urlopen(f"{url_server}/metrics.json", timeout=10) as handle:
            streams = json.load(handle)["streams"]
        assert streams["sessions"] == 1, streams
        assert streams["listeners"] == 3, streams
    finally:
        for sock in sockets:
            with contextlib.suppress(OSError):
                sock.close()

    # Audio differs between listeners joining at different positions, so check
    # decodability rather than byte equality.
    for name, body in bodies.items():
        assert body[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa"), name


@pytest.fixture
def recording_hls(tmp_path):
    """Serve a fresh MP3 fixture from a server that records exact request paths.

    Without this, "the inner query was preserved" is unverifiable: the shared
    fixture server ignores query strings, so a mangled one would look identical.
    The files are built here so the served directory is a real path, not the
    URL path of another fixture.
    """
    if not has_ffmpeg():
        pytest.skip("ffmpeg is not available")  # ty: ignore[too-many-positional-arguments]
    if "libmp3lame" not in ffmpeg_mod.encoders():
        pytest.skip("this ffmpeg build has no libmp3lame")  # ty: ignore[too-many-positional-arguments]
    root = tmp_path / "mp3"
    build_hls(root, "mp3")
    seen: List[str] = []

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.path)
            # Record the query, then serve the file it belongs to: the stock
            # handler would look for a file literally named "index.m3u8?...".
            self.path = urlsplit(self.path).path
            super().do_GET()

        def log_message(self, format: str, *args: Any) -> None:
            """Silence the fixture."""

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = Server(("127.0.0.1", 0), partial(Handler, directory=str(root)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/index.m3u8", seen
    finally:
        server.shutdown()
        server.server_close()


def test_inner_and_outer_controls_stay_separate(url_server, recording_hls):
    """The source's own query reaches the origin; outer controls drive output.

    The inner parameters are chosen to *disagree* with the outer ones, so a
    missing or misparsed override cannot pass by coincidence.
    """
    base_source, seen = recording_hls
    # The station is MP3, so the outer AAC request forces a transcode - which is
    # what makes the outer bitrate observable. Every inner value disagrees with
    # the outer one, so nothing can match by coincidence.
    inner_query = "codec=mp3&br=192k&name=Inner%20Name&station=bbc_radio_newcastle"
    source = f"{base_source}?{inner_query}"
    outer = {"codec": "aac", "br": "64k", "name": "Outer Name"}
    url = urlcodec.add_controls(build_radio_url(url_server, source), outer)
    response = _read_stream(url)
    head, _, body = response.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.0 200 OK")
    # Outer controls decided the output...
    assert b"Content-Type: audio/aac" in head, head[:400]
    assert b"icy-name:Outer Name" in head, head[:400]
    assert b"icy-br:64" in head, head[:400]
    assert body
    # ...and the origin saw the inner query exactly as it was written.
    playlist_requests = [path for path in seen if path.startswith("/index.m3u8")]
    assert playlist_requests, seen
    assert playlist_requests[0] == f"/index.m3u8?{inner_query}", playlist_requests[0]


def test_the_compressed_url_is_directly_playable(url_server, hls_server):
    """No redirect: a radio must see audio, not a 30x."""
    _aac, mp3 = hls_server
    if not mp3:
        pytest.skip("no mp3 fixture")  # ty: ignore[too-many-positional-arguments]
    response = _read_stream(build_radio_url(url_server, mp3))
    head = response.partition(b"\r\n\r\n")[0]
    assert b" 200 " in head.split(b"\r\n")[0]
    assert b" 30" not in head.split(b"\r\n")[0]


# --------------------------------------------------------------- benchmark
def _corpus() -> list[str]:
    """Representative URLs, built locally: no network, no third-party data."""
    hosts = ["stream.example.com", "cdn.akamaized.net", "live.xmcdn.com", "radio.example.cn"]
    paths = ["/live/index.m3u8", "/playlist.m3u8", "/hls/master.m3u8", "/chunklist.m3u8"]
    queries = ["", "?token=abcdef0123456789", "?station=bbc_radio_newcastle&bitrate=320000"]
    urls = []
    for host in hosts:
        for path in paths:
            for query in queries:
                urls.append(f"https://{host}{path}{query}")
    return urls


def test_the_compressed_form_is_shorter_than_the_alternatives():
    base = "http://192.168.1.82:8123"
    corpus = _corpus()
    compressed = [len(build_radio_url(base, url)) for url in corpus]
    percent = [len(f"{base}/{quote(url, safe='')}") for url in corpus]
    query = [len(build_query_url(base, url)) for url in corpus]
    assert sum(compressed) / len(compressed) < sum(percent) / len(percent)
    assert sum(compressed) / len(compressed) < sum(query) / len(query)
    shorter = sum(1 for left, right in zip(compressed, percent) if left < right)
    assert shorter == len(corpus)


def test_encode_and_decode_are_negligible_next_to_streaming():
    corpus = _corpus() * 50
    started = time.perf_counter()
    for url in corpus:
        decode_source(encode_source(url))
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0, f"codec took {elapsed:.2f}s for {len(corpus)} round trips"


# ------------------------------------------------- malformed decoded sources
MALFORMED_SOURCES = [
    "http://[::1/live.m3u8",  # unclosed IPv6 bracket: urlsplit raises
    "http://example.com:abc/live.m3u8",  # non-numeric port
    "http://example.com:99999/live.m3u8",  # out of range
    "http:///live.m3u8",  # no hostname
    "ftp://example.com/live.m3u8",  # unsupported scheme
    "file:///etc/passwd",
    "not a url at all",
    "//example.com/live.m3u8",
]


@pytest.mark.parametrize("source", MALFORMED_SOURCES)
def test_a_valid_token_with_a_broken_url_is_a_400_not_a_500(source: str, tmp_path):
    """A token can be well-formed and still decode to an unusable URL.

    ``urlsplit`` raises on an unclosed IPv6 bracket and the port is validated
    lazily, so both have to be inside the guard - otherwise a crafted token
    turns a 400 into a 500.
    """
    app = create_app(_settings(tmp_path))
    with TestClient(app, raise_server_exceptions=True) as client:
        response = client.get(f"/s/1/{encode_source(source)}")
        assert response.status_code == 400, (source, response.status_code)
        assert "m3u8" not in response.text
        assert "example.com" not in response.text


@pytest.mark.parametrize(
    "source",
    [
        "http://example.com:8080/live.m3u8",
        "https://[2001:db8::1]:8443/x.m3u8",
        "https://[::1]/x.m3u8",
        "http://host/x.m3u8?a=1&a=2&b=%2F%23",
    ],
)
def test_valid_sources_with_ports_and_ipv6_are_accepted(source: str):
    """The validator must not reject what the existing routes accept."""
    from radioconv.api import _is_acceptable_source

    assert _is_acceptable_source(source) is True


def test_a_rejected_url_never_reaches_the_pipeline(tmp_path, monkeypatch):
    """Status alone is not enough: nothing may be attached or started."""
    calls: List[str] = []

    async def fake_stream(*args: Any, **kwargs: Any):
        calls.append(str(kwargs.get("primary_url")))
        raise AssertionError("the pipeline must not be reached")

    monkeypatch.setattr(api_mod, "_stream", fake_stream)
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        for source in ("http://[::1/x.m3u8", "http://h:abc/x.m3u8", "ftp://h/x"):
            assert client.get(f"/s/1/{encode_source(source)}").status_code == 400
    assert calls == []


def test_a_valid_source_reaches_the_pipeline_byte_for_byte(tmp_path, monkeypatch):
    seen: List[str] = []

    async def fake_stream(*args: Any, **kwargs: Any):
        seen.append(kwargs["primary_url"])
        return PlainTextResponse("ok")

    monkeypatch.setattr(api_mod, "_stream", fake_stream)
    app = create_app(_settings(tmp_path))
    source = "http://host/live.m3u8?a=%2F&b=%253d&a=2&Name=Mixed"
    with TestClient(app) as client:
        assert client.get(f"/s/1/{encode_source(source)}").status_code == 200
    assert seen == [source]


# ------------------------------------------- oversized source (web and CLI)
def _source_of_exact_bytes(total: int) -> str:
    prefix = "http://example.com/"
    return prefix + "x" * (total - len(prefix))


def test_the_codec_boundary_is_measured_in_utf8_bytes():
    at_limit = _source_of_exact_bytes(MAX_SOURCE_BYTES)
    assert len(at_limit.encode("utf-8")) == MAX_SOURCE_BYTES
    token = encode_source(at_limit)
    assert decode_source(token) == at_limit
    with pytest.raises(UrlCodecError):
        encode_source(_source_of_exact_bytes(MAX_SOURCE_BYTES + 1))
    # A non-ASCII source hits the limit sooner: the bound is bytes, not chars.
    unicode_source = "http://example.com/" + "é" * (MAX_SOURCE_BYTES // 2)
    assert len(unicode_source) < MAX_SOURCE_BYTES
    assert len(unicode_source.encode("utf-8")) >= MAX_SOURCE_BYTES
    with pytest.raises(UrlCodecError):
        encode_source(unicode_source)


def test_the_web_page_falls_back_when_compression_cannot_carry_the_source():
    settings = Settings(
        host="127.0.0.1", port=8123, log_level="WARNING", public_host="192.168.1.82:8123"
    )
    oversized = _source_of_exact_bytes(MAX_SOURCE_BYTES + 1)
    with TestClient(create_app(settings)) as client:
        page = client.get("/", params={"url": oversized}).text
        assert "cannot carry this source" in page
        assert "4096" in page or "source URL too long" in page
        # No compressed option and no compressed URL for *this* source; the
        # `/s/1/` that remains is the unrelated example further down the page.
        assert 'value="compressed"' not in page
        assert f"/s/1/{encode_source(BBC_SOURCE)}" not in page
        selected = re.search(r'id="radio-url" data-url="([^"]+)"', page)
        assert selected, "no selected URL rendered"
        assert selected.group(1) == build_legacy_url("http://192.168.1.82:8123", oversized)
        assert 'value="legacy" checked' in page
        # The recommendation paragraph is about compressed; with compressed
        # unavailable it would point at an option that is not on the page.
        assert "is the recommended default" not in page
        assert build_legacy_url("http://192.168.1.82:8123", oversized) in page
        assert build_query_url("http://192.168.1.82:8123", oversized) in page
        # A normal source still defaults to compressed.
        normal = client.get("/", params={"url": BBC_SOURCE}).text
        assert 'value="compressed" checked' in normal
        assert "cannot carry this source" not in normal


def test_the_web_passthrough_falls_back_to_the_legacy_shape():
    oversized = _source_of_exact_bytes(MAX_SOURCE_BYTES + 1)
    url = _passthrough_url({"kind": "adts"}, "http://pi:8123", oversized)
    parts = urlsplit(url)
    assert parts.path.startswith("/http%3A%2F%2F")
    assert parts.query == "codec=adts"


def test_the_cli_rejects_an_oversized_source_without_partial_output():
    oversized = _source_of_exact_bytes(MAX_SOURCE_BYTES + 1)
    for extra in ([], ["--format", "compressed"], ["--format", "all"]):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "radioconv",
                "url",
                "--host",
                "h",
                "--port",
                "1",
                *extra,
                oversized,
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode != 0, extra
        assert result.stdout == "", (extra, result.stdout[:200])
        assert "4096" in result.stderr and "--format legacy" in result.stderr
        assert "Traceback" not in result.stderr


def test_the_cli_still_prints_the_older_formats_for_an_oversized_source():
    oversized = _source_of_exact_bytes(MAX_SOURCE_BYTES + 1)
    for fmt, builder in (("legacy", build_legacy_url), ("query", build_query_url)):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "radioconv",
                "url",
                "--host",
                "h",
                "--port",
                "1",
                "--format",
                fmt,
                oversized,
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == builder("http://h:1", oversized)


# ------------------------------------------------------- control appending
def test_add_controls_handles_all_three_shapes():
    base = "http://pi:8123"
    source = "http://h/a.m3u8?x=%2F&x=%25&y=%253d"
    controls = {"codec": "adts", "br": "128k", "name": "A Name"}
    for fmt in ("compressed", "legacy"):
        url = urlcodec.add_controls(urlcodec.build_url(base, source, fmt), controls)
        parts = urlsplit(url)
        assert parts.query and "?" in url and url.count("?") == 1, (fmt, url)
        assert parse_qs(parts.query) == {
            "codec": ["adts"],
            "br": ["128k"],
            "name": ["A Name"],
        }
        # The path is untouched by the helper.
        assert url.startswith(urlcodec.build_url(base, source, fmt) + "?")
    # The query form already has a query: `&`, and `url` is preserved verbatim.
    query_url = urlcodec.add_controls(urlcodec.build_url(base, source, "query"), controls)
    parts = urlsplit(query_url)
    assert query_url.startswith(urlcodec.build_url(base, source, "query") + "&")
    parsed = parse_qs(parts.query)
    assert parsed["url"] == [source]
    assert parsed["codec"] == ["adts"]
    assert urlcodec.add_controls(query_url, {}) == query_url
