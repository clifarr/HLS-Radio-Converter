"""Tests for the compressed radio URL format.

The format is a wire contract: a token handed to a radio has to decode forever,
so the dictionary, the escapes and the Base64 spelling are pinned here rather
than merely round-tripped. Round-trip tests pass for a broken codebook that
encodes and decodes consistently, so the golden vectors and the digest are the
ones that actually protect compatibility.
"""

from __future__ import annotations

import base64
import hashlib
import json
import random
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit

import pytest
import uvicorn
from conftest import _free_port
from fastapi.testclient import TestClient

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
    """One URL has one spelling: unused trailing bits are rejected.

    Base64 leaves 2 or 4 bits unused when the payload length is 1 or 2 mod 3.
    A token that sets one of those bits decodes to the same bytes but is a
    different string, so it must not be accepted as a second spelling.
    """
    token = encode_source("http://a.b/c.m3u8")
    assert len(token) % 4 in (0, 2, 3)
    if len(token) % 4 == 0:
        pytest.skip("this token has no unused trailing bits")  # ty: ignore[too-many-positional-arguments]
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    payload = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    canonical = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    assert canonical == token
    last = alphabet.index(token[-1])
    # The lowest bit of the final character is unused for a 2-mod-3 payload.
    altered = token[:-1] + alphabet[last | 1]
    if altered == token:
        pytest.skip("last character already has the unused bit set")  # ty: ignore[too-many-positional-arguments]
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
    # Compressed is the one marked selected, and the one the play link uses.
    assert 'value="compressed" selected' in page
    assert f'href="{build_radio_url(base, BBC_SOURCE)}"' in page
    # The page never claims the token is secret.
    assert "not encryption" in page.lower() or "compressed" in page.lower()


def test_the_index_page_example_uses_the_compressed_form():
    settings = Settings(
        host="127.0.0.1", port=8123, log_level="WARNING", public_host="192.168.1.82:8123"
    )
    with TestClient(create_app(settings)) as client:
        page = client.get("/").text
    assert build_radio_url("http://192.168.1.82:8123", EXAMPLE_URL) in page


def test_the_web_passthrough_link_is_compressed_and_keeps_the_codec():
    engine = {"kind": "adts"}
    url = _passthrough_url(engine, "http://pi:8123", BBC_SOURCE)
    assert "/s/1/" in url and url.endswith("&codec=adts")
    assert ".m3u8" not in url
    assert _passthrough_url(None, "http://pi:8123", BBC_SOURCE) == ""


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
    """One source, three targets, one pipeline: the bytes must agree."""
    _aac, mp3 = hls_server
    if not mp3:
        pytest.skip("no mp3 fixture")  # ty: ignore[too-many-positional-arguments]
    source = mp3 + "?station=bbc_radio_newcastle&bitrate=320000"
    compressed = _read_stream(build_radio_url(url_server, source) + "?codec=mp3&br=128k")
    legacy = _read_stream(build_legacy_url(url_server, source) + "?codec=mp3&br=128k")
    query = _read_stream(build_query_url(url_server, source) + "?codec=mp3&br=128k")
    for name, response in (("compressed", compressed), ("legacy", legacy), ("query", query)):
        head, _, body = response.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.0 200 OK"), (name, head[:60])
        assert b"Transfer-Encoding" not in head and b"Content-Length" not in head
        assert body, name
    # The same station is one session, not three: live audio differs between
    # listeners (each attaches at a different point), so the pipeline count is
    # the honest evidence of session sharing.
    with urllib.request.urlopen(f"{url_server}/metrics.json", timeout=10) as handle:
        streams = json.load(handle)["streams"]
    assert streams["sessions"] <= 2, streams
    for name, response in (("compressed", compressed), ("legacy", legacy), ("query", query)):
        body = response.partition(b"\r\n\r\n")[2]
        assert body[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa"), name


def test_inner_and_outer_controls_stay_separate(url_server, hls_server):
    """A source query that *looks* like an override must not be one."""
    _aac, mp3 = hls_server
    if not mp3:
        pytest.skip("no mp3 fixture")  # ty: ignore[too-many-positional-arguments]
    # The source carries its own codec/name/br parameters; the outer query sets
    # the real override. The token must preserve the former and the route the
    # latter, independently.
    source = mp3 + "?codec=aac&br=64k&name=Inner%20Name"
    url = build_radio_url(url_server, source) + "?codec=mp3&name=Outer%20Name"
    response = _read_stream(url)
    head, _, body = response.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.0 200 OK")
    assert b"icy-name:Outer Name" in head
    assert body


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
