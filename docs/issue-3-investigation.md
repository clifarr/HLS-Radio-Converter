# Issue #3: why a Pure Elan Connect+ refused every stream

This is the record of the investigation that led to the compressed playback URLs
in 2.5.0. It is kept because the cause was not where anyone looked first, and
because the diagnostic tools that found it were removed from the tree once the
fix was confirmed - their history lives on the branches named below.

## The symptom

A Pure Elan Connect+ (Frontier Silicon Venice X, FS2340) refused to play any
stream from this converter. An older JVC and a Roberts Stream 92i played the
same streams, and the Pure played a public SomaFM stream directly. The Pure
connected, read the response and closed the connection within milliseconds; a
packet capture showed a reset after the headers and roughly 15-21 KB of audio,
which decodes cleanly as MP3.

The obvious suspects were audio, headers and timing. None of them was the cause.

## What was ruled out, and how

| Suspect | Test | Result |
|---|---|---|
| Codec / bitrate | MP3 at 128 and 192 kbit/s, AAC | Pure refused all of them |
| Sample rate | `sample_rate = 44100` (48 kHz source re-encoded to 44.1 kHz, the working control's rate) | Still refused, same capture shape |
| ICY header fields | Four header profiles: with and without `icy-url`/`icy-genre`/`icy-pub`, with and without the no-space `icy-name:` form | All four refused |
| HTTP framing | HTTP/1.1 chunked vs Icecast-style `HTTP/1.0` close-delimited | Still refused |
| HTTP status-line version | `HTTP/1.0` vs `HTTP/1.1` response | No difference |
| Startup burst and pacing | 0 to 65,536 audio bytes, split writes, 10-250 ms delays, 200 ms vs 250 ms slices | No difference |
| HTTP stack | Raw socket relay vs the converter's Uvicorn/h11 adapter | Both worked *when the URL was simple* |
| Firmware internals | Venice X FS2340 image analysis | Payload encrypted; the exact customisation image was not published, so static analysis was not possible without circumventing the encryption - which was not done |

The full header analysis is in [docs/icecast-wire.md](docs/icecast-wire.md).

## The probes that found it

Two throwaway diagnostic scripts were written for the reporter to run on the
same Pi, alongside the converter and without touching its configuration.

**Round one** (`scripts/relay-probe.py`, removed) served a set of variants from
one warmed SomaFM connection and one warmed converter connection: the known-good
station behind our headers, our audio behind the station's headers, with and
without a `.mp3` suffix, an `HTTP/1.1` status line, a generated tone, and two
deliberate delays. **Every case played on the Pure** - including the converter's
own audio - while the real converter URL still failed. That ruled out codec,
sample rate, headers and delivery timing in one session, and left the request
target or the real server stack.

**Round two** (`scripts/relay-probe-round2.py`, removed) varied one property at
a time from a single validated BBC stream: the exact request target (path,
query, percent-encoding, wire length, the original failing URL, the original
v1 path shape, an HLS-looking suffix), the initial burst size and write
grouping, and the real Uvicorn/h11 adapter. The reporter's result was clean:

- **Failed:** U7 (the exact original URL), U8 (the same URL minimally escaped),
  U10 (the original percent-encoded path form), U11 (`/bbc-converter.m3u8` - the
  working audio behind a `.m3u8` suffix) and H2 (the original URL through
  Uvicorn).
- **Played:** every other case - the same audio with a simple path (R0), short
  plain and percent-encoded queries (U1-U6), path-escape variants (U9), every
  burst size and timing variant (B*, W*), and the same Uvicorn adapter with a
  simple path (H1, H3, H4).

Every failing target contained the literal string `.m3u8`; no working one did.
The radio appears to classify any request target containing `.m3u8` as an HLS
playlist and refuse it, even when the response is continuous MP3. That is a
behaviour of this firmware, not of every Frontier Silicon device, and the exact
internal classifier was not proved - only its observable effect.

Percent-encoding cannot hide the string: `.`, letters and digits are unreserved,
so `.m3u8` survives encoding, and even encoding the dot as `%2E` is fragile if
anything normalises the URL.

## The fix

Make the source URL opaque to the radio. Playback URLs are now **compressed**
by default: the source is compressed with a fixed 254-entry radio dictionary
and encoded as unpadded URL-safe Base64, whose alphabet has no period, so the
token cannot contain `.m3u8`. `GET /s/1/<token>` decodes it server-side and runs
the same pipeline as before. Both older URL shapes are unchanged and all three
join the same session. The format, its frozen dictionary and its limits are
documented in [docs/compressed-urls.md](docs/compressed-urls.md).

The reporter confirmed the compressed URLs play on the Pure Elan Connect+ and
the older JVC, and on a third set (a Tranciva) dug out for the test
(2026-12-15). An MPEG-DASH (`.mpd`) source does not play on any of them - the
converter supports HLS only, and DASH is a separate feature request.

## A regression found on the way

After the first test build the reporter ran a "microwave test": Wi-Fi
interference forced a re-anchor, and afterwards the radio buffered, played and
stopped in a loop that only a power cycle cleared. Three causes were measured
on the live service and fixed in `session.py`/`pipeline.py` (see the 2.5.0
changelog): the reserve collapsed to `preroll_seconds` after a wall-clock
window, the listener watchdog's threshold was shorter than the station's segment
cadence, and the watchdog fired while audio was still queued. The fix is part
of 2.5.0.

## Where the diagnostic code went

The probe scripts, their tests and their guides were removed from the release
tree after the fix was confirmed - they were diagnostic scaffolding, not
features. They are preserved in git history:

- `fix/icecast-compatibility` (PR #4) - the wire-profile work and the probes,
  ending at `c8d274f`. `scripts/relay-probe.py` is at `e0595e3`..`1b8e650`,
  `scripts/relay-probe-round2.py` at `4ea2a63`..`c8d274f`,
  `scripts/capture-icecast-reference.py` at `0a16331`..`c8d274f`.
- `fix/compressed-radio-urls` (PR #5) - the compressed-URL feature built on
  top, ending at `15f8c3a`.

What they measured is recorded here and in [docs/icecast-wire.md](docs/icecast-wire.md);
the wire profile they helped validate is covered by `tests/test_icecast_wire.py`,
which runs the real server and reads raw TCP.
