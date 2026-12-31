#!/usr/bin/env bash
# Generates the synthetic boundary fixtures for manual E2E runs and the
# opt-in smoke tests (issue #334).
#
# Why: the only test material used to be three full movies (31-70 GB), so
# every real-surface run of plan/encode cost hours and the gates' BOUNDARIES
# (duration floor, size floor, resolution floor, codec whitelist, bar
# detection) had no fast fixture to exercise them. The fixtures here are
# tiny (< 50 MB each), generated with lavfi (same size and content every
# run; not byte-identical - the mux writes a random SegmentUID), and cover
# one boundary each:
#
#   bars-1080p.mkv    1080p h264, real pillarbox bars, smptehdbars at
#                     1600x1080, video only -> the full happy path: gates
#                     pass, bars detected, the encode chooses a CRF (VMAF
#                     97.4 at CRF 44, measured in #433) and crops; no audio
#                     so the whole-file size gate judges the video's own
#                     saving (issue #778)
#   short.mkv         60 s 1080p h264 -> BELOW the 90 s duration floor:
#                     plan must skip with the duration verdict
#   small-720p.mkv    720p h264, long enough and big enough -> BELOW the
#                     1080p class floor: plan must skip on resolution
#   old-codec.mkv     mpeg2video 1080p -> OUTSIDE the codec whitelist:
#                     plan must skip on codec
#   tiny-size.mkv     1080p h264, 2 min of near-black, video only -> a
#                     few hundred KB, for testing an explicit
#                     min_source_size_gb floor (video only, so the
#                     corrected whole-file size gate counts its video's own
#                     saving; issue #778)
#
# Usage:  tools/generate-test-media.sh [target-dir]
#         (default: test_media/synthetic, created if missing)
#
# Needs ffmpeg on PATH with the lavfi sources (any distro build; no
# libvmaf needed to GENERATE). The files are gitignored like the rest of
# test_media/ - never commit them.

set -euo pipefail

TARGET="${1:-test_media/synthetic}"
mkdir -p "$TARGET"

have() { command -v "$1" >/dev/null 2>&1; }
have ffmpeg || { echo "ffmpeg not found on PATH" >&2; exit 1; }

gen() {
  local out="$1"; shift
  if [ -f "$TARGET/$out" ]; then
    echo "exists: $out (delete it to regenerate)"
    return 0
  fi
  echo "generating $out ..."
  ffmpeg -hide_banner -loglevel error -y "$@" "$TARGET/$out"
}

# 1. bars-1080p.mkv — the happy-path fixture: 1080p h264 with real 160 px
#    pillarbox bars, 2 min, video only. The content is smptehdbars rendered
#    at 1600x1080 and pillarboxed to 1920x1080 (measured, issue #433): the
#    pattern's soft gradients are inside the plan's svt_av1 reach - VMAF 97.4
#    at CRF 44 (testsrc's fine geometry ceilings at ~86, 'target unreachable';
#    the grain doses that stay under 50 MB were not found - every level that
#    produced a VMAF-reachable file measured 265+ MB per minute). No audio
#    track (issue #778): copied audio does not shrink, and the corrected
#    whole-file size gate counts its bytes; a 128 kbit/s AAC track was ~55 %
#    of this fixture's bytes (measured split: 1,586,309 video + 1,935,517
#    copied of 3,521,826), which moved the gate's verdict away from the
#    video's sample saving. Static content keeps the fixture small; the mux
#    writes a random SegmentUID per run, so runs are not byte-identical; the
#    bars are the fixture's point - the timeline detector reads them and the
#    encode crops them.
gen "bars-1080p.mkv" \
  -f lavfi -i "smptehdbars=duration=120:size=1600x1080:rate=30" \
  -vf "scale=1600:1080:flags=bicubic,pad=1920:1080:(ow-iw)/2:0:black" \
  -c:v libx264 -preset medium -crf 20 -pix_fmt yuv420p \
  -an

# 2. short.mkv — below the duration floor (MIN_ENCODE_SECONDS = 90).
gen "short.mkv" \
  -f lavfi -i "testsrc=size=1920x1080:rate=30:duration=60" \
  -f lavfi -i "sine=frequency=440:duration=60" \
  -map 0:v -map 1:a \
  -c:v libx264 -preset medium -crf 28 -pix_fmt yuv420p \
  -c:a aac -b:a 96k

# 3. small-720p.mkv — below the 1080p class (neither width >= 1920 nor
#    height >= 1080), long enough to pass the duration gate.
gen "small-720p.mkv" \
  -f lavfi -i "testsrc=size=1280x720:rate=30:duration=120" \
  -f lavfi -i "sine=frequency=440:duration=120" \
  -map 0:v -map 1:a \
  -c:v libx264 -preset medium -crf 28 -pix_fmt yuv420p \
  -c:a aac -b:a 96k

# 4. old-codec.mkv — outside the codec whitelist (mpeg2video), 1080p at a
#    modest bitrate so the file stays small.
gen "old-codec.mkv" \
  -f lavfi -i "testsrc=size=1920x1080:rate=30:duration=120" \
  -f lavfi -i "sine=frequency=440:duration=120" \
  -map 0:v -map 1:a \
  -c:v mpeg2video -b:v 1200k -pix_fmt yuv420p \
  -c:a mp2 -b:a 96k

# 5. tiny-size.mkv — 1080p but nearly empty (near-black): a few hundred KB,
#    for exercising an explicit min_source_size_gb floor. No audio track
#    (issue #778): the 64 kbit/s tone was 76 % of this tiny file's bytes
#    (measured split: 309,916 video + 968,305 copied of 1,278,221), which put
#    the corrected whole-file size gate under the default 15 % minimum.
gen "tiny-size.mkv" \
  -f lavfi -i "color=c=black:s=1920x1080:rate=30:duration=120" \
  -c:v libx264 -preset medium -crf 34 -pix_fmt yuv420p \
  -an

echo "done: $TARGET"
ls -la "$TARGET"
