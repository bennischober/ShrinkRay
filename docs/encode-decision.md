# When ShrinkRay probes, and when it re-encodes

**Status: the contract.** Written 2026-10-24, corrected twice against the operator's own
prior art. Where the code disagrees with this document, the code is the defect.

Two corrections produced this file. The first: "HEVC and AV1 sources are candidates only
when they have black bars to remove" reads as *never re-encode a modern codec without bars*,
and that is wrong. The second: `--remove-bars` is not an opt-in feature that may be switched
off — bar removal is simply **part of every re-encode**.

## The rule

> **Every eligible file is probed. A re-encode happens only if the file would get smaller —
> and whenever a re-encode happens, bars are removed.**

Two sentences, two decisions:

1. **Whether to encode** is decided by size alone. Nothing else. Not codec, not bars.
2. **What the encode looks like** always includes bar removal. There is no encode without it.

There is no third case. No "crop-only" encode, no codec-gated probing, no way to ask
ShrinkRay to keep bars in a re-encoded file.

## Why bar removal is not optional

A re-encode is the only moment the picture can be corrected for free: the encoder is already
decoding and re-encoding every frame, so removing bars costs nothing extra. Leaving them in would
bake the same wasted area into a *smaller* file, which is strictly worse than the source — you pay
the generation loss and keep the padding.

The operator's framing: *"whenever a re-encode actually happens, we also wanna remove any bars if
existant so we have a clean file."* A `--remove-bars` that could be turned off would only ever
produce a worse output, so it is not a choice worth offering.

Bar detection is therefore always on for any file that will be encoded. It is a measurement inside
the pipeline, not a feature flag.

## Why there is no "off" case

A detector that cannot be trusted would need an escape hatch. The operator's judgement: it can be
trusted, and the one hard case is solved by the safe rule.

- **Simple films** — one aspect ratio throughout — are easy: the bars are constant and the safe
  crop is the same rectangle every sample reports.
- **Changing aspect ratio** is the one real case, and it has a decided answer: crop only the bars
  **common to every frame** (the union of picture areas). A film alternating 1.78:1 and 2.40:1 gets
  *no* crop, because the 1.78:1 sequences reach the frame edge. That is the safe direction: a
  missed crop costs a little space, a wrong crop costs picture you cannot get back.

So the hard case is already handled by the safe rule, and no film needs a manual override. The
`docs/black-bar-spike.md` measurements back this up: the naive "largest bars" rule kept **0%** of
the frame on two real films where the safe rule kept 85%.

## Before any gate: is the file complete?

A file that a copy or download is still writing must not be decided on: torn probes, and a cached decision under a torn identity, are the cost (issue #437). The watcher, the one-shot `shrinkray encode`, `shrinkray plan`, and the server's plan and encode jobs (`server/jobs.py`, covering the boot backlog, `auto_backlog` on in the container image) ask one witness, `check_stability` (`engine/watch.py`), before any gate or sample. The scan itself never ffprobes an unsettled file (#738): it catalogues it from the `stat()` alone - the row carries no codec, so the cache re-probes it on a later pass - and the file stays in the scan's result so `plan` can still report the wait. The witness answers from a single `stat()` and never sleeps (issue #479). The jobs skip-and-leave like the watcher (#586): an unsettled file is reported with the reason and re-decided by a later pass, never probed or encoded from torn content. `shrinkray plan` reports an unsettled file at once instead of waiting on it (#587): the file is listed as not decidable yet, with the reason, and is neither probed nor recorded; a later `shrinkray encode` still asks the witness before reusing a stored plan. The witness checks:

- **Age.** The last write is at least `STABLE_MIN_AGE` (60 s) old. Every write updates the modification time, so a file still being written always looks young. A preserved old timestamp (`cp -p`, `rsync -t`) is applied only after the data is written.
- **Not sparse.** At least `SPARSE_ALLOCATED_FLOOR` (90 %) of the file's size is allocated on disk (`st_blocks × 512`). A download that reserves its full size as a sparse file and then stalls has the right size but holes in it. Only this check sees them, and only while they make up more than 10 % of the file. Video is already compressed, so filesystem compression (ZFS, btrfs) is expected to keep a finished file well above the floor; this is reasoned, not measured. When the platform reports no allocation (Windows), or reports 0 blocks for a non-empty file (some FUSE and SMB mounts), the age check alone applies. A file with nothing allocated is all zeros, which no probe reads as video.

What each entry does with the answer:

| Answer | `shrinkray encode` (`wait_until_settled`) | Watcher |
|---|---|---|
| settled | decided at once, no wait | decided in this pass |
| young | sleeps the remaining age, then asks again, up to `STABLE_WAIT_LIMIT` (600 s); then skipped with `did not settle` | left for a later pass |
| old but sparse | skipped at once with `appears incomplete: only N % of its size is allocated on disk` | reported once; asked again when the file changes |

A skipped file is never recorded as decided: a later run, or the watcher once the file changes, decides it again.

**What the witness cannot see** (accepted in the #479 decision):

- **A fully reserved (`fallocate`) download that stalls for more than 60 s.** Its unwritten parts are allocated, so `stat` cannot see them. Only a filesystem-specific query (FIEMAP) could, which is not portable and not reliable in a container. What happens when the download resumes depends on when:
  - **While the file is being measured (probes and CRF search):** the run identity (#436, `ensure_unchanged` in `engine/identity.py`) aborts the run before a decision is committed or the final encode starts.
  - **During the final encode:** the swap rechecks the source against the run identity before it replaces anything (`service.swap_encode_into_place` and the watcher's `_swap`, issue #585): a size or mtime change declines the swap, keeps the source in place and discards the encode, with the reason logged. In place, while the source stands, the refused encode is removed from the working folder at once and any staging copy beside it is discarded. In place on the same filesystem `stage` moves the finished output into the staging name with a rename, so the swap needs no second copy of it, while across filesystems and in the two-folder `--replace` form (`stage` with `move=False`) it copies, so the swap needs room for it twice (issue #915). The two-folder `--replace` form still copies and keeps its per-file `settle_partial` cleanup; when its swap is refused after `stage`, the staging copy stays beside the source for `recover`. A same-filesystem rename keeps the working folder's group and default ACL, where the output was created. When the source vanishes around the swap, a staging copy stays beside its path for `recover` (`StagingOnly`), never moved back into the run's working folder. An encode for an output folder is checked the same way before it gets its name (`service.publish_output`): one whose source changed is discarded. If the source is gone, the encode can be its last copy and is not deleted, unless its length shows that it is cut off: it is renamed to `<name>.shrinkray-kept`, which no run deletes or takes for an output (`service.settle_partial`, for the command line and the resident jobs). What remains is a change that preserves BOTH size and mtime (#438's stat-identity boundary); nothing portable can see it, and the original is still kept as `<name>.shrinkray-original`, recoverable with `shrinkray retained`.
  - **After the swap:** where the downloader's writes land depends on how it writes. A writer that keeps the file open follows the renamed original; a writer that reopens the path writes into the encoded file.
- **A sparse download that stalls with less than 10 % left to write.** It is at least 90 % allocated, so it passes the not-sparse check. The cutoff leaves this margin so that a finished file on a compressing filesystem does not fail; what happens if it is encoded is the same as for the stalled `fallocate` download above.
- **A mount that reports no allocation** (Windows, or 0 blocks for a non-empty file). Only the age check applies there, so any stalled download is accepted after a minute. What Unraid's user share (`shfs`) reports is not yet measured.
- **Network mounts that cache metadata (NFS, SMB).** A client can see a stale modification time and a stale size together. The target deployment mounts `/media` locally.

Such downloads normally sit in the downloader's own incomplete folder, not in the library. The safe setup is to write elsewhere and **move into the library** with a rename: a rename within one mount is atomic, so a half-written file never appears in the library at all. A move across two mounts, even of the same disk, is a copy (`docs/docker.md`, *Adding files to the library*).

## The pipeline, in order

Every gate is a cheap question asked before the expensive next step.

| # | Gate | Question | If it fails |
|---|---|---|---|
| 0 | **Kept original** | Did the operator restore this original through `shrinkray retained restore`, and do the file's bytes still match the recorded path, size and mtime? (`kept_original_skip`, `engine/plan.py` + `engine/pipeline.py`; the record is `kept_originals`, schema v30). An explicit `--db` is used when a regular file exists there; a run without `--db` checks an existing instance database as a regular file (beside `$SHRINKRAY_CONFIG`, else `./metadata.db`) read-only. | skip — `operator kept original`: the file is left alone until its bytes change. A missing path (`ENOENT`/`ENOTDIR`) or a non-regular entry at the database name is no record; a database that exists as a regular file but cannot be inspected (any other stat error) or read skips and reports `kept-original check failed` — the file is left alone, never encoded on a failed lookup (invariant 5). A recorded `kept-original check failed` skip whose stored plan still names it for the film's bytes and has no open failure is offered to the watcher again once the database can be read again when the film is under its watched folders (`_retry_kept_check_failures`, issue [#1047](https://github.com/bennischober/ShrinkRay/issues/1047)); a swapped-in output of ShrinkRay's own swap has its stale failure plan cleared once instead, and a failure recorded only in the encode history (the one-shot CLI encode path, or a resident encode job whose plan write did not land) is not retried. |
| 1 | **HDR** | Is the source's TRANSFER characteristic HDR (PQ `smpte2084` or HLG `arib-std-b67`) — fixed in code (`HDR_TRANSFERS`, `tools/ffprobe.py:is_hdr`; no config reaches it)? (`is_hdr_file`, `engine/plan.py` + `engine/pipeline.py`) | skip — `hdr not supported`: the tone-mapped SDR measurement is not valid for HDR (the maintainer's #340 decision, 2026-10-31; support returns with libvmaf's HDR models, #519). A bt2020nc SDR master and a 10-bit SDR source stay eligible — bit depth is not the problem, the HDR transfer is. |
| 2 | Duration | At least 90 s? (`MIN_ENCODE_SECONDS` in `engine/plan.py`) | skip — not a movie |
| 3 | Resolution | At least the 1080p class — width >= 1920 OR height >= 1080? (`is_1080p_class` in `engine/plan.py`; the floors may be raised, never lowered — issue #246; the width arm is issue #233) | skip — too few pixels to save |
| 4 | Size | At least the configured size floor? (`min_source_size_gb` in `engine/plan.py`) | skip — payoff below the probe cost |
| 5 | Codec age | In the candidate codec list? (`SOURCE_CODECS` in `engine/plan.py`, extended by the config's `candidate_codecs` in `config.py`; the list may be extended, never shrunk — issue #233) | skip — a source codec outside the list is not re-encoded |
| 6 | **Bar detection** | Which bars are common to every sustained timeline reading? (`crop_summary_from_timeline`, `engine/crop.py`, called at `engine/plan.py` and `engine/pipeline.py` through `detect_crop_summary_cached`; `detect_crop_rect` is the sampled fallback, run only when the pass learned nothing). Every cropdetect run measures black at the source's own bit depth: the threshold is 24 for 8-bit and scales with the depth (`cropdetect_limit`: 96 at 10-bit, 384 at 12-bit), because ffmpeg reads an absolute limit in the stream's native range and limited-range 10-bit black is code 64 (issue #637) | the timeline verdict stands: bars common to every sustained reading are cropped; a MEASURED "no common bars" — the full-frame veto, noise-sized bars, or readings with no sustained run — leaves the file uncropped, and the sampled detector never runs over it: ten windows of a variable-aspect film can miss its full-frame sections and cut picture the verdict protected (issue #525). The sampled fallback runs only when the pass learned nothing — the summary is absent (a failed pass; `detect_crop_summary_cached` returns None) or cropdetect produced no readings. A sampled window that yields no reading — ffmpeg fails (any positive exit, including — believed from `fftools/ffmpeg.c`, not run — 255 from a caught signal) or exits 0 without printing a crop line (a window past the stream's end) — leaves the file uncropped and is logged: that window measured nothing, so the common-bars rule cannot be evaluated and the safe direction wins. **Interim rule** (issue #403 carries `needs-decision`; the maintainer's call is open) — the reading this document's own safe-direction principle argues for, applied so the veto cannot be lost silently. The vetoed file is UNCROPPED, not unencoded: the plan's crop field records no-crop, which is indistinguishable from a genuine no-bars measurement in the plans table, so a stored plan reuses the uncropped decision without re-detecting (the plan fingerprint does not carry an unmeasured flag; changing that is a product decision beyond #403). The log line at detection time is the record |
| 7 | **CRF search** | Largest CRF that meets the VMAF target? (`find_optimal_crf_and_skip` in `engine/search.py`; the verdict is `target_unreachable`, asked before any size verdict — issue #591; a probe score is recorded at two decimals but never rounded across the target, so the recorded score keeps the search's verdict — `recorded_vmaf`, issue #595) | skip — target unreachable |
| 8 | **Size gate** | Would the **whole file** be smaller **by at least the minimum saving**? (`quality.min_saving_percent`, default 15; 0 = any real shrink, issue #316) — the all-window factor the decision computed (`check_chosen_crf_shrinks` in `engine/search.py`: the factor at the bound CRF and at the chosen CRF from every window's cached encoded bytes, the all-window read and return, the one-window fallback) is measured on video-only sample windows, so the predicted whole-file size applies it to the **video stream's bytes only** and adds every copied audio and subtitle stream's bytes the configured `handbrake.audio_languages`/`subtitle_languages` filters keep (`source_stream_split` and `predicted_size_from_split` in `engine/plan.py`, the split from `stream_size_breakdown` in `tools/ffprobe.py`: per-stream `NUMBER_OF_BYTES`/`size` — rejected when larger than the file or when the stream's own positive `bit_rate` field or `BPS` tag times its duration disagrees with it by more than a factor of two, except that on a subtitle stream a `BPS` tag never rejects the stored byte count beside it; a stored tag with no own `bit_rate`/`BPS` to cross-check it (or a positive tag beside a zero bitrate estimate) cannot be told apart from a stale-small tag copied from a shorter earlier version of the file, so it is ignored and the stream falls back to its bitrate × duration where it has a usable estimate and otherwise to the bounded packet sample (issue #1033), while a stored tag is kept when the stream's own bitrate estimate exceeds the file (an unusable estimate) and when the stream reports no duration and the container reports none (neither cross-check nor sample can run); a video stream has no packet-sample path, so an untrusted video tag falls back to its bitrate × duration estimate where it has a usable one and otherwise leaves the video bytes as the file remainder below — else bitrate × duration, else a bounded packet sample's average bitrate × duration for a stream whose container reports neither (up to five windows per pass — 30 s at the start and four 15 s windows across the film, sampled for audio streams too so a quiet opening is not extrapolated over the whole film — with the windows over-requesting a keyframe margin and counting only the media actually covered); a file-level sum of video plus copied streams exceeding the file triggers one retry without stored tags (including stored zeros); a kept subtitle stream with no packet in the sampled windows uses its stored size tag when it has one not larger than the file, otherwise counts as 0 bytes — an explicit optimistic bound, since subtitles are a small share — while a kept audio stream with none leaves the split unmeasured, never guessed as zero, except that a stored size tag of zero (an empty track) counts as 0 bytes when the sample finds no packet either (issue #1033, #778): skipped when `1 - predicted_size / input_size < min_saving_percent / 100`; a split that cannot be measured is reported as `size unmeasured` and the file is left alone, never guessed. When the video stream carries no trusted size of its own (no trusted stored tag and no bitrate estimate) its bytes are the file's total size minus every measured audio and subtitle stream, including the tracks the filters drop; a trusted stored video tag keeps its exact split whatever attachments or other streams the file carries, while attachment, data and extra video streams are in this remainder when the video has no trusted size of its own. The split is measured before the probe encodes, so an unmeasurable file is reported at once; the search's own verdicts (`target unreachable`, `no size gain`) still apply to a measurable split | skip — "saving below minimum"; the error names both percentages (`predicted saving 6.2% < required 15%`) or "size unmeasured" |
| 9 | Encode | One full encode at the chosen CRF, **with the crop** | — |

Note gate 6 cannot fail in the sense of aborting: "no bars found" is a normal outcome and the
encode continues. That is the whole point of removing the codec branch — every codec takes the same
path through this table.

Gate 8 is a prediction gate on spending the encode. Once the encode exists, the only post-encode size rule is that the output must be smaller than the source (`output not smaller`, `engine/pipeline.py`): a verified output that is smaller is still swapped in when its actual saving lands below `min_saving_percent` (the #316 decision left the post-encode rule unchanged; recorded by #778). A prediction whose size split cannot be measured is reported as unmeasured and the file is left alone (hard invariant 5); a failed ffprobe read (timeout, missing binary, unreadable file) raises and is reported as a failure, never stored as an unmeasured skip. A kept subtitle track the packet sample finds no packet for uses its stored size tag when it has one not larger than the file and otherwise adds 0 bytes — an optimistic bound by at most that track's size, so a sparse or empty subtitle track never leaves an otherwise measurable film alone — while a kept audio track that still cannot be measured leaves the split unmeasured.

## Every scenario

| # | Source | Size | Bars | Outcome |
|---|---|---|---|---|
| A | H.264 | above floor | none | probed → encoded if smaller |
| B | H.264 | above floor | yes | probed **with crop** → encoded if smaller |
| C | H.264 | below floor | any | skipped at gate 4 |
| D | HEVC | above floor | yes | probed **with crop** → encoded if smaller |
| E | HEVC | above floor | none | probed → encoded if smaller |
| F | AV1 | above floor | any | skipped at gate 5 (the output format is never a source) |
| G | MPEG-2 / VC-1 | any | any | skipped at gate 5 |
| H | any | below the 1080p class (both dimensions) | any | skipped at gate 3 |
| I | any | < 90 s | any | skipped at gate 2 |
| J | any | above floor | bars, would grow | skipped at gate 8 — **with the crop applied to the estimate** |
| K | any | above floor | bars, target unreachable | skipped at gate 7 |
| L | any | above floor | bars, shrinks | encoded **with the crop**, original retained |
| M | any HDR transfer (PQ/HLG) | any | any | skipped at gate 1 — `hdr not supported` (issue #518) |
| N | any kind, restored through `shrinkray retained restore` | unchanged | any | skipped at gate 0 — `operator kept original` until its bytes change |
| O | any, with a kept-original database that exists as a regular file but cannot be inspected or read | any | any | skipped at gate 0 — `kept-original check failed` (fail-closed); the watcher retries the film once the database can be read again while its stored plan still names that skip for the film's bytes, has no open failure and the film is under its watched folders (a swapped-in output's stale plan is cleared instead) |

Scenario E is the case the old rules forbade: a large HEVC file with no bars is probed and encoded.
Scenario J is why gate 6 runs before gate 8 — the estimate must reflect the crop, or a file that
would only shrink *after* cropping gets a false "won't shrink".

## What the search never does

- **Never re-encodes to remove bars.** A crop is a setting on the encode, never a reason for one.
  Bar removal cannot make a file worth encoding that size alone did not.
- **Never re-encodes a file that would grow.** Size is the only permission, checked at the **chosen**
  CRF, not only at the top of the range.
- **Never re-encodes an older codec.** H.264 is the floor; MPEG-2/VC-1/VC-1 are left alone.
- **Never skips an encode because quality could not be measured.** An unmeasured file is reported as
  unmeasured, never silently encoded and never silently dropped.
- **Never guesses a size it cannot measure.** The video/copied-stream split comes from ffprobe's
  stream sizes or bitrate × duration, and from a bounded packet sample's average bitrate × duration
  when the container reports neither (an ffmpeg- or HandBrake-muxed Matroska without statistics
  tags, issue #778); a stored tag that is ignored falls back to the stream's bitrate × duration
  estimate where it has a usable one and otherwise to the bounded packet sample; a video stream
  has no packet-sample path, so an untrusted video tag falls back to its bitrate × duration
  estimate where it has a usable one and the video bytes become the file's total minus the
  measured audio and subtitle streams only without one. The packet sample reads up to five windows
  per pass across the film — not only the opening — so a quiet or silent opening does not set the bitrate
  extrapolated over the whole film (Matroska audio often reports no bitrate for FLAC, TrueHD, AAC or
  Opus). A stored statistics tag is ignored when larger than the file, when the stream's own
  positive `bit_rate`/`BPS` times its duration disagrees with it by more than a factor of two, or
  when the stream has no own `bit_rate`/`BPS` to cross-check it (or a positive tag sits beside a zero
  bitrate estimate) — a stored tag with no such estimate cannot be told apart from a stale-small
  tag left from a shorter earlier version of the file (issue #1033). On a subtitle stream a `BPS`
  tag never rejects the stored byte count beside it; a stored tag is kept when the stream's own
  bitrate estimate exceeds the file (an unusable estimate) and when the stream reports no duration
  and the container reports none, because neither a cross-check nor a packet sample can run; a
  Matroska track's own `DURATION` tag is its span. A file-level sum of video plus copied streams
  exceeding the file
  triggers one retry without stored tags (including stored zeros). A stored size tag of zero with
  no estimate to cross-check it is verified by the same sample (a zero stored tag beside a zero
  bitrate over a known duration is a measured zero): a kept audio stream that yields no packet
  counts as 0 bytes (an empty track) instead of leaving the split unmeasured. The copied
  tracks follow the configured language filters. A kept subtitle stream with no packet in any
  sampled window uses its stored size tag when it has one not larger than the file, and otherwise
  counts as 0 bytes — an explicit optimistic bound (subtitles are a small share, and the film is
  re-encoded only when the video-sized saving clears the threshold); a kept audio stream with no
  packet in any sampled window is unmeasured rather than counted as zero, except the zero stored
  tag above. A split that still cannot be measured is reported as `size unmeasured` and the file is
  left alone (issue #778).
- **Never leaves bars in a re-encoded file.** There is no flag to keep them.

## The search's shape: probe count and the early stop

The CRF search brackets and interpolates in VMAF space (issue #23) and spends one round per probed CRF
— each round encodes and scores every sample window, so rounds are the dominant cost of `plan` and of
every encode. Two deliberate shapes keep that cost down (issues **#313**, **#395**), and their measured
trade follows them:

- **The round structure is ab-av1's, with one deliberate deviation** (`crf_search`, read at ab-av1
`ed5f5461f0aa`): the first probe is the range's midpoint; while only one side of the target is known,
round two moves to the 20%/80% point of the range and round three to its end; once a passing and a
failing probe bracket the target, each round interpolates between them (with issue #23's safeguards).
The deviation (issue #399, the maintainer's 2026-10-31 decision): the round-two cut is applied on EVERY
range, where ab-av1's cut_on_iter2 skips it when the range is narrower than half its libsvtav1 default
(5..70) - which the old SDR default (14, 45) was; with the calibrated (14, 70) the cut now applies to SDR too (#315); there ab-av1 would probe the range end on round two
(measured 29 -> 14 -> 22, where ours probes 29 -> 20). The measured trade-off: the cut saves ~0.4-0.5
rounds per reachable file and costs 1 round per unreachable one, so it wins unless roughly 30% or more
of eligible files are unreachable (11 real final CRFs: SDR cut 4.82 vs no-cut 5.09 rounds; HDR 5.00 vs
5.64). The range's ends are probed only when the search heads there, so "target unreachable" costs
three rounds (midpoint, 20% point, lowest CRF) where the old shape spent one, and the SkipEncode
evidence is the lowest CRF's probe, as before. The old shape probed CRF 14 - the slowest, largest
probe - upfront on every file, passing or not.
- **An early stop accepts a passing CRF whose score is less than a tolerance above the target**, the
tolerance doubling per round from 0.1 (0.1, 0.2, 0.4, 0.8, ...): ab-av1's formula for an encoder whose
CRF moves in whole steps. A probe below the target is never accepted, and the stop fires only once the
failing bound is at most two CRF above the pass (issue #395), so the one CRF between them is all it can
give away. Without that bracket a pass near the target says nothing about the CRFs above it: on a
plateau-then-knee curve a pass at the 20% point ended the search eight CRF below the largest passing
one, where a file that shrinks could grow. ab-av1 has no such bracket condition; this is a deliberate
deviation.
- **The trade**, simulated on 5000 SVT-AV1-like curves (VMAF = 100 - k·e^(CRF/s), s drawn from 8-16, the
target from 94-97 and crossing it at a CRF drawn from 16-44 (the simulation ran under the old range 14-45; issue #315 has since widened the window to 14-70, so clean content can now pass above 44 - the simulated round counts are not re-measured); the same curves for every
shape): 4.87 rounds per passing file instead of the old shape's 5.92, and 6.1% of files end one CRF step
below the best passing CRF (never more) - a slightly bigger file. An unreachable target costs 3 rounds
instead of 1. On real titles (#395) all three measured titles were unreachable at the default target under
ShrinkRay's measurement, so the passing-path saving is not yet measured on real content.

## Animated sources: "target unreachable" stands (issue #584)

**Decision** (the maintainer's, 2026-11-08): an animated source whose probes stay below `quality.target_vmaf` at the CRF floor is skipped at gate 7 as "target unreachable", like any other source. The target is not lowered for it, and nothing measures the source to relax the target. Revisit when high-bitrate animated sources that pass gates 1-5 are available to measure; the one tested series was already a compressed copy (below).

**Why animation reads low.** The measurement is not broken: scoring a sample window against itself with ShrinkRay's filtergraph pairs every frame correctly (all VIF and ADM features ≥ 0.99996 on every frame), yet the 1080p model (vmaf_v0.6.1) does not give 100. With identical frames its score depends only on the motion feature, which models temporal masking: a static frame scores 97.43, and the score rises to 100 from a motion value of about 2. Animation is mostly static or slow (2033 of the 2653 sampled frames of one episode read a motion value below 0.5), so three episodes of one 1080p animated series scored 97.95, 97.79 and 97.86 against themselves (mean of the three probe windows), while a short 1080p H.264 clip scored 99.89. The model scores static content more strictly on purpose; the per-frame data is in [#584](https://github.com/bennischober/ShrinkRay/issues/584)'s measurement comment.

**What the probes measured** (`shrinkray plan`, target 96, default sampling, probe preset 5), on those three episodes: the best score at the CRF floor (14) was 95.05, 95.80 and 92.77. The sources are HEVC at 1.4-1.6 Mbit/s, already lossy copies, and the curve is flat: CRF 42 scored 93.53, 94.87 and 91.69, under two points below CRF 14.

**What was tried and not adopted** (PR [#588](https://github.com/bennischober/ShrinkRay/pull/588), closed unmerged): when the target is unreachable at the floor, measure the source's self-score and search again at `min(target_vmaf, self-score - margin)`, with a margin of 3. On the three episodes it changed one decision: one episode encodes at CRF 42 (sample VMAF 94.87, a predicted 25% saving) instead of being skipped; one is still skipped because the encode would grow; one stays below even the relaxed target. A full-preset encode of two 40-second excerpts of the rescued episode at CRF 42 scored 94.60 and 93.79, and in one unblinded side-by-side viewing the maintainer saw no difference from the source apart from a colour shift, which was traced to the comparison file (ffmpeg converted one half between colour matrices), not to the encode.

**Why that is not enough to change the rule:**

- The sources were already compressed, so "no visible difference" means "no worse than an existing lossy copy", not transparent to a master.
- One series, one art style (flat cel shading), one viewer who knew which side was which: no blind comparison.
- The margin (3) is not calibrated against anything; it is a choice, and it lowers the floor for every source the absolute target cannot reach, not only animation.
- vmaf_v0.6.1 was trained on live-action content, and its features (VIF, ADM, motion) read the luma plane only, so a colour shift is invisible to it. None was present where it was checked: over the first 10 s of one excerpt, the encode's mean chroma matched the source within 0.02 code values.

**What a revisit needs:** animated sources that are not already low-bitrate copies (for example disc sources above the size floor), in several styles (cel, grain or gradient-heavy, CGI); a blind A/B comparison on more than one viewer; and a quality floor calibrated from those viewings, or a model or statistic that scores static content without the motion penalty. PR [#588](https://github.com/bennischober/ShrinkRay/pull/588) holds a working, tested implementation of the self-score fallback to start from.

## The required VMAF target: 80 is the floor, below 93 warns (issue #785)

**Decision** (the maintainer's, 2026-12-29): `quality.target_vmaf` stays 96 by default and accepts 80.0 to 100.0 with at most one decimal place. A target below 80 is refused everywhere with one rule-naming error; a target from 80 to 92.9 is accepted and warns; there is no interactive confirmation. The bounds, the default, the rationale and the sentences live in one place, `config.py`'s `validate_target_vmaf()` and `target_vmaf_warning()`; the config loader's `QualitySection` and the server's `JobRequest` call the validator through pydantic.

- **Refusal below 80** (issue #785): `target_vmaf 40 is below the minimum 80: values this low are refused because they visibly degrade the library (default 96).` The rule sentence is the same in the config loader, `shrinkray setup`, the CLI `--target-vmaf` flag and `JobRequest` (`setup` shows it under the field label without the config key); `load_config()` wraps a validation failure as one line naming the file, the rule and the remedy (`shrinkray setup` for the target, the file itself for an unknown key or another setting), and `shrinkray serve` turns it into a startup refusal. A target above 100 is also refused by the same helper: `target_vmaf 101 is above the maximum 100: VMAF is scored from 0 to 100.` The `#596` one-decimal rule still applies.
- **Warning for 80 to 92.9** (issue #785): `target_vmaf 90 is below 93: lower targets trade visual quality for smaller files (default 96; values below 80 are refused).` The config loader logs it when the resident app loads or reloads a config in the band; the CLI `--target-vmaf` callback and `plan`/`encode` print it to stderr once for a run's effective target (`plan`/`encode` suppress the loader's line for their one-shot load, so a flag value warns once and a flag outside the band suppresses the configured one); `shrinkray setup` appends it to the Saved message when a save lands in the band. `JobRequest` validates the same bounds and precision through the same validator; it is not wired to a route and does not emit the warning.
- **The setup field** (`shrinkray setup`) shows the hint `VMAF measures how close the output looks to the source, 0-100: a higher value looks closer to the source and makes a larger file. Default 96. Values below 93 warn; values below 80 are refused.` and refuses a value below 80 before saving with the same validator, shown with the field's label; a config already holding a refused value is flagged when the screen opens, and the save result sits outside the scrolling form so a refusal is visible from any field.

**Why.** The product's default 96 sits in Netflix's "visually transparent" zone, and 93 is their common top-tier floor. A typo (9.6, 69) or a guess (40) would otherwise silently turn ShrinkRay into a tool that visibly degrades a whole library, and AGENTS.md's invariant 10 says the control surface edits settings and never loosens a product rule. Values in the warning band remain an explicit choice for an operator who prefers smaller files: a lower target lets the CRF search pick a higher CRF and a smaller output. That is a **quality trade-off**, not a guarantee: VMAF is measured on sampled windows, and "no worse than the source" is not a promise the target makes at any value.

## Grainy high-bitrate sources: the default stays 96, and a skip reports its best probe (issue #820)

**Decision** (the maintainer's, 2026-12-29, written from the roundtable): the default required VMAF stays 96, and option (a) is implemented in measured-only form. On a `target unreachable` skip, ShrinkRay reports the search's best measured probe as the structured fields `best_probe_vmaf` and `best_probe_crf`, built from the probes list, and renders them in the CLI and the dashboard. The CLI line reads, for example: `Skipped: target VMAF 96.0 unreachable. Best probe VMAF 95.87 at CRF 14. No size was measured at CRF 14. Set Required VMAF in shrinkray setup (or pass --target-vmaf) below 95.87 (for example 95.8), then run shrinkray plan or encode again to let ShrinkRay measure whether the file can be encoded.` The lower-target suggestion is included only when the best displayed measured VMAF is above the refusal floor of 80 (the floor decided in issue #785). No savings percentage and no CRF-70 size factor are printed on this path: the pipeline does not measure a size at the chosen CRF.

**Why.** On two real grainy 1080p H.264 films (29 and 34 GiB, letterboxed) the CRF search reached VMAF 95.87 and 95.82 at the CRF floor of 14 at the default target 96 and skipped both as `target unreachable` (measured 2026-12-10; re-run 2026-12-11 with the same verdicts on the decision path at that time). On an 8 s window of the first film an independent check measured VMAF 96.06 only at CRF 6, 36.0 MB against the source's own 26.3 MB. That one window does not settle the CRF floor: the 8-window sweep in [docs/av1-encoder-rate-quality.md](av1-encoder-rate-quality.md) read differently (`hb-vq` reached 96.6621 at CRF 14, a 63.8 % saving over its sampled windows), and whether a lower CRF floor would let either film reach 96 on the product path - which was never probed below 14 - was not measured. At a required VMAF of 94 the second film encoded: CRF 23, measured VMAF 94.16, 12.26 GB, 67 % smaller. The default is not lowered; the skip makes the measured consequence visible instead.

**What the operator sees.** The CLI's `plan` and `encode` output prints the sentence above for each `target unreachable` skip (without the suggestion when the best score is at or below 80); the suggestion names `shrinkray setup` (or `--target-vmaf`) and the rerun. The dashboard's film page adds the best test's quality and the fact that no size was measured for it to the "Left alone" sentence, adds the lower-quality suggestion only above 80 after "The film is unchanged." (never after "there is nothing to do"), names `shrinkray setup` and the restart with "Work the backlog on start" that tests the film again, and lists `Best probe VMAF` and `Best probe CRF` under Technical details on an unstale plan. No saving is shown on this path. The README states that grainy high-bitrate sources are typically skipped at the default 96.

## The prior art this matches

`Find_CRF_for_folder_V4.ps1` walks the directory, filters by size (`-MinFileSizeGB`) and height
(`-MinHeight`), and for a modern codec optionally runs `cropdetect` — skipping the file only when the
bars are *not significant* (1% tolerance). Then it runs `ab-av1 crf-search` on **every remaining file
regardless of codec** and writes the found CRF to a status file. It never encodes anything.

The one place this document goes **beyond** the PS1 is bar removal: the PS1 only measured the crop
(`-DetectCrop`, a measurement aid), while ShrinkRay now applies it to every encode. That is a deliberate
difference, not a drift — the PS1 was a CRF finder, and ShrinkRay also does the encode.

## Measurement reference: ab-av1

The measurement goal is parity with `ab-av1 crf-search` where applicable, so a score ShrinkRay reports
can be compared with one ab-av1 would produce for the same input. The parity tolerance is
**|delta| <= 0.1 VMAF per pair** (issue #306's baseline, measured by `tests/test_vmaf_parity.py`);
`docs/vmaf-parity.md` is the manual procedure for running the same comparison on real content in
`test_media/`. This section documents the mechanics, each checked against the code (`tools/vmaf.py`,
`engine/samples.py`, `engine/search.py`). Every ab-av1 statement below describes **v0.11.7** (the
version #306 pins; its recipe was read at `main` `ed5f5461f0aa`) — version behaviour is part of
the claim, because `--verify` arrived in v0.11.7.

`docs/av1-encoder-rate-quality.md` records the measured rate-quality curves of HandBrake's SVT-AV1 against ffmpeg's `libsvtav1` on five real films, scored over the sweep's own eight windows, with a stricter frame-count gate and video packet bytes in place of the gate's file sizes - see that document's Method for each divergence (issue #821).

**What matches ab-av1's method:**

- The model and the analysis scale are ab-av1's, chosen from the **cropped** (post-bar-removal)
  output dimensions (`tools/vmaf.py`, `vmaf_model`/`vmaf_auto_scale`, issue #309): **vmaf_v0.6.1**
  (shipped as package data, `model_path=` on legacy ffmpeg, `model=path=` on modern) up to
  2560x1440, **vmaf_4k_v0.6.1** above it; and `--vmaf-scale auto`'s bicubic upscale towards
  1920x1080 below 1728x972, towards 3840x2160 below 3456x1944, nothing above either. A 4K scope film
  cropped to 3840x1390 therefore stays on the 1080p model at native size, exactly as ab-av1 scores it.
  **One target serves both models** (`quality.target_vmaf`, no 4K offset): ab-av1 uses one `--min-vmaf`
  for both, and the score is only ever a per-file threshold in the CRF search — it is never compared across
  files or resolutions, so a shared scale would be the only thing an offset could calibrate, and there is none.
- **Both inputs are normalised the way ab-av1 normalises them** (`tools/vmaf.py`, issue #308): one explicit
  pixel format per side (10-bit for a 10-bit or HDR source), the timestamps rebased to zero with a common
  timebase (`setpts=PTS-STARTPTS,settb=AVTB`), and `shortest=true:ts_sync_mode=nearest` in the libvmaf
  options. A probe sample is a stream copy cut before `-i`, so it can start at a non-zero PTS while HandBrake's
  output starts at zero; without the rebase the two sides pair frames one or two apart and every score drops
  silently.
  **This does not make the pairing correct**: the rebase normalises each stream's own origin, so it cannot remove a
  *relative* offset between them. A pair built from a `-ss` copy-cut reference and a HandBrake `--start-at` segment
  covers two different content windows - the copy cut starts on an earlier keyframe and holds more frames than the
  window asked for - which leaves the two sides several frames apart; both tools then report the same wrong number.
  Measured on that shape: 17.71 where the frame-aligned pair scores 92.67 (issue **#408**).
  That shape is a property of the manual procedure, not of production: `build_encode_command` has no trim options,
  the probe samples are video-only, and a production-shaped full-file pair (whole source against whole output) is
  aligned - 2882/2882 frames, VMAF 96.10 measured on real content. The procedure in `docs/vmaf-parity.md`
  therefore counts frames before scoring and reports a mismatched pair as unmeasured, and
  `scripts/vmaf_parity.py` fails the run for it rather than printing a number.
- The per-window score is libvmaf's **pooled mean** (`pooled_metrics.vmaf.mean` in `tools/vmaf.py`).
- The per-CRF decision statistic is the **mean of the per-sample means** (`VMAF_STATISTIC = "mean"` in `engine/search.py`, issue #15) — the same aggregate ab-av1 reports.
- The comparison runs inside one ffmpeg invocation with both inputs in a single filtergraph
  (`[0:v][1:v]libvmaf=...`), as ab-av1's does.

**Deliberate deviations, each with its reason:**

- **Sample windows sit between 10% and 90% of the runtime** (`engine/samples.py`): lead-in and
  credits are not representative of the movie's encode difficulty. ab-av1 spaces its windows over the
  whole file.
- **Windows are 4 s every 240 s, cut by duration** (`DEFAULT_SAMPLE_SECONDS = 4.0`,
  `DEFAULT_SAMPLE_EVERY = 240.0`; the maintainer's 2026-11-14 decision, issue #651); ab-av1 cuts 20 s by
  frame count (`-frames:v`). A duration cut can end a frame early at most; a frame-count cut on
  variable-frame-rate content varies in wall time. The probed fraction is unchanged (4/240 = 10/600 =
  1.67%) — the same footage spread 2.5x more evenly, so a scene the search would miss is less likely
  to be missed; since #605 these windows are the only quality evidence before the swap.
- **HDR is skipped, not scored** (issue #518, the maintainer's #340 decision of 2026-10-31): a source
  whose transfer characteristic is HDR (PQ or HLG, `tools/ffprobe.py:is_hdr` — the fixed set in code) is
  refused at the gates (`hdr not supported`) before any sample is extracted. The v0.6.1 model is SDR-trained
  and libvmaf's docs say an SDR model on HDR pictures "is not meaningful"; #340 measured the tone-map's own
  footprint at ~2.9 VMAF on a real HDR10 pair. The tone-map chain is removed; support returns with libvmaf's
  HDR models (#519).
- **Probe samples and the final encode both use SVT-AV1 preset 5** (`config.py`, issue #686): the
  sample measurement describes the file that is written, and the plan's size estimate is that same
  preset. The two settings stay independent (issue #22). An operator who sets the probe faster than
  the final measures a different CRF→VMAF curve; a slower final preset at the same CRF is believed to
  be at least as good, so that split errs safe. **Believed, not measured** — the error direction is
  recorded, not quantified. ab-av1 encodes probes and final at one preset, which is also the shipped
  default.
- **The reference is cropped to the encoded geometry** (`tools/vmaf.py`): bar removal is part
  of every encode, so the distorted output is smaller than the source; scoring it against the uncropped
  reference would measure the bars, not the encode. The crop itself is NOT a deviation: ab-av1's
  `--reference-vfilter crop=...` is the same mechanism (its help text exists for exactly this), and
  the #306 harness uses it. The deviation is narrower: ab-av1 has no BAR DETECTION — the operator
  supplies the rectangle, ShrinkRay measures it.
- **The post-encode verification is an ARTIFACT check, not a quality re-measurement** (`engine/pipeline.py`,
  `restore_subtitle_flags` + `tracks_survived` + `durations_match`): the samples are 4 s windows, and the quality evidence
  is the probe search itself (the full-file VMAF re-measurement was removed in v0.8.0, issue #605). ab-av1
  v0.11.7 verifies DECODEABILITY (`--verify`/`--verify-decode`/`--verify-duration`: the artifact decodes
  and has the right duration); ShrinkRay checks the same artifact properties and no longer re-measures the
  quality after the encode. HandBrake 1.11.2 marks a pass-through default subtitle forced and drops a source
  forced flag, so before the 1:1 check a kept subtitle track whose default/forced flag differs from the source's
  is rewritten by one ffmpeg stream-copy remux; the remuxed file's duration, size, chapter count, content stream
  counts and subtitle flags are verified before it replaces the output (issue #889), so a remux that drops a chapter
  or track is refused and the encode left intact. An MP4 remux pins `-movie_timescale 1000`: without it ffmpeg's mov
  muxer derives a large movie timescale from the audio/video timebases, a long chapter's duration overflows and ffmpeg
  silently drops the chapter while exiting 0 (issue #889 review). When a kept subtitle track carries a default or forced flag, the
  check before the final encode budgets one extra copy of the predicted output plus the free-space floor and
  refuses a drive that cannot hold it. `tracks_survived` then checks the subtitle default/forced flags as well as
  every track, and a flag mismatch that could not be restored declines the swap (the result also carries the
  restore cause). In MP4/MOV-family containers the muxer always enables the first subtitle track when no source
  subtitle is default, and that container-required default is accepted and logged instead of refusing the film. `output_muxer` maps `.mov` to the MP4
  muxer: HandBrake 1.6–1.10 have no MOV container row and write MP4 for `.mov`, while HandBrake 1.11's MOV muxer
  cannot carry AV1 (pre-existing, [#1005](https://github.com/bennischober/ShrinkRay/issues/1005)), so no AV1 output
  that reaches the remux is a MOV container. The remux passes HandBrake's MP4 muxer options (`movflags`, major brand
  `mp42`, `strict=experimental`) and carries each named audio/subtitle stream's title across. What is verified is
  the artifact, and the sampling density is the quality lever.

**Search-side differences outside this milestone** (the measurement is not the search): #313 (the round
structure of the CRF search), #314 (the size estimate), #315 (the CRF range), #316 (the minimum saving),
#317 (the v1.0.16 models).

## Where the code disagreed, and what closed it

Every row below was a real disagreement between this document and the code. All are now closed;
the table is kept as the record of what the change had to fix.

| # | Where | What it did | Closed by |
|---|---|---|---|
| 1 | `quality.py` codec gate | a modern codec with no bars returned "already efficient" before the search | **#128** — the branch is gone; every eligible file is probed |
| 2 | `quality.py` crop detection | bars were checked only when `--remove-bars` was on | **#128** — detection is unconditional |
| 3 | `__main__.py`, `app.py`, `quality.py`, `watch.py` | `remove_bars` defaulted to `False` in eight places | **#128** — the flag is gone from code, CLI, API and the plan fingerprint |
| 4 | `find_optimal_crf_and_skip` | the size gate probed only the top CRF, never the chosen one | **#129** — the chosen CRF is re-checked |
| 5 | `encode_with_quality` | `success=True` regardless of the actual size | **#130** — a grown encode is a failure |
| 6 | `__main__.py` encode report | printed `"N% larger"` as a success line | **#130** — the branch is removed |
| 7 | `PRODUCT.md`, `AGENTS.md`, `README.md` | "size alone never triggers a re-encode" for a modern codec | corrected in the same change as this file |
| 8 | `config.py` | `min_source_size_gb` defaulted to `0.0` | **#19** — the floor exists by default |

Item 3 also needed a schema migration: a plan stored while the flag existed was probed
*without* a crop when the flag was off, so reusing it would encode the film with its bars kept.
Migration 15 drops every stored plan rather than reuse one that describes an uncropped output.

## The already-encoded resume rule and the identity rule

A movie counts as **already encoded** (the batch resume check, the encode job's
`already_encoded` outcome) when the database holds an APPLIED encode — not a skip
marker and not a #625-discarded attempt — AND the file at the recorded output
path **is that output**: it exists, is non-empty, and its size matches the row's
`output_size`, AND the duration verifies (for an OUT-OF-PLACE row: the
artifact at its own path against the source — the check that catches a
same-size replaced or corrupt artifact; a TRUNCATED artifact is smaller than
the record and fails the size identity first; for an IN-PLACE row the file
would be compared with itself, so the size identity is the whole check there —
a same-size foreign file at an in-place path is not detectable by these two
checks, a named limit), AND, in a run with an output folder and for an
OUT-OF-PLACE row, the source still has the size it was encoded from (an IN-PLACE
row's source is the encode itself, smaller than its input by design). A source
replaced at its path since then no longer counts as encoded in such a run, but its
earlier output is kept, and while that output stands at the output path the source
is skipped with the reason; it is encoded again once the path is free, or with
`--overwrite` or `--replace` (#775 for the resident jobs, #837 for the CLI). A legacy row with no path claim (`output_file`
IS NULL) falls back to the run's output directory, where the duration check does
compare two different files (issue #647). An
encode for an output folder that mirrors the library counts as discarded, with no output
path, until it stands at that path. When a run is killed right after the move, the next
run to the same output path that comes to the file completes the row, provided the file
there has the recorded size and was last written during that encode (#837). The
identity rule exists because in-place encoding (#232) made the output path equal
the source path: without it, a restored original — the operator's undo, done through
`shrinkray retained restore <path>` (which puts the original back, keeps the smaller
version as `<name>.shrinkray-previous` and records that the operator kept it) or by
putting the retained `<name>.shrinkray-original` back by hand — passes a bare existence
check, the surfaces keep claiming savings that are no longer on disk, and the file
silently drops out of the pipeline for good.

An encode job also leaves a file alone that an earlier job **skipped** (outcome
`skipped`, "already decided: <reason>", issue #780): the newest record is a skip, the
stored plan names the same reason for exactly the file's size and modification time,
no failure of the file is open, and the reason still holds under the current settings.
For the last point the gates run again on the file's headers, and a measured verdict
needs a valid stored plan (`plan-reuse.md`). For `output not smaller` that plan says
"encode", and the encode it asks for now must be the one that was made: same size and
modification time, CRF, encoder, final preset, crop, and audio and subtitle languages
(`encodes.encode_fingerprint`). A skip recorded before that column existed (schema 24)
names none, so its file is encoded once more.
Nothing is encoded, measured or written. When a changed search setting voided the
stored plan, the search runs again and the same comparison follows it: a search that asks
for the encode that was already made ends the file there, without the encode.
With `overwrite` in the job's payload the look-up is left out.

Both checks know a file by its real path, so a symbolic link and its target are one file.

The same rule governs the surfaces that present an encode as the file's CURRENT
state: `/api/snapshot` and `/api/library` hide an applied encode from a library
entry when the row claims the file's own path (`output_file` = the entry's path)
and the scan's recorded size no longer matches the row's `output_size`, and the
generation derivation (`db.latest_ancestry`, shared by `derive_generation` and
the movie route) refuses a path claim whose recorded output is not the file the
path now carries — a restored original is generation 1 again (`/api/movie` counts the
encodes that made the file's content: 0 for it, 1 for an encode of it) — and the movie
page's provenance badge marks the most recent RECORD whose claim matches (the
history is generation-ordered, so a re-encode of a restored original does NOT
sort last - it lands among the older rows, before an older generation-2 row;
the record id, not the display position, decides). Every
other row stays visible exactly as it was: the #625 attempts and the skip
markers (their `outcome` names them), rows whose artifact lives elsewhere (an
output-directory run), and rows with no path claim (`output_file` IS NULL).
`/metrics`' reclaimed gauge counts an applied row while the library's records
still corroborate it: an in-place row while the file's recorded size matches
the record, an output-directory row always (its artifact lives outside the
library and the database cannot verify it), a legacy row with no path claim
(`output_file` IS NULL) always, and never a file the scans report missing. An original restored through `shrinkray retained restore` is not re-encoded while its bytes are unchanged (gate 0): the running watcher re-scans it within one poll and the decision reports `operator kept original`; a changed stat makes the record inactive and a scan of the changed bytes clears the row (`upsert_file`) only when the catalog row it replaces described the kept bytes and the file on disk no longer matches them. A restored original put back by hand, with no record, is re-decided by the watcher within one poll and, if eligible, encoded again: a new row, the old one staying in the history. `doctor` names the kept original as `operator kept original` without making it a finding, and the watcher tracks one current identity per path so a restored version is never hidden behind an old identity it carried before its encode.

The dashboard's space story (issue #646) reads a different, deliberately named quantity for what the films made smaller took before: the true per-title library delta plus output-directory savings. For a title whose applied in-place row claims the file's own path AND its recorded output size matches the file's current size (both halves of the #647 identity predicate), the library delta is the chain's first applied in-place row's `input_size` minus the file's current size; every applied output-directory/legacy row adds its own `input_size - output_size`; every term clamps at 0, and a missing title contributes nothing. The two totals therefore intentionally differ on a multi-hop in-place chain - the dashboard reports the whole library delta, `/metrics` the corroborated row sum - and agree on output-directory rows. The space story reads that server field (`reclaimed_bytes`); the client keeps only the missing-file guard, and a discarded latest row no longer zeroes the corroborated chain delta (#625 applies to the row, not the title).

## AV1 sources - decided

**AV1 sources.** Re-encoding AV1 to AV1 buys no codec generation gain, so the only saving would come
from the crop and from a better encode. That may still be worth it, or it may not. Two options:

- **Treat AV1 like HEVC**: probed, encoded if smaller. Consistent, and the size gate protects you.
- **Exclude AV1**: an AV1 source is already the output format, so the only reason to touch it is bars,
  which the rule forbids as a reason. That makes AV1 a skip at gate 5 alongside MPEG-2.

The second reading is closer to "AV1 is the output format" — re-encoding the same codec is generation
loss for whatever small gain the crop gives. But the first is defensible and simpler.

**Decided (the maintainer, 2026-11-14, issue #650): the second option — AV1 is the output format and
never a source.** `av1` is out of `SOURCE_CODECS`, so an AV1 source is skipped at gate 5 with the
reason `already AV1 (the output format)`. The rule guarantees "never re-encode our own output" at the
codec level: every ShrinkRay output is AV1, so no readable AV1 source can pass the gate — no identity
bookkeeping (sizes, encode chains) that breaks when a database is reset or a file is restored. A
source whose codec cannot be read stays eligible (the "unknown is not a skip" rule above), which is
the one case this gate cannot cover. The
config cannot re-add it: `eligibility.candidate_codecs` rejects `av1` at load with a clear error, so
one config line cannot re-enable re-encoding outputs. A stored plan whose source is AV1 can no longer
encode: this gate runs before plan reuse, so the stored row is never consulted.
