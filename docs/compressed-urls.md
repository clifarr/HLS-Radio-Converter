# Compressed radio URLs (`/s/1/<token>`)

The **default** playback URL. The source URL is compressed with a fixed
dictionary and encoded as unpadded URL-safe Base64, so the request target cannot
contain `.m3u8`, a dot, or a percent-escape.

```text
http://192.168.1.50:8123/s/1/X0VYyFC_lsGRqlhq
```

Why: some radios treat a URL containing `.m3u8` as a playlist even when the
response is continuous MP3. In [issue #3](https://github.com/clifarr/HLS-Radio-Converter/issues/3)
the investigation found the request target was the only variable separating
working from failing cases - the same converter audio played from
`/bbc-converter.mp3` and failed from every target containing the literal
`.m3u8`. Percent-encoding does not help: `.`, letters and digits are unreserved,
so the substring survives. Base64url's alphabet (`A-Z a-z 0-9 - _`) has no
period, so the **token** cannot contain `.m3u8`. The record of the
investigation is [docs/issue-3-investigation.md](issue-3-investigation.md).

That is a statement about the token, not about the whole URL: a hostname or an
outer `name=` control chosen by the user could still contain a dot, though
neither can contain `.m3u8` unless the operator puts it there. The classifier
has been observed to react to the *source* being visible; the exact internal
mechanism is not proved. The compressed route was confirmed by the reporter to
play on the Pure Elan Connect+, an older JVC and a Tranciva set (2026-12-15).

This is **compression, not encryption**. Anyone can decode a token, so it does
not protect credentials, tokens or signed query strings. A URL containing a
secret is exactly as sensitive in this form.

## The three formats

| Format | Shape | Default |
|---|---|---|
| Compressed | `/s/1/<token>` | **yes** |
| Legacy (v1) | `/<percent-encoded-source-url>` | no, unchanged |
| Query (v2) | `/stream?url=<percent-encoded-source-url>` | no, unchanged |

All three decode to the same source and join the same live session, so a radio
already configured with an older URL keeps working and shares one pipeline with
a radio on the new one. Outer overrides (`br`, `codec`, `name`) behave
identically on all three; in the compressed form every *upstream* parameter is
inside the token, and outer unknown parameters are never appended to the source.

`1` is the permanent wire-format version, not the application version. A
malformed token, an unknown version, or a token that does not decode to an
`http(s)` URL is a `400` before any source validation or network I/O, and the
token never appears in an error message.

## Wire contract (v1, frozen)

Input is the exact source URL as UTF-8 bytes. Dictionary entries are ASCII byte
strings, ordered and immutable; byte codes `0..253` are entry indexes.

| Bytes | Meaning |
|---|---|
| `0..253` | dictionary entry with that index |
| `0xFE` | the next byte is a verbatim literal |
| `0xFF n` | `n+1` (1-256) verbatim literal bytes follow |

The encoder is deterministic: longest match at each position, ties to the lower
index, and a verbatim escape or bounded run when nothing matches. Every
printable ASCII character has a single-byte codeword, so an unusual character
never needs an escape. Decoding concatenates bytes and decodes UTF-8 **once**,
strictly, with no normalisation.

Base64url, no padding, canonical form enforced: one compressed byte sequence
has exactly one Base64 spelling, so a token that sets unused trailing bits is
rejected. The encoder is deterministic, so the same URL always produces the
same token - but the grammar does allow other valid codeword sequences for the
same URL, and those decode too. A token using the standard Base64 alphabet, or
one that would decode past the limits, is rejected.

Limits, checked before the work they bound: 4,096 decompressed bytes, 8,192
compressed bytes, 10,923 token characters, and the expanded byte count checked
*before every append* so a crafted token cannot force an allocation. Prohibited
control characters (CR, LF, NUL and the rest) are rejected, so arbitrary binary
can never become a URL.

### The dictionary

254 entries: the 95 printable ASCII bytes `0x20`-`0x7E` in ascending order, then
48 seeded radio-URL substrings (`https://`, `/playlist.m3u8`, `akamaized.net`,
`live.xmcdn.com`, `satellitepull.cnr.cn`, ...), then 111 adjacent-token merges.
SHA-256 of `b"\x00".join(DICTIONARY)`:

```text
0a6568ca225c9610dbf23e2157c58afd0c217321946ba75e4379cb81a24c814a
```

The digest and three golden vectors are asserted by `tests/test_urlcodec.py`, so
an accidental edit fails the build rather than silently invalidating every URL
already in a radio. **The codebook can never be reordered or edited.** An
incompatible change gets a new route version (`/s/2/...`) and v1 stays decodable
forever.

Golden vectors:

| Source | Token |
|---|---|
| `https://example.com/live/index.m3u8` | `X0VYyFC_lsGRqlhq` |
| `http://lsn.lv/bbcradio.m3u8?station=bbc_radio_newcastle&bitrate=320000` | `YExTTg5MVvvJdWofj0G1lR1CyT91P9tXr4-_BkKco1RFHeSUlA` |
| `https://stream.radiofrance.fr/test/playlist.m3u8?x=%2F&x=%25` | `1HVG8L0ORlIPVEWPYR9YHQUSJgZYHQUSFQ` |

## Length

The dictionary was seeded from radio-URL patterns (`.m3u8` 2,007 times,
`/playlist.m3u8` 857, `/live/` 857 in a 2,007-URL public radio corpus) and the
merges weighted toward substrings that appear across several providers. It is a
candidate codebook, not an optimum, and it was frozen before release because
compatibility matters more than a few bytes.

`tests/test_urlcodec.py` measures full emitted URL length, including the route
and version, against the two older formats on a **locally generated** corpus - no
third-party station list is bundled or downloaded. That is a synthetic check of
the encoder, not an independent real-world benchmark: the dictionary was seeded
from public radio listings, so a held-out corpus would be the honest measure and
has not been run. Typical radio URLs shrink by roughly half against the
percent-encoded form; the token is also shorter than plain Base64 of the source
because most of it matches a dictionary entry. A rare incompressible URL can
grow: opaque syntax is the point, not always winning.

## Using it

- **Web UI:** the converter page has a segmented control (three pills built on
  real radio inputs, so arrow keys, focus and screen readers work), defaulting
  to compressed. It is revealed by script; without JavaScript the default URL
  and the "All formats" list are still there. The copy button falls back to
  selecting the text.
- **CLI:** `radioconv url '<m3u8-url>' --host <ip>` prints the compressed URL.
  `--format legacy`, `--format query` or `--format all` print the others.
- **API:** `GET /s/1/<token>`; overrides go in the outer query string.

## Limitations

- The firmware's exact classifier is not proved, and not every similar radio
  necessarily behaves the same way. On the Pure Elan Connect+ the compressed
  URLs play where the original URL containing `.m3u8` did not.
- The compressed format has a hard **4,096-byte** source limit (UTF-8 bytes).
  Above it the format is unavailable rather than silently truncated: the web UI
  says so and offers the older formats, and `radioconv url` exits non-zero with
  a message. Those older formats have no such bound, though a radio or proxy may
  have its own URL-length limit.
- A token is as long as it is, and the server bound is not a transport
  guarantee.
- Compression is not authentication: there is no checksum, so a corrupted token
  is caught only by the UTF-8, URL and control-character checks.
