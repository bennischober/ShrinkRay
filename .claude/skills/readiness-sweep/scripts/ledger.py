#!/usr/bin/env python3
"""Builds the sweep's ledger.md from what the earlier steps produced.

    ledger.py [--scope NAME]

Reads <workspace>/inventory.md, <workspace>/regressions/INDEX.md, the probes
in references/probes.md and the dashboard states in references/surfaces.md,
and writes <workspace>/ledger.md from references/ledger-template.md with one
empty row per item. The rows are filled in by hand as the sweep goes; this
only saves typing them.

It refuses to overwrite an existing ledger: that file is the sweep's memory,
and a resumed session that rebuilt it would lose every result already in it.

With --scope, inventory, state and probe rows outside the scope are still
written, pre-filled as "not covered: outside scope <name>", so the report's
coverage table counts them instead of losing them. Regression rows are left
empty: whether a closed issue touches the scope is decided by reading it.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
REPO = Path(
    subprocess.run(
        ["git", "-C", str(HERE), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
)

# Which inventory sections and probe groups belong to which scope.
SCOPES = {
    "cli": ("CLI", "Config keys", "Verdict", "Hard invariants", "Environment variables"),
    "resident": (
        "Server routes",
        "Config keys",
        "Environment variables",
        "Verdict",
        "Hard invariants",
    ),
    "dashboard": ("Dashboard", "Server routes", "Verdict", "Hard invariants"),
    "tui": ("Terminal UI", "Config keys"),
    "docs": ("Documents", "Deployment files", "Environment variables"),
    "probes": ("Hard invariants",),
    "regressions": (),
}


def refuse_beside_another_sweep() -> None:
    """lib.sh's guard: without SWEEP, never resolve CURRENT while another workspace may be in use."""
    if os.environ.get("SWEEP"):
        return
    check = subprocess.run(["bash", str(Path(__file__).with_name("lib.sh")), "guard"], check=False)
    if check.returncode:
        sys.exit(check.returncode)


def workspace() -> Path:
    refuse_beside_another_sweep()
    if os.environ.get("SWEEP"):
        return Path(os.environ["SWEEP"])
    pointer = REPO / "test_media" / "_sweep" / "CURRENT"
    if not pointer.is_file():
        sys.exit("ledger.py: no workspace - run scripts/preflight.sh --new")
    return pointer.parent / pointer.read_text().strip()


def inventory_rows(path: Path) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    section = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            section = line[3:].split(" (")[0].split(" - ")[0].strip()
        elif line.startswith("- [ ] "):
            rows.append((section, line[6:].replace("|", "/")))
        elif "INVENTORY ERROR" in line:
            # the sweep edits no tracked file (SKILL.md ground rules): the gap
            # becomes a row to fill by hand, never a ledger that is not written
            print(
                f"ledger.py: inventory section '{section}' did not complete - its row says what to do",
                file=sys.stderr,
            )
            rows.append(
                (
                    section,
                    "INVENTORY ERROR: this section's reader failed - list its items here by hand "
                    "from the code, and name the script's gap in the report's follow-up work",
                )
            )
    return rows


def probe_rows() -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    group = ""
    for line in (SKILL / "references" / "probes.md").read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            group = line[3:].strip()
        elif line.startswith("- ") and group and not group.startswith("How"):
            text = re.sub(r"\*\*|`", "", line[2:]).replace("|", "/")
            rows.append((group, text[:160] + ("..." if len(text) > 160 else "")))
    return rows


def state_rows() -> list[str]:
    """Resident mode's lifecycle steps (section C) and the dashboard's states (section D)."""
    text = (SKILL / "references" / "surfaces.md").read_text(encoding="utf-8")
    try:
        lifecycle = text.split("Lifecycle, each step", 1)[1].split("\n\n", 2)[1]
        # the states themselves, not the recipes for reaching them that follow
        states = (
            text.split("**States.**", 1)[1].split("**Truth.**", 1)[0].split("How to reach", 1)[0]
        )
    except IndexError:  # a heading moved: handled as "no rows" below
        lifecycle = states = ""
    rows = [
        "C. " + re.sub(r"^\d+\.\s*", "", line).strip()
        for line in lifecycle.splitlines()
        if re.match(r"\d+\. ", line)
    ]
    rows += ["D. " + line[2:].strip() for line in states.splitlines() if line.startswith("- ")]
    if not rows:
        print("ledger.py: no states found in surfaces.md - its headings moved", file=sys.stderr)
        rows = [
            "C/D. STATES NOT READ: surfaces.md's headings moved - enter the states of its "
            "sections C and D here by hand, and name the gap in the report's follow-up work"
        ]
    return [row.replace("|", "/")[:200] for row in rows]


# Probe groups (headings of references/probes.md, by their leading number)
# each scope has to run; the rest are pre-marked outside it.
PROBE_GROUPS = {
    "cli": ("1", "2", "3", "4", "5", "6-8", "9", "11", "The edge cases"),
    "resident": ("1", "2", "3", "4", "5", "6-8", "9", "10", "11", "The edge cases"),
    "dashboard": ("3", "5", "10", "11"),
    "tui": ("6-8", "10"),
    "docs": ("12",),
    "probes": None,  # all of them
    "regressions": (),
}
# Documents a scope is judged against, by path prefix.
SCOPE_DOCUMENTS = {
    "dashboard": ("DESIGN.md", "ui/"),
    "tui": ("docs/tui.md",),
    "cli": ("README.md", "docs/encode-decision.md"),
    "resident": ("README.md", "docs/docker.md", "docs/encode-decision.md"),
}


def in_scope(scope: str | None, label: str, item: str = "") -> bool:
    if scope is None or any(label.startswith(prefix) for prefix in SCOPES[scope]):
        return True
    return label.startswith("Documents") and item.startswith(SCOPE_DOCUMENTS.get(scope, ()))


def probe_in_scope(scope: str | None, group: str) -> bool:
    if scope is None or PROBE_GROUPS[scope] is None:
        return True
    # numbered groups match by their number exactly ("1" is not "10"); named
    # ones by their opening words
    head = group.split(".")[0]
    return any(
        head == wanted or (not wanted[0].isdigit() and group.startswith(wanted))
        for wanted in PROBE_GROUPS[scope]
    )


def count(ledger: Path) -> int:
    """The report's coverage table, counted from the ledger's rows.

    How: "ran" counts as Ran, "read" as Read only. A row without one, with an
    empty result, or whose result says "not covered" or "cannot verify",
    counts as Not covered - so the three add up to Rows. Issues collects the #N and draft references in Result.
    """
    if not ledger.is_file():
        sys.exit(f"ledger.py: {ledger} does not exist")
    table: dict[str, list] = {}
    order: list[str] = []
    part = ""
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            part = line[3:].strip()
            continue
        if not line.startswith("| ") or line.startswith("|---"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if cells[0] in ("Surface", "State", "Invariant", "Issue", ""):
            continue
        # A step that names an outcome ("no, could not reach it", "-") is not
        # a step that was done.
        done = lambda cell: bool(cell) and not re.match(r"(-|no\b|not\b)", cell.lower())  # noqa: E731
        if part.startswith("Inventory"):
            key, how, result = cells[0], cells[2], cells[3]
        elif part.startswith("States"):
            key, how, result = "States", ("ran" if done(cells[1]) else ""), cells[4]
        elif part.startswith("Probes"):
            key, how, result = "Probes", cells[2], cells[3]
        elif part.startswith("Regressions"):
            key, how, result = "Regressions", ("ran" if done(cells[2]) else ""), cells[4]
        else:
            continue
        if key not in table:
            table[key] = [0, 0, 0, 0, set()]
            order.append(key)
        row = table[key]
        row[0] += 1
        # only a finished row with an outcome counts: an empty result is a row
        # not yet done, and "cannot verify" is a row that could not show anything
        unfinished = not result or re.search(r"not covered|cannot verify", result.lower())
        if unfinished or how not in ("ran", "read"):
            row[3] += 1
        elif how == "ran":
            row[1] += 1
        else:
            row[2] += 1
        row[4].update(re.findall(r"(?:#\d+|draft \d+)", result))
    print("| Ledger section | Rows | Ran | Read only | Not covered | Issues |")
    print("|---|---|---|---|---|---|")
    for key in order:
        rows, ran, read, missing, refs = table[key]
        print(f"| {key} | {rows} | {ran} | {read} | {missing} | {', '.join(sorted(refs)) or '-'} |")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--scope", choices=sorted(SCOPES))
    parser.add_argument(
        "--count", action="store_true", help="print the report's coverage table from ledger.md"
    )
    args = parser.parse_args()
    work = workspace()
    target = work / "ledger.md"
    if args.count:
        return count(target)
    if target.exists():
        sys.exit(
            f"ledger.py: {target} exists - it holds this sweep's results; edit it, do not rebuild it"
        )
    inventory = work / "inventory.md"
    if not inventory.is_file():
        sys.exit("ledger.py: run scripts/inventory.sh > <workspace>/inventory.md first")

    outside = f"not covered: outside scope {args.scope}"
    template = (SKILL / "references" / "ledger-template.md").read_text(encoding="utf-8")
    head = template.split("## Inventory rows", 1)[0]
    # the durable record of which workspace this is: a resumed session takes
    # it from here, because CURRENT may point at another sweep's workspace
    head = head.replace(
        "## Subject",
        f"Workspace: `{work.resolve()}` - name: `{work.resolve().name}`. When resuming, every script call runs with `SWEEP='{work.resolve()}'` unless `test_media/_sweep/CURRENT` holds that name.\n\n## Subject",
        1,
    )
    parts = [head]

    parts.append(
        "## Inventory rows\n\n| Surface | Item | How | Result | Evidence |\n|---|---|---|---|---|"
    )
    for section, item in inventory_rows(inventory):
        result = "" if in_scope(args.scope, section, item) else outside
        parts.append(f"| {section} | {item} |  | {result} |  |")

    scope_has_states = args.scope in (None, "dashboard", "resident")
    parts.append(
        "\n## States (dashboard and resident mode)\n\n"
        "| State | Produced | Captured | Checked against truth | Result |\n|---|---|---|---|---|"
    )
    for state in state_rows():
        parts.append(f"| {state} |  |  |  | {'' if scope_has_states else outside} |")

    parts.append(
        "\n## Probes\n\n| Invariant | Probe | How | Result | Evidence |\n|---|---|---|---|---|"
    )
    for group, probe in probe_rows():
        result = "" if probe_in_scope(args.scope, group) else outside
        parts.append(f"| {group} | {probe} |  | {result} |  |")

    parts.append(
        "\n## Regressions\n\n| Issue | Fix in HEAD | Reproduction re-run | Each acceptance criterion | Result | Evidence |\n"
        "|---|---|---|---|---|---|"
    )
    index = work / "regressions" / "INDEX.md"
    if index.is_file():
        for line in index.read_text(encoding="utf-8").splitlines():
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if line.startswith("| #") and len(cells) >= 5:
                number, _closed, fix, labels, title = cells[:5]
                # in a scoped sweep, whether a closed issue touches the scope is a
                # judgement made by reading it; the labels alone do not say
                parts.append(f"| {number} {title} ({labels}) | {fix} |  |  |  |  |")
    else:
        parts.append("| (run issues.py regressions first) | | | | | |")

    tail = template.split("## Seen, not verified", 1)[1]
    parts.append("\n## Seen, not verified" + tail)
    target.write_text("\n".join(parts) + "\n", encoding="utf-8")
    rows = sum(1 for part in parts if part.startswith("| ") and not part.startswith("| State |"))
    print(
        f"{target}: {rows} rows"
        + (f" ({args.scope} scope; the rest pre-marked not covered)" if args.scope else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
