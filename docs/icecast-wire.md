# Listener wire compatibility (experimental)

This document describes the listener-facing HTTP profile introduced for the
Pure Elan Connect+ report ([issue #3](https://github.com/clifarr/HLS-Radio-Converter/issues/3)).
It is about the bytes a radio receives on port 8123, not about the source
upload side of Icecast.

> **Status:** experimental tester build. There is no confirmed Venice X defect
> and no hardware test has been performed by the project. Issue #3 stays open
> until a reporter demonstrates a change.

## What a conventional Icecast 2.4.4 mount sends

Captured with `scripts/capture-icecast-reference.py` against a stock Icecast
2.4.4 (Homebrew, macOS) serving a local MP3 source. The request was an ordinary
`GET /stream HTTP/1.1` with `Host` and `Connection: close`:

```text
HTTP/1.0 200 OK
Server: Icecast 2.4.4
Connection: Close
Date: Thu, 10 Dec 2026 22:05:45 GMT
Content-Type: audio/mpeg
Cache-Control: no-cache, no-store
Expires: Mon, 26 Jul 1997 05:00:00 GMT
Pragma: no-cache
icy-pub:0
icy-metadata:1
```

The body is raw audio until the connection closes. There is no
`Transfer-Encoding`, no `Content-Length` and no chunk terminator. With
`Icy-MetaData: 1` the same response adds `icy-metaint:16000` and interleaves
the blocks. `Range: bytes=0-` and a non-zero range are ignored: both return the
same `200` and the whole stream, with no `Content-Range` and no
`Accept-Ranges`. `HEAD` and `POST` return `400`; a missing mount returns `404`.
The same `HTTP/1.0` status line is used for HTTP/1.1 requests.

Icecast 2.5.0's source cross-check adds `Accept-Encoding: identity` and an
`Allow` header to the base response. It was not runnable on the development
machine (its `libigloo`/pthread build does not compile on current macOS), so the
2.4.4 capture is the behavioural reference and 2.5.0 is source-inspected only.

## What this build sends

For a successful live response on either URL shape:

```text
HTTP/1.0 200 OK
date: Thu, 10 Dec 2026 22:16:05 GMT
Server: HLS-Radio-Converter/2.4.5.dev1+pr.icecast
Content-Type: audio/mpeg
Cache-Control: no-cache, no-store
Expires: Mon, 26 Jul 1997 05:00:00 GMT
Pragma: no-cache
icy-name: BBC Radio Newcastle
icy-description: HLS Radio Converter
icy-br: 192
icy-metaint: 16128
Connection: close
```

The body is raw audio, connection-delimited. `icy-metaint` appears only when
both `icy_song_metadata` is enabled and the request sent `Icy-MetaData: 1`.
`icy-br` is the configured rate for a re-encode, or the measured rate for a
forwarded stream; it is omitted before either is known. `Connection: close` is
added by h11 and appears last in the block.

Every other endpoint (`/health`, `/metrics`, `/`, `/settings`, `/docs`, errors)
stays on ordinary HTTP/1.1 with chunked or content-length framing.

### Deliberate differences from Icecast 2.4.4

| Difference | Reason |
|---|---|
| `Server: HLS-Radio-Converter/<version>` | We do not spoof Icecast's identity. |
| `date` (lower-case) appears first, from Uvicorn | Dynamic, and owned by the HTTP server. |
| `Connection: close` value is lower-case | h11 normalizes the token; values are case-insensitive. |
| No `icy-pub`, `icy-metadata`, `icy-genre` | We do not know them; inventing public status or genre would be false. |
| No `icy-url` | There is no safe public station URL; upstream URLs may contain credentials or signed query strings. |
| `icy-br` may be absent | Better than claiming a configured transcode rate for a forwarded stream. |
| Metadata interval `16128`, not `16000` | A whole number of audio frames and Shoutcast 16-byte blocks, so a block never splits a frame. The header and body agree. |
| `HEAD` / unsupported methods → `405` | Icecast 2.4.4 returns `400`. `405` is the correct status for a resource with no HEAD representation; neither starts a pipeline. |
| Error bodies are FastAPI JSON/plain text, not Icecast HTML | The status codes are what clients act on; matching the HTML would add no compatibility. |
| No `Accept-Encoding: identity`, `Allow` | Those are 2.5.0 additions, not present in the 2.4.4 reference. |
| Header order | Semantically irrelevant; the block is built for readable conventional casing. |

## Diagnostics

Every stream attempt now logs a small, bounded set of lines:

```text
stream attempt rejected: client=… method=GET http=1.1 route=query status=400 reason=invalid-url metadata=no
listener … subscribed: client=… target=https://host/path method=GET http=1.1 route=query metadata=no wire=icecast
listener … headers ready in 0.21s (wire=icecast, content-type=audio/mpeg, icy-metaint=16128)
listener … first audio in 0.43s
listener … closed after 12.4s (312 KiB): client-disconnect
```

`target` is reduced to scheme/host/path: query strings and userinfo are
removed. Rejections are rate-limited per peer and reason (one line per minute,
with a suppressed count on the next one), so a reconnecting radio cannot flood
the journal. Audio buffers are never logged.

`access_log = true` still logs the full request path, including the encoded
upstream URL and its query string, because that is what Uvicorn's access log is.
Leave it off when sharing a journal publicly.

`radioconv check --end-to-end` validates the pipeline, not the HTTP wire
profile: it generates HLS and reads the output directly, without a listener
socket. The wire profile is covered by `tests/test_icecast_wire.py`, which runs
the real server and reads raw TCP.

## Trying the tester build

The standard Raspberry Pi layout is unchanged (`/opt/radioconv/venv`,
`/etc/radioconv`, `/var/lib/radioconv`, `radioconv.service`). A separate clone
avoids modifying an existing checkout:

```bash
cd ~
git clone --branch fix/icecast-compatibility --single-branch \
    https://github.com/clifarr/HLS-Radio-Converter.git HLS-Radio-Converter-icecast-test
cd HLS-Radio-Converter-icecast-test
sudo /opt/radioconv/venv/bin/python -m pip install --upgrade .
sudo systemctl restart radioconv
/opt/radioconv/venv/bin/radioconv --version
sudo systemctl status radioconv --no-pager
```

Use the same URLs and settings as before. Test once with song titles disabled
(if that is how the previous build was tested), then with them enabled, and try
both MP3 and AAC where the radio supports them. Record `git rev-parse HEAD` so
the exact build is known.

If playback fails, a short redacted journal excerpt is the useful evidence:

```bash
sudo journalctl -u radioconv -f
```

Roll back without touching configuration or state:

```bash
cd ~/HLS-Radio-Converter-icecast-test
git fetch origin tag v2.4.4
git switch --detach v2.4.4
sudo /opt/radioconv/venv/bin/python -m pip install --upgrade .
sudo systemctl restart radioconv
/opt/radioconv/venv/bin/radioconv --version
```

Do not uninstall the service or delete `/var/lib/radioconv` to switch builds.
