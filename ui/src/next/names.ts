/** A film's file name is the last part of its path, never the server's `name`
 * (docs/dashboard-redesign, "On every page"). */
export function fileName(path: string): string {
  const parts = path.includes('/') ? path.split('/') : path.split('\\')
  return parts[parts.length - 1]
}

/** What stands before the file name in a path. */
export function folderName(path: string): string {
  return path.slice(0, -fileName(path).length - 1) || path[0]
}

/** Splits a name at its first " - " into a heading and a second line. Only
 * for reading; nothing depends on it (invariant 2). */
export function splitName(name: string): { head: string; tail: string } {
  const at = name.indexOf(' - ')
  return at < 0 ? { head: name, tail: '' } : { head: name.slice(0, at), tail: name.slice(at + 3) }
}
