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

## A/B wire profiles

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
| `icy-url` is the project URL by default, not a station website | There is no safe public station URL; upstream URLs may contain credentials or signed query strings. `icy_url` overrides it with any safe absolute `http(s)://` URL. |
| `icy-pub` is always `0`, `icy-genre` defaults to `Various` | We do not publish a listener mount and we do not know the station's genre; inventing either would be false. |
| No `icy-metadata` request echo | The response advertises `icy-metaint` only when metadata was negotiated, which is the part a client acts on. |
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

**Re-measured 2026-12-12 19:14 UTC** by `scripts/relay-probe.py`, because the
control is a live third-party service and the capture above is not evidence
about today's edge:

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

The control has moved from `Soma1.9` to `Soma1.13`, from `HTTP/1.0` to
`HTTP/1.1`, and from `Connection: Close` to `Connection: close`. The working
radio plays a mount whose status line is `HTTP/1.1`, so the status-line version
is demonstrably not what the firmware requires in general - which is why S4
exists as a separate case rather than an assumption. The probe records the
version it actually got for each session instead of hard-coding one; the
`upstream` block in its JSONL is the authoritative record for a given run.

## Evidence from the reporter's captures

`pure4.pcap` and `pure5.pcap` (393 and 488 packets) hold 18 and 20 HTTP
exchanges. Reassembled here:

- Requests come from `FSL IR2.11` (HTTP/1.0) and `FSL IR/0.1` (HTTP/1.1),
  alternating, with `Connection: close` and no `Icy-MetaData`.
- Every response was `HTTP/1.0 200 OK` with the dev1 header block.
- The converter **transmitted the headers and roughly 15-21 KB of audio**
  (about one second at 128 kbit/s) before the connection ended: 33 RST and 5
  FIN, median 15.7 ms (HTTP/1.0) and 16.9 ms (HTTP/1.1) after the first
  response packet. Only a capture can show how much of that was ACKed, and the
  captures record transmission, not application-level consumption; a radio can
  stop reading well before the server stops writing.
- That audio decodes cleanly as **MP3 48 kHz stereo 128 kbit/s**.

That last point is not a header problem. The working control is **44.1 kHz**
MP3, so a decoder that only handled 44.1 kHz would accept the headers, consume
about a second of audio, fail to lock and reset the connection - which is the
observed shape.

**Tested and ruled out (2026-12-12).** The reporter set `sample_rate = 44100`
(the 48 kHz source transcoded to 44.1 kHz at 128 kbit/s, verified locally) and
the radio still rejected the stream with the same pcap shape, under all four
ICY header profiles. Sample rate alone is therefore not the explanation; the
probe's S5/S7 cases exist to separate "our audio" from "our headers" without
guessing again.

## Isolating the HTTP layer from the audio

Everything above was inferred from captures. `scripts/relay-probe.py` turns the
guesswork into a controlled comparison: it serves several variants of the same
stream at fixed paths, differing in exactly one property, so a radio that plays
some and rejects others names the cause itself.

```bash
# on the Pi, from a checkout of this branch - no install, no dependencies
python3 scripts/relay-probe.py --port 8124
```

It warms one upstream connection (the reporter's working SomaFM control) and
one converter connection, validates that both really carry MP3 frames, and only
then prints the URLs to type into the radio. The primary cases come first; the
optional ones are only worth testing once a primary case plays, or when the
primary result is ambiguous:

```text
  Primary cases - test these first, in this order:
    S1  http://192.168.1.82:8124/soma.mp3
    S2  http://192.168.1.82:8124/converter.mp3
    S3  http://192.168.1.82:8124/soma
    S4  http://192.168.1.82:8124/converter11.mp3
    S5  http://192.168.1.82:8124/bbc.mp3
    S6  http://192.168.1.82:8124/bbc-converter.mp3

  Optional follow-ups:
    S7  http://192.168.1.82:8124/tone.mp3
    S8  http://192.168.1.82:8124/soma-delay.mp3
    S9  http://192.168.1.82:8124/soma-body-delay.mp3
```

| Case | Path | Audio | Headers | Delivery | Question it answers |
|---|---|---|---|---|---|
| S1 | `/soma.mp3` | SomaFM, unchanged | upstream's own | headers + 16 KiB burst in one write, then paced | does a local relay of the known-good station play at all? |
| S2 | `/converter.mp3` | SomaFM, unchanged | ours (profile D) | same | do our headers alone break a working stream? |
| S3 | `/soma` | SomaFM, unchanged | upstream's own | same | does the `.mp3` suffix in the URL matter? |
| S4 | `/converter11.mp3` | SomaFM, unchanged | ours, `HTTP/1.1` status line | same | does the status-line version matter? |
| S5 | `/bbc.mp3` | converter's, unchanged | upstream-style | same | does converter *audio* play behind known-good headers? |
| S6 | `/bbc-converter.mp3` | converter's, unchanged | ours (profile D) | same | converter audio behind our headers |
| S7 | `/tone.mp3` | locally generated MP3 | upstream-style | same, finite | does an independent clean MP3 play? |
| S8 | `/soma-delay.mp3` | SomaFM, unchanged | upstream's own | the whole response 250 ms later | does time-to-first-response matter? |
| S9 | `/soma-body-delay.mp3` | SomaFM, unchanged | upstream's own | headers now, audio 250 ms later | does the header-to-first-audio gap matter? |

S8 and S9 are different questions and neither proves that a longer converter
pre-roll is the fix: if S8 fails while S1 works, reducing response latency may
be what matters.

S1/S3/S5/S7/S8/S9 are **upstream-style**, not byte-for-byte identical to
SomaFM. `http.client` discards the original colon whitespace, and the probe
rewrites hop-by-hop and framing fields, `Date` and `Connection`, and drops
anything credential-bearing. The exact block sent is recorded in the bundle,
and the probe's own `Server`/version fallback (the frozen dev3 marker when
`pyproject.toml` is absent, as in a bare single-file download) is recorded as
`version_source` rather than presented as the live upstream's identity.

Every controlled case is **paced**: the initial burst is deliberately immediate,
and everything after it is delivered at the source's measured CBR rate in small
slices - 200 ms of audio, 3,200 bytes at 128 kbit/s - so a large prebuffer
cannot arrive as an uncontrolled second burst. The pacing clock starts when the
burst completes and counts only post-burst audio; charging the burst to it would
delay the first slice by a full second and drain the radio's buffer, which would
manufacture the failure this probe is meant to observe. If delivery falls more
than a second behind (a starved source or a long blocking write) the schedule is
rebased rather than allowed to catch up at LAN speed. The bundle records the
policy, the rate, where the rate came from, the slice size, the actual burst
size, rebases, cursor overruns and discontinuities, so a differing source can be
spotted rather than assumed away.

Byte counts in the bundle are **accepted by the local socket**, once each,
whether the write completed, failed part-way, or ended at EOF or shutdown. They
are not TCP acknowledgements and not evidence that the radio decoded or played
anything; a delayed failed write does not date a remote reset, and only a packet
capture can establish packet timing and direction.

S5 and S6 use `--converter-url`, which defaults to the URL from the issue. A
case needs **both** usable audio and, for an upstream-style profile, a captured
header reference. If either is missing the case is not advertised - it is still
served, so a stale URL answers `503` with the reason rather than `404`, and the
startup list, `/status` and the summary all say why. A header reference
captured earlier can outlive its own source, but the log then marks it frozen.
The session records all of this as *infrastructure*, never as a radio failure: a
relay that offers `200` with no audio behind it, or invites a test it cannot
serve, would produce exactly the bug this project is trying to find.

### Reading the result

These cases are controlled approximations, not every property of the public
stream or the converter. Different paths, live audio samples, header fields,
TCP stacks and delivery policies remain confounds, and a result is strongest
where both cases share the same validated source, framing and delivery. Nothing
below proves a firmware defect, and no server-side observation proves that the
radio decoded or played anything - only the filled-in `results.txt` says that.

| Observation | Supported interpretation |
|---|---|
| Direct SomaFM works, S1 works | At least one local relay with a simple URL and upstream-style headers works. Local HTTP on the probe's IP and port is possible. |
| Direct SomaFM works, S1 fails | Could be local IP/port, URL or directory handling, header differences, source delivery, or a probe fault. Examine whether the request arrived, whether the source was valid, the exact response and the TCP evidence before assigning blame. |
| S1 works, S2 fails | Converter-style headers are implicated, but the different path and live-stream variation remain possible confounds. Compare S2 with S4. |
| S2 fails, S4 works (or the reverse) | The response status-line version is implicated *within the converter-style profile*. Verify the exact headers and delivery, and consider the path difference. S1 vs S4 does **not** isolate the HTTP version. |
| S1 works, S3 fails | Suffix- or path-dependent handling is plausible. Confirm both exact requests arrived and that the result repeats. |
| S1 works, S5 fails | Converter audio or its startup characteristics are implicated even behind upstream-style headers. Confirm the actual formats, source readiness and pacing. This is not proof of a decoder bug. |
| S5 works, S6 fails | Converter-style headers are implicated with converter audio. Compare S1 and S2. |
| S1, S2, S5, S6 work; the original converter URL fails | Look at the original URL and query, the HTTP stack, port, startup and buffering, and settings. Do not declare that audio or every possible header difference has been ruled out. |
| S1 works, S7 fails | Inspect tone generation, format, finite-source handling and delivery before blaming the radio or the converter. |
| S1 works, S8 fails | Sensitivity to time-to-first-HTTP-response is plausible. |
| S1 works, S9 fails | Sensitivity to the header-to-first-audio delay is plausible. |
| No case plays, but valid GETs arrive | Not a reachability failure. Inspect the response and disconnect evidence; a genuine local Icecast becomes a useful next control. |
| No GETs arrive | Investigate the Airable configuration, the LAN address, routing, firewall or port before making any stream claims. Distinguish HEAD/status traffic from GET. |
| Any case returns 503, has invalid audio, or loses its source | Infrastructure failure: mark it skipped or invalid, never as failed radio playback. |

Every attempt is written to a JSONL file next to a console log: request line
and headers (redacted), peer address, the exact response header block, time to
first byte, the validated audio format, bytes sent and the close reason. Ctrl+C
writes a summary, a reporter questionnaire and a `.tar.gz` of the whole session,
which is the only artefact needed to diagnose a case remotely.

The probe is a diagnostic, not a feature. It proxies somebody else's stream, it
is unauthenticated, it has no rate limiting worth relying on, and it must not be
installed as part of the service or exposed to the internet.

### Optional: a genuine Icecast control

The probe's S1-S4 cases reuse a real station's response, which is close to a
stock Icecast but is not one. If a result is ambiguous and the reporter is
comfortable running a second service, a real Icecast mount on an unused port is
the strongest control. This is optional; the primary matrix needs no Icecast.

```bash
# any spare machine or the Pi; nothing is installed system-wide
icecast -c /path/to/icecast.xml -b    # <listen-socket><port>8000</port>
ffmpeg -re -i fixture.mp3 -c copy -f mp3 \
    -content_type audio/mpeg icecast://source:hackme@127.0.0.1:8000/control.mp3
```

Point VLC or FFplay at `http://<host>:8000/control.mp3` first: if that does not
play, the control is not valid and the radio result means nothing. Do not edit
`/etc/icecast*`, do not expose the source or admin credentials, and stop the
service afterwards - the probe never starts, stops or reconfigures anything on
its own.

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

## Running the probe with a reporter

One session, one script invocation, one archive. No reinstall, no service
restart, no configuration edit, and no Icecast install:

```bash
cd ~/HLS-Radio-Converter-icecast-test
git switch fix/icecast-compatibility && git pull --ff-only
python3 scripts/relay-probe.py --port 8124
```

1. Let the converter run normally; S5/S6 attach to it as an extra listener and
   change nothing. Confirm direct SomaFM still plays on the radio, and start the
   optional packet capture if you want TCP evidence.
2. Test the advertised primary cases in order (S1, S2, S3, S4, S5, S6). About
   15 seconds each is enough for an immediate failure; let a working stream
   establish sound. Mark each one in `results.txt` as you go - the file is
   written before the URLs are printed, so it can be edited in place.
3. Only then try the optional cases (S7, S8, S9), and only if a primary case
   plays or the primary result is ambiguous.
4. Stop the capture first, then press Ctrl+C. The archive written at shutdown
   contains the edited `results.txt`, so send that one file.

A case that is not advertised must not be tested: the probe answers `503` with
the reason, and that is an infrastructure failure, not a radio result. If no
case can be served at all, the archive is still written with the source errors
- that is the thing to send.

The questionnaire asks for `plays (audible)`, `fails`, `skipped` or
`invalid/infrastructure`, a duration only when sound was actually heard, the
direct-SomaFM and original-converter outcomes, and the radio model if it is
easy to find. Nothing in the bundle can establish that a radio decoded or
played audio; only those answers can.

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
