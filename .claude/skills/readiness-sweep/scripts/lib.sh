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
