// Runs the local session-dns CLI (never through a shell) and returns parsed snapshots.
// No Orca imports: the worker passes in what it needs, tests inject `execFile`.
import { execFile as nodeExecFile } from 'node:child_process'
import { accessSync, constants } from 'node:fs'
import { delimiter, join } from 'node:path'
import { homedir } from 'node:os'
import { discoveredCodexHosts, parseCodexHosts } from './open.mjs'

export const LOCAL_TIMEOUT_MS = 30_000
export const REMOTE_TIMEOUT_MS = 25_000
export const MAX_BUFFER = 8 * 1024 * 1024

function executable(path) {
  try {
    accessSync(path, constants.X_OK)
    return true
  } catch {
    return false
  }
}

/** setting, else $HOME/.local/bin/session-dns, else first hit on PATH, else the bare name. */
export function resolveCommand({ setting = '', env = process.env, home = homedir(), isExecutable = executable } = {}) {
  const configured = typeof setting === 'string' ? setting.trim() : ''
  if (configured) return configured
  const local = join(env.HOME || home, '.local', 'bin', 'session-dns')
  if (isExecutable(local)) return local
  for (const dir of String(env.PATH || '').split(delimiter)) {
    if (!dir) continue
    const candidate = join(dir, 'session-dns')
    if (isExecutable(candidate)) return candidate
  }
  return 'session-dns'
}

/** The app's PATH may be short: add the usual user bin directories for the CLI's own children. */
export function childEnv(env = process.env, home = homedir()) {
  const extra = [join(env.HOME || home, '.local', 'bin'), '/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin']
  const have = String(env.PATH || '').split(delimiter).filter(Boolean)
  const merged = [...have, ...extra.filter((d) => !have.includes(d))]
  return { ...env, PATH: merged.join(delimiter) }
}

function firstLine(text, max = 200) {
  const line = String(text || '').split('\n').map((l) => l.trim()).find(Boolean) || ''
  return line.length > max ? `${line.slice(0, max - 1)}…` : line
}

function describeFailure(err, stderr) {
  if (err && err.killed) return 'timed out'
  if (err && err.code === 'ENOENT') return 'session-dns not found'
  if (err && err.code === 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER') return 'output too large'
  const detail = firstLine(stderr) || firstLine(err && err.message)
  const code = err && typeof err.code === 'number' ? `exit ${err.code}` : 'failed'
  return detail ? `${code}: ${detail}` : code
}

/** Resolves { ok: true, value } or { ok: false, error }; never rejects. */
export function runJson(command, args, { timeout, execFile = nodeExecFile, env = childEnv() } = {}) {
  return new Promise((resolve) => {
    try {
      execFile(
        command,
        args,
        { timeout, maxBuffer: MAX_BUFFER, env, encoding: 'utf8', windowsHide: true },
        (err, stdout, stderr) => {
          if (err) return resolve({ ok: false, error: describeFailure(err, stderr) })
          try {
            resolve({ ok: true, value: JSON.parse(String(stdout)) })
          } catch {
            resolve({ ok: false, error: 'invalid JSON from session-dns' })
          }
        }
      )
    } catch (err) {
      resolve({ ok: false, error: describeFailure(err, '') })
    }
  })
}

function asSnapshot(result) {
  if (!result.ok) return result
  const v = result.value
  if (!v || typeof v !== 'object' || Array.isArray(v) || !Array.isArray(v.roots)) {
    return { ok: false, error: 'unexpected snapshot shape' }
  }
  return { ok: true, snapshot: v }
}

export async function collectLocal({ command, execFile, env } = {}) {
  return asSnapshot(await runJson(command, ['tree', '--json', '--live'], { timeout: LOCAL_TIMEOUT_MS, execFile, env }))
}

/** `machine list --json` then `on <name> -- tree --json --live` for each, in parallel. */
export async function collectRemotes({ command, execFile, env } = {}) {
  const listed = await runJson(command, ['machine', 'list', '--json'], { timeout: LOCAL_TIMEOUT_MS, execFile, env })
  if (!listed.ok) return { ok: false, error: `machine list: ${listed.error}`, machines: [] }
  const raw = listed.value && Array.isArray(listed.value.machines) ? listed.value.machines : null
  if (!raw) return { ok: false, error: 'machine list: unexpected shape', machines: [] }
  const names = [...new Set(raw.map((m) => m && m.name).filter((n) => typeof n === 'string' && n && !n.startsWith('-')))]
  const machines = await Promise.all(
    names.map(async (name) => {
      const res = asSnapshot(
        await runJson(command, ['on', name, '--', 'tree', '--json', '--live'], { timeout: REMOTE_TIMEOUT_MS, execFile, env })
      )
      return { name, ...res }
    })
  )
  return { ok: true, machines, codexHosts: discoveredCodexHosts(raw) }
}

export function clampSeconds(value, fallback, minimum = 10) {
  const n = typeof value === 'number' && Number.isFinite(value) ? value : fallback
  return Math.max(minimum, Math.floor(n))
}

/**
 * One board refresher. `local` and `remote` loops each never overlap themselves; a caller that
 * arrives while one is running awaits the running one. `onChange(store)` fires after each loop.
 */
export function createCollector({ store, getSettings, onChange, execFile, now = () => Date.now(), scanClaude = () => new Map() }) {
  let localRun = null
  let remoteRun = null
  let lastRefresh = null
  // Codex host ids derived from the machine list; an entry in the codexHosts setting wins over them.
  let discovered = new Map()
  // Claude Code session id -> Claude desktop session id, re-read with each local refresh.
  let claudeSessions = new Map()

  const settings = async () => {
    const s = (await getSettings()) || {}
    return {
      command: resolveCommand({ setting: s.command }),
      includeMachines: s.includeMachines !== false,
      refreshSeconds: clampSeconds(s.refreshSeconds, 30),
      remoteRefreshSeconds: clampSeconds(s.remoteRefreshSeconds, 90),
      codexHosts: new Map([...discovered, ...parseCodexHosts(s.codexHosts)]),
      claudeSessions
    }
  }

  const runLocal = () => {
    if (localRun) return localRun
    localRun = (async () => {
      try {
        const cfg = await settings()
        const res = await collectLocal({ command: cfg.command, execFile })
        try {
          const found = scanClaude()
          claudeSessions = found instanceof Map ? found : new Map()
        } catch {
          claudeSessions = new Map()
        }
        store.record('local', 'local', res, now())
        lastRefresh = now()
      } catch (err) {
        store.record('local', 'local', { ok: false, error: String((err && err.message) || err) }, now())
      } finally {
        localRun = null
        await onChange()
      }
    })()
    return localRun
  }

  const runRemote = () => {
    if (remoteRun) return remoteRun
    remoteRun = (async () => {
      try {
        const cfg = await settings()
        if (!cfg.includeMachines) {
          store.clearRemotes()
          return
        }
        const res = await collectRemotes({ command: cfg.command, execFile })
        if (!res.ok) {
          // Keep the last good remote snapshots, flag each as failed.
          for (const e of store.list().filter((x) => x.kind === 'remote')) {
            store.record(e.name, 'remote', { ok: false, error: res.error }, now())
          }
          store.record('(machine list)', 'remote', { ok: false, error: res.error }, now())
          return
        }
        discovered = res.codexHosts instanceof Map ? res.codexHosts : new Map()
        store.retainRemotes(res.machines.map((m) => m.name))
        for (const m of res.machines) store.record(m.name, 'remote', m, now())
        lastRefresh = now()
      } catch (err) {
        store.record('(machine list)', 'remote', { ok: false, error: String((err && err.message) || err) }, now())
      } finally {
        remoteRun = null
        await onChange()
      }
    })()
    return remoteRun
  }

  return {
    refreshLocal: runLocal,
    refreshRemote: runRemote,
    refreshAll: () => Promise.all([runLocal(), runRemote()]).then(() => undefined),
    settings,
    lastRefresh: () => lastRefresh
  }
}
