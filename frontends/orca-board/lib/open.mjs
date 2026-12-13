// Decides how to open a member's session and runs the one command that does it.
// `resolveOpen` is pure; `executePlan` takes an injected `execFile`. No Orca imports.
// Nothing here ever sends text to a session: the only commands are `orca terminal switch`
// and macOS `open` with a `codex://threads/...` or `claude://claude.ai/epitaxy/local_...` link.
import { execFile as nodeExecFile } from 'node:child_process'
import { accessSync, constants, readdirSync, readFileSync, statSync } from 'node:fs'
import { delimiter, join } from 'node:path'
import { homedir } from 'node:os'
import { childEnv } from './collect.mjs'

export const OPEN_TIMEOUT_MS = 10_000
export const MAC_OPEN = '/usr/bin/open'

const HANDLE_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const MACHINE_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/
const HOST_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/
// What buildCodexUrl can produce: a UUID and an optional percent-encoded host id.
const CODEX_URL_RE = /^codex:\/\/threads\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(\?hostId=[A-Za-z0-9._%-]{1,400})?$/

// The Claude desktop app's own link to one of its sessions.
const LOCAL_ID_RE = /^local_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const CLAUDE_URL_RE = /^claude:\/\/claude\.ai\/epitaxy\/local_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
export const CLAUDE_SCAN_FILES = 2000
export const CLAUDE_SCAN_BYTES = 2 * 1024 * 1024

const none = (reason) => ({ kind: 'none', reason })

/** Only from a validated desktop session id. Null otherwise. */
export function buildClaudeUrl(localId) {
  return typeof localId === 'string' && LOCAL_ID_RE.test(localId) ? `claude://claude.ai/epitaxy/${localId}` : null
}

/**
 * The Claude desktop app keeps one small JSON file per session it shows, named after its own session
 * id (`local_<uuid>.json`) and holding the Claude Code session id it runs (`cliSessionId`, earlier ones
 * in `priorCliSessionIds`). This reads those files and nothing else, never writes, and skips whatever
 * it does not recognise: the format is the app's own and may change.
 * Returns Map(Claude Code session id -> desktop session id). For an id found in several files the
 * session that runs it now wins over one that ran it earlier, a live one over an archived one, then
 * the most recently active.
 */
export function claudeDesktopSessions({ platform = process.platform, home = homedir(), root = null, fs = { readdirSync, readFileSync, statSync } } = {}) {
  const sessions = new Map()
  if (platform !== 'darwin') return sessions
  const base = root || join(home, 'Library', 'Application Support', 'Claude', 'claude-code-sessions')
  const list = (dir) => {
    try {
      return fs.readdirSync(dir).filter((n) => typeof n === 'string' && !n.startsWith('.'))
    } catch {
      return []
    }
  }
  const files = []
  for (const a of list(base)) {
    for (const b of list(join(base, a))) {
      for (const name of list(join(base, a, b))) {
        if (name.endsWith('.json') && LOCAL_ID_RE.test(name.slice(0, -5))) files.push([join(base, a, b, name), name.slice(0, -5)])
      }
    }
  }
  const best = new Map()
  for (const [file, local] of files.slice(0, CLAUDE_SCAN_FILES)) {
    let data
    try {
      if (fs.statSync(file).size > CLAUDE_SCAN_BYTES) continue
      data = JSON.parse(fs.readFileSync(file, 'utf8'))
    } catch {
      continue
    }
    if (!data || typeof data !== 'object') continue
    const at = typeof data.lastActivityAt === 'number' ? data.lastActivityAt : Date.parse(String(data.lastActivityAt ?? ''))
    const base_rank = (data.isArchived === true ? 0 : 1) * 1e15 + (Number.isFinite(at) ? at : 0)
    const offer = (id, rank) => {
      if (typeof id !== 'string' || !UUID_RE.test(id)) return
      const key = id.toLowerCase()
      const seen = best.get(key)
      if (!seen || rank > seen.rank) best.set(key, { local, rank })
    }
    offer(data.cliSessionId, base_rank + 2e15)
    for (const id of Array.isArray(data.priorCliSessionIds) ? data.priorCliSessionIds : []) offer(id, base_rank)
  }
  for (const [id, hit] of best) sessions.set(id, hit.local)
  return sessions
}

/** `mini=remote-ssh-discovered:example-host`, separated by commas or newlines -> Map(machine -> host id). */
export function parseCodexHosts(text) {
  const hosts = new Map()
  if (typeof text !== 'string') return hosts
  for (const part of text.split(/[,\n]/)) {
    const i = part.indexOf('=')
    if (i < 0) continue
    const name = part.slice(0, i).trim()
    const id = part.slice(i + 1).trim()
    if (MACHINE_RE.test(name) && HOST_ID_RE.test(id)) hosts.set(name, id)
  }
  return hosts
}

/**
 * Codex Desktop names a machine it found in the SSH configuration `remote-ssh-discovered:<ssh destination>`.
 * machines: the `machine list --json` rows ({ name, ssh }). Rows whose name or destination is not a plain
 * host name are left out, and such a machine then needs an entry in the codexHosts setting.
 */
export function discoveredCodexHosts(machines) {
  const hosts = new Map()
  for (const m of Array.isArray(machines) ? machines : []) {
    const name = m && typeof m.name === 'string' ? m.name : ''
    const ssh = m && typeof m.ssh === 'string' ? m.ssh : ''
    const id = `remote-ssh-discovered:${ssh}`
    if (MACHINE_RE.test(name) && MACHINE_RE.test(ssh) && HOST_ID_RE.test(id)) hosts.set(name, id)
  }
  return hosts
}

/** Only from a validated UUID and (for another machine) a validated host id. Null otherwise. */
export function buildCodexUrl(uuid, hostId = null) {
  if (typeof uuid !== 'string' || !UUID_RE.test(uuid)) return null
  const base = `codex://threads/${uuid.toLowerCase()}`
  if (hostId === null) return base
  if (typeof hostId !== 'string' || !HOST_ID_RE.test(hostId)) return null
  return `${base}?hostId=${encodeURIComponent(hostId)}`
}

/** The n-th node (depth-first, same order as lib/rows.mjs) whose ref is `ref`; null if absent. */
export function findNode(snapshot, ref, occurrence = 0) {
  const roots = snapshot && Array.isArray(snapshot.roots) ? snapshot.roots : []
  let seen = 0
  let found = null
  const visit = (node, depth) => {
    if (found || !node || typeof node !== 'object' || depth > 64) return
    if (node.ref === ref) {
      if (seen === occurrence) {
        found = node
        return
      }
      seen += 1
    }
    for (const kid of Array.isArray(node.children) ? node.children : []) visit(kid, depth + 1)
  }
  for (const root of roots) visit(root, 0)
  return found
}

/**
 * node: one tree node. machine: { kind: 'local' | 'remote', name } is the section it came from.
 * codexHosts: Map(machine -> host id). claudeSessions: Map(Claude Code session id -> desktop session id).
 * platform: process.platform.
 * Returns { kind: 'orca-terminal', handle } | { kind: 'url', url } | { kind: 'none', reason }.
 */
export function resolveOpen(node, { machine = { kind: 'local', name: 'local' }, codexHosts = new Map(), claudeSessions = new Map(), platform = process.platform } = {}) {
  if (!node || typeof node !== 'object') return none('快照里找不到这个成员，请先刷新')
  const ref = typeof node.ref === 'string' ? node.ref : ''
  const remoteRow = node.remote === true
  const native = typeof node.native === 'string' ? node.native : ''

  // The machine the session lives on: a remote row names it in its ref prefix, other rows use their section.
  let owner = machine.name
  let isLocal = machine.kind === 'local' && !remoteRow
  let nativeBody = native
  if (remoteRow) {
    const i = ref.indexOf(':')
    owner = i > 0 ? ref.slice(0, i) : ''
    isLocal = false
    nativeBody = owner && native.startsWith(`${owner}:`) ? native.slice(owner.length + 1) : ''
  }
  const j = nativeBody.indexOf(':')
  const harness = j < 0 ? nativeBody : nativeBody.slice(0, j)
  const id = j < 0 ? '' : nativeBody.slice(j + 1)

  // 1. A terminal that Orca shows (only meaningful for sessions of this machine).
  const shown = typeof node.shown === 'string' ? node.shown : ''
  if (isLocal && shown.startsWith('orca ')) {
    const handle = shown.slice(5).trim()
    if (!HANDLE_RE.test(handle)) return none('终端句柄无效，无法切换')
    return { kind: 'orca-terminal', handle }
  }

  // 2. Codex Desktop deep link.
  if (harness === 'codex') {
    if (!UUID_RE.test(id)) return none('Codex 会话 ID 无效，无法生成链接')
    if (platform !== 'darwin') return none('只能在 macOS 上打开 Codex 链接')
    let hostId = null
    if (!isLocal) {
      hostId = owner ? codexHosts.get(owner) ?? null : null
      if (hostId === null) return none(`没有 ${owner || '这台机器'} 的 Codex 主机 ID，请在设置 codexHosts 中添加 ${owner || '机器名'}=主机ID`)
    }
    const url = buildCodexUrl(id, hostId)
    return url ? { kind: 'url', url } : none('Codex 链接无法生成')
  }

  // 3. A Claude Code session that the Claude desktop app on this machine shows: the app's own link.
  // (`claude --desktop --resume <id>` is no alternative: it needs an interactive terminal and refuses a
  // session that is running anywhere.)
  const frontend = isLocal && shown ? shown.split(' ')[0] : ''
  if (harness === 'claude' && isLocal) {
    const url = UUID_RE.test(id) ? buildClaudeUrl(claudeSessions.get(id.toLowerCase())) : null
    if (url) return platform === 'darwin' ? { kind: 'url', url } : none('只能在 macOS 上打开 Claude 桌面应用的链接')
    if (!frontend) return none('Claude 桌面应用里没有这个 Claude Code 会话，开在终端里的会话没有链接可打开')
  }

  // 4. No link known.
  if (frontend) return none(`这个会话显示在 ${frontend}，暂时没有可打开的链接`)
  if (harness === 'claude') return none('其他机器上的 Claude Code 会话没有链接可打开')
  return none('这类会话暂时没有可打开的链接')
}

/** Executable lookup in the style of lib/collect.mjs: ~/.local/bin, PATH, common bin dirs, else the bare name. */
export function resolveExecutable(name, { env = process.env, home = homedir(), isExecutable } = {}) {
  const check =
    isExecutable ||
    ((p) => {
      try {
        accessSync(p, constants.X_OK)
        return true
      } catch {
        return false
      }
    })
  const dirs = [join(env.HOME || home, '.local', 'bin'), ...String(env.PATH || '').split(delimiter), '/opt/homebrew/bin', '/usr/local/bin']
  for (const dir of dirs) {
    if (dir && check(join(dir, name))) return join(dir, name)
  }
  return name
}

function run(command, args, { execFile, env }) {
  return new Promise((resolve) => {
    try {
      execFile(command, args, { timeout: OPEN_TIMEOUT_MS, env, encoding: 'utf8', windowsHide: true }, (err, _out, stderr) => {
        if (!err) return resolve({ ok: true })
        if (err.killed) return resolve({ ok: false, error: '超时' })
        if (err.code === 'ENOENT') return resolve({ ok: false, error: '找不到命令' })
        const line = String(stderr || err.message || '').split('\n').map((l) => l.trim()).find(Boolean) || ''
        resolve({ ok: false, error: line.slice(0, 120) || '命令失败' })
      })
    } catch (err) {
      resolve({ ok: false, error: String((err && err.message) || err).slice(0, 120) })
    }
  })
}

/** Runs a plan from resolveOpen. Re-validates it, so only the known commands can ever run. */
export async function executePlan(plan, { execFile = nodeExecFile, env = childEnv(), resolveExe = (n) => resolveExecutable(n, { env }) } = {}) {
  if (plan && plan.kind === 'orca-terminal' && typeof plan.handle === 'string' && HANDLE_RE.test(plan.handle)) {
    const res = await run(resolveExe('orca'), ['terminal', 'switch', '--terminal', plan.handle], { execFile, env })
    return res.ok ? { ok: true, message: '已请求 Orca 显示该终端' } : { ok: false, message: `切换终端失败: ${res.error}` }
  }
  const app = plan && plan.kind === 'url' && typeof plan.url === 'string' ? (CODEX_URL_RE.test(plan.url) ? 'Codex' : CLAUDE_URL_RE.test(plan.url) ? 'Claude' : '') : ''
  if (app) {
    const res = await run(MAC_OPEN, [plan.url], { execFile, env })
    return res.ok ? { ok: true, message: `已请求 ${app} 打开该会话` } : { ok: false, message: `打开 ${app} 失败: ${res.error}` }
  }
  return { ok: false, message: plan && plan.kind === 'none' && plan.reason ? plan.reason : '没有可执行的打开方式' }
}
