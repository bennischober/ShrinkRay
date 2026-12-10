#!/usr/bin/env bash
# Facts a sweep needs before it starts: what is under test, which tools exist,
# how much room there is, what media is on hand. Prints only; with --new it
# also creates the sweep's workspace and records it as the current one.
#
# Usage: preflight.sh [--new]
set -uo pipefail
case "${1:-}" in -h | --help) awk 'NR > 1 && !/^#/ { exit } NR > 1 { sub(/^# ?/, ""); print }' "$0"; exit 0 ;; esac
. "$(dirname "$0")/lib.sh"
cd "$REPO" || exit 2

section() { printf '\n== %s\n' "$1"; }
row() { printf '  %-22s %s\n' "$1" "$2"; }

section "Build under test"
sha="$(git rev-parse --short HEAD)"
row "HEAD" "$sha on $(git rev-parse --abbrev-ref HEAD), committed $(git log -1 --format=%cI)"
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    row "working tree" "TRACKED FILES ARE MODIFIED - the sweep would test code no commit names"
else
    row "working tree" "clean (tracked files)"
fi
if git rev-parse -q --verify origin/main >/dev/null; then
    row "origin/main" "$(git rev-parse --short origin/main) as of the last fetch; HEAD is $(git rev-list --count HEAD..origin/main) behind, $(git rev-list --count origin/main..HEAD) ahead"
fi
tag="$(git describe --tags --abbrev=0 2>/dev/null || true)"
[ -n "$tag" ] && row "latest tag" "$tag; HEAD is $(git rev-list --count "$tag"..HEAD) commits newer than the last release"

section "Tools"
if have ffmpeg; then
    row "ffmpeg" "$(ffmpeg -hide_banner -version 2>/dev/null | head -1 | cut -c1-70)"
    # captured first: under pipefail, grep -q closing the pipe early fails the test
    filters="$(ffmpeg -hide_banner -filters 2>/dev/null)"
    if grep -q ' libvmaf ' <<<"$filters"; then
        row "  libvmaf" "yes"
    else
        row "  libvmaf" "NO - no independent VMAF check and no native plan/encode"
    fi
else
    row "ffmpeg" "MISSING natively (a container still has its own)"
fi
for tool in ffprobe HandBrakeCLI uv node tmux gh docker; do
    if have "$tool"; then row "$tool" "yes"; else row "$tool" "MISSING"; fi
done
have HandBrakeCLI || row "  note" "without a native HandBrakeCLI, plan and encode run only in a container"
if [ -d ui/node_modules/@playwright/test ]; then
    row "playwright" "installed in ui/ (browsers: $(ls "${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}" 2>/dev/null | grep -c chromium) chromium builds)"
else
    row "playwright" "MISSING - run 'npm ci' in ui/ (dashboard capture needs it)"
fi
[ -d ui/node_modules/@axe-core/playwright ] || row "axe" "MISSING - capture runs without the accessibility scan"
if have gh; then
    if gh auth status >/dev/null 2>&1; then row "gh auth" "ok"; else row "gh auth" "NOT LOGGED IN - issues can only be drafted"; fi
fi

section "Room"
df -h "$REPO" "${TMPDIR:-/tmp}" "$HOME" 2>/dev/null | awk 'NR==1 || !seen[$0]++' | sed 's/^/  /'
if grep -qi microsoft /proc/version 2>/dev/null; then
    echo "  WSL: the free space shown for / is the virtual disk's own limit, not the"
    echo "  Windows drive that holds it. The drive that matters:"
    df -h /mnt/c 2>/dev/null | tail -1 | sed 's/^/  /'
fi
row "rule" "large files go under test_media/_sweep/ only (the repository's volume)"

section "Docker"
if have docker && docker info >/dev/null 2>&1; then
    docker system df 2>/dev/null | sed 's/^/  /'
    echo "  shrinkray images (newest first):"
    docker images --format '{{.Repository}}:{{.Tag}}\t{{.CreatedSince}}\t{{.Size}}' 2>/dev/null |
        grep -i shrinkray | sed 's/^/    /' || echo "    none"
    echo "  sweep instances already running:"
    docker ps -a --filter "label=$LABEL" --format '    {{.Names}}\t{{.Status}}\t{{.Ports}}' 2>/dev/null
else
    row "docker" "daemon not reachable - no resident-mode, dashboard or container checks"
fi

section "Media on hand"
synthetic="$REPO/test_media/synthetic"
if [ -d "$synthetic" ]; then
    row "synthetic fixtures" "$(find "$synthetic" -maxdepth 1 -type f | wc -l) files in test_media/synthetic ($(ls "$synthetic" | tr '\n' ' '))"
else
    row "synthetic fixtures" "none - tools/generate-test-media.sh makes them (a few MB each)"
fi
# Real media is counted and sized, never named: this output gets pasted.
# Anywhere below test_media, except the sweep's own workspaces, the synthetic
# fixtures and other generated folders (a leading underscore): a library kept
# folder-per-title is the layout the product is made for.
real="$(find "$REPO/test_media" \( -name synthetic -o -name '_*' \) -prune -o -type f \
    \( -iname '*.mkv' -o -iname '*.mp4' -o -iname '*.m4v' -o -iname '*.mov' -o -iname '*.ts' -o -iname '*.m2ts' -o -iname '*.webm' -o -iname '*.avi' \) \
    -printf '%s\n' 2>/dev/null | sort -n)"
if [ -n "$real" ]; then
    row "real media" "$(printf '%s\n' "$real" | wc -l) files under test_media/, sizes in GiB: $(printf '%s\n' "$real" | awk '{printf "%.1f ", $1/1073741824}')"
else
    row "real media" "none - the real-content checks cannot run; say so in the report"
fi

section "Workspace"
# Which workspaces exist and what state each is in: a sweep still running
# beside this one must not be mistaken for an earlier, finished one.
running_in() { docker ps --filter "label=$LABEL" --filter "label=shrinkray.sweep.workspace=$1" -q 2>/dev/null | wc -l; }
# minutes since anything in a workspace was written (a sweep can be busy
# without a container: fetching issues, staging, writing drafts)
idle_minutes() {
    local newest
    newest="$(find "$SWEEP_ROOT/$1" -printf '%T@\n' 2>/dev/null | sort -n | tail -1)"
    echo $(( ($(date +%s) - ${newest%.*}) / 60 ))
}
in_use() { [ "$(running_in "$1")" -gt 0 ] || { [ ! -f "$SWEEP_ROOT/$1/report.md" ] && [ "$(idle_minutes "$1")" -lt 120 ]; }; }
for folder in "$SWEEP_ROOT"/*/; do
    [ -d "$folder" ] || continue
    ws="$(basename "$folder")"
    live="$(running_in "$ws")"
    idle="$(idle_minutes "$ws")"
    if [ "$live" -gt 0 ]; then state="IN PROGRESS ($live container(s) running) - another sweep, leave it alone"
    elif [ -f "$folder/report.md" ]; then state="finished: read its ledger's not-covered rows first"
    elif [ "$idle" -lt 120 ]; then state="PROBABLY IN PROGRESS (written $idle min ago, no report) - leave it alone"
    elif [ -f "$folder/ledger.md" ]; then state="unfinished, idle $((idle / 60)) h: its ledger says how far it got"
    else state="abandoned (idle $((idle / 60)) h, no ledger)"
    fi
    row "  $ws" "$state"
done
current=""
[ -f "$SWEEP_ROOT/CURRENT" ] && current="$(cat "$SWEEP_ROOT/CURRENT")"
if [ "${1:-}" = "--new" ]; then
    name="$(date +%F)-$sha"
    n=1
    while [ -e "$SWEEP_ROOT/$name" ]; do n=$((n + 1)); name="$(date +%F)-$sha-$n"; done
    mkdir -p "$SWEEP_ROOT/$name"/{evidence,drafts,instances,media,regressions}
    row "created" "test_media/_sweep/$name"
    # CURRENT is how the scripts find the workspace when $SWEEP is not set. It
    # is repointed only when no other sweep is using it: a second sweep that
    # repointed it would send the first one's commands to the wrong instances.
    if [ -n "$current" ] && [ "$current" != "$name" ] && [ -d "$SWEEP_ROOT/$current" ] && in_use "$current"; then
        row "CURRENT" "left on $current, which looks in progress"
        echo
        echo "  Another sweep is running. Prefix EVERY script call of this sweep with:"
        echo "    SWEEP='$SWEEP_ROOT/$name'"
    else
        printf '%s\n' "$name" >"$SWEEP_ROOT/CURRENT"
        row "CURRENT" "now $name (the scripts find it without \$SWEEP)"
    fi
else
    row "current" "${current:-none - run with --new to create one}"
fi
