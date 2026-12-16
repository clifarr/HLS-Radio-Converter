# Listener wire compatibility

This document describes the bytes a radio receives on port 8123, not the source
upload side of Icecast. The listener-facing response follows what a conventional
Icecast 2.4.4 mount sends: an `HTTP/1.0 200 OK` status line, `Connection: close`,
no `Transfer-Encoding`, no `Content-Length`, and raw audio until the connection
closes.

It exists because of the Pure Elan Connect+ report
([issue #3](https://github.com/clifarr/HLS-Radio-Converter/issues/3)). The
investigation that found the actual cause - a radio that refuses any URL
containing `.m3u8` - is recorded in
[docs/issue-3-investigation.md](issue-3-investigation.md); the fix is the
compressed playback URL in [docs/compressed-urls.md](compressed-urls.md).

## What a conventional Icecast 2.4.4 mount sends

Captured against a stock Icecast 2.4.4 (Homebrew, macOS) serving a local MP3
source. The request was an ordinary `GET /stream HTTP/1.1` with `Host` and
`Connection: close`:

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

## Station header settings

Two independent settings select the shape of the `icy-*` header block. Both are
read per response, so a change applies to the next listener without a restart;
the startup log and every listener's `headers ready` line name the active
profile.

| Profile | `icy_extended_headers` | `icy_legacy_format` | What it sends |
|---|---|---|---|
| A | `false` | `false` | no station fields, ordinary `name: value` spacing |
| B | `true` | `false` | station metadata alone |
| C | `false` | `true` | serialization alone |
| D (**default**) | `true` | `true` | both together |

`icy_extended_headers` adds `icy-url`, `icy-genre` and `icy-pub`; it never
suppresses the fields that were already sent. `icy_legacy_format` writes only
the `icy-*` fields with no space after the colon (`icy-name:Radio 4`), which is
how a stock Icecast serialises them; every other field keeps the standard
`name: value` spacing. Turning it off uses h11's ordinary writer.

They can be set in `config.toml`:

```toml
icy_extended_headers = true
icy_legacy_format = true
icy_url = "http://example.com/radio"   # optional; see below
icy_genre = "Various"                  # optional
```

The defaults are the values shown. The settings were introduced while bisecting
the issue #3 report; they remain available because firmware varies in how
strictly it parses these headers.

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

For a successful live response on any of the three playback URL shapes
(compressed, legacy path, query string):

Default (profile D), captured from a raw socket:

```text
HTTP/1.0 200 OK
date: Fri, 11 Dec 2026 20:36:22 GMT
Server: HLS-Radio-Converter/2.5.0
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
| `icy-url` is the project URL by default, not a station website | There is no safe public station URL; upstream URLs may contain credentials or signed query strings. `icy_url` overrides it with any safe absolute `http(s)://` URL. |
| `icy-pub` is always `0`, `icy-genre` defaults to `Various` | We do not publish a listener mount and we do not know the station's genre; inventing either would be false. |
| No `icy-metadata` request echo | The response advertises `icy-metaint` only when metadata was negotiated, which is the part a client acts on. |
| `icy-br` may be absent | Better than claiming a configured transcode rate for a forwarded stream. |
| Metadata interval `16128`, not `16000` | A whole number of audio frames and Shoutcast 16-byte blocks, so a block never splits a frame. The header and body agree. |
| `HEAD` / unsupported methods → `405` | Icecast 2.4.4 returns `400`. `405` is the correct status for a resource with no HEAD representation; neither starts a pipeline. |
| Error bodies are FastAPI JSON/plain text, not Icecast HTML | The status codes are what clients act on; matching the HTML would add no compatibility. |
| No `Accept-Encoding: identity`, `Allow` | Those are 2.5.0 additions, not present in the 2.4.4 reference. |
| Header order | Semantically irrelevant; the block is built for readable conventional casing. |

## Reference captures (2026-12-11)

The reference was re-captured while developing this profile, because a
historical capture is not evidence about today's server.

**Stock Icecast 2.4.4** (local, MP3 source) serialises the forwarded ICY fields
with no space after the colon - confirmed both on the wire and in
`src/format.c` (`"icy-br:%u\r\n"`, `"icy-name:%s\r\n"`, `"icy-pub:%s\r\n"`).

**SomaFM `groovesalad-128-mp3`** (a publicly confirmed working control),
fetched 2026-12-11 20:33 UTC. Note that this is Icecast-KH, and it uses a
*space*:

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

Two things follow. The no-space form is stock Icecast's, not universal, which
is why `icy_legacy_format` exists as a setting. `icy-notice1`/`icy-notice2` are
SomaFM's own Winamp/Shoutcast banners; they are not copied here.

SomaFM answers `403` to both `FSL IR2.11` and `FSL IR/0.1` user agents and to
`curl`'s default, and `200` to a VLC user agent - so the radio's own client
signature is not what makes the control work there.

**Re-measured 2026-12-12 19:14 UTC**, because the control is a live third-party
service and the capture above is not evidence about today's edge:

```text
HTTP/1.1 200 OK
Server: Icecast 2.4.0-kh22-Soma1.13
Pragma: no-cache
Expires: Thu, 19 Nov 1981 08:52:00 GMT
Cache-Control: no-store, no-cache, private
Access-Control-Allow-Origin: *
Access-Control-Allow-Headers: *
Access-Control-Allow-Methods: GET, POST, PUT, DELETE, OPTIONS
date: Sat, 12 Dec 2026 19:14:43 GMT
Content-Type: audio/mpeg
icy-br: 128
icy-genre: Ambient Chill
icy-name: Groove Salad: a nicely chilled plate of ambient beats and grooves. [SomaFM]
icy-notice1: <BR>This stream requires <a href="http://www.winamp.com/">Winamp</a><BR>
icy-notice2: SHOUTcast Distributed Network Audio Server/Linux v1.9.5<BR>
icy-pub: 0
icy-url: http://somafm.com
Connection: close
```

The control had moved from `Soma1.9` to `Soma1.13`, from `HTTP/1.0` to
`HTTP/1.1`, and from `Connection: Close` to `Connection: close` - which is one
reason the status-line version was never assumed to be the cause: the radio
plays a mount that answers `HTTP/1.1`.

## Diagnostics

Every stream attempt logs a small, bounded set of lines:

```text
stream attempt rejected: client=… method=GET http=1.1 route=query status=400 reason=invalid-url metadata=no
listener … subscribed: client=… target=https://host/path method=GET http=1.1 route=query metadata=no wire=icecast
listener … headers ready in 0.21s (wire=icecast, content-type=audio/mpeg, icy-metaint=16128)
listener … first audio in 0.43s
listener … closed after 12.4s (312 KiB): client-disconnect
```

`target` is reduced to scheme/host/path: query strings and userinfo are
removed. A bounded, sanitized `ua=` field carries the client's User-Agent,
because the two firmware signatures observed in the field (`FSL IR2.11`,
`FSL IR/0.1`) are what distinguish a radio's two HTTP clients; the negotiated
metadata flag is logged as a boolean rather than as a header dump. Rejections
are rate-limited per peer and reason (one line per minute, with a suppressed
count on the next one), so a reconnecting radio cannot flood the journal.
Audio buffers are never logged. The route name in `subscribed` (`compressed`,
`compat` or `query`) says which URL shape the radio asked for.

`access_log = true` still logs the full request path, because that is what
Uvicorn's access log is. A compressed URL is not a secret - it is compression,
not encryption - but the access log will still show the token; leave it off
when sharing a journal publicly.

The `closed after ...: client-disconnect` reason is the *default*: the response
generator was cancelled without reaching an explicit end. It does not prove
which side sent the first FIN or RST; only a packet capture can show that.

`radioconv check --end-to-end` validates the pipeline, not the HTTP wire
profile: it generates HLS and reads the output directly, without a listener
socket. The wire profile is covered by `tests/test_icecast_wire.py`, which runs
the real server and reads raw TCP.
