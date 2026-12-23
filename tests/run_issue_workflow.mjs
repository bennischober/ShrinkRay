// Runs .claude/workflows/issue.js with fake agents; called by test_issue_workflow.py.
// argv: the script, then JSON {agents}. `agents` maps the label of an agent call to the fields
// that replace those of its default answer, or to null for an agent that died. Prints JSON:
// the result of the run, and every agent call with its prompt and options.
import { readFileSync } from 'node:fs'

const [path, scenario] = process.argv.slice(2)
const { agents = {} } = JSON.parse(scenario)

const SHA = 'a'.repeat(40)

const answers = {
  implement: {
    status: 'ready', note: 'done', title: 'A title', branch: 'docs/12-x', worktree: '/r-wt-12',
    head_sha: SHA, pr: '12',
  },
  review: prompt => {
    const matched = prompt.match(/commit to review: ([0-9a-f]{7,40})/)
    return {
      reviewed_commit: matched ? matched[1] : SHA, checks_run: true, check_result_line: 'GATE PASSED',
      findings: [], report_markdown: 'Independent review\n\nNo findings.\n\nBrief check\n- n/a', note: '',
    }
  },
  answer: { answers_markdown: 'ANSWERS', head_sha: SHA, committed: false, needs_decision: false, needs_human_review: false, note: '' },
  merge: { status: 'merged', note: 'merged', pr: '12' },
  park: { status: 'parked', note: 'parked' },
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
const result = await new AsyncFunction('args', 'agent', 'parallel', 'phase', 'log', body)(
  { issue: 12 }, agent, parallel, () => {}, () => {})
console.log(JSON.stringify({ result, calls }))
