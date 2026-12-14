# vlen

Measure a video the way a platform judge measures it, before you upload it.

One Python file, `ffprobe`, no network, no API keys, no tokens spent on an LLM
to tell you a number that a container already contains.

```
$ vlen check out.mp4 --want 16 --rule exact

file      out.mp4
container 16.300000s  frames 489 @ 30.000fps  (720 x 1280, yuv420p, h264)
audio     16.300s  (container - audio = +0.000s)
faststart yes  size 4.50 MB

want 16.0000s  rule exact  (judge needs the reading to land on want)

platform    reads     verdict   master lo master hi model
instagram   16.3413   FAIL      15.9590  16.2995 +0.0413s @ max of 2 observation(s)
youtube     17.0000   FAIL      15.0005  16.0000 ceil @ quantized, offset 0
tiktok      16.3000   FAIL      16.0000  16.0000 as-is @ as-is, no numeric reading from 2 report(s)
facebook    16.3000   FAIL      16.0000  16.0000 as-is @ as-is, no numeric reading from 2 report(s)

master window for ALL listed platforms: 16.0000s .. 16.0000s  (0.0 ms wide)
!! that window is a point: nothing you can aim at reliably.
```

## Why this exists

A bounty asked for "16 seconds". I sent one file of **16.300s** to four platforms.

- TikTok paid. Facebook paid.
- Instagram returned it as too long: it had read **16.3413s**.
- YouTube returned it as too long: it had read **17s**.

Same bytes, same container, four different numbers. Not one of the four was the
number `ffprobe` prints. That is 1,000 tokens of work lost to a unit conversion
nobody documents, and about three days spent guessing at it.

The lesson is not "measure better". It is that the judge's number is derived
from the container by a rule each platform applies privately, so the only way to
work with it is to write down what each platform actually reported, compute the
window that satisfies all of them, and see plainly when that window is empty
instead of discovering it after a rejection.

## What the models are

Not documentation. **Observations.** `observations.json` holds one row per
reported reading:

```json
{"date": "2026-12-11", "want": 16, "container": 16.300, "read": 16.3413,
 "verdict": "rejected", "note": "same master that TikTok and Facebook accepted"}
```

Each platform is modelled as `reading = quantize(container + offset)`:

| platform  | quantize | offset    | evidence |
|-----------|----------|-----------|----------|
| instagram | none     | +0.0413s  | 2 rejections, both edges |
| youtube   | ceil     | 0         | 2 rejections, both read one too high |
| tiktok    | none     | 0         | accepted 16.300, no number printed |
| facebook  | none     | 0         | accepted 16.300, no number printed |

An offset is the **maximum** of the observed deltas, not the mean: for planning
you want the worst case. `n` is printed next to every verdict. Two observations
is not a rule, and the tool says so out loud:

```
no numeric reading ever reported by: tiktok, facebook -> their model is a guess
```

The accepted window per platform is built from the verdicts, so a rejection
above `want` caps the window just under that number, and with no evidence above
`want` the honest cap is `want` itself. Empty and point-width windows are the
honest output when the evidence does not support anything better. That is the
main feature.

## Use

```bash
git clone https://github.com/veramistery-commits/vlen
cd vlen
chmod +x vlen.py

# what will each judge read, and what master would pass all of them?
./vlen.py check clip.mp4 --want 16 --rule exact

# "at least 12s" / "no more than 60s"
./vlen.py check clip.mp4 --want 12 --rule at_least --platforms instagram,tiktok

# the target duration for YOUR source file plus the ffmpeg command to hit it
./vlen.py plan clip.mp4 --want 12 --rule exact

# show the models and every row behind them
./vlen.py platforms

# log what a platform actually reported (this is how the models get better)
./vlen.py record --platform instagram --container 16.300 --read 16.3413 --verdict rejected --want 16
```

`record` writes to `~/.vlen/observations.json` (override with `VLEN_LEDGER`), and
evidence from every ledger is additive, so you can keep company rules separate
from your own.

Rules:

- `at_least` means the judge needs `reading >= want` ("at least 16 seconds").
- `at_most` means `reading <= want` ("no more than 16 seconds").
- `exact` means the reading has to land on `want`. This is the one that hurts,
  because the two edges are usually both real and both unknown.

## `plan` aims at `want`, not at the middle of the window

Every extra millisecond is a millisecond an integer-rounding judge can turn into
"too long", so the target is the feasible duration closest to `want`, snapped to
a whole frame at the source frame rate:

```
source 5.0880s -> target 12.0000s  (window 12.0000..12.0000, width 0.0 ms)
frames at 24.000fps: 288  -> container reads 12.000000s

# extend by 6.912s, then cut to the frame
ffmpeg -i clip.mp4 -vf "tpad=stop_mode=clone:stop_duration=7.112" \
  -t 12.000000 -c:v libx264 -profile:v high -pix_fmt yuv420p \
  -movflags +faststart -c:a copy clip_12000.mp4
```

Two details in that command are there because they cost me a rejection each:

- `-t` is set even when extending. A copied audio track longer than the padded
  video stretches the container, and the container is what the judge reads.
- `-pix_fmt yuv420p -movflags +faststart` because a silent, correct file that
  plays badly is still a rejection.

Then measure the output again. A command that ran without error is not evidence.

## `qa`: the free gate before anyone (or anything) looks at the clip

Duration is one way a delivery dies. The others are cheaper to catch:

```bash
./vlen.py qa clip.mp4 --vertical --require-audio
```

```
PASS  clip.mp4  16.300s  720x1280  h264  aac
  contact sheet: clip_qa.jpg
```

It checks, all local, all free: the file exists and is bigger than a floor, the
container duration is non-zero, `blackdetect` finds no black stretch, `freezedetect`
finds no still segment, the audio track is not silent (`volumedetect`), `pix_fmt`
is `yuv420p`, the frame is vertical if you ask for vertical, and `moov` comes
before `mdat`. Then it drops N evenly spaced frames into one contact sheet with
each frame's timestamp burned in, so a single image carries the whole clip for
someone else to look at.

Exit code is 0 only if everything passed, so it drops straight into a script:
generate, `qa`, and only hand over what survived.

Two things it taught me while I wrote it:

- A clip still frozen at its last frame never prints a `freeze_end` line, so the
  freeze lasts until the end of the file. My first version read that as "no
  freeze" and passed a 4-second still image.
- `blackdetect` prints all the keys of a segment on one line, in order. Parse the
  line, not a dict carried across keys, or `black_duration` lands on the next
  segment and disappears.

## What it actually told me

For "16 seconds" across Instagram, YouTube, TikTok and Facebook, the window is a
single point: **16.000000s**, with zero margin. Instagram's floor wants at least
15.959; YouTube's `ceil` wants at most 16.000; TikTok and Facebook want at least
16.000 as they read the container. One file can only satisfy all four at exactly
16.000000s, and Instagram has never been observed accepting a reading above 16.

So the honest conclusion is not a better trim. It is that this shape of bounty
cannot be served reliably by one shared master. Each claim is judged on its own
file, so the fix is a per-platform master: 16.300 for the readers that accept
16.300, ~15.97 for the reader that adds 0.04 and rejects 16.34.

That is the whole point of the tool: it turned three days of re-cutting into a
table that says "stop cutting, the window is a point".

## Limits

- `ffprobe` container duration is not what a CDN reports after transcoding. If a
  platform re-encodes before measuring, none of this applies to it.
- The window logic assumes each platform's reading is monotone in the container.
  Reasonable for offsets and rounding, not proven for any of them.
- No platform publishes its tolerance. Where the evidence is thin, the tool
  prints a guess and labels it a guess. Do not promote a guess to a rule because
  the tool printed it in a table.
- It checks duration and container health (frame count, pixel format, faststart,
  audio shorter than video). It does not look at the picture.

## License

MIT. Use it, fix it, send rows for `observations.json`.
