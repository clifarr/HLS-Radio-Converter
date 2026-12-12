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

## A/B wire profiles (dev2)

Two independent settings select the response shape. Both are read per
response, so a change applies to the next listener without a restart; the
startup log and every listener's `headers ready` line name the active profile.

| Profile | `icy_extended_headers` | `icy_legacy_format` | What it tests |
|---|---|---|---|
| A | `false` | `false` | dev1's wire exactly: no station fields, ordinary `name: value` spacing |
| B | `true` | `false` | station metadata alone |
| C | `false` | `true` | serialization alone |
| D (**default**) | `true` | `true` | both together |

`icy_extended_headers` adds `icy-url`, `icy-genre` and `icy-pub`; it never
suppresses the fields that were already sent. `icy_legacy_format` writes only
the `icy-*` fields with no space after the colon (`icy-name:Radio 4`), which is
how a stock Icecast serialises them; every other field keeps the standard
`name: value` spacing. Turning it off uses h11's ordinary writer.

To A/B a build, edit `/etc/radioconv/config.toml` (back it up first) and
restart:

```toml
icy_extended_headers = true
icy_legacy_format = true
icy_url = "http://example.com/radio"   # optional; see below
icy_genre = "Various"                  # optional
```

Remove those lines to return to the defaults. Removing them is also what a
rollback to a build that predates them requires: an older version ignores
unknown keys, but keeping the file minimal avoids confusion.

### `icy-url` semantics

`icy-url` is converter information, not a claimed station website. There is no
per-station homepage in this service and it must not be derived from a source
URL, which can carry credentials or signed query parameters. The default points
at the project:

```text
icy-url:https://github.com/clifarr/HLS-Radio-Converter
```

It accepts only an absolute `http://` or `https://` URL with a host, no
credentials, no query string, no fragment, no whitespace or control characters,
and at most 200 characters. Invalid values are refused at load time rather than
rewritten. A plain `http://` value is supported so firmware that dislikes
`https://` can be tested on its own.

`icy-genre` defaults to the neutral `Various`; nothing is inferred from a
station's name. `icy-pub` is always `0`: this converter does not publish a
listener mount to an Icecast directory.

## What this build sends

For a successful live response on either URL shape:

Default (profile D), captured from a raw socket:

```text
HTTP/1.0 200 OK
date: Fri, 11 Dec 2026 20:36:22 GMT
Server: HLS-Radio-Converter/2.4.5.dev3+pr.icecast
Content-Type: audio/mpeg
Cache-Control: no-cache, no-store
Expires: Mon, 26 Jul 1997 05:00:00 GMT
Pragma: no-cache
icy-name:BBC Radio Newcastle
icy-description:HLS Radio Converter
icy-url:https://github.com/clifarr/HLS-Radio-Converter
icy-genre:Various
icy-pub:0
icy-br:128
Connection: close
```

`icy-metaint` appears after `icy-br` when metadata is both enabled and
requested. Note the missing space after each `icy-*` colon, and its presence on
`Content-Type` and the rest.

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

## Fresh reference captures (2026-12-11)

Re-captured for this build, because a historical capture is not evidence about
today's server.

**Stock Icecast 2.4.4** (local, MP3 source) still serialises the forwarded ICY
fields with no space after the colon - confirmed both on the wire and in
`src/format.c` (`"icy-br:%u\r\n"`, `"icy-name:%s\r\n"`, `"icy-pub:%s\r\n"`).

**SomaFM `groovesalad-128-mp3`** (the maintainer- and reporter-confirmed working
control), fetched 2026-12-11 20:33 UTC. Note that this is Icecast-KH, and it
uses a *space*:

```text
HTTP/1.0 200 OK
Server: Icecast 2.4.0-kh22-Soma1.9
Connection: Close
...
Content-Type: audio/mpeg
icy-br: 128
icy-genre: Ambient Chill
icy-name: Groove Salad: a nicely chilled plate of ambient beats and grooves. [SomaFM]
icy-notice1: <BR>This stream requires <a href="http://www.winamp.com/">Winamp</a><BR>
icy-notice2: SHOUTcast Distributed Network Audio Server/Linux v1.9.5<BR>
icy-pub: 0
icy-url: http://somafm.com
icy-metaint: 45000
```

Two things follow. The no-space form is stock Icecast's, not universal, so
`icy_legacy_format` remains an experiment rather than a correctness fix.
`icy-notice1`/`icy-notice2` are SomaFM's own Winamp/Shoutcast banners; they are
not copied here, and a capture of the working control is not proof that they
matter.

SomaFM answers `403` to both `FSL IR2.11` and `FSL IR/0.1` user agents and to
`curl`'s default, and `200` to a VLC user agent - so the radio's own client
signature is not what makes the control work there.

## Evidence from the reporter's captures

`pure4.pcap` and `pure5.pcap` (393 and 488 packets) hold 18 and 20 HTTP
exchanges. Reassembled here:

- Requests come from `FSL IR2.11` (HTTP/1.0) and `FSL IR/0.1` (HTTP/1.1),
  alternating, with `Connection: close` and no `Icy-MetaData`.
- Every response was `HTTP/1.0 200 OK` with the dev1 header block.
- The radio **read the headers and roughly 15-21 KB of audio** (about one
  second at 128 kbit/s) before terminating: 33 RST and 5 FIN, median 15.7 ms
  (HTTP/1.0) and 16.9 ms (HTTP/1.1) after the first response packet.
- The audio it received decodes cleanly as **MP3 48 kHz stereo 128 kbit/s**.

That last point is not a header problem. The working control is **44.1 kHz**
MP3. A decoder that only handles 44.1 kHz would accept the headers, consume
about a second of audio, fail to lock, and reset the connection - which is the
observed shape. Sample rate is therefore a live hypothesis and is *not*
addressed by this build: changing it is out of scope for the header experiment,
and `sample_rate` in the config is the existing way to test it.

## Isolating the HTTP layer from the audio

`scripts/relay-probe.py` answers one question: is the remaining failure in our
HTTP response or in the audio we produce? It serves a known-working station's
bytes unchanged, behind exactly the header block the converter sends.

```bash
python3 scripts/relay-probe.py --port 8124
# relay-probe on http://0.0.0.0:8124/stream.mp3 -> http://ice2.somafm.com/groovesalad-128-mp3
```

It accepts any path, so the same response is available at two URLs. Point the
radio at both, then at the converter:

| URL | What it isolates |
|---|---|
| `http://<pi>:8124/stream.mp3` | our headers + known-good 44.1 kHz audio, path with an extension |
| `http://<pi>:8124/stream` | identical response, path without an extension |
| the converter URL | our headers + our transcode |

- If `stream.mp3` plays and `stream` does not, the firmware cares about the
  request path's extension - a URL-shape workaround, not a wire-protocol one.
- If both relay URLs play and the converter does not, the HTTP layer is fine
  and the problem is the audio the converter produces.
- If neither plays, the HTTP layer still differs from the working reference and
  the relay's log shows which firmware client connected.

The relay is a diagnostic, not a feature: it proxies somebody else's stream and
must not be installed as part of the service.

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
removed. A bounded, sanitized `ua=` field carries the client's User-Agent,
because the two firmware signatures above are what distinguish the radio's two
HTTP clients; the negotiated metadata flag is logged as a boolean rather than
as a header dump. Rejections are rate-limited per peer and reason (one line per minute,
with a suppressed count on the next one), so a reconnecting radio cannot flood
the journal. Audio buffers are never logged.

`access_log = true` still logs the full request path, including the encoded
upstream URL and its query string, because that is what Uvicorn's access log is.
Leave it off when sharing a journal publicly.

The `closed after ...: client-disconnect` reason is the *default*: the response
generator was cancelled without reaching an explicit end. It does not prove
which side sent the first FIN or RST, and it is not evidence of that by itself -
the packet captures above were needed to establish the radio's behaviour.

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
