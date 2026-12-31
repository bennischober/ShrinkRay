# Probes: making the worst day happen

The hard invariants in AGENTS.md are promises about what happens when something goes wrong. A walk through the good path cannot test them. Each probe below stages one bad day on a throwaway instance and says what "right" looks like. Every probe is a ledger row; one that cannot be staged on this machine is recorded as *not covered* with the reason, never left out.

How to work a probe:

1. Copy the staged library for it (`cp -a <workspace>/media <workspace>/media-probe-<name>`) - a probe that damages its library must not spoil another's evidence.
2. `instance.sh truth probe-<name> before --media <workspace>/media-probe-<name>`, before the instance starts: its first scan begins within a second, so a snapshot after `up` is already an "after".
3. Start the instance on that copy (`instance.sh up probe-<name> --media <workspace>/media-probe-<name> ...`) and stage the bad day.
4. `instance.sh truth probe-<name> after`, then `truth.py diff before after`. An `ALARM` line means a source's bytes have no home of their own (its `.shrinkray-original` or a path that is new), and `GONE` means a media path vanished: stop and verify by hand - that is the worst finding this project can have.
5. Look at what the operator would see: the log, a dashboard capture, the exit code. A failure the operator cannot see is a defect even when the files are fine (invariant 5).
6. Bring the instance back and see whether it recovers by itself.

Useful staging tricks, all confined to the throwaway instance:

- **Kill at a stage**: watch `instance.sh logs -f` (or poll `/api/status`) for the stage, then `instance.sh kill`. `docker stop` is the polite variant; both matter.
- **A binary that lies**: bind-mount a stub over the binary's path (`--volume <stub>:/usr/local/bin/HandBrakeCLI:ro`) that exits 0 without writing output, writes a truncated file, exits non-zero, hangs, or prints an old version.
- **A full disk**: a small tmpfs fills a disk without filling a real one. For the scratch folder, `instance.sh up ... --scratch-tmpfs 20m` puts one where the bind mount would be. For the library, mount one inside it (`--docker-arg --mount --docker-arg type=tmpfs,destination=/media/full-disk,tmpfs-size=30m`) and copy a fixture in after the start (`instance.sh exec <name> -- cp /media/<fixture> /media/full-disk/`). Docker refuses a second mount on `/tmp/shrinkray` or `/media` itself.
- **A read-only library**: `--ro-media`, with and without `SHRINKRAY_WATCH_OUTPUT`.
- **A hostile name**: fixtures named with a leading dash, quotes, `$(...)`, a semicolon, a newline, a trailing space, 200+ characters, mixed scripts. `stage_library.sh --hostile-names` makes them where the filesystem allows; a name it cannot create is listed.
- **A file that changes while read**: append to a fixture or replace it during its plan or encode.

## 1. Never delete a source file

- After every scenario in this file and in the walk: every source's bytes exist at its path or as its `.shrinkray-original` (`truth.py diff` checks this; an identical copy elsewhere in the library does not count as the source surviving).
- The retained original is the same inode as the source was: renamed aside, not copied and deleted.
- Encode a file that already has a `.shrinkray-original` beside it (a second generation, or a leftover): which bytes survive? The first original must not be overwritten silently.
- `retained` recover, then encode again, then recover again.
- Search the diff for anything the product removed. It should have removed nothing but its own temporary files.

## 2. Bytes, never identity

- The set of media paths before and after any run is identical (the diff's second section). No file renamed, moved, or given a different extension; no new file in the library other than retained originals.
- What else does the product write into the library folder (lock files, staging folders, a database)? Each one is a question unless the docs promise it.
- Timestamps, ownership and permissions of the swapped file against the original's.

## 3. Secure by construction

- Every route without a token, with a wrong one, with the token in the query string where it is not accepted.
- Start with a non-loopback bind and no token: it must refuse to start.
- Path parameters: `..`, an absolute path outside the root, a URL-encoded variant, a symlink inside the root pointing outside.
- Hostile file names through the whole pipeline: do they reach ffprobe, ffmpeg and HandBrake as arguments, never as options or shell text? An encode of the leading-dash fixture is the test.
- Does the token appear in any log line, URL, page source, error page, `/metrics` output or the database?
- What an unauthenticated visitor can learn (the shell page, health, metrics): any file name or path is a leak.

Exploitable findings are reported through `SECURITY.md`, never as a public issue.

## 4. Correct under interruption

- SIGKILL during: the scan, a probe of the CRF search, the full encode early, the full encode late, and as close to the swap as you can get. The swap is short - run a loop of several small encodes with a kill at a random moment each and count the outcomes; say how many tries hit which stage.
- `docker stop` during the same stages.
- After each: no half-written file at a media path (probe the file at every media path: does it decode to its full duration?), no source missing, and what is left in the library and in scratch. Then restart: does it clean up, resume or redo, and does it say which?
- Kill during a database write (a scan of the large hard-linked library is a long one): does the next start open the database?
- A zero exit that is not success: the stub binary that exits 0 with no or truncated output. The product must notice and leave the source alone.
- Two encoders at once: a one-shot `encode` on a folder the resident instance is encoding; two resident instances on one library.

## 5. Honest about failure

- For every failure staged in this file: the operator can see it (dashboard and log), in words that name the file and the reason, and the file is left alone. Read the dashboard text of each - a raw exception or a silent "idle" are both findings.
- A measurement that cannot be made (a stub ffmpeg whose VMAF run fails): reported as unmeasured, the file untouched - not encoded on a guess, not counted as "already efficient".
- Exit codes of the one-shot CLI after each failure.
- A failure in the middle of a long run: visible while the run continues, or only at the end?
- A failure that leaves the open list after the server settles it (the file changes and is re-decided): is it gone from everywhere it showed, and should it be?

## 6-8. One encode mode, the gates, size is the only permission

Try to loosen each rule through every door: the config file, the terminal UI, an environment variable, a CLI flag.

- An output codec other than AV1, a hardware encoder, a fixed preset without the search.
- A VMAF target outside the allowed range; a target of 0 or 100.
- Removing a codec from the source list; adding `av1` to it; lowering the resolution floor below the 1080p class.
- A flag or setting that keeps black bars, or that crops without re-encoding.
- A minimum saving below zero.

Each must be refused loudly at load, with a message that says why. A value that is accepted and silently ignored is a finding too: the operator believes it applies.

Then the behaviour: a file whose encode would not be smaller is not replaced; the search runs on every eligible file; bars are removed on every re-encode; a source below the floor is never encoded whatever the config says.

## 9. Two modes, one engine

- The one-shot CLI on a machine with no resident process, no data folder and no database (`instance.sh run` without `--data`): the line `run` prints afterwards names what landed in `/data`, read as `surfaces.md` B says (`config.json` and an empty `manual-encodes/` are by design; a `metadata.db` breaks the invariant).
- The one-shot CLI while the resident instance runs on the same folder: the lock, and what each side tells its operator.
- The watcher re-decides a changed file from a fresh scan: replace a planned file with different content under the same name and check the old plan is not applied to it.

## 10. The dashboard reports, it does not control

- The route list: anything that is not a GET.
- Every button and link on every page: does any start, cancel or reconfigure work?
- The terminal UI is the control surface: everything it can do is listed in the ledger with the rule it could loosen.

## 11. No secrets, no personal data

- Grep the instance's log, data folder and the dashboard's network traffic for the token.
- What does the log record about the library (full paths, names)? That is expected locally; note anything that leaves the machine (telemetry, update checks: watch the container's outbound connections for a while with the instance idle).

## 12. No unsupported claim in a doc

Covered by the documents section of `surfaces.md`.

## The edge cases AGENTS.md names

Each is a ledger row, hit by a probe above or by the walk:

- An empty folder, and a folder with no eligible file.
- Unicode, spaces and very long paths.
- Windows and POSIX paths.
- A crash or kill mid-write.
- A full disk.
- A missing or too-old binary.
- A multi-hour or multi-gigabyte file (real media).
- Two encoders, or the watcher and a manual encode, at once.
- 10-bit sources.
- HDR sources.
- A file that changes while it is read.
