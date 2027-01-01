# Plan-result reuse ("quicksave")

An encode run skips probing when a valid plan exists — and equally skips
movies the plan already rejected (skip decisions are as valuable as the
CRF).

## Why this is sound

`plan_quality()` and `encode_with_quality()` (src/shrinkray/engine/plan.py and src/shrinkray/engine/pipeline.py)
run the EXACT same probing pipeline: `_probe_movie()` ->
`find_optimal_crf_and_skip()` — same samples, same bisect, same VMAF
measurement. The plan's `chosen_crf` is precisely what the encode would
recompute. Reuse = caching a deterministic computation, not an
approximation.

## Contract

1. **Write path** — every successful `plan_quality()` run (job worker AND
   CLI `plan` command) stores the plan via `service.record_plan()`. Skip
   outcomes are stored too (`skipped_reason` + chosen_crf/achieved, and the
   tested size when the search measured one at a quality-passing CRF, issue
   #946): they short-circuit encodes later. The resident encode job stores its
   own search results and gate skips the same way.
2. **Read path** — two readers share the one lookup (issue #602): the
   resident encode job asks it at its search stage (`stored_plan_row`, so a
   plan the folder job already decided is not measured twice) and
   `encode_with_quality()` asks it BEFORE probing as the boundary that must
   never trust a stale plan. Valid hit:
   - skip decision => return the skip `QualityResult` immediately (no
     probing, no encode);
   - encode decision => proceed straight to the final encode with the
     plan's `chosen_crf` and `crop`; the plan's `achieved_vmaf` carries
     over as the sample-based measurement.
   A search-stage hit finishes its job row with `source: plan` and skips the
   bar pass, the samples and the bisect; the encode boundary still
   re-validates the gates and the fingerprint, so a search job can never
   make a stale plan encode.
   A stored verdict of a gate (no measurement recipe) is never a hit
   (`db.get_valid_plan`): both readers ask after the file passed the gates,
   so that verdict comes from other settings (issue #780).
3. **Fingerprint validation** — reuse ONLY when ALL match; ANY mismatch
   => normal probing path (fail-safe to re-probe, never guess):
   input mtime+size, encoder, encoder_preset, target_vmaf, crf_range,
   sample_count, sample_seconds, crop_sample_count, vmaf_statistic,
   vmaf_recipe, min_saving_percent, audio_languages, subtitle_languages,
   measurement_version (v31, issue #1033: the copied-stream size
   measurement's version; the column default 0 never matches the current
   version, so a row an older binary writes after a downgrade misses).
   HDR: `encode_with_quality()` overrides target_vmaf/crf_range
   for HDR before the lookup — the lookup derives from the OVERRIDDEN
   values, so HDR consistency falls out of the same rule.
   Deliberately EXCLUDED: `encoder_threads` (does not change output
   bytes). `vmaf_recipe` is the measurement's crop-independent half
   (`VmafRecipe.fingerprint`, issue #308): the recipe version, the analysis
   pixel format and the tone-map. The plan lookup runs BEFORE bar detection,
   so it cannot know the post-crop dimensions the model and scale follow —
   those are already pinned by the file's identity plus `crop_sample_count`
   (a different file or a different crop window count re-measures the crop)
   for ONE bar detector. A change to the detector itself moves the crop
   without moving the fingerprint, so it must drop the affected plans by
   migration (v15, v21 - see Pitfalls). The same holds for a change to the
   size prediction's model or measurement (v29, issue #778: the predicted
   whole-file size is the video stream's bytes × the video-only factor plus
   the kept copied streams' bytes, not the whole file × factor any more, so
   every pre-#778 plan was dropped by migration; v31, issue #1033: stored
   size tags with no stream bitrate × duration cross-check are measured from
   packets instead of trusted, so every pre-#1033 plan was dropped, and the
   new `measurement_version` fingerprint column's default 0 makes a plan an
   older binary writes after a downgrade miss the lookup too).
   A recipe bump therefore re-probes every file; the probe cache carries the
   full recipe (`VmafRecipe.identifier`), so its rows miss too.
   `min_saving_percent` (issue #316) and the configured language filters
   `audio_languages` / `subtitle_languages` (issue #778) are fingerprint
   columns: a verdict decided under another threshold or another track
   selection is a different answer.
4. **Provenance** — a plan-driven encode records `crf_source='plan'` +
   `plan_created_at` (in the QualityResult AND the encodes row). A
   decision's origin stays visible: "probed now" vs "trusted plan from
   <date>". The tool's credibility rests on measured decisions.
5. **Escape hatch** — `force_reprobe: bool = False` on
   `encode_with_quality()` (CLI: `--replan`) bypasses lookup entirely.
6. **Scope guard** — watch mode stays as-is (no plan lookup): inbox
   automation must not silently depend on plan staleness. Only explicit
   encode runs (CLI quality mode + job worker) consult plans.

## Schema (v9)

- table `plans`: one row per file (upsert replaces the previous plan;
  plan history stays in the job payloads). Columns: file_id (FK files),
  chosen_crf, achieved_vmaf, crop (nullable), probes (JSON),
  skipped_reason, estimated_size (the whole-file size prediction; NULL for
  skips), tested_size (v28, issue #946: the tested output size at the
  chosen quality-passing CRF for a search skip that measured one; NULL for
  a gate skip, an unreachable search, a plan that encodes and an older
  record),
  input_mtime, input_size, encoder, encoder_preset,
  target_vmaf, crf_low, crf_high, sample_count, sample_seconds,
  crop_sample_count, vmaf_statistic, vmaf_recipe, min_saving_percent,
  audio_languages, subtitle_languages (canonical comma-separated filter
  keys, '' = no filter), measurement_version (v31, issue #1033: the
  copied-stream size measurement's version; default 0 never matches the
  current version), created_at.
- `encodes` gains `crf_source` (nullable TEXT: 'plan' | 'probe') and
  `plan_created_at` (nullable TEXT).
- `encodes` gains `encode_fingerprint` (v24, nullable TEXT): what a finished
  encode that did not shrink its file was made from and with (issue #780).

## Pitfalls (from the review)

- The crop rect is always applied now: bar removal is part of every
  re-encode (issue #128), so there is no setting under which a stored plan's
  `crop` would be wrong. Migration 15 dropped every plan stored while the
  `remove_bars` flag existed, because those were probed without a crop when
  the flag was off - reusing one would have kept the bars.
- A stored plan's `crop` is only as right as the detector that measured it.
  Migration 21 (issue #637) dropped every measured plan of a deeper-than-8-bit
  source (recipe `fmt=yuv420p10le`): cropdetect had measured those at the
  8-bit black threshold, which finds no bars in 10-bit video, so each plan
  carried "no bars" and a reuse would have kept them. The `crops` cache keys
  on the threshold (`detect_limit`), so those files are measured again; 8-bit
  plans and crop rows are untouched.
- Migration 29 (issue #778) added the language-filter columns and dropped
  every stored plan: plans from before it computed `estimated_size` as the
  whole file × the video-only factor and decided gate 8 under that too
  optimistic saving, so reusing one could still encode below
  `min_saving_percent` and the new dashboard's film page and history showed
  the old figure. It also cleared the stored results of finished plan jobs
  as housekeeping: their per-file `estimated_size`/`saved_percent` entries
  were computed with the same old formula, and the plan figures the
  dashboard shows come from the stored plan rows, not those job results.
  The new filter columns default to `'*'` while stored keys are prefixed
  `lang:` — never a valid filter key — so a row an older binary writes
  without them misses the lookup. The next plan run re-plans and rewrites
  them; old gate skips with an empty recipe could never be hit anyway
  (`get_valid_plan` requires one).
- Migration 31 (issue #1033) added the `measurement_version` fingerprint
  column (default 0, never matching the current version, so a plan row an
  older binary writes after a downgrade misses the lookup) and dropped every
  stored plan: a plan stored before it could carry an inflated copied-stream
  size and a gate-8 pass decided on it when a stale-small stored size tag had
  no stream bitrate × duration cross-check. It also cleared old plan-job
  results: the whole result of done rows, and the per-file `plans` list of
  unfinished rows (cancelled, interrupted, running and queued, keeping their
  resume ledger). Plans and job results from before it are re-planned by the
  next plan run.
- The size prediction uses a bounded `ffprobe` packet read for copied
  streams whose container reports neither size nor bitrate (ffmpeg- and
  HandBrake-muxed Matroska), and for stored size tags that are not
  cross-checked by the stream's own positive bitrate × duration (including a
  stored zero, issue #1033; a positive stored tag without its own bitrate or
  beside a zero estimate falls back to the bitrate estimate where it has a usable one
  and otherwise to this sample, while a tag whose own bitrate estimate
  exceeds the file, or a stream reporting no duration itself where the
  container reports none, keeps its tag; a video tag has no packet sample,
  so it falls back to its bitrate estimate where it has a usable one and
  otherwise the video bytes stay the file remainder): `run_ffprobe_packets`
  in `tools/ffprobe.py`, up to five reads per pass — 30 s from the start,
  then four 15 s windows spread across the film, read for any packet-sampled
  audio stream too (so a quiet opening is not extrapolated over the whole
  film) and for a copied stream with no
  packet in the first; a stale-tag retry for sums exceeding the file repeats
  the pass once without stored tags (including stored zeros), so a split
  makes at most ten reads. Each read is its own call with its own timeout
  (`FFPROBE_PACKET_TIMEOUT`), cancel event and 64 MiB captured-output
  ceiling (`FFPROBE_PACKET_MAX_BYTES`). Intervals are shifted by the
  container's `start_time` to the absolute timestamps ffprobe seeks to.
  Later windows over-request a 30 s keyframe margin (ffprobe seeks to the
  keyframe at or before the start and reads its length from there), packets
  outside the window are ignored, and the subtitle rate divides by the media
  seconds actually covered. A kept audio stream with no packet in any sampled
  window is unmeasured (never counted as zero), except a stream whose stored
  size tag is zero (an empty track), which counts as 0 bytes; a kept
  subtitle stream with none uses its stored size tag when it has one not
  larger than the file, otherwise counts as 0 bytes — an optimistic bound of
  at most that track's size (subtitles are a small share and the film is
  re-encoded only when the video-sized saving clears the threshold). A stored
  tag rejected for lack of a cross-check therefore costs that bounded packet
  read, and a kept audio stream with none of its packets in the sampled
  windows leaves the split `size unmeasured`; a failed read raises and is
  reported as a failure, never stored as a `size unmeasured` skip; only a
  genuinely unmeasurable split is a skip.
- Plans for soft-missing files are ignored (mtime+size guard covers a
  rescanned file; no lookup when the file no longer exists).
- A database the lookup cannot open or read (damaged, foreign, out of file
  handles) is logged and treated as no plan: the encode probes (issue #507).
- `achieved_vmaf` from a plan is SAMPLE-based; the probe search is the quality evidence
  (the post-encode full-file re-measurement was removed in v0.8.0, issue #605).
- Size estimates stay the plan's job; the encode path never recomputes
  them.

## Honest payoff

Probing is usually the minor share of a quality run — this saves tens of
minutes per movie (the plan's ~6 min on Lilyhammer), not hours. The
second encode of an unchanged file with unchanged settings performs zero
probe encodes.

The stored plan is also the detail page's prediction display:
GET /api/movie carries the plan (with a file-level staleness flag), so
the page shows what a future encode would do — predictions labeled as
predictions, measurements as measurements. A skip has no conversion
prediction (`estimated_size` is null); the tested size its search measured is
`tested_size`, and the crop it measured is `tested_black_bars` (`[top, bottom,
left, right]`, null when absent) — a tested/would-crop result, not a record
of an encode's removed bars (`history[].black_bars`). The plan payloads also
send `min_saving_percent`, the saving limit the verdict was decided under:
after a setting change a plan's skip keeps its own limit until the film is
tested again. The exception is a
file ShrinkRay made: there `plan` is the search that led to the file, taken
from the encode's record and without an estimate, while `/api/snapshot` and
`/api/library` still answer the stored plan.
