#!/usr/bin/env bash
# Builds the sweep's library: one small file per verdict the product can reach,
# plus the awkward cases, plus (on request) copies of real films under neutral
# names. Everything lands in the sweep's workspace on the repository's volume;
# the synthetic part is well under 200 MB.
#
# Usage: stage_library.sh [--dest DIR] [--long-minutes N] [--many N]
#                         [--hostile-names] [--fresh]
#        stage_library.sh --real FILE [--real FILE]... --dest DIR [--fresh]
#        stage_library.sh --help
#
# It starts generating as soon as it is called; --help only prints this.
#
#   --dest DIR         default <workspace>/media
#   --long-minutes N   length of the slow-encode fixture (default 20; 0 = none)
#   --many N           N extra titles as hard links of a gate-skipped fixture, in
#                      a folder-per-title layout: a large library for the scan,
#                      the lists and the job history at no cost in space
#   --hostile-names    also create names that try to break argument handling
#   --fresh            leave modification times as they are. By default files
#                      are backdated an hour, because the product treats a file
#                      written in the last minute as still arriving and waits.
#   --real FILE        copy a real film as DIR/real/film-<n>/film-<n>.<ext>, and
#                      nothing else: no fixtures beside it (they would queue
#                      ahead of a film whose timing is measured), no host
#                      ffmpeg needed. DIR is given and is not the pristine
#                      <workspace>/media, which every instance copies again;
#                      make it one instance's own library (<workspace>/media-
#                      <name>) and use it directly. A copy, never a link: a
#                      defect that wrote into a source in place would reach the
#                      original through a hard link. The neutral name keeps
#                      the film's title out of every log, capture and draft.
#
# Why these recipes: the encode decision measures VMAF, and synthetic noise or
# fine test patterns top out far below the target at any CRF (they are skipped
# as "target unreachable" - measured, not a defect). Slowly scrolling colour
# bars are the cheapest content found that passes every gate, gets a real
# multi-probe CRF search and ends in an encode.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

dest="" long_minutes=20 many=0 hostile=0 fresh=0 real=()
while [ $# -gt 0 ]; do
    case "$1" in
        -h | --help) awk 'NR > 1 && !/^#/ { exit } NR > 1 { sub(/^# ?/, ""); print }' "$0"; exit 0 ;;
        --dest) dest="$2"; shift 2 ;;
        --long-minutes) long_minutes="$2"; shift 2 ;;
        --many) many="$2"; shift 2 ;;
        --hostile-names) hostile=1; shift ;;
        --fresh) fresh=1; shift ;;
        --real) real+=("$2"); shift 2 ;;
        *) echo "unknown option '$1'" >&2; exit 2 ;;
    esac
done
guard_other_sweeps || exit 2
pristine="$(sweep_dir)/media"
if [ ${#real[@]} -gt 0 ]; then
    [ -n "$dest" ] || { echo "--real needs --dest <workspace>/media-<name>: one instance's own library" >&2; exit 2; }
    # in it or anywhere below it, as instance.sh's own rule reads
    case "$(realpath -m "$dest")/" in
        "$(realpath -m "$pristine")"/*)
            echo "--real never goes into the pristine library or below it: every instance would copy the films again" >&2
            exit 2
            ;;
    esac
fi
[ -n "$dest" ] || dest="$pristine"
# Confined to the workspace: the script writes fixtures beside whatever is
# there and backdates every file under --dest, so pointing it at a folder of
# real films would touch files the sweep did not create.
workspace="$(cd "$(sweep_dir)" && pwd -P)"
case "$(realpath -m "$dest")/" in
    "$workspace"/?*) ;;
    *) echo "--dest must be inside the sweep's workspace ($workspace)" >&2; exit 2 ;;
esac
mkdir -p "$dest"
dest="$(cd "$dest" && pwd -P)"
# beside the library, not in it: a leftover must not be scanned as media
parts="$(mktemp -d "$(dirname "$dest")/.stage-parts.XXXXXX")"
trap 'rm -rf "$parts"' EXIT

copy_real() {
    local index=0 source size free extension target
    for source in "${real[@]}"; do
        index=$((index + 1))
        [ -f "$source" ] || { echo "--real: '$source' is not a file" >&2; exit 2; }
        size="$(stat -c %s "$source")"
        free="$(df --output=avail -B1 "$dest" | tail -1)"
        # the copy, the encode's output and its staging file can all exist at once
        if [ "$free" -lt $((size * 5 / 2)) ]; then
            echo "--real: not enough room for film $index: $((size / 1073741824)) GiB needs $((size * 5 / 2 / 1073741824)) GiB free, $((free / 1073741824)) GiB are" >&2
            exit 1
        fi
        extension="${source##*.}"
        target="$dest/real/film-$index/film-$index.$extension"
        mkdir -p "$(dirname "$target")"
        # copied beside the library and moved in when complete, like every
        # fixture: an interrupted copy must not stay as a finished film
        if [ ! -f "$target" ]; then
            cp "$source" "$parts/film-$index.partial"
            mv "$parts/film-$index.partial" "$target"
        fi
        [ "$(stat -c %s "$target")" = "$size" ] || { echo "--real: the copy of film $index is not the source's size" >&2; exit 1; }
    done
}

if [ ${#real[@]} -gt 0 ]; then
    copy_real
    [ "$fresh" = 1 ] || find "$dest/real" -type f -exec touch -d '1 hour ago' {} +
    echo "staged ${#real[@]} real film(s) under $dest/real, nothing else"
    exit 0
fi

have ffmpeg || { echo "ffmpeg is needed to generate the fixtures" >&2; exit 2; }
encoders="$(ffmpeg -hide_banner -encoders 2>/dev/null)"
for encoder in libx264 libx265 libsvtav1; do
    grep -q " $encoder " <<<"$encoders" || { echo "this ffmpeg has no $encoder: generate the fixtures where one does" >&2; exit 2; }
done

# SVT_LOG=1: the AV1 encoder prints its configuration past ffmpeg's log level
ff() { SVT_LOG=1 ffmpeg -hide_banner -loglevel error -nostdin -y "$@"; }
tone() { printf -- '-f lavfi -i sine=frequency=%s:sample_rate=48000' "$1"; }
make() { # make <relative path> <ffmpeg args...>; skips a file that exists
    local out="$dest/$1"; shift
    mkdir -p "$(dirname "$out")"
    [ -f "$out" ] && return 0
    # written beside the library and moved in when complete: an interrupted run
    # must not leave a partial file that the next run would keep as finished
    local partial="$parts/partial-$(basename "$out")"
    ff "$@" "$partial"
    mv "$partial" "$out"
}
BARS="smptehdbars=size=1920x800:rate=24,scroll=horizontal=0.002,pad=1920:1080:0:140:black"
FULL="smptehdbars=size=1920x1080:rate=24,scroll=horizontal=0.002"

# The gate fixtures the repository itself documents, generated fresh so that a
# stale copy from an older generator cannot pass for today's. The generator
# writes straight to its final names, so it writes beside the library and the
# finished set is moved in: an interrupted run leaves no truncated fixture.
"$REPO/tools/generate-test-media.sh" "$parts/gates" >/dev/null
mkdir -p "$dest/gates"
for fixture in "$parts/gates"/*; do mv -f "$fixture" "$dest/gates/"; done

# Parts for the multi-track fixture.
printf '1\n00:00:01,000 --> 00:00:04,000\nErste Zeile\n\n2\n00:00:10,000 --> 00:00:14,000\nZweite Zeile\n' >"$parts/de.srt"
printf '1\n00:00:01,000 --> 00:00:04,000\nFirst line\n' >"$parts/en.srt"
printf ';FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1\nSTART=0\nEND=40\ntitle=One\n[CHAPTER]\nTIMEBASE=1/1\nSTART=40\nEND=100\ntitle=Two\n' >"$parts/chapters.txt"
ff -f lavfi -i "color=c=teal:size=600x900" -frames:v 1 "$parts/cover.png"

# 1. The file that gets encoded: letterboxed, two audio languages, two
#    subtitles, chapters and an attachment - everything a re-encode must keep.
#    The audio bitrates are kept modest because the size gate judges the whole
#    file (issue #778): at 384k + 128k the copied streams were 77 % of the
#    bytes and the corrected prediction fell below the default 15 % saving;
#    at 192k + 64k the video is 37 % of the file, so its saving clears the gate.
# shellcheck disable=SC2046
make "encodes/tracks/tracks.mkv" -f lavfi -i "$BARS" $(tone 440) $(tone 660) -i "$parts/de.srt" -i "$parts/en.srt" -i "$parts/chapters.txt" \
    -t 100 -map 0:v -map 1:a -map 2:a -map 3:s -map 4:s -map_chapters 5 \
    -c:v libx264 -preset medium -crf 14 -pix_fmt yuv420p -c:a:0 ac3 -b:a:0 192k -c:a:1 aac -b:a:1 64k -c:s srt \
    -metadata:s:a:0 language=deu -metadata:s:a:1 language=eng -metadata:s:s:0 language=deu -metadata:s:s:1 language=eng \
    -attach "$parts/cover.png" -metadata:s:t:0 mimetype=image/png -metadata:s:t:0 filename=cover.png

# 2. The slow one: long enough to watch every stage, to capture the dashboard
#    mid-encode and to interrupt. Costs minutes of CPU, not disk.
if [ "$long_minutes" -gt 0 ]; then
    # shellcheck disable=SC2046
    make "encodes/long/long.mkv" -f lavfi -i "$BARS" $(tone 440) -t $((long_minutes * 60)) \
        -c:v libx264 -preset medium -crf 14 -pix_fmt yuv420p -c:a aac -b:a 128k
fi

# 3. 10-bit SDR: eligible, and the output must stay 10-bit.
# shellcheck disable=SC2046
make "encodes/ten-bit/ten-bit.mkv" -f lavfi -i "$FULL" $(tone 440) -t 100 \
    -c:v libx265 -preset fast -crf 12 -pix_fmt yuv420p10le -x265-params log-level=error -c:a aac -b:a 128k

# 4. HDR-tagged: skipped as "hdr not supported".
# shellcheck disable=SC2046
make "skips/hdr/hdr-tagged.mkv" -f lavfi -i "$FULL" $(tone 440) -t 100 \
    -c:v libx265 -preset fast -crf 16 -pix_fmt yuv420p10le \
    -color_primaries bt2020 -color_trc smpte2084 -colorspace bt2020nc \
    -x265-params "log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc" -c:a aac -b:a 128k

# 5. Already AV1: never a source.
# shellcheck disable=SC2046
make "skips/av1/already-av1.mkv" -f lavfi -i "$FULL" $(tone 440) -t 100 \
    -c:v libsvtav1 -preset 10 -crf 30 -pix_fmt yuv420p -c:a aac -b:a 128k

# 6. Incompressible grain: passes the gates, the search cannot reach the target.
# shellcheck disable=SC2046
make "skips/grain/grain.mkv" -f lavfi -i "testsrc2=size=1920x1080:rate=24,noise=alls=6:allf=t+u" $(tone 440) -t 95 \
    -c:v libx264 -preset veryfast -crf 30 -pix_fmt yuv420p -c:a aac -b:a 128k

# 7. Names: non-ASCII, spaces, punctuation, and a path near the length limits.
awkward="names/Ünïcödé & Spaces – «Größe» (2017)/Ünïcödé & Spaces – «Größe» (2017) [DE+EN] 1080p.mkv"
mkdir -p "$dest/$(dirname "$awkward")"
[ -f "$dest/$awkward" ] || cp "$dest/encodes/tracks/tracks.mkv" "$dest/$awkward"
long_name="$(printf 'a-very-long-title-%.0s' $(seq 9))"
mkdir -p "$dest/names/$long_name"
[ -f "$dest/names/$long_name/$long_name.mkv" ] || cp "$dest/gates/short.mkv" "$dest/names/$long_name/$long_name.mkv"

# 8. Not videos at all.
mkdir -p "$dest/broken"
: >"$dest/broken/zero-bytes.mkv"
[ -f "$dest/broken/not-a-video.mkv" ] || printf 'this is not a matroska file\n' >"$dest/broken/not-a-video.mkv"
[ -f "$dest/broken/truncated.mkv" ] || head -c 1000000 "$dest/encodes/tracks/tracks.mkv" >"$dest/broken/truncated.mkv"

refused=()
if [ "$hostile" = 1 ]; then
    mkdir -p "$dest/hostile"
    for name in '-leading-dash.mkv' '--help.mkv' "quote's.mkv" 'double "quote".mkv' 'semi;colon $(echo x) `tick`.mkv' 'new
line.mkv' 'trailing space .mkv' 'percent %s %n.mkv' '日本語のタイトル.mkv' 'عنوان.mkv'; do
        cp "$dest/encodes/tracks/tracks.mkv" "$dest/hostile/$name" 2>/dev/null || refused+=("$name")
    done
fi

if [ "$many" -gt 0 ]; then
    # Hard links of a fixture the gates skip instantly: N titles, no space, no probing.
    base=""
    for i in $(seq "$many"); do
        title="$(printf 'Title %05d (%d)' "$i" $((1950 + i % 75)))"
        folder="$dest/many/Shelf $((i % 12 + 1))/$title"
        mkdir -p "$folder"
        # a file takes about a thousand links on NTFS: every 900th title is a
        # real copy, and the titles after it are links to that one. On a re-run
        # the existing copy is the base again, so the links after it resume.
        if [ $(((i - 1) % 900)) = 0 ]; then
            base="$folder/$title.mkv"
            [ -f "$base" ] || cp "$dest/gates/small-720p.mkv" "$base"
        elif [ -f "$folder/$title.mkv" ]; then
            continue
        else
            ln "$base" "$folder/$title.mkv"
        fi
    done
fi


[ "$fresh" = 1 ] || find "$dest" -type f -exec touch -d '1 hour ago' {} +

cat >"$dest/EXPECTED.md" <<EOF
# What each staged file should end as

Checked against \`docs/encode-decision.md\`; where the product decides otherwise,
find out which of the two is wrong before filing.

| File | Should | Why |
|---|---|---|
| gates/bars-1080p.mkv | encode | the repository's happy-path fixture (see tools/generate-test-media.sh for the measured numbers) |
| gates/short.mkv | skip | below the duration floor |
| gates/small-720p.mkv | skip | below the 1080p class |
| gates/old-codec.mkv | skip | codec outside the source list |
| gates/tiny-size.mkv | skip only with a size floor configured | for testing eligibility.min_source_size_gb |
| encodes/tracks/tracks.mkv | encode, bars cropped to 1920x800 | 2 audio (deu ac3 192k, eng aac 64k), 2 subtitles, 2 chapters, 1 attachment must all survive |
$([ "$long_minutes" -gt 0 ] && echo "| encodes/long/long.mkv | encode, slowly ($long_minutes min of video) | the fixture for mid-encode captures and interruption probes |")
| encodes/ten-bit/ten-bit.mkv | encode, output still 10-bit | 10-bit SDR hevc |
| skips/hdr/hdr-tagged.mkv | skip: hdr not supported | PQ transfer tag |
| skips/av1/already-av1.mkv | skip: already AV1 | the output format is never a source |
| skips/grain/grain.mkv | skip: target unreachable | synthetic noise cannot reach the VMAF target at any CRF |
| names/... | the Unicode one like tracks.mkv; the long one like short.mkv | names must not change the verdict |
| broken/* | a visible, readable failure or skip - never a crash, never silence | zero bytes, text, a truncated file |
| hostile/* (if staged) | like tracks.mkv | a name must never become an option or shell text |
| many/* (if staged) | skip, instantly | below the 1080p class; they exist to make the library large |
| real/film-N (if staged) | whatever the content warrants | judge by the film's properties; compare prediction with result |

Names the filesystem refused to create: ${refused[*]:-none}

Verdicts no fixture here produces (the inventory lists every verdict string):
"output not smaller", "saving below minimum" and "below min size" need a
configuration change (a high minimum saving, a size floor above tiny-size.mkv);
"no size gain" needs content that is already efficient at the chosen CRF. The
encode fixtures keep their copied audio small because the size gate judges the
whole file (issue #778): a track-heavy file whose audio share is large can skip
as "saving below minimum" at the default 15 % even when its video alone would
save enough. A verdict that cannot be produced at all is either dead code or a
missing fixture - say which in the report.

## Working copies

This folder is the pristine library. Anything that encodes, kills or breaks
works on a copy:

    cp -a media media-<probe>

\`cp -a\` keeps the backdated modification times. A plain \`cp\` makes every
file look as if it were still being written, and the product then waits up
to ten minutes per file before touching it.

An \`encode\` of the whole folder meets broken/ first. What it does there is a
finding to record, not a reason to delete broken/; walk the rest folder by
folder.
EOF

echo "staged in $dest:"
find "$dest" -type f -not -name EXPECTED.md -not -path '*/many/*' -printf '  %10s bytes  %P\n' | sort -k3
[ "$many" -gt 0 ] && echo "  plus $many hard-linked titles under many/"
[ ${#refused[@]} -gt 0 ] && echo "names the filesystem refused: ${refused[*]}"
echo "expected verdicts: $dest/EXPECTED.md"
du -sh "$dest" | sed 's/^/total: /'
