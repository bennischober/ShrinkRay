// Runs a .claude/workflows/*.js script with fake agents; called by test_issue_workflow.py
// and test_decision_workflow.py.
// argv: the script, then JSON {agents, args}. `agents` maps the label of an agent call to
// the fields that replace those of its default answer, or to null for an agent that died.
// `args` defaults to {issue: 12}. Prints JSON: the result (or error) of the run, and every
// agent call with its prompt and options.
import { readFileSync } from 'node:fs'

const [path, scenario] = process.argv.slice(2)
const { agents = {}, args = { issue: 12 } } = JSON.parse(scenario)

const SHA = 'a'.repeat(40)

const BRIEF = `## Decision brief

### Question
Which option?

### Options
- Option A
- Option B

### Evidence for and against each option
Every claim is labelled \`measured\`, \`read\` or \`assumed\`.
- (measured) Option A saves time.
- (read) Option B is simpler.
- (assumed) Both fit the constraint.

### Trade-offs
Option A costs more; Option B does less.

### Dissent
A dissenting perspective would pick Option B.

### Open questions and not measured
None.

### Recommendation
Option A (confidence: medium; what would change it: new evidence).

### What the maintainer must decide
Choose Option A or Option B.`

const answers = {
  implement: {
    status: 'ready', note: 'done', title: 'A title', branch: 'docs/12-x', worktree: '/r-wt-12',
    head_sha: SHA, pr: '12', rounds_posted: 0, rounds_counted: 0, reviewed_head: '', passed_head: '', owed: [],
  },
  start: { read: true, depends_on: [] },
  select: {
    docs_or_tests_only: false, security_touched: false, app_touched: false, why: 'WHY',
    picks: [{ key: 'recovery', reason: 'r' }, { key: 'data', reason: 'r' }],
    again: Object.fromEntries(['security', 'user', 'data', 'recovery'].map(key => [key, { unreviewed: false, reason: 'r' }])),
  },
  record: { posted: true, note: '' },
  review: prompt => {
    const matched = prompt.match(/commit to review: ([0-9a-f]{7,40})/)
    return {
      reviewed_commit: matched ? matched[1] : SHA, checks_run: true, check_result_line: 'GATE PASSED',
      app_tried: true, findings: [], report_markdown: 'No findings.', failure: '', note: '',
    }
  },
  answer: { answers_markdown: 'ANSWERS', head_sha: SHA, committed: false, posted: true, needs_decision: false, needs_human_review: false, note: '' },
  merge: { status: 'merged', note: 'merged', pr: '12', main_ci: 'green' },
  park: { status: 'parked', recommendation: 'smaller', note: 'parked' },
  frame: {
    status: 'ready', title: 'A decision', question: 'Which option?', options: ['Option A', 'Option B'],
    constraints: ['A constraint'], evidence_needed: ['A measurement'], git_status: ' M someone/elses-file', frame_markdown: 'FRAME', note: '',
  },
  measure: { report_markdown: 'MEASURE', measurements: [], not_measured: [], required_work: [], note: '' },
  research: { report_markdown: 'RESEARCH', sources: [], not_researched: [], note: '' },
  debate: prompt => {
    const matched = prompt.match(/^Perspective:\s*([a-z-]+)/m)
    return {
      perspective: matched ? matched[1] : 'perspective', argument_markdown: 'DEBATE',
      preferred_option: 'Option A', dissent: 'DISSENT', note: '',
    }
  },
  synthesize: {
    status: 'posted', title: 'A decision',
    comment_url: 'https://github.com/example/example/issues/12#issuecomment-1',
    brief_markdown: BRIEF, recommendation: 'Option A', confidence: 'medium',
    what_would_change_it: 'new evidence', label_present: true, changed_tracked_files: false,
    committed: false, pushed: false, merged: false, note: '',
  },
}

const calls = []
const agent = async (prompt, opts) => {
  calls.push({ prompt, opts })
  const kind = opts.label.split(' ')[0]
  const base = typeof answers[kind] === 'function' ? answers[kind](prompt) : answers[kind]
  const given = agents[opts.label]
  if (given === null) return null
  return { ...base, ...(given || {}) }
}
const parallel = thunks => Promise.all(thunks.map(t => t()))

const source = readFileSync(path, 'utf8')
const body = source.replace(/^export const meta/m, 'const meta')
const AsyncFunction = (async () => {}).constructor
let result
let error = null
try {
  result = await new AsyncFunction('args', 'agent', 'parallel', 'phase', 'log', body)(
    args, agent, parallel, () => {}, () => {})
} catch (caught) {
  error = caught && caught.message ? caught.message : String(caught)
}
console.log(JSON.stringify({ result, calls, error }))
