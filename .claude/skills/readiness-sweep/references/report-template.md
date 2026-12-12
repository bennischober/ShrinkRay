# Report template

Written to `<workspace>/report.md`, then posted (leak-checked) as a comment on the tracking issue. The reader is the maintainer deciding whether to release, who has not followed the sweep. Lead with the verdict; keep evidence paths out of the public comment (they are local) and name the kind of evidence instead.

```markdown
**Readiness sweep, <date>, `<sha>`**

**Verdict: ready / not ready / provisional.** <Two sentences: the reason, and for "not ready" the shortest list that blocks.>

**What was tested.** <How the product ran (fresh image / release image / source mounted into an older image) and what that leaves untested; the media (synthetic; real films described by size, resolution and codec); the scope; how long it took.>

**Since the last sweep.** <Regressions first: closed issues that reproduce again. Then what is fixed and verified, as a count. Then what is new.>

**Blockers.**
- #N <title> - <one line: what the operator loses>

**Decisions needed from the maintainer.**
- #N <the question>

**Other new issues.** <Grouped by surface, one line each: #N title.>

**Coverage.**

<Paste the output of `scripts/ledger.py --count`: one line per ledger section, the three middle columns add up to Rows, and a row that ran but could not show anything counts as Not covered.>

**Not covered, and why.** <Every row that was not checked by running it, grouped. A safety row here makes the verdict provisional at best.>

**Regressions checked.** <n> closed issues: <n> still fixed, <n> regressed (#..), <n> could not be verified (#.. - why).

**Seen, not verified.** <Observations below the filing bar, with what would settle each.>

**What held up.** <What was tried hard and stood: which invariants survived which probes. This is a finding too - it is what an operator can rely on.>
```

Rules for the text:

- Every number in it comes from the ledger. Count the rows; do not estimate.
- "Verified" means run and observed. Anything else is called what it is.
- No film titles, file names, tokens, user names or local paths. Run `leakcheck.py --media <repository>/test_media` on the file before posting.
- If the sweep was partial, the first line says so and the verdict line reads "no verdict: partial sweep (<scope>)".
