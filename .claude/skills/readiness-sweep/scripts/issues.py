#!/usr/bin/env python3
"""Fetches the issues a sweep has to know about, into the sweep's workspace.

    issues.py known
        Every open issue as "number<TAB>labels<TAB>title" in known-open.tsv, to
        grep before drafting a finding that may already be filed.

    issues.py regressions [--since YYYY-MM-DD] [--tracking N]...
        Every issue closed since the date, plus every closed issue in a
        tracking issue's task list ("- [x] #123"; a number mentioned in prose is
        not a child). Writes regressions/<N>.md (title, labels, when
        and by which commit it was closed, the full body with its reproduction
        and acceptance criteria) and regressions/INDEX.md, the ledger rows for
        the regression pass. For each it says whether the closing commit is part
        of HEAD: an issue whose fix is not in the build under test cannot be
        re-verified on it.

Standard library plus the `gh` CLI. It uses `gh api` throughout: in this
repository `gh issue view N` without --json fails on a retired Projects field.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO = Path(
    subprocess.run(
        ["git", "-C", str(Path(__file__).parent), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
)
SWEEP_ROOT = REPO / "test_media" / "_sweep"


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
    pointer = SWEEP_ROOT / "CURRENT"
    if not pointer.is_file():
        sys.exit("issues.py: no workspace yet - run scripts/preflight.sh --new")
    return SWEEP_ROOT / pointer.read_text().strip()


def gh_text(*args: str) -> str:
    result = subprocess.run(
        ["gh", "api", *args], capture_output=True, text=True, cwd=REPO, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip()[:300])
    return result.stdout


def gh(path: str) -> Any:
    return json.loads(gh_text(path))


def pages(path: str) -> list[dict[str, Any]]:
    """Every item of a paginated list.

    `gh api --paginate` prints one JSON array per page, back to back; older gh
    versions have no --slurp to merge them, so the arrays are decoded in turn.
    """
    text = gh_text("--paginate", path)
    decoder = json.JSONDecoder()
    items: list[dict[str, Any]] = []
    position = 0
    while position < len(text):
        while position < len(text) and text[position].isspace():
            position += 1
        if position >= len(text):
            break
        page, position = decoder.raw_decode(text, position)
        items.extend(page)
    return items


def closing_facts(slug: str, number: int) -> tuple[str | None, list[int]]:
    """The commit that closed the issue, and the merged pull requests that mention it.

    An issue closed by hand records no commit; the merged pull requests that
    reference it are then the only trail to its fix.
    """
    commit = None
    merged: list[int] = []
    for event in pages(f"repos/{slug}/issues/{number}/timeline?per_page=100"):
        if event.get("event") == "closed":
            commit = event.get("commit_id") or None
        source = (event.get("source") or {}).get("issue") or {}
        if event.get("event") == "cross-referenced" and (source.get("pull_request") or {}).get(
            "merged_at"
        ):
            merged.append(source["number"])
    return commit, sorted(set(merged))


def pr_in_head(slug: str, number: int) -> bool:
    merge = gh(f"repos/{slug}/pulls/{number}").get("merge_commit_sha")
    return bool(merge) and in_head(merge)


def in_head(commit: str) -> bool:
    return (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", commit, "HEAD"],
            cwd=REPO,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def known(slug: str, work: Path) -> None:
    issues = [
        issue
        for issue in pages(f"repos/{slug}/issues?state=open&per_page=100")
        if "pull_request" not in issue
    ]
    lines = [
        f"{issue['number']}\t{','.join(label['name'] for label in issue['labels'])}\t{issue['title']}"
        for issue in issues
    ]
    (work / "known-open.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{len(lines)} open issues -> {work / 'known-open.tsv'}")


def regressions(slug: str, work: Path, since: str | None, tracking: list[int]) -> None:
    out = work / "regressions"
    out.mkdir(parents=True, exist_ok=True)
    numbers: set[int] = set()
    if since:
        for issue in pages(
            f"repos/{slug}/issues?state=closed&since={since}T00:00:00Z&per_page=100"
        ):
            if "pull_request" not in issue and (issue.get("closed_at") or "") >= since:
                numbers.add(issue["number"])
    for parent in tracking:
        body = gh(f"repos/{slug}/issues/{parent}").get("body") or ""
        for line in body.splitlines():
            if re.match(r"\s*[-*] \[[ xX]\]", line):
                numbers.update(int(match) for match in re.findall(r"#(\d+)", line))
        numbers.discard(parent)

    rows: list[str] = []
    still_open: list[int] = []
    unreadable: list[int] = []
    print(f"reading {len(numbers)} issues and their timelines (about 2 s each)...", file=sys.stderr)
    for done, number in enumerate(sorted(numbers), start=1):
        if done % 10 == 0:
            print(f"  {done}/{len(numbers)}", file=sys.stderr)
        try:
            issue = gh(f"repos/{slug}/issues/{number}")
        except RuntimeError as error:
            # never dropped: an issue missing from the index would be missing
            # from the ledger, and nobody would see it was not verified
            print(f"  #{number}: could not be read ({error})", file=sys.stderr)
            unreadable.append(number)
            continue
        if "pull_request" in issue:
            continue
        if issue["state"] != "closed":
            still_open.append(number)
            continue
        reason = issue.get("state_reason") or "completed"
        commit, merged = closing_facts(slug, number)
        linked = ", ".join(f"#{pr}" for pr in merged) or "none"
        if reason != "completed":
            fix = f"closed as {reason}: a decision, check the docs reflect it"
        elif commit is None and merged:
            # closed by hand: the merged pull requests that mention it are the
            # trail. Their merge commits say whether that work is in HEAD -
            # though not that it was the fix; the reproduction decides that.
            present = [pr for pr in merged if pr_in_head(slug, pr)]
            if present:
                fix = f"probably yes: closed by hand; merged PRs in HEAD: {', '.join(f'#{pr}' for pr in present)}"
            else:
                fix = f"NO: closed by hand; none of the merged PRs that mention it ({linked}) is in HEAD"
        elif commit is None:
            fix = "unknown: closed by hand, no commit and no merged PR recorded - re-run its reproduction"
        elif in_head(commit):
            fix = f"yes ({commit[:8]})"
        else:
            fix = f"NO ({commit[:8]}) - cannot be verified on this build"
        labels = ", ".join(label["name"] for label in issue["labels"])
        (out / f"{number}.md").write_text(
            f"# #{number} {issue['title']}\n\n"
            f"- closed: {issue['closed_at']} ({reason})\n"
            f"- closing commit: {commit or 'none recorded'}; in HEAD: {fix}\n"
            f"- merged pull requests that mention it: {linked} (read them only after re-running the reproduction)\n"
            f"- labels: {labels}\n\n"
            f"{issue.get('body') or ''}\n",
            encoding="utf-8",
        )
        title = issue["title"].replace("|", "/")[:90]
        rows.append(f"| #{number} | {issue['closed_at'][:10]} | {fix} | {labels} | {title} |  |  |")

    # an issue that could not be read still gets its row: unverified, visibly
    rows += [
        f"| #{number} | ? | COULD NOT BE READ - run issues.py again | ? | ? |  |  |"
        for number in unreadable
    ]
    index = [
        "# Regression rows",
        "",
        "One row per closed issue. Re-run each issue's own reproduction on the instance and check its acceptance "
        "criteria one by one, before reading the pull request that closed it. The result column takes: "
        "still fixed / REGRESSED / cannot verify (why).",
        "",
        "| issue | closed | fix in HEAD | labels | title | result | evidence |",
        "|---|---|---|---|---|---|---|",
        *rows,
        "",
        f"Referenced and still open (known, not regressions): {', '.join(f'#{n}' for n in still_open) or 'none'}",
    ]
    (out / "INDEX.md").write_text("\n".join(index) + "\n", encoding="utf-8")
    print(
        f"{len(rows)} closed issues -> {out / 'INDEX.md'} ({len(still_open)} referenced issues are still open)"
    )
    if unreadable:
        print(
            f"WARNING: {len(unreadable)} issue(s) could not be read and are rows marked COULD NOT BE READ: "
            + ", ".join(f"#{n}" for n in unreadable),
            file=sys.stderr,
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("known")
    regression_parser = commands.add_parser("regressions")
    regression_parser.add_argument("--since")
    regression_parser.add_argument("--tracking", type=int, action="append", default=[])
    args = parser.parse_args()
    slug = subprocess.run(
        ["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
        capture_output=True,
        text=True,
        cwd=REPO,
        check=True,
    ).stdout.strip()
    work = workspace()
    if args.command == "known":
        known(slug, work)
    else:
        if not args.since and not args.tracking:
            parser.error("give --since and/or --tracking")
        regressions(slug, work, args.since, args.tracking)
    return 0


if __name__ == "__main__":
    sys.exit(main())
