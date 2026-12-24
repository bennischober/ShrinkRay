export const meta = {
  name: 'make-decision',
  description: 'Investigate one open decision issue: frame it, measure what is measurable, research what is researchable, debate it from independent perspectives, and post one evidence-backed decision brief for the maintainer. This script changes no tracked files and merges nothing',
  whenToUse: 'args: {issue: 12} - one open needs-decision issue per run, started by scriptPath before the decision is asked of the maintainer. Forge, labels and perspectives are set at the top of the script.',
  phases: [
    { title: 'Frame', detail: 'read the issue, comments, linked issues/PRs, invariants and docs; restate the question, options, constraints and evidence' },
    { title: 'Investigate', detail: 'measure what can be measured in scratch copies and research what is researchable; record not measured and required work' },
    { title: 'Debate', detail: 'independent perspectives argue the same evidence and constraints; record dissent' },
    { title: 'Synthesize', detail: 'post one decision brief comment on the issue; leave needs-decision; change nothing else' },
  ],
}

// This script defines the decision process. AGENTS.md (Part I and Part II) is how to work and
// holds every project fact; the prompts below name none of this repo's own paths, commands or
// tools. The workflow changes no tracked files and merges nothing: its only output is one
// evidence-backed decision brief comment on the issue, and the decision stays with the maintainer
// under the needs-decision label.
const CONFIG = {
  forge: 'github', // 'github' (CLI: gh)
}

const LABELS = {
  decision: 'needs-decision', // never removed by this workflow
}

// The decision is judgement as well as evidence: independent agents with different characters
// receive the same evidence and constraints and are not told any preferred answer. At least
// three distinct perspectives are required.
const PERSPECTIVES = [
  { id: 'skeptic', character: 'questions every claim, hunts for unstated assumptions, failure modes and what the evidence cannot show' },
  { id: 'pragmatist', character: 'tests whether the choice is worth its cost and complexity, flags over-engineering and deferred maintenance, and prefers the smallest thing that ships' },
  { id: 'architect', character: 'weighs the long-term shape, coupling, maintainability, extensibility and how the choice sits with the project invariants' },
  { id: 'operator', character: 'speaks for the person who runs and depends on the product day to day: usability, operating burden, failure recovery and support' },
]

// The commands are hints for the agents. An agent whose CLI refuses one reads its --help; it
// does not guess and does not work around the forge. There is deliberately no remove-label
// command and no merge, branch or pull-request command in this workflow.
const FORGES = {
  github: {
    name: 'GitHub', cli: 'gh', auth: 'gh auth status',
    issueView: i => `gh issue view ${i} --comments`,
    issueState: i => `gh issue view ${i} --json state,title,labels,body,comments`,
    issueComment: i => `gh issue comment ${i} --body-file "<file>"`,
    issueLabel: (i, l) => `gh issue edit ${i} --add-label ${l}`,
  },
}

const F = FORGES[CONFIG.forge]
if (!F) throw new Error(`CONFIG.forge is '${CONFIG.forge}': it must be one of ${Object.keys(FORGES).join(', ')}`)
if (PERSPECTIVES.length < 3 || new Set(PERSPECTIVES.map(p => p.id)).size !== PERSPECTIVES.length) {
  throw new Error('PERSPECTIVES must name at least three distinct perspectives')
}

// One issue per run: several issues are several runs. Whoever starts them decides which may run
// at the same time, so the script needs no order, no batch and no rule for what comes last.
if (args && args.issues !== undefined) throw new Error('This workflow works one issue per run: args = {issue: 12}. For several issues, start one run per issue.')
// A bare argument works too; {issue: 12} is the form for a call by path.
const given = typeof args === 'number' || typeof args === 'string' ? args : args ? args.issue : undefined
const typed = typeof given === 'string' ? given.trim().replace(/^#/, '') : given
const iid = typeof typed === 'string' && /^\d+$/.test(typed) ? Number(typed) : typed
if (!Number.isInteger(iid) || iid <= 0) throw new Error('Pass the one issue to investigate: args = {issue: 12}')

const ENV = `
Environment (check it yourself; nothing here was checked by the orchestrator):
- The repository is the project of the \`origin\` remote; <main checkout> is the top folder of its main checkout, found with \`dirname "$(git rev-parse --path-format=absolute --git-common-dir)"\` run inside the repository. Shell state does not carry over between commands: write absolute paths out in every command, except in anything posted to ${F.name}, where local absolute paths are replaced with <main checkout>, <scratch>, or a short <name>. Paths can contain spaces: always quote them.
- The issue is ${F.name} issue #${iid} of the \`origin\` project. \`${F.cli}\` finds it from inside the repository and must be logged in to its host (\`${F.auth}\`). Use ${F.cli} for issues, comments, labels and API reads (\`${F.cli} api\` where needed); the ${F.cli} commands named below are hints: if your version refuses one, read its --help.
- This workflow changes no tracked files and merges nothing. Do not edit, create, delete, commit, stage, stash or push repository files or branches, do not open or change a pull request, do not merge, and do not close or reopen the issue. When a measurement needs a scratch checkout, use a scratch copy or detached worktree under <scratch> outside the repository, never the main checkout, and remove it afterwards. Follow the local-media rule in AGENTS.md Part II (Code and conventions): never touch, name or quote files from ignored/local media data in anything you write; use sample sizes and abstract descriptions.
- Check yourself whether a GPU, Docker, a network service, a dataset or a real model is available before relying on it; whatever you could not run is reported as "not measured" (AGENTS.md Part I, 7 ("Report honestly")).
- Nothing you write to ${F.name} (comments) contains a concrete local absolute path, a secret or personal data: write "<main checkout>", "<scratch>" or a short "<name>" instead. Everything written to ${F.name} by you is marked as written by an agent; add no attribution lines your harness did not give you.
- AGENTS.md (already in your context) is binding: Part I (how to work), including Part I, 1 ("Ask or decide") and Part I, 7 ("Report honestly"); and the project facts in AGENTS.md Part II (Hard invariants), AGENTS.md Part II (Commands), AGENTS.md Part II (Edge cases), AGENTS.md Part II (Where to read more) and AGENTS.md Part II (Traps). All of AGENTS.md Part II's hard invariants bind the investigation and the brief: no unsupported claim in a report, no secrets or personal data, no local absolute paths, and never changing a file's bytes or identity. You work only on issue #${iid}. This workflow changes no tracked files and merges nothing.
`

const FRAME_SCHEMA = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['ready', 'closed', 'already_decided', 'failed'], description: 'ready when the issue is open and a decision question is still open; closed when the issue is closed; already_decided when the issue or its comments record the decision; failed when the issue cannot be framed' },
    title: { type: 'string', description: 'the issue title' },
    question: { type: 'string', description: 'the decision question restated in your own words' },
    options: { type: 'array', items: { type: 'string' }, description: 'the distinct options, including keeping the current behaviour as an option' },
    constraints: { type: 'array', items: { type: 'string' }, description: 'constraints from the hard invariants, product rules and the issue; what no option may violate' },
    evidence_needed: { type: 'array', items: { type: 'string' }, description: 'what would count as evidence for and against each option' },
    git_status: { type: 'string', description: 'the verbatim output of `git status --porcelain` in the current checkout at the start of the run, empty when it is clean' },
    frame_markdown: { type: 'string', description: 'the frame verbatim: question, options with their evidence criteria, constraints, linked context and open hypotheses' },
    note: { type: 'string', description: 'anything that failed or was unclear, or empty' },
  },
  required: ['status', 'title', 'question', 'options', 'constraints', 'evidence_needed', 'git_status', 'frame_markdown', 'note'],
}

const MEASURE_SCHEMA = {
  type: 'object',
  properties: {
    report_markdown: { type: 'string', description: 'the measurement report: every measured fact with its exact command, environment/version, numbers and sample size; what could not be run and why' },
    measurements: { type: 'array', items: { type: 'object', properties: {
      claim: { type: 'string' }, command: { type: 'string' }, environment: { type: 'string' },
      result: { type: 'string' }, sample_size: { type: 'string' },
    }, required: ['claim', 'command', 'environment', 'result', 'sample_size'] } },
    not_measured: { type: 'array', items: { type: 'string' }, description: 'what could not be run, why (no hardware, binary, network, dataset or model), and what it would have shown' },
    required_work: { type: 'array', items: { type: 'string' }, description: 'measurements that need product code changes; recorded as required work, never faked' },
    note: { type: 'string' },
  },
  required: ['report_markdown', 'measurements', 'not_measured', 'required_work', 'note'],
}

const RESEARCH_SCHEMA = {
  type: 'object',
  properties: {
    report_markdown: { type: 'string', description: 'the research report: each read fact with its source (repository path and function, doc, upstream version/changelog/URL) and each inferred claim marked as inferred' },
    sources: { type: 'array', items: { type: 'object', properties: {
      claim: { type: 'string' }, source: { type: 'string' }, kind: { type: 'string', enum: ['read', 'inferred'] },
    }, required: ['claim', 'source', 'kind'] } },
    not_researched: { type: 'array', items: { type: 'string' }, description: 'what could not be checked and why' },
    note: { type: 'string' },
  },
  required: ['report_markdown', 'sources', 'not_researched', 'note'],
}

const DEBATE_SCHEMA = {
  type: 'object',
  properties: {
    perspective: { type: 'string', description: 'the perspective id you were given' },
    argument_markdown: { type: 'string', description: 'your independent argument: trade-offs and risks of every option, where you dissent, assumptions and what evidence would change your position' },
    preferred_option: { type: 'string', description: 'the option this perspective would choose, or "undecided" if the evidence supports none' },
    dissent: { type: 'string', description: 'where you disagree with another plausible reading, and what the evidence cannot settle' },
    note: { type: 'string' },
  },
  required: ['perspective', 'argument_markdown', 'preferred_option', 'dissent', 'note'],
}

const SYNTHESIS_SCHEMA = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['posted', 'closed', 'already_decided', 'failed'] },
    title: { type: 'string', description: 'the issue title' },
    comment_url: { type: 'string', description: 'the URL of the posted decision brief comment' },
    brief_markdown: { type: 'string', description: 'the decision brief comment verbatim as posted' },
    recommendation: { type: 'string', description: 'the recommended option (or "undecided")' },
    confidence: { type: 'string', description: 'the confidence in the recommendation and its reason' },
    what_would_change_it: { type: 'string', description: 'the evidence or event that would change the recommendation' },
    label_present: { type: 'boolean', description: 'true only when the needs-decision label is on the issue after posting' },
    changed_tracked_files: { type: 'boolean', description: 'true if this run changed any tracked file; changes that were there at the start of the run do not count' },
    committed: { type: 'boolean', description: 'true if any commit was made' },
    pushed: { type: 'boolean', description: 'true if anything was pushed' },
    merged: { type: 'boolean', description: 'true if anything was merged' },
    note: { type: 'string', description: 'what failed or anything incomplete, or empty' },
  },
  required: ['status', 'title', 'comment_url', 'brief_markdown', 'recommendation', 'confidence', 'what_would_change_it', 'label_present', 'changed_tracked_files', 'committed', 'pushed', 'merged', 'note'],
}

const BRIEF_SECTIONS = [
  '## Decision brief',
  '### Question',
  '### Options',
  '### Evidence for and against each option',
  '### Trade-offs',
  '### Dissent',
  '### Open questions and not measured',
  '### Recommendation',
  '### What the maintainer must decide',
]
const EVIDENCE_SECTION = '### Evidence for and against each option'
const EVIDENCE_LABELS = ['measured', 'read', 'assumed']

const bullets = values => (Array.isArray(values) && values.length
  ? values.filter(v => typeof v === 'string' && v.trim()).map(v => `- ${v}`).join('\n') || '- none stated'
  : '- none stated')

let title = `#${iid}`
log(`Starting #${iid}`)

const result = (outcome, note, more = {}) => {
  log(`#${iid}: ${outcome}`)
  return { iid, title, outcome, note, ...more }
}

phase('Frame')
const frame = await agent(`You frame ${F.name} issue #${iid} for a decision. Read it, gather what is needed to state the decision clearly, and change nothing. ${ENV}
Steps:
0. Before anything else, run \`git status --porcelain\` in the current checkout and return its output verbatim as git_status: changes that are there already belong to someone else, and the end of the run is compared with it.
1. Read the issue and all comments (\`${F.issueState(iid)}\`, \`${F.issueView(iid)}\`), the linked issues and pull requests named there, and the project's AGENTS.md Part I, 1 ("Ask or decide"), AGENTS.md Part II (Hard invariants) and AGENTS.md Part II (Where to read more) with the relevant docs and code. Read library code where the choice depends on its behaviour.
2. If the issue is closed, return status closed without posting anything. If the issue or its comments already record the maintainer's decision, return status already_decided and say where it was decided. Otherwise return status ready.
3. Your task is to restate the decision question in your own words. List the options, including keeping the current behaviour as an option, and for each option say what would count as evidence for and against it. List the constraints from the hard invariants, product rules and the issue; call out any option that conflicts with a hard invariant. Separate facts, hypotheses and open questions; do not pick a preferred option. The frame goes to independent debaters who must not know what the author or a commenter prefers: leave out who prefers or recommends which option. An argument for or against an option belongs to that option, without its author; a maintainer's ruling that is binding for every option is a constraint.
4. Return the frame only: post no comment, change no label, change no tracked file and merge nothing.`,
  { label: `frame #${iid}`, phase: 'Frame', schema: FRAME_SCHEMA })

if (!frame) return result('failed', 'frame agent died before framing the decision')
if (frame.title) title = String(frame.title)
if (frame.status === 'closed' || frame.status === 'already_decided' || frame.status === 'failed') {
  return result(frame.status, frame.note || `frame status: ${frame.status}`)
}
if (frame.status !== 'ready') return result('failed', `frame agent returned an unknown status: ${String(frame.status)}`)
if (typeof frame.question !== 'string' || !frame.question.trim()) {
  return result('failed', 'frame returned no decision question')
}
if (!Array.isArray(frame.options) || !frame.options.some(o => typeof o === 'string' && o.trim())) {
  return result('failed', 'frame returned no options for the decision')
}

const frameBlock = `Decision question:
${frame.question}

Options:
${bullets(frame.options)}

Constraints:
${bullets(frame.constraints)}

What would count as evidence:
${bullets(frame.evidence_needed)}

Decision frame:
${frame.frame_markdown || ''}`

phase('Investigate')
const [measure, research] = await parallel([
  () => agent(`You measure what is measurable for the decision on ${F.name} issue #${iid}. Produce evidence only and leave tracked files untouched. ${ENV}
${frameBlock}

Rules:
- Follow AGENTS.md Part II (Commands), AGENTS.md Part II (Edge cases), AGENTS.md Part II (Traps) and AGENTS.md Part II (Hard invariants). Run the measurements the repository can run now: the existing scripts, harnesses, commands and checks named there or called for by the frame. Use a scratch copy or detached worktree under <scratch> outside the repository, set it up as AGENTS.md Part II (Commands) says, and remove it afterwards. Measurements that need product code changes are recorded as required work, not faked or approximated; never edit tracked code to make a measurement possible.
- Report the exact command, environment (versions), numbers and sample size for every measured fact; state assumptions clearly. What could not be run (no hardware, binary, network, dataset or real model) goes in the schema field \`not_measured\` with the reason and what it would have shown. Report required work separately; never fake, invent or round a number into a fact.
- Give evidence only: no preferred answer or recommendation, because the judgement is debated later. Post nothing, change no label, change no tracked file, commit nothing, push nothing and merge nothing.`,
    { label: `measure #${iid}`, phase: 'Investigate', schema: MEASURE_SCHEMA }),
  () => agent(`You research what is researchable for the decision on ${F.name} issue #${iid}. Produce evidence only and leave tracked files untouched. ${ENV}
${frameBlock}

Rules:
- Follow AGENTS.md Part II (Where to read more) and AGENTS.md Part I, 1 ("Ask or decide"): read the repository's docs and code, the library code where you rely on its behaviour, and upstream release notes, changelogs or documentation where available. Cite the source, version or commit for every fact and clearly distinguish read facts from inferred claims. If a source cannot be reached (no network or no local copy), report it as not researched rather than guessing.
- Give evidence only: no preferred answer or recommendation, because the judgement is debated later. Post nothing, change no label, change no tracked file, commit nothing, push nothing and merge nothing.`,
    { label: `research #${iid}`, phase: 'Investigate', schema: RESEARCH_SCHEMA }),
])

if (!measure || !research) {
  const missing = []
  if (!measure) missing.push('measurement')
  if (!research) missing.push('research')
  return result('failed', `${missing.join(' and ')} agent died before the decision brief could be written`)
}
if (typeof measure.report_markdown !== 'string' || !measure.report_markdown.trim()) {
  return result('failed', 'measurement agent returned no report')
}
if (typeof research.report_markdown !== 'string' || !research.report_markdown.trim()) {
  return result('failed', 'research agent returned no report')
}

const evidenceBlock = `${frameBlock}

Measurements:
${measure.report_markdown}
Not measured:
${bullets(measure.not_measured)}
Required work:
${bullets(measure.required_work)}

Research:
${research.report_markdown}
Not researched:
${bullets(research.not_researched)}`

phase('Debate')
const debates = await parallel(PERSPECTIVES.map(p => () => agent(`You are one independent perspective in a decision debate on ${F.name} issue #${iid}. ${ENV}
Perspective: ${p.id}
Character: ${p.character}
You receive the same evidence and constraints as every other independent perspective, and you are given no preferred answer: do not assume an author, maintainer or anyone else prefers an option, and you do not see the other perspectives' arguments. Do not read the issue, its comments or linked discussions: they can name a preference, and the frame below holds what you need from them.
The evidence and constraints common to all perspectives:
${evidenceBlock}

Argue the decision from your perspective. Consider every option against the evidence and constraints; weigh trade-offs and risks; separate measured, read and assumed claims; state where you dissent (from the other plausible reading or from what the evidence cannot settle) and what evidence would change your position. Give your position and a confidence if the evidence supports one, or "undecided" if it does not. You may read repository files to check a detail, but change nothing: no tracked file edits, no commits, no push, no pull request, no merge, no GitHub writes.`,
  { label: `debate #${iid} ${p.id}`, phase: 'Debate', schema: DEBATE_SCHEMA })))

if (!Array.isArray(debates) || debates.length !== PERSPECTIVES.length) {
  return result('failed', 'debate phase returned the wrong number of perspectives')
}
for (let i = 0; i < PERSPECTIVES.length; i++) {
  const id = PERSPECTIVES[i].id
  if (!debates[i]) return result('failed', `debate agent for perspective ${id} died`)
  if (typeof debates[i].argument_markdown !== 'string' || !debates[i].argument_markdown.trim()) {
    return result('failed', `debate agent for perspective ${id} returned no argument`)
  }
}

// What an agent reports as failed or unclear must reach the brief and whoever started the run.
const notes = [
  ['frame', frame], ['measurement', measure], ['research', research],
  ...PERSPECTIVES.map((p, i) => [`debate ${p.id}`, debates[i]]),
].filter(([, answer]) => typeof answer.note === 'string' && answer.note.trim())
  .map(([step, answer]) => `${step}: ${answer.note.trim()}`)

const debateBlock = PERSPECTIVES.map((p, i) => {
  const d = debates[i]
  return `Perspective ${p.id} (preferred option: ${d.preferred_option || 'undecided'}; dissent: ${d.dissent || 'none stated'}):
${d.argument_markdown}`
}).join('\n\n')

phase('Synthesize')
const synth = await agent(`You synthesize and post the decision brief for ${F.name} issue #${iid}, leaving the decision to the maintainer. ${ENV}
${evidenceBlock}

Debate from independent perspectives:
${debateBlock}

Problems and gaps the earlier steps reported (what matters for the decision belongs in the section on open questions):
${bullets(notes)}

Rules:
- Change nothing except posting ONE comment on issue #${iid} and, only if it is missing, adding the label \`${LABELS.decision}\`: never remove the \`${LABELS.decision}\` label, never close or reopen the issue, never implement the change, never edit tracked files, never create a branch, commit, push, open or change a pull request, never merge. Leave the decision open and ask the maintainer to decide.
- Before posting, read the issue state (\`${F.issueState(iid)}\`); if it is closed return status closed without posting; if its comments already record the decision return status already_decided without posting.
- Still before posting, check that the \`${LABELS.decision}\` label is on the issue; if it is missing, add it with \`${F.issueLabel(iid, LABELS.decision)}\`. If the account lacks permission, say in the comment and the note that the label is missing and a maintainer has to add it. Never remove the label.
- Write the comment as one PR-style Markdown comment to a scratch file outside the repository (for example under <scratch>), search it for local absolute paths and replace each with <main checkout>, <scratch> or a short <name>, and post it with \`${F.issueComment(iid)}\` (write "<file>" as that scratch file path). The posted comment contains no local absolute paths, no secrets and no personal data. Verify the posted comment is on the issue and note its URL.
- The comment must contain exactly these sections, in this order (inside a section, use only \`####\` or deeper headings):
## Decision brief
### Question
### Options
### Evidence for and against each option
### Trade-offs
### Dissent
### Open questions and not measured
### Recommendation
### What the maintainer must decide
- In the evidence section give evidence for AND against every option, and label every claim \`measured\`, \`read\` or \`assumed\` (state the three labels in a short legend; if a category is empty, say so). Measured claims carry the exact command, environment, numbers and sample size; read claims carry the source and version; assumed claims are clearly assumptions, never facts; list what is not measured and the required work. Record dissent, not only consensus. The recommendation names an option or "undecided", states its confidence and what would change it. The last section asks the maintainer to decide and says the \`${LABELS.decision}\` label stays (or that it is missing, if it could not be added).
- Every claim is backed by a pointer (command, source, file+function or link) or is labelled assumed/not measured: no unsupported claim, no secrets, no personal data, no local absolute paths. Never quote local media file names or paths.
- After posting, only verify whether the \`${LABELS.decision}\` label is on the issue and return that as label_present.
- Finally verify that this run changed no tracked file: compare \`git status --porcelain\` in the current checkout with its output at the start of the run, given below. Entries that were there at the start belong to someone else: leave them alone and do not report them as changed_tracked_files. Report any other tracked change honestly, and name it in the note. Never post either output.
At the start of the run:
${frame.git_status || '(clean)'}
End of the output from the start.
Return status posted (or closed, already_decided, failed), title, comment_url, the brief_markdown verbatim, recommendation, confidence, what_would_change_it, label_present, changed_tracked_files, committed, pushed, merged and a note.`,
  { label: `synthesize #${iid}`, phase: 'Synthesize', schema: SYNTHESIS_SCHEMA })

if (!synth) return result('failed', `synthesis agent died; check issue #${iid} for a posted decision brief before starting another run`)
const brief = typeof synth.brief_markdown === 'string' ? synth.brief_markdown : ''
// Whatever was posted is passed on with every failure, so that nobody starts a second run
// without knowing that a brief is already on the issue.
const commentUrl = typeof synth.comment_url === 'string' ? synth.comment_url.trim() : ''
const posted = {
  ...(commentUrl ? { comment_url: commentUrl } : {}),
  ...(brief.trim() ? { brief_markdown: brief } : {}),
}
const forbidden = ['changed_tracked_files', 'committed', 'pushed', 'merged'].filter(key => synth[key] === true)
if (forbidden.length) {
  return result('failed', `synthesis agent reported forbidden side effects: ${forbidden.join(', ')}`, posted)
}
if (synth.status === 'closed' || synth.status === 'already_decided') {
  return result(synth.status, synth.note || `issue became ${synth.status} before the brief was posted`)
}
if (synth.status !== 'posted') {
  const what = commentUrl ? 'failed after posting a comment' : 'returned no URL of a posted decision brief'
  return result('failed', `synthesis agent ${what}: ${synth.note || synth.status || 'no note'}`, posted)
}
if (!commentUrl) {
  return result('failed', 'synthesis agent returned no comment URL for the posted decision brief', posted)
}
if (!brief.trim()) return result('failed', 'synthesis agent returned no decision brief markdown', posted)
// The brief is already on the issue here, so the check asks only for what a reader needs: every
// required heading, in order. Anything else in the brief (more headings, code blocks) is no reason
// to fail the run.
const briefLines = brief.split(/\r?\n/).map(line => line.trimEnd())
const sectionAt = {}
let from = 0
for (const heading of BRIEF_SECTIONS) {
  const at = briefLines.indexOf(heading, from)
  if (at < 0) {
    return result('failed', `decision brief has no section "${heading.replace(/^#+\s+/, '')}" in its place; the required order is: ${BRIEF_SECTIONS.join(', ')}`, posted)
  }
  sectionAt[heading] = at
  from = at + 1
}
const afterEvidence = BRIEF_SECTIONS[BRIEF_SECTIONS.indexOf(EVIDENCE_SECTION) + 1]
const evidence = briefLines.slice(sectionAt[EVIDENCE_SECTION] + 1, sectionAt[afterEvidence]).join('\n')
const hasLabel = label => new RegExp(
  `(\`${label}\`|\\(\\s*${label}\\s*\\)|\\*\\*${label}:?\\*\\*|^\\s*(?:[-*]\\s+)?${label}\\s*[:—-])`, 'im'
).test(evidence)
const missingLabels = EVIDENCE_LABELS.filter(label => !hasLabel(label))
if (missingLabels.length) {
  return result('failed', `decision brief is missing evidence classification label(s): ${missingLabels.join(', ')}`, posted)
}
if (typeof synth.recommendation !== 'string' || !synth.recommendation.trim()) {
  return result('failed', 'decision brief returned no recommendation', posted)
}
if (typeof synth.confidence !== 'string' || !synth.confidence.trim()) {
  return result('failed', 'decision brief returned no confidence statement', posted)
}
if (typeof synth.what_would_change_it !== 'string' || !synth.what_would_change_it.trim()) {
  return result('failed', 'decision brief returned no what would change it statement', posted)
}
if (synth.label_present !== true) {
  return result('failed', `the decision brief was posted but the ${LABELS.decision} label is not on the issue: ${synth.note || 'label missing'}`, posted)
}

if (synth.title) title = String(synth.title)
return result('brief_posted', synth.note || `decision brief posted on issue #${iid}`, {
  title,
  comment_url: synth.comment_url,
  brief_markdown: brief,
  recommendation: synth.recommendation,
  confidence: synth.confidence,
  what_would_change_it: synth.what_would_change_it,
  label_present: true,
  notes,
  not_measured: Array.isArray(measure.not_measured) ? measure.not_measured : [],
  required_work: Array.isArray(measure.required_work) ? measure.required_work : [],
  debates: PERSPECTIVES.map((p, i) => ({
    perspective: p.id,
    preferred_option: debates[i].preferred_option,
    dissent: debates[i].dissent,
    argument_markdown: debates[i].argument_markdown,
  })),
})
