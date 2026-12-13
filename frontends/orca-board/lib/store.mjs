// Keeps the last good snapshot per machine and marks it stale when the newest attempt failed.
// Pure: no Orca imports, no I/O.

export function createStore() {
  const entries = new Map()
  return {
    /** result: { ok: true, snapshot } | { ok: false, error } */
    record(name, kind, result, now = Date.now()) {
      const key = `${kind}:${name}`
      const prev = entries.get(key)
      if (result && result.ok) {
        entries.set(key, { name, kind, snapshot: result.snapshot, fetchedAt: now, error: null })
      } else {
        const error = (result && result.error) || 'unknown error'
        entries.set(key, {
          name,
          kind,
          snapshot: prev ? prev.snapshot : null,
          fetchedAt: prev ? prev.fetchedAt : null,
          error
        })
      }
    },
    /** Drop remote machines that are no longer listed. */
    retainRemotes(names) {
      const keep = new Set(names)
      for (const [key, e] of entries) if (e.kind === 'remote' && !keep.has(e.name)) entries.delete(key)
    },
    clearRemotes() {
      this.retainRemotes([])
    },
    list() {
      return [...entries.values()]
    }
  }
}
