"""Compressed radio URLs: an opaque, stateless playback token.

Why this exists
---------------
Some internet radios treat a playback URL containing ``.m3u8`` as a playlist
even when the response is continuous MP3, and refuse to play it. The source URL
has to be present somewhere for the converter to know what to fetch, so the fix
is to make it *opaque*: compress it with a small fixed dictionary and encode the
result as URL-safe Base64, whose alphabet (``A-Z a-z 0-9 - _``) cannot contain a
period - so the *token* cannot contain ``.m3u8``, which is the string that
misleads a radio's classifier.

That is compression, not encryption. Anyone can decode the token; the point is
only that a radio's URL classifier cannot see an HLS-looking string. Never
describe it as protecting credentials or signed query strings - a token
containing one is exactly as sensitive as the URL inside it.

The format
----------
SMAZ-style one-byte codewords with a radio-specific dictionary::

    0..253   dictionary entry with that index
    0xFE     the next byte is a verbatim literal
    0xFF n   n+1 (1..256) verbatim literal bytes follow

The dictionary is **frozen**. Reordering or editing it silently breaks every
URL already handed to a listener, so it is a versioned wire format: a future
incompatible change gets a new route version (``/s/2/...``) and v1 stays
decodable forever. The digest in :data:`DICTIONARY_SHA256` is asserted by the
tests so an accidental edit fails the build.

The encoder is deterministic - longest match at each position, ties to the
lower index - so the same source always produces the same token and golden
vectors are meaningful.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

#: The permanent wire-format version. Not the application version.
WIRE_VERSION = 1

#: Longest source URL accepted, in UTF-8 bytes.
MAX_SOURCE_BYTES = 4096

#: Longest compressed payload accepted, in bytes.
MAX_COMPRESSED_BYTES = 8192

#: Longest unpadded Base64 token accepted, in characters.
MAX_TOKEN_CHARS = 10923

#: The route prefix. A trailing slash keeps the version a path segment.
ROUTE_PREFIX = "/s/"

#: Escapes, mirroring SMAZ's scheme with a custom codebook.
ESCAPE_LITERAL = 0xFE
ESCAPE_RUN = 0xFF

_ASCII = tuple(bytes([i]) for i in range(32, 127))

_SEED = (
    b"https://",
    b"http://",
    b"/playlist.m3u8",
    b"/master.m3u8",
    b"/index.m3u8",
    b"/live.m3u8",
    b"/chunklist.m3u8",
    b"/master.norewind.m3u8",
    b"/chunks.m3u8",
    b"/hls.m3u8",
    b"/manifest.m3u8",
    b".m3u8",
    b"/live/",
    b"/hls/",
    b"/audio/",
    b"/radio/",
    b"/stream",
    b"/playlist",
    b"/master",
    b"/index",
    b"/i/",
    b"stream",
    b"radio",
    b"live",
    b"audio",
    b"cdn",
    b"aac",
    b"hls",
    b"akamaized.net",
    b"akamaihd.net",
    b"streamtheworld.com",
    b"cloudfront.net",
    b"streamlock.net",
    b"leanstream.co",
    b"stream.radiofrance.fr",
    b"live.xmcdn.com",
    b"satellitepull.cnr.cn",
    b".com",
    b".net",
    b".cn",
    b".fm",
    b".org",
    b".co.uk",
    b".isml/",
    b"/pool_",
    b"norewind",
    b"rj-tok=",
    b"rj-ttl=",
)

_MERGES = (
    b"st",
    b"an",
    b"in",
    b"tv",
    b"er",
    b"00",
    b"on",
    b".com/",
    b"ed",
    b".stream",
    b"ch",
    b"fm",
    b"19",
    b"it",
    b"al",
    b"ma",
    b"re",
    b"live.",
    b"en",
    b"la",
    b"ra",
    b"stream.",
    b"12",
    b"un",
    b"li",
    b"ing",
    b"ia",
    b"de",
    b"s.",
    b"eb",
    b"ro",
    b"35",
    b"ca",
    b"10",
    b".s",
    b"or",
    b"2.",
    b"1.",
    b"ti",
    b".net/",
    b"ai",
    b"s-",
    b"di",
    b"med",
    b":19",
    b"ww",
    b"ce",
    b"s/",
    b"le",
    b"64",
    b"live/",
    b"gb",
    b"01",
    b"rt",
    b"22",
    b"list",
    b"media",
    b"am",
    b"bc",
    b":1935",
    b"il",
    b"id",
    b"lay",
    b"mo",
    b"/radio",
    b".stream/playlist.m3u8",
    b"co",
    b".p",
    b"90",
    b"https://stream.",
    b"20",
    b"web",
    b"ge",
    b"se",
    b"3.",
    b".b",
    b"ne",
    b"80",
    b"lo",
    b"11",
    b"/s",
    b".cn/",
    b".t",
    b"aac/playlist.m3u8",
    b"128",
    b"32",
    b"play",
    b"vo",
    b"hls-",
    b"ar",
    b"ve",
    b"ster",
    b"chun",
    b"chunk",
    b"24",
    b"yo",
    b".tv",
    b"ran",
    b"da",
    b"/live",
    b"30",
    b"vi",
    b"/f",
    b"si",
    b"15",
    b"69",
    b"master",
    b"chunklist",
    b"/b",
    b".c",
    b"https://radio",
)

#: The frozen v1 codebook. Order is the wire format: index == codeword.
DICTIONARY: Tuple[bytes, ...] = _ASCII + _SEED + _MERGES

#: SHA-256 of ``b"\x00".join(DICTIONARY)`` - an accidental edit fails the tests.
DICTIONARY_SHA256 = "0a6568ca225c9610dbf23e2157c58afd0c217321946ba75e4379cb81a24c814a"


class UrlCodecError(ValueError):
    """A token that cannot be decoded into an acceptable source URL."""


def _index_by_first_byte() -> Dict[int, List[Tuple[int, bytes]]]:
    """Dictionary entries grouped by first byte, index order preserved."""
    table: Dict[int, List[Tuple[int, bytes]]] = {}
    for index, entry in enumerate(DICTIONARY):
        table.setdefault(entry[0], []).append((index, entry))
    return table


_BY_FIRST = _index_by_first_byte()


def dictionary_digest() -> str:
    """The codebook's digest, so a fixture can pin it without the tuple."""
    return hashlib.sha256(b"\x00".join(DICTIONARY)).hexdigest()


# ----------------------------------------------------------------- encoding
def compress(data: bytes) -> bytes:
    """Compress *data* with the v1 codebook.

    Longest match at each position, ties to the lower index, so the output is
    deterministic. Unmatched bytes become a verbatim escape or a bounded run.
    """
    out = bytearray()
    index = 0
    length = len(data)
    while index < length:
        best: Optional[Tuple[int, bytes]] = None
        for candidate_index, entry in _BY_FIRST.get(data[index], ()):
            if data.startswith(entry, index) and (best is None or len(entry) > len(best[1])):
                best = (candidate_index, entry)
        if best is not None:
            out.append(best[0])
            index += len(best[1])
            continue
        # Everything here is at most one byte, so runs stay contiguous.
        run_start = index
        while index < length and data[index] not in _BY_FIRST:
            index += 1
        if index == run_start:  # pragma: no cover - defensive
            index += 1
        run = data[run_start:index]
        while run:
            take, run = run[:256], run[256:]
            if len(take) == 1:
                out.append(ESCAPE_LITERAL)
                out.append(take[0])
            else:
                out.append(ESCAPE_RUN)
                out.append(len(take) - 1)
                out.extend(take)
    return bytes(out)


def decompress(payload: bytes) -> bytes:
    """Expand a v1 payload, refusing anything that could over-expand.

    Every append is bounds-checked against :data:`MAX_SOURCE_BYTES` *before* it
    happens, so a crafted token cannot make the process allocate arbitrarily.
    """
    if len(payload) > MAX_COMPRESSED_BYTES:
        raise UrlCodecError("compressed payload too large")
    out = bytearray()
    index = 0
    length = len(payload)
    while index < length:
        code = payload[index]
        index += 1
        if code < ESCAPE_LITERAL:
            chunk = DICTIONARY[code]
            if len(out) + len(chunk) > MAX_SOURCE_BYTES:
                raise UrlCodecError("decoded URL too large")
            out.extend(chunk)
        elif code == ESCAPE_LITERAL:
            if index >= length:
                raise UrlCodecError("truncated literal escape")
            if len(out) + 1 > MAX_SOURCE_BYTES:
                raise UrlCodecError("decoded URL too large")
            out.append(payload[index])
            index += 1
        else:
            if index >= length:
                raise UrlCodecError("truncated run escape")
            run = payload[index] + 1
            index += 1
            if index + run > length:
                raise UrlCodecError("truncated literal run")
            if len(out) + run > MAX_SOURCE_BYTES:
                raise UrlCodecError("decoded URL too large")
            out.extend(payload[index : index + run])
            index += run
    if not out:
        raise UrlCodecError("empty payload")
    return bytes(out)


def encode_source(url: str) -> str:
    """The unpadded URL-safe Base64 token for *url*."""
    raw = url.encode("utf-8")
    if len(raw) > MAX_SOURCE_BYTES:
        raise UrlCodecError("source URL too long")
    return base64.urlsafe_b64encode(compress(raw)).decode("ascii").rstrip("=")


def decode_source(token: str) -> str:
    """Recover the source URL from *token*, or raise :class:`UrlCodecError`.

    Strict on every axis that could make two different tokens mean the same
    thing: the alphabet, the length, the padding, the trailing bits and the
    UTF-8. A malformed token is rejected before any network I/O happens.
    """
    if not token:
        raise UrlCodecError("empty token")
    if len(token) > MAX_TOKEN_CHARS:
        raise UrlCodecError("token too long")
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    if any(character not in allowed for character in token):
        raise UrlCodecError("token contains characters outside base64url")
    if len(token) % 4 == 1:
        raise UrlCodecError("impossible token length")
    padded = token + "=" * (-len(token) % 4)
    try:
        payload = base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError) as exc:  # pragma: no cover - length is checked
        raise UrlCodecError("token is not valid base64url") from exc
    if len(payload) > MAX_COMPRESSED_BYTES:
        raise UrlCodecError("compressed payload too large")
    # Canonical form: reject unused trailing bits, so one compressed byte
    # sequence has one Base64 spelling. (The encoder is deterministic, but the
    # grammar allows other valid codeword sequences for the same URL; those
    # decode too and are not rejected.)
    if base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=") != token:
        raise UrlCodecError("token is not canonically encoded")
    raw = decompress(payload)
    try:
        url = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UrlCodecError("decoded bytes are not valid UTF-8") from exc
    if any(character in url for character in ("\r", "\n", "\x00")):
        raise UrlCodecError("decoded URL contains a prohibited control character")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in url):
        raise UrlCodecError("decoded URL contains a control character")
    return url


# ------------------------------------------------------------------ URLs
def build_radio_url(base: str, source: str) -> str:
    """The compressed playback URL for *source* on the server at *base*.

    *base* is scheme, host and port only, e.g. ``http://pi:8123``. The result is
    directly playable: no redirect, no database, nothing outside the URL.
    """
    return f"{base.rstrip('/')}{ROUTE_PREFIX}{WIRE_VERSION}/{encode_source(source)}"


def build_legacy_url(base: str, source: str) -> str:
    """The original ``/<percent-encoded-source-url>`` form, unchanged."""
    from urllib.parse import quote

    return f"{base.rstrip('/')}/{quote(source, safe='')}"


def build_query_url(base: str, source: str) -> str:
    """The ``/stream?url=...`` form, unchanged."""
    from urllib.parse import quote

    return f"{base.rstrip('/')}/stream?url={quote(source, safe='')}"


#: The playback formats, in the order the CLI and UI present them.
FORMATS: Tuple[str, ...] = ("compressed", "legacy", "query")

#: Human labels, kept next to the identifiers so UI and docs cannot drift.
FORMAT_LABELS = {
    "compressed": "Compressed (recommended)",
    "legacy": "Legacy (v1)",
    "query": "Query string",
}

#: Short labels for the page's segmented control. The full label with
#: "(recommended)" is too long for a segment, and the page says in prose which
#: format is recommended - the list of all formats keeps the full labels.
FORMAT_SHORT_LABELS = {
    "compressed": "Compressed",
    "legacy": "Legacy (v1)",
    "query": "Query string",
}


def build_url(base: str, source: str, fmt: str = "compressed") -> str:
    """The playback URL for *source* in *fmt*."""
    if fmt == "compressed":
        return build_radio_url(base, source)
    if fmt == "legacy":
        return build_legacy_url(base, source)
    if fmt == "query":
        return build_query_url(base, source)
    raise ValueError(f"unknown URL format {fmt!r}")


def all_urls(base: str, source: str) -> Dict[str, str]:
    """Every format, keyed by identifier, for the UI and ``--format all``."""
    return {fmt: build_url(base, source, fmt) for fmt in FORMATS}


def add_controls(url: str, controls: Dict[str, Any]) -> str:
    """Append converter overrides to an already generated playback URL.

    The three formats have different shapes, so the separator is not a detail
    that can be hard-coded: ``/s/1/<token>`` and the legacy path have no query
    at all, while ``/stream?url=...`` already has one. Getting this wrong is
    silent - ``/s/1/TOKEN&codec=adts`` puts the override *inside the token*,
    where the strict decoder rejects it as a malformed path.

    Values are encoded with :func:`urllib.parse.urlencode`; the path and any
    existing nested query are left exactly as they are.
    """
    from urllib.parse import urlencode

    if not controls:
        return url
    separator = "&" if urlsplit(url).query else "?"
    return f"{url}{separator}{urlencode(controls)}"
