<div align="center">

<img src="docs/shrinkray-icons/svg/shrinkray-mark.svg" alt="ShrinkRay logomark" width="96" />

# ShrinkRay

**Scan your collection — then shrink it without losing quality.**

Answers two questions per file: *is this file bigger than its quality requires?*
and *does it carry baked-in black bars?* Where a re-encode is warranted, it
re-encodes with Netflix-style, quality-measured encoding — the smallest file that
is still perceptually transparent. Where it is not, it leaves the file alone and
remembers why.

Built to run unattended on a server against a whole collection — fire and forget —
with a watchdog for new arrivals and a web dashboard for status. The CLI is a first-class
product: every capability works without the resident process, and it can be pointed at a
single file, a folder, or a glob. The target home is an **Unraid Community App**: the
dashboard to watch it, the container's console to configure it (see [Direction](#direction)).

**It shrinks files. It does not manage a library** — no renaming, moving,
organizing, matching or deduplicating. That belongs to the tooling that already
put the collection together.

[![CI](https://github.com/bennischober/ShrinkRay/actions/workflows/ci.yml/badge.svg)](https://github.com/bennischober/ShrinkRay/actions/workflows/ci.yml)
[![CodeQL](https://github.com/bennischober/ShrinkRay/actions/workflows/codeql-analysis.yml/badge.svg)](https://github.com/bennischober/ShrinkRay/actions/workflows/codeql-analysis.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://docs.astral.sh/uv/)
[![GitHub release](https://img.shields.io/github/v/release/bennischober/ShrinkRay)](https://github.com/bennischober/ShrinkRay/releases)

</div>

---

## Two ways to run it

**One-shot, from the CLI.** Point it at work and it does that work, then exits:

```bash
shrinkray encode 'media/movies/Some Film (2020).mkv'   # one file
shrinkray encode 'media/movies/'                        # a whole folder
shrinkray encode 'media/movies/*.mkv'                   # a glob
```

No database, no config, no resident process — straight to the CRF search, then the file
is re-encoded in place. The original is renamed aside and kept; nothing is deleted.

**Fire and forget, in a container.** Point it at the mounted library once and leave it.
It scans the collection into its own sqlite database, detects black bars for every file,
runs the CRF search for the ones that pass the gates, works through the backlog on its
own, and keeps a watchdog on the folder so new and changed files are picked up within
seconds. The dashboard is its status window — what is running, what was made smaller or
left alone, what is left and which originals are kept — not a control panel. Configuration and control belong to the
terminal: `shrinkray setup` (see [`setup`](#setup--configure-pause-and-resume)).

> [!IMPORTANT]
> **Both shapes run today.** `encode` takes a file, a folder or a glob, and omitting the
> output directory re-encodes **in place**: the verified output takes the source's own path
> and the original is renamed aside and kept. No database is created unless you pass `--db`.
> Naming an output directory instead writes a second copy there, mirroring the library's
> folder structure below it (`lib/A/x.mkv` lands at `out/A/x.mkv`), so same-named files
> never collide; a file already at an output path is kept, never overwritten — pass
> `--overwrite` to re-encode it. Only an output that the database (`--db`) records for the same
> file is replaced then. An AV1 file with the source's running time is most likely an earlier
> output too, but could be a library file: it is renamed aside and kept as
> `<name>.shrinkray-original`, for you to delete. Any other file stays where it is, and the
> source is skipped. An encode that lost a track or changed a subtitle track's default or
> forced flag (apart from the first subtitle track's default that an MP4/MOV-family
> container always enables) never takes the place of a file that is there, and one whose
> source changed while it ran is discarded. If something removed the source meanwhile, the encode can be
> the last copy: it is kept in the output directory as `<name>.shrinkray-kept`, for you to
> rename or delete.
> The output directory must lie outside the folder you encode: inside it, every file is
> refused, because an output could land on another source. For a pattern, that folder is the
> part before the first wildcard: `lib` for `lib/*/x.mkv`, and `/mnt` for `/mnt/Mov*/*.mkv`.
> When one folder below the output directory cannot be used, its files are reported and the
> run goes on with the others.

## What does it do?

Every run starts by **scanning** the files it was given: duration, codecs, resolution,
FPS, audio languages, HDR detection and a coarse black-bar check. With a database
(`--db`, or the resident app) the scan is cached, so an unchanged file is not probed again.
There is no separate scan command: `encode`, `plan` and the resident app scan as they go.

**`encode`** re-encodes your library with HandBrake to save disk space. Every
encode is quality-measured — there is no fixed-preset mode:

> **Fix quality, not bitrate.** For every movie, short samples are probed at
> different CRF values, each probe is scored with [VMAF](https://github.com/Netflix/vmaf)
> (Netflix's Emmy-winning perceptual quality metric), and a search finds
> the *largest* CRF (or one step below it) that still meets the required VMAF — then the movie is encoded
> once with exactly that setting.

Nothing is guessed: every decision is measured, and movies that cannot profit
(already efficient sources) are skipped — not wasted. With a database (`--db`, or
the resident app) every decision is also recorded, so it is not measured twice.

**Grainy, high-bitrate sources are typically skipped at the default 96.** On two real
1080p H.264 films (29 and 34 GiB, letterboxed, with visible film grain) the product's
CRF search reached VMAF 95.87 and 95.82 at the CRF floor of 14, so both were skipped
as `target unreachable`; the default stays 96
([#820](https://github.com/bennischober/ShrinkRay/issues/820)). A one-window check of
the first film reached VMAF 96.06 only at CRF 6, 36.0 MB against that window's 26.3 MB
of source video; whether a lower CRF floor would reach 96 on the product path was not
measured, and the 8-window sweep in
[docs/av1-encoder-rate-quality.md](docs/av1-encoder-rate-quality.md) read differently
(96.6621 at CRF 14, a 63.8 % saving over its sampled windows). A `target unreachable`
skip reports the best measured probe — its VMAF and CRF — in the `plan` output, the
`encode` output and the dashboard, says that no size was measured at that
CRF, and when the best score is above 80 suggests a lower required VMAF (for example
95.8 below 95.87), to be set in `shrinkray setup` or with `--target-vmaf`, that lets
ShrinkRay measure whether the file can be encoded. At a required VMAF of 94 the second
film encoded to 12.26 GB (67 % smaller).

> [!NOTE]
> **HDR sources are not supported yet** (issue
> [#518](https://github.com/bennischober/ShrinkRay/issues/518), the maintainer's
> [#340](https://github.com/bennischober/ShrinkRay/issues/340) decision of
> 2026-10-31). A source whose transfer characteristic is HDR — PQ (`smpte2084`)
> or HLG (`arib-std-b67`), fixed in code — is skipped as `hdr not supported`:
> the tone-mapped SDR measurement was not valid for HDR (VMAF has no HDR
> model; libvmaf's docs say an SDR model on HDR pictures "is not meaningful").
> 10-bit SDR sources stay fully supported — bit depth is not the problem, the
> HDR transfer is. Support returns with libvmaf's HDR models
> ([#519](https://github.com/bennischober/ShrinkRay/issues/519)). Dolby Vision
> is not handled ([#104](https://github.com/bennischober/ShrinkRay/issues/104)).
> HDR files encoded by earlier versions keep their originals as
> `<name>.shrinkray-original`, recoverable with `shrinkray retained`.

## Quickstart

**Windows (PowerShell) — the one-liner install:**

```powershell
irm https://raw.githubusercontent.com/bennischober/ShrinkRay/main/install.ps1 | iex
```

Installs uv, the GPL ffmpeg build, HandBrake and the repository to
`~\.shrinkray` (idempotent — safe to re-run). Then:

```powershell
cd ~\.shrinkray
uv run shrinkray encode 'D:\Movies' --dry-run        # preview what would change
uv run shrinkray encode 'D:\Movies'
uv run shrinkray serve --root 'D:\Movies'   # dashboard on http://127.0.0.1:8420; re-encodes eligible files there in place
```

> A file, a folder or a glob all work as the input, and no database is created unless you
> pass `--db`: a one-shot run is stateless. Omit the output directory and the encode lands in
> the source's own path, with the original renamed aside and kept — nothing is deleted.

**Already have uv?** Run straight from GitHub without cloning (the `--from git+…` form matters: the bare `uvx shrinkray` name on PyPI belongs to an unrelated project — issue #321):

```bash
uvx --from git+https://github.com/bennischober/ShrinkRay shrinkray encode 'D:\Movies' --dry-run

# shrink it (quality-measured, black bars removed)
uvx --from git+https://github.com/bennischober/ShrinkRay shrinkray encode 'D:\Movies' 'D:\Encoded'
```

> [!TIP]
> Preview anything without writing files by adding `--dry-run`.

## Installation

<details>
<summary><strong>Option A — the install script (recommended for Windows)</strong></summary>

```powershell
irm https://raw.githubusercontent.com/bennischober/ShrinkRay/main/install.ps1 | iex
```

Checks and installs everything (uv, ffmpeg GPL build with cropdetect/libvmaf,
HandBrakeCLI), clones the repo to `~\.shrinkray`, syncs the environment and
builds the dashboard (when Node is present). Re-running is safe.

</details>

<details>
<summary><strong>Option B — run directly from GitHub (no clone, uv users)</strong></summary>

```bash
uvx --from git+https://github.com/bennischober/ShrinkRay shrinkray encode 'D:\Movies' --dry-run
```

</details>

<details>
<summary><strong>Option C — clone the repository</strong></summary>

```bash
git clone https://github.com/bennischober/ShrinkRay.git
cd ShrinkRay
uv sync
uv run shrinkray encode 'D:\Movies' --dry-run
```

</details>

### Prerequisites

Two hard requirements decide whether the tool can do anything at all — check them
with `shrinkray doctor` after installing (it runs the toolchain check without a
database, so it works on a fresh install):

| Tool | Needed for | Hard requirement | Install |
|---|---|---|---|
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Python & dependencies (manages everything else) | — | `winget install astral-sh.uv` |
| [FFmpeg](https://www.ffmpeg.org/download.html) | scanning, bar detection, VMAF scoring | **must include `libvmaf`** — Debian/Ubuntu's `apt` build does not, and without it the CRF search cannot measure a single file | Windows: `winget install Gyan.FFmpeg`; Linux: a static GPL build (see below); or the container |
| [HandBrake CLI](https://handbrake.fr/downloads.php) | every encode and every probe | **>= 1.6** (the `svt_av1` encoder id; Ubuntu 22.04 ships 1.5.x, which cannot) | Windows: `winget install HandBrake.HandBrake.CLI` (the command-line package; `HandBrake.HandBrake` is the GUI); Linux: compiled from source or the container |

The two routes below bring a correct toolchain themselves: the Windows installer
(`install.ps1`) and the Docker image. Native Linux is the route that needs care.

### Linux / NAS

The container is the recommended route on a NAS or home server: the image
pins ffmpeg-with-libvmaf and HandBrakeCLI 1.11 and verifies both by checksum
([docs/docker.md](docs/docker.md)). On bare metal, the distro packages are
the trap: `apt install ffmpeg` ships without libvmaf, `apt install
handbrake-cli` ships 1.5.x on Ubuntu 22.04 — both pass `apt` and both make
every encode fail.

```bash
# 1. uv + the repo (no sudo needed anywhere)
curl -LsSf https://astral.sh/uv/install.sh | sh
git clone https://github.com/bennischober/ShrinkRay.git ~/.shrinkray
cd ~/.shrinkray
uv sync

# 2. ffmpeg WITH libvmaf: a static GPL build (the distro package cannot
#    measure VMAF). Verified working:
curl -L -o /tmp/ffmpeg.tar.xz https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz
sudo tar -xf /tmp/ffmpeg.tar.xz -C /opt --strip-components=1
sudo ln -sf /opt/ffmpeg /usr/local/bin/ffmpeg
sudo ln -sf /opt/ffprobe /usr/local/bin/ffprobe

# 3. HandBrake CLI >= 1.6: no Linux binary is published, so build it from source
#    following HandBrake's own instructions (dependencies differ per distro):
#    https://handbrake.fr/docs/en/latest/developer/build-linux.html
#    (or use the container, which carries it pinned)

# 4. verify the toolchain — the last install step
cd ~/.shrinkray && uv run shrinkray doctor

# 5. try it
uv run shrinkray encode /srv/media/movies --dry-run
uv run shrinkray serve --root /srv/media   # dashboard on http://localhost:8420; re-encodes eligible files there in place
```

For a headless box that should run the app at boot, the supported path is
the container (see [docs/docker.md](docs/docker.md)): `docker run -d --restart unless-stopped`
with the library mounted and the dashboard port published. The app is a polite
guest on such a machine either way: encodes and probes run below normal
priority and each encode can be thread-capped (`handbrake.max_threads`) so
other services keep their cores.

## How it works

1. **Discovery** — the library is walked recursively for configured extensions
   (`config.json`), with the output directory always excluded. Hidden
   (dot-)directories are never library content: media inside them is not
   discovered, catalogued or re-encoded (#439) — a file you DO name explicitly
   (a path or glob) is still scanned, wherever it lives.
2. **Metadata** — `ffprobe` extracts stream details; duration, aspect ratio and
   size are computed and cached (unchanged files skip probing entirely).
3. **Black-bar detection** — `cropdetect` runs over the whole runtime, reading
   only keyframes, and only bars that every sustained stretch of the film agrees
   on are cropped. With a database the result is cached per file version. When
   that pass measures no bars, that verdict stands; the sampled detector
   (`--crop-samples` windows, bars common to every window) runs only when the
   pass learned nothing — a failed pass, or no readings at all
   ([#525](https://github.com/bennischober/ShrinkRay/issues/525)).
4. **Quality search** — 4-second samples are encoded at a few CRF values and
   scored with VMAF against their source: one window per 4 minutes of runtime
   (30 for a 2-hour film) in every mode — `encode`, `plan` and the resident app
   resolve the count the same way; a configured `quality.sample_count` pins a fixed
   number instead (issue #526). The search
   interpolates between a passing and a failing probe and settles on the largest
   CRF that meets the required VMAF, or one step below it when an early stop
   saves the last probe.
5. **Encode & verify** — the full movie is encoded once with the winning CRF;
   the output duration is verified against the source to catch interrupted
   encodes.

## Commands

### `encode` — shrink your library

```bash
# quality-measured, in place (the default: original renamed aside, kept)
uv run shrinkray encode 'D:\Movies'

# write a second copy into an output directory instead (mirrored:
# 'D:\Movies\A\x.mkv' lands at 'D:\Encoded\A\x.mkv')
uv run shrinkray encode 'D:\Movies' 'D:\Encoded'

# with options
uv run shrinkray encode 'D:\Movies' \
    --target-vmaf 96
```

Every encode is **quality-measured**: a VMAF-driven CRF search per movie picks
the largest CRF that meets the required VMAF (or one step below it, when an early stop
saves the last probe), bars are detected and removed,
and a grown output is refused. There is no fixed-preset mode (issue #202
removed it: an unmeasured encode can take a library file's path).

| Option | Effect |
|---|---|
| `--target-vmaf N` | quality floor, 80-100, at most one decimal (default: `96`; below 93 warns, below 80 is refused) |
| `--probe-encoder-preset N` | the PROBES' encoder speed preset (default: the `handbrake.probe_encoder_preset` config value, shipped as `5`; SVT-AV1 speed -1 to 10, higher = faster (a lower preset is slower and compresses better); a measurement setting — changing it invalidates stored plans) |
| `--encoder-preset N` | the FINAL encode's speed preset (default: the `handbrake.encoder_preset` config value, shipped as `5`; an output setting — the probes run `--probe-encoder-preset`) |
| `--replace` | with an output directory: encode there, then swap the verified output into the path of the source, renaming the original aside (never deleted); no copy stays in the output directory, unless something else removed the source meanwhile: then the complete encode is kept there as `<name>.shrinkray-kept`. Implied when no output directory is given |
| `--crop-samples N` | cropdetect windows for the sampled fallback detector (more samples can only shrink the crop) |
| `--sample-count N` | the number of probe windows (default: unset — density from `quality.sample_every` applies; set `quality.sample_count` to pin a fixed number; plans stored under the old encode-mode fingerprint re-probe once) |
| `--sample-every S` | seconds of runtime per probe window — the default (`quality.sample_every`, 240 s, i.e. one per 4 minutes); a configured `quality.sample_count` overrides it ([#526](https://github.com/bennischober/ShrinkRay/issues/526)) |
| `--replan` | ignore stored plans and re-probe every movie |
| `--threads N` | per-encode thread cap; 0 or omitted uses `handbrake.max_threads`, whose 0 means all cores |
| `--db PATH` | keep a database (scan cache, plans, history); omitted, the run creates and records nothing, and decides every file afresh except a restored original an existing instance database records as kept ([`retained`](#retained--the-originals-kept-aside)) |
| `--config PATH` | the config.json to use |
| `--dry-run` | show what would be encoded, without encoding |
| `--overwrite` | re-encode even if the output already exists; an output the database records for the file is replaced, one that only looks like an earlier output is kept as `<name>.shrinkray-original`, any other file stays and the source is skipped |

**Batch-safe, with a database:** with `--db` (or in the resident app) every
finished encode is recorded, so an interrupted run skips its completed work on the
next start, and movies whose quality target is unreachable (e.g. already-efficient
HEVC) or that would not shrink are remembered — future runs do not re-probe them.
A stateless run (no `--db`) creates and records nothing and decides every file afresh, except a
restored original that an existing instance database (beside `$SHRINKRAY_CONFIG`, else
`./metadata.db`) records as kept; with an output directory it skips the files whose output is
already there. An explicit `--db` that cannot be opened (its folder cannot be entered, the path
is a directory, or the mount is stale) stops `plan` and `encode` with one line naming the path
and the remedy (`Check the path, the folder's permissions and its mount; nothing was planned.`
or `... nothing was encoded.`) instead of a traceback, before the per-file loop.

**Exit codes:** the run exits 0 when every file was encoded or skipped, and 1
when at least one file failed, a folder the listing could not list or enter for
lack of permission was found (a folder argument, or a folder a glob's pattern
reaches), or the run was cancelled or aborted. A run that completes ends with
one summary line (encoded, skipped, failed, the folders the listing could not
read and the byte totals); a `--dry-run`, a cancelled or an aborted run prints
none (a dry run reports such a folder but exits 0). A glob argument reports a
folder when it cannot list it (to expand a wildcard or search a recursive `**`
subtree) or cannot enter it; a folder the pattern only enters to reach a known
literal name is reported only if it cannot be entered. A `**` subtree is always
listed to find films at any depth, so an enterable-not-listable folder there is
reported even when the glob resolves a film through it, and the check for
unreadable folders in a recursive `**` search does not follow folder symbolic
links, so an unreadable folder inside a linked folder is not reported
([#1061](https://github.com/bennischober/ShrinkRay/issues/1061)). When the
glob finds the film through an enterable-not-listable folder that it only
traverses to a known literal name, the listing does not report it and the run
does not fail because of it (an `encode` swap-recovery walk may still warn that
it could not read the folder). When a glob matches nothing and the pattern
reached a folder it could not list or enter for lack of permission, its error
says how many folders could not be listed or entered, so films in them were not
searched. A failed file
is left untouched, except when a swap moved the original aside and could neither
put the new file in place nor restore the original: the source's path is then
empty, the original is kept as `<name>.shrinkray-original`, and the summary says so.
Any other source that is missing or unreadable at the end of the run, tried or not,
is named in an error line and counted in the summary.

**Links that cannot be followed:** a movie held as a symbolic link whose target lies in a folder
you may not enter, or whose link points at itself, is named in a warning (with the link's target)
and passed over when a folder or a glob is scanned — `encode` and `plan` behave the same on every
supported Python version, and the other files are processed. A literal file path naming such a
link, a bracket pattern that matches only such a link, or a literal path or bracket pattern below
a folder you may not enter, is reported as unreadable (`could not be read`) and exits 1
instead of ending in a traceback.

**Interrupted swaps:** before it resolves its input, a folder or glob run does the same
recovery as `shrinkray retained recover --dir`, each folder under its encode lock and
including folders with nothing else to encode. A source a crash left mid-swap is
restored and takes part in the run. For a glob the recovery covers everything below the
folder in front of the first wildcard, not only what the pattern matches. A movie held as
a symbolic link — named directly as `encode <link>`, or in a folder or a glob — is
recovered at the file the link leads to, under that target folder's encode lock;
`--dry-run` names its swap without touching anything. When the link leads outside the
folder or glob being recovered, only the linked source is restored, not another
interrupted swap beside it — `shrinkray retained recover --dir <target folder>` recovers
the rest. A link that cannot be inspected is reported (a warning for a movie link the
scan matches, an error line for a link the scan does not match) and the run goes on
with the other files. A folder another encoder is working
in is named and left alone, a source with only its staging copy left is named and never
discarded, and `--dry-run` reports what a real run would resolve without taking a lock or
touching a file. A folder left alone or a recovery that failed does not change the exit
code, which is about the files the run itself encoded and the folders the listing could
not read (a glob left with no file to match still exits 1): the error is
printed, and the summary line counts and names every source whose path is still empty.

### `plan` — look before you leap

```bash
uv run shrinkray plan 'D:\Movies'
```

Runs the same probing pipeline as a quality encode (samples, CRF search, bar
detection) and prints the predicted outcome per movie — encode or skip, with
CRF, VMAF and an estimated size — plus the estimated total savings. Use it to
decide whether (and with which options) a real encode run is worth it. The
size estimate applies the decision's own factor at the chosen CRF — the total
over every probe window's encoded size when the cache carries them all ([#314](https://github.com/bennischober/ShrinkRay/issues/314)), the
one-window fallback when it does not — to the video stream's bytes only, and
adds the bytes of the copied audio and subtitle streams the configured
`handbrake.audio_languages`/`handbrake.subtitle_languages` filters keep ([#778](https://github.com/bennischober/ShrinkRay/issues/778)).
Per-stream sizes come from `ffprobe`, or bitrate × duration, or a bounded
packet sample when the container reports neither; a kept audio stream that
still cannot be measured skips the film as `size unmeasured` and leaves it
alone, while a subtitle track the packet sample finds no packet for counts as
0 bytes (an optimistic bound) (gate 8 of
[docs/encode-decision.md](docs/encode-decision.md)). So plan and encode no
longer disagree about the size they measured ([#388](https://github.com/bennischober/ShrinkRay/issues/388)). It is still a prediction: the probe
runs at the probe preset, the encode at the final one, and the chosen CRF can
differ by ±1 between runs.

**HDR estimates (historical rows only) are biased optimistic.** HDR sources are
skipped since issue #518, so no new HDR estimate is made; plan rows recorded by
earlier versions still show theirs, and those carry a measured bias (the plan's
size estimate comes from the probe windows — all of them when the probe cache
carries their encoded sizes, one window otherwise — and HDR samples skew toward
easy content, so the prediction lands far above the real savings — measured on an
HDR 4K title: 19.1% real vs 78% predicted). Every surface that shows such an
estimate carries the note.

### `setup` — configure, pause and resume

```bash
uv run shrinkray setup            # in the container: docker exec -it <container> shrinkray setup
```

A terminal UI for everything you may change (issue #252): the required VMAF, the encode
presets, thread cap and stall watchdog, the eligibility gates, the file extensions and the
backlog-on-start switch; and, where the resident app keeps its data (the container's
`/data`, or `--db`), a pause/resume switch. Values go through the same schema as a config
file loaded from disk, so a value the app would refuse is shown and never written (the 1080p
floor, for example, can be raised but not lowered). The required VMAF field says what the
value means and the decided bounds (`Default 96. Values below 93 warn; values below 80 are
refused.`), and refuses a value below 80 with the same rule the config loader enforces
([#785](https://github.com/bennischober/ShrinkRay/issues/785)). A change to a setting that is part of
every stored plan (the VMAF, the minimum saving, the probe preset, the probe density, the probe window length, the language filters) says that it re-measures
the library before you save it. The resident app applies a save at its next file. The
dashboard cannot do any of this: it only observes.

### `serve` — the resident application

```bash
uv run shrinkray serve --root /srv/media   # http://127.0.0.1:8420; re-encodes eligible files there in place
```

Starts the resident application: a local server owning the job queue and the
watch loop over the `--root` folders you name (required - it re-encodes eligible
files under them in place, or into `$SHRINKRAY_WATCH_OUTPUT` when that is set, see
[docs/docker.md](docs/docker.md)), plus the **web dashboard** (open the printed URL).
Terminal and browser are just two consumers of the same engine and database:

- the dashboard has four pages: **Overview** (one sentence on what ShrinkRay
  is doing, the film at work with its progress and time left, errors with
  what they mean and what to do, the space the smaller versions and originals
  take, how far the collection is, what comes next and what finished last),
  **Films** (search, filters and a page per film with its result, sizes,
  measured quality, original and history), **Originals** and **Settings** (the
  settings in effect and the command that changes them)
- the dashboard is read-only: it starts, cancels, reconfigures and deletes
  nothing (issue #134). The resident app plans and encodes its backlog and
  watches for changes on its own; settings and pause/resume live in the
  terminal (`shrinkray setup`)
- jobs survive restarts; a job a shutdown interrupted is re-queued as the
  same row on the next start (issue #622), while a job the operator
  cancelled stays cancelled

The server binds to localhost by default and requires at least one `--root`; it re-encodes
eligible files under every named root as described above. **Authentication is opt-in**, and binding to a
non-loopback address without it is refused at startup: an open dashboard on a LAN is
reachable by every device on that LAN, including guests' phones and any compromised
IoT device. To expose it deliberately, set a token:

```sh
SHRINKRAY_TOKEN='a-long-random-secret' uv run shrinkray serve --root /srv/media --host 0.0.0.0
```

The token lives in the environment, never in `config.json` (which is a tracked file).
It must be ASCII-only (a token file must be UTF-8): a token with a non-ASCII character stops the start with a message that says why.
With it set, every `/api/*` route and `/metrics` require `Authorization: Bearer <token>`.
The dashboard's document and its static assets (`GET /`, `/assets/*`, the favicon routes)
load without the header, so the page can ask for the token once and keep it in the browser
(issue #600). The SSE stream (`/api/events`) also accepts `?token=` because an `EventSource`
cannot send a header. With no token set the
loopback development flow is unchanged — no token, no prompt. TLS is deliberately
left to a reverse proxy. Stop with Ctrl+C; the running job's state is recovered on
the next start.

### `retained` — the originals kept aside

```bash
uv run shrinkray retained                          # list every retained original (reads metadata.db, or --db)
uv run shrinkray retained recover --dir 'D:\Movies\Some Film'   # resolve an interrupted swap
uv run shrinkray retained restore 'D:\Movies\Some Film\film.mkv'   # put the original back and keep it
```

ShrinkRay never deletes a source: a replaced original is renamed to
`<name>.shrinkray-original` next to the new file. `list` shows the swaps recorded in the
database (the resident app's, or a run with `--db`); a stateless one-shot run records
nothing, so its originals are found by that suffix on disk. Its total covers the originals
that are still on disk; it says separately how many recorded swaps have no original left,
and how many could not be checked (a folder that cannot be read). `recover` walks the folder
and every subfolder (skipping dot-folders below it, as the scan does) and resolves each
swap a crash interrupted; a movie the folder holds as a symbolic link is recovered at the
file the link leads to, under that target folder's encode lock (when the target folder
lies outside the walked folder, only the linked source is recovered there, not another
swap beside it), and a link that cannot be inspected is reported (the command exits 1); a
folder another encoder is working in is
left alone and named, and the command then exits 1 (as it does when a folder could not be
read or locked, or a file could not be moved). The resident app runs the same walk over
its allowed roots in the background at every start, staying inside those roots: a link
whose target folder lies outside them is not written to, and the log names the
`shrinkray retained recover --dir <target folder>` command that restores it. Every encode
first resolves an interrupted swap in the folder it works in; a one-shot `encode` of a
folder or glob first runs this walk itself (see [`encode`](#encode--shrink-your-library)).
Resolving means: an original whose swap stopped between its two renames is renamed back,
and a staging copy beside a present file - left by an interrupted staging step or by an
encode into an output directory (`--replace`) whose swap was refused after staging - is
removed. Each folder is resolved while holding its encode lock; on a full
disk, where that lock file cannot be written, a folder with no lock file in it (so no encoder
is working there) is still resolved - renaming needs no free space - and the log says so. A
rename that is refused names the one to do by hand: `<name>.shrinkray-original` back to
`<name>`. A file whose path is empty with only its
`<name>.shrinkray-staging` copy left (its original was deleted) is never touched: that
copy may be the file's only content, so `recover` and `doctor` name it and leave the
rename to you. Deleting an original is your own action, once you are satisfied with the
result.

`restore <path>` is the undo in a database-backed setup: it names the path of the film or its
`.shrinkray-original` path, takes the folder’s encode lock, puts the original back at the
film’s path and renames the smaller version aside as `<name>.shrinkray-previous` instead of
deleting it (delete that file yourself when you are satisfied). It records the restored bytes
(path, size and modification time) as an operator-kept original in the database, which the
command needs in order to record it; the running watcher re-scans the file within one poll and
leaves it alone until its bytes change, and `plan` and `encode` without `--db` still check an
existing instance database read-only for that record. `retained list` and `retained
restore` treat only a missing database path as no database; when the path cannot be
inspected (an unsearchable folder, a stale mount), they report it as unreadable with its
path and exit 1. Without a database (`restore` refuses),
the undo is the manual rename of the `.shrinkray-original` back to the film’s name; see
[docs/docker.md](docs/docker.md#restoring-an-original) for the stateless fallback and the
remaining restore notes. `doctor` names a kept original as `operator kept original` without
making it a finding, and `retained list` marks a restored row `restored`, says whether an
active kept-original record matches the restored bytes, and names the `.shrinkray-previous`
file (or says no smaller version is kept aside). The dashboard’s
Originals page lists originals still at their `.shrinkray-original` path and a section with
restored films and the smaller versions kept aside. Delete the aside file in your file manager.

### `doctor` — check the toolchain and the library

```bash
uv run shrinkray doctor               # toolchain + library health
uv run shrinkray doctor --probe-all   # also ffprobe every catalogued file for truncation (slow)
```

Checks the toolchain first (ffprobe, HandBrakeCLI, ffmpeg with libvmaf) and stale
scratch folders — both work without a database, so `doctor` is the last step of an
install. With a database (`metadata.db`, or `--db`) it also reports files the database
knows but the disk lost and encode rows whose output vanished; `--probe-all` ffprobes
every file row in that database, so it needs one. It is read-only: it reports, it never
repairs. Only a missing database path means no database; when the path cannot be inspected
(an unsearchable folder, a stale mount), `doctor` still runs the toolchain check but reports
that the library was not checked because the database path cannot be inspected or read, and
exits 1.

For a catalogued file, `doctor` also reports what an interrupted swap left:

- **source missing, original retained**, with the staging copy beside it: the swap
  stopped between its two renames; the finding names the recover command
  (`shrinkray retained recover --dir <folder>`) that restores the original.
- **source missing, original retained**, without a staging copy: the swap completed and
  the new file is gone since, or a restore stopped between its two renames, with the
  smaller version at `<name>.shrinkray-previous` and the in-flight restore marker at
  `<name>.shrinkray-restore` (an old aside left from an earlier restore beside a later
  re-encode's original has no marker and is not taken for an interrupted restore): the
  restore case names the recover/restore command and says the kept record stands; the
  finding names where the original is, and restoring it is your decision (no command
  otherwise; when the aside is beside the original the detail names `shrinkray retained
  restore <path>`, which also finishes a restore a crash stopped under an earlier
  version that wrote no marker).
- **source missing, only a staging copy remains**: most likely the original was deleted
  after the swap stopped; the staging copy may be the file's only content, so the finding names it
  and the rename to do by hand once you have checked it (no command).
- **orphaned staging copy**: a `<name>.shrinkray-staging` beside a present file, silent
  for more than an hour (from an interrupted staging step or an encode into an output
  directory (`--replace`) whose swap was refused after staging); the finding names the
  recover command that removes it.

For a swap recorded in the database, once a scan has read the encode, `doctor` also compares
the file's size with the catalog. It reports when they differ because you put the original
back by hand, or replaced or edited the encode. The next scan that can read the file corrects
the catalog and ends the finding: a `plan` run on it with `--db`, or the resident app on one
of its next passes (at its next start at the latest), which decides the file again if it is
still eligible. An original restored with `shrinkray retained restore` reads `operator kept
original` in `doctor` without a finding, and is left alone until its bytes change. After that,
further changes to a replaced or edited file are ordinary ones and are not reported.

Each command is repeated after the table on a line of its own, ready to paste. These
findings cover the files the database knows: a crash during a stateless
`shrinkray encode` without `--db` leaves no row, so `doctor` cannot see it -
`shrinkray retained recover --dir` on the folder finds and resolves it.

> [!NOTE]
> VMAF scores are only comparable within the same libvmaf version: the same
> encode scored 95.76 on ffmpeg 5 (libvmaf v2) and 94.40 on ffmpeg 9 (libvmaf v3).
> Decisions stay consistent because probing measures and decides with the local
> toolchain.

## Which files get encoded: the gate chain

Every file walks the same chain of cheap questions before any expensive step
runs — the same order for `encode`, `plan`, the boot backlog and the
watchdog, because there is exactly one decision path (issue #202 removed the
last fork). A gate that fails skips the file cheaply; no later gate runs.

| # | Gate | Question | Default | If it fails |
|---|---|---|---|---|
| 0 | Kept original | Did you restore this original through `shrinkray retained restore`, and are its bytes still unchanged? (`kept_original_skip`) | no record | skip — `operator kept original`, left alone until its bytes change; a missing or non-regular database path is no record, while an existing regular database that cannot be inspected or read skips as `kept-original check failed` |
| 1 | HDR | Is the source's transfer characteristic HDR (PQ/HLG, fixed in code — [#518](https://github.com/bennischober/ShrinkRay/issues/518))? | not supported yet | skip — `hdr not supported` (returns with libvmaf's HDR models, [#519](https://github.com/bennischober/ShrinkRay/issues/519)) |
| 2 | Duration | At least 90 s? | fixed | skip — not a movie |
| 3 | Resolution | At least the 1080p class — width 1920 OR height 1080? (`is_1080p_class`; `eligibility.min_source_width`/`min_source_height`) | 1920x1080 (each floor may be raised, e.g. `2160` for 4K only; a lower value is rejected at load) | skip — a lower-resolution source saves too little |
| 4 | Size | At least the configured floor? (`eligibility.min_source_size_gb`) | off (`0`) | skip — payoff below the probe cost |
| 5 | Codec age | In the candidate codec list? (`SOURCE_CODECS` + `eligibility.candidate_codecs`) | h264, hevc, vp9 (extendable, never shrinkable); av1 is excluded — the output format is never a source ([#650](https://github.com/bennischober/ShrinkRay/issues/650)) | skip — a source codec outside the list is never re-encoded |
| 6 | Bar detection | Which bars does every sustained segment share? (sampled fallback: only when the pass learned nothing, [#525](https://github.com/bennischober/ShrinkRay/issues/525)) | — | never skips — "no bars" is a normal outcome |
| 7 | CRF search | Largest CRF (or one step below it) that meets the VMAF target? | 96 | skip — target unreachable |
| 8 | Size gate | Would the result actually be smaller? | measured | skip — "would not shrink" |
| 9 | Encode | One full encode at the chosen CRF, with the crop | — | — |

The two rows people ask about:

- **Rows 3-5 are the "not worth it" gates**: a 480p DVD rip
  fails row 3 today, an MPEG-2/Xvid/VC-1 rip fails row 5, and a small file
  fails row 4 the moment you set a floor. All three are config keys under
  `eligibility`, and all three are checked before any ffmpeg probe runs — a
  skipped file costs one `ffprobe`, not an encode.
- **Row 8 is the real answer to "is this file already efficient?"**: the
  search measures a size probe at the most aggressive CRF, then decides at
  the chosen CRF from the encoded byte counts the VMAF probes already
  recorded for every window (a pre-#314 cache falls back to one encoded
  window), and skips when the encode would grow the file. "Already
  small" is a measurement per file, not a threshold — a well-encoded 4 GB
  H.264 movie is skipped by evidence even with the size floor at 0.

Bars are deliberately NOT a gate: a file is never encoded *in order to*
remove bars (issue #128), but any file that gets encoded for size reasons
leaves with its bars removed — the encoder is already re-encoding every
frame, so the crop is free. Whether older codecs with bars should become
candidates is an open product decision (issue #224). The full walk-through
with every scenario and the history of each gate is
[docs/encode-decision.md](docs/encode-decision.md).

## Configuration

Optional `config.json` (defaults are used when missing). `file.extensions`
defaults to `.mkv` alone (issue #204): a library of `.mp4` files scans nothing
until the list is extended — the shipped container config carries the common
video containers for exactly that reason. **One location, one
order** (issue #58) — the dashboard and the engine read the same file:

1. `--config PATH` (every command; an explicit file wins over everything),
2. `$SHRINKRAY_CONFIG` (the container/NAS mount point; the image sets it to
   `/data/config.json` and creates that file from its baked defaults,
   `$SHRINKRAY_CONFIG_SEED`, when it is missing — never over an existing one),
3. next to the database file (`--db`'s directory — the directory the
   operator already chose for user data; the app writes there too),
4. `./config.json` (the working directory; with the default `--db` that is
   the same as 3).

The resolved path is logged at startup (`Using config ...`). There is no
package-relative lookup: in an installed wheel that directory is not a
user-writable location. The resident app (`serve`) re-reads the file between
files, so a saved change applies at the next file without a restart; an edit
that fails validation, does not parse or is not a JSON object is not applied, is logged, and is shown on the dashboard
while the previous settings stay in effect (issue #247). On POSIX, changing a config file's permission bits or
ownership (for example `chmod` or `chown` to restore read permission) re-judges it at the next reload even when its
mtime and size did not change, applying the waiting settings and clearing the error
([#1052](https://github.com/bennischober/ShrinkRay/issues/1052)). The dashboard's
Settings page shows the settings **in effect** — the loader's own values, never a
second parse of the file (issue #541): a broken `config.json` renders as a
"Settings not applied" block naming the reason (the same sentence `docker logs`
carries) above those values, and the open dashboard's poll notices a broken edit
within seconds rather than waiting for the watcher's next file boundary. There is deliberately no fall-back to the code
defaults on a broken file: the defaults can widen what gets encoded. A broken `config.json` (unreadable, empty, invalid
or unparseable JSON, not a JSON object, or failing validation) stops a fresh start or a one-shot command with one line
naming the file, the problem and the remedy (`shrinkray setup` can rewrite the file only when the file it reads is a
valid JSON object); the loader decides whether the path is a regular file from the same `stat()` that checks it, so a
stat error (a folder that cannot be entered, a stale mount, a link loop, an unrepresentable path) is refused the same
way instead of falling back to the defaults; a config path that is a directory or another non-regular file is refused
the same way (naming the directory or saying it is not a regular file and pointing at the `config.json` file) by every
command, `serve` boot, `shrinkray setup` and the reload of a running server, while only a genuinely absent file uses the
defaults ([#1053](https://github.com/bennischober/ShrinkRay/issues/1053)).

**Every value is validated** against a schema (issue #61): an unknown key, a
string where a boolean belongs, an out-of-range number — each is an **error
that names the key** at load time, never a silently-applied default (a typo'd
section used to load with all defaults and tell you nothing). An empty
`file.extensions` list is rejected too: it would silently scan nothing. The
old `file.output.seperator` spelling still loads with one deprecation warning;
write `separator`.

Example [config.json](config.json):

```jsonc
{
    "file": {
        "extensions": [".mkv"],
        "output": { "separator": ";" }
    },
    "ffmpeg": {
        "black_bars": { "MIN_WIDTH": 100, "MIN_HEIGHT": 100 }
    },
    "handbrake": {
        "preset": "Fast 1080p30",        // legacy: unread by the measured pipeline
        "encoder": "svt_av1",
        "probe_encoder_preset": "5", // the PROBES' speed preset
        "encoder_preset": "5",         // the FINAL encode's preset
        "max_threads": 0                  // per-encode thread cap (0 = all cores)
    },
    "quality": {
        "target_vmaf": 96,            // the required VMAF, 80-100 at most one decimal (below 93 warns; --target-vmaf overrides it)
        "min_saving_percent": 15      // skip when the predicted saving is below this (0 = any shrink)
    },
    "resources": {
        "idle_priority": true       // encodes run below normal priority
    },
    "app": {
        "auto_backlog": false,     // start scan -> plan -> encode on boot
        "encode_window_start": "", // daily encode window, local HH:MM; both keys set = resident automation encodes only inside it
        "encode_window_end": ""    // empty pair = no window; a start after end crosses midnight
    },
    "language": "en"
}
```

> **`app.auto_backlog` is off by default.** Set it to `true` (the container sets it) and a
> started app enqueues the backlog for every allowlisted root with no client: a scan, then a
> plan, then an encode of everything the plan marked worth encoding. The queue is FIFO and the
> worker single-threaded, so the order holds by construction. At every start, encodes and the
> watcher wait for the swap recovery's first walk over the roots, which runs in the background
> while the dashboard already answers: once the walk is done, the backlog is enqueued, and only
> then do the job worker and the watcher start. So the backlog's scan, and an encode job resumed
> at that start, see every source the walk restored; no encode of the app runs beside the walk,
> and no watcher submission lands ahead of the backlog. A folder another encoder's lock still held
> at the walk (a quick restart) is retried about five minutes later - that folder itself, not its
> subfolders. The recovery never queues an encode job of its own: a file it restores - at the
> walk, at the retry, or one an encode restored first on taking a folder - is logged by its full
> path and encoded by whichever job lists it afterwards: a backlog (this start's, if its encode
> lists the folder once the file is back, or a later start's when this switch is on), an encode
> job resumed at that start, the watcher once the file changes - otherwise you do. A file restored
> after those jobs have listed its folder (after a quick restart, typically) is not encoded in
> that start; it is safe either way: restored, nothing deleted. A one-shot `shrinkray encode` or
> `shrinkray retained recover` you run during the walk may restore a file first; that file is
> safe and is listed by the same jobs. A restart
> does not stack a second
> copy: an identical pending job (same kind and payload) is kept, not enqueued again
> (issue #626), and finished files are not re-encoded either, because the database already
> records them as done.
>
> On a first start the backlog and the watcher both queue the files they find, so the job list
> shows a file twice for a while. Whichever job comes second finds the file already decided
> (same size and modification time, current settings) and ends at once; its log line then reads
> `0 encoded, 1 skipped (1 already decided), 0 failed`. A file whose earlier job failed or was
> cancelled is decided by the later one (issue #780).
>
> A job a shutdown interrupted does not depend on this switch: every start re-queues the same
> row before the worker starts and before the backlog is enqueued, with or without `app.auto_backlog` (issue #622). The row keeps its
> id, so an interrupted scan -> plan -> encode chain runs in its original order, and the work
> already recorded in the database is skipped. An operator cancel is never resumed, and a crash loop
> stops after three resumes with the row left `interrupted`.

Three keys named "preset" with different meanings — the distinction:
`handbrake.preset` is a legacy key the measured pipeline no longer reads
(it named the removed fixed mode's HandBrake preset *name*). The other two
are the encoder *speed* presets — the SVT-AV1 ladder. **`probe_encoder_preset` is a measurement
setting**: the CRF search's throwaway probe encodes run at it.
**`encoder_preset` is an output setting**: the final encode — the
artifact that gets kept — runs at it. Both ship at `5`.

**The two settings stay independent** (issue #22, and both at `5` since
issue #686). The shipped defaults match, so a probe measures the CRF→VMAF
curve the kept file is encoded on, and the plan's size estimate describes
that same preset. Setting the probe faster than the final measures a
different curve: the search keeps the largest CRF whose probe still meets
the target, so a less efficient probe picks a lower CRF and the final
encode is believed to land above that score. That direction is believed,
not measured (`docs/encode-decision.md`). The size estimate still comes
from the probe preset, so a split describes the probe file, not the file
that gets written. Both presets are recorded on every encode row
(`encoder_preset`, `probe_encoder_preset`) so the provenance page shows
which number produced which measurement. A change to the PROBE preset
invalidates stored plans (they are re-probed); a change to the FINAL
preset does not (a plan is a probe result). Values outside the encoder's
vocabulary are rejected at load, never passed to HandBrake.

**Resource politeness** (why the defaults are what they are): encodes and
quality probes run **below normal priority** — they yield instantly to
whatever else the machine is doing (a movie night on the same box, the
media server you will eventually run next to this). Set
`resources.idle_priority: false` to give encodes full priority again.
`handbrake.max_threads` caps each encode's threads (e.g. `8` on a 16-core
mini PC leaves half the machine for a media server); it does not limit the
VMAF measurements, which use every CPU the process may use. The resident app also
logs its own memory every 5 minutes (`memory: resident 42.0 MiB`) — staying
lean is a measured fact here, not an aspiration.

ShrinkRay does not talk to media servers: telling another application that
a file changed is that application's job (it can watch the folder itself).
The former opt-in refresh integration was removed (a config.json that still
carries its `integrations` key loads fine and logs one warning).

## Development

A [devcontainer](.devcontainer/devcontainer.json) is included - open in VS Code
and reopen in the container. Note that its apt `ffmpeg` is built **without
libvmaf**, so no encode or probe can run there; use the `dev` target of the
[Dockerfile](Dockerfile) for a full toolchain (see
[docs/docker.md](docs/docker.md)).

### Container

The published image is on GHCR — a release tag builds, smoke-tests and pushes it
(issue #165), so most deployments never build anything:

```bash
docker pull ghcr.io/bennischober/shrinkray:latest

docker run -d --name shrinkray-app \
  --publish 8420:8420 \
  --volume /srv/media:/media \
  --volume /srv/shrinkray-data:/data \
  ghcr.io/bennischober/shrinkray:latest

cat /srv/shrinkray-data/token   # the dashboard token, generated on first start
```

The same image runs the one-shot CLI with no server, no token and nothing installed
on the host: anything after the image name is a `shrinkray` command.

```bash
docker run --rm -v /srv/media:/media ghcr.io/bennischober/shrinkray:latest \
  encode /media/Movies/film.mkv
```

See [docs/docker.md](docs/docker.md#one-shot-runs-no-server) for scratch space,
permissions and what a stateless run records.

Pin a release with the version tag (`ghcr.io/bennischober/shrinkray:v0.8.0`);
`docker inspect` on the image shows the version label without starting it.
The image runs every command as the user you pass in `PUID`/`PGID` (default
1000/1000, never root; Unraid: 99/100 — see
[docs/docker.md](docs/docker.md#running-as-your-user)) and expects the volume layout
below.

Build from source instead (for development or an untagged checkout): two
targets, one file:

```bash
docker build --target runtime -t shrinkray:local .
docker build --target dev     -t shrinkray:dev   .
```

`dev` runs the seven gate commands inside the image. `runtime` is the deployment
shape; see [docs/docker.md](docs/docker.md) for the volumes, the
platform-universal `--root` requirement, and the fact that publishing a port **requires** a token:
the image generates one into `/data/token` when `SHRINKRAY_TOKEN` is unset (the
app refuses to bind `0.0.0.0` without one, and there is no TLS - terminate it at
a reverse proxy).

### Web UI (ui/)
The dashboard is a Svelte 5 + Vite + TypeScript app in `ui/`. Node.js is only
needed for *developing or rebuilding* the UI - using the tool does not require
it:
```bash
cd ui
npm ci             # once (the locked dependencies)
npm run dev        # dev server with hot reload (API proxied to :8420)
npm run check      # svelte-check (type checking)
npm run test       # the UI tests
npm run test:e2e   # the browser checks (Playwright, fixture mock)
npm run build      # production build to ui/dist (served by the app)
```

The Python checks are one script, the same one CI and the release job run:

```bash
tools/gate.sh          # lock check, ruff, format, mypy (linux AND win32), pytest, import layering
uv run ruff format <files>   # format the files you touched
```

A bare `uv run mypy` checks only your own platform's view; the gate checks both.

Releases are cut by tagging; [docs/releasing.md](docs/releasing.md) has the version rule, the release cut and the maintenance-branch recipe.

## Direction

ShrinkRay is heading for one shape: a container on a server, pointed at a media
folder, answering *"could this file be smaller at the same quality, and does it carry
black bars?"* and acting on the answer unattended. In effect it fuses an
`ab-av1`-style CRF search and the encode at the CRF it found into one step, applied
to a whole library. See [PRODUCT.md](PRODUCT.md) for the contract and the
[issue tracker](https://github.com/bennischober/ShrinkRay/issues) for the work that
gets it there.

The concrete target is an **Unraid Community App** (issue #244), built on two surfaces
with separate jobs:

- **The dashboard observes.** The WebUI button opens it: what is running, what was
  made smaller or left alone, how far it is, the space smaller versions and originals
  take, and which originals are kept. It cannot start, stop or reconfigure anything.
- **The terminal controls.** The Console button opens a shell in the container that
  prints what to type: `shrinkray setup`, a terminal UI that configures everything
  (required VMAF, thread caps, eligibility gates) and pauses or resumes the backlog;
  `shrinkray encode /media/<path>` to shrink one file right now, during which the
  watcher pauses; `shrinkray retained` to recover originals.
- **Everything the operator chose lives in the appdata folder** (`/data`): config,
  database, pause state and a token generated on first start, so restarts and image
  updates keep it.

All three are built: the pause (`touch /data/paused`, or the switch in `shrinkray setup`),
the console banner (see [docs/docker.md](docs/docker.md#the-console)) and `shrinkray setup`
itself. [docs/tui.md](docs/tui.md) records the decision and the open design work.

The behaviour, per file:

- **Watch, scan, record, decide.** A watchdog watches the library folder. When a file
  appears or changes, it is scanned (codec, resolution, black bars, ...), the result
  is written to ShrinkRay's database, and whether a re-encode is needed is decided
  again from that fresh scan.
- **Eligibility.** A source whose dimensions are both below the 1080p class, or whose
  codec is outside the candidate list, is never re-encoded.
- **Codec routing.** The CRF search runs on every eligible file; a re-encode happens
  only when the file would actually get smaller. The candidate list is h264, hevc, vp9
  (extendable in config, never shrinkable); MPEG-2/VC-1 and older never are, and neither
  does AV1 — it is the output format and never a source ([#650](https://github.com/bennischober/ShrinkRay/issues/650)).
- **Bar removal is part of every re-encode**, not an option: any file that is encoded has
  its bars detected and removed, so a re-encoded file is always clean. There is no flag to
  keep them, and no file is skipped for lacking them. A film whose aspect ratio changes is
  handled by cropping only the bars every sustained segment agrees on (a fallback
  that can break this is tracked in [#525](https://github.com/bennischober/ShrinkRay/issues/525)).
- **One encode mode.** Every re-encode, bar removal included, is a VMAF-driven CRF
  search against a required quality floor (VMAF 96 by default) followed by one full
  encode. There is no fixed-preset encode.
- **Output.** AV1 only, encoded on the CPU. 8-bit and 10-bit sources are both
  supported. Only the video stream is re-encoded; audio and subtitle tracks are carried
  over from the source — all of them by default, or only the languages set in
  `handbrake.audio_languages` / `handbrake.subtitle_languages` — and each subtitle track
  keeps its source's default and forced flags (restored from the source when HandBrake
  changes them, with the remux's chapter and stream counts verified before it replaces
  the output, [#889](https://github.com/bennischober/ShrinkRay/issues/889)); in an
  MP4/MOV-family container (HandBrake 1.6–1.10 write MP4 for every extension except
  `.mkv` and `.webm`, including `.mov`; HandBrake 1.11 selects its MOV muxer for `.mov`,
  which cannot carry AV1 — pre-existing,
  [#1005](https://github.com/bennischober/ShrinkRay/issues/1005)), whose muxer always
  enables the first subtitle track, a source with no default subtitle keeps that
  container-required default. An encode whose flags could not be restored is reported as a
  verification finding: it never replaces an existing file, and at a free output path in
  two-folder mode the file is placed there with HandBrake's changed flags while the run
  records the finding. An audio codec HandBrake cannot pass through is converted losslessly
  (FLAC) rather than copied.

The boundary that shape implies: **ShrinkRay may change a file's bytes, never its
identity.** Path, filename and the set of files stay as they are. Re-encoding
replaces a file in place — the original is renamed aside and kept, and the
dashboard's Originals page lists it for manual deletion in the operator's file
manager. ShrinkRay never deletes a source file.
Everything else — naming, moving, organizing, matching, deduplicating, acquiring —
belongs to the tooling that already built the collection, and is out of scope here.

## FAQ

<details>
<summary><code>python</code>/<code>uv</code> is not found in the command prompt</summary>

Your PATH is missing the install location — [see this answer](https://stackoverflow.com/a/13596981).
</details>

<details>
<summary><code>No such filter: 'cropdetect'</code></summary>

On Windows you need the **GPL build** of
[ffmpeg](https://github.com/BtbN/FFmpeg-Builds/releases) (the LGPL build lacks
the filter). On Linux/UNIX [this might help](http://ffmpeg.org/pipermail/ffmpeg-user/2015-October/028753.html).
</details>

<details>
<summary><code>'HandBrakeCLI' not found!</code></summary>

Install [HandBrake CLI](https://handbrake.fr/downloads.php) and make sure it is
on your `PATH` (the tool also checks the default install locations).
</details>

## Resources

- [Changelog](CHANGELOG.md) — what shipped in each release
- **Project docs**: [PRODUCT.md](PRODUCT.md) (the contract) ·
  [DESIGN.md](DESIGN.md) (the dashboard specification) ·
  [docs/docker.md](docs/docker.md) (deployment) ·
  [docs/encode-decision.md](docs/encode-decision.md) (every decision gate,
  walked through) · [docs/plan-reuse.md](docs/plan-reuse.md) (the plan
  cache) · [docs/black-bar-spike.md](docs/black-bar-spike.md) (the bar
  detector's measured data) · [docs/tui.md](docs/tui.md) (the terminal
  surface)
- [FFmpeg documentation](https://ffmpeg.org/ffmpeg.html) ·
  [cropdetect filter](https://ffmpeg.org/ffmpeg-filters.html#cropdetect) ·
  [libvmaf](https://github.com/Netflix/vmaf)
- [HandBrake CLI options](https://handbrake.fr/docs/en/latest/cli/cli-options.html)
- [typer](https://typer.tiangolo.com/) ·
  [rich](https://rich.readthedocs.io/) ·
  [loguru](https://loguru.readthedocs.io/) ·
  [uv](https://docs.astral.sh/uv/)
