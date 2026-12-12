# AV1 encoder rate-quality: HandBrake's SVT-AV1 against ffmpeg's (issue #821)

## Status

**Status: spike complete.** This file records what was measured, with every number traceable to a run. It lands no production code: the output is the data plus a follow-up issue, filed as [#832](https://github.com/bennischober/ShrinkRay/issues/832). Issue #821 asked for the measurement; the encoder, preset, tune, target VMAF and every configuration default are unchanged.

## Why

Issue #820's two grainy 1080p h264 films were skipped at the default required VMAF of 96. On the product's own CRF search (one four-second window per 240 s of runtime: 33 windows for the 2015 film and 34 for the 2011 film, see Corpus), the probes reached **95.87** and **95.82** at the CRF floor of 14 and the verdict was `target unreachable` (#820's measurement, re-checked below).

Issue #821's one-window observation was that HandBrake's SVT-AV1 (4.1.0, tune VQ) scored about 2 VMAF below ffmpeg's `libsvtav1` (4.2.0-dev, tune PSNR) at a comparable size on one 8-second window of one grainy film. Two things moved at once - the SVT-AV1 version and HandBrake's own encoder settings - and one window of one film is not a measurement. #443 had measured a much smaller gap between the same two encoders on a different film, so the effect could be content-dependent (grain).

This sweep measures rate-quality curves on five real films, for three configurations, scored with the product's VMAF recipe over eight windows the product's own extractor cuts - not the product's per-film window count (see "The sampling divergence"). It is a measurement, not a change: it cannot by itself say which encoder the product should use.

## Tolerance / acceptance

The product's decision is the measurement: a file is skipped when the CRF search, over the product's own sampled windows, finds no CRF in `(14, 70)` that reaches the required VMAF and still shrinks the file by the configured minimum (15 % by default). This spike's acceptance is a candidate test, not a verdict:

- **A candidate for flipping a skip** is a configuration whose 8-window sweep reaches VMAF >= 96 at a CRF >= 14, the product's floor (`DEFAULT_CRF_RANGE = (14, 70)`, `engine/search.py:61`). The crossing CRF and its VMAF are read from the canonical results file.
- **A crossing only at CRF 10** (below the floor) is not a candidate without a floor change. **No crossing at all** is not a candidate either: the arm's ceiling is below the target.
- **The verdict itself comes only from the product's own `plan` at target 96.** A candidate flips a skip only if that plan picks a CRF >= 14 and the predicted saving clears the 15 % minimum. The #820 re-check below is that test for the two films.
- **A different measurement is not a verdict.** The sweep's 8-window means and the product's per-film window means (one window per 240 s of runtime) are different measurements; the sweep mean is never substituted for the product's decision number. The measured divergence is in "The sampling divergence".
- **Measurement sanity:** every film/configuration has all eight ladder points, video bytes strictly fall as CRF rises, and VMAF never rises by more than 0.3 between ladder steps. The monotonicity check printed `PASS: 5 sources x 3 configs x 8 CRFs; bytes strictly fall and VMAF never rises by > 0.3`.

## What you need

| Tool | Version AS RUN | Why |
|---|---|---|
| ffmpeg / ffprobe | `N-127957-g935f29eaae-20261023` | ffmpeg's own `libsvtav1` arm and the VMAF measurement; built with `libvmaf` and `libsvtav1` |
| HandBrakeCLI | `1.11.2` | the product's encode path |
| SVT-AV1 in HandBrake, `hb-vq` | `4.1.0`, tune VQ | the encoder and tune the product ships |
| SVT-AV1 in HandBrake, `hb-psnr` | `4.1.0`, tune PSNR | the same version with HandBrake's `tune=1` |
| SVT-AV1 in ffmpeg, `ffmpeg` | `4.2.0-151-g5ed9ffbcb`, tune PSNR | the newer encoder ffmpeg carries |
| Runtime image | `ghcr.io/bennischober/shrinkray@sha256:f4ec036996a96fe3384aa40f2c32a4b4eabc4229650234b7cc2f9a019b1f408b`, labelled `org.opencontainers.image.version=v0.6.1` | the container the sweep and the #820 re-check ran in; pulled as `:latest` before v0.7.0 moved that tag, so `:latest` no longer names it (see Procedure) |

The versions are pinned from the encoder's own startup banner, captured per configuration on every film - the `SVT [version]` and `SVT [config]` lines, not `--version` alone. The banner check also confirms the two HandBrake arms really differ: `hb-vq` reports tune VQ and `hb-psnr` reports tune PSNR on all five films; the script stops the run when both report the same tune.

## Corpus

The local media pool was first filtered through the product's own eligibility gates - SDR transfer, at least the 1080p class, a whitelisted source codec, not AV1 - and then picked for character. Ten candidates were ffprobed; eight were eligible; two were excluded as HDR (`smpte2084`). The five below have complete 3-configuration x 8-CRF curves. No filename appears in this document (AGENTS.md); the films are named by role.

| Role | Source | Crop (top,bottom,left,right) | Duration | ffprobe duration (s) | Product windows (rule) |
|---|---|---|---|---:|---:|
| the grainy 2015 WEBDL 1080p film | 1920x1080 h264 8-bit | `138,138,0,0` | 2 h 11 min | 7893.792 | 33 |
| the grainy 2011 WEBDL 1080p film | 1920x1080 h264 8-bit | `140,140,0,0` | 2 h 13 min | 7976.301 | 34 |
| the 4K 10-bit epic film | 3840x2160 HEVC Main 10 | `260,264,0,0` | 3 h 10 min | 11373.376 | 48 |
| the clean-digital 1080p film (the replacement) | 1920x1080 h264 8-bit | none | 2 h 02 min | 7291.968 | 31 |
| the low-bitrate 1080p 10-bit HEVC film | 1920x1080 HEVC Main 10 | `140,140,0,0` | 2 h 30 min | 8973.012 | 38 |

The ffprobe duration is the container (`format`) duration the product reads (`probe_duration_seconds`, `tools/ffprobe.py`), from the corpus ffprobe run; the Duration column rounds it to the nearest minute. The product-windows column is the count the product's `plan` derives from that duration when no `sample_count` is set: `max(1, ceil(duration / sample_every))` (`sample_count_for`, `engine/search.py`) with `DEFAULT_SAMPLE_EVERY = 240.0` (`config.py`), the same at the commits the #820 measurement and its re-check ran. The counts are derived, not observed: the `plan` logs do not print the window count. #820's body states 33 windows for both of its films; the rule gives 33 for the 2015 film (7893.792 / 240 = 32.9) and 34 for the 2011 film (7976.301 / 240 = 33.2). Only the two #820 films were run on the product's path; the other three counts say what that path would use.

The clean-digital film is the replacement for a fourth pool candidate, the 4K 8-bit 60 fps comedy: it was eligible but failed the frame-count alignment gate on its first CRF-10 window (reference 252 frames vs encoded 251), the run reported the source skipped and exited 1, and the replacement was measured. The product's nearest-timestamp pairing would have scored that pair; the sweep's stricter alignment gate is what excluded it, not the product's measurement. The swap is recorded, not silently dropped; it leaves the five-film corpus with one 4K film (10-bit) and no 4K 8-bit or 60 fps film.

The pool was picked for resolution, bit depth, frame rate and bitrate. Issue #821 asked for films of different character - grain, clean digital, animation, dark - and the corpus covers grain (the two #820 films) and clean digital, but has no animated film (the content #584's decision covers) and no film picked as dark content; the selection screened for neither. Both gaps are under Not established.

## Method

- **Windows:** eight four-second windows spread 10-90 % of each film's runtime, extracted once with the product's `engine.samples.extract_samples` and reused as both encoders' input and the VMAF reference, so the frames line up by construction.
- **Ladder:** CRF 10, 14, 18, 22, 26, 30, 34, 40 (step 4), three configurations, 120 measured points.
- **`hb-vq`:** `build_encode_command` exactly as the product's probe runs it - SVT-AV1 preset 5, HandBrake's default tune (VQ), the product's `--crop`, audio/subtitle copy and MKV mux.
- **`hb-psnr`:** the same command with ONE combined `--encopts` value - `tune=1` merged with the `pin=N` thread cap the builder may already emit, never a second `--encopts` flag.
- **`ffmpeg`:** `libsvtav1 -preset 5 -crf <crf>` with the same detected crop in `-vf crop=...` and the source's own pixel format (`yuv420p` for 8-bit, `yuv420p10le` for 10-bit).
- **Crop:** the product's own detector, `crop_bars_or_fallback(detect_crop_summary_cached(movie, None, cancel, bit_depth=d), lambda: detect_crop_rect(movie, workdir, cancel=cancel, bit_depth=d))`; no second cropdetect implementation. The timeline pass and the sampled fallback both take the run's cancel event.
- **VMAF:** each encoded window is measured against its reference window with `measure_vmaf(..., crop=crop, recipe=vmaf_recipe(...))`; the score is libvmaf's pooled mean, and a row is the mean of the eight window means (the product's mean-of-means statistic). The model follows the post-crop dimensions and the source depth: `vmaf_v0.6.1.json` for the 1080p films, `vmaf_4k_v0.6.1.json` for the 4K epic film.
- **Bytes:** the sum of the video stream's packet sizes (`ffprobe -select_streams v:0 -show_entries packet=size`), for the encoded output and for the source windows; the source sum is the same quantity the gate's ratio is built from, measured over the sweep's own windows.
- **BD-rate:** each configuration's eight ladder points are taken as log10(encoded video bytes) against VMAF (VMAF on the x-axis, so the result is a byte difference at equal quality) and fitted with a natural cubic spline through every point (second derivative zero at both ends; `_natural_cubic_spline` in the script). The difference of the two fitted curves is integrated over the overlap of the two VMAF ranges - from the higher of the two minima to the lower of the two maxima - exactly, by Simpson's rule between consecutive points of either curve (each such interval lies inside one cubic piece of both splines); the mean difference over the overlap's width is reported as (10^mean - 1) x 100 % (`bd_rate`). This is a piecewise variant of Bjontegaard's metric, not his original form: the original fits one cubic polynomial per curve, and a common piecewise variant uses a monotone (PCHIP) interpolant. Recomputed from this document's four-decimal tables (a check made for this document, not a script feature), PCHIP agrees with every BD-rate below within 0.11 points, and a single cubic polynomial agrees in sign on all 15 pairs but moves four of them by more than one point: the 2015 film's `hb-psnr vs hb-vq` -1.03 % -> -2.37 % and `ffmpeg vs hb-vq` -28.52 % -> -29.89 %, and the low-bitrate film's `hb-psnr vs hb-vq` -5.56 % -> -14.83 % and `ffmpeg vs hb-vq` -40.12 % -> -45.54 %. Where a reading below rests on one of those magnitudes, it says so.
- **Alignment:** a frame-count mismatch between an encoded window and its reference refuses the score and skips the source. This is the one scoring divergence from the product: the product's libvmaf filter pairs frames by timestamp with `shortest=true:ts_sync_mode=nearest` (`src/shrinkray/tools/vmaf.py`), so it would score such a pair; the sweep's gate (the `scripts/vmaf_parity.py` gate) is stricter. No measured window in the five-film corpus hit it; the one candidate that did was replaced (see Corpus).
- **Bounds:** each encode has a 1800 s timeout; a failed encode or measurement is reported, the source is skipped, and the run exits non-zero. The outer container run is bounded by `timeout 21600`.

## Procedure

Run from the checkout root, in the runtime image, with the checkout's `src/` and `scripts/` mounted read-only and the media mounted read-only. The source path is written as `<film inside /media>` and the label as `<role label>` because no media filename may appear in docs (AGENTS.md); every mount and flag is the one the sweep ran. The image is named by its digest: the sweep pulled it as `ghcr.io/bennischober/shrinkray:latest` while v0.6.1 was the latest release, and the release workflow moves `:latest` to every new release (v0.7.0 pins a different ffmpeg), so the tag no longer names the image that ran.

```sh
SRC="<checkout>/src"
SCRIPTS="<checkout>/scripts"
MEDIA="<media folder>"
EV="<scratch folder>"   # writable; one subdirectory per film
IMAGE="ghcr.io/bennischober/shrinkray@sha256:f4ec036996a96fe3384aa40f2c32a4b4eabc4229650234b7cc2f9a019b1f408b"

# Pilot first: one film, 2 windows, 2 CRFs, all 3 configurations.
timeout 21600 docker run --rm --entrypoint /app/.venv/bin/python \
  -v "$SRC:/app/src:ro" -v "$SCRIPTS:/app/scripts:ro" \
  -v "$MEDIA:/media:ro" -v "$EV/scratch-pilot:/app/test_media/scratch" \
  "$IMAGE" /app/scripts/av1_rate_quality.py \
  --source "<film inside /media>" --windows 2 \
  --crf 20,30 --config hb-vq,hb-psnr,ffmpeg \
  --label "pilot grainy 2015 WEBDL 1080p" ; echo EXIT:$?

# Full sweep, one film per scratch directory.
timeout 21600 docker run --rm --entrypoint /app/.venv/bin/python \
  -v "$SRC:/app/src:ro" -v "$SCRIPTS:/app/scripts:ro" \
  -v "$MEDIA:/media:ro" -v "$EV/scratch/<film>:/app/test_media/scratch" \
  "$IMAGE" /app/scripts/av1_rate_quality.py \
  --source "<film inside /media>" --windows 8 \
  --crf 10,14,18,22,26,30,34,40 --config hb-vq,hb-psnr,ffmpeg \
  --label "<role label>" ; echo EXIT:$?
```

At most two containers ran at once; each 4K film was paired with a 1080p film. Each per-film run writes its own `av1_rate_quality.md` into its scratch subdirectory; merge the five measured films' files - named one by one, so a replaced candidate's file is never swept in - under one header that lists them, into the canonical `test_media/scratch/av1_rate_quality.md`, then check it before reading the curves:

```sh
FILMS=("<film 1 dir>" "<film 2 dir>" "<film 3 dir>" "<film 4 dir>" "<film 5 dir>")
{
  printf '# AV1 rate-quality sweep — five real films\n\nPer-film results files:\n'
  for film in "${FILMS[@]}"; do printf -- '- `%s`\n' "$EV/scratch/$film/av1_rate_quality.md"; done
  printf '\n'
  for film in "${FILMS[@]}"; do cat "$EV/scratch/$film/av1_rate_quality.md"; done
} > test_media/scratch/av1_rate_quality.md

python3 - test_media/scratch/av1_rate_quality.md <<'PY'
import re, sys
from collections import defaultdict
rows = defaultdict(dict)
for line in open(sys.argv[1]):
    m = re.match(r"^\|\s*([^|]+?)\s*\|\s*(hb-vq|hb-psnr|ffmpeg)\s*\|\s*(\d+)\s*\|\s*([0-9.]+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|", line)
    if m:
        rows[(m[1].strip(), m[2])][int(m[3])] = (float(m[4]), int(m[5]), int(m[6]))
assert len(rows) == 15, rows.keys()
for (source, config), points in rows.items():
    crfs = sorted(points)
    assert crfs == [10, 14, 18, 22, 26, 30, 34, 40], (source, config, crfs)
    assert all(points[b][1] < points[a][1] for a, b in zip(crfs, crfs[1:])), (source, config)
    assert all(points[b][0] <= points[a][0] + 0.3 for a, b in zip(crfs, crfs[1:])), (source, config)
    assert len({points[c][2] for c in crfs}) == 1, (source, config)
print("PASS: 5 sources x 3 configs x 8 CRFs; bytes strictly fall and VMAF never rises by > 0.3")
PY
```

The script appends every row as it is measured, so a long run keeps what finished and an interruption loses nothing already measured. The results file and the per-film files live under ignored or local folders and are not tracked; this document's tables are the repository's record of them.

## Results

The tables below are the **8-window sweep means**, not the product's decision numbers. The canonical results file records four decimal places; a parenthesised two-decimal value is that number rounded, and every other number is the canonical value. The file has 120 rows (5 films x 3 configurations x 8 CRFs), 15 banner rows and 15 BD-rate rows. The `Sampled source video bytes` line under each film is the sum of the eight source windows' video packet bytes - the saving column's denominator - not the whole film's size. The `Encoded video bytes` table under each film is the numerator the BD-rate and saving values are computed from. The BD-rate values integrate the unrounded window means, so a recomputation from the four-decimal tables can differ by 0.01. The BD-rate table's `Overlap VMAF` column is the common quality range each percentage integrates over; the 2011 `ffmpeg vs hb-vq` -62.32 % covers VMAF 90.7538-95.2684, entirely below the target 96. The overlap column post-dates the sweep: the canonical results file records the sweep run's three-column BD-rate rows, and the `Overlap VMAF` endpoints are those rows' own VMAF values.

### the grainy 2015 WEBDL 1080p film

`crop 138,138,0,0; model vmaf_v0.6.1.json`

| CRF | hb-vq | hb-psnr | ffmpeg |
|---:|---:|---:|---:|
| 10 | 97.3954 | 97.0744 | 97.8758 |
| 14 | 96.6621 | 96.1341 | 96.9403 |
| 18 | 95.5631 | 95.0355 | 95.7905 |
| 22 | 94.7054 | 94.3126 | 95.0884 |
| 26 | 93.7358 | 93.5078 | 94.3235 |
| 30 | 92.7753 | 92.6419 | 93.5055 |
| 34 | 91.6917 | 91.4755 | 92.3601 |
| 40 | 89.5582 | 89.1952 | 90.0601 |

Sampled source video bytes (the saving column's denominator): 120,044,364.

Encoded video bytes (the BD-rate and saving column's numerator):

| CRF | hb-vq | hb-psnr | ffmpeg |
|---:|---:|---:|---:|
| 10 | 77747583 | 64415514 | 67600974 |
| 14 | 43481429 | 33367401 | 34830842 |
| 18 | 21639420 | 16341056 | 16706066 |
| 22 | 12774433 | 10113475 | 10309806 |
| 26 | 7709873 | 6516724 | 6608050 |
| 30 | 5335854 | 4702239 | 4764998 |
| 34 | 3914880 | 3541985 | 3581300 |
| 40 | 2633026 | 2434200 | 2459330 |

### the 4K 10-bit epic film

`crop 260,264,0,0; model vmaf_4k_v0.6.1.json`

| CRF | hb-vq | hb-psnr | ffmpeg |
|---:|---:|---:|---:|
| 10 | 99.3097 | 99.2332 | 99.2200 |
| 14 | 98.8161 | 98.7235 | 98.7115 |
| 18 | 98.1848 | 98.0810 | 98.0528 |
| 22 | 97.6782 | 97.5693 | 97.5504 |
| 26 | 96.9326 | 96.8214 | 96.8319 |
| 30 | 96.0940 | 95.9827 | 96.0008 |
| 34 | 94.9612 | 94.8182 | 94.8359 |
| 40 | 93.1233 | 92.9425 | 92.9444 |

Sampled source video bytes (the saving column's denominator): 111,362,316.

Encoded video bytes (the BD-rate and saving column's numerator):

| CRF | hb-vq | hb-psnr | ffmpeg |
|---:|---:|---:|---:|
| 10 | 62143642 | 57978499 | 59814037 |
| 14 | 34744483 | 33043092 | 33614248 |
| 18 | 22650785 | 21760028 | 22054217 |
| 22 | 17314994 | 16728429 | 16932888 |
| 26 | 12995730 | 12583304 | 12732014 |
| 30 | 10049193 | 9730102 | 9829690 |
| 34 | 7544577 | 7305956 | 7353982 |
| 40 | 5151990 | 4988511 | 5004987 |

### the grainy 2011 WEBDL 1080p film

`crop 140,140,0,0; model vmaf_v0.6.1.json`

| CRF | hb-vq | hb-psnr | ffmpeg |
|---:|---:|---:|---:|
| 10 | 95.2684 | 94.8983 | 97.4734 |
| 14 | 94.5616 | 94.1967 | 96.6883 |
| 18 | 93.7912 | 93.5251 | 95.9318 |
| 22 | 93.2857 | 93.0740 | 95.4563 |
| 26 | 92.5922 | 92.4277 | 94.7866 |
| 30 | 91.8208 | 91.6369 | 93.9818 |
| 34 | 90.8401 | 90.5287 | 92.8206 |
| 40 | 88.9655 | 88.5456 | 90.7538 |

Sampled source video bytes (the saving column's denominator): 132,043,758.

Encoded video bytes (the BD-rate and saving column's numerator):

| CRF | hb-vq | hb-psnr | ffmpeg |
|---:|---:|---:|---:|
| 10 | 48573054 | 36607501 | 37347207 |
| 14 | 23645729 | 17052033 | 17263627 |
| 18 | 12213565 | 9515032 | 9519300 |
| 22 | 8166361 | 6715702 | 6755278 |
| 26 | 5627562 | 4898109 | 4969483 |
| 30 | 4215131 | 3810678 | 3858574 |
| 34 | 3202246 | 2960938 | 2996600 |
| 40 | 2231893 | 2103950 | 2125804 |

### the clean-digital 1080p film (the replacement)

`crop none; model vmaf_v0.6.1.json`

| CRF | hb-vq | hb-psnr | ffmpeg |
|---:|---:|---:|---:|
| 10 | 97.7564 | 97.5028 | 97.0248 |
| 14 | 96.8844 | 96.5351 | 96.0432 |
| 18 | 95.7945 | 95.4663 | 94.9620 |
| 22 | 95.0327 | 94.7930 | 94.3382 |
| 26 | 94.1998 | 93.9965 | 93.6126 |
| 30 | 93.3388 | 93.1604 | 92.7860 |
| 34 | 92.3790 | 92.1208 | 91.7822 |
| 40 | 90.5433 | 90.1755 | 89.8153 |

Sampled source video bytes (the saving column's denominator): 86,866,303.

Encoded video bytes (the BD-rate and saving column's numerator):

| CRF | hb-vq | hb-psnr | ffmpeg |
|---:|---:|---:|---:|
| 10 | 82788855 | 65988459 | 68623849 |
| 14 | 41105324 | 29084258 | 29429122 |
| 18 | 18296415 | 12443104 | 12314977 |
| 22 | 10783063 | 7694965 | 7715052 |
| 26 | 6838318 | 5305378 | 5327651 |
| 30 | 4891509 | 3988609 | 4006864 |
| 34 | 3551760 | 3015159 | 3020645 |
| 40 | 2411425 | 2119962 | 2121693 |

### the low-bitrate 1080p 10-bit HEVC film

`crop 140,140,0,0; model vmaf_v0.6.1.json`

| CRF | hb-vq | hb-psnr | ffmpeg |
|---:|---:|---:|---:|
| 10 | 97.3916 | 97.3766 | 98.6619 |
| 14 | 96.9864 | 96.9684 | 98.2549 |
| 18 | 96.5032 | 96.5002 | 97.7644 |
| 22 | 96.0861 | 96.1038 | 97.3696 |
| 26 | 95.5099 | 95.5438 | 96.8036 |
| 30 | 94.8078 | 94.8824 | 96.1475 |
| 34 | 93.8472 | 93.9291 | 95.1860 |
| 40 | 92.0424 | 92.1693 | 93.4249 |

Sampled source video bytes (the saving column's denominator): 26,699,191.

Encoded video bytes (the BD-rate and saving column's numerator):

| CRF | hb-vq | hb-psnr | ffmpeg |
|---:|---:|---:|---:|
| 10 | 52008388 | 49767139 | 50027968 |
| 14 | 33578345 | 31859300 | 31941791 |
| 18 | 23551463 | 22488002 | 22464268 |
| 22 | 18286446 | 17506006 | 17440002 |
| 26 | 14153605 | 13548334 | 13505997 |
| 30 | 11267937 | 10786001 | 10755516 |
| 34 | 8759635 | 8377473 | 8362242 |
| 40 | 6216013 | 5927398 | 5925699 |

### BD-rate, all 15 pairs

Negative means the first-named configuration needs fewer bytes at equal quality.

| Film | Pair | BD-rate | Overlap VMAF |
|---|---|---:|---|
| the grainy 2015 WEBDL 1080p film | hb-psnr vs hb-vq | -1.03% | 89.5582-97.0744 |
| the grainy 2015 WEBDL 1080p film | ffmpeg vs hb-vq | -28.52% | 90.0601-97.3954 |
| the grainy 2015 WEBDL 1080p film | ffmpeg vs hb-psnr | -27.42% | 90.0601-97.0744 |
| the 4K 10-bit epic film | hb-psnr vs hb-vq | +0.83% | 93.1233-99.2332 |
| the 4K 10-bit epic film | ffmpeg vs hb-vq | +2.03% | 93.1233-99.2200 |
| the 4K 10-bit epic film | ffmpeg vs hb-psnr | +1.17% | 92.9444-99.2200 |
| the grainy 2011 WEBDL 1080p film | hb-psnr vs hb-vq | -1.87% | 88.9655-94.8983 |
| the grainy 2011 WEBDL 1080p film | ffmpeg vs hb-vq | -62.32% | 90.7538-95.2684 |
| the grainy 2011 WEBDL 1080p film | ffmpeg vs hb-psnr | -57.69% | 90.7538-94.8983 |
| the clean-digital 1080p film (the replacement) | hb-psnr vs hb-vq | -10.93% | 90.5433-97.5028 |
| the clean-digital 1080p film (the replacement) | ffmpeg vs hb-vq | +10.57% | 90.5433-97.0248 |
| the clean-digital 1080p film (the replacement) | ffmpeg vs hb-psnr | +23.77% | 90.1755-97.0248 |
| the low-bitrate 1080p 10-bit HEVC film | hb-psnr vs hb-vq | -5.56% | 92.1693-97.3766 |
| the low-bitrate 1080p 10-bit HEVC film | ffmpeg vs hb-vq | -40.12% | 93.4249-97.3916 |
| the low-bitrate 1080p 10-bit HEVC film | ffmpeg vs hb-psnr | -36.61% | 93.4249-97.3766 |

**Headline findings from the 8-window sweep (not the product's decision path).**

- On the grainy 2011 film only ffmpeg's SVT-AV1 4.2 reaches VMAF 96 in the sweep: **96.6883 (96.69) at CRF 14**, with a **-62.32%** BD-rate against `hb-vq` over VMAF 90.7538-95.2684 (entirely below the target 96). Both HandBrake arms ceiling below 96: **95.2684** (`hb-vq`) and **94.8983** (`hb-psnr`), both at CRF 10. The version/pipeline gap dominates there.
- On the grainy 2015 film all three arms cross 96 at CRF 14 in the sweep: `hb-vq` **96.6621**, `hb-psnr` **96.1341**, ffmpeg **96.9403**. The product's own 33-window path reads **95.87** for `hb-vq` at CRF 14 and still skips; see "The sampling divergence".
- On the 4K 10-bit epic film all three cross 96 at CRF 26-30; HandBrake is slightly ahead (ffmpeg vs `hb-vq` **+2.03%** BD-rate).
- On the clean-digital 1080p film all three cross 96 at CRF 14; the tune effect is largest there under the spline (`hb-psnr` vs `hb-vq` **-10.93%**, ffmpeg vs `hb-vq` **+10.57%**) - a single cubic polynomial would rank the low-bitrate film's tune effect larger (see Method).
- On the low-bitrate 1080p 10-bit HEVC film all three cross 96 at CRF 22-30; ffmpeg is ahead (ffmpeg vs `hb-vq` **-40.12%**; -45.54 % with a single cubic polynomial, the same direction - see Method).
- The tune effect is small on both grainy films (`hb-psnr` vs `hb-vq` **-1.03%** and **-1.87%**) but content-dependent (**-10.93%** on the clean-digital film, **+0.83%** on the 4K epic film, **-5.56%** on the low-bitrate film). The small grainy-film magnitudes and the low-bitrate one depend on the interpolation: a single cubic polynomial gives -2.37 % and -2.52 % on the grainy films and -14.83 % on the low-bitrate film (see Method); the sign of every tune effect is the same under all three interpolations.

### The CRF crossing and the product's floor

The product's search bottom is CRF 14 (`DEFAULT_CRF_RANGE = (14, 70)`, `engine/search.py:61`). The highest ladder CRF with VMAF >= 96 is:

| Film | hb-vq | hb-psnr | ffmpeg | Read against the floor |
|---|---|---|---|---|
| the grainy 2015 WEBDL 1080p film | CRF 14 (96.6621) | CRF 14 (96.1341) | CRF 14 (96.9403) | no arm needs CRF < 14 |
| the 4K 10-bit epic film | CRF 30 (96.0940) | CRF 26 (96.8214) | CRF 30 (96.0008) | no arm needs CRF < 14 |
| the grainy 2011 WEBDL 1080p film | none (best 95.2684 at CRF 10) | none (best 94.8983 at CRF 10) | CRF 14 (96.6883) | ffmpeg crosses at the floor; HandBrake arms never reach 96 |
| the clean-digital 1080p film (the replacement) | CRF 14 (96.8844) | CRF 14 (96.5351) | CRF 14 (96.0432) | no arm needs CRF < 14 |
| the low-bitrate 1080p 10-bit HEVC film | CRF 22 (96.0861) | CRF 22 (96.1038) | CRF 30 (96.1475) | no arm needs CRF < 14 |

No film has a configuration whose only 96 crossing is below the floor in the 8-window sweep: every crossing is at CRF 14 or above, or absent. So the floor is not what blocks a 96 crossing in the sweep. That is a statement about the sweep only. The product's path reads **95.87** (2015 film) and **95.82** (2011 film) at CRF 14, stops there and was never probed below it; whether a lower floor would let either #820 film reach 96 on that path and still clear the 15 % minimum is under Not established. The 2011 HandBrake (`hb-vq`) arm reads **94.5616** at CRF 14 over the 8-window sweep and **95.82** over the product's 34-window path: a sampling difference (see "The sampling divergence"). Both 2011 HandBrake arms stay below 96 even at CRF 10 in the sweep. The ffmpeg arm crosses 96 at CRF 14 in the sweep only; it has never been run on the product's path (the product encodes with HandBrake), so it has no product-path verdict. For the 2015 film, #820 adds a one-window observation from a third measurement (one 8 s window, lossless reference, plain libvmaf - neither the sweep's windows nor the product's): that window reached 96.06 only at CRF 6, at 36.0 MB against its 26.3 MB of source video, so on that one window the crossing lands above the source size. One window is not a verdict, and the sweep reads differently: over its eight windows `hb-vq` reaches 96.6621 at CRF 14 with 43,481,429 of 120,044,364 sampled source bytes, a 63.8 % saving.

## The sampling divergence

The sweep's 8-window means and the product's decision path (33 windows for the 2015 film, 34 for the 2011 film) are **different measurements**, and this document never substitutes one for the other.

- The sweep extracts 8 four-second windows spread 10-90 % of the runtime. The product's `plan` extracts one four-second window every 240 s (`quality.sample_every`, #651): by the rule in Corpus, **33 windows** for the 2015 film and **34** for the 2011 film (#820's body states 33 for both; the 2011 film's 7976.301 s runtime gives 34). Different windows, different count, different mean.
- The difference is not a constant offset and changes sign:
  - the grainy 2015 film, `hb-vq` at CRF 14: **96.6621 (96.66)** over the 8-window sweep, **95.87** over the product's 33-window path;
  - the grainy 2011 film, `hb-vq` at CRF 14: **94.5616 (94.56)** over the 8-window sweep, **95.82** over the product's 34-window path.
- Therefore the sweep mean is **never** the product's decision number. The product's decision at 96 is its own plan over its per-film windows; the sweep only names a candidate configuration. "The #820 re-check" below reports the product's own numbers.

## The #820 re-check

Both #820 films were re-run on the product's own decision path at the default target 96, with no database: `shrinkray plan <film> --target-vmaf 96` in the runtime image, the branch's `src/` mounted read-only and each film mounted read-only. The product's path uses one four-second window per 240 s of runtime - **33** for the 2015 film and **34** for the 2011 film by the rule in Corpus - not the sweep's eight windows.

| Film | Probe (CRF -> VMAF) | Verdict at 96 | Predicted saving |
|---|---|---|---|
| the grainy 2015 WEBDL 1080p film | 42 -> 87.85; 25 -> 93.30; 14 -> 95.87 | skip (`target unreachable`) | none (the search ends before the size verdict) |
| the grainy 2011 WEBDL 1080p film | 42 -> 88.92; 25 -> 93.75; 14 -> 95.82 | skip (`target unreachable`) | none (the search ends before the size verdict) |

The numbers reproduce #820's recorded curve exactly (the re-check ran in the image named by digest in "What you need"; #820 records the same toolchain: the v0.6.1 image's HandBrake 1.11.2 and ffmpeg N-127957 with libvmaf). The run logs show `(target VMAF 96.0)`, three probe lines per film, the exact `Plan for '<film>': skip (target unreachable)` line and a `skip` table row at CRF 14 with VMAF 95.87 / 95.82; `EXIT:0`. They contain no `--db`, no `metadata.db` and no `probe cache hit`, so the verdict is a fresh measurement. Both films still skip at the default target after the sweep.

## What this establishes, and what it does not

**Established by measurement:**

1. Complete 8-window curves on five real films (120 points), monotonic and within the 0.3 VMAF sanity bound; versions and tunes pinned from each run's SVT banner, and the two HandBrake arms verified to differ in tune.
2. On the grainy 2011 film, only ffmpeg's SVT-AV1 4.2 reaches 96 in the sweep (96.6883 at CRF 14), while both HandBrake arms ceiling below it (95.2684 / 94.8983 at CRF 10); the version/pipeline gap dominates there (-62.32 % BD-rate against `hb-vq`, integrated over VMAF 90.7538-95.2684).
3. On the grainy 2015 film all three arms cross 96 at CRF 14 in the sweep (`hb-vq` 96.6621, `hb-psnr` 96.1341, ffmpeg 96.9403), but the product's own 33-window path reads 95.87 for `hb-vq` at CRF 14 and skips.
4. On the 4K 10-bit epic film HandBrake is slightly ahead (ffmpeg vs `hb-vq` +2.03 % BD-rate); on the low-bitrate 10-bit HEVC film ffmpeg is ahead (ffmpeg vs `hb-vq` -40.12 %, -45.54 % with a single cubic polynomial); on the clean-digital film HandBrake is ahead (ffmpeg vs `hb-vq` +10.57 %).
5. The tune effect is small on both grainy films (-1.03 % and -1.87 % BD-rate for `hb-psnr` vs `hb-vq`) but content-dependent (-10.93 % on the clean-digital film, +0.83 % on the 4K epic film, -5.56 % on the low-bitrate film). The magnitudes are the spline's: a single cubic polynomial gives -2.37 %, -2.52 % and -14.83 % for the two grainy films and the low-bitrate film, which would make the low-bitrate film's tune effect the largest; the signs do not change (see Method).
6. Both #820 films still skip at target 96 on the product's own path: 95.87 / 95.82 at CRF 14, with no predicted saving.

**Not established:**

- **The version/settings split.** The three configurations bound the confound but do not resolve it (tracked in [#832](https://github.com/bennischober/ShrinkRay/issues/832)). `hb-vq` against `hb-psnr` is the tune effect at one version (4.1.0); ffmpeg against `hb-vq` moves both the SVT-AV1 version (4.2.0 against 4.1.0) and the pipeline/settings (ffmpeg's own defaults). No same-version cross-build was run, so the 2011 film's -62.32 % gap (over VMAF 90.7538-95.2684) cannot be attributed to the version, to HandBrake's settings, or to their combination.
- **The product-path floor question on both #820 films.** The product's path was not probed below CRF 14 on either film (95.87 and 95.82 there), so whether a lower floor would reach 96 on that path, and whether the result would still clear the 15 % minimum, is unmeasured. The other measurements do not settle it: on the 2011 film the HandBrake arms' 8-window means stay below 96 even at CRF 10; on the 2015 film #820's one-window observation (96.06 only at CRF 6, above that window's source bytes) and the 8-window sweep (`hb-vq` 96.6621 at CRF 14, a 63.8 % saving over the sampled windows) point in different directions, and neither is the product's measurement.
- **Whether a configuration change would flip a product skip.** The 2011 ffmpeg arm crosses 96 at CRF 14 in the 8-window sweep, but that is a sweep measurement only: the product's own 34-window path reads 95.82 for the HandBrake (`hb-vq`) arm and still skips, and the ffmpeg arm has never been run on the product's path (the product encodes with HandBrake); the 4K epic and clean-digital films favor HandBrake, and the low-bitrate film favors ffmpeg. No single configuration wins on all five, so a blanket change is not supported. A per-film choice would be a new product rule and needs its own decision against invariant 6; no configuration change is proposed here.
- **The low-bitrate film's product-path verdict at 96.** Only its 8-window sweep was measured; it was not re-run on the product's own path.
- **The 4K 8-bit / 60 fps leg.** The eligible 4K 8-bit 60 fps film failed the frame-count alignment gate (reference 252 vs encoded 251) and was replaced by the clean-digital 1080p film; the product's nearest-timestamp pairing would have scored that pair, so the sweep's stricter gate is what excluded it, not the product's measurement; the five-film corpus has no 4K 8-bit or 60 fps film.
- **Whole-film savings.** The sweep's saving column is against the eight sampled windows' video bytes, not the whole film; the product's #820 re-check has no predicted size because the search ends at `target unreachable` before the size verdict.
- **The product's decision on the other three films.** Their sweep curves are candidates; only the two #820 films were re-checked on the product's own path (which would use 48, 31 and 38 windows on the 4K epic, clean-digital and low-bitrate films).
- **Animation and dark content.** #821 names both; the corpus has neither (see Corpus), so these curves say nothing about how the three configurations compare on animated or predominantly dark films. #832 carries them as part of its re-run.
- **Other tunes or HandBrake-specific settings.** The sweep covers HandBrake's default tune (VQ), HandBrake's `tune=1` (PSNR), and ffmpeg's default PSNR; other tunes and other HandBrake `--encopts` are not measured.

## Proposed follow-up issue (filed as [#832](https://github.com/bennischober/ShrinkRay/issues/832))

This spike proposes **no** encoder, preset, tune, target-VMAF or configuration change. The data do not support a blanket one: the 4K epic and the clean-digital film favor HandBrake, the low-bitrate film favors ffmpeg, and the 2011 film's ffmpeg advantage is an 8-window sweep measurement with no product-path verdict (the product encodes with HandBrake, whose 34-window path reads 95.82 and skips). A configuration change would need its own decision against invariant 6.

The measurement gaps that remain are the version/settings split, the product-path verdicts the #820 re-check did not cover, and the two content kinds the corpus lacks. Filed issue:

**Title:** Separate SVT-AV1 4.2 from HandBrake's pipeline on the same film, then re-check the remaining three films on the product's path

**What was seen.** On five real films the 8-window sweep measured three configurations (HandBrake's SVT-AV1 4.1.0 with tunes VQ and PSNR, and ffmpeg's SVT-AV1 4.2.0-151 with PSNR). On the grainy 2011 film ffmpeg reached 96.6883 at CRF 14 while the HandBrake arms ceilinged at 95.2684 / 94.8983 at CRF 10, a -62.32 % BD-rate; on the grainy 2015 film all three crossed 96 at CRF 14, but the product's own 33-window path read 95.87 at CRF 14 and skipped; on the 4K epic film HandBrake was slightly ahead (+2.03 % for ffmpeg); on the low-bitrate film ffmpeg was ahead (-40.12 %). The version and HandBrake's settings moved together, so the gap cannot be attributed.

**Why it matters.** If the gap is the version, a newer HandBrake would gain savings on grainy films; if it is HandBrake's settings, a setting change could gain them; if neither, the target is the honest ceiling. The product's encoder choice is a `needs-human-review` area.

**Proposal (a measurement, not a change).** Build or obtain a HandBrake with SVT-AV1 4.2 (or an ffmpeg with 4.1) and run the same 8-window CRF 10-40 ladder on the two grainy films; then run `shrinkray plan <film> --target-vmaf 96` on the low-bitrate, the 4K epic and the clean-digital films on the product's own path (by the rule in Corpus, 38, 48 and 31 windows); and run the 8-window ladder on at least one animated and one predominantly dark film, the two characters #821 named that the corpus lacks. Record the rows and BD-rate pairs in `docs/av1-encoder-rate-quality.md`.

**Acceptance criteria.** The same-version cross-build separates the version effect from HandBrake's settings on the two grainy films; the product-path runs record the three remaining verdicts at target 96; the animated and dark films have complete curves and BD-rate pairs; no configuration change is made by the issue itself.

**Hypothesis (unverified).** HandBrake's `tune VQ` trades VMAF for subjective sharpness on grain, and SVT-AV1 4.2 improved grain handling over 4.1; the version or the pipeline may explain the 2011 gap.

**Environment.** Runtime image `ghcr.io/bennischober/shrinkray@sha256:f4ec036996a96fe3384aa40f2c32a4b4eabc4229650234b7cc2f9a019b1f408b` (labelled v0.6.1; HandBrake 1.11.2, ffmpeg N-127957 - not `:latest`, which now names a later release with another ffmpeg), media read-only, scratch writable; target VMAF 96, minimum saving 15 %, encoder preset 5.
