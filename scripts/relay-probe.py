#!/usr/bin/env python3
"""Serve a known-working station's audio through this project's own HTTP stack.

A development tool for isolating "our HTTP is wrong" from "our audio is wrong"
on a radio that will not play the converter but *will* play a conventional
Icecast stream. It sends exactly the header block the converter sends (same
status line, same framing, same ICY fields) and then relays the bytes of an
upstream MP3 stream unchanged.

If the radio plays this, the wire protocol is fine and the problem is the audio
the converter produces. If it does not, the wire protocol is still the problem -
and the difference is then between this response and the upstream's.

    python scripts/relay-probe.py --port 8124 --upstream http://ice2.somafm.com/groovesalad-128-mp3

Then point the radio at ``http://<pi>:8124/stream.mp3``.

This is deliberately not part of the package: it exists to answer one question,
it proxies somebody else's stream, and it must never be installed as a feature.
"""

from __future__ import annotations

import argparse
import contextlib
import socket
import threading
import time
import urllib.request
from typing import List, Optional, Tuple

DEFAULT_UPSTREAM = "http://ice2.somafm.com/groovesalad-128-mp3"

#: A User-Agent the upstream will serve. SomaFM answers 403 to the radios' own
#: ``FSL IR*`` signatures and to curl's default, so the relay identifies itself
#: as a media player rather than pretending to be the radio.
UPSTREAM_AGENT = "VLC/3.0.20 LibVLC/3.0.20"


def build_header(
    *,
    content_type: str,
    name: str,
    description: str,
    url: str,
    genre: str,
    bitrate: int,
    legacy_format: bool,
    metaint: Optional[int] = None,
) -> bytes:
    """The live response block, in the same shape the converter produces.

    ``legacy_format`` writes the ``icy-*`` fields with no space after the colon,
    exactly as ``radioconv.wire_h11`` does for profile C/D; without it every
    field uses ``name: value`` as profile A/B does.
    """
    sep = b":" if legacy_format else b": "
    lines: List[Tuple[bytes, bytes]] = [
        (b"HTTP/1.0 200 OK", b""),
        (b"Server", b"HLS-Radio-Converter/relay-probe"),
        (b"Connection", b"Close"),
        (b"Content-Type", content_type.encode()),
        (b"Cache-Control", b"no-cache, no-store"),
        (b"Expires", b"Mon, 26 Jul 1997 05:00:00 GMT"),
        (b"Pragma", b"no-cache"),
    ]
    icy: List[Tuple[bytes, bytes]] = [
        (b"icy-name", name.encode()),
        (b"icy-description", description.encode()),
        (b"icy-url", url.encode()),
        (b"icy-genre", genre.encode()),
        (b"icy-pub", b"0"),
        (b"icy-br", str(bitrate).encode()),
    ]
    if metaint is not None:
        icy.append((b"icy-metaint", str(metaint).encode()))

    out = bytearray()
    out += lines[0][0] + b"\r\n"
    for key, value in lines[1:]:
        out += key + b": " + value + b"\r\n"
    for key, value in icy:
        out += key + sep + value + b"\r\n"
    out += b"\r\n"
    return bytes(out)


def pump(conn: socket.socket, upstream_url: str, metaint: Optional[int]) -> None:
    """Relay the upstream body to *conn* until either side goes away."""
    if not upstream_url.startswith(("http://", "https://")):
        raise ValueError("--upstream must be an http(s) URL")
    request = urllib.request.Request(  # noqa: S310 - scheme checked above
        upstream_url,
        headers={
            "User-Agent": UPSTREAM_AGENT,
            # Ask for metadata only when this relay advertises a grid, so the
            # bytes on the wire match the header exactly.
            **({"Icy-MetaData": "1"} if metaint is not None else {}),
        },
    )
    sent = 0
    started = time.monotonic()
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        while True:
            chunk = response.read(8192)
            if not chunk:
                break
            conn.sendall(chunk)
            sent += len(chunk)
    elapsed = max(0.001, time.monotonic() - started)
    print(
        f"  relayed {sent} bytes in {elapsed:.1f}s ({sent * 8 / elapsed / 1000:.1f} kbit/s)",
        flush=True,
    )


def handle(
    conn: socket.socket,
    addr: Tuple[str, int],
    args: argparse.Namespace,
) -> None:
    try:
        conn.settimeout(20)
        request = b""
        while b"\r\n\r\n" not in request and len(request) < 8192:
            chunk = conn.recv(4096)
            if not chunk:
                return
            request += chunk
        head = request.split(b"\r\n\r\n", 1)[0].decode("latin-1", "replace")
        first = head.split("\r\n", 1)[0]
        agent = ""
        for line in head.split("\r\n")[1:]:
            if line.lower().startswith("user-agent:"):
                agent = line.split(":", 1)[1].strip()[:48]
        print(f"[{addr[0]}] {first}  ua={agent or '-'}", flush=True)

        conn.sendall(
            build_header(
                content_type=args.content_type,
                name=args.name,
                description=args.description,
                url=args.url,
                genre=args.genre,
                bitrate=args.bitrate,
                legacy_format=not args.standard_spacing,
                metaint=args.metaint,
            )
        )
        pump(conn, args.upstream, args.metaint)
    except Exception as exc:  # noqa: BLE001 - a probe must report, never crash
        print(f"[{addr[0]}] ended: {type(exc).__name__}: {exc}", flush=True)
    finally:
        with contextlib.suppress(OSError):
            conn.close()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8124)
    parser.add_argument("--upstream", default=DEFAULT_UPSTREAM)
    parser.add_argument("--content-type", default="audio/mpeg")
    parser.add_argument("--name", default="Relay Probe")
    parser.add_argument("--description", default="HLS Radio Converter")
    parser.add_argument(
        "--url",
        default="https://github.com/clifarr/HLS-Radio-Converter",
        help="the icy-url to advertise",
    )
    parser.add_argument("--genre", default="Various")
    parser.add_argument("--bitrate", type=int, default=128)
    parser.add_argument(
        "--metaint",
        type=int,
        default=None,
        help="advertise an ICY metadata grid (only with an upstream that provides one)",
    )
    parser.add_argument(
        "--standard-spacing",
        action="store_true",
        help="write 'name: value' instead of Icecast's no-space ICY form",
    )
    args = parser.parse_args(argv)

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((args.host, args.port))
    server.listen(8)
    print(
        f"relay-probe on http://{args.host}:{args.port}/stream.mp3 -> {args.upstream}",
        flush=True,
    )
    print("  every request gets the converter's own header block; Ctrl+C stops.", flush=True)
    try:
        while True:
            conn, addr = server.accept()
            threading.Thread(target=handle, args=(conn, addr, args), daemon=True).start()
    except KeyboardInterrupt:
        print("\nstopping")
    finally:
        server.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
