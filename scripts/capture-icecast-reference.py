#!/usr/bin/env python3
"""Capture the raw HTTP behaviour of a reference Icecast listener mount.

This is a development tool, not part of the service.  It sends the requests a
radio (and the probes in the PR description) actually send, over a raw socket,
so the status line, header casing, framing headers and first body bytes are
visible.  ``curl``/``httpx`` hide exactly the differences this project needs to
compare.

Reference setup used for the values in the PR (Icecast 2.4.4, macOS/Homebrew)::

    <icecast>
      <hostname>127.0.0.1</hostname>
      <listen-socket>
        <port>18000</port>
        <bind-address>127.0.0.1</bind-address>
      </listen-socket>
      <authentication>
        <source-password>hackme</source-password>
        <admin-user>admin</admin-user>
        <admin-password>hackme</admin-password>
      </authentication>
      <mount><mount-name>/stream</mount-name></mount>
      <limits>
        <burst-on-connect>1</burst-on-connect>
        <burst-size>65535</burst-size>
      </limits>
    </icecast>

Feed it a finite MP3 so the mount exists::

    ffmpeg -re -i fixture.mp3 -c copy -f mp3 \\
        -content_type audio/mpeg icecast://source:hackme@127.0.0.1:18000/stream

Then::

    python scripts/capture-icecast-reference.py --port 18000 --mount /stream

The output is a text report; a body prefix is included as hex and printable
ASCII.  A real station's ``icy-name`` or metadata may identify the station -
redact it before pasting the report into a public issue.
"""

from __future__ import annotations

import argparse
import socket
import time
from typing import Dict, List, Optional, Tuple


def _request(method: str, target: str, version: str, headers: List[Tuple[str, str]]) -> bytes:
    lines = [f"{method} {target} {version}"]
    for name, value in headers:
        lines.append(f"{name}: {value}")
    lines.append("")
    lines.append("")
    return "\r\n".join(lines).encode("latin-1")


def _capture(host: str, port: int, request: bytes, seconds: float, limit: int) -> Dict[str, object]:
    started = time.monotonic()
    sock = socket.create_connection((host, port), timeout=5)
    sock.sendall(request)
    sock.settimeout(0.5)
    data = b""
    closed = False
    try:
        while len(data) < limit and time.monotonic() - started < seconds:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                closed = True
                break
            data += chunk
    finally:
        sock.close()
    head, separator, body = data.partition(b"\r\n\r\n")
    return {
        "request": request.decode("latin-1").replace("\r\n", "\\r\\n"),
        "header": (head + separator).decode("latin-1"),
        "body_bytes": len(body),
        "body_hex": body[:96].hex(),
        "body_ascii": "".join(chr(b) if 32 <= b < 127 else "." for b in body[:96]),
        "closed_within_capture": closed,
        "seconds": round(time.monotonic() - started, 2),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18000)
    parser.add_argument("--mount", default="/stream")
    parser.add_argument("--seconds", type=float, default=2.0)
    parser.add_argument("--limit", type=int, default=200_000)
    args = parser.parse_args(argv)

    common = [("Host", f"{args.host}:{args.port}")]
    cases = [
        ("HTTP/1.0, no Host", _request("GET", args.mount, "HTTP/1.0", [])),
        ("HTTP/1.0, Host", _request("GET", args.mount, "HTTP/1.0", common)),
        (
            "HTTP/1.1, Connection: close",
            _request("GET", args.mount, "HTTP/1.1", [*common, ("Connection", "close")]),
        ),
        (
            "HTTP/1.1, Icy-MetaData: 1",
            _request(
                "GET",
                args.mount,
                "HTTP/1.1",
                [*common, ("Icy-MetaData", "1"), ("Connection", "close")],
            ),
        ),
        (
            "HTTP/1.1, Range: bytes=0-",
            _request(
                "GET",
                args.mount,
                "HTTP/1.1",
                [*common, ("Range", "bytes=0-"), ("Connection", "close")],
            ),
        ),
        (
            "HTTP/1.1, Range: bytes=100-200",
            _request(
                "GET",
                args.mount,
                "HTTP/1.1",
                [*common, ("Range", "bytes=100-200"), ("Connection", "close")],
            ),
        ),
        (
            "HEAD",
            _request("HEAD", args.mount, "HTTP/1.1", [*common, ("Connection", "close")]),
        ),
        (
            "POST",
            _request("POST", args.mount, "HTTP/1.1", [*common, ("Content-Length", "0")]),
        ),
        (
            "missing mount",
            _request("GET", args.mount + "-missing", "HTTP/1.1", common),
        ),
    ]

    for name, request in cases:
        print("=" * 78)
        print(name)
        print("-" * 78)
        try:
            result = _capture(args.host, args.port, request, args.seconds, args.limit)
        except OSError as exc:
            print(f"error: {exc}")
            continue
        print(result["header"] or "(no complete header received)")
        print(
            f"body: {result['body_bytes']} bytes in capture, "
            f"closed={result['closed_within_capture']}, "
            f"elapsed={result['seconds']}s"
        )
        print(f"hex  : {result['body_hex']}")
        print(f"ascii: {result['body_ascii']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
