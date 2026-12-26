export const meta = {
  name: 'issue',
  description: 'Bring one issue to main: worktree, failing test, code, independent review, pull request, merge or human hand-over. This script is the process; AGENTS.md is how to work',
  whenToUse: 'args: {issue: 12} - one issue per run; for several, one run each (AGENTS.md Part I, From issue to main). Start by scriptPath after git pull --ff-only; forge, limits and labels are set at the top of the script.',
  phases: [
    { title: 'Implement', detail: 'claim, branch + worktree, failing test, code, checks, push, pull request' },
    { title: 'Review', detail: 'fresh subagent per round, findings and answers on the PR, up to maxRounds' },
    { title: 'Merge', detail: 'human-review gate, brief, CI, merge or hand-over, cleanup' },
  ],
}

// This script is the definition of how an issue gets to main. AGENTS.md (Part I, "From issue to
// main") says so and does not repeat it: what an agent needs to know of the process stands in
// the prompts below, and someone who works an issue by hand follows the same steps. Project
// facts (the check command, edge cases, layout, hard invariants and human-review triggers) are
// read by the agents from AGENTS.md Part II; the script names none of this repo's own paths,
// commands or tools.
const CONFIG = {
  forge: 'github', // 'github' (CLI: gh)
  mainBranch: 'main',
  maxRounds: 5, // review rounds in one run, including rounds whose report did not count
  maxInvalidRounds: 3, // rounds whose report did not count before parking the PR
  maxMergeAttempts: 3, // times the merge step may send the branch back to review
}

// The labels are promises across sessions and hand-overs; rename one only together with the
// repo's labels and docs.
const LABELS = {
  reviewOpen: 'review-open',
  humanReview: 'needs-human-review',
  decision: 'needs-decision',
  frozen: 'old-ui', // work that something else replaces: never worked on by itself
}

// The commands are hints for the agents. An agent whose CLI refuses one reads its --help; it
// does not guess and does not work around the forge. `gh pr edit` and `gh issue|pr view --comments`
// are avoided: older gh versions (2.45.0) query the retired Projects (classic) cards there and fail.
const FORGES = {
  github: {
    name: 'GitHub', cli: 'gh', auth: 'gh auth status', request: 'pull request', MR: 'PR', ci: 'checks',
    issueView: i => `gh issue view ${i} --json title,state,labels,body,comments`,
    issueComment: i => `gh issue comment ${i} --body "<text>"`,
    issueLabel: (i, l) => `gh issue edit ${i} --add-label ${l}`,
    mrList: i => `gh pr list --state open --search "Closes #${i}" --json number,title,body,headRefName,labels`,
    mrListMerged: i => `gh pr list --state merged --search "Closes #${i}" --json number,title,body,mergedAt,labels`,
    mrCreate: (b, main, body) => `gh pr create --head ${b} --base ${main} --title "<issue title>" --body-file "${body}" --label ${LABELS.reviewOpen} --assignee @me`,
    mrView: n => `gh pr view ${n} --json title,state,labels,body,comments,reviews`,
    mrLabelAdd: (n, l) => `gh api "repos/{owner}/{repo}/issues/${n}/labels" -f "labels[]=${l}"`,
    mrLabelRemove: (n, l) => `gh api -X DELETE "repos/{owner}/{repo}/issues/${n}/labels/${l}"`,
    mrBody: (n, f) => `gh api -X PATCH "repos/{owner}/{repo}/pulls/${n}" -F "body=@${f}"`,
    mrComment: f => `gh pr comment <n> --body-file "${f}"`,
    ciWait: n => `gh pr checks ${n} --watch`,
    merge: n => `gh pr merge ${n} --merge`,
  },
}

const F = FORGES[CONFIG.forge]
if (!F) throw new Error(`CONFIG.forge is '${CONFIG.forge}': it must be one of ${Object.keys(FORGES).join(', ')}`)
if (typeof CONFIG.mainBranch !== 'string' || !/^[\w./-]+$/.test(CONFIG.mainBranch)) throw new Error('CONFIG.mainBranch must be the name of the main branch, e.g. main')
if (!Number.isInteger(CONFIG.maxRounds) || CONFIG.maxRounds < 1) throw new Error('CONFIG.maxRounds must be a positive integer')
if (!Number.isInteger(CONFIG.maxInvalidRounds) || CONFIG.maxInvalidRounds < 1) throw new Error('CONFIG.maxInvalidRounds must be a positive integer')
if (!Number.isInteger(CONFIG.maxMergeAttempts) || CONFIG.maxMergeAttempts < 1) throw new Error('CONFIG.maxMergeAttempts must be a positive integer')

// One issue per run: several issues are several runs. Whoever starts them decides which may
// run at the same time, so the script needs no order, no batch and no rule for what comes last.
if (args && args.issues !== undefined) throw new Error('This workflow works one issue per run: args = {issue: 12}. For several issues, start one run per issue.')
// `/issue 12` hands the script the bare argument; {issue: 12} is the form for a call by path.
const given = typeof args === 'number' || typeof args === 'string' ? args : args ? args.issue : undefined
const typed = typeof given === 'string' ? given.trim().replace(/^#/, '') : given // `/issue #12`
const iid = typeof typed === 'string' && /^\d+$/.test(typed) ? Number(typed) : typed
if (!Number.isInteger(iid) || iid <= 0) throw new Error('Pass the one issue to work on: `/issue 12`, or args = {issue: 12}')

const MAIN = CONFIG.mainBranch
const MAX_ROUNDS = CONFIG.maxRounds
const MAX_INVALID_ROUNDS = CONFIG.maxInvalidRounds
const MAX_MERGE_ATTEMPTS = CONFIG.maxMergeAttempts
// The script has no file access and must not name one machine's folders: agents resolve
// <main checkout> themselves; the worktree and the notes in its .tmp/ follow from it.
const WT = iid => `<main checkout>-wt-${iid}`

const ENV = `
Environment (check it yourself; nothing here was checked by the orchestrator):
- <main checkout> is the top folder of the repo's main checkout. Find it once with \`dirname "$(git rev-parse --path-format=absolute --git-common-dir)"\` (run in the session's working directory, which is inside the repo; unlike --show-toplevel this gives the main checkout also from inside a worktree) and from then on write the absolute path out in every command, because shell state does not carry over between your commands. The main checkout stays on branch ${MAIN}; do NOT change it, work only in your issue's worktree.
- The worktree of issue <iid> is the sibling folder "<main checkout>-wt-<iid>" (for #96: "<main checkout>-wt-96"), created with \`git -C "<main checkout>" worktree add ...\` on branch \`<type>/<iid>-<slug>\` from current ${MAIN}. Notes that are not part of the change (PR body draft, comment draft) go to the ignored folder ".tmp/" inside that worktree (mkdir -p it); they go away with the worktree. Paths can contain spaces: always quote them.
- ${F.name}: the project of the \`origin\` remote. \`${F.cli}\` finds it when run inside the main checkout or the worktree and must be logged in to its host (\`${F.auth}\`). Use ${F.cli} for issues, ${F.request}s, comments, labels and ${F.ci} (\`${F.cli} api\` where needed). The ${F.cli} commands named below are hints: if your version refuses one, read its --help. Replace a ${F.request}'s body with \`${F.mrBody('<n>', '<file>')}\`; \`{owner}\` and \`{repo}\` stay as written, ${F.cli} fills them in.
- Setup and checks: AGENTS.md Part II (Commands) names how a fresh checkout is set up and the check command (tests, lint, whatever "green" means here). A new worktree or copy is a fresh checkout: set it up as written there before you run anything. If the setup fails, stop and return failed with that reason. Make sure the checks run against that checkout's code and not the main checkout's (an editable install, a build folder or a cache can point there).
- Other runs may work other issues of this repo at the same time, each in its own worktree; all share one .git. A git command that fails because a \`.lock\` file exists is repeated after a few seconds; never delete a lock file, and touch no other issue's worktree or branch.
- Check yourself whether a GPU, Docker, a network service, a dataset or a real model is available before relying on it; whatever you could not run is reported as "assumed, not checked".
- Nothing you write to ${F.name} (comments, descriptions, the review comments) contains a local absolute path: a home folder names the person's account, and a ${F.request} may be public. Write "<main checkout>", "<main checkout>-wt-<iid>" or "<scratch>" instead, and for any other local folder a short "<name>".
- Everything written to ${F.name} by you is marked as written by an agent. Commits and ${F.MR} descriptions carry the attribution lines your harness gives you; add no others.
- AGENTS.md (already in your context) is binding: Part I (how to work, including "From issue to ${MAIN}" and its binding rules around this workflow) and Part II (the project's hard invariants, policy and conventions). How the issue gets to ${MAIN} step by step is what this prompt says; AGENTS.md does not repeat the mechanics but its Part I and Part II policy still binds you. You work only on the issue named to you, never pick issues yourself. Never push to ${MAIN} directly, never force-push a reviewed branch, never close/reopen a ${F.request}, no release/tag. A branch that does not contain current origin/${MAIN} gets it by a merge (merge, not rebase).
`

const REVIEW_RULES = `How the review works: every round is reviewed by one fresh subagent (it has no conversation with the author and no summary, plan or opinion from the author), at most ${MAX_ROUNDS} rounds. The PR carries the label \`${LABELS.reviewOpen}\` while the review-fix cycle is unfinished; before each round the reviewer verifies it is present and adds it if it is not, and the whole change is reviewed. A round counts only when the reviewer's report names the full reviewed commit and the reviewer ran the check command itself on that commit, and it reports no failure (a comment not posted, a label left in the wrong state, a copy that could not be set up); a workaround that worked is a note, not a failure; a round whose report does not count is repeated with a fresh reviewer and does not pass. A round passes only when its report has no findings, valid or not repeated. The author answers every numbered finding in a follow-up PR comment; any commit after a round starts another round. The reviewer reads the \`For the human reviewer\` brief in the PR body last, after forming its findings, and ends the comment with an unnumbered \`Brief check\` of observation lines only (what the diff touches and which of the brief's pointers exist), never verdicts; a contradiction between the echo and the brief is a numbered finding like any other. A finding that needs a product decision goes to the issue with the label \`${LABELS.decision}\` and stops the run; a finding that needs a human, or a review not passed after ${MAX_ROUNDS} rounds, parks the PR on \`${LABELS.humanReview}\`. The review passes when a round leaves no findings open and nothing was committed after the commit it reviewed: every later commit gets another round. The script keeps the rounds for the run result.`

const SHA = /^[0-9a-f]{40}$/i
const namesCommit = (reviewed, head) =>
  typeof reviewed === 'string' && typeof head === 'string' && SHA.test(reviewed) && SHA.test(head) &&
  reviewed.toLowerCase() === head.toLowerCase()
const counts = (rev, head) =>
  !!rev && rev.checks_run === true && namesCommit(rev.reviewed_commit, head) && Array.isArray(rev.findings) &&
  typeof rev.check_result_line === 'string' && rev.check_result_line.trim().length > 0 &&
  typeof rev.failure === 'string' && rev.failure.trim() === ''
const notCounted = rev =>
  'did not count (reviewer died, no full 40-character reviewed commit named, no own run of the checks, or a reported failure)' +
  (rev && typeof rev.failure === 'string' && rev.failure.trim() ? `; reported failure: ${rev.failure.trim()}` : '')
const reviewPassed = (rev, head) => counts(rev, head) && rev.findings.length === 0

const branchPattern = () => new RegExp(`^(?:feat|fix|docs|test|chore|refactor|perf|build|ci|style)/${iid}-[a-z0-9][a-z0-9-]*$`)
const posix = p => p.replace(/\\/g, '/').replace(/\/+$/, '')
const safeWorktree = p => {
  if (typeof p !== 'string' || !p || p.length > 1024) return false
  // Quoted into shell commands and prompts by later agents: refuse control characters and
  // anything inside double quotes that could expand (double quote, $, backtick). Backslashes
  // are normalized to / for Windows paths; apostrophes are literal inside double quotes.
  if (/[\u0000-\u001f\u007f"`$]/.test(p)) return false
  const q = p.replace(/\\/g, '/')
  if (!/^(?:\/|[A-Za-z]:\/)/.test(q)) return false
  if (/(?:^|\/)\.{1,2}(?:\/|$)/.test(posix(q))) return false
  return posix(q).endsWith(`-wt-${iid}`) && posix(q).length > `-wt-${iid}`.length + 1
}
const normalizeWorktree = p => p.replace(/\\/g, '/')

const IMPL_SCHEMA = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['ready', 'needs_decision', 'frozen', 'post_merge_review_owed', 'failed'] },
    title: { type: 'string', description: 'the issue title' },
    branch: { type: 'string' },
    worktree: { type: 'string', description: 'absolute path of the sibling worktree' },
    head_sha: { type: 'string', description: 'full sha of the pushed HEAD' },
    pr: { type: 'string', description: 'the pull request number' },
    note: { type: 'string', description: 'what was done / why it stopped; for needs_decision: the question and where it was posted' },
  },
  required: ['status', 'note'],
}

const REVIEW_SCHEMA = {
  type: 'object',
  properties: {
    reviewed_commit: { type: 'string', description: 'full sha you reviewed (HEAD of the branch at review time)' },
    checks_run: { type: 'boolean', description: 'true only if you ran the check command of AGENTS.md Part II (Commands) yourself on that commit in a copy' },
    check_result_line: { type: 'string', description: 'the result line(s) of that run, verbatim' },
    findings: { type: 'array', items: { type: 'object', properties: {
      n: { type: 'integer' }, place: { type: 'string' }, scenario: { type: 'string' }, suggestion: { type: 'string' },
    }, required: ['n', 'place', 'scenario', 'suggestion'] } },
    report_markdown: { type: 'string', description: 'the full report verbatim as posted as the Independent review comment: reviewed commit, what was executed with the result line of the checks, what was only read, numbered findings with place/scenario/suggestion, and the unnumbered Brief check last' },
    failure: { type: 'string', description: 'what failed and is still not done or left in the wrong state (review target mismatch, setup, checks that could not be run, posting the comment, the label); a round with a failure does not count. Checks that ran and are red are a numbered finding, not a failure. Empty if everything was done in the end' },
    note: { type: 'string', description: 'information only, never decides whether the round counts: a workaround that worked, anything worth knowing, or empty' },
  },
  required: ['reviewed_commit', 'checks_run', 'check_result_line', 'findings', 'report_markdown', 'failure', 'note'],
}

const ANSWER_SCHEMA = {
  type: 'object',
  properties: {
    answers_markdown: { type: 'string', description: 'one answer per finding number verbatim as posted: "fixed in <sha>" or "not changed, because ..." or "corrected (body edit, no code change)"' },
    head_sha: { type: 'string', description: 'full sha of the branch HEAD after your work' },
    committed: { type: 'boolean' },
    needs_decision: { type: 'boolean', description: 'true if a finding can only be resolved by a human decision' },
    needs_human_review: { type: 'boolean', description: 'true if a finding cannot be fixed or honestly dismissed and needs a human, or a bare re-raise was posted' },
    note: { type: 'string' },
  },
  required: ['answers_markdown', 'head_sha', 'committed', 'needs_decision', 'needs_human_review'],
}

const PARK_SCHEMA = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['parked', 'failed'] },
    note: { type: 'string', description: 'what was done; the cleanup commands with the real main checkout path' },
  },
  required: ['status', 'note'],
}

const MERGE_SCHEMA = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['merged', 'needs_human_review', 'needs_round', 'needs_answer', 'merge_refused', 'failed'] },
    pr: { type: 'string', description: 'number and URL' },
    head_sha: { type: 'string', description: 'new full HEAD sha when status is needs_round' },
    findings: { type: 'array', description: 'for needs_answer: the numbered findings from Independent review comments that have no answer, read from the PR thread', items: { type: 'object', properties: {
      n: { type: 'integer' }, place: { type: 'string' }, scenario: { type: 'string' }, suggestion: { type: 'string' },
    }, required: ['n', 'place', 'scenario', 'suggestion'] } },
    note: { type: 'string', description: `what happened: ${MAIN} merged in, human-review gate, CI result, findings of CI jobs and answers, cleanup result, why refused` },
  },
  required: ['status', 'note'],
}

let title = `#${iid}`
let round = 0
let head = null
let pr = null
log(`Starting #${iid}`)

// Every end of the run returns the same shape: the result of this one issue.
const result = (outcome, note, more = {}) => {
  log(`#${iid}: ${outcome}`)
  return { iid, title, outcome, note, rounds: round, pr, findings: [], ...more }
}

phase('Implement')
const impl = await agent(`You implement ${F.name} issue #${iid} end to end, as AGENTS.md (how to work) and the steps below (the process) say, up to (not including) the review by subagent; opening the pull request is part of your work. ${ENV}
Steps:
0. The user named this issue. Before the closed-issue check, find a merged pull request that actually closes this issue: list candidates with \`${F.mrListMerged(iid)}\` (a loose search), then for each candidate verify its body contains an exact closing reference to #${iid} (for example \`Closes #${iid}\` or \`Fixes #${iid}\`, not a different number), and check the PR timeline events (\`gh api repos/{owner}/{repo}/issues/<pr>/timeline --paginate\`) for the \`${LABELS.reviewOpen}\` label state at the merge moment — the label must have been added and not removed before it was merged; current labels from the list are not the state at merge. If such a merged PR exists, return status post_merge_review_owed with a note that the post-merge fresh review of ${MAIN} owed by AGENTS.md Part II (Merging and human review) has not run, and change nothing (do not remove a worktree). If the issue is closed for any other reason, or already labelled \`${LABELS.decision}\` with the question still open, return needs_decision/failed with the reason and change nothing. If the issue is open and carries the label \`${LABELS.frozen}\` (\`${F.issueView(iid)}\`), it is frozen (AGENTS.md Part II (Frozen work)): return status frozen with a note that names the label and says why such an issue is not worked on by itself, and change nothing — no assignment, no comment, no branch, no worktree, also when work on it already exists; never remove the label yourself, that is the maintainer's decision.
1. Ownership and claim: first look for work already in flight for this issue — an open ${F.request} (\`${F.mrList(iid)}\` candidates, each verified to contain an exact closing reference to #${iid} in its body), a branch matching \`<type>/${iid}-*\`, a worktree of this issue — and read the issue with all comments and linked issues (\`${F.issueView(iid)}\`). Ownership of an open ${F.request} is read only from the issue's claim thread, never from the ${F.request} list view: agents may share one GitHub login, so an assignee alone does not say which session owns an issue. It is not yours if its latest claim comment comes from another session with no hand-off after it; if you cannot tell — assigned, no claim or hand-off comment, recent pushes — comment on the issue what you found and return needs_decision, changing nothing. If a worktree of this issue has a ${F.request} that is already merged: verify the exact closing reference and the \`${LABELS.reviewOpen}\` timeline as in step 0; if that merged ${F.request} carried \`${LABELS.reviewOpen}\` when it was merged, return status post_merge_review_owed with a note that the post-merge fresh review of ${MAIN} owed by AGENTS.md Part II (Merging and human review) has not run, and change nothing; otherwise remove the merged worktree (\`git -C "<main checkout>" worktree remove ...\`, then \`git branch -d\`; nothing forced), not continue it. Otherwise claim the issue with \`gh issue edit ${iid} --add-assignee @me\` (if your account lacks permission, say so in the claim comment; a contributor without push access opens the PR without label and assignee and says so in the body) and post the restating comment (\`${F.issueComment(iid)}\`): the problem in your own words, the planned approach, the branch; post it when resuming too. A ${F.request} you resume is yours in full — its body, its tests, its mistakes — but its scope is still the issue's.
2. Read the code you change and its surroundings, the maps in AGENTS.md Part II (Layout), and the project docs AGENTS.md points to for the area. Read a library's code where you rely on its behaviour.
3. Branch and worktree: create the branch \`<type>/${iid}-<slug>\` from current origin/${MAIN} in the worktree "${WT(iid)}" (create it, or reuse it if it already exists for this branch). <type> is a Conventional Commit type: feat, fix, docs, test, chore, refactor, perf, build, ci or style; <slug> is short kebab-case. Set the worktree up as AGENTS.md Part II (Commands) says. Verify \`dirname "$(git -C "<worktree>" rev-parse --path-format=absolute --git-common-dir)"\` is <main checkout>, that its path is the sibling "<main checkout>-wt-${iid}", and use that absolute path in what you return. Work only there: the reviewers are sent to exactly this folder. Work found in a worktree of this issue at another path is moved here first: commit and push what is there, remove that worktree (nothing forced), add this one on the branch. A backport or another base than ${MAIN} is outside this workflow: stop, comment the question on the issue and return needs_decision.
4. Failing test first (run it, see it fail for the issue's reason), then the code, then the docs AGENTS.md names (Part I, 5), all in scope of the issue only (Part I, 3). A change without behaviour that can be tested (docs only) has no test; the ${F.MR} body then says so. Problems found on the way become NEW issues (title names the need, why, "Done when", label; AGENTS.md Part I, 8) — not part of this diff.
5. Check that the new test fails without the change (revert/falsify, see red, restore). Run the full check command of AGENTS.md Part II (Commands): green. Where AGENTS.md asks for more after changes to certain files (UI checks, dependency audit, smoke tests with real binaries), do that or say in the ${F.MR} why you could not. Think through the edge cases AGENTS.md Part II (Edge cases) names, as far as they apply, and those the change brings itself.
6. Read your own diff in the worktree, \`git -C "<worktree>" diff origin/${MAIN}...HEAD\`, as a stranger would (Part I, 6). Commit with a Conventional Commit message and push the branch (\`git push -u origin <branch>\`).
7. Open the ${F.request} if none is open for this branch, otherwise update its body from the repository's pull request template. It carries the label \`${LABELS.reviewOpen}\` and assignee @me when your account can add labels and assignees (\`${F.mrCreate('<type>/<iid>-<slug>', MAIN, '<worktree>/.tmp/' + iid + '-pr-body.md')}\`; keep "Closes #${iid}"); if GitHub refuses the label or assignee because the account has no push access (the contributor carve-out), open or update the PR without them and say so in the body. Fill EVERY section of the template: the \`For the human reviewer\` brief blockquote at the top (Does: one sentence, artifact not effect; Why a human: the trigger area or "n/a"; Check first or "none"; Spot-check: one minutes-level action with expected outcome or the honest "no minutes-level check exists for this class"; Not verified), Problem and root cause, Change, Verification (including the falsification result and the check result line), Edge cases considered, Risk, and the Independent review section saying the review comments are below. Write the body to "<worktree>/.tmp/${iid}-pr-body.md" (absolute path), search it for local absolute paths and replace each by its placeholder (see Environment), then post or edit it. After creating or updating it, verify \`gh pr view <pr> --json headRefOid -q .headRefOid\` equals the full HEAD sha you pushed; if not, stop and return failed. Do NOT start the review yourself.
If at ANY point the issue turns out to need a human decision (AGENTS.md Part I, 1, "Ask or decide"): stop, comment the concrete question on the issue, add the label \`${LABELS.decision}\` (\`${F.issueLabel(iid, LABELS.decision)}\`), push what is useful only if it is consistent, and return status needs_decision. If it fails for other reasons, return failed with what is done/missing.
Return status ready, the issue title, branch, absolute worktree path, full HEAD sha after push, the ${F.MR} number, and a note.`,
  { label: `implement #${iid}`, phase: 'Implement', schema: IMPL_SCHEMA })

if (impl && impl.title) title = impl.title
if (!impl || impl.status !== 'ready') return result(impl ? impl.status : 'failed', `not implemented: ${impl ? `${impl.status}: ${impl.note}` : 'implementer died'}`)
// The schema cannot make these depend on status 'ready'; without them the review prompts would
// name no commit, branch, worktree or pull request, so the run stops here.
const missing = ['head_sha', 'branch', 'worktree', 'pr'].filter(k => impl[k] === undefined || impl[k] === null || impl[k] === '')
if (missing.length || !SHA.test(impl.head_sha)) {
  return result('failed', `not reviewed: implementer returned ready without a usable ${missing.length ? missing.join(', ') : 'head_sha'}: ${impl.note}`)
}
pr = String(impl.pr).replace(/^#/, '').trim()
if (!/^\d+$/.test(pr)) return result('failed', `not reviewed: implementer returned ready without a usable pull request number: ${impl.note}`)
if (!branchPattern().test(impl.branch)) {
  return result('failed', `not reviewed: branch "${impl.branch}" is not <type>/${iid}-<slug> (Conventional Commit type, kebab-case slug): ${impl.note}`)
}
// The reviewers and the merge/park agents use the worktree path the implementer returned; it
// must be an absolute, quote-safe path ending in this issue's -wt-<iid> sibling suffix. The
// reviewer verifies it is the sibling of <main checkout> via the git common dir before work.
if (!safeWorktree(impl.worktree)) {
  return result('failed', `not reviewed: the worktree path ${JSON.stringify(impl.worktree)} is not an absolute, quote-safe sibling path ending -wt-${iid} ("${WT(iid)}"): ${impl.note}`)
}
impl.worktree = normalizeWorktree(impl.worktree)

head = impl.head_sha.toLowerCase()
const record = [] // {round, head, review, findings, answers, note}
let outcome = null
let note = null
let lastRound = null // {round, valid, findings, note}
let invalidRounds = 0
let mergeAttempts = 0
let skipReviewOnce = false

// Every park path requires a real park: a dead or failed park agent is a failed run, never a
// falsely reported needs_human_review.
const expectParked = (parked, reason) => {
  if (parked && parked.status === 'parked') return null
  return `failed: park agent ${parked ? `returned ${parked.status}: ${parked.note}` : 'died'} (needed human review: ${reason})`
}

const parkPr = async (reason, currentHead, extra = '') => {
  phase('Merge')
  return await agent(`You park pull request #${pr} (issue #${iid}, branch ${impl.branch}, worktree "${impl.worktree}") on ${LABELS.humanReview}. ${ENV}
Reason: ${reason}${extra ? `\n${extra}` : ''}
Read the issue, the pull request body and its full comment thread, and the final diff \`git -C "${impl.worktree}" diff origin/${MAIN}...${currentHead}\` yourself. Do not merge and do not change the branch.
Steps:
0. Verify the worktree path "${impl.worktree}" is the sibling of <main checkout> ending -wt-${iid} (\`dirname "$(git -C "${impl.worktree}" rev-parse --path-format=absolute --git-common-dir)"\` equals <main checkout>); if not, return status failed and change nothing.
1. Ensure the PR body carries the \`For the human reviewer\` brief at the top (the template blockquote): Does (one sentence, artifact not effect), Why a human (the trigger area or the reason), Check first (the finding or dispute that outranks everything, or "none"), Spot-check (one minutes-level action with expected outcome, or the honest "no minutes-level check exists for this class"), Not verified (what could not run, and why). Back every claim with a pointer (command, link, finding number, file+function) or put it under Not verified; no unsupported prose. Preserve every other section of the PR body.
2. Re-verify the brief against the final diff as the last act before applying the label: re-run the declared spot-check where one is declared, and re-check a declared "no minutes-level check exists for this class" against the final diff. If you edit the brief, post a one-line PR comment saying so after editing.
3. Add the label \`${LABELS.humanReview}\` (\`${F.mrLabelAdd(pr, LABELS.humanReview)}\`). Leave \`${LABELS.reviewOpen}\` on if it is there; parking never removes it. If the PR head is newer than the latest clean \`Independent review\` comment (for example a commit pushed while answering) and the PR does not carry \`${LABELS.reviewOpen}\`, add it before parking (\`${F.mrLabelAdd(pr, LABELS.reviewOpen)}\`): an unreviewed commit must never look like a finished cycle. If the reason is open findings, ensure a PR comment points to the open findings (by round and numbers). No local absolute paths in anything posted.
4. Leave the worktree and branch as they are: the person removes them after merging; no local paths in PR comments. Return status parked, a note saying what was done, and the two cleanup commands with <main checkout> written out as the real path: \`git -C "<main checkout>" worktree remove "${impl.worktree}"\`, then \`git -C "<main checkout>" branch -d ${impl.branch}\` (nothing forced).`,
    { label: `park #${iid}`, phase: 'Merge', schema: PARK_SCHEMA })
}

const runAnswer = async ({ findings, report, labelSuffix, roundText, extra = '' }) => {
  const extraSentence = extra ? ` ${extra}` : ''
  return await agent(`You are the author of branch ${impl.branch} for issue #${iid}, worktree "${impl.worktree}", pull request #${pr}. ${ENV}
Before answering, verify the review target: \`git -C "${impl.worktree}" rev-parse HEAD\` and \`gh pr view ${pr} --json headRefOid -q .headRefOid\` must both equal ${head}, and the worktree must be the sibling of <main checkout> ending -wt-${iid} (compare \`dirname "$(git -C "${impl.worktree}" rev-parse --path-format=absolute --git-common-dir)"\` with <main checkout>). If any of these differs, do not edit, commit or post: set needs_human_review true, committed false, and explain the mismatch in answers_markdown and note.
${roundText} reported on commit ${head}. Read the issue, the PR body and the full PR comment thread (\`${F.issueView(iid)}\`, \`${F.mrView(pr)}\`) yourself before answering.${extraSentence} Open findings:
${JSON.stringify(findings, null, 2)}
Full report of the reviewer:
${report}
Answer EVERY numbered finding in ONE follow-up PR comment, by number (e.g. "1. fixed in <sha>" or "1. not changed, because ..."). Fix it (test first where it is a bug, run the check command green before pushing, commit with a Conventional Commit message, push to the same branch — no force push) and answer "fixed in <sha>"; or answer "not changed, because ..." with a real reason. If this answer follows a clean review (the PR's \`${LABELS.reviewOpen}\` label was removed) and you push a commit, add the label \`${LABELS.reviewOpen}\` back immediately after pushing (\`${F.mrLabelAdd(pr, LABELS.reviewOpen)}\`): every push after a clean review re-opens the cycle. A fix that only edits the PR body, the brief or another section is answered "corrected (body edit, no code change)", because a body edit produces no commit SHA. If a fix touches a claim the brief makes, update the brief in the same push and say so in the answers comment. Write the answers comment to a file in "<worktree>/.tmp/${iid}-answers-${labelSuffix}.md", search it for local absolute paths and replace each by its placeholder, and post it with \`gh pr comment ${pr} --body-file "<file>"\` (this is the follow-up comment).
If a finding can only be resolved by a human decision: answer "not changed, needs-decision: <the concrete question>", comment the question on issue #${iid} (\`${F.issueComment(iid)}\`), add the label \`${LABELS.decision}\` (\`${F.issueLabel(iid, LABELS.decision)}\`), set needs_decision true and stop (push nothing unrelated).
If a finding cannot be fixed or honestly dismissed and is not a product choice: answer it with the reason, set needs_human_review true and stop; the workflow parks the PR on \`${LABELS.humanReview}\` with the brief. A bare re-raise of an already reasoned dismissal with no new evidence: post one line naming the dispute as the answer, set needs_human_review true and stop. A re-raise that adds evidence the answer did not address is a new finding — answer it normally.
Do not leave a finding without an answer. Return answers_markdown verbatim as posted, the full HEAD sha after your work, whether you committed, needs_decision, needs_human_review, and a note.`,
    { label: `answer #${iid} ${labelSuffix}`, phase: 'Review', schema: ANSWER_SCHEMA })
}

outer: while (true) {
  // ---- review rounds: fresh reviewer on the same commit; answers; another round after a commit ----
  let passed = skipReviewOnce
  skipReviewOnce = false
  while (!passed && round < MAX_ROUNDS) {
    round++
    phase('Review')
    const reviewBrief = `Review by subagent, round ${round}, for the pull request #${pr} of issue #${iid} (${F.name} project of the \`origin\` remote).
Branch: ${impl.branch} — commit to review: ${head}. Worktree (READ-ONLY for you): "${impl.worktree}".
Issue and pull request: read them yourself — \`${F.issueView(iid)}\`, \`${F.mrView(pr)}\`, the full diff \`gh pr diff ${pr}\` (or \`git diff origin/${MAIN}...${head}\`). You have no summary, plan or opinion from the author; the prompt names only the issue, PR, branch, commit and worktree the review needs, plus the process rules.
Before you start, verify the review target: \`git -C "${impl.worktree}" rev-parse HEAD\` and \`gh pr view ${pr} --json headRefOid -q .headRefOid\` must both equal ${head}, and the worktree must be the sibling of <main checkout> ending -wt-${iid} (compare \`dirname "$(git -C "${impl.worktree}" rev-parse --path-format=absolute --git-common-dir)"\` with <main checkout>). If any of these differs, do not review: set checks_run false, explain the mismatch in \`failure\`, leave the label on, and report it. Also verify the PR carries the label \`${LABELS.reviewOpen}\`; if it does not, add it (\`${F.mrLabelAdd(pr, LABELS.reviewOpen)}\`) and treat the cycle as unverified: review the whole change (not only earlier answers).
${REVIEW_RULES}
What to look for: correctness defects and violations of the hard invariants in AGENTS.md Part II; the code around the change and the split of modules in AGENTS.md Part II (Layout); the docs and claims against the code; the PR brief. Report only what you found, with no guidance on result or weights.
Checks: you MUST run the check command of AGENTS.md Part II (Commands) yourself on commit ${head} in a COPY outside the repo: e.g. \`git clone --no-hardlinks "${impl.worktree}" <scratch>/review-${iid}-r${round}\` or \`git -C "<main checkout>" worktree add --detach <scratch path> ${head}\`; set the copy up as AGENTS.md Part II (Commands) says so the checks run against the copy's code, and remove it afterwards. A report counts only if it names the full 40-character reviewed commit and attests that you ran the check command yourself with its result line. If your environment cannot run it, do not report checks_run true; report what failed in \`failure\`. A check command that ran and is red is a numbered finding, not a \`failure\`: checks_run is true and check_result_line is the red result line.
Reporting: post your findings as ONE PR comment headed \`Independent review\`; number the findings; if there are none, say that there are no findings. Write the comment to a file outside the worktree (e.g. in your scratch folder), search it for local absolute paths and replace each by its placeholder, and post it with \`${F.mrComment('<file>')}\` (i.e. \`gh pr comment ${pr} --body-file "<file>"\`). The author answers every number in a follow-up comment.
Read the \`For the human reviewer\` brief in the PR body LAST, after forming your findings. End your comment with an unnumbered \`Brief check\` section of observation lines only: what the diff touches (from \`gh pr diff ${pr} --name-only\`) and which of the brief's pointers exist (a finding number against the PR comment thread, a file+function against the diff; a command or link echoed as named) — never verdicts. A contradiction between the echo and the brief is a numbered finding like any other.
Label: if and only if your report has no findings and is valid (full reviewed commit named and checks run), immediately after posting the comment remove the label \`${LABELS.reviewOpen}\` (\`${F.mrLabelRemove(pr, LABELS.reviewOpen)}\`). The order is fixed: post the comment first, then remove the label. If you have findings, or the report is not valid, leave the label on. If a command is refused but you complete the step another way, that is a workaround: describe it in \`note\` and leave \`failure\` empty. If the comment is not posted or the label is not in the state it must have, say so in \`failure\`: the round then does not count.
Do not change the branch, the worktree or the PR otherwise.`
    const rev = await agent(`${reviewBrief}
${ENV}
You are an independent reviewer. You change neither the branch nor the worktree nor anything on ${F.name} except your review comment and the label handling above. Report the reviewed commit (full sha), checks run/result line, numbered findings (place, scenario, suggestion), and the full report verbatim.`,
      { label: `review #${iid} r${round}`, phase: 'Review', schema: REVIEW_SCHEMA })

    const valid = counts(rev, head)
    const findings = rev && Array.isArray(rev.findings) ? rev.findings : []
    const entry = { round, head, reviewed_commit: rev && rev.reviewed_commit,
      checks_run: rev && rev.checks_run === true, check_result_line: rev && rev.check_result_line,
      findings, answers: '', note: '', reviewer_note: rev && typeof rev.note === 'string' ? rev.note : '' }
    record.push(entry)
    lastRound = { round, valid, findings, note: '' }
    if (!valid) {
      invalidRounds++
      entry.note = `The review report ${notCounted(rev)}.`
      lastRound.note = notCounted(rev)
      if (invalidRounds >= MAX_INVALID_ROUNDS) {
        const reason = `Review reports for PR #${pr} on commit ${head} did not count in ${invalidRounds} rounds. The last one ${notCounted(rev)}. The review cannot pass without valid reports.`
        const parked = await parkPr(reason, head)
        const failure = expectParked(parked, reason)
        if (failure) { outcome = failure; note = failure; break outer }
        outcome = 'needs_human_review'
        note = parked.note
        break outer
      }
      continue // does not pass; fresh reviewer next round (round limit bounds it too)
    }
    if (reviewPassed(rev, head)) {
      passed = true
      break
    }

    // A valid report with findings: the author answers every number, fixes what should be fixed.
    const ans = await runAnswer({
      findings,
      report: rev.report_markdown,
      labelSuffix: `r${round}`,
      roundText: `Review round ${round}`,
    })
    if (!ans) { outcome = 'failed: author agent died during answers'; note = outcome; break outer }
    entry.answers = ans.answers_markdown
    if (ans.committed) {
      if (!SHA.test(ans.head_sha)) { outcome = 'failed: author committed but returned no usable head_sha'; note = outcome; break outer }
      head = ans.head_sha.toLowerCase()
      entry.head = head
    }
    if (ans.needs_decision) {
      outcome = 'needs_decision (raised during review)'
      note = ans.note || ans.answers_markdown
      break outer
    }
    if (ans.needs_human_review) {
      const reason = `A review finding needs a human: ${ans.note || ans.answers_markdown}`
      const parked = await parkPr(reason, head,
        `The author's answers comment is on PR #${pr}; open findings of round ${round}: ${JSON.stringify(findings)}`)
      const failure = expectParked(parked, reason)
      if (failure) { outcome = failure; note = failure; break outer }
      outcome = 'needs_human_review'
      note = parked.note
      break outer
    }
  }

  if (!passed) {
    const reason = lastRound && !lastRound.valid
      ? `Review not passed after ${MAX_ROUNDS} rounds: the last round's report ${lastRound.note}.`
      : `Review not passed after ${MAX_ROUNDS} rounds: the last round still had findings.` +
        (lastRound && lastRound.findings.length ? ` Open findings of the last round: ${JSON.stringify(lastRound.findings)}` : '')
    const parked = await parkPr(reason, head)
    const failure = expectParked(parked, reason)
    if (failure) { outcome = failure; note = failure; break }
    outcome = 'needs_human_review'
    note = parked.note
    break
  }

  // ---- merge or hand over, CI, merge, cleanup ----
  mergeAttempts++
  phase('Merge')
  const m = await agent(`You bring pull request #${pr} for issue #${iid} (branch ${impl.branch}, worktree "${impl.worktree}") to ${MAIN} or hand it to a human: the verified review state, the human-review gate, CI, merge or hand-over, and cleanup, in the steps below. ${ENV}
The last review round passed on commit ${head}: the fresh independent reviewer named that commit, ran the check command itself, reported no findings, and removed \`${LABELS.reviewOpen}\` after posting its clean \`Independent review\` comment.
Steps:
1. \`git fetch\`. Verify the worktree path "${impl.worktree}" is the sibling of <main checkout> ending -wt-${iid} (\`dirname "$(git -C "${impl.worktree}" rev-parse --path-format=absolute --git-common-dir)"\` equals <main checkout>), and verify that BOTH the worktree HEAD (\`git -C "${impl.worktree}" rev-parse HEAD\`) AND the PR's remote head (\`gh pr view ${pr} --json headRefOid -q .headRefOid\`) equal ${head}; if any of these differs, return failed with the mismatch (do not review or merge a commit that is not the PR's head). If the branch does not contain origin/${MAIN}: merge origin/${MAIN} into the branch (merge, not rebase), resolve every conflict, run the check command green, push, add the label \`${LABELS.reviewOpen}\` (any push after a clean review re-opens the cycle), post a PR comment saying what you resolved and why (no local paths), and return needs_round with the new head_sha. Do not go on in that case.
2. Verify the PR state on ${F.name}: the PR is open for this branch and carries neither \`${LABELS.reviewOpen}\` nor \`${LABELS.humanReview}\` (a PR carrying \`${LABELS.humanReview}\` is parked and is never merged by its author: stop and return needs_human_review without changing it, with a note that includes the two cleanup commands with <main checkout> written out as the real path: \`git -C "<main checkout>" worktree remove "${impl.worktree}"\`, then \`git -C "<main checkout>" branch -d ${impl.branch}\` (nothing forced)); the issue does not carry \`${LABELS.decision}\` (if it does, stop and return needs_human_review with the same cleanup commands in the note); every section of the repository's pull request template is filled in (brief, Problem and root cause, Change, Verification, Edge cases considered, Risk, Independent review) and \`Closes #${iid}\` is present. Repair PR metadata you can edit yourself instead of opening another review round: fill a missing template section, add \`Closes #${iid}\`, and update the Independent review section with links or pointers to the clean review comment and the answer reply. If the review state does not hold — \`${LABELS.reviewOpen}\` is still present, the latest \`Independent review\` comment does not report no findings on this commit or does not postdate the last commit — add \`${LABELS.reviewOpen}\` if it was missing, post a PR comment saying what is missing, and return needs_round with the current head_sha (a fresh review round is owed); do not merge. If a numbered finding in an \`Independent review\` comment has no answer in a later comment, do not merge and return needs_answer with those findings in \`findings\` (read them from the PR thread).
3. Human-review gate (fail closed): read AGENTS.md Part II (Merging and human review), then inspect the final diff \`git -C "${impl.worktree}" diff origin/${MAIN}...${head}\` (paths, dependencies and lockfiles, and the release changes AGENTS.md Part II names). If the change matches ANY human-review trigger, or you are unsure whether one applies, it applies:
   - Update the \`For the human reviewer\` brief at the top of the PR body (template blockquote: Does, Why a human, Check first, Spot-check, Not verified), preserving every other section; every claim backed by a pointer or under Not verified; update the Independent review section with the clean review comment and the reply that answers findings (their links or finding pointers).
   - Re-verify the brief against the final diff as the last act before applying the label: re-run the declared spot-check where one is declared, re-check a declared "no minutes-level check exists for this class" against the final diff. If you edit the brief after the last review, post a one-line PR comment saying so.
   - Add the label \`${LABELS.humanReview}\` (\`${F.mrLabelAdd(pr, LABELS.humanReview)}\`). Do not merge. Leave the worktree and branch as they are for the person; return status needs_human_review with a note saying what was done and the two cleanup commands with <main checkout> written out as the real path: \`git -C "<main checkout>" worktree remove "${impl.worktree}"\`, then \`git -C "<main checkout>" branch -d ${impl.branch}\` (nothing forced).
4. No human trigger: wait for the ${F.ci} of ${head} to finish (\`${F.ciWait(pr)}\`; poll with sleeps, up to ~45 min). Every check must be green (pending is not passed); read the results of ALL its jobs, also jobs that may fail without failing the required ${F.ci} (browser checks, security scans and the like): a new finding, or such a job that failed or wrote no report, is answered in a PR comment (fixed, or why not). If a fix is needed: fix in the worktree (test first), run the check command green, commit, push, add the label \`${LABELS.reviewOpen}\`, post what you fixed, and return needs_round with the new head_sha (no merge). If ${F.ci} is red for a reason you cannot fix, return failed or merge_refused with the reason and a note that includes the two cleanup commands with <main checkout> written out as the real path: \`git -C "<main checkout>" worktree remove "${impl.worktree}"\`, then \`git -C "<main checkout>" branch -d ${impl.branch}\` (nothing forced); do not merge.
5. What this merge would carry: inspect the merge commits already in \`origin/${MAIN}..${head}\` (e.g. \`git -C "${impl.worktree}" log --merges --format=%s origin/${MAIN}..${head}\`) and find any other PR whose branch was merged into this branch while its own review cycle was unfinished (query PRs including closed/merged, e.g. \`gh pr view <n> --json labels,state\` or \`gh pr list --state all\`). A PR whose row carries \`${LABELS.reviewOpen}\` is mid-cycle: do not merge — update the \`For the human reviewer\` brief at the top of this PR's body (Does, Why a human naming the carried PR and its \`${LABELS.reviewOpen}\`, Check first the PR pointer, Spot-check, Not verified) and re-verify it against the final diff as the last act before applying the label (re-run the declared spot-check, re-check a "no minutes-level check exists for this class" declaration against the final diff; if you edit the brief after the last review, post a one-line PR comment saying so), add the label \`${LABELS.humanReview}\`, leave the worktree and branch for the person, and return needs_human_review with a note saying what was done and the two cleanup commands with <main checkout> written out as the real path: \`git -C "<main checkout>" worktree remove "${impl.worktree}"\`, then \`git -C "<main checkout>" branch -d ${impl.branch}\` (nothing forced). Also ensure the branch has no conflicts with origin/${MAIN} (step 1 catches a missing main).
6. Merge (agent merge): if everything holds (review passed on this commit, clean review posted, findings answered, CI green, no conflicts, no \`${LABELS.reviewOpen}\`, no \`${LABELS.humanReview}\` on the PR, no \`${LABELS.decision}\` on the issue), merge with a merge commit, never squash or rebase: \`${F.merge(pr)}\` (or the API). Pass no option about the source branch. If ${F.name} refuses (permission, protection): return merge_refused with the reason; leave worktree and branch; note the two cleanup commands with <main checkout> written out as the real path: \`git -C "<main checkout>" worktree remove "${impl.worktree}"\`, then \`git -C "<main checkout>" branch -d ${impl.branch}\` (nothing forced).
7. After a successful merge: leave the main checkout alone (\`git pull\` there is not your job). Remove the worktree first (\`git -C "<main checkout>" worktree remove "${impl.worktree}"\`; its ignored .tmp/ goes with it). If git refuses because of modified or untracked files, look at them and report them in the note, do not force. Once the worktree is gone, delete the local branch (\`git -C "<main checkout>" branch -d ${impl.branch}\`; git deletes it only if it is merged into its upstream \`origin/${impl.branch}\`, set by \`git push -u\`, which stays until a fetch --prune, so do not fetch in between; if git refuses, keep the branch, never -D, and report it) and delete the remote branch if it still exists (\`git -C "<main checkout>" ls-remote --heads origin ${impl.branch}\`; if it prints the branch, \`git -C "<main checkout>" push origin --delete ${impl.branch}\` and verify it prints nothing — this works whether or not the forge deleted it automatically). Confirm issue #${iid} is closed (\`gh issue view ${iid} --json state\`); close it with \`gh issue close ${iid}\` if the reference did not close it. Return status merged with a note saying what happened, whether the worktree, local branch and remote branch are gone, and anything that remains.`,
    { label: `merge #${iid} a${mergeAttempts}`, phase: 'Merge', schema: MERGE_SCHEMA })

  if (!m) { outcome = 'failed: merge agent died'; note = outcome; break }
  note = m.note
  if (m.status === 'needs_answer') {
    const findings = Array.isArray(m.findings) ? m.findings : []
    if (!findings.length) { outcome = 'failed: merge step returned needs_answer without findings'; note = outcome; break }
    const ans = await runAnswer({
      findings,
      report: `The merge step reported findings without answers: ${m.note}`,
      labelSuffix: `m${mergeAttempts}`,
      roundText: `The merge step (attempt ${mergeAttempts})`,
      extra: 'Some numbered findings of the Independent review comments have no answer yet; read the full PR thread and answer every unanswered finding.',
    })
    if (!ans) { outcome = 'failed: author agent died during answers'; note = outcome; break }
    if (ans.committed) {
      if (!SHA.test(ans.head_sha)) { outcome = 'failed: author committed but returned no usable head_sha'; note = outcome; break }
      head = ans.head_sha.toLowerCase()
    }
    record.push({ round: `(answer after merge attempt ${mergeAttempts})`, head, reviewed_commit: '', checks_run: false,
      check_result_line: '', findings, answers: ans.answers_markdown, note: m.note, reviewer_note: '' })
    if (ans.needs_decision) {
      outcome = 'needs_decision (raised during review)'
      note = ans.note || ans.answers_markdown
      break
    }
    if (ans.needs_human_review) {
      const reason = `A review finding needs a human: ${ans.note || ans.answers_markdown}`
      const parked = await parkPr(reason, head, `The author's answers comment is on PR #${pr}; open findings: ${JSON.stringify(findings)}`)
      const failure = expectParked(parked, reason)
      if (failure) { outcome = failure; note = failure; break }
      outcome = 'needs_human_review'
      note = parked.note
      break
    }
    if (ans.committed) {
      if (mergeAttempts >= MAX_MERGE_ATTEMPTS) {
        const reason = `The branch changed in ${MAX_MERGE_ATTEMPTS} merge attempts in a row without reaching a merge. Last merge step: ${m.note}`
        const parked = await parkPr(reason, head)
        const failure = expectParked(parked, reason)
        if (failure) { outcome = failure; note = failure; break }
        outcome = 'needs_human_review'
        note = parked.note
        break
      }
      if (round >= MAX_ROUNDS) {
        const reason = `The branch changed after ${MAX_ROUNDS} review rounds; it needs another review round, which is the run's limit. Last merge step: ${m.note}`
        const parked = await parkPr(reason, head)
        const failure = expectParked(parked, reason)
        if (failure) { outcome = failure; note = failure; break }
        outcome = 'needs_human_review'
        note = parked.note
        break
      }
      note = null
      continue outer // a new commit needs another review round
    }
    if (mergeAttempts >= MAX_MERGE_ATTEMPTS) {
      const reason = `The merge step returned needs_answer in ${MAX_MERGE_ATTEMPTS} merge attempts without reaching a merge; no branch change is owed a review round. Last merge step: ${m.note}`
      const parked = await parkPr(reason, head)
      const failure = expectParked(parked, reason)
      if (failure) { outcome = failure; note = failure; break }
      outcome = 'needs_human_review'
      note = parked.note
      break
    }
    skipReviewOnce = true // the answers created no commit; go back to the merge step, no review round is owed
    note = null
    continue outer
  }
  if (m.status === 'needs_round') {
    if (!SHA.test(m.head_sha || '')) { outcome = `failed: the merge step returned needs_round without a usable head_sha: ${m.note}`; break }
    const newHead = m.head_sha.toLowerCase()
    const changed = newHead !== head
    if (changed) head = newHead
    record.push({ round: changed ? '(after merge attempt)' : '(merge step needs_round on the same commit)', head,
      reviewed_commit: '', checks_run: false, check_result_line: '', findings: [], answers: '',
      note: `Merge step: ${m.note}`, reviewer_note: '' })
    if (mergeAttempts >= MAX_MERGE_ATTEMPTS) {
      const reason = changed
        ? `The branch changed in ${MAX_MERGE_ATTEMPTS} merge attempts in a row without reaching a merge. Last merge step: ${m.note}`
        : `The merge step returned needs_round in ${MAX_MERGE_ATTEMPTS} merge attempts in a row without changing the branch. Last merge step: ${m.note}`
      const parked = await parkPr(reason, head)
      const failure = expectParked(parked, reason)
      if (failure) { outcome = failure; note = failure; break }
      outcome = 'needs_human_review'
      note = parked.note
      break
    }
    if (round >= MAX_ROUNDS) {
      const reason = changed
        ? `The branch changed after ${MAX_ROUNDS} review rounds; it needs another review round, which is the run's limit. Last merge step: ${m.note}`
        : `Review not passed after ${MAX_ROUNDS} rounds: the merge step returned needs_round on the same commit (no branch change), so another review round is the run's limit. Last merge step: ${m.note}`
      const parked = await parkPr(reason, head)
      const failure = expectParked(parked, reason)
      if (failure) { outcome = failure; note = failure; break }
      outcome = 'needs_human_review'
      note = parked.note
      break
    }
    note = null
    continue outer
  }
  if (m.status === 'needs_human_review') { outcome = 'needs_human_review'; break }
  if (m.status === 'merged') { outcome = 'merged'; break }
  if (m.status === 'merge_refused') { outcome = `merge_refused: ${m.note}`; break }
  outcome = `failed: ${m.status}: ${m.note}`
  break
}

return result(outcome, note || outcome, {
  rounds: round,
  pr,
  findings: record.map(r => ({
    round: r.round,
    head: r.head,
    reviewed_commit: r.reviewed_commit,
    checks_run: r.checks_run,
    findings: r.findings,
    answer: r.answers ? r.answers.slice(0, 600) : '',
    note: r.note,
    reviewer_note: r.reviewer_note,
  })),
})
