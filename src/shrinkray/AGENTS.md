# src/shrinkray — package internals

Why this file: the layering is machine-enforced, so which module a change lands in
IS the design decision. Root AGENTS.md owns the product rules and the gate; this
file is the module map plus the rules that bind the whole package. `engine/`,
`server/` and `tools/` each carry their own file — read it before editing them.
`models/` holds two JSON data files (the libvmaf v0.6.1 and 4K SVM models) and no Python module, so it earns none.

## MODULE MAP (root level)

| Question | Module | Notes |
|---|---|---|
| CLI commands, tables, progress | `__main__.py` | typer: `encode`, `plan`, `serve` (+ hidden `app`), `setup`, `retained`, `doctor`; no business logic |
| The terminal UI (`shrinkray setup`) | `tui.py` | Textual: edits config.json through `Conf` (invalid values are never written), warns on fingerprint settings, switches the pause; a front end beside `server`, never importing it (#252) |
| Config schema, defaults, flat facade | `config.py` | pydantic sections + `Conf`; loading has no side effects; the product rules are validators (floors raise-only, `av1` rejected as a candidate, output encoder is SVT-AV1 only — `svt_av1` for 8-bit sources, `svt_av1_10bit` for deeper ones) and deprecated keys are accepted (most with a warning; `handbrake.preset` is accepted and ignored) |
| sqlite schema, migrations, queries | `db.py` | `SCHEMA_VERSION`, `MIGRATIONS`, `prune_missing`, `kept_originals` (version-keyed operator-kept restores, #776), `files.from_swap` (marks the catalog row a swap wrote for its output, kept when a scan rewrites the same bytes, #1037); every write path ends in an explicit `commit()` so WAL readers never block (several batch multiple statements before that commit); legacy columns stay unread, never dropped (#605) |
| Swap-in-place, retained originals | `replace.py` | `stage`/`swap`/`recover`/`restore_original`; `RETAINED_SUFFIX` (`.shrinkray-original`), `RESTORE_ASIDE_SUFFIX` (`.shrinkray-previous`, the smaller version a restore keeps aside) and `RESTORE_MARKER_SUFFIX` (`.shrinkray-restore`, the in-flight restore marker); two same-directory renames (source -> retained, staged -> source); its only `unlink` is `_discard` on a temporary file (staging copy, restore marker or refused in-place output), never a source |
| Batch resume + result persistence | `service.py` | `record_plan`, `save_encode`, `save_skip`, `doctor`, `all_problems`; `swap_encode_into_place`/`publish_output`/`settle_partial` own the retain-and-swap outcome; `MirroredLayout` maps `$SHRINKRAY_WATCH_OUTPUT` |
| Failure bundles | `telemetry.py` | `save_failure` -> `logs/` beside the db file; best-effort by design |
| Logging | `logger.py` | loguru; `log`, `log_warning`, `log_error` |
| Scan-time conversions | `engine/scan.py` | size/time/progress helpers moved here when `helpers.py` dissolved (#227); `__main__.py` keeps `calc_time` |

`doctor` and `retained` resolve the database `--db` first, else `metadata.db`
beside `$SHRINKRAY_CONFIG` when set (the instance database — they work in the
container without flags, #789), else `metadata.db` in the cwd; `serve` defaults
to `metadata.db` in the cwd, `encode` and `plan` are stateless without `--db` (no
database is created or recorded in; an existing instance database is still checked
read-only for an operator-kept original), and `setup` works in the state folder
(`state_dir_for_cli`). The Typer callback seeds `$SHRINKRAY_CONFIG` from
`$SHRINKRAY_CONFIG_SEED` before every command (#247). `py.typed` (PEP 561, forced into the wheel) and the two VMAF model
JSONs (`models/vmaf_v0.6.1.json`, `models/vmaf_4k_v0.6.1.json`) ship as package
data — the models are read from `tools/vmaf.py` and copied into a temp workdir per
measurement, never edited. `__init__.py` reads `__version__` from installed package
metadata with a literal fallback for direct src-tree runs; a release bumps that
fallback together with `pyproject.toml`.

## LAYER RULES (`pyproject.toml`, enforced by `uv run lint-imports`)

Layers, highest to lowest: `__main__ > (server | tui) > service > engine > tools >
db > config > logger`; `server` and `tui` are independent siblings (#252). A second, forbidden-imports contract keeps `db`/`config`/`logger`/
`telemetry` from importing anything above them. Exactly one exemption exists:
`shrinkray.db -> shrinkray.engine.crop`, a `TYPE_CHECKING`-only annotation for the
crop summary (`db.py`) — annotation-only, never a runtime import. A module in the
wrong layer is a red gate, not a review comment.

## CONVENTIONS

- The engine decides. Anything that measures, predicts or skips lives under
  `engine/`; `__main__.py` and `server/jobs.py` both drive `plan_quality` /
  `encode_with_quality` and differ only in how they render progress.
- Constants are single-home and derived: the VMAF default lives in `config.py` (so the
  `quality.target_vmaf` key can default to it; `engine/search.py` re-exports it, #252) and
  the CRF range in `engine/search.py`; the HDR floor is computed from them in
  `engine/encoders.py`.
  Never restate a literal in a CLI option default or an API model.
- `Conf` is flat (`config.handbrake_encoder_preset`); there is no nested access
  path outside the pydantic model. `tools/process.apply_config(conf)` is the one
  entry-point hook — the CLI, `run_app` and each job executor call it.
- Tests are flat `tests/test_*.py` (there is no `tests/engine/` mirror), and they
  patch the LOOKUP home — `shrinkray.engine.pipeline.find_handbrake`,
  `shrinkray.engine.watch.find_handbrake` — never `tools.handbrake`.

## GOTCHAS

- A new eligibility gate must land in BOTH `engine/plan.py` and `engine/pipeline.py`:
  `plan` predicts, `encode` decides, and the two must agree (see `engine/AGENTS.md`).
- An unknown codec or height is probed, never excluded (`engine/plan.py`):
  an unreadable value must not silently drop a file.
- `--quality/--fixed` is a hidden no-op pair kept for one release (#202); there is
  no fixed-preset path left to restore.
- `engine/pipeline.py` and `server/app.py` are the two files
  where a small edit changes what every path measures — open an issue first.
- `docs/decisions/0001-module-layout.md` predates `engine/identity.py`,
  `engine/pause.py` and `engine/progress.py`, and its "tests mirror the layout"
  line is stale (the suite is flat `tests/test_*.py`); the live rules are the
  import-linter contracts in `pyproject.toml` and this file.
