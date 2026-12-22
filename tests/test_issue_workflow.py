"""The issue workflow is the process: its control flow, its labels and the AGENTS.md sections it
points at.

`.claude/workflows/issue.js` holds the general process; what is specific to this repo its agents
read in AGENTS.md (Part I how to work, Part II this project). The tests that run the script with
fake agents need Node; without it they are skipped. The static tests always run.
"""

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = sorted((ROOT / ".claude" / "workflows").glob("*.js"))
SCRIPT = ROOT / ".claude" / "workflows" / "issue.js"
AGENTS = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
NODE = shutil.which("node")
SHA = "a" * 40
SHA2 = "b" * 40
SHA3 = "c" * 40
SHA4 = "d" * 40
FINDING = [{"n": 1, "place": "README.md", "scenario": "s", "suggestion": "s"}]


def _parts() -> dict[str, str]:
    pieces = re.split(r"^# Part (I|II):.*$", AGENTS, flags=re.M)
    return dict(zip(pieces[1::2], pieces[2::2], strict=False))


def _headings(part: str) -> list[str]:
    return re.findall(r"^#{2,3} (.+)$", _parts().get(part, ""), flags=re.M)


def run(**agents: dict | None) -> tuple[dict, list[dict]]:
    """Runs the script with fake agents; `agents` replaces answers by label (run_issue_workflow.mjs)."""
    if NODE is None:
        raise unittest.SkipTest("needs Node")
    done = subprocess.run(
        [
            NODE,
            str(ROOT / "tests" / "run_issue_workflow.mjs"),
            str(SCRIPT),
            json.dumps({"agents": agents}),
        ],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    return out["result"], out["calls"]


def labels_of(calls: list[dict]) -> list[str]:
    return [c["opts"]["label"] for c in calls]


class TestWorkflowText(unittest.TestCase):
    def test_agents_md_has_every_part_the_workflow_names(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        numbered = set(re.findall(r"Part I, (\d+)", script))
        named = set(re.findall(r"AGENTS\.md Part II \(([^)]+)\)", script))
        self.assertTrue(numbered)
        self.assertTrue({"Commands", "Layout", "Edge cases", "Merging and human review"} <= named)
        part_one = "\n".join(_headings("I"))
        part_two = _headings("II")
        for number in numbered:
            self.assertRegex(part_one, rf"(?m)^{number}\. ", f"no section {number} in Part I")
        for name in named:
            self.assertIn(name, part_two, f"no section {name} in Part II")

    def test_a_workflow_names_nothing_specific_to_shrinkray(self) -> None:
        forbidden = re.compile(
            r"shrinkray|pytest|tools/gate|uv sync|npm ci|encode-decision|pull_request_template|"
            r"src/|tests/|docs/releasing|CONTRIBUTING\.md",
            flags=re.I,
        )
        for path in WORKFLOWS:
            hits = [
                f"{n}: {line[:120]}"
                for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                if forbidden.search(line)
            ]
            self.assertFalse(
                hits,
                f"{path.name} names this repo; keep repo facts in AGENTS.md Part II:\n"
                + "\n".join(hits),
            )

    def test_the_docs_name_workflows_that_exist(self) -> None:
        docs = [
            "AGENTS.md",
            "CONTRIBUTING.md",
            "README.md",
            ".github/pull_request_template.md",
            "docs/releasing.md",
            "tests/AGENTS.md",
        ]
        mentioned = 0
        for doc in docs:
            path = ROOT / doc
            if not path.exists():
                continue
            named = set(
                re.findall(r"\.claude/workflows/[\w-]+\.js", path.read_text(encoding="utf-8"))
            )
            mentioned += len(named)
            missing = [name for name in named if not (ROOT / name).is_file()]
            self.assertFalse(missing, f"{doc} names missing workflow(s): {missing}")
        self.assertGreater(mentioned, 0)

    def test_workflow_config_and_labels(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("forge: 'github'", script)
        self.assertIn("mainBranch: 'main'", script)
        for label in ("review-open", "needs-human-review", "needs-decision"):
            self.assertIn(f"'{label}'", script)
        self.assertIn("maxRounds: 5", script)

    def test_tmp_is_gitignored(self) -> None:
        ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn(".tmp/", [line.strip() for line in ignored])


@unittest.skipUnless(NODE, "needs Node")
class TestIssueWorkflow(unittest.TestCase):
    def test_clean_round_merges_after_one_round(self) -> None:
        result, calls = run()
        self.assertEqual((result["outcome"], result["rounds"], result["pr"]), ("merged", 1, "12"))
        self.assertEqual(labels_of(calls), ["implement #12", "review #12 r1", "merge #12 a1"])
        review_prompt = calls[1]["prompt"]
        self.assertIn(f"commit to review: {SHA}", review_prompt)
        self.assertIn("Independent review", review_prompt)
        self.assertIn("Brief check", review_prompt)
        self.assertIn("review-open", review_prompt)
        self.assertIn("post the comment first, then remove the label", review_prompt)

    def test_implement_failure_and_needs_decision_stop_before_review(self) -> None:
        for status in ("failed", "needs_decision"):
            with self.subTest(status=status):
                result, calls = run(**{"implement #12": {"status": status, "note": "stopped"}})
                self.assertEqual(result["outcome"], status)
                self.assertEqual(labels_of(calls), ["implement #12"])

    def test_implement_ready_with_bad_branch_worktree_or_pr_is_rejected(self) -> None:
        cases = {
            "branch": {"branch": "12-x"},
            "worktree": {"worktree": "/elsewhere"},
            "pr": {"pr": "not-a-number"},
            "head_sha": {"head_sha": "short"},
        }
        for field, override in cases.items():
            with self.subTest(field=field):
                result, calls = run(**{"implement #12": override})
                self.assertEqual(result["outcome"], "failed")
                self.assertIn("not reviewed", result["note"])
                self.assertEqual(labels_of(calls), ["implement #12"])

    def test_author_summary_is_not_in_the_review_prompt(self) -> None:
        _, calls = run(**{"implement #12": {"note": "AUTHOR-NOTE-SENTINEL-xyz"}})
        self.assertNotIn("AUTHOR-NOTE-SENTINEL-xyz", calls[1]["prompt"])

    def test_findings_answer_fix_then_clean_round_merges(self) -> None:
        result, calls = run(
            **{
                "review #12 r1": {"findings": FINDING},
                "answer #12 r1": {
                    "committed": True,
                    "head_sha": SHA2,
                    "answers_markdown": "1. fixed in " + SHA2,
                },
            }
        )
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 2))
        self.assertEqual(
            labels_of(calls),
            ["implement #12", "review #12 r1", "answer #12 r1", "review #12 r2", "merge #12 a1"],
        )
        self.assertIn(f"commit to review: {SHA2}", calls[3]["prompt"])
        self.assertIn(f"commit to review: {SHA}", calls[1]["prompt"])

    def test_answers_without_a_commit_still_repeat_the_review_round(self) -> None:
        result, calls = run(**{"review #12 r1": {"findings": FINDING}})
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 2))
        self.assertIn("answer #12 r1", labels_of(calls))
        self.assertIn("review #12 r2", labels_of(calls))
        self.assertIn(f"commit to review: {SHA}", calls[3]["prompt"])

    def test_an_invalid_report_does_not_pass_or_get_answered(self) -> None:
        for answer in ({"checks_run": False}, {"reviewed_commit": "f" * 40}, None):
            with self.subTest(answer=answer):
                override = {"review #12 r1": answer}
                result, calls = run(**override)  # type: ignore[arg-type]
                self.assertEqual((result["outcome"], result["rounds"]), ("merged", 2))
                self.assertEqual(
                    labels_of(calls),
                    ["implement #12", "review #12 r1", "review #12 r2", "merge #12 a1"],
                )

    def test_three_invalid_reports_park_without_merging(self) -> None:
        result, calls = run(**{f"review #12 r{n}": {"checks_run": False} for n in range(1, 4)})
        self.assertEqual(result["outcome"], "needs_human_review")
        self.assertIn("park #12", labels_of(calls))
        self.assertNotIn("merge #12 a1", labels_of(calls))
        self.assertFalse(any(label.startswith("answer") for label in labels_of(calls)))

    def test_five_rounds_with_findings_park_without_merging(self) -> None:
        result, calls = run(**{f"review #12 r{n}": {"findings": FINDING} for n in range(1, 6)})
        self.assertEqual(result["outcome"], "needs_human_review")
        self.assertEqual(result["rounds"], 5)
        self.assertIn("park #12", labels_of(calls))
        self.assertFalse(any(label.startswith("merge") for label in labels_of(calls)))
        self.assertIn("answer #12 r5", labels_of(calls))
        park_prompt = next(c["prompt"] for c in calls if c["opts"]["label"] == "park #12")
        self.assertIn("needs-human-review", park_prompt)
        self.assertIn("For the human reviewer", park_prompt)

    def test_needs_decision_during_review_stops_without_park_or_merge(self) -> None:
        result, calls = run(
            **{
                "review #12 r1": {"findings": FINDING},
                "answer #12 r1": {
                    "needs_decision": True,
                    "answers_markdown": "1. not changed, needs-decision: which?",
                },
            }
        )
        self.assertTrue(result["outcome"].startswith("needs_decision"))
        self.assertNotIn("park #12", labels_of(calls))
        self.assertFalse(any(label.startswith("merge") for label in labels_of(calls)))

    def test_needs_human_review_answer_parks_without_merging(self) -> None:
        result, calls = run(
            **{
                "review #12 r1": {"findings": FINDING},
                "answer #12 r1": {"needs_human_review": True, "note": "unfixable"},
            }
        )
        self.assertEqual(result["outcome"], "needs_human_review")
        self.assertIn("park #12", labels_of(calls))
        self.assertFalse(any(label.startswith("merge") for label in labels_of(calls)))

    def test_merge_needs_round_re_enters_review(self) -> None:
        result, calls = run(
            **{
                "merge #12 a1": {"status": "needs_round", "head_sha": SHA2, "note": "merged main"},
            }
        )
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 2))
        self.assertEqual(
            labels_of(calls),
            ["implement #12", "review #12 r1", "merge #12 a1", "review #12 r2", "merge #12 a2"],
        )
        self.assertIn(f"commit to review: {SHA2}", calls[3]["prompt"])

    def test_merge_attempts_are_bounded_and_park(self) -> None:
        result, calls = run(
            **{
                "merge #12 a1": {"status": "needs_round", "head_sha": SHA2, "note": "1"},
                "merge #12 a2": {"status": "needs_round", "head_sha": SHA3, "note": "2"},
                "merge #12 a3": {"status": "needs_round", "head_sha": SHA4, "note": "3"},
            }
        )
        self.assertEqual(result["outcome"], "needs_human_review")
        self.assertIn("park #12", labels_of(calls))
        self.assertEqual(labels_of(calls)[-2:], ["merge #12 a3", "park #12"])

    def test_merge_terminal_statuses_return_without_park(self) -> None:
        for status, expected in (
            ("needs_human_review", "needs_human_review"),
            ("merge_refused", "merge_refused"),
            ("failed", "failed"),
        ):
            with self.subTest(status=status):
                result, calls = run(**{"merge #12 a1": {"status": status, "note": "why"}})
                self.assertTrue(result["outcome"].startswith(expected))
                self.assertNotIn("park #12", labels_of(calls))

    def test_merge_agent_death_is_failed(self) -> None:
        result, _ = run(**{"merge #12 a1": None})
        self.assertEqual(result["outcome"], "failed: merge agent died")


if __name__ == "__main__":
    unittest.main()
