# Sourced by the sweep's shell scripts: where the repository and the sweep's
# workspace are. The workspace lives under test_media/ because that folder is
# gitignored and sits on the repository's own volume - large evidence never
# goes to the system temp directory or the home directory.
# cd first: git refuses to run at all when the caller's working directory has
# been deleted (a removed scratch folder), even with -C
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && git rev-parse --show-toplevel)" || {
    echo "readiness-sweep: not inside the ShrinkRay repository" >&2
    exit 2
}
SWEEP_ROOT="$REPO/test_media/_sweep"
LABEL="shrinkray.sweep=1"

# Prints the current sweep's workspace: $SWEEP when set, otherwise the one
# `preflight.sh --new` recorded. Shell variables do not survive between an
# agent's tool calls, so the pointer file is the durable handle.
sweep_dir() {
    if [ -n "${SWEEP:-}" ]; then
        printf '%s\n' "$SWEEP"
    elif [ -f "$SWEEP_ROOT/CURRENT" ]; then
        printf '%s/%s\n' "$SWEEP_ROOT" "$(cat "$SWEEP_ROOT/CURRENT")"
    else
        echo "readiness-sweep: no workspace yet - run scripts/preflight.sh --new" >&2
        return 1
    fi
}

have() { command -v "$1" >/dev/null 2>&1; }

# Minutes since anything in workspace $1 was written.
workspace_idle_minutes() {
    local newest
    newest="$(find "$SWEEP_ROOT/$1" -printf '%T@\n' 2>/dev/null | sort -n | tail -1)"
    echo $(( ($(date +%s) - ${newest%.*}) / 60 ))
}

# Whether workspace $1 may belong to a sweep still going on: while any of its
# containers exists (a killed instance is a stopped one, so not only running
# ones), or, with no report yet, while anything in it was written in the last
# two hours - a sweep is busy without containers too (before its first up,
# staging, snapshots, drafts).
workspace_in_use() {
    [ -n "$(docker ps -a --filter "label=$LABEL" --filter "label=shrinkray.sweep.workspace=$1" -q 2>/dev/null)" ] ||
        { [ ! -f "$SWEEP_ROOT/$1/report.md" ] && [ "$(workspace_idle_minutes "$1")" -lt 120 ]; }
}

# With two sweeps on the machine, a call that lost its SWEEP= prefix resolves
# to CURRENT - perhaps the other sweep's workspace (preflight.sh --new leaves
# CURRENT alone while that one is in use) - and would write into it. So while
# any other workspace may be in use, a script that resolves the workspace
# acts only with an explicit SWEEP. Python scripts run this file with "guard".
guard_other_sweeps() {
    [ -z "${SWEEP:-}" ] || return 0
    local resolved others="" folder ws
    resolved="$(basename "$(sweep_dir)")" || return 1
    for folder in "$SWEEP_ROOT"/*/; do
        [ -d "$folder" ] || continue
        ws="$(basename "$folder")"
        if [ "$ws" != "$resolved" ] && workspace_in_use "$ws"; then others+="$ws "; fi
    done
    [ -z "$others" ] || {
        echo "readiness-sweep: another sweep may be in progress ($others): call with SWEEP='<your workspace>' so this cannot act on theirs" >&2
        return 2
    }
}

if [ "${BASH_SOURCE[0]}" = "$0" ] && [ "${1:-}" = guard ]; then
    guard_other_sweeps
fi
