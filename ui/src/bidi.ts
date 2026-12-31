/** Where a name or a path is written from right to left. It is read from left
 * to right with each such run isolated (issue #817). */

const LETTER = String.raw`[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFC]`
/** from one right-to-left letter to the last one that no other letter and no
 * folder separates from it: digits and brackets between them are inside */
const CORE = new RegExp(String.raw`${LETTER}(?:[^\p{L}\\/]*${LETTER})*`, 'gu')
const PAIRS: Record<string, string> = { '(': ')', '[': ']', '{': '}' }
const OPENERS: Record<string, string> = { ')': '(', ']': '[', '}': '{' }
/** up to the next closing bracket, with no letter and no folder on the way */
const TO_CLOSER = /^[^\p{L}\\/()[\]{}]*[)\]}]/u
const FROM_OPENER = /[([{][^\p{L}\\/()[\]{}]*$/u
/** a number the title begins with, as in "12 Monkeys" */
const LEADING = /(?<=^|[\\/])[^\p{L}\\/]*$/u
/** a short number that ends the title, as of a sequel. A year or a resolution
 * is longer, and stays behind the run; so does a number that belongs to what
 * follows it, as in "5.1", a date or "12 Angry Men" */
const SEQUEL = new RegExp(
  [
    String.raw`^[^\p{L}\p{N}\\/()[\]{}]+\p{N}{1,3}(?![\p{L}\p{N}])`,
    // no further digits after a point or comma, other than a year or a resolution
    String.raw`(?![.,](?!(?:(?:19|20)\d\d|\d{3,4}[pi])(?![\p{L}\p{N}]))\p{N})`,
    // no word behind it, other than the extension
    String.raw`(?!(?!\.[\p{L}\p{N}]{1,4}(?:$|[\\/]))[^\p{L}\p{N}\\/()[\]{}]+\p{L})`,
  ].join(''),
  'u',
)

/** Splits a text so that every second part is a right-to-left run. */
export function runs(text: string): string[] {
  const parts: string[] = []
  let done = 0
  for (const match of text.matchAll(CORE)) {
    let start = match.index
    let end = start + match[0].length
    // brackets opened or closed inside the run belong to it with their partner
    const open: string[] = []
    const closed: string[] = []
    for (const c of match[0]) {
      if (c in PAIRS) open.push(c)
      else if (c in OPENERS) {
        if (open.at(-1) === OPENERS[c]) open.pop()
        else closed.push(c)
      }
    }
    for (const c of open.reverse()) {
      const more = TO_CLOSER.exec(text.slice(end))?.[0]
      if (!more?.endsWith(PAIRS[c])) break
      end += more.length
    }
    for (const c of closed) {
      const more = FROM_OPENER.exec(text.slice(done, start))?.[0]
      if (!more?.startsWith(OPENERS[c])) break
      start -= more.length
    }
    const lead = LEADING.exec(text.slice(0, start))?.[0] ?? ''
    if (/\p{N}/u.test(lead)) start -= lead.length - lead.search(/[\p{N}([{]/u)
    end += SEQUEL.exec(text.slice(end))?.[0].length ?? 0
    parts.push(text.slice(done, start), text.slice(start, end))
    done = end
  }
  parts.push(text.slice(done))
  return parts
}

const STARTS_RTL = new RegExp(String.raw`^\P{L}*(?=\p{L})${LETTER}`, 'u')

/** Whether a name can be shown as two parts, cut at `at`: not one that starts
 * right to left, and not where a run would lie across or behind the cut. */
export function cuttable(text: string, at: number): boolean {
  if (STARTS_RTL.test(text)) return false
  let end = 0
  return runs(text).every((part, i) => {
    end += part.length
    return !(i % 2) || end <= at
  })
}
