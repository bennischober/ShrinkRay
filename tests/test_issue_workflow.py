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


def finding(weight: str | None = "minor", kind: str | None = "change") -> dict:
    """One open finding; None leaves the field out."""
    out = {"n": 1, "place": "README.md", "scenario": "s", "suggestion": "s", "status": "new"}
    if weight is not None:
        out["weight"] = weight
    if kind is not None:
        out["class"] = kind
    return out


FINDING = [finding()]
# The reviewers of a first round with the runner's default selection.
FIRST = ["correctness", "user", "recovery", "data"]


def reviews(n: int, keys: list[str] = FIRST) -> list[str]:
    return [f"review #12 r{n} {key}" for key in keys]


def prompt_of(calls: list[dict], label: str) -> str:
    return next(c["prompt"] for c in calls if c["opts"]["label"] == label)


def blocked(*rounds: int) -> dict:
    """Correctness has an open finding in each of `rounds`."""
    return {f"review #12 r{n} correctness": {"findings": FINDING} for n in rounds}


def fixes(*commits: tuple[int, str]) -> dict:
    """The author's answers of these rounds commit."""
    return {f"answer #12 r{n}": {"committed": True, "head_sha": sha} for n, sha in commits}


def resumed(counted: int, **more: object) -> dict:
    """A pull request that an earlier run reviewed."""
    return {"rounds_posted": counted, "rounds_counted": counted, "owed": [], **more}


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
        self.assertIn("maxRounds: 3", script)

    def test_the_script_names_no_file_of_the_project_it_was_ported_from(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8").lower()
        for name in ("alfred", "requirements.md", "docs/prototype", "packages/runner", "glab"):
            self.assertNotIn(name, script)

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
    def assert_parked(self, result: dict, calls: list[dict]) -> str:
        self.assertEqual(result["outcome"], "needs_human_review")
        self.assertFalse(any(label.startswith("merge") for label in labels_of(calls)))
        return prompt_of(calls, "park #12")

    def test_a_clean_round_merges_after_one_round(self) -> None:
        result, calls = run()
        self.assertEqual((result["outcome"], result["rounds"], result["pr"]), ("merged", 1, "12"))
        self.assertEqual(
            labels_of(calls),
            [
                "start #12",
                "implement #12",
                "select #12 r1",
                *reviews(1),
                "record #12 r1",
                "merge #12 a1",
            ],
        )
        correctness = prompt_of(calls, "review #12 r1 correctness")
        self.assertIn(f"commit to review: {SHA}", correctness)
        self.assertIn('"/r-wt-12"', correctness)
        self.assertIn("Run the check command of AGENTS.md Part II (Commands)", correctness)
        self.assertIn("Brief check", correctness)
        for key in FIRST[1:]:
            prompt = prompt_of(calls, f"review #12 r1 {key}")
            self.assertNotIn("Run the check command of AGENTS.md Part II (Commands)", prompt)
            self.assertNotIn("Brief check", prompt)
        record = prompt_of(calls, "record #12 r1")
        self.assertIn("## Independent review: round 1 (counted)", record)
        self.assertIn("Post the comment first, then remove the label `review-open`", record)

    def test_the_picks_and_the_forced_areas_decide_who_reviews(self) -> None:
        _, calls = run(**{"select #12 r1": {"security_touched": True}})
        self.assertEqual(
            [c for c in labels_of(calls) if c.startswith("review")],
            reviews(1, ["correctness", "user", "security", "recovery"]),
        )
        _, calls = run(**{"select #12 r1": {"docs_or_tests_only": True, "picks": []}})
        self.assertEqual(
            [c for c in labels_of(calls) if c.startswith("review")],
            reviews(1, ["correctness", "simplicity"]),
        )

    def test_an_open_dependency_stops_the_run_before_anything_is_changed(self) -> None:
        for state in ("open", "unknown"):
            with self.subTest(state=state):
                waiting = {"depends_on": [{"issue": "#7", "state": state}]}
                result, calls = run(**{"start #12": waiting})
                self.assertIn("#7" if state == "open" else "could not be read", result["outcome"])
                self.assertNotIn("implement #12", labels_of(calls))
        result, _ = run(**{"start #12": {"depends_on": [{"issue": "#7", "state": "closed"}]}})
        self.assertEqual(result["outcome"], "merged")

    def test_implement_failure_and_needs_decision_stop_before_review(self) -> None:
        for status in ("failed", "needs_decision", "frozen", "post_merge_review_owed"):
            with self.subTest(status=status):
                result, calls = run(**{"implement #12": {"status": status, "note": "stopped"}})
                self.assertEqual(result["outcome"], status)
                self.assertEqual(labels_of(calls), ["start #12", "implement #12"])

    def test_nits_alone_pass_the_round_without_a_commit_or_another_round(self) -> None:
        nit = {"findings": [finding("nit")]}
        result, calls = run(**{"review #12 r1 user": nit})
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 1))
        answer = prompt_of(calls, "answer #12 r1")
        self.assertIn("commit nothing", answer)
        self.assertIn("If you committed nothing: The round passes", answer)

    def test_a_blocker_and_a_minor_do_not_pass(self) -> None:
        for weight in ("blocker", "minor"):
            with self.subTest(weight=weight):
                result, calls = run(**{"review #12 r1 user": {"findings": [finding(weight)]}})
                self.assertEqual((result["outcome"], result["rounds"]), ("merged", 2))
                # only the perspective with the finding comes back
                self.assertEqual(
                    [c for c in labels_of(calls) if c.startswith("review #12 r2")],
                    reviews(2, ["user"]),
                )
                self.assertIn("The round does not pass", prompt_of(calls, "answer #12 r1"))

    def test_an_unknown_or_missing_class_or_weight_blocks(self) -> None:
        cases = [("nit", "typo"), ("nit", None), (None, "change"), ("cosmetic", "change")]
        for weight, kind in cases:
            with self.subTest(weight=weight, kind=kind):
                found = {"findings": [finding(weight, kind)]}
                result, _ = run(**{"review #12 r1 correctness": found})
                self.assertEqual(result["rounds"], 2)

    def test_a_flaw_on_main_or_a_rare_case_becomes_an_issue_and_does_not_hold_up(self) -> None:
        for kind in ("pre_existing", "rare"):
            with self.subTest(kind=kind):
                found = {"findings": [finding("blocker", kind)]}
                result, calls = run(**{"review #12 r1 correctness": found})
                self.assertEqual((result["outcome"], result["rounds"]), ("merged", 1))
                self.assertIn("own issue #N", prompt_of(calls, "answer #12 r1"))

    def test_a_fix_brings_correctness_to_the_new_commits_only(self) -> None:
        result, calls = run(**{"review #12 r1 data": {"findings": FINDING}, **fixes((1, SHA2))})
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 2))
        self.assertEqual(
            [c for c in labels_of(calls) if c.startswith("review #12 r2")],
            reviews(2, ["data", "correctness"]),
        )
        again = prompt_of(calls, "review #12 r2 correctness")
        self.assertIn(f"commit to review: {SHA2}", again)
        self.assertIn("check only the author's answers", again)
        self.assertIn(f"--remerge-diff {SHA}..{SHA2}", again)

    def test_fixes_after_the_last_round_get_one_short_check(self) -> None:
        agents = {**blocked(1, 2, 3), **fixes((3, SHA2))}
        result, calls = run(**agents)
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 4))
        self.assertEqual(
            [c for c in labels_of(calls) if c.startswith("review #12 r4")],
            reviews(4, ["correctness"]),
        )
        self.assertNotIn("select #12 r4", labels_of(calls))
        check = prompt_of(calls, "review #12 r4 correctness")
        self.assertIn("Short check, not a round", check)
        self.assertIn(f"--remerge-diff {SHA}..{SHA2}", check)
        self.assertIn("(short check, not counted)", prompt_of(calls, "record #12 r4"))

    def test_a_short_check_that_finds_something_blocking_stops_the_run(self) -> None:
        agents = {**blocked(1, 2, 3, 4), **fixes((3, SHA2))}
        result, calls = run(**agents)
        park = self.assert_parked(result, calls)
        self.assertIn("The short check", park)
        self.assertIn("ONE recommendation", park)
        self.assertNotIn("answer #12 r4", labels_of(calls))
        self.assertNotIn("review #12 r5 correctness", labels_of(calls))
        self.assertIn("Recommendation: smaller", result["note"])

    def test_a_blocker_of_a_short_check_stops_even_if_its_report_does_not_count(self) -> None:
        unusable = {"findings": [finding("blocker"), finding(kind="rare")], "failure": "setup"}
        agents = {**blocked(1, 2, 3), **fixes((3, SHA2)), "review #12 r4 correctness": unusable}
        result, calls = run(**agents)
        self.assert_parked(result, calls)
        self.assertNotIn("review #12 r5 correctness", labels_of(calls))
        record = prompt_of(calls, "record #12 r4")
        self.assertIn("create an issue", record)
        # A later run reads both lines: nothing is owed, and no commit is unseen.
        self.assertNotIn("Repeated with a fresh subagent: Correctness", record)
        self.assertIn("Does not count: Correctness", record)
        self.assertIn(f"Reviewed commit: {SHA2}", record)

    def test_the_other_findings_of_an_unusable_short_check_are_answered(self) -> None:
        unusable = {"findings": [finding("nit")], "failure": "setup"}
        agents = {**blocked(1, 2, 3), **fixes((3, SHA2)), "review #12 r4 correctness": unusable}
        result, calls = run(**agents)
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 5))
        self.assertIn("answer #12 r4", labels_of(calls))

    def test_a_passed_pull_request_stays_passed_over_a_clean_merge_of_main(self) -> None:
        _, calls = run()
        step = prompt_of(calls, "implement #12").split("\n7. ")[1].split("\n8. ")[0]
        self.assertIn("only merges of main without conflicts", step)

    def test_a_pull_request_at_the_limit_still_gets_its_worktree(self) -> None:
        _, calls = run()
        step = prompt_of(calls, "implement #12").split("\n1. ")[1].split("\n2. ")[0]
        self.assertIn("the worktree of step 3", step)

    def test_three_rounds_with_open_findings_stop_with_one_recommendation(self) -> None:
        result, calls = run(**blocked(1, 2, 3))
        park = self.assert_parked(result, calls)
        self.assertEqual(result["rounds"], 3)
        self.assertIn("Review not passed after 3 rounds", park)
        for choice in ("smaller", "another_way", "drop"):
            self.assertIn(choice, park)
        unusable, _ = run(**blocked(1, 2, 3), **{"park #12": {"recommendation": "none"}})
        self.assertTrue(unusable["outcome"].startswith("failed"), unusable["outcome"])

    def test_a_second_run_on_a_pull_request_at_the_limit_starts_no_new_round(self) -> None:
        for reviewed in (SHA, ""):
            with self.subTest(reviewed=reviewed):
                earlier = resumed(3, reviewed_head=reviewed)
                result, calls = run(**{"implement #12": earlier})
                self.assertIn("ONE recommendation", self.assert_parked(result, calls))
                self.assertEqual(labels_of(calls), ["start #12", "implement #12", "park #12"])

    def test_a_second_run_counts_the_rounds_already_posted(self) -> None:
        result, calls = run(**{"implement #12": resumed(2, reviewed_head=SHA), **blocked(3)})
        self.assert_parked(result, calls)
        self.assertEqual(result["rounds"], 3)
        self.assertIn("## Independent review: round 3 (counted)", prompt_of(calls, "answer #12 r3"))

    def test_a_second_run_at_the_limit_checks_unseen_fixes_once(self) -> None:
        earlier = resumed(3, reviewed_head=SHA2)
        result, calls = run(**{"implement #12": earlier})
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 4))
        self.assertEqual(
            [c for c in labels_of(calls) if c.startswith(("review", "select"))],
            reviews(4, ["correctness"]),
        )

    def test_a_pull_request_that_already_passed_this_commit_is_not_reviewed_again(self) -> None:
        earlier = resumed(3, reviewed_head=SHA, passed_head=SHA)
        result, calls = run(**{"implement #12": earlier})
        self.assertEqual(result["outcome"], "merged")
        self.assertEqual(labels_of(calls), ["start #12", "implement #12", "merge #12 a1"])

    def test_a_run_without_a_count_of_the_posted_rounds_fails_closed(self) -> None:
        for bad in ({"rounds_counted": None}, {"rounds_counted": 2, "rounds_posted": 1}):
            with self.subTest(bad=bad):
                result, calls = run(**{"implement #12": bad})
                self.assertEqual(result["outcome"], "failed")
                self.assertEqual(labels_of(calls), ["start #12", "implement #12"])

    def test_a_report_that_does_not_count_is_repeated_and_uses_no_round(self) -> None:
        for bad in (
            {"checks_run": False},
            {"reviewed_commit": "f" * 40},
            {"reviewed_commit": SHA[:7]},
            {"check_result_line": "  "},
            {"failure": "posting failed"},
            {"findings": None},
            None,
        ):
            with self.subTest(bad=bad):
                result, calls = run(**{"review #12 r1 correctness": bad})
                self.assertEqual((result["outcome"], result["rounds"]), ("merged", 2))
                self.assertEqual(
                    [c for c in labels_of(calls) if c.startswith("review #12 r2")],
                    reviews(2, ["correctness"]),
                )
                self.assertIn("(not counted)", prompt_of(calls, "record #12 r1"))

    def test_reports_that_never_count_park_without_merging(self) -> None:
        agents = {f"review #12 r{n} correctness": {"checks_run": False} for n in range(1, 5)}
        result, calls = run(**agents)
        self.assert_parked(result, calls)
        self.assertEqual(result["rounds"], 4)

    def test_a_user_report_must_have_tried_a_changed_interface(self) -> None:
        agents = {
            "select #12 r1": {"app_touched": True},
            "review #12 r1 user": {"app_tried": False},
        }
        result, calls = run(**agents)
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 2))
        self.assertIn("AGENTS.md Part II (Trying a change)", prompt_of(calls, "review #12 r1 user"))
        self.assertIn("review #12 r2 user", labels_of(calls))

    def test_a_second_run_checks_every_earlier_answer(self) -> None:
        _, calls = run(**{"implement #12": resumed(1, reviewed_head=SHA)})
        correctness = prompt_of(calls, "review #12 r2 correctness")
        self.assertIn("every finding, of every perspective", correctness)
        self.assertNotIn("every finding, of every", prompt_of(calls, "review #12 r2 user"))

    def test_a_second_run_repeats_a_review_that_never_counted(self) -> None:
        earlier = resumed(1, reviewed_head=SHA, owed=["security"])
        _, calls = run(**{"implement #12": earlier})
        self.assertIn("review #12 r2 security", labels_of(calls))

    def test_a_second_run_at_the_limit_runs_the_short_check_with_the_owed_reviews(self) -> None:
        earlier = resumed(3, reviewed_head=SHA2, owed=["data"])
        result, calls = run(**{"implement #12": earlier})
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 4))
        self.assertEqual(
            [c for c in labels_of(calls) if c.startswith("review")],
            reviews(4, ["correctness", "data"]),
        )

    def test_a_second_run_at_the_limit_with_nothing_unseen_parks_for_the_owed_review(
        self,
    ) -> None:
        earlier = resumed(3, reviewed_head=SHA, owed=["security"])
        result, calls = run(**{"implement #12": earlier})
        park = self.assert_parked(result, calls)
        self.assertIn("never counted: security", park)
        # A missing report is no finding: nothing says the change should be cut down or dropped.
        self.assertNotIn("ONE recommendation", park)
        self.assertEqual(labels_of(calls), ["start #12", "implement #12", "park #12"])

    def test_an_owed_user_review_of_a_second_run_still_has_to_try_the_app(self) -> None:
        agents = {
            "implement #12": resumed(3, reviewed_head=SHA2, owed=["user"]),
            "select #12 r4": {"app_touched": True},
            **{f"review #12 r{n} user": {"app_tried": False} for n in range(4, 8)},
        }
        result, calls = run(**agents)
        self.assert_parked(result, calls)
        for n in (4, 5):
            prompt = prompt_of(calls, f"review #12 r{n} user")
            self.assertIn("AGENTS.md Part II (Trying a change)", prompt)

    def test_the_short_check_repeats_the_reviews_that_are_still_owed(self) -> None:
        untried = {f"review #12 r{n} user": {"app_tried": False} for n in (1, 2, 3)}
        agents = {
            "select #12 r1": {"app_touched": True},
            **untried,
            **blocked(1, 2, 3),
            **fixes((3, SHA2)),
        }
        result, calls = run(**agents)
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 4))
        user = prompt_of(calls, "review #12 r4 user")
        self.assertIn("AGENTS.md Part II (Trying a change)", user)
        self.assertNotIn("Short check, not a round", user)
        never = {f"review #12 r{n} user": {"app_tried": False} for n in range(4, 8)}
        result, calls = run(**{**agents, **never})
        park = self.assert_parked(result, calls)
        self.assertIn("Reports did not count", park)
        self.assertNotIn("ONE recommendation", park)

    def test_an_owed_report_that_fails_in_the_short_check_is_repeated(self) -> None:
        agents = {"implement #12": resumed(3, reviewed_head=SHA2, owed=["data"])}
        result, calls = run(**agents, **{"review #12 r4 data": None})
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 5))
        self.assertIn("Repeated with a fresh subagent: Data", prompt_of(calls, "record #12 r4"))
        self.assertEqual(
            [c for c in labels_of(calls) if c.startswith("review #12 r5")],
            reviews(5, ["data"]),
        )

    def test_only_round_comments_of_trusted_authors_are_counted(self) -> None:
        _, calls = run()
        for label in ("implement #12", "merge #12 a1"):
            with self.subTest(prompt=label):
                prompt = prompt_of(calls, label)
                self.assertIn("OWNER, MEMBER or COLLABORATOR", prompt)
                self.assertIn("viewerDidAuthor", prompt)
        implement = prompt_of(calls, "implement #12")
        self.assertIn("without a number takes the next one", implement)
        self.assertIn("`Independent review: check", implement)

    def test_docs_only_in_a_security_area_adds_security(self) -> None:
        selected = {"docs_or_tests_only": True, "security_touched": True, "picks": []}
        result, calls = run(**{"select #12 r1": selected})
        self.assertEqual(result["outcome"], "merged")
        self.assertEqual(
            [c for c in labels_of(calls) if c.startswith("review")],
            reviews(1, ["correctness", "simplicity", "security"]),
        )

    def test_the_human_escalations_of_the_author_stop_the_run(self) -> None:
        decision = {"needs_decision": True}
        result, calls = run(**{**blocked(1), "answer #12 r1": decision})
        self.assertTrue(result["outcome"].startswith("needs_decision"))
        self.assertNotIn("park #12", labels_of(calls))
        human = {"needs_human_review": True, "committed": True, "head_sha": SHA2}
        result, calls = run(**{**blocked(1), "answer #12 r1": human})
        park = self.assert_parked(result, calls)
        self.assertIn(f'git -C "/r-wt-12" diff origin/main...{SHA2}', park)
        self.assertIn("add it before parking", park)

    def test_a_round_that_is_not_put_on_record_fails_the_run(self) -> None:
        for agents in (
            {"record #12 r1": {"posted": False}},
            {"record #12 r1": None},
            {**blocked(1), "answer #12 r1": {"posted": False}},
        ):
            with self.subTest(agents=agents):
                result, calls = run(**agents)
                self.assertTrue(result["outcome"].startswith("failed"), result["outcome"])
                self.assertFalse(any(c.startswith("merge") for c in labels_of(calls)))

    def test_a_dead_or_failed_park_agent_is_a_failed_run(self) -> None:
        for parked in (None, {"status": "failed", "note": "could not edit"}):
            with self.subTest(parked=parked):
                result, _ = run(**blocked(1, 2, 3), **{"park #12": parked})
                self.assertTrue(result["outcome"].startswith("failed"), result["outcome"])

    def test_the_human_review_gate_hands_the_pull_request_over(self) -> None:
        result, calls = run(**{"merge #12 a1": {"status": "needs_human_review", "note": "gate"}})
        self.assertEqual(result["outcome"], "needs_human_review")
        merge = prompt_of(calls, "merge #12 a1")
        self.assertIn("Human-review gate (fail closed)", merge)
        self.assertIn("AGENTS.md Part II (Merging and human review)", merge)
        self.assertIn('-f "labels[]=needs-human-review"', merge)

    def test_the_ci_of_main_is_read_after_the_merge(self) -> None:
        _, calls = run()
        merge = prompt_of(calls, "merge #12 a1")
        self.assertIn("gh run list --branch main --commit <merge commit>", merge)
        self.assertIn("--match-head-commit <commit>", merge)
        for state in ("red", "unknown"):
            with self.subTest(state=state):
                result, _ = run(**{"merge #12 a1": {"main_ci": state}})
                self.assertTrue(result["outcome"].startswith("merged, but"), result["outcome"])

    def test_a_clean_merge_of_main_needs_no_review(self) -> None:
        _, calls = run()
        merge = prompt_of(calls, "merge #12 a1")
        self.assertIn("This needs no review round", merge)

    def test_a_conflict_with_main_is_checked_outside_the_limit(self) -> None:
        conflict = {"status": "needs_round", "cause": "main", "head_sha": SHA2, "note": "c"}
        result, calls = run(
            **{"implement #12": resumed(2, reviewed_head=SHA), "merge #12 a1": conflict}
        )
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 4))
        self.assertIn("(conflict check, not counted)", prompt_of(calls, "record #12 r4"))

    def test_a_fix_in_the_merge_step_at_the_limit_gets_the_short_check(self) -> None:
        fixed = {"status": "needs_round", "cause": "change", "head_sha": SHA2, "note": "CI"}
        result, calls = run(
            **{"implement #12": resumed(2, reviewed_head=SHA), "merge #12 a1": fixed}
        )
        self.assertEqual((result["outcome"], result["rounds"]), ("merged", 4))
        self.assertIn("Short check, not a round", prompt_of(calls, "review #12 r4 correctness"))

    def test_a_merge_step_that_keeps_sending_the_branch_back_parks(self) -> None:
        agents = {
            f"merge #12 a{n}": {"status": "needs_round", "cause": "change", "head_sha": sha}
            for n, sha in ((1, SHA2), (2, SHA3), (3, SHA4))
        }
        result, calls = run(**agents)
        self.assertEqual(result["outcome"], "needs_human_review")
        self.assertEqual(labels_of(calls)[-2:], ["merge #12 a3", "park #12"])

    def test_merge_terminal_statuses_return_without_park(self) -> None:
        for status, expected in (("merge_refused", "merge_refused"), ("failed", "failed")):
            with self.subTest(status=status):
                result, calls = run(**{"merge #12 a1": {"status": status, "note": "why"}})
                self.assertTrue(result["outcome"].startswith(expected))
                self.assertNotIn("park #12", labels_of(calls))
        result, _ = run(**{"merge #12 a1": None})
        self.assertEqual(result["outcome"], "failed: merge agent died")

    def test_prompts_hint_only_at_commands_that_do_not_query_classic_projects(self) -> None:
        # gh 2.45.0 fails on `gh pr edit` and on `gh issue|pr view --comments`: both query the
        # retired Projects (classic) cards.
        _, calls = run(**blocked(1, 2, 3))
        _, merged = run()
        prompts = {c["opts"]["label"].split(" ")[0]: c["prompt"] for c in calls + merged}
        self.assertEqual(
            set(prompts),
            {"start", "implement", "select", "review", "record", "answer", "merge", "park"},
        )
        for kind, prompt in prompts.items():
            with self.subTest(prompt=kind):
                self.assertNotIn("gh pr edit", prompt)
                self.assertNotRegex(prompt, r"gh (?:issue|pr) view [^`]*--comments")
        labels = "repos/{owner}/{repo}/issues/12/labels"
        add = f'gh api "{labels}" -f "labels[]=%s"'
        prompts["review"] = prompt_of(calls, "review #12 r1 correctness")
        for kind in ("review", "answer"):
            self.assertIn(add % "review-open", prompts[kind])
            self.assertIn(
                "gh pr view 12 --json title,state,labels,body,comments,reviews`", prompts[kind]
            )
        self.assertIn(add % "needs-human-review", prompts["merge"])
        self.assertIn(add % "needs-human-review", prompts["park"])
        self.assertIn(f'gh api -X DELETE "{labels}/review-open"', prompts["record"])

    def test_a_frozen_issue_stops_the_run_before_it_is_claimed(self) -> None:
        reason = "old-ui: the new pages solve it"
        result, calls = run(**{"implement #12": {"status": "frozen", "note": reason}})
        self.assertEqual(result["outcome"], "frozen")
        self.assertIn(reason, result["note"])
        self.assertEqual(labels_of(calls), ["start #12", "implement #12"])
        prompt = prompt_of(calls, "implement #12")
        before_claim, claim = prompt.split("\n1. Ownership and claim", 1)
        self.assertIn("open and carries the label `old-ui`", before_claim)
        self.assertIn("return status frozen", before_claim)
        self.assertIn("no assignment, no comment, no branch, no worktree", before_claim)
        self.assertIn("gh issue edit 12 --add-assignee @me", claim)
        self.assertNotIn("--add-assignee", before_claim)
        statuses = calls[1]["opts"]["schema"]["properties"]["status"]["enum"]
        self.assertIn("frozen", statuses)
        # the prompt sends the agent to the rule; the rule must name the same label
        self.assertIn("AGENTS.md Part II (Frozen work)", before_claim)
        frozen_section = _parts()["II"].split("### Frozen work", 1)[1].split("\n### ", 1)[0]
        self.assertIn("`old-ui`", frozen_section)

    def test_implement_prompt_reports_owed_post_merge_review_before_closed_return(self) -> None:
        _, calls = run()
        prompt = prompt_of(calls, "implement #12")
        self.assertIn("post_merge_review_owed", prompt)
        self.assertIn("Before the closed-issue check", prompt)
        self.assertIn("exact closing reference to #12", prompt)
        self.assertIn("issues/<pr>/timeline", prompt)
        self.assertIn("state at merge", prompt)
        self.assertIn("has not run", prompt)
        self.assertIn("contributor carve-out", prompt)
        self.assertIn("How the issue gets to main step by step is what this prompt says", prompt)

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
                self.assertEqual(labels_of(calls), ["start #12", "implement #12"])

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
                review = prompt_of(calls, "review #12 r1 correctness")
                self.assertIn(f'"{expected}"', review)
                self.assertIn(
                    '--body-file "<worktree>/.tmp/12-pr-body.md"', prompt_of(calls, "implement #12")
                )
                self.assertIn('--body-file "<file>"', prompt_of(calls, "record #12 r1"))

    def test_merge_prompt_checks_blocking_labels_repairs_metadata_and_states_stacked_handover(
        self,
    ) -> None:
        _, calls = run()
        merge_prompt = next(c["prompt"] for c in calls if c["opts"]["label"] == "merge #12 a1")
        self.assertIn("neither `review-open` nor `needs-human-review`", merge_prompt)
        self.assertIn("never merged by its author", merge_prompt)
        self.assertIn("Repair PR metadata", merge_prompt)
        self.assertIn("Result: passed", merge_prompt)
        self.assertIn(f"equal {SHA} or contain it only through merges", merge_prompt)
        self.assertIn("headRefOid", merge_prompt)
        self.assertIn("git-common-dir", merge_prompt)
        self.assertIn('git -C "/r-wt-12" diff origin/main...<commit>', merge_prompt)
        self.assertIn(
            'git -C "/r-wt-12" log --merges --format=%s origin/main..<commit>', merge_prompt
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


if __name__ == "__main__":
    unittest.main()
