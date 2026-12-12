#!/usr/bin/env bash
# Throwaway ShrinkRay containers for the sweep. Every container it starts -
# including the short helper runs that read an image's packages - is named
# shrinkray-sweep-<workspace>-<name> and labelled with shrinkray.sweep=1 and
# the workspace's name, and every subcommand looks containers up by all three.
# So nothing here can stop, kill or remove a container this sweep did not
# start: not the operator's, and not a second sweep's running beside it. Each
# instance keeps its data, scratch and output folders under the sweep's
# workspace, published on 127.0.0.1 only.
#
# Usage:
#   instance.sh up   NAME --image IMG --media DIR [--mount-src [--accept-drift]] [--ro-media]
#                    [--port N] [--scratch-tmpfs SIZE] [--env K=V]... [--volume SPEC]... [--docker-arg ARG]...
#                    [-- COMMAND...]          resident instance, detached
#   instance.sh run  NAME --image IMG --media DIR [--mount-src [--accept-drift]]
#                    [--ro-media] [--data] [--env K=V]... [--volume SPEC]...
#                    [--docker-arg ARG]... -- SHRINKRAY_ARGS... (the entrypoint is shrinkray)
#                                             one-shot CLI in the foreground;
#                                             exits with the command's code. The
#                                             command runs in an empty working
#                                             directory, instances/NAME/cwd, so
#                                             whatever it writes there stays
#                                             visible. /data is the instance's
#                                             data folder with --data, otherwise
#                                             a new empty folder per run
#                                             (instances/NAME/data-unasked.*),
#                                             listed afterwards. Runs may share a
#                                             NAME (same library and image); up
#                                             never reuses one.
#   instance.sh ls                            the sweep's containers
#   instance.sh url|token|dir NAME            base URL, dashboard token, instance folder
#   instance.sh logs NAME [docker-logs args]
#   instance.sh exec NAME [--tty] -- COMMAND... run inside the container
#   instance.sh name NAME                     the container's name (unique per
#                                             workspace; use it for tmux too)
#   instance.sh truth NAME LABEL [--media DIR] on-disk + database snapshot of NAME's
#                                             library, taken inside the container
#                                             when it runs (same view of the files
#                                             and the live database), otherwise from
#                                             the host - also for a one-shot NAME.
#                                             --media names the library before
#                                             NAME's first run (a "before" snapshot);
#                                             a --media other than NAME's library is refused
#   instance.sh kill NAME                     SIGKILL (the interruption probe)
#   instance.sh start NAME                    start it again after a kill or stop
#   instance.sh down NAME | --all WORKSPACE   graceful stop, remove the container;
#                                             the instance folder stays as evidence.
#                                             --all means this workspace's instances:
#                                             another sweep's are left running
#
# --media is required, and the pristine staged library (<workspace>/media) is
# refused unless --ro-media: every instance works on its own cp -a copy.
#
# A snapshot label is written once: truth refuses to replace NAME-LABEL.json,
# because a "before" retaken later is no longer a before.
#
# --mount-src runs HEAD's source inside an older image by bind-mounting src/,
# ui/dist, tools/, the entrypoint and the seed config over the image's copies
# (the image installs the package editable). It refuses when a package the
# image has installed is not the version HEAD's lock file pins, and lists the
# differences; --accept-drift goes ahead anyway and writes them into the
# instance's meta file, from where the report has to quote them. What it can
# never bring up to date is the image itself: the Dockerfile, the base system
# and the ffmpeg / HandBrake binaries are the image's - the report must say so.
# A freshly built image is the faithful subject; this is the fallback when
# there is no room or no consent to build one.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

die() { echo "instance.sh: $*" >&2; exit 2; }
workspace_name() { basename "$(sweep_dir)"; }
workspace_label() { printf 'shrinkray.sweep.workspace=%s\n' "$(workspace_name)"; }
container_name() { printf 'shrinkray-sweep-%s-%s\n' "$(workspace_name)" "$1"; }
helper_run() { # a short labelled container that reads something from an image
    docker run --rm --label "$LABEL" --label "$(workspace_label)" \
        --name "$(container_name "helper-$$-$RANDOM")" "$@"
}

# The container id, only if it is one of ours: name, sweep label AND this
# workspace's label.
container_id() {
    docker ps -a --filter "name=^$(container_name "$1")\$" --filter "label=$LABEL" \
        --filter "label=$(workspace_label)" --format '{{.ID}}'
}
require_container() {
    local id
    id="$(container_id "$1")"
    [ -n "$id" ] || die "no sweep container named '$1' (see: instance.sh ls)"
    printf '%s\n' "$id"
}
instance_dir() { printf '%s/instances/%s\n' "$(sweep_dir)" "$1"; }

free_port() {
    local taken folder ws
    taken="$(docker ps --format '{{.Ports}}' | grep -oE ':[0-9]+->' | tr -d ':->' | sort -u | tr '\n' ' ')"
    # a killed or stopped sweep instance shows no ports but gets its own back
    # on start: every sweep's recorded port counts while its container exists
    for folder in "$SWEEP_ROOT"/*/instances/*/; do
        [ -f "$folder/port" ] || continue
        ws="$(basename "$(dirname "$(dirname "$folder")")")"
        docker ps -aq --filter "name=^shrinkray-sweep-$ws-$(basename "$folder")\$" | grep -q . &&
            taken="$taken $(cat "$folder/port")"
    done
    python3 - "$taken" <<'PY'
import socket
import sys

taken = set(sys.argv[1].split())
for port in range(8431, 8500):
    if str(port) in taken:
        continue
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            continue
    print(port)
    break
PY
}

# Refuses a --mount-src that would lie about what is under test. Sets $drift to
# the runtime packages whose installed version is not the one HEAD pins.
check_mount_src() {
    local image="$1" built newest cache
    # The comparison costs a container start; an image's packages never change,
    # so it is done once per image and workspace.
    cache="$(sweep_dir)/instances/.drift-$(docker image inspect "$image" --format '{{.Id}}' | cut -c8-19)"
    if [ -f "$cache" ]; then
        drift="$(cat "$cache")"
    else
    drift="$(
        python3 - <(cd "$REPO" && uv export --frozen --no-dev --no-emit-project --no-hashes --quiet) \
            <(helper_run --entrypoint uv "$image" pip freeze --python /app/.venv/bin/python 2>/dev/null) <<'PY'
import re
import sys

def pins(path):
    found = {}
    for line in open(path):
        match = re.match(r"^([A-Za-z0-9._-]+)==([^\s;]+)(\s*;.*)?$", line.strip())
        if match:
            found[match.group(1).lower().replace("_", "-")] = (match.group(2), bool(match.group(3)))
    return found

wanted, installed = pins(sys.argv[1]), pins(sys.argv[2])
if not wanted or not installed:
    print("could-not-compare")
for name, (version, conditional) in sorted(wanted.items()):
    have = installed.get(name)
    if have is None and not conditional:
        print(f"{name}:missing->{version}")
    elif have is not None and have[0] != version:
        print(f"{name}:{have[0]}->{version}")
PY
    )"
    drift="$(printf '%s' "$drift" | tr '\n' ' ')"
    mkdir -p "$(dirname "$cache")"
    printf '%s' "$drift" >"$cache"
    fi
    if [ -n "$drift" ] && [ "$accept_drift" != 1 ]; then
        die "the packages installed in $image are not the ones HEAD pins: $drift
Running HEAD's source on them tests a mix nobody ships. Build an image from HEAD (ask first if room is tight), or pass --accept-drift and carry this list into the report."
    fi
    # said once per workspace and image; the meta file of every instance keeps it
    if [ -n "$drift" ] && [ ! -f "$cache.warned" ]; then
        echo "WARNING: dependency drift accepted, the report must name it: $drift" >&2
        : >"$cache.warned"
    fi
    [ -f "$REPO/ui/dist/index.html" ] || die "ui/dist is not built: run 'npm ci && npm run build' in ui/"
    # ui/dist is not tracked, so nothing records which tree it was built from.
    # It counts as HEAD's dashboard only when ui/ has no uncommitted change and
    # the build is newer than both the last commit touching ui/ and the last
    # time HEAD moved (a checkout or merge): a dist built on another branch
    # before switching here would otherwise pass.
    [ -z "$(git -C "$REPO" status --porcelain -- ui)" ] ||
        die "ui/ has uncommitted changes: ui/dist would not be HEAD's dashboard"
    # src/, tools/ and the config are mounted live: what the instance runs is
    # the working tree, and the meta file records it as HEAD
    [ -z "$(git -C "$REPO" status --porcelain -- src tools container-config.json)" ] ||
        die "src/, tools/ or container-config.json has uncommitted changes: the instance would run code no commit names"
    built="$(stat -c %Y "$REPO/ui/dist/index.html")"
    newest="$(git -C "$REPO" log -1 --format=%ct -- ui)"
    moved="$(git -C "$REPO" reflog -1 --date=unix --format=%gd HEAD 2>/dev/null | tr -dc 0-9)"
    [ "$built" -ge "$newest" ] && [ "$built" -ge "${moved:-0}" ] ||
        die "ui/dist was built before HEAD's dashboard was checked out: run 'npm ci && npm run build' in ui/"
}

# An instance name stands for one library, one image and one data folder.
# Reusing it would start "fresh" on an earlier database and token, overwrite
# the meta file the report quotes, or file two libraries under one name.
check_reuse() { # check_reuse NAME up|run
    local meta recorded_media recorded_image
    meta="$(instance_dir "$1")/meta"
    [ -f "$meta" ] || return 0
    recorded_media="$(sed -n 's/^media=//p' "$meta")"
    recorded_image="$(sed -n 's/^image_id=//p' "$meta")"
    [ -z "$recorded_media" ] || [ "$recorded_media" = "$media" ] ||
        die "'$1' works on '$recorded_media', not '$media': use a new instance name"
    if [ -n "$recorded_image" ]; then
        [ "$2" = run ] || die "'$1' was started before and its folder is kept as evidence: use a new instance name"
        # runs share a NAME only with runs of the same image and mounts; the
        # first run's meta stays as it is (record_meta skips it)
        [ "$(sed -n 's/^kind=//p' "$meta")" = run ] ||
            die "'$1' is a resident instance: a one-shot run needs its own name"
        [ "$recorded_image" = "$(docker image inspect "$image" --format '{{.Id}}')" ] &&
            [ "$(sed -n 's/^mount_src=//p' "$meta")" = "$mount_src" ] ||
            die "'$1' ran on another image or with other mounts: use a new instance name"
    fi
}

# Fills the docker-run argument array shared by `up` and `run`.
parse_common() {
    image="" mount_src=0 accept_drift=0 drift="" media="" ro_media=0 port="" with_data=0 scratch_size=""
    docker_args=() command=()
    while [ $# -gt 0 ]; do
        case "$1" in
            --image) image="$2"; shift 2 ;;
            --mount-src) mount_src=1; shift ;;
            --accept-drift) accept_drift=1; shift ;;
            --media) media="$2"; shift 2 ;;
            --ro-media) ro_media=1; shift ;;
            --port) port="$2"; shift 2 ;;
            --data) with_data=1; shift ;;
            --scratch-tmpfs) scratch_size="$2"; shift 2 ;;
            --env) docker_args+=(--env "$2"); shift 2 ;;
            --volume) docker_args+=(--volume "$2"); shift 2 ;;
            --docker-arg) docker_args+=("$2"); shift 2 ;;
            --) shift; command=("$@"); break ;;
            *) die "unknown option '$1'" ;;
        esac
    done
    [ -n "$image" ] || die "--image is required (preflight.sh lists the local ones)"
    # the scratch folder is a bind mount into the instance folder, or - for
    # the full-disk probe - a small tmpfs in its place (two mounts on one
    # path are refused by Docker)
    scratch_mount=(--volume "$(instance_dir "$name")/scratch:/tmp/shrinkray")
    [ -z "$scratch_size" ] || scratch_mount=(--tmpfs "/tmp/shrinkray:size=$scratch_size")
    docker image inspect "$image" >/dev/null 2>&1 || die "image '$image' is not present locally; pulling or building one is a decision for the start of the sweep, not for this script"
    # No default library. The staged one (<workspace>/media) is the pristine
    # reference every probe copies: an instance that may write to it (the
    # resident mode encodes in place) would turn later copies into libraries
    # full of encodes and sidecars, and re-staging cannot repair existing files.
    [ -n "$media" ] || die "--media is required: work on a copy, cp -a '$(sweep_dir)/media' '$(sweep_dir)/media-<name>'"
    [ -d "$media" ] || die "media folder '$media' does not exist"
    # physical paths (-P): the bind mount follows symlinks, so the guards must
    # judge where a link leads, not where it sits
    media="$(cd "$media" && pwd -P)"
    pristine="$(cd "$(sweep_dir)" && pwd -P)/media"
    # Written to only inside a copy: <workspace>/media-<x>. Everything else is
    # read-only at most - the staged library, any folder that contains it
    # (the workspace root would expose every copy and every instance's token),
    # and anything outside the workspace, which is where real films live.
    local workspace
    workspace="$(cd "$(sweep_dir)" && pwd -P)"
    case "$pristine/" in
        "$media"/*) [ "$ro_media" = 1 ] ||
            die "'$media' is or contains the pristine staged library: copy it (cp -a '$pristine' '$workspace/media-<name>'), or pass --ro-media to only read it" ;;
    esac
    case "$media/" in
        "$workspace"/media-?*/*) ;;
        "$pristine"/*) [ "$ro_media" = 1 ] ||
            die "'$media' is inside the pristine staged library: copy it (cp -a) for this instance, or pass --ro-media to only read it" ;;
        *) [ "$ro_media" = 1 ] ||
            die "'$media' is not a library copy (<workspace>/media-<name>): only those are mounted writable; real media is only read (--ro-media), or copied in with stage_library.sh --real" ;;
    esac
    if [ "$mount_src" = 1 ]; then
        check_mount_src "$image"
        docker_args+=(
            --volume "$REPO/src:/app/src:ro"
            --volume "$REPO/ui/dist:/app/ui/dist:ro"
            --volume "$REPO/tools:/app/tools:ro"
            --volume "$REPO/tools/container-shrinkray.sh:/usr/local/bin/shrinkray:ro"
            --volume "$REPO/container-config.json:/app/config.json:ro"
        )
    fi
}

record_meta() {
    local dir="$1"
    {
        echo "image=$image"
        echo "image_id=$(docker image inspect "$image" --format '{{.Id}}')"
        echo "kind=$2"
        echo "mount_src=$mount_src"
        echo "dependency_drift=${drift:-none}"
        local binaries
        binaries="$(sweep_dir)/instances/.binaries-$(docker image inspect "$image" --format '{{.Id}}' | cut -c8-19)"
        # cached per image only once read: a failed read must neither end the
        # script silently halfway through this meta nor leave an empty cache
        # that every later instance would quote as the binaries' versions
        local versions
        if [ -f "$binaries" ]; then
            versions="$(cat "$binaries")"
        elif versions="$(helper_run --entrypoint sh "$image" -c \
            'ffmpeg -version | head -1 | cut -d" " -f3; HandBrakeCLI --version 2>/dev/null | head -1' | tr '\n' ' ')" &&
            [ -n "${versions// /}" ]; then
            printf '%s' "$versions" >"$binaries"
        else
            echo "instance.sh: could not read the image's ffmpeg and HandBrake versions; recorded as unknown" >&2
            versions="UNKNOWN (read failed)"
        fi
        echo "image_binaries=$versions"
        echo "head=$(git -C "$REPO" rev-parse HEAD)"
        echo "media=$media"
        echo "ro_media=$ro_media"
        echo "started=$(date -Is)"
    } >"$dir/meta"
}

subcommand="${1:-}"
[ $# -gt 0 ] && shift

# With two sweeps on the machine, a call that lost its SWEEP= prefix resolves
# to CURRENT - perhaps the other sweep - and both derive the same instance
# names. So while any other workspace may be in use - by preflight's measure,
# which also counts a sweep with no container yet or only a killed one -
# nothing here acts without an explicit SWEEP.
case "$subcommand" in "" | ls | -h | --help) guard=0 ;; *) guard=1 ;; esac
[ "$guard" = 0 ] || guard_other_sweeps || exit 2

case "$subcommand" in
    up)
        name="${1:?instance name}"; shift
        [ -z "$(container_id "$name")" ] || die "'$name' already exists: instance.sh down $name first"
        parse_common "$@"
        check_reuse "$name" up
        dir="$(instance_dir "$name")"
        mkdir -p "$dir"/{data,scratch,output}
        [ -n "$port" ] || port="$(free_port)"
        [ -n "$port" ] || die "no free port between 8431 and 8499"
        record_meta "$dir" up
        echo "$port" >"$dir/port"
        media_spec="$media:/media"
        [ "$ro_media" = 1 ] && media_spec="$media_spec:ro"
        # the entrypoint runs as PUID/PGID (default 1000): the sweeping user's
        # ids, so the library copy is writable and the 0600 token readable
        docker run --detach --name "$(container_name "$name")" --label "$LABEL" --label "$(workspace_label)" \
            --env "PUID=$(id -u)" --env "PGID=$(id -g)" \
            --publish "127.0.0.1:$port:8420" --stop-timeout 120 \
            --volume "$media_spec" --volume "$dir/data:/data" \
            "${scratch_mount[@]}" --volume "$dir/output:/output" \
            "${docker_args[@]}" "$image" "${command[@]}" >/dev/null
        answered=0
        for _ in $(seq 45); do
            state="$(docker inspect --format '{{.State.Status}}' "$(container_name "$name")")"
            [ "$state" = running ] || break
            curl -fsS -o /dev/null "http://127.0.0.1:$port/" 2>/dev/null && { answered=1; break; }
            sleep 2
        done
        if [ "$answered" != 1 ]; then
            # still running but silent after 90 s is a finding too, not "up"
            echo "instance '$name' is $state and did not answer on port $port within 90 s. Its last output:"
            docker logs --tail 25 "$(container_name "$name")" 2>&1 | sed 's/^/  /'
            exit 1
        fi
        echo "up: http://127.0.0.1:$port  container $(container_name "$name")  folder $dir"
        ;;
    run)
        name="${1:?instance name}"; shift
        parse_common "$@"
        [ ${#command[@]} -gt 0 ] || die "run needs a command after --"
        check_reuse "$name" run
        dir="$(instance_dir "$name")"
        mkdir -p "$dir"/{data,scratch,output,cwd}
        grep -q '^image_id=' "$dir/meta" 2>/dev/null || record_meta "$dir" run
        media_spec="$media:/media"
        [ "$ro_media" = 1 ] && media_spec="$media_spec:ro"
        # The working directory is a mounted empty folder, so that anything a
        # command writes "here" without being asked is visible afterwards. The
        # scratch mount keeps probe samples out of Docker's own storage. The
        # instance's data folder is mounted only on request: the one-shot CLI
        # must work without a database (hard invariant 9). The image gives
        # every command a writable /data, which --rm would throw away unseen,
        # so without --data a new empty folder of the sweep's own takes
        # its place and what the command left there is printed afterwards.
        for arg in "${docker_args[@]}"; do
            case "$arg" in *:/data | *:/data:*) die "run mounts /data itself: use --data for the instance's data folder" ;; esac
        done
        if [ "$with_data" = 1 ]; then
            docker_args+=(--volume "$dir/data:/data")
        else
            # a new folder per run, never an emptied one: emptying can fail on
            # files the container's user wrote, and two runs under one NAME
            # would empty each other's /data
            unasked="$(mktemp -d "$dir/data-unasked.XXXXXX")" || die "cannot create a /data folder in $dir"
            docker_args+=(--volume "$unasked:/data")
        fi
        rc=0
        docker run --rm --name "$(container_name "$name-run-$$")" --label "$LABEL" --label "$(workspace_label)" \
            --env "PUID=$(id -u)" --env "PGID=$(id -g)" \
            --volume "$media_spec" "${scratch_mount[@]}" --volume "$dir/output:/output" \
            --volume "$dir/cwd:/work" --workdir /work "${docker_args[@]}" "$image" "${command[@]}" || rc=$?
        if [ "$with_data" != 1 ]; then
            echo "run: left in /data without --data ($unasked; config.json and an empty manual-encodes/ are by design, a metadata.db is not): $(ls -A "$unasked" | tr '\n' ' ')" >&2
        fi
        exit "$rc"
        ;;
    ls)
        # every sweep's containers, so that a second sweep on the machine is seen
        docker ps -a --filter "label=$LABEL" \
            --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}\t{{.Label "shrinkray.sweep.workspace"}}'
        ;;
    url)
        echo "http://127.0.0.1:$(cat "$(instance_dir "${1:?instance name}")/port")"
        ;;
    token)
        cat "$(instance_dir "${1:?instance name}")/data/token"
        ;;
    dir)
        instance_dir "${1:?instance name}"
        ;;
    logs)
        name="${1:?instance name}"; shift
        id="$(require_container "$name")"
        docker logs "$@" "$id"
        ;;
    exec)
        name="${1:?instance name}"; shift
        tty=()
        [ "${1:-}" = "--tty" ] && { tty=(--interactive --tty); shift; }
        [ "${1:-}" = "--" ] && shift
        id="$(require_container "$name")"
        docker exec "${tty[@]}" "$id" "$@"
        ;;
    name)
        # unique per workspace and instance: also the name for a tmux session
        container_name "${1:?instance name}"
        ;;
    truth)
        name="${1:?instance name}"; label="${2:?snapshot label}"
        given_media=""
        [ "${3:-}" = "--media" ] && given_media="$(cd "${4:?--media needs a folder}" && pwd -P)"
        out="$(sweep_dir)/evidence/truth"
        mkdir -p "$out"
        [ ! -e "$out/$name-$label.json" ] || die "$out/$name-$label.json exists: a snapshot is taken once, choose another label"
        id="$(container_id "$name")"
        recorded="$(sed -n 's/^media=//p' "$(instance_dir "$name")/meta" 2>/dev/null || true)"
        # the library is the instance's; a --media naming another one would
        # put one library's snapshot under another's label
        [ -z "$given_media" ] || [ -z "$recorded" ] || [ "$given_media" = "$recorded" ] ||
            die "'$name' works on '$recorded', not '$given_media': snapshot under a name whose library this is"
        if [ -z "$id" ] && [ ! -f "$(instance_dir "$name")/meta" ]; then
            [ -n "$given_media" ] || die "no instance named '$name' in this workspace yet: for a snapshot before its first run, add --media <its library>"
            mkdir -p "$(instance_dir "$name")"
            printf 'media=%s\n' "$given_media" >"$(instance_dir "$name")/meta"
        fi
        db_args=()
        # written aside and moved in when complete: a failed snapshot must not
        # leave a file that the write-once rule then refuses to retake
        partial="$out/.$name-$label.json.partial"
        trap 'rm -f "$partial"' EXIT
        if [ -n "$id" ] && [ "$(docker inspect --format '{{.State.Running}}' "$id")" = true ]; then
            docker exec "$id" test -f /data/metadata.db && db_args=(--db /data/metadata.db)
            docker exec -i "$id" python - snap /media "${db_args[@]}" \
                <"$(dirname "$0")/truth.py" >"$partial"
        else
            # A killed or stopped instance is snapshotted from the host: what is
            # on disk before a restart gets the chance to tidy it up is exactly
            # what an interruption probe wants to see. A one-shot NAME has no
            # container at all; its library is the one its meta file names. The
            # host's ffprobe then describes the files.
            dir="$(instance_dir "$name")"
            media="$(sed -n 's/^media=//p' "$dir/meta")"
            [ -f "$dir/data/metadata.db" ] && db_args=(--db "$dir/data/metadata.db")
            python3 "$(dirname "$0")/truth.py" snap "$media" "${db_args[@]}" >"$partial"
            echo "(no running container: snapshot taken from the host)" >&2
        fi
        mv "$partial" "$out/$name-$label.json"
        echo "$out/$name-$label.json"
        ;;
    kill)
        id="$(require_container "${1:?instance name}")"
        docker kill "$id" >/dev/null
        echo "killed $(container_name "$1") (SIGKILL) at $(date +%T)"
        ;;
    start)
        id="$(require_container "${1:?instance name}")"
        docker start "$id" >/dev/null
        echo "started $(container_name "$1") again"
        ;;
    down)
        if [ "${1:-}" = "--all" ]; then
            # The workspace is named, not inferred: a call that lost its SWEEP=
            # prefix would otherwise resolve to CURRENT - perhaps another sweep
            [ "${2:-}" = "$(workspace_name)" ] ||
                die "down --all needs this sweep's workspace name as a second argument (resolved: $(workspace_name)); take it from your ledger's Workspace line"
            ids="$(docker ps -a --filter "label=$LABEL" --filter "label=$(workspace_label)" --format '{{.ID}}')"
        else
            ids="$(require_container "${1:?instance name or --all}")"
        fi
        for id in $ids; do
            docker stop --time 120 "$id" >/dev/null 2>&1 || true
            docker rm "$id" >/dev/null
        done
        echo "removed: ${ids:-nothing to remove}"
        ;;
    -h | --help)
        awk 'NR > 1 && !/^#/ { exit } NR > 1 { sub(/^# ?/, ""); print }' "$0"
        ;;
    *)
        awk 'NR > 1 && !/^#/ { exit } NR > 1 { sub(/^# ?/, ""); print }' "$0"
        exit 2
        ;;
esac
