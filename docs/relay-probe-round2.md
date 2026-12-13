# Round-two diagnostic probe

`scripts/relay-probe-round2.py` is a standalone diagnostic for
[issue #3](https://github.com/clifarr/HLS-Radio-Converter/issues/3). It exists
because round one produced a decisive but incomplete result: **every** raw-socket
case played on the Pure - converter audio, converter headers, HTTP/1.0, a simple
path - while the real converter URL still failed. Codec, sample rate and ICY
spelling are therefore not the explanation. Three things round one could not
isolate remain:

1. the exact request target (path, query, percent-encoding, length);
2. the startup delivery pattern (how much audio, in which writes, how soon);
3. the real ASGI/Uvicorn stack.

Round two varies exactly those, one property at a time, in one session.

> **Status:** diagnostic only. It is not part of the service, it changes no
> configuration, and it does not claim a fix. Issue #3 stays open until the
> reporter demonstrates one.

## Running it

From the existing checkout on the Pi (no reinstall, no restart, no settings
edit):

```bash
cd ~/HLS-Radio-Converter-icecast-test
git switch fix/icecast-compatibility && git pull --ff-only
/opt/radioconv/venv/bin/python scripts/relay-probe-round2.py --port 8124
```

The venv is preferred because it makes the `H` group available; plain
`python3` still runs every raw case and records the `H` cases as unavailable.
The converter must stay running on its normal port (8123): the probe opens one
extra listener on it and changes nothing else.

Options: `--converter-url`, `--upstream`, `--host`, `--port`, `--radio-ip`,
`--results-dir`, `--capture`, `--asgi-port`, `--production-trace`,
`--measure-production`, `--repack`.

`--radio-ip` restricts **stream** requests to that address; `/status`,
`/results` and `/urls.txt` stay reachable so the operator can use the page.
Packet capture is optional, needs `--capture` and a valid `--radio-ip`, and is
skipped with a recorded reason when tcpdump or permissions are unavailable.

## One session, one ZIP

The probe prints a short **primary** list and the optional follow-ups, and every
advertised endpoint is ready at once so the order is flexible. The reporter
records what was actually heard at `http://<pi>:8124/results` (or in
`results.txt`), then presses Ctrl+C. The session directory receives one ordinary
`.zip` - never a tarball - containing:

```text
manifest.json  README.txt  cases.json  urls.txt  sources.json
attempts.jsonl  summary.json  summary.txt  results.json  results.txt
console.log  production-trace.json  capture-info.json  radio*.pcap
```

The page never plays audio, so it cannot contaminate the measurements. An
unfilled case stays `unknown`, never `failed`. `--repack <session-dir>` rebuilds
the ZIP after an interrupted exit without re-testing. The ZIP is written
atomically and verified with `ZipFile.testzip()`.

## Cases

Every case uses the same validated BBC audio from the converter's own stream,
the same frozen profile-D header block, HTTP/1.0, a close-delimited body and
TCP_NODELAY - except the one property named. `R1` is the independent SomaFM
control.

### R - baseline

| ID | Target | Intent |
|---|---|---|
| R0 | `/bbc-converter.mp3` | Round one's working S6: 16 KiB combined write, 200 ms pacing. The anchor. |
| R1 | `/soma-control.mp3` | Independent known-good control: SomaFM audio and upstream-style headers. |

### U - request target

| ID | Target | Intent |
|---|---|---|
| U1 | `/stream` | Original path only, no query. |
| U2 | `/stream?station=bbc` | Short plain query. |
| U3 | `/stream?station=b%62c` | Unreserved escape, same decoded value as U2. |
| U4 | `/stream?station=bbc%2Fone` | Encoded reserved slash. |
| U4a | `/stream?station=bbc/one` | U4's decoded-equivalent control. |
| U5 | `/stream?name=aaa…` | Plain ASCII padded to the exact original wire length. |
| U6 | `/stream?name=%61%61…` | Escape-dense at the same wire length. |
| U7 | the exact original failing target | Only host and port differ. The most important URL test. |
| U8 | the original with a minimally encoded inner URL | Reduce escapes, keep the decoded upstream. |
| U9 / U9a | `/b%2Fc.mp3` / `/b/c.mp3` | Escaped reserved slash in the path. |
| U9b | `/b%62c.mp3` | Unreserved escape in the path (optional). |
| U10 | `/http%3A%2F%2F…?codec=…` | The converter's original v1 compatibility shape, generated from its own URL. |
| U11 | `/bbc-converter.m3u8` | MP3 body behind an HLS-looking suffix; no playlist is served. |

### B - initial audio burst

All counts are **audio only**, never HTTP headers.

| ID | Initial delivery | Intent |
|---|---|---|
| B0 | none | No ahead-of-realtime credit; first 200 ms slice at its deadline. |
| B1 | 512 B | About one MP3 frame. |
| B2 | 2,048 B | ~128 ms. |
| B3 | 4,000 B | The converter's maximum nominal slice at 128 kbit/s. |
| B4 | 8,192 B | One nominal queue piece. |
| B5 | 24,000 B | The converter's nominal 1.5 s burst, one write. |
| B6 | 32,768 B | More initial credit. |
| B7 | 65,536 B | Large threshold control (optional). |
| B8 | 16,384 B, split ~4,000 B | Same total as R0, headers first, no deliberate sleep. |
| B9 | measured trace grouping | Production initial writes, then 200 ms pacing. |
| B10 | measured trace grouping | Production initial writes, then 250 ms steady state. |
| B11 | 16,384 B, 250 ms slices | R0's burst with production cadence (optional). |

### W - write ordering and timing

| ID | Variant | Intent |
|---|---|---|
| W1 | headers, then 16 KiB, no delay | Split header/body only. |
| W2 / W3 / W4 | 10 / 25 / 100 ms gap | Around and beyond the old reset median. |
| W5 | 250 ms gap | Round one's S9 with BBC audio. |
| W6 | whole response +250 ms | Round one's S8 with BBC audio (optional). |
| W8 | W1 with TCP_NODELAY off | Nagle may change packet grouping, not bytes. |
| W9 | 4,000 B then the rest in 10 ms steps | Cumulative delivery inside the detection window. |
| W10 | measured header-to-audio timing, then R0 | Cold-start replay. |

### H - HTTP stack

| ID | Backend | Intent |
|---|---|---|
| H1 | real dev3 `IcecastH11Protocol`, simple path | h11 vs raw, closest comparable write shape. |
| H2 | same, exact original target | Only the target changes relative to H1. |
| H3 | same, production-style small body messages | First body message size vs ASGI stack. |
| H4 | stock Uvicorn h11 (optional) | Records actual framing; a multi-variable control. |

The ASGI app is a synthetic diagnostic app on its own port, using the dev3
adapter and the same ring buffer. It is started and stopped by the script; when
`radioconv`/uvicorn cannot be imported the group is marked unavailable with the
reason, never faked.

**Not implemented:** H6/H7 (an isolated instance of the real converter handler
with a short alias) would need a second pipeline, FFmpeg child and broadcaster
connection on the reporter's Pi. The risk of disturbing a working service
outweighs the value for this round, so it is documented here as a maintainer-side
test rather than shipped.

## The production trace

`--measure-production` connects to the local converter and records when each
application write arrives: time to headers, each write's size and offset, and
the first 512/2,048/4,000/8,192/16,384/24,000 audio bytes. The built-in default
was measured on 2026-12-13 against dev3 (macOS arm64, local fixture, MP3
128 kbit/s 44.1 kHz stereo):

```text
headers at 135 ms (410 bytes)
audio: 4000, 4000, 359, 4000, 4000, 359, 4000, 4000, 359 at ~4-5 ms intervals
24,000 audio bytes by 183 ms; steady-state cap 250 ms per write
```

It is **emulated**, not measured on the reporter's Pi, and every bundle records
that. B9/B10/W10 replay it so a raw server can approximate production delivery;
if the real trace differs, the discrepancy is visible rather than hidden.

## Reading the result

| Observation | Supported interpretation |
|---|---|
| R0 works, U7 fails | URL handling is implicated. Check whether the request arrived and whether it was altered; U3-U6/U8-U10 narrow length, escaping and reserved characters. |
| R0 and U7 work, B3/B8/B9 fail while B5/R0 work | Startup delivery is implicated. Compare the first write and the header/body split with W1; do not assume a bigger burst is better. |
| All B sizes work but split/timing fails | Grouping, delay or initial availability, not total burst. |
| Raw cases work but H1 fails | Compare with W1 and the exact wire blocks; suspect the ASGI stack only after headers, framing and timing are accounted for. The extra port is an acknowledged confound. |
| H1/H2 work but the real converter fails | Production delivery or the real handler, not the wire profile. |
| No `NSPlayer` in failing cases but present when audio is audible | Supports the detection-then-playback hypothesis; it is not proof of firmware architecture. |
| No GETs arrive | Airable configuration, address, routing or firewall - not a stream claim. |
| Any 503 or unavailable case | Infrastructure, never a radio result. |

Different paths, live audio, timestamps and the separate ASGI port remain
confounds. Byte counts are accepted by the local socket, not TCP
acknowledgements, and not evidence of playback. A packet capture is the only
authority on packet timing and reset direction.

## Limitations

- The `H` group needs the converter's virtualenv; plain `python3` records it as
  unavailable.
- The ASGI app is synthetic: it is not the production handler, only the same
  adapter and a comparable body pattern.
- The production trace comes from the maintainer's machine.
- H6/H7 are not implemented (see above).
- No case proves firmware behaviour; only the reporter's listening results do.
