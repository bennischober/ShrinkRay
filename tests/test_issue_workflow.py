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
        self.assertIn("maxInvalidRounds: 3", script)

    def test_tmp_is_gitignored(self) -> None:
        ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn(".tmp/", [line.strip() for line in ignored])

    def test_part_one_has_no_project_specific_tool_example(self) -> None:
        part_one = _parts().get("I", "")
        self.assertNotIn("libvmaf", part_one.lower())
        self.assertNotIn("shrinkray", part_one.lower())

    def test_command_hints_quote_body_paths_with_double_quotes(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("--body-file '", script)
        self.assertIn('--body-file "${body}"', script)
        self.assertIn('--body-file "${f}"', script)

    def test_workflow_changes_are_a_human_review_trigger(self) -> None:
        doc_lines = [
            ("AGENTS.md", "The triggers:"),
            ("CONTRIBUTING.md", "Some changes always wait for a maintainer"),
            (".github/pull_request_template.md", "The part most likely to be wrong"),
        ]
        for name, marker in doc_lines:
            text = (ROOT / name).read_text(encoding="utf-8")
            line = next(line for line in text.splitlines() if marker in line)
            with self.subTest(doc=name):
                self.assertIn("`.claude/workflows/`", line)


@unittest.skipUnless(NODE, "needs Node")
class TestIssueWorkflow(unittest.TestCase):
    def test_clean_round_merges_after_one_round(self) -> None:
        result, calls = run()
        self.assertEqual((result["outcome"], result["rounds"], result["pr"]), ("merged", 1, "12"))
        self.assertEqual(labels_of(calls), ["implement #12", "review #12 r1", "merge #12 a1"])
        review_prompt = calls[1]["prompt"]
        self.assertIn(f"commit to review: {SHA}", review_prompt)
        self.assertIn('"/r-wt-12"', review_prompt)
        self.assertNotIn("<main checkout>-wt-12", review_prompt)
        self.assertIn("headRefOid", review_prompt)
        self.assertIn("must both equal " + SHA, review_prompt)
        self.assertIn("git-common-dir", review_prompt)
        implement_prompt = calls[0]["prompt"]
        self.assertIn('git -C "<worktree>" diff origin/main...HEAD', implement_prompt)
        self.assertIn(
            'git -C "<worktree>" rev-parse --path-format=absolute --git-common-dir',
            implement_prompt,
        )
        self.assertIn("Independent review", review_prompt)
        self.assertIn("Brief check", review_prompt)
        self.assertIn("review-open", review_prompt)
        self.assertIn("post the comment first, then remove the label", review_prompt)

    def test_prompts_hint_only_at_commands_that_do_not_query_classic_projects(self) -> None:
        # gh 2.45.0 fails on `gh pr edit` and on `gh issue|pr view --comments`: both query the
        # retired Projects (classic) cards.
        _, calls = run(
            **{
                **{f"review #12 r{n}": {"findings": FINDING} for n in range(1, 5)},
                "merge #12 a1": {"status": "needs_round", "head_sha": SHA2, "note": "1"},
            }
        )
        prompts = {c["opts"]["label"].split(" ")[0]: c["prompt"] for c in calls}
        self.assertEqual(set(prompts), {"implement", "review", "answer", "merge", "park"})
        for kind, prompt in prompts.items():
            with self.subTest(prompt=kind):
                self.assertNotIn("gh pr edit", prompt)
                self.assertNotRegex(prompt, r"gh (?:issue|pr) view [^`]*--comments")
                self.assertIn(
                    'gh api -X PATCH "repos/{owner}/{repo}/pulls/<n>" -F "body=@<file>"', prompt
                )
        labels = "repos/{owner}/{repo}/issues/12/labels"
        add = f'gh api "{labels}" -f "labels[]=%s"'
        self.assertIn(add % "review-open", prompts["review"])
        self.assertIn(f'gh api -X DELETE "{labels}/review-open"', prompts["review"])
        self.assertIn(add % "review-open", prompts["answer"])
        self.assertIn(add % "needs-human-review", prompts["merge"])
        self.assertIn(add % "needs-human-review", prompts["park"])
        # `comments` leaves out submitted reviews; without `reviews` a "Request changes" is invisible.
        for kind in ("review", "answer"):
            self.assertIn(
                "gh pr view 12 --json title,state,labels,body,comments,reviews`", prompts[kind]
            )
        self.assertIn("gh issue view 12 --json title,state,labels,body,comments", prompts["review"])

    def test_implement_failure_and_needs_decision_stop_before_review(self) -> None:
        for status in ("failed", "needs_decision", "frozen", "post_merge_review_owed"):
            with self.subTest(status=status):
                result, calls = run(**{"implement #12": {"status": status, "note": "stopped"}})
                self.assertEqual(result["outcome"], status)
                self.assertEqual(labels_of(calls), ["implement #12"])

    def test_implement_prompt_reports_owed_post_merge_review_before_closed_return(self) -> None:
        _, calls = run()
        prompt = calls[0]["prompt"]
        self.assertIn("post_merge_review_owed", prompt)
        self.assertIn("Before the closed-issue check", prompt)
        self.assertIn("exact closing reference to #12", prompt)
        self.assertIn("issues/<pr>/timeline", prompt)
        self.assertIn("state at merge", prompt)
        self.assertIn("has not run", prompt)
        self.assertIn("contributor carve-out", prompt)
        self.assertIn("How the issue gets to main step by step is what this prompt says", prompt)

    def test_a_frozen_issue_stops_the_run_before_it_is_claimed(self) -> None:
        reason = "old-ui: the new pages solve it"
        result, calls = run(**{"implement #12": {"status": "frozen", "note": reason}})
        self.assertEqual(result["outcome"], "frozen")
        self.assertIn(reason, result["note"])
        self.assertEqual(labels_of(calls), ["implement #12"])
        prompt = calls[0]["prompt"]
        before_claim, claim = prompt.split("\n1. Ownership and claim", 1)
        self.assertIn("open and carries the label `old-ui`", before_claim)
        self.assertIn("return status frozen", before_claim)
        self.assertIn("no assignment, no comment, no branch, no worktree", before_claim)
        self.assertIn("gh issue edit 12 --add-assignee @me", claim)
        self.assertNotIn("--add-assignee", before_claim)
        statuses = calls[0]["opts"]["schema"]["properties"]["status"]["enum"]
        self.assertIn("frozen", statuses)
        # the prompt sends the agent to the rule; the rule must name the same label
        self.assertIn("AGENTS.md Part II (Frozen work)", before_claim)
        frozen_section = _parts()["II"].split("### Frozen work", 1)[1].split("\n### ", 1)[0]
        self.assertIn("`old-ui`", frozen_section)

    def test_uppercase_shas_are_normalized_for_target_checks(self) -> None:
        result, calls = run(
            **{
                "implement #12": {"head_sha": SHA.upper()},
                "review #12 r1": {"findings": FINDING},
                "answer #12 r1": {
                    "committed": True,
                    "head_sha": SHA2.upper(),
                    "answers_markdown": "1. fixed",
                },
            }
        )
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 2))
        self.assertIn(f"commit to review: {SHA}", calls[1]["prompt"])
        self.assertNotIn(f"commit to review: {SHA.upper()}", calls[1]["prompt"])
        self.assertIn(f"commit to review: {SHA2}", calls[3]["prompt"])
        self.assertNotIn(f"commit to review: {SHA2.upper()}", calls[3]["prompt"])

    def test_implement_ready_with_bad_branch_worktree_or_pr_is_rejected(self) -> None:
        cases = {
            "branch": {"branch": "12-x"},
            "worktree": {"worktree": "/elsewhere"},
            "worktree_relative": {"worktree": "foo-wt-12"},
            "worktree_traversal": {"worktree": "/scratch/../foo-wt-12"},
            "worktree_quote": {"worktree": '/scratch/x"; touch /scratch/pwn -wt-12'},
            "worktree_dollar": {"worktree": "/scratch/$(id)-wt-12"},
            "pr": {"pr": "not-a-number"},
            "head_sha": {"head_sha": "short"},
            "head_sha_prefix": {"head_sha": "a" * 7},
        }
        for field, override in cases.items():
            with self.subTest(field=field):
                result, calls = run(**{"implement #12": override})
                self.assertEqual(result["outcome"], "failed")
                self.assertIn("not reviewed", result["note"])
                self.assertEqual(labels_of(calls), ["implement #12"])

    def test_worktree_paths_accept_apostrophe_unicode_and_windows_and_normalize_slashes(
        self,
    ) -> None:
        cases = [
            ("/home/o'brien/repo-wt-12", "/home/o'brien/repo-wt-12"),
            ("/scratch/My Films/Ärger-wt-12", "/scratch/My Films/Ärger-wt-12"),
            ("C:\\work\\repo-wt-12", "C:/work/repo-wt-12"),
        ]
        for worktree, expected in cases:
            with self.subTest(worktree=worktree):
                result, calls = run(**{"implement #12": {"worktree": worktree}})
                self.assertEqual(result["outcome"], "merged")
                self.assertIn(f'"{expected}"', calls[1]["prompt"])
                self.assertIn('--body-file "<worktree>/.tmp/12-pr-body.md"', calls[0]["prompt"])
                self.assertIn('--body-file "<file>"', calls[1]["prompt"])

    def test_author_summary_and_title_are_not_in_the_review_prompt(self) -> None:
        _, calls = run(
            **{
                "implement #12": {
                    "note": "AUTHOR-NOTE-SENTINEL-xyz",
                    "title": "AUTHOR-TITLE-SENTINEL-xyz",
                },
            }
        )
        self.assertNotIn("AUTHOR-NOTE-SENTINEL-xyz", calls[1]["prompt"])
        self.assertNotIn("AUTHOR-TITLE-SENTINEL-xyz", calls[1]["prompt"])

    def test_a_short_commit_prefix_does_not_make_a_round_count(self) -> None:
        result, calls = run(**{"review #12 r1": {"reviewed_commit": SHA[:7]}})
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 2))
        self.assertEqual(
            labels_of(calls),
            ["implement #12", "review #12 r1", "review #12 r2", "merge #12 a1"],
        )

    def test_a_clean_round_with_an_informational_note_counts(self) -> None:
        note = "the label command was refused; removed the label through the API instead"
        result, calls = run(**{"review #12 r1": {"note": note}})
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 1))
        self.assertEqual(labels_of(calls), ["implement #12", "review #12 r1", "merge #12 a1"])
        self.assertEqual(result["findings"][0]["reviewer_note"], note)

    def test_a_reported_failure_is_named_in_the_result(self) -> None:
        result, _ = run(**{"review #12 r1": {"failure": "posting the comment failed"}})
        self.assertIn("posting the comment failed", result["findings"][0]["note"])

    def test_reported_failures_are_named_in_the_park_reason(self) -> None:
        failed = {"failure": "review-open could not be removed"}
        cases = {
            "invalid limit": {f"review #12 r{n}": failed for n in range(1, 4)},
            "round limit": {
                **{f"review #12 r{n}": {"findings": FINDING} for n in range(1, 5)},
                "review #12 r5": failed,
            },
        }
        for name, agents in cases.items():
            with self.subTest(case=name):
                result, calls = run(**agents)
                self.assertEqual(result["outcome"], "needs_human_review")
                park_prompt = next(c["prompt"] for c in calls if c["opts"]["label"] == "park #12")
                self.assertIn("review-open could not be removed", park_prompt)

    def test_the_review_report_separates_a_failure_from_a_note(self) -> None:
        _, calls = run()
        schema = calls[1]["opts"]["schema"]
        self.assertIn("failure", schema["required"])
        self.assertIn("workaround", schema["properties"]["note"]["description"])
        self.assertIn("say so in `failure`", calls[1]["prompt"])
        # A red check run must reach the author as a finding; as a failure it would void the round.
        self.assertIn(
            "checks that could not be run", schema["properties"]["failure"]["description"]
        )
        self.assertIn("red is a numbered finding, not a `failure`", calls[1]["prompt"])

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
        for answer in (
            {"checks_run": False},
            {"reviewed_commit": "f" * 40},
            {"check_result_line": ""},
            {"check_result_line": "   "},
            {"failure": "posting the comment failed"},
            {"failure": None},
            None,
        ):
            with self.subTest(answer=answer):
                result, calls = run(**{"review #12 r1": answer})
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

    def test_an_invalid_final_round_is_named_in_the_park_reason(self) -> None:
        result, calls = run(
            **{
                **{f"review #12 r{n}": {"findings": FINDING} for n in range(1, 5)},
                "review #12 r5": {"checks_run": False},
            }
        )
        self.assertEqual(result["outcome"], "needs_human_review")
        park_prompt = next(c["prompt"] for c in calls if c["opts"]["label"] == "park #12")
        self.assertIn("last round's report did not count", park_prompt)
        self.assertNotIn("still had findings", park_prompt)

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
        self.assertIn("git-common-dir", park_prompt)
        self.assertIn("add it before parking", park_prompt)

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

    def test_a_commit_before_an_escalation_is_used_by_the_park_step(self) -> None:
        result, calls = run(
            **{
                "review #12 r1": {"findings": FINDING},
                "answer #12 r1": {
                    "committed": True,
                    "head_sha": SHA2,
                    "needs_human_review": True,
                    "note": "one fixed, one needs a human",
                },
            }
        )
        self.assertEqual(result["outcome"], "needs_human_review")
        park_prompt = next(c["prompt"] for c in calls if c["opts"]["label"] == "park #12")
        self.assertIn(f'git -C "/r-wt-12" diff origin/main...{SHA2}', park_prompt)
        self.assertNotIn(f'git -C "/r-wt-12" diff origin/main...{SHA}', park_prompt)

    def test_a_dead_or_failed_park_agent_is_a_failed_run(self) -> None:
        for parked in (None, {"status": "failed", "note": "could not edit"}):
            with self.subTest(parked=parked):
                result, _ = run(
                    **{
                        **{f"review #12 r{n}": {"findings": FINDING} for n in range(1, 6)},
                        "park #12": parked,
                    }
                )
                self.assertTrue(result["outcome"].startswith("failed"), result["outcome"])

    def test_merge_prompt_checks_blocking_labels_repairs_metadata_and_states_stacked_handover(
        self,
    ) -> None:
        _, calls = run()
        merge_prompt = next(c["prompt"] for c in calls if c["opts"]["label"] == "merge #12 a1")
        self.assertIn("neither `review-open` nor `needs-human-review`", merge_prompt)
        self.assertIn("never merged by its author", merge_prompt)
        self.assertIn("Repair PR metadata", merge_prompt)
        self.assertIn("return needs_answer", merge_prompt)
        self.assertIn(f"equal {SHA}", merge_prompt)
        self.assertIn("headRefOid", merge_prompt)
        self.assertIn("git-common-dir", merge_prompt)
        self.assertIn(f'git -C "/r-wt-12" diff origin/main...{SHA}', merge_prompt)
        self.assertIn(
            f'git -C "/r-wt-12" log --merges --format=%s origin/main..{SHA}', merge_prompt
        )
        self.assertNotIn("This repository does not delete", merge_prompt)
        for number in ("2", "4", "6"):
            with self.subTest(step=number):
                step = merge_prompt.split(f"\n{number}. ", 1)[1].split("\n", 1)[0]
                self.assertIn('worktree remove "/r-wt-12"', step)
                self.assertIn("branch -d docs/12-x", step)
        stacked = merge_prompt.split("5. What this merge would carry", 1)[1].split("6. Merge", 1)[0]
        self.assertIn(
            "re-verify it against the final diff as the last act before applying the label", stacked
        )
        self.assertIn('worktree remove "/r-wt-12"', stacked)
        self.assertIn("branch -d docs/12-x", stacked)

    def test_needs_answer_without_a_commit_returns_to_merge_without_another_review(self) -> None:
        result, calls = run(
            **{
                "merge #12 a1": {
                    "status": "needs_answer",
                    "findings": FINDING,
                    "note": "finding 1 has no answer",
                },
            }
        )
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 1))
        self.assertEqual(
            labels_of(calls),
            [
                "implement #12",
                "review #12 r1",
                "merge #12 a1",
                "answer #12 m1",
                "merge #12 a2",
            ],
        )

    def test_needs_answer_with_a_commit_re_enters_review(self) -> None:
        result, calls = run(
            **{
                "merge #12 a1": {
                    "status": "needs_answer",
                    "findings": FINDING,
                    "note": "finding 1 has no answer",
                },
                "answer #12 m1": {
                    "committed": True,
                    "head_sha": SHA2,
                    "answers_markdown": "1. fixed",
                },
            }
        )
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 2))
        self.assertEqual(
            labels_of(calls),
            [
                "implement #12",
                "review #12 r1",
                "merge #12 a1",
                "answer #12 m1",
                "review #12 r2",
                "merge #12 a2",
            ],
        )
        answer_prompt = next(c["prompt"] for c in calls if c["opts"]["label"] == "answer #12 m1")
        self.assertIn("add the label `review-open` back immediately after pushing", answer_prompt)
        self.assertIn("must both equal " + SHA, answer_prompt)
        self.assertIn("git-common-dir", answer_prompt)
        self.assertEqual(result["findings"][1]["head"], SHA2)

    def test_committing_answer_at_the_round_limit_parks_with_review_open_restored(self) -> None:
        result, calls = run(
            **{
                **{f"review #12 r{n}": {"findings": FINDING} for n in range(1, 5)},
                "merge #12 a1": {
                    "status": "needs_answer",
                    "findings": FINDING,
                    "note": "finding has no answer",
                },
                "answer #12 m1": {
                    "committed": True,
                    "head_sha": SHA2,
                    "answers_markdown": "1. fixed",
                },
            }
        )
        self.assertEqual(result["outcome"], "needs_human_review")
        answer_prompt = next(c["prompt"] for c in calls if c["opts"]["label"] == "answer #12 m1")
        park_prompt = next(c["prompt"] for c in calls if c["opts"]["label"] == "park #12")
        self.assertIn("add the label `review-open` back immediately after pushing", answer_prompt)
        self.assertIn("add it before parking", park_prompt)
        self.assertIn("branch changed after 5 review rounds", park_prompt)

    def test_non_committing_needs_answer_at_the_round_limit_does_not_park(self) -> None:
        result, calls = run(
            **{
                **{f"review #12 r{n}": {"findings": FINDING} for n in range(1, 5)},
                "merge #12 a1": {
                    "status": "needs_answer",
                    "findings": FINDING,
                    "note": "last finding has no answer",
                },
            }
        )
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 5))
        self.assertNotIn("park #12", labels_of(calls))
        self.assertIn("merge #12 a2", labels_of(calls))

    def test_non_committing_needs_answer_at_the_merge_attempt_limit_parks_with_a_true_reason(
        self,
    ) -> None:
        result, calls = run(
            **{
                "merge #12 a1": {"status": "needs_answer", "findings": FINDING, "note": "1"},
                "merge #12 a2": {"status": "needs_answer", "findings": FINDING, "note": "2"},
                "merge #12 a3": {"status": "needs_answer", "findings": FINDING, "note": "3"},
            }
        )
        self.assertEqual(result["outcome"], "needs_human_review")
        park_prompt = next(c["prompt"] for c in calls if c["opts"]["label"] == "park #12")
        self.assertIn("returned needs_answer in 3 merge attempts", park_prompt)
        self.assertNotIn("branch changed", park_prompt)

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

    def test_unchanged_head_needs_round_at_the_round_limit_parks_without_false_branch_claim(
        self,
    ) -> None:
        result, calls = run(
            **{
                **{f"review #12 r{n}": {"findings": FINDING} for n in range(1, 5)},
                "merge #12 a1": {
                    "status": "needs_round",
                    "head_sha": SHA,
                    "note": "review-open still on",
                },
            }
        )
        self.assertEqual(result["outcome"], "needs_human_review")
        park_prompt = next(c["prompt"] for c in calls if c["opts"]["label"] == "park #12")
        self.assertIn("returned needs_round on the same commit (no branch change)", park_prompt)
        self.assertNotIn("branch changed", park_prompt)

    def test_unchanged_head_needs_round_at_the_merge_limit_parks_without_false_branch_claim(
        self,
    ) -> None:
        result, calls = run(
            **{
                "merge #12 a1": {"status": "needs_round", "head_sha": SHA, "note": "1"},
                "merge #12 a2": {"status": "needs_round", "head_sha": SHA, "note": "2"},
                "merge #12 a3": {"status": "needs_round", "head_sha": SHA, "note": "3"},
            }
        )
        self.assertEqual(result["outcome"], "needs_human_review")
        park_prompt = next(c["prompt"] for c in calls if c["opts"]["label"] == "park #12")
        self.assertIn("without changing the branch", park_prompt)
        self.assertNotIn("branch changed", park_prompt)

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
