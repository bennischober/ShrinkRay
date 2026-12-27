export const meta = {
  name: 'issue',
  description: 'Bring one issue to main: worktree, failing test, code, independent review, pull request, merge or human hand-over. This script is the process; AGENTS.md is how to work',
  whenToUse: 'args: {issue: 12} - one issue per run; for several, one run each (AGENTS.md Part I, From issue to main). Start by scriptPath after git pull --ff-only; forge, limits and labels are set at the top of the script.',
  phases: [
    { title: 'Implement', detail: 'stop if an issue it depends on is open; claim, branch + worktree, failing test, code, checks, push, pull request' },
    { title: 'Review', detail: 'perspectives chosen for the change, a fresh subagent for each, one record comment per round on the PR, up to maxRounds per pull request' },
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
  maxRounds: 3, // review rounds that count, per pull request: a new run counts the ones already posted
  maxRepeats: 3, // rounds in one run that do not count because only unusable reports are repeated
  maxResolutionRounds: 3, // rounds that check how a conflict with the main branch was resolved, per conflict
  maxMergeAttempts: { main: 8, change: 3 }, // times the merge step may send the branch back, by cause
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
    merge: n => `gh pr merge ${n} --merge --match-head-commit <commit>`,
    ciMain: main => `gh run list --branch ${main} --commit <merge commit>`,
    issueCreate: `gh issue create --title "<title>" --label <label> --body-file "<file>"`,
  },
}

const F = FORGES[CONFIG.forge]
if (!F) throw new Error(`CONFIG.forge is '${CONFIG.forge}': it must be one of ${Object.keys(FORGES).join(', ')}`)
if (typeof CONFIG.mainBranch !== 'string' || !/^[\w./-]+$/.test(CONFIG.mainBranch)) throw new Error('CONFIG.mainBranch must be the name of the main branch, e.g. main')
if (!Number.isInteger(CONFIG.maxRounds) || CONFIG.maxRounds < 1) throw new Error('CONFIG.maxRounds must be a positive integer')
for (const [name, value] of [['maxRepeats', CONFIG.maxRepeats], ['maxResolutionRounds', CONFIG.maxResolutionRounds], ['maxMergeAttempts.main', CONFIG.maxMergeAttempts.main], ['maxMergeAttempts.change', CONFIG.maxMergeAttempts.change]]) {
  if (!Number.isInteger(value) || value < 1) throw new Error(`CONFIG.${name} must be a positive integer`)
}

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
const MAX_REPEATS = CONFIG.maxRepeats
const MAX_RESOLUTION_ROUNDS = CONFIG.maxResolutionRounds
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

// Who reviews. Correctness and user review every change that is more than docs or tests; an agent
// that is not the implementer picks two more for the change, from `when`. A perspective is a scope,
// not a guidance: it says which questions to ask, never what to find or how to weigh it.
const PERSPECTIVES = {
  correctness: {
    title: 'Correctness',
    when: 'always there',
    questions: `Does the change do what it should: everything the issue asks, nothing beside it (AGENTS.md Part I, 3)? Try the edge cases that AGENTS.md Part II (Edge cases) names, as far as they apply, and those the change brings itself. Check the hard invariants of AGENTS.md Part II. Does it fit the split of modules in AGENTS.md Part II (Layout) and the way things are done in the code around it? Does it change an interface that others rely on in a way that should have been a decision? Are the docs and claims true against the code? Does the new test fail without the change?`,
  },
  user: {
    title: 'User',
    when: 'the change alters what the user can do, sees or waits for',
    questions: `You take the place of the person who uses the project, as the product documents that AGENTS.md points to describe them. Which of their needs does the change serve, and can they afterwards do what was promised? (For work on the repo itself: the people it is for, and what they need.) Play it through as it happens in real use, with real data, over the hours or days it takes, with the user away. Look up every limit, timeout, default and size on that path, those the change adds and those it relies on: what is its value, is that realistic for this use, and what happens to the user's work when it is reached? Does the user understand what the project shows, what went wrong and what to do next?`,
  },
  security: {
    title: 'Security and abuse',
    when: 'commands, permissions, secrets, authentication, paths, untrusted text or network access are touched',
    questions: `What can a stranger (someone on the same network, a file or folder name, someone who writes in a public issue) or an agent do now that they could not do before? Combine each new ability with what already exists: does a chain of steps, each allowed by itself, lead around a gate or a boundary of the hard invariants? Assume that an agent follows an instruction hidden in a text it reads. Where does text from outside reach a prompt, a shell, a path, a URL or a log?`,
  },
  recovery: {
    title: 'Failure and recovery',
    when: 'the change has state that outlives a call, a connection, a process, a timeout or things that run at the same time',
    questions: `What happens at each step if the process crashes or restarts, the connection is lost, the disk is full, a call times out or never returns, two of them run at once, or the same thing runs twice? What is left behind, does the user see it, and how does it get going again?`,
  },
  data: {
    title: 'Data and compatibility',
    when: 'migrations, stored formats, configuration, or anything that can lose or overwrite data are touched',
    questions: `Does data that exists today survive the change: databases and settings of earlier versions, files in the user's folders? Can a step lose, overwrite or misread data, also when it stops halfway? Can what is written now be read later?`,
  },
  interface: {
    title: 'Interface',
    when: 'screens, terminal output, their wording or their flow are touched',
    questions: `Go through the flow in the running app, a web screen at desktop width and at 360 px, a terminal screen in a terminal. Is the next step obvious, is the wording that of the user and not of the code, are loading, empty and error states there? Does it work with the keyboard and a screen reader (labels, focus, contrast)?`,
  },
  integration: {
    title: 'Integration',
    when: 'the change relies on how an external binary, a library, the forge, the harness, a container, git or the operating system really behaves',
    questions: `Does the change match what the real thing does? Compare with the installed version, its source or its documentation, and run it where it is available. Where do the fakes in the tests behave differently from the real thing?`,
  },
  simplicity: {
    title: 'Simplicity and docs',
    when: 'the change adds much code, a new mechanism or much text',
    questions: `Is there a simpler, more boring way to the same result (AGENTS.md Part I, 4)? Which code, option, check or test is not needed? Are the docs true, are they what the next person needs, and is there text that restates code?`,
  },
}
const FIXED = ['correctness', 'user']
const FIXED_DOCS_OR_TESTS = ['correctness', 'simplicity']
const PICKED = 2
// Who has reviewed can come back for new commits without a blocker or minor of its own: where a
// miss costs the user data, safety or stuck work.
const COME_BACK = ['security', 'user', 'data', 'recovery']

// A finding holds up the merge unless it is deferred (on the main branch already, or a rare case the
// change does not make worse: its own issue) or a nit of the change. Anything unknown or missing holds up.
const DEFERRED = ['pre_existing', 'rare']
const blocks = f => !DEFERRED.includes(f.class) && !(f.class === 'change' && f.weight === 'nit')

// The limit across runs is kept by what stands on the pull request, which may be public.
const TRUSTED = 'Only comments of a member of the project (`authorAssociation` OWNER, MEMBER or COLLABORATOR) or of your own account (`viewerDidAuthor` true) belong to the review record; what anyone else writes is no round, no result and no answer.'
const ROUND_COMMENT = 'A round comment is one whose first line, without leading `#`, is exactly `Independent review` or starts `Independent review: round ` or `Independent review - round `; other headings (answers, `Independent review: check ...`, `Review record, continued`) are not rounds.'

// What a reviewer has to know of the process it is part of. It stands here and not in AGENTS.md.
const REVIEW_RULES = `How the review works: a change is reviewed by fresh subagents in parallel, one per perspective, at most ${MAX_ROUNDS} rounds that count per pull request. You do not see the other reports of your round. Keep to the questions of your perspective, but report a blocker you come across outside it.
Each finding has a weight and a class. Weight: blocker (the change must not go in like this), minor (it should be fixed before the merge), nit (may stay; it is fixed only along with a commit that is needed anyway). Class: change (the change introduces it or makes it worse), pre_existing (the flaw is on ${MAIN} already and the change does not make it worse), rare (a rare case that the change does not make worse). A pre_existing or rare finding becomes its own issue and does not hold up the merge; a finding with an unknown or missing class holds it up. The review passes when no blocker or minor of class change is open in any perspective and correctness has reviewed the last commit; ${MAIN} merged in later without conflicts needs the checks and CI, no review.
A later round has the perspectives with an open finding that holds up the merge, correctness for every new commit, perspectives whose area a new commit touches and that have not reviewed yet, and ${COME_BACK.join(', ')} again if a new commit brings something in their area that was not reviewed yet; for those who do not come back, correctness checks the answers to their other findings and looks at the new commits with their questions. After the last round that counts, fixes that no round has seen get one short check limited to them, together with the reviews that never counted, and a report of it that does not count is repeated like any other; if it finds something that holds up the merge, the run stops.
Your report counts only if it names the full commit you reviewed and reports no failure; that of correctness only if its reviewer ran the check command on that commit; that of user, for a change to a user interface, only if its reviewer tried it in the running app. Whoever is not correctness runs what the questions need and leaves the full check to correctness: reviewers run at the same time.
The issue is not beyond question: if what it asks for is wrong, incomplete or not good for the user, or if it settles something the user should decide, that is a finding too (place: "issue"), also when the change does exactly what the issue says.
A change that breaks the docs rule of AGENTS.md Part I, 5 (text that restates code, an AGENTS.md that grows without need) is a finding.
${TRUSTED}
The author answers every number of your report. Your report and the answers go verbatim into a comment on the pull request. You report what you found, with no guidance from the author on result or weights.`

const TRY_APP = `This change touches a user interface, or starting or running the resident process: use it in the running app yourself, in your copy, as AGENTS.md Part II (Trying a change) says, within the limits it sets. Say in the report what you did there and what you saw. Stop everything you started.`

const SHA = /^[0-9a-f]{40}$/i
const namesCommit = (reviewed, head) =>
  typeof reviewed === 'string' && typeof head === 'string' && SHA.test(reviewed) && SHA.test(head) &&
  reviewed.toLowerCase() === head.toLowerCase()
// Why a report does not count, or null. Only correctness runs the checks (once per round: a suite
// fails when several run at once); only user has to have tried a change of an interface.
const flaw = (rev, head, key, tryApp) => {
  if (!rev) return 'the reviewer died'
  if (!namesCommit(rev.reviewed_commit, head)) return 'it did not name the full commit under review'
  if (!Array.isArray(rev.findings)) return 'it returned no list of findings'
  if (typeof rev.failure !== 'string') return 'it did not say whether something failed'
  if (rev.failure.trim()) return `reported failure: ${rev.failure.trim()}`
  if (key === 'correctness' && !(rev.checks_run === true && typeof rev.check_result_line === 'string' && rev.check_result_line.trim())) return 'its reviewer did not run the checks'
  if (key === 'user' && tryApp && rev.app_tried !== true) return 'its reviewer did not try the change in the running app'
  return null
}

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

// Rounds as a later reviewer of this run gets them: per round the reports and the answers verbatim.
const renderRounds = record => record.map(r => [
  `### Round ${r.round}`,
  ...(r.reviewers ? [`Reviewers:\n${r.reviewers}`] : []),
  ...r.reviews.map(v => `#### ${v.title}\n\n${v.report}`),
  ...(r.note ? [r.note] : []),
  `#### Answers\n\n${r.answers || '(no findings to answer)'}`,
].join('\n\n')).join('\n\n')

const START_SCHEMA = {
  type: 'object',
  properties: {
    read: { type: 'boolean', description: 'true only if you read the issue itself and all its comments' },
    depends_on: { type: 'array', description: 'the issues that have to be done first; empty if there are none', items: { type: 'object', properties: {
      issue: { type: 'string', description: 'the reference alone, e.g. #12' },
      state: { type: 'string', enum: ['open', 'closed', 'unknown'], description: 'unknown: it could not be read' },
    }, required: ['issue', 'state'] } },
  },
  required: ['read', 'depends_on'],
}

const IMPL_SCHEMA = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['ready', 'needs_decision', 'frozen', 'post_merge_review_owed', 'failed'] },
    title: { type: 'string', description: 'the issue title' },
    branch: { type: 'string' },
    worktree: { type: 'string', description: 'absolute path of the sibling worktree' },
    head_sha: { type: 'string', description: 'full sha of the pushed HEAD' },
    pr: { type: 'string', description: 'the pull request number' },
    rounds_posted: { type: 'integer', description: 'the highest review round number on the pull request; 0 if it has no review comment' },
    rounds_counted: { type: 'integer', description: 'review rounds on the pull request that count; 0 if it has no review comment' },
    reviewed_head: { type: 'string', description: 'full sha that the last review comment names as reviewed; empty if there is none' },
    passed_head: { type: 'string', description: 'full sha the last review comment passed, only if the label of an unfinished review is off; else empty' },
    owed: { type: 'array', items: { type: 'string', enum: Object.keys(PERSPECTIVES) }, description: 'perspectives whose report the last review comment says does not count and is to be repeated; empty if there is none' },
    note: { type: 'string', description: 'what was done / why it stopped; for needs_decision: the question and where it was posted' },
  },
  required: ['status', 'note'],
}

const SELECTION_SCHEMA = {
  type: 'object',
  properties: {
    docs_or_tests_only: { type: 'boolean', description: 'true if what you looked at changes nothing but docs and tests' },
    security_touched: { type: 'boolean', description: `true if ${PERSPECTIVES.security.when}` },
    app_touched: { type: 'boolean', description: 'true if a user interface, or starting or running the resident process, changes' },
    why: { type: 'string', description: 'one or two sentences: what the change touches, as the reason for the three answers above' },
    picks: { type: 'array', items: { type: 'object', properties: {
      key: { type: 'string', enum: Object.keys(PERSPECTIVES) },
      reason: { type: 'string', description: 'one sentence: what in this change this perspective has to look at' },
    }, required: ['key', 'reason'] } },
  },
  required: ['docs_or_tests_only', 'security_touched', 'app_touched', 'why', 'picks'],
}
// For new commits: whether a perspective that has reviewed before has to come back for them.
const selectionSchema = asked => !asked.length ? SELECTION_SCHEMA : {
  ...SELECTION_SCHEMA,
  properties: { ...SELECTION_SCHEMA.properties, again: { type: 'object', required: asked, properties: Object.fromEntries(asked.map(key => [key, {
    type: 'object', required: ['unreviewed', 'reason'], properties: {
      unreviewed: { type: 'boolean', description: `true if ${key} has to come back, by the measure in the brief` },
      reason: { type: 'string', description: 'one sentence: what is new there, or why nothing is' },
    } }])) } },
  required: [...SELECTION_SCHEMA.required, 'again'],
}

const REVIEW_SCHEMA = {
  type: 'object',
  properties: {
    reviewed_commit: { type: 'string', description: 'full sha you reviewed (HEAD of the branch at review time)' },
    checks_run: { type: 'boolean', description: 'true only if you ran the check command of AGENTS.md Part II (Commands) yourself on that commit in a copy' },
    check_result_line: { type: 'string', description: 'the result line(s) of that run, verbatim; "not run" if you did not' },
    app_tried: { type: 'boolean', description: 'true only if you used the change in the running app yourself; the report says what you did there' },
    findings: { type: 'array', items: { type: 'object', properties: {
      n: { type: 'integer' }, weight: { type: 'string', enum: ['blocker', 'minor', 'nit'] },
      class: { type: 'string', enum: ['change', 'pre_existing', 'rare'] },
      place: { type: 'string' }, scenario: { type: 'string' }, suggestion: { type: 'string' },
      status: { type: 'string', enum: ['new', 'still_open', 'resolved'], description: 'for earlier findings in a later round; new findings are new' },
    }, required: ['n', 'weight', 'class', 'place', 'scenario', 'suggestion', 'status'] } },
    report_markdown: { type: 'string', description: 'the full report verbatim as it goes into the comment: reviewed commit, what was executed (with the result line of the checks, and what was tried in the running app), what was only read, numbered findings with weight/class/place/scenario/suggestion' },
    failure: { type: 'string', description: 'what failed and is still not done or left in the wrong state (review target mismatch, setup, checks that could not be run, the label); a report with a failure does not count. Checks that ran and are red are a numbered finding, not a failure. Empty if everything was done in the end' },
    note: { type: 'string', description: 'information only, never decides whether the report counts: a workaround that worked, or empty' },
  },
  required: ['reviewed_commit', 'checks_run', 'check_result_line', 'app_tried', 'findings', 'report_markdown', 'failure', 'note'],
}

const ANSWER_SCHEMA = {
  type: 'object',
  properties: {
    answers_markdown: { type: 'string', description: 'an answer for every finding id verbatim as posted: "fixed in <sha>", "not changed, because ...", "own issue #N" or "corrected (body edit, no code change)"' },
    head_sha: { type: 'string', description: 'full sha of the branch HEAD after your work' },
    committed: { type: 'boolean' },
    posted: { type: 'boolean', description: 'true only if the round comment is on the pull request and the label is in the state it must have' },
    needs_decision: { type: 'boolean', description: 'true if a finding can only be resolved by a human decision' },
    needs_human_review: { type: 'boolean', description: 'true if a finding cannot be fixed or honestly dismissed and needs a human, or a bare re-raise was posted' },
    note: { type: 'string' },
  },
  required: ['answers_markdown', 'head_sha', 'committed', 'posted', 'needs_decision', 'needs_human_review'],
}

const RECORD_SCHEMA = {
  type: 'object',
  properties: {
    posted: { type: 'boolean', description: 'true only if the round comment is on the pull request and the label is in the state it must have' },
    note: { type: 'string' },
  },
  required: ['posted', 'note'],
}

const PARK_SCHEMA = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['parked', 'failed'] },
    recommendation: { type: 'string', enum: ['smaller', 'another_way', 'drop', 'none'], description: 'for a run that stops at the round limit: exactly one of smaller, another_way, drop; else none' },
    note: { type: 'string', description: 'what was done; the cleanup commands with the real main checkout path' },
  },
  required: ['status', 'recommendation', 'note'],
}

const MERGE_SCHEMA = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['merged', 'needs_human_review', 'needs_round', 'merge_refused', 'failed'] },
    pr: { type: 'string', description: 'number and URL' },
    head_sha: { type: 'string', description: 'for needs_round: full sha of the branch HEAD now' },
    cause: { type: 'string', enum: ['main', 'change'], description: `for needs_round: 'main' if all that is new is ${MAIN} merged in, with conflicts resolved and what that made necessary; 'change' otherwise` },
    main_ci: { type: 'string', enum: ['green', 'red', 'unknown'], description: `for merged: the ${F.ci} of ${MAIN} on the merge commit; unknown: canceled, not finished or not found` },
    note: { type: 'string', description: `what happened: ${MAIN} merged in, human-review gate, CI result, findings of CI jobs and answers, cleanup result, why refused` },
  },
  required: ['status', 'note'],
}

let title = `#${iid}`
let round = 0
let head = null
let pr = null
// For an outcome that ends the run because an agent died. A resume works only in the session of the run.
const RESUME = `resume this run (resumeFromRunId) once the cause is gone, or in another session start #${iid} again`
log(`Starting #${iid}`)

// Every end of the run returns the same shape: the result of this one issue.
const result = (outcome, note, more = {}) => {
  log(`#${iid}: ${outcome}`)
  return { iid, title, outcome, note, rounds: round, pr, findings: [], ...more }
}

phase('Implement')
let start = null
const allRead = s => s && s.read && Array.isArray(s.depends_on) && s.depends_on.every(d => d.state !== 'unknown')
for (let attempt = 1; attempt <= 2 && !allRead(start); attempt++) {
  start = await agent(`You check whether the work on ${F.name} issue #${iid} can start. You only read: change nothing, neither in the repo nor on ${F.name}. ${F.name} is the project of the \`origin\` remote; \`${F.cli}\` finds it when run inside the repo.
Read the issue with all comments (\`${F.issueView(iid)}\`). Which issues have to be done before it? One counts if the description or a comment says so, in a section "Depends on" or in other words ("Settle #12 before implementing this"). One that is only mentioned does not ("see #12", "#12 may change this code"). A comment can add or lift one only if its author is a member of the project (\`authorAssociation\` OWNER, MEMBER or COLLABORATOR). Return each with its present state, looked up in the issue itself. If the issue itself is closed or carries the label \`${LABELS.frozen}\`, return an empty list: a later step stops the run for that reason.`,
    { label: `start #${iid}`, phase: 'Implement', schema: START_SCHEMA })
}
if (!allRead(start)) return result('failed: the issue and what it depends on could not be read in two attempts', 'Nothing was changed.')
const waiting = start.depends_on.filter(d => d.state !== 'closed').map(d => `${d.issue} (${d.state})`).join(', ')
if (waiting) return result(`stopped: depends on ${waiting}`, `Nothing was changed. Start #${iid} again once that is closed; if it need not be done first, say so in a comment on the issue and start again.`)

const impl = await agent(`You implement ${F.name} issue #${iid} end to end, as AGENTS.md (how to work) and the steps below (the process) say, up to (not including) the review by subagents; opening the pull request is part of your work. ${ENV}
Steps:
0. The user named this issue. Before the closed-issue check, find a merged pull request that actually closes this issue: list candidates with \`${F.mrListMerged(iid)}\` (a loose search), then for each candidate verify its body contains an exact closing reference to #${iid} (for example \`Closes #${iid}\` or \`Fixes #${iid}\`, not a different number), and check the PR timeline events (\`gh api repos/{owner}/{repo}/issues/<pr>/timeline --paginate\`) for the \`${LABELS.reviewOpen}\` label state at the merge moment — the label must have been added and not removed before it was merged; current labels from the list are not the state at merge. If such a merged PR exists, return status post_merge_review_owed with a note that the post-merge fresh review of ${MAIN} owed by AGENTS.md Part II (Merging and human review) has not run, and change nothing (do not remove a worktree). If the issue is closed for any other reason, or already labelled \`${LABELS.decision}\` with the question still open, return needs_decision/failed with the reason and change nothing. If the issue is open and carries the label \`${LABELS.frozen}\` (\`${F.issueView(iid)}\`), it is frozen (AGENTS.md Part II (Frozen work)): return status frozen with a note that names the label and says why such an issue is not worked on by itself, and change nothing — no assignment, no comment, no branch, no worktree, also when work on it already exists; never remove the label yourself, that is the maintainer's decision.
1. Ownership and claim: first look for work already in flight for this issue — an open ${F.request} (\`${F.mrList(iid)}\` candidates, each verified to contain an exact closing reference to #${iid} in its body), a branch matching \`<type>/${iid}-*\`, a worktree of this issue — and read the issue with all comments and linked issues (\`${F.issueView(iid)}\`). Ownership of an open ${F.request} is read only from the issue's claim thread, never from the ${F.request} list view: agents may share one GitHub login, so an assignee alone does not say which session owns an issue. It is not yours if its latest claim comment comes from another session with no hand-off after it; if you cannot tell — assigned, no claim or hand-off comment, recent pushes — comment on the issue what you found and return needs_decision, changing nothing. If a worktree of this issue has a ${F.request} that is already merged: verify the exact closing reference and the \`${LABELS.reviewOpen}\` timeline as in step 0; if that merged ${F.request} carried \`${LABELS.reviewOpen}\` when it was merged, return status post_merge_review_owed with a note that the post-merge fresh review of ${MAIN} owed by AGENTS.md Part II (Merging and human review) has not run, and change nothing; otherwise remove the merged worktree (\`git -C "<main checkout>" worktree remove ...\`, then \`git branch -d\`; nothing forced), not continue it. Otherwise claim the issue with \`gh issue edit ${iid} --add-assignee @me\` (if your account lacks permission, say so in the claim comment; a contributor without push access opens the PR without label and assignee and says so in the body) and post the restating comment (\`${F.issueComment(iid)}\`): the problem in your own words, the planned approach, the branch; post it when resuming too. A ${F.request} you resume is yours in full — its body, its tests, its mistakes — but its scope is still the issue's. Before you change anything on it, count its review as step 8 says: if ${MAX_ROUNDS} or more rounds count already, the limit is reached; change nothing on the branch (no commit, no merge of ${MAIN}), only create or reuse the worktree of step 3 on the ${F.request}'s branch (fetched first if it is not local), which the steps after you need, then go to step 8.
2. Read the code you change and its surroundings, the maps in AGENTS.md Part II (Layout), and the project docs AGENTS.md points to for the area. Read a library's code where you rely on its behaviour.
3. Branch and worktree: create the branch \`<type>/${iid}-<slug>\` from current origin/${MAIN} in the worktree "${WT(iid)}" (create it, or reuse it if it already exists for this branch). <type> is a Conventional Commit type: feat, fix, docs, test, chore, refactor, perf, build, ci or style; <slug> is short kebab-case. Set the worktree up as AGENTS.md Part II (Commands) says. Verify \`dirname "$(git -C "<worktree>" rev-parse --path-format=absolute --git-common-dir)"\` is <main checkout>, that its path is the sibling "<main checkout>-wt-${iid}", and use that absolute path in what you return. Work only there: the reviewers are sent to exactly this folder. Work found in a worktree of this issue at another path is moved here first: commit and push what is there, remove that worktree (nothing forced), add this one on the branch. A backport or another base than ${MAIN} is outside this workflow: stop, comment the question on the issue and return needs_decision.
4. Failing test first (run it, see it fail for the issue's reason), then the code, then the docs AGENTS.md names (Part I, 5), all in scope of the issue only (Part I, 3). A change without behaviour that can be tested (docs only) has no test; the ${F.MR} body then says so. Problems found on the way become NEW issues (title names the need, why, "Done when", label; AGENTS.md Part I, 8) — not part of this diff.
5. Check that the new test fails without the change (revert/falsify, see red, restore). Run the full check command of AGENTS.md Part II (Commands): green. Where AGENTS.md asks for more after changes to certain files (UI checks, dependency audit, smoke tests with real binaries), do that or say in the ${F.MR} why you could not. Think through the edge cases AGENTS.md Part II (Edge cases) names, as far as they apply, and those the change brings itself.
6. Read your own diff in the worktree, \`git -C "<worktree>" diff origin/${MAIN}...HEAD\`, as a stranger would (Part I, 6). Commit with a Conventional Commit message and push the branch (\`git push -u origin <branch>\`).
7. Open the ${F.request} if none is open for this branch, otherwise update its body from the repository's pull request template. It carries the label \`${LABELS.reviewOpen}\` (not added again to a pull request whose last review comment passed the HEAD you leave, or a commit after which there are only merges of ${MAIN} without conflicts, as step 8 tells them) and assignee @me when your account can add labels and assignees (\`${F.mrCreate('<type>/<iid>-<slug>', MAIN, '<worktree>/.tmp/' + iid + '-pr-body.md')}\`; keep "Closes #${iid}"); if GitHub refuses the label or assignee because the account has no push access (the contributor carve-out), open or update the PR without them and say so in the body. Fill EVERY section of the template: the \`For the human reviewer\` brief blockquote at the top (Does: one sentence, artifact not effect; Why a human: the trigger area or "n/a"; Check first or "none"; Spot-check: one minutes-level action with expected outcome or the honest "no minutes-level check exists for this class"; Not verified), Problem and root cause, Change, Verification (including the falsification result and the check result line), Edge cases considered, Risk, and the Independent review section saying the review comments are below. Write the body to "<worktree>/.tmp/${iid}-pr-body.md" (absolute path), search it for local absolute paths and replace each by its placeholder (see Environment), then post or edit it. After creating or updating it, verify \`gh pr view <pr> --json headRefOid -q .headRefOid\` equals the full HEAD sha you pushed; if not, stop and return failed. Do NOT start the review yourself.
8. Count the review of this pull request: read its comments (\`${F.mrView('<pr>')}\`). ${TRUSTED} ${ROUND_COMMENT} Each round comment is one round, from this or an earlier run. rounds_posted is the highest round number, where a comment without a number takes the next one in the order of posting; rounds_counted is how many are not marked \`not counted\`; reviewed_head is the full commit the last one names as reviewed; passed_head is that commit only if the last one passed (\`Result: passed\`, or no findings) and the label \`${LABELS.reviewOpen}\` is off. owed: the perspectives the last one names after \`Repeated with a fresh subagent:\`, as keys (${Object.entries(PERSPECTIVES).map(([key, p]) => `${key}: ${p.title}`).join(', ')}); empty if it names none or passed. A pull request without review comments: 0, 0, empty, empty, empty.
   If every commit on the branch after the one that passed is a merge of ${MAIN} without conflicts (\`git log -p --first-parent --remerge-diff <that commit>..HEAD\` shows no diff), report HEAD as reviewed_head and passed_head: such a merge needs no review.
If at ANY point the issue turns out to need a human decision (AGENTS.md Part I, 1, "Ask or decide"): stop, comment the concrete question on the issue, add the label \`${LABELS.decision}\` (\`${F.issueLabel(iid, LABELS.decision)}\`), push what is useful only if it is consistent, and return status needs_decision. If it fails for other reasons, return failed with what is done/missing.
Return status ready, the issue title, branch, absolute worktree path, full HEAD sha after push, the ${F.MR} number, the review counts of step 8, and a note.`,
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
const posted = impl.rounds_posted
const counted = impl.rounds_counted
if (!Number.isInteger(posted) || !Number.isInteger(counted) || counted < 0 || posted < counted || !Array.isArray(impl.owed)) {
  return result('failed', `not reviewed: the implementer returned no usable count of the review rounds already on the pull request, so the limit cannot be kept: ${impl.note}`)
}
const sha = value => typeof value === 'string' && SHA.test(value) ? value.toLowerCase() : null

head = impl.head_sha.toLowerCase()
round = posted // all rounds of the pull request, as the comments number them
let used = counted // those that count towards MAX_ROUNDS
let repeats = 0
let resolvedFrom = null // the commit that had passed before main was merged in with conflicts, while that is under review
let resolutionRounds = 0
const mergeAttempts = { main: 0, change: 0 }
let mergeStep = 0
const record = [] // {round, head, kind, reviews, answers, note}
let outcome = null
let note = null
let reviewedHead = sha(impl.reviewed_head) // the last commit correctness reviewed
const alreadyPassed = sha(impl.passed_head) === head

let due = new Map() // perspective -> why it is in the next round
let away = [] // who has reviewed and does not come back for the new commits, and why
let unchecked = [] // {id, key, round}: findings whose answer no report that counts has checked yet
const seen = new Map() // perspective -> commit of its last report that counts
const heard = new Set() // perspectives whose findings went to the author
let docsOrTestsOnly = false
let tryApp = false // a change to an interface that no user report that counts has tried yet
let owed = new Set(alreadyPassed ? [] : impl.owed) // perspectives whose last report does not count

// Whether a short check is owed: the rounds that count are used up, and the branch has moved since
// correctness last reviewed it, or a report of the short check of this run does not count yet.
let shortOpen = false
const shortDue = () => !resolvedFrom && used >= MAX_ROUNDS && reviewedHead !== null && (head !== reviewedHead || shortOpen)
const roundLeft = () => resolvedFrom ? resolutionRounds < MAX_RESOLUTION_ROUNDS : used < MAX_ROUNDS || shortDue()
const stillDue = () => [...due].map(([key, why]) => `${PERSPECTIVES[key].title} (${why})`).join(', ')
// Findings as another agent gets them: `id` names the perspective, so its key and number are left out.
const forAgent = findings => JSON.stringify(findings.map(({ key, n, ...f }) => f), null, 2)
const NO_SELECTION = `failed: no usable selection of reviewers in two attempts, so the change is not reviewed and not merged; if its agent died: ${RESUME}`

// Asks a separate agent what the whole change (since = null) or the commits since a reviewed one
// touch, and adds the reviewers that follow from it to `due`. What must not depend on one agent's
// pick is decided here. Returns false if there is no usable answer.
async function select(since, found = []) {
  const taken = since ? [...due.keys()] : FIXED
  // Who has reviewed before does not come back by a pick, but by an answer of its own.
  const asked = since ? COME_BACK.filter(key => seen.has(key) && !due.has(key)) : []
  const others = since ? [...seen.keys()].filter(key => !COME_BACK.includes(key) && !due.has(key)) : []
  const choice = Object.entries(PERSPECTIVES).filter(([key]) => !taken.includes(key) && !seen.has(key))
  for (let attempt = 1; attempt <= 2; attempt++) {
    const s = await agent(`You choose who reviews ${since ? `the new commits ${since}..${head}` : 'the change'} for issue #${iid}, branch ${impl.branch}, commit ${head}, worktree "${impl.worktree}" (READ-ONLY for you). You did not write the change and you do not review it. ${ENV}
Read the issue with all comments (\`${F.issueView(iid)}\`) and ${since ? `the new commits (\`git log -p --first-parent --remerge-diff ${since}..${head}\`; what came in with a merge of ${MAIN} was reviewed there, so of a merge this shows only how conflicts were resolved)` : `the full diff (\`git diff origin/${MAIN}...${head}\`)`}. Do not go by what the author says about the change. Then answer what ${since ? 'the new commits touch' : 'it touches'}, and pick from these perspectives:
${choice.map(([key, p]) => `- ${key} (${p.title}): ${p.when}`).join('\n')}
${since
? `Already in the next round: ${taken.join(', ')}. Pick each further perspective whose area the new commits touch, with a reason; none if they touch none.${others.length ? ` Not to be picked, since they have reviewed and correctness looks at the new commits for them: ${others.join(', ')}.` : ''}${asked.length ? `
These have reviewed before:
${asked.map(key => `- ${key} (${PERSPECTIVES[key].title}): its area is touched if ${PERSPECTIVES[key].when}`).join('\n')}
Answer for each under "again" whether it has to come back, and name what is new, or why nothing is. It has to if the new commits change something in its area that was not reviewed yet and that could hold a problem to be fixed before the merge. What only does what a finding of its own asked for is not new; a fix for another perspective's finding can be. For security and data: in doubt, yes.` : ''}${found.length ? `
The findings of the last round, which the new commits answer:\n${forAgent(found)}` : ''}`
: `Correctness and user are always there. Pick the ${PICKED} others from which a serious problem in this change is most likely to be found, most important first, each with a reason; none if the change is docs or tests only (it is reviewed by ${FIXED_DOCS_OR_TESTS.join(' and ')}, and by security where its areas are touched).`}`,
      { label: `select #${iid} r${round + 1}`, phase: 'Review', schema: selectionSchema(asked) })
    if (!s || !Array.isArray(s.picks)) continue
    const picks = new Map(s.picks.filter(p => choice.some(([key]) => key === p.key)).map(p => [p.key, `picked: ${p.reason}`]))
    const onlyDocsOrTests = s.docs_or_tests_only && !s.app_touched
    const must = (key, why) => { if (!due.has(key) && !picks.has(key)) picks.set(key, `${why}: ${s.why}`) }
    if (since) {
      if (asked.some(key => !s.again || !s.again[key])) continue
      if (s.security_touched && !seen.has('security')) must('security', 'the new commits touch its areas')
      if (s.app_touched && !seen.has('user')) must('user', 'the new commits change the app')
      for (const key of asked) if (s.again[key].unreviewed) picks.set(key, `not reviewed yet in its area: ${s.again[key].reason}`)
      if (docsOrTestsOnly && !onlyDocsOrTests) must('user', 'no longer docs or tests only')
      docsOrTestsOnly = docsOrTestsOnly && onlyDocsOrTests
      for (const [key, why] of picks) due.set(key, why)
      away = [...asked.filter(key => !due.has(key)).map(key => [key, s.again[key].reason]), ...others.map(key => [key, 'correctness looks at the new commits for it'])]
        .map(([key, why]) => `- ${PERSPECTIVES[key].title} does not come back: ${why}`)
    } else if (onlyDocsOrTests) {
      docsOrTestsOnly = true
      for (const key of FIXED_DOCS_OR_TESTS) due.set(key, `docs or tests only: ${s.why}`)
      if (s.security_touched) due.set('security', `always for its areas: ${s.why}`)
    } else {
      // Security comes first where its areas are touched, picked or not: the cut below must not drop it.
      const forced = s.security_touched ? [['security', `always for its areas: ${s.why}`]] : []
      const chosen = [...new Map([...forced, ...picks])]
      if (chosen.length < PICKED) continue
      for (const key of FIXED) due.set(key, 'always there')
      for (const [key, why] of chosen.slice(0, PICKED)) due.set(key, why)
    }
    tryApp = tryApp || s.app_touched
    return true
  }
  return false
}

// Every park path requires a real park: a dead or failed park agent is a failed run, never a
// falsely reported needs_human_review.
const parkPr = async (reason, currentHead, atLimit = false) => {
  phase('Merge')
  const parked = await agent(`You park pull request #${pr} (issue #${iid}, branch ${impl.branch}, worktree "${impl.worktree}") on ${LABELS.humanReview}. ${ENV}
Reason: ${reason}
Read the issue, the pull request body and its full comment thread, and the final diff \`git -C "${impl.worktree}" diff origin/${MAIN}...${currentHead}\` yourself. Do not merge and do not change the branch.
Steps:
0. Verify the worktree path "${impl.worktree}" is the sibling of <main checkout> ending -wt-${iid} (\`dirname "$(git -C "${impl.worktree}" rev-parse --path-format=absolute --git-common-dir)"\` equals <main checkout>); if not, return status failed and change nothing.
1. Ensure the PR body carries the \`For the human reviewer\` brief at the top (the template blockquote): Does (one sentence, artifact not effect), Why a human (the trigger area or the reason), Check first (the finding or dispute that outranks everything, or "none"), Spot-check (one minutes-level action with expected outcome, or the honest "no minutes-level check exists for this class"), Not verified (what could not run, and why). Back every claim with a pointer (command, link, finding number, file+function) or put it under Not verified; no unsupported prose. Preserve every other section of the PR body.
2. Re-verify the brief against the final diff as the last act before applying the label: re-run the declared spot-check where one is declared, and re-check a declared "no minutes-level check exists for this class" against the final diff. If you edit the brief, post a one-line PR comment saying so after editing.
3. Add the label \`${LABELS.humanReview}\` (\`${F.mrLabelAdd(pr, LABELS.humanReview)}\`). Leave \`${LABELS.reviewOpen}\` on if it is there; parking never removes it. If the PR head is newer than the latest review comment that passed and the PR does not carry \`${LABELS.reviewOpen}\`, add it before parking (\`${F.mrLabelAdd(pr, LABELS.reviewOpen)}\`): an unreviewed commit must never look like a finished cycle. If the reason is open findings, ensure a PR comment points to them (by round and id). No local absolute paths in anything posted.
4. ${atLimit ? 'The run stops at the limit of the review, so the maintainer gets ONE recommendation: smaller (which part to cut so that it can pass), another_way (which other design), or drop (close the pull request and why). Choose one, state it with its reason in a PR comment and under "Check first", and return it. Never offer a list of options and never recommend merging as it is.' : 'Return recommendation "none".'}
5. Leave the worktree and branch as they are: the person removes them after merging; no local paths in PR comments. Return status parked, a note saying what was done, and the two cleanup commands with <main checkout> written out as the real path: \`git -C "<main checkout>" worktree remove "${impl.worktree}"\`, then \`git -C "<main checkout>" branch -d ${impl.branch}\` (nothing forced).`,
    { label: `park #${iid}`, phase: 'Merge', schema: PARK_SCHEMA })
  if (parked && parked.status === 'parked' && !(atLimit && !['smaller', 'another_way', 'drop'].includes(parked.recommendation))) {
    outcome = 'needs_human_review'
    note = atLimit ? `Recommendation: ${parked.recommendation}. ${parked.note}` : parked.note
  } else {
    outcome = note = `failed: park agent ${parked ? `returned ${parked.status} (recommendation ${parked.recommendation}): ${parked.note}` : 'died'} (needed human review: ${reason})`
  }
}

// The comment of a round: its first line is what a later run counts.
const roundHeading = kind => `## Independent review: round ${round} (${kind})`
const postRule = (kind, passes) => `The comment starts with these three lines, exactly:
\`${roundHeading(kind)}\`
\`Reviewed commit: ${reviewedHead || 'none'}\`
\`Result: passed\` or \`Result: not passed\`
then the reviewers, each report verbatim under its own heading, then the answers. Write it to a file in "${impl.worktree}/.tmp/", search it for local absolute paths and replace each by its placeholder, and post it with \`${F.mrComment('<file>')}\`. If ${F.name} refuses it for its length, post the rest as further comments headed \`Review record, continued\`.
${passes}`
const PASSES = () => `The round passes: \`Result: passed\`. Post the comment first, then remove the label \`${LABELS.reviewOpen}\` if it is there (\`${F.mrLabelRemove(pr, LABELS.reviewOpen)}\`).`
const NOT_PASSED = () => `The round does not pass: \`Result: not passed\`. Make sure the label \`${LABELS.reviewOpen}\` is on (\`${F.mrLabelAdd(pr, LABELS.reviewOpen)}\`).`

// Where a run starts when the pull request has been reviewed before.
if (!alreadyPassed) {
  if (used < MAX_ROUNDS) {
    if (!await select(null)) return result(NO_SELECTION, NO_SELECTION, { pr })
    for (const key of owed) if (!due.has(key)) due.set(key, 'its report in an earlier run does not count and was not repeated')
  } else if (!shortDue()) {
    // With a report missing the review is unfinished, not failed: that is no ground for a recommendation.
    await parkPr(`The pull request already has ${used} review rounds that count, the limit is ${MAX_ROUNDS}, and it has not passed. No new round is started.${owed.size ? ` These reviews of an earlier run never counted: ${[...owed].join(', ')}. Findings that the review comments leave open still hold.` : ''}`, head, !owed.size)
    return result(outcome, note, { pr })
  } else if (owed.has('user') && !await select(null)) {
    // The short check takes the owed reviews along; only a selection says whether user has to try the app.
    return result(NO_SELECTION, NO_SELECTION, { pr })
  }
}

let passed = alreadyPassed
outer: while (true) {
  // ---- review rounds: all reviewers of a round in parallel on the same commit ----
  let stopped = false
  while (!passed && roundLeft()) {
    const short = shortDue()
    if (short) {
      // A review that never counted is still owed: the short check does not stand in for it.
      // Correctness is not repeated once it has seen the fixes and only other reports are missing.
      due = new Map([...(head === reviewedHead ? [] : [['correctness', 'short check of fixes no round has seen']]), ...[...owed].filter(key => key !== 'correctness' || head === reviewedHead).map(key => [key, 'no report of it counts yet'])])
      away = []
    }
    round++
    const earlier = renderRounds(record)
    const briefs = [...due.keys()].map(key => {
      const p = PERSPECTIVES[key]
      const checks = key === 'correctness' ? `Run the check command of AGENTS.md Part II (Commands) on ${head} yourself. ` : ''
      // Whoever had a finding that holds up the merge comes back for its own answers; the rest is left to correctness.
      const answered = key === 'correctness' ? unchecked.filter(f => !due.has(f.key)).map(f => `${f.id} (round ${f.round})`) : []
      const absent = key === 'correctness' ? [...seen].filter(([k, commit]) => !due.has(k) && commit !== head).map(([k]) => PERSPECTIVES[k].title) : []
      const before = seen.has(key)
      return { key, title: p.title, earlier: before || heard.has(key) || short || answered.length + absent.length > 0, brief: `Review by subagent, round ${round}, for the pull request #${pr} of issue #${iid} (${F.name} project of the \`origin\` remote).
Branch: ${impl.branch} — commit to review: ${head}. Worktree (READ-ONLY for you): "${impl.worktree}".
Issue and pull request: read them yourself — \`${F.issueView(iid)}\`, \`${F.mrView(pr)}\`. You have no summary, plan or opinion from the author beyond what stands there; read the description of the pull request${before ? '' : ' only after forming your findings, and check at least one of its claims that concerns your perspective yourself'}.
Before you start, verify the review target: \`git -C "${impl.worktree}" rev-parse HEAD\` and \`gh pr view ${pr} --json headRefOid -q .headRefOid\` must both equal ${head}, and the worktree must be the sibling of <main checkout> ending -wt-${iid} (compare \`dirname "$(git -C "${impl.worktree}" rev-parse --path-format=absolute --git-common-dir)"\` with <main checkout>). If any of these differs, do not review: set checks_run false and explain the mismatch in \`failure\`.
Your perspective: ${p.title}. ${p.questions}
${short && key === 'correctness'
? `Short check, not a round: check ONLY the fixes no round has seen (\`git log -p --first-parent --remerge-diff ${reviewedHead}..${head}\`) and the answers to the earlier findings, which are on the pull request. ${checks}Report what those fixes break or leave open; do not review the rest of the change again.`
: before
? `Round ${round}: check only the author's answers to the findings of your perspective and the new commits since your perspective last reviewed (\`git log -p --first-parent --remerge-diff ${seen.get(key)}..${head}\`); for each earlier finding of your perspective say whether the answer holds (status resolved) or not (status still_open, same weight and class); add new findings for new commits (status new). ${checks}`
: `Read the full diff \`git diff origin/${MAIN}...${head}\` and the code around the change. ${checks}Form your findings on the questions of your perspective.${heard.has(key) ? ' Last, read the earlier rounds below and report each finding of your perspective there again as resolved or still_open.' : ''}${!posted ? '' : key === 'correctness' ? ' Then read the review comments that earlier runs left on the pull request and check the answer to every finding, of every perspective: one that does not hold, or is missing, is a finding of yours (status new) that names its round and number.' : ' Then read the review comments that an earlier run left on the pull request and check that its answers to findings of your perspective hold.'}`}
${absent.length ? `These have reviewed before, but not the newest commits, and do not come back for them: ${absent.join(', ')}. Look at the new commits with their questions too.\n` : ''}${answered.length ? `Last, check in the earlier rounds the author's answers to these findings of reviewers who do not come back: ${answered.join(', ')}. Say in the report for each whether the answer holds; if it does not, that is a finding of yours (status new) that names the id.\n` : ''}${resolvedFrom ? `The newest commits bring ${MAIN} in, with conflicts or something it made necessary. \`git log -p --first-parent --remerge-diff ${resolvedFrom}..${head}\` shows only how that was resolved: does everything that this change and ${MAIN} each wanted still hold?\n` : ''}${key === 'user' && tryApp ? `${TRY_APP}\n` : ''}${key === 'correctness' ? `The pull request must carry the label \`${LABELS.reviewOpen}\` while it is under review: add it if it is missing (\`${F.mrLabelAdd(pr, LABELS.reviewOpen)}\`). Read the \`For the human reviewer\` brief in the description LAST, and end your report with an unnumbered \`Brief check\` section of observation lines only: what the diff touches (\`gh pr diff ${pr} --name-only\`) and which of the brief's pointers exist. A contradiction between that and the brief is a numbered finding like any other.\n` : ''}${REVIEW_RULES}
Report: the reviewed commit (full sha), what you executed${checks ? ' with the result line of the checks' : ''}, what you only read, numbered findings with weight, class, place, scenario, suggestion.` }
    })
    phase('Review')
    const revs = await parallel(briefs.map(b => () => agent(`${b.brief}
${ENV}
You are an independent reviewer. You change neither the branch nor the worktree nor anything on ${F.name}${b.key === 'correctness' ? ' but the label named above' : ''}; whatever you run, you run in a COPY outside the repo: e.g. \`git clone --no-hardlinks "${impl.worktree}" <scratch>/review-${iid}-r${round}-${b.key}\` or \`git -C "<main checkout>" worktree add --detach <scratch path> ${head}\`. Set the copy up as AGENTS.md Part II (Commands) says, so that what you run is the copy's code, and remove it afterwards.
${b.earlier && record.length ? `Earlier rounds of this run verbatim:\n${earlier}` : ''}`,
      { label: `review #${iid} r${round} ${b.key}`, phase: 'Review', schema: REVIEW_SCHEMA })))

    const reviewers = [...[...due].map(([key, why]) => `- ${PERSPECTIVES[key].title}: ${why}`), ...away].join('\n')
    const entry = { round, head, reviewers, answers: '', note: '',
      reviews: briefs.map((b, i) => ({ key: b.key, title: b.title, report: revs[i] ? revs[i].report_markdown : '(reviewer died — its report does not count)' })) }
    record.push(entry)
    // One reviewer that died is repeated; all at once have a shared reason that a repeat meets again.
    if (revs.length > 1 && revs.every(rev => !rev)) {
      outcome = `failed: all ${revs.length} reviewers of round ${round} died, probably for a shared reason such as a usage limit; ${RESUME}`
      break outer
    }

    // In place of a report that does not count, a fresh reviewer of its perspective comes in the next
    // round. What it found about this commit is answered all the same.
    due = new Map()
    away = []
    const open = []
    const invalid = new Set()
    briefs.forEach((b, i) => {
      const why = flaw(revs[i], head, b.key, tryApp)
      if (why) {
        invalid.add(b.key)
        due.set(b.key, `its report of the round before does not count: ${why}`)
        if (!revs[i] || !namesCommit(revs[i].reviewed_commit, head) || !Array.isArray(revs[i].findings)) return
      } else {
        seen.set(b.key, head)
        if (b.key === 'correctness') reviewedHead = head
      }
      const found = revs[i].findings.filter(f => f.status !== 'resolved')
      if (found.length) heard.add(b.key)
      open.push(...found.map(f => ({ id: `${b.title} ${f.n}`, key: b.key, ...f })))
    })
    const reported = key => briefs.some(b => b.key === key) && !invalid.has(key)
    if (reported('user')) tryApp = false
    unchecked = unchecked.filter(f => !reported('correctness') && !reported(f.key))
    const serious = open.filter(blocks)
    // A short check is the last look: what it finds that holds up the merge is not fixed any more.
    // Also from a report that does not count: the clean repeat of a short check must not pass it.
    const stop = short && serious.length > 0
    // A later run reads both lines of the comment: a stopped round owes no repeat and leaves no commit unseen.
    if (stop) reviewedHead = head
    if (invalid.size) entry.note = stop
      ? `Does not count: ${stillDue()}. The run stops, so nothing is repeated.`
      : `Repeated with a fresh subagent: ${stillDue()}; findings on the right commit are answered all the same.`
    owed = invalid
    shortOpen = short && !stop && invalid.size > 0

    // What the round is, as its comment says and as a later run counts it. A round after which only
    // unusable reports are repeated does not count, unless the answers commit something.
    const repeatOnly = invalid.size > 0 && serious.every(f => invalid.has(f.key))
    const kind = resolvedFrom ? 'conflict check, not counted' : short ? 'short check, not counted' : repeatOnly ? 'not counted' : 'counted'
    const passes = !serious.length && !invalid.size
    const recordOnly = !open.length || stop
    // Nobody answers a stopped round, so its deferred findings get their issue here.
    const unfiled = stop ? open.filter(f => DEFERRED.includes(f.class)) : []
    const report = `Reviewers:\n${reviewers}\n${entry.note}\n\n${entry.reviews.map(v => `### ${v.title}\n\n${v.report}`).join('\n\n')}`

    let committed = false
    const before = head
    if (recordOnly) {
      const rec = await agent(`You put review round ${round} of pull request #${pr} (issue #${iid}, worktree "${impl.worktree}") on record. You change nothing but the comment and the label${unfiled.length ? ' and the issues named below' : ''}. ${ENV}
${unfiled.length ? `First, for each of these findings create an issue (\`${F.issueCreate}\`; AGENTS.md Part I, 8), or find the open one that has it, and name it in the comment:\n${forAgent(unfiled)}\n` : ''}${postRule(kind, passes ? PASSES() : NOT_PASSED())}
In place of the answers: ${stop ? 'say that the short check found something that holds up the merge, so the run stops.' : 'say that there are no findings to answer.'}
The rest of the comment:
${report}`,
        { label: `record #${iid} r${round}`, phase: 'Review', schema: RECORD_SCHEMA })
      if (!rec || !rec.posted) { outcome = `failed: review round ${round} could not be put on record (${rec ? rec.note : 'the agent died'}); ${RESUME}`; break outer }
      if (stop) { stopped = true; entry.note = `The short check found ${serious.map(f => f.id).join(', ')}.`; break }
    } else {
      const ans = await agent(`You are the author of branch ${impl.branch} for issue #${iid}, worktree "${impl.worktree}", pull request #${pr}. ${ENV}
Before answering, verify the review target: \`git -C "${impl.worktree}" rev-parse HEAD\` and \`gh pr view ${pr} --json headRefOid -q .headRefOid\` must both equal ${head}, and the worktree must be the sibling of <main checkout> ending -wt-${iid}. If any of these differs, do not edit, commit or post: set needs_human_review true, committed and posted false, and explain the mismatch.
Review round ${round} reported on commit ${head}. Read the issue, the PR body and the full comment thread (\`${F.issueView(iid)}\`, \`${F.mrView(pr)}\`) before answering. Answer EVERY open finding by its id.
- A finding of class change: fix it (test first where it is a bug, run the check command green before pushing, commit with a Conventional Commit message, push to the same branch — no force push) and answer "fixed in <sha>"; or answer "not changed, because ..." with a real reason. ${serious.length ? 'Fix a nit only along with a commit that a blocker or minor needs; if none does, answer it.' : 'Nothing here holds up the merge: commit nothing, answer each.'} A fix that only edits the PR body is answered "corrected (body edit, no code change)". If a fix touches a claim the brief makes, update the brief in the same push.
- A finding of class pre_existing or rare does not hold up the merge: create an issue for it (\`${F.issueCreate}\`; AGENTS.md Part I, 8), or name the open one that has it, and answer "own issue #N". Do not fix it here.
A finding against the issue itself is not answered with "the issue says so". If it fits the need the issue names, fix it here; if it is a need of its own, open a new issue; if it changes what the issue asks for or settles, it is a human decision.
If a finding can only be resolved by a human decision: answer "not changed, needs-decision: <the concrete question>", comment the question on issue #${iid} (\`${F.issueComment(iid)}\`), add the label \`${LABELS.decision}\` (\`${F.issueLabel(iid, LABELS.decision)}\`), set needs_decision true and push nothing unrelated.
If a finding cannot be fixed or honestly dismissed and is not a product choice, or is a bare re-raise of an already reasoned dismissal with no new evidence: answer with the reason and set needs_human_review true.
Then put the round on record in ONE PR comment. ${postRule(kind, passes
  ? `If you committed nothing: ${PASSES()} If you committed: ${NOT_PASSED()}`
  : NOT_PASSED())}${kind === 'not counted' ? '\nIf you committed something, the round counts: write (counted) in the first line instead.' : ''}
Open findings:
${forAgent(open)}
The rest of the comment:
${report}
Return answers_markdown verbatim as posted, the full HEAD sha after your work, whether you committed and posted, needs_decision, needs_human_review, and a note.`,
        { label: `answer #${iid} r${round}`, phase: 'Review', schema: ANSWER_SCHEMA })
      if (!ans) { outcome = `failed: the author agent died during the answers; ${RESUME}`; break outer }
      entry.answers = ans.answers_markdown
      committed = ans.committed
      if (ans.needs_decision) { outcome = 'needs_decision (raised during review)'; note = ans.note || ans.answers_markdown; break outer }
      if (committed) {
        if (!SHA.test(ans.head_sha)) { outcome = 'failed: author committed but returned no usable head_sha'; break outer }
        head = ans.head_sha.toLowerCase()
      }
      if (ans.needs_human_review) {
        await parkPr(`A review finding needs a human: ${ans.note || ans.answers_markdown}`, head)
        break outer
      }
      if (!ans.posted) { outcome = `failed: review round ${round} could not be put on record (${ans.note}); ${RESUME}`; break outer }
      unchecked.push(...open.map(({ id, key }) => ({ id, key, round })))
    }

    // Nothing was to be fixed after a short check, so a commit there is one more that no round has seen.
    if (short && committed) {
      await parkPr(`The answers to the short check committed, although nothing in it held up the merge.`, head, true)
      break outer
    }

    // What the round uses up.
    if (repeatOnly && !committed) {
      if (repeats >= MAX_REPEATS) {
        await parkPr(`Reports did not count in ${repeats + 1} rounds of this run: ${stillDue()}. The review cannot pass without reports that count.`, head)
        break outer
      }
      repeats++
    } else if (resolvedFrom) resolutionRounds++
    else if (!short) used++
    if (passes && !committed) { passed = true; break }
    for (const f of serious) if (!due.has(f.key)) due.set(f.key, 'open findings')
    if (committed) {
      if (!due.has('correctness')) due.set('correctness', 'new commits')
      // A short check has one fixed reviewer: nobody has to be chosen for it.
      if (roundLeft() && !shortDue() && !await select(before, open)) { outcome = NO_SELECTION; break outer }
    }
  }
  if (!passed) {
    const last = [...record].reverse().find(r => r.reviews.length)
    await parkPr(`${resolvedFrom && !stopped ? `The change passed its review on ${resolvedFrom}, but how a conflict with ${MAIN} was resolved did not pass in ${MAX_RESOLUTION_ROUNDS} rounds.`
      : stopped ? `The short check after the last round that counts found something that holds up the merge (${last ? last.note : ''}).`
        : `Review not passed after ${MAX_ROUNDS} rounds that count.`} Still to be looked at: ${stillDue() || 'see the review comments'}.`, head, true)
    break
  }
  resolvedFrom = null

  // ---- merge or hand over, CI, merge, cleanup ----
  mergeStep++
  phase('Merge')
  const m = await agent(`You bring pull request #${pr} for issue #${iid} (branch ${impl.branch}, worktree "${impl.worktree}") to ${MAIN} or hand it to a human: the verified review state, the human-review gate, CI, merge or hand-over, and cleanup, in the steps below. ${ENV}
The review passed on commit ${head}: the review comment of its last round says so, and \`${LABELS.reviewOpen}\` is off.
Steps:
1. \`git fetch\`. Verify the worktree path "${impl.worktree}" is the sibling of <main checkout> ending -wt-${iid} (\`dirname "$(git -C "${impl.worktree}" rev-parse --path-format=absolute --git-common-dir)"\` equals <main checkout>), and that both the worktree HEAD and the PR's remote head (\`gh pr view ${pr} --json headRefOid -q .headRefOid\`) equal ${head} or contain it only through merges of origin/${MAIN} (\`git -C "${impl.worktree}" log --oneline ${head}..HEAD --not origin/${MAIN}\` lists merge commits of ${MAIN} and nothing else); otherwise return failed with the mismatch (a commit that nobody reviewed is never pushed or merged). If the branch does not contain origin/${MAIN}: merge it in (merge, not rebase). \`git log -p --first-parent --remerge-diff ${head}..HEAD\` shows how conflicts were resolved; no diff means there were none. If anything is new, run the check command.
   - No conflicts and the checks are green: push and go on. This needs no review round, and \`${LABELS.reviewOpen}\` is not added.
   - Conflicts, or checks that are red because this change and ${MAIN} do not fit together: resolve or adapt, run the checks green, push, add the label \`${LABELS.reviewOpen}\`, post a PR comment saying what you resolved and why (no local paths), and return needs_round with the new head_sha and cause 'main'. Do not go on in that case.
   <commit> below is the full sha of the branch HEAD you have now.
2. Verify the PR state on ${F.name}: the PR is open for this branch and carries neither \`${LABELS.reviewOpen}\` nor \`${LABELS.humanReview}\` (a PR carrying \`${LABELS.humanReview}\` is parked and is never merged by its author: stop and return needs_human_review without changing it, with a note that includes the two cleanup commands with <main checkout> written out as the real path: \`git -C "<main checkout>" worktree remove "${impl.worktree}"\`, then \`git -C "<main checkout>" branch -d ${impl.branch}\` (nothing forced)); the issue does not carry \`${LABELS.decision}\` (if it does, stop and return needs_human_review with the same cleanup commands in the note); every section of the repository's pull request template is filled in (brief, Problem and root cause, Change, Verification, Edge cases considered, Risk, Independent review) and \`Closes #${iid}\` is present. Repair PR metadata you can edit yourself instead of opening another review round: fill a missing template section, add \`Closes #${iid}\`, and update the Independent review section with links to the review comments. If the review state does not hold — \`${LABELS.reviewOpen}\` is still present, or the latest round comment does not pass ${head} (or a commit from which only merges of ${MAIN} without conflicts lead to it), or a finding in a round comment has no answer (it passes with \`Result: passed\`, one of the earlier form without a \`Result:\` line by reporting no findings. ${ROUND_COMMENT} ${TRUSTED}) — add \`${LABELS.reviewOpen}\` if it was missing, post a PR comment saying what is missing, and return needs_round with the current head_sha and cause 'change'; do not merge.
3. Human-review gate (fail closed): read AGENTS.md Part II (Merging and human review), then inspect the final diff \`git -C "${impl.worktree}" diff origin/${MAIN}...<commit>\` (paths, dependencies and lockfiles, and the release changes AGENTS.md Part II names). If the change matches ANY human-review trigger, or you are unsure whether one applies, it applies:
   - Update the \`For the human reviewer\` brief at the top of the PR body (template blockquote: Does, Why a human, Check first, Spot-check, Not verified), preserving every other section; every claim backed by a pointer or under Not verified; update the Independent review section with links to the review comments.
   - Re-verify the brief against the final diff as the last act before applying the label: re-run the declared spot-check where one is declared, re-check a declared "no minutes-level check exists for this class" against the final diff. If you edit the brief after the last review, post a one-line PR comment saying so.
   - Add the label \`${LABELS.humanReview}\` (\`${F.mrLabelAdd(pr, LABELS.humanReview)}\`). Do not merge. Leave the worktree and branch as they are for the person; return status needs_human_review with a note saying what was done and the two cleanup commands with <main checkout> written out as the real path: \`git -C "<main checkout>" worktree remove "${impl.worktree}"\`, then \`git -C "<main checkout>" branch -d ${impl.branch}\` (nothing forced).
4. No human trigger: wait for the ${F.ci} of <commit> to finish (\`${F.ciWait(pr)}\`; poll with sleeps, up to ~45 min). Every check must be green (pending is not passed); read the results of ALL its jobs, also jobs that may fail without failing the required ${F.ci} (browser checks, security scans and the like): a new finding, or such a job that failed or wrote no report, is answered in a PR comment (fixed, or why not). If a fix is needed: fix in the worktree (test first), run the check command green, commit, push, add the label \`${LABELS.reviewOpen}\`, post what you fixed, and return needs_round with the new head_sha and cause 'change' (no merge). If ${F.ci} is red for a reason you cannot fix, return failed or merge_refused with the reason and a note that includes the two cleanup commands with <main checkout> written out as the real path: \`git -C "<main checkout>" worktree remove "${impl.worktree}"\`, then \`git -C "<main checkout>" branch -d ${impl.branch}\` (nothing forced); do not merge.
5. What this merge would carry: inspect the merge commits already in \`origin/${MAIN}..<commit>\` (e.g. \`git -C "${impl.worktree}" log --merges --format=%s origin/${MAIN}..<commit>\`) and find any other PR whose branch was merged into this branch while its own review cycle was unfinished (query PRs including closed/merged, e.g. \`gh pr view <n> --json labels,state\` or \`gh pr list --state all\`). A PR whose row carries \`${LABELS.reviewOpen}\` is mid-cycle: do not merge — update the \`For the human reviewer\` brief at the top of this PR's body (Does, Why a human naming the carried PR and its \`${LABELS.reviewOpen}\`, Check first the PR pointer, Spot-check, Not verified) and re-verify it against the final diff as the last act before applying the label (re-run the declared spot-check, re-check a "no minutes-level check exists for this class" declaration against the final diff; if you edit the brief after the last review, post a one-line PR comment saying so), add the label \`${LABELS.humanReview}\`, leave the worktree and branch for the person, and return needs_human_review with a note saying what was done and the two cleanup commands with <main checkout> written out as the real path: \`git -C "<main checkout>" worktree remove "${impl.worktree}"\`, then \`git -C "<main checkout>" branch -d ${impl.branch}\` (nothing forced). Also ensure the branch has no conflicts with origin/${MAIN} (step 1 catches a missing main; if ${MAIN} moves on while you wait for the CI, do not merge it in again unless ${F.name} reports a conflict).
6. Merge (agent merge): if everything holds (review passed, its comment posted, findings answered, CI green, no conflicts, no \`${LABELS.reviewOpen}\`, no \`${LABELS.humanReview}\` on the PR, no \`${LABELS.decision}\` on the issue), merge exactly <commit> with a merge commit, never squash or rebase: \`${F.merge(pr)}\` (or the API). Pass no option about the source branch. If ${F.name} refuses (permission, protection): return merge_refused with the reason; leave worktree and branch; note the two cleanup commands with <main checkout> written out as the real path: \`git -C "<main checkout>" worktree remove "${impl.worktree}"\`, then \`git -C "<main checkout>" branch -d ${impl.branch}\` (nothing forced).
7. After a successful merge: leave the main checkout alone (\`git pull\` there is not your job). Remove the worktree first (\`git -C "<main checkout>" worktree remove "${impl.worktree}"\`; its ignored .tmp/ goes with it). If git refuses because of modified or untracked files, look at them and report them in the note, do not force. Once the worktree is gone, delete the local branch (\`git -C "<main checkout>" branch -d ${impl.branch}\`; git deletes it only if it is merged into its upstream \`origin/${impl.branch}\`, set by \`git push -u\`, which stays until a fetch --prune, so do not fetch in between; if git refuses, keep the branch, never -D, and report it) and delete the remote branch if it still exists (\`git -C "<main checkout>" ls-remote --heads origin ${impl.branch}\`; if it prints the branch, \`git -C "<main checkout>" push origin --delete ${impl.branch}\` and verify it prints nothing — this works whether or not the forge deleted it automatically). Confirm issue #${iid} is closed (\`gh issue view ${iid} --json state\`); close it with \`gh issue close ${iid}\` if the reference did not close it. Then wait for the ${F.ci} of ${MAIN} on the merge commit (\`${F.ciMain(MAIN)}\`), up to ~20 min: another run may have merged since your ${F.ci}, and nothing has checked both changes together yet. If a newer run of ${MAIN} canceled it, the newer one counts. Return how it ended as main_ci. Red: find the cause in the logs, name the open issue that has it or create one, and say it in the note; do not run it again, revert or fix anything. Return status merged with a note saying what happened, whether the worktree, local branch and remote branch are gone, and anything that remains.`,
    { label: `merge #${iid} a${mergeStep}`, phase: 'Merge', schema: MERGE_SCHEMA })

  if (!m) { outcome = `failed: merge agent died`; break }
  note = m.note
  if (m.status === 'needs_round') {
    if (!SHA.test(m.head_sha || '')) { outcome = `failed: the merge step returned needs_round without a usable head_sha: ${m.note}`; break }
    const reviewed = head
    head = m.head_sha.toLowerCase()
    const byMain = m.cause === 'main' && head !== reviewed
    const attempts = ++mergeAttempts[byMain ? 'main' : 'change']
    record.push({ round: '(after merge attempt)', head, reviewers: '', reviews: [], answers: '', note: `Merge step: ${m.note}` })
    if (attempts >= CONFIG.maxMergeAttempts[byMain ? 'main' : 'change']) {
      await parkPr(`${byMain ? `${MAIN} conflicted with the branch in ${attempts} merge attempts` : `The merge step sent the branch back in ${attempts} attempts`}. Last merge step: ${m.note}`, head)
      break
    }
    passed = false
    due = new Map([['correctness', head === reviewed ? 'the merge step found the review state incomplete' : 'new commits of the merge step']])
    if (byMain) { resolvedFrom = reviewed; resolutionRounds = 0 }
    reviewedHead = reviewed
    if (!roundLeft()) {
      await parkPr(`The merge step needs another review, and the ${MAX_ROUNDS} rounds that count are used up. Last merge step: ${m.note}`, head, true)
      break
    }
    if (!shortDue() && head !== reviewed && !await select(reviewed)) { outcome = NO_SELECTION; break }
    note = null
    continue outer
  }
  if (m.status === 'needs_human_review') outcome = 'needs_human_review'
  else if (m.status === 'merged') outcome = m.main_ci === 'green' ? 'merged' : `merged, but ${m.main_ci === 'red' ? `${MAIN} is red afterwards` : `the CI of ${MAIN} afterwards is not known`}: ${m.note}`
  else if (m.status === 'merge_refused') outcome = `merge_refused: ${m.note}`
  else outcome = `failed: ${m.status}: ${m.note}`
  break
}

return result(outcome, note || outcome, {
  rounds: round,
  pr,
  findings: record.map(r => ({
    round: r.round,
    head: r.head,
    reports: r.reviews.map(v => `${v.title}: ${(v.report || '').slice(0, 600)}`),
    answer: r.answers ? r.answers.slice(0, 600) : '',
    note: r.note,
  })),
})
