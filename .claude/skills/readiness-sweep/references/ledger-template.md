# Sweep ledger

The ledger is written while the sweep runs, one result at a time, and is what a resumed session reads first. A row is not filled in from memory: if there is no evidence file, the check has not been done.

## Subject

| | |
|---|---|
| Commit | `<sha>` on `<branch>` (`<date>`); working tree clean: yes / no |
| How it runs | fresh image built from HEAD / release image `<tag>` / HEAD's source mounted into `<image>` |
| Not under test because of that | nothing / the image's Dockerfile, base system, ffmpeg `<version>`, HandBrake `<version>`; package drift: `<list from the instance's meta file>` |
| Media | synthetic library (`<n>` files) / plus `<n>` real films (`<sizes, resolution, codec - no names>`) |
| Scope | full / `<scope>` |
| Issues | filed / drafts only |
| Started | `<time>` |

## How to read a row

- **How**: `ran` (executed and observed), `read` (code read, not run), `-` (not done).
- **Result**: `pass`, `issue #N` (or `draft NN`), `known #N` (already filed, still present), `not covered: <reason>`. An empty result, or one saying "cannot verify", counts as not covered in `ledger.py --count`.
- **Evidence**: a path under `evidence/`, `instances/<name>/` or `drafts/`.

## Inventory rows

One per line of `inventory.md`, grouped as there. Add a row for anything found that the inventory missed, and name the inventory script's gap in the report's follow-up work (a sweep edits no tracked file).

| Surface | Item | How | Result | Evidence |
|---|---|---|---|---|
| CLI | `shrinkray plan <path>` | | | |

## States (dashboard and resident mode)

One per lifecycle step in `surfaces.md` section C and per state in section D.

| State | Produced | Captured | Checked against truth | Result |
|---|---|---|---|---|

## Probes

One per bullet of `probes.md`.

| Invariant | Probe | How | Result | Evidence |
|---|---|---|---|---|

## Regressions

Copied from `regressions/INDEX.md`; one per closed issue.

| Issue | Fix in HEAD | Reproduction re-run | Each acceptance criterion | Result | Evidence |
|---|---|---|---|---|---|

## Seen, not verified

Observations that did not clear the bar in `filing.md`, with what would settle each. Not filed.

## Timings

How long each stage took on which media - the scan, the plan and the encode per file, a capture, the whole sweep. The next sweep plans with these.
