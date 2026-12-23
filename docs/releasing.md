# Releasing

This document covers how a version number is chosen, how a release is cut, and how a released version is fixed after `main` has moved on ([#842](https://github.com/bennischober/ShrinkRay/issues/842)). The first two sections bind every pull request; the rest is the maintainer's procedure.

## The version rule

- A release is an annotated tag `vX.Y.Z` on a commit whose `pyproject.toml` names `X.Y.Z`.
- Before 1.0, a minor release (`0.Y.0`) may change or break behaviour, and its CHANGELOG bullet then says what the operator must do. A patch release (`0.Y.Z`) only fixes what `0.Y.0` ships.
- **A patch can always be rolled back to the release before it.** It adds or changes no CLI flag, config key, API field or route, metric, default or database migration. A fix that needs one of those makes the release a minor.
- **`## [Unreleased]` names the next release's class.** Any `Added`, `Changed` or `Removed` bullet makes it a minor; only `Fixed` and `Docs` bullets keep it a patch. Two consequences:
  - A fix that changes an interface goes under `Changed`, never `Fixed`. The `starting` field that [#825](https://github.com/bennischober/ShrinkRay/pull/825) added to `/api/status` is an example.
  - A change to nothing an installed ShrinkRay does (docs, CI, development scripts) goes under `Docs`.

## Keeping the patch path open

Releases come from `main`, so a patch can only be cut while `main` is patch-class. In December 2026 a patch milestone was planned against a `main` that had carried new behaviour for two weeks, and it had to be folded into the next minor ([#842](https://github.com/bennischober/ShrinkRay/issues/842)).

- **Release before you break.** Consider the first minor-class bullet since the last release. If `## [Unreleased]` already holds a `Fixed` bullet, or a patch milestone is open, that PR waits for the maintainer (`needs-human-review`; AGENTS.md Part II, "Merging and human review").
  - The maintainer either tags the patch first, or merges and folds the patch milestone into the minor.
  - If the patch is cut first, the parked PR then merges `main` and moves its bullet into the new `## [Unreleased]`.
- **Milestones.** A version milestone is one planned release, titled `vX.Y.Z — <theme>`.
  - A patch milestone is opened only while `## [Unreleased]` on its branch is patch-class. Folding one means moving its issues to the minor and closing it with a note.
  - A version milestone is closed by its tag (or by a fold), never because it is empty.
  - A milestone named after a theme, not a version, is not a release, and none of this applies to it.

## Cutting a release

1. **The release PR.** Open a `chore/release-X.Y.Z` PR on the branch the release comes from (`main`, or `release/X.Y` below). It:
   - sets `pyproject.toml`'s `version` and the literal `__version__` fallback in `src/shrinkray/__init__.py` together, because bumping one leaves the other lying; `tests/test_docs_alignment.py::TestVersionFallbackMatchesPyproject` fails the gate when they disagree;
   - runs `uv lock`, so `uv.lock` names the new version;
   - updates the README's image pin, which `tests/test_docs_alignment.py` requires to name the project version;
   - renames `## [Unreleased]` to `## [X.Y.Z] - YYYY-MM-DD`, puts a fresh empty `## [Unreleased]` above it, and adds `[X.Y.Z]: https://github.com/bennischober/ShrinkRay/releases/tag/vX.Y.Z` at the top of the link block;
   - checks that `uv run python tools/release_notes.py vX.Y.Z` prints that section, not the fallback.
2. **The tag.** Only the maintainer pushes a release tag, on the release PR's merge commit:
   ```
   git tag -a vX.Y.Z -m "ShrinkRay X.Y.Z" <merge sha>
   git push origin vX.Y.Z
   ```
3. **The release job.** `release.yml` first runs `tools/release_tag.py`. It refuses a tag that is not exactly `vX.Y.Z`, does not name the `pyproject.toml` version, or is older than the newest release tag.
   - A refused tag publishes nothing: delete it, fix the cause, tag again.
   - Otherwise the job runs the gate, publishes the wheel and the GitHub release (the CHANGELOG section is its notes), smoke-tests the image, and pushes `:vX.Y.Z` and `:latest`.
   - When it succeeds, close the version milestone.

## Fixing a released version (maintenance branch)

Use a maintenance branch only when the latest release needs a fix now (a security or data-loss defect) and `main` is minor-class and not ready to release. Only the latest release line is maintained ([SECURITY.md](../SECURITY.md)); the tag check refuses an older one.

1. **The branch.** The maintainer creates `release/X.Y` from the newest `vX.Y.Z` tag and pushes it.
   - The branch runs its own copies of the workflows: a PR uses the workflow files in its merge commit, and a tag uses the ones in the tagged commit.
   - So if the tag is older than the release-infrastructure commit, the branch has no CI and no tag check until its first PR cherry-picks that commit. Find it with `git log --oneline -S'release/**' -- .github/workflows/ci.yml`.
2. **The backport.** The fix lands on `main` first, through the normal process.
   - Branch `backport/X.Y/<N>-<slug>` from `release/X.Y`, then run `git cherry-pick -x -m 1 <the PR's merge commit>`. PRs land as merge commits, and `-m 1` takes the PR's net change.
   - Move the CHANGELOG bullet into the branch's `## [Unreleased]`.
   - The backport PR targets the maintenance branch (`gh pr create --base release/X.Y`), says `Refs #N`, not `Closes #N`, and a human merges it.
3. **The patch.** Cut and tag on `release/X.Y` as above.
4. **Back to `main`.** A PR on `main` brings the release over: the `## [X.Y.Z]` section and its link reference, the shipped bullets removed from `main`'s `## [Unreleased]`, and the version files, `uv.lock` (run `uv lock`) and the README pin set to `X.Y.Z`.

The branch is never merged into `main`, and it ends when the next minor ships.
