"""The decision workflow is the process for open decision issues.

`.claude/workflows/make-decision.js` frames one open `needs-decision` issue, measures what the
repo can measure, researches what is researchable, debates the judgement from independent
perspectives and posts one evidence-backed decision brief, changing no tracked files and merging
nothing. The fake-agent tests need Node; without it they are skipped. The static tests always run.
"""

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".claude" / "workflows" / "make-decision.js"
AGENTS = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
CONTRIBUTING = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
CHANGELOG = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
NODE = shutil.which("node")
COMMENT_URL = "https://github.com/example/example/issues/12#issuecomment-1"


def _parts() -> dict[str, str]:
    pieces = re.split(r"^# Part (I|II):.*$", AGENTS, flags=re.M)
    return dict(zip(pieces[1::2], pieces[2::2], strict=False))


def _headings(part: str) -> list[str]:
    return re.findall(r"^#{2,3} (.+)$", _parts().get(part, ""), flags=re.M)


def _section_body(part: str, name: str) -> str | None:
    match = re.search(
        rf"^#{{2,3}} {re.escape(name)}\n(.*?)(?=^#{{2,3}} |\Z)",
        _parts().get(part, ""),
        flags=re.M | re.S,
    )
    return match.group(1) if match else None


def run_scenario(scenario: dict) -> dict:
    if NODE is None:
        raise unittest.SkipTest("needs Node")
    done = subprocess.run(
        [
            NODE,
            str(ROOT / "tests" / "run_issue_workflow.mjs"),
            str(SCRIPT),
            json.dumps(scenario),
        ],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def run(**agents: dict | None) -> tuple[dict, list[dict]]:
    out = run_scenario({"agents": agents})
    assert out["error"] is None, out["error"]
    return out["result"], out["calls"]


def labels_of(calls: list[dict]) -> list[str]:
    return [c["opts"]["label"] for c in calls]


def prompt_for(calls: list[dict], label: str) -> str:
    return next(c["prompt"] for c in calls if c["opts"]["label"] == label)


VALID_BRIEF = """## Decision brief

### Question
Which option?

### Options
- Option A
- Option B

### Evidence for and against each option
- (measured) Option A saves time.
- (read) Option B is simpler.
- (assumed) Both fit the constraint.

### Trade-offs
A costs more.

### Dissent
Somebody dissents.

### Open questions and not measured
None.

### Recommendation
Option A.

### What the maintainer must decide
Choose.
"""

BRIEF_WITHOUT_ASSUMED = VALID_BRIEF.replace("- (assumed) Both fit the constraint.\n", "")
BRIEF_WITHOUT_MEASURED = VALID_BRIEF.replace("- (measured) Option A saves time.\n", "")


class TestDecisionWorkflowText(unittest.TestCase):
    def test_script_exists_and_names_its_meta_and_labels(self) -> None:
        self.assertTrue(SCRIPT.is_file())
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("name: 'make-decision'", script)
        self.assertIn("scriptPath", script)
        self.assertIn("forge: 'github'", script)
        self.assertIn("'needs-decision'", script)
        self.assertNotIn("--remove-label", script)

    @unittest.skipUnless(NODE, "needs Node")
    def test_script_parses_as_a_workflow_body(self) -> None:
        """Workflow scripts are async function bodies (they have `export const
        meta` and top-level `return`), so `node --check` is not a valid parser
        for them; parse the body the same way the workflow runner does."""
        wrapped = (
            "const fs = require('node:fs');"
            f"const path = {json.dumps(str(SCRIPT))};"
            "const source = fs.readFileSync(path, 'utf8').replace(/^export const meta/m, 'const meta');"
            "const AsyncFunction = (async () => {}).constructor;"
            "new AsyncFunction('args', 'agent', 'parallel', 'phase', 'log', source);"
            "console.log('parses');"
        )
        done = subprocess.run(
            [NODE, "-e", wrapped], capture_output=True, encoding="utf-8", timeout=30
        )
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_agents_md_has_every_part_the_script_names(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        numbered = set(re.findall(r"Part I, (\d+)", script))
        named = set(re.findall(r"AGENTS\.md Part II \(([^)]+)\)", script))
        self.assertTrue(numbered)
        self.assertTrue(
            {"Hard invariants", "Commands", "Edge cases", "Where to read more", "Traps"} <= named
        )
        part_one = "\n".join(_headings("I"))
        part_two = _headings("II")
        for number in numbered:
            self.assertRegex(part_one, rf"(?m)^{number}\. ", f"no section {number} in Part I")
        for name in named:
            self.assertIn(name, part_two, f"no section {name} in Part II")

    def test_local_media_rule_pointer_names_the_section_that_holds_the_rule(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        match = re.search(r"local-media rule in AGENTS\.md Part II \(([^)]+)\)", script)
        if match is None:
            self.fail("script names no AGENTS.md Part II section for the local-media rule")
        section = match.group(1)
        body = _section_body("II", section)
        self.assertIsNotNone(body, f"no section {section} in AGENTS.md Part II")
        self.assertIn("**Real media**", body or "", f"the real-media rule is not under {section}")
        self.assertIn("test_media/", body or "", f"the real-media paths are not under {section}")

    def test_env_requires_quoting_paths_that_can_contain_spaces(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertRegex(
            script,
            r"(?s)const ENV = `.*?Paths can contain spaces: always quote them\.",
        )

    def test_part_one_and_contributing_name_the_workflow_and_when_to_start_it(self) -> None:
        part_one = _parts().get("I", "")
        self.assertIn(".claude/workflows/make-decision.js", part_one)
        self.assertIn("needs-decision", part_one)
        self.assertRegex(part_one, re.compile(r"before the decision is asked", re.I))
        self.assertIn(".claude/workflows/make-decision.js", CONTRIBUTING)
        self.assertIn("needs-decision", CONTRIBUTING)
        self.assertRegex(CONTRIBUTING, re.compile(r"before the .*decision.*asked", re.I))

    def test_changelog_docs_bullet_names_the_issue(self) -> None:
        docs = CHANGELOG.split("### Docs", 1)[1].split("## [0.7.0]", 1)[0]
        self.assertIn("https://github.com/bennischober/ShrinkRay/issues/866", docs)
        self.assertIn(".claude/workflows/make-decision.js", docs)

    @unittest.skipUnless(NODE, "needs Node")
    def test_workflow_works_one_issue_per_run(self) -> None:
        for args, needle in (
            ({"issues": [12, 13]}, "one issue per run"),
            ({}, "args = {issue: 12}"),
            (None, "args = {issue: 12}"),
            ("#not-a-number", "args = {issue: 12}"),
        ):
            with self.subTest(args=args):
                out = run_scenario({"agents": {}, "args": args})
                self.assertEqual(out["calls"], [])
                self.assertIn(needle, out["error"])
        for args in (12, "12", "#12", {"issue": "12"}):
            with self.subTest(accepted=args):
                out = run_scenario({"agents": {}, "args": args})
                self.assertIsNone(out["error"])
                self.assertEqual(out["result"]["iid"], 12)


@unittest.skipUnless(NODE, "needs Node")
class TestDecisionWorkflow(unittest.TestCase):
    def test_full_flow_posts_one_brief_after_frame_measure_research_and_debate(self) -> None:
        result, calls = run()
        self.assertEqual(result["iid"], 12)
        self.assertEqual(result["outcome"], "brief_posted")
        self.assertEqual(result["title"], "A decision")
        self.assertEqual(result["comment_url"], COMMENT_URL)
        self.assertTrue(result["label_present"])
        self.assertEqual(result["recommendation"], "Option A")
        self.assertEqual(result["confidence"], "medium")
        self.assertEqual(result["what_would_change_it"], "new evidence")
        self.assertEqual(
            labels_of(calls),
            [
                "frame #12",
                "measure #12",
                "research #12",
                "debate #12 skeptic",
                "debate #12 pragmatist",
                "debate #12 architect",
                "debate #12 operator",
                "synthesize #12",
            ],
        )

    def test_every_prompt_requires_quoting_paths_that_can_contain_spaces(self) -> None:
        _, calls = run()
        for call in calls:
            with self.subTest(label=call["opts"]["label"]):
                self.assertIn("Paths can contain spaces: always quote them.", call["prompt"])

    def test_frame_prompt_frames_the_question_options_constraints_and_evidence(self) -> None:
        _, calls = run()
        prompt = prompt_for(calls, "frame #12")
        for needle in (
            "gh issue view 12 --comments",
            "linked issues and pull requests",
            'AGENTS.md Part I, 1 ("Ask or decide")',
            "AGENTS.md Part II (Hard invariants)",
            "AGENTS.md Part II (Where to read more)",
            "restate the decision question",
            "options",
            "constraints",
            "what would count as evidence",
            "status closed",
            "already_decided",
            "changes no tracked files",
            "merges nothing",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, prompt)

    def test_measure_prompt_demands_commands_environment_numbers_and_honest_gaps(self) -> None:
        _, calls = run()
        prompt = prompt_for(calls, "measure #12")
        for needle in (
            "AGENTS.md Part II (Commands)",
            "AGENTS.md Part II (Edge cases)",
            "AGENTS.md Part II (Hard invariants)",
            "FRAME",
            "scratch copy or detached worktree",
            "exact command",
            "environment",
            "numbers",
            "sample size",
            "not_measured",
            "required work",
            "never fake",
            "no preferred answer",
            "changes no tracked files",
            "merges nothing",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, prompt)

    def test_research_prompt_distinguishes_read_facts_from_inference_and_cites_sources(
        self,
    ) -> None:
        _, calls = run()
        prompt = prompt_for(calls, "research #12")
        for needle in (
            "AGENTS.md Part II (Where to read more)",
            'AGENTS.md Part I, 1 ("Ask or decide")',
            "FRAME",
            "release notes",
            "changelog",
            "version",
            "source",
            "read facts",
            "inferred",
            "library code",
            "no preferred answer",
            "changes no tracked files",
            "merges nothing",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, prompt)

    def test_debate_prompt_has_independent_perspectives_on_the_same_evidence(self) -> None:
        result, calls = run(
            **{
                "frame #12": {
                    "frame_markdown": "FRAME-SENTINEL",
                    "constraints": ["CONSTRAINT-SENTINEL"],
                },
                "measure #12": {
                    "report_markdown": "MEASURE-SENTINEL",
                    "not_measured": ["NOT-MEASURED-SENTINEL"],
                },
                "research #12": {"report_markdown": "RESEARCH-SENTINEL"},
                "debate #12 skeptic": {"argument_markdown": "SKEPTIC-ARG-SENTINEL"},
            }
        )
        self.assertEqual(result["outcome"], "brief_posted")
        debates = [c for c in calls if c["opts"]["label"].startswith("debate ")]
        self.assertGreaterEqual(len(debates), 3)
        perspectives = []
        for call in debates:
            prompt = call["prompt"]
            match = re.search(r"^Perspective:\s*([a-z-]+)$", prompt, flags=re.M)
            self.assertIsNotNone(match, prompt[:400])
            perspectives.append(match.group(1))
            for needle in (
                "same evidence and constraints",
                "no preferred answer",
                "trade-offs",
                "risks",
                "dissent",
                "FRAME-SENTINEL",
                "MEASURE-SENTINEL",
                "NOT-MEASURED-SENTINEL",
                "RESEARCH-SENTINEL",
                "CONSTRAINT-SENTINEL",
                "changes no tracked files",
                "merges nothing",
            ):
                with self.subTest(perspective=match.group(1), needle=needle):
                    self.assertIn(needle, prompt)
            self.assertNotIn("SKEPTIC-ARG-SENTINEL", prompt)
        self.assertEqual(len(set(perspectives)), len(perspectives))
        self.assertIn("skeptic", perspectives)
        synth_prompt = prompt_for(calls, "synthesize #12")
        self.assertIn("SKEPTIC-ARG-SENTINEL", synth_prompt)

    def test_synthesis_prompt_requires_every_brief_section_and_leaves_the_decision_open(
        self,
    ) -> None:
        _, calls = run()
        prompt = prompt_for(calls, "synthesize #12")
        for needle in (
            "## Decision brief",
            "### Question",
            "### Options",
            "### Evidence for and against each option",
            "### Trade-offs",
            "### Dissent",
            "### Open questions and not measured",
            "### Recommendation",
            "### What the maintainer must decide",
            "`measured`",
            "`read`",
            "`assumed`",
            "confidence",
            "what would change it",
            "not measured",
            "required work",
            "never remove the `needs-decision` label",
            'gh issue comment 12 --body-file "<file>"',
            "gh issue edit 12 --add-label needs-decision",
            "ask the maintainer to decide",
            "no local absolute paths",
            "no secrets",
            "no tracked files",
            "never merge",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, prompt)

    def test_closed_or_already_decided_issue_stops_after_framing_without_posting(self) -> None:
        for status in ("closed", "already_decided", "failed"):
            with self.subTest(status=status):
                result, calls = run(**{"frame #12": {"status": status, "note": "why"}})
                self.assertEqual(result["outcome"], status)
                self.assertEqual(labels_of(calls), ["frame #12"])
                self.assertNotIn("comment_url", result)

    def test_incomplete_frame_fails_before_investigation(self) -> None:
        for override in ({"question": "  "}, {"options": []}):
            with self.subTest(override=override):
                result, calls = run(**{"frame #12": override})
                self.assertEqual(result["outcome"], "failed")
                self.assertEqual(labels_of(calls), ["frame #12"])

    def test_a_dead_or_empty_investigation_or_debate_agent_fails_without_posting(self) -> None:
        cases = [
            ({"measure #12": None}, "measurement"),
            ({"research #12": None}, "research"),
            ({"measure #12": {"report_markdown": "  "}}, "measurement"),
            ({"research #12": {"report_markdown": ""}}, "research"),
            ({"debate #12 skeptic": None}, "skeptic"),
            ({"debate #12 architect": {"argument_markdown": ""}}, "architect"),
        ]
        for overrides, needle in cases:
            with self.subTest(needle=needle):
                result, calls = run(**overrides)
                self.assertEqual(result["outcome"], "failed")
                self.assertIn(needle, result["note"])
                self.assertNotIn("synthesize #12", labels_of(calls))

    def test_synthesis_validation_rejects_missing_parts_and_forbidden_side_effects(self) -> None:
        short_brief = "## Decision brief\n\n### Question\nWhy?"
        cases = [
            (None, "synthesis"),
            ({"status": "failed", "note": "could not post"}, "could not post"),
            ({"comment_url": ""}, "comment"),
            ({"brief_markdown": short_brief}, "Options"),
            ({"brief_markdown": BRIEF_WITHOUT_ASSUMED}, "assumed"),
            ({"brief_markdown": BRIEF_WITHOUT_MEASURED}, "measured"),
            ({"recommendation": ""}, "recommendation"),
            ({"confidence": ""}, "confidence"),
            ({"what_would_change_it": "  "}, "what would change"),
            ({"label_present": False}, "needs-decision"),
            ({"changed_tracked_files": True}, "changed_tracked_files"),
            ({"committed": True}, "committed"),
            ({"pushed": True}, "pushed"),
            ({"merged": True}, "merged"),
        ]
        for override, needle in cases:
            with self.subTest(needle=needle):
                result, _ = run(**{"synthesize #12": override})
                self.assertEqual(result["outcome"], "failed")
                self.assertIn(needle, result["note"])
                if (
                    override is not None
                    and "status" not in override
                    and "comment_url" not in override
                ):
                    self.assertEqual(result["comment_url"], COMMENT_URL)
                    self.assertIn("brief_markdown", result)
                    if "brief_markdown" in override:
                        self.assertEqual(result["brief_markdown"], override["brief_markdown"])

    def test_synthesis_validation_requires_the_sections_in_order_and_label_forms(self) -> None:
        reordered = VALID_BRIEF.replace(
            "### Question\nWhich option?\n\n### Options\n- Option A\n- Option B\n",
            "### Options\n- Option A\n- Option B\n\n### Question\nWhich option?\n",
        )
        abbreviated = VALID_BRIEF.replace(
            "### Evidence for and against each option", "### Evidence"
        )
        wrong_level = VALID_BRIEF.replace("### Question", "## Question", 1)
        label_outside_evidence = VALID_BRIEF.replace(
            "- (measured) Option A saves time.\n", ""
        ).replace("### Recommendation\nOption A.", "### Recommendation\nOption A was measured.")
        cases = [
            (reordered, "order"),
            (abbreviated, "Evidence for and against each option"),
            (wrong_level, "Question"),
            (label_outside_evidence, "measured"),
        ]
        for brief, needle in cases:
            with self.subTest(needle=needle):
                self.assertNotEqual(brief, VALID_BRIEF)
                result, _ = run(**{"synthesize #12": {"brief_markdown": brief}})
                self.assertEqual(result["outcome"], "failed")
                self.assertIn(needle, result["note"])
                self.assertEqual(result["comment_url"], COMMENT_URL)
                self.assertEqual(result["brief_markdown"], brief)

    def test_a_failure_after_posting_names_the_posted_brief(self) -> None:
        cases: list[tuple[dict[str, object], str]] = [
            ({"status": "failed", "label_present": False, "note": "no label"}, "after posting"),
            ({"brief_markdown": ""}, "no decision brief markdown"),
        ]
        for override, needle in cases:
            with self.subTest(needle=needle):
                result, _ = run(**{"synthesize #12": override})
                self.assertEqual(result["outcome"], "failed")
                self.assertIn(needle, result["note"])
                self.assertEqual(result["comment_url"], COMMENT_URL)
                self.assertEqual("brief_markdown" in result, "brief_markdown" not in override)

        result, _ = run(**{"synthesize #12": {"comment_url": ""}})
        self.assertIn("brief_markdown", result)
        self.assertNotIn("comment_url", result)

        result, _ = run(**{"synthesize #12": None})
        self.assertIn("check issue #12", result["note"])

    def test_synthesis_compares_the_checkout_with_the_start_of_the_run(self) -> None:
        _, calls = run()
        prompts = {call["opts"]["label"]: call["prompt"] for call in calls}
        self.assertIn("git status --porcelain", prompts["frame #12"])
        self.assertIn(" M someone/elses-file", prompts["synthesize #12"])
        for label, prompt in prompts.items():
            if label != "synthesize #12":
                self.assertNotIn("someone/elses-file", prompt)

        _, calls = run(**{"frame #12": {"git_status": ""}})
        self.assertIn(
            "(clean)", {call["opts"]["label"]: call["prompt"] for call in calls}["synthesize #12"]
        )

    def test_other_headings_and_code_blocks_do_not_fail_a_posted_brief(self) -> None:
        additions = {
            "a heading per option": "#### Option A\n",
            "an extra section": "### Notes\nExtra.\n",
            "a nested code block": "````text\n```sh\n# a comment\n```\n# another\n````\n",
            "a code block that opens in a bullet": "- ```\n  # a comment\n  ```\n",
            "code on a fence line": "```cmd```\n",
        }
        for name, text in additions.items():
            with self.subTest(name):
                brief = VALID_BRIEF.replace("- (measured)", text + "- (measured)", 1)
                self.assertNotEqual(brief, VALID_BRIEF)
                result, _ = run(**{"synthesize #12": {"brief_markdown": brief}})
                self.assertEqual(result["outcome"], "brief_posted", result["note"])

    def test_the_debate_is_kept_from_the_preference_of_the_author(self) -> None:
        _, calls = run()
        self.assertIn(
            "leave out who prefers or recommends which option", prompt_for(calls, "frame #12")
        )
        self.assertIn(
            "Do not read the issue, its comments", prompt_for(calls, "debate #12 skeptic")
        )

    def test_problems_that_a_step_reports_reach_the_brief_and_the_result(self) -> None:
        steps = {
            "frame #12": "frame",
            "measure #12": "measurement",
            "research #12": "research",
            "debate #12 skeptic": "debate skeptic",
        }
        result, calls = run(**{label: {"note": f"PROBLEM {label}"} for label in steps})
        expected = [f"{step}: PROBLEM {label}" for label, step in steps.items()]
        self.assertEqual(result["notes"], expected)
        for line in expected:
            self.assertIn(line, prompt_for(calls, "synthesize #12"))

    def test_the_label_is_added_before_the_comment_that_can_report_it(self) -> None:
        _, calls = run()
        prompt = next(
            c["prompt"] for c in calls if c["opts"]["label"].startswith("synthesize")
        ).split("Rules:")[-1]
        self.assertLess(prompt.index("--add-label"), prompt.index("gh issue comment"))

    def test_synthesis_forbidden_side_effects_fail_even_when_the_run_stops(self) -> None:
        for status in ("closed", "already_decided", "failed"):
            for flag in ("changed_tracked_files", "committed", "pushed", "merged"):
                with self.subTest(status=status, flag=flag):
                    result, _ = run(**{"synthesize #12": {"status": status, flag: True}})
                    self.assertEqual(result["outcome"], "failed")
                    self.assertIn(flag, result["note"])

    def test_synthesis_closed_or_decided_issue_is_not_a_posted_brief(self) -> None:
        for status in ("closed", "already_decided"):
            with self.subTest(status=status):
                result, calls = run(
                    **{
                        "synthesize #12": {
                            "status": status,
                            "comment_url": "",
                            "note": "state changed",
                        }
                    }
                )
                self.assertEqual(result["outcome"], status)
                self.assertEqual(result["note"], "state changed")
                self.assertIn("synthesize #12", labels_of(calls))


if __name__ == "__main__":
    unittest.main()
