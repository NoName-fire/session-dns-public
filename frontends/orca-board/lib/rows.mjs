// Pure shaping: session-dns tree snapshots in, display rows out. No Orca imports, no I/O.
import { resolveOpen } from './open.mjs'

export const SUPPORTED_SCHEMA = 1

const STATE_TABLE = {
  'live:running': { key: 'running', label: '运行中', tone: 'accent' },
  'live:idle': { key: 'idle', label: '空闲', tone: 'neutral' },
  'live:loaded': { key: 'idle', label: '空闲', tone: 'neutral' },
  'live:blocked': { key: 'blocked', label: '等待输入', tone: 'warning' },
  offline: { key: 'offline', label: '离线', tone: 'danger' },
  unknown: { key: 'unknown', label: '未知', tone: 'neutral' }
}
const UNKNOWN_STATE = STATE_TABLE.unknown

/** "45s", "12m", "3h", "2d"; null for a missing or invalid value. */
export function humanizeSeconds(seconds) {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds)) return null
  const s = Math.max(0, Math.floor(seconds))
  if (s < 60) return `${s}s`
  if (s < 3600) return `${Math.floor(s / 60)}m`
  if (s < 86400) return `${Math.floor(s / 3600)}h`
  return `${Math.floor(s / 86400)}d`
}

/** Epoch ms from an ISO string or a number (seconds or ms); null when unparseable. */
export function toMillis(value) {
  if (typeof value === 'number' && Number.isFinite(value)) return value < 1e11 ? value * 1000 : value
  if (typeof value === 'string' && value) {
    const t = Date.parse(value)
    return Number.isNaN(t) ? null : t
  }
  return null
}

export function stateOf(node) {
  if (node && node.blocked && typeof node.blocked === 'object') return STATE_TABLE['live:blocked']
  if (node && typeof node.state === 'string' && STATE_TABLE[node.state]) return STATE_TABLE[node.state]
  return UNKNOWN_STATE
}

function intOr0(v) {
  return typeof v === 'number' && Number.isFinite(v) && v > 0 ? Math.floor(v) : 0
}

function aliasOf(ref) {
  if (typeof ref !== 'string' || !ref) return '?'
  const i = ref.indexOf('/')
  return i < 0 ? ref : ref.slice(i + 1)
}

export function roomOf(ref) {
  if (typeof ref !== 'string' || !ref) return '?'
  const i = ref.indexOf('/')
  return i < 0 ? ref : ref.slice(0, i)
}

function harnessOf(native) {
  if (typeof native !== 'string' || !native) return ''
  const i = native.indexOf(':')
  return i < 0 ? native : native.slice(0, i)
}

function reportText(report, now) {
  if (!report || typeof report !== 'object') return { kind: null, at: null, text: '' }
  const kind = report.kind === 'done' || report.kind === 'failed' ? report.kind : null
  const at = toMillis(report.at)
  const label = kind === 'done' ? '完成' : kind === 'failed' ? '失败' : '汇报'
  const age = at === null ? null : humanizeSeconds((now - at) / 1000)
  return { kind, at, text: age === null ? label : `${label} ${age} 前` }
}

function nodeRow(node, depth, now, occurrence, openCtx) {
  const remote = node.remote === true
  const state = remote ? { key: 'remote', label: '远端', tone: 'neutral' } : stateOf(node)
  const flights = Array.isArray(node.in_flight) ? node.in_flight : []
  const ages = flights.map((f) => f && f.age_seconds).filter((a) => typeof a === 'number' && Number.isFinite(a))
  const oldest = ages.length ? Math.max(...ages) : null
  const blocked = !remote && node.blocked && typeof node.blocked === 'object' ? node.blocked : null
  const report = remote ? reportText(null, now) : reportText(node.last_report, now)
  return {
    ref: typeof node.ref === 'string' ? node.ref : '',
    // n-th row with this ref in this machine's tree order: lets the worker find the same node again.
    occurrence,
    // A hint only: the worker decides again from its own snapshot when the row is activated.
    openable: resolveOpen(node, openCtx).kind !== 'none',
    // Its address on the other machine is the only name it has here.
    alias: remote && typeof node.ref === 'string' ? node.ref : aliasOf(node.ref),
    depth,
    host: typeof node.host === 'string' ? node.host : '',
    harness: harnessOf(node.native),
    role: typeof node.role === 'string' ? node.role : '',
    remote,
    state: state.key,
    stateLabel: state.label,
    stateTone: state.tone,
    unread: intOr0(node.unread),
    inFlight: flights.length,
    oldestAgeSeconds: oldest,
    oldestAge: oldest === null ? '' : humanizeSeconds(oldest),
    blockedCode: blocked && typeof blocked.reason_code === 'string' ? blocked.reason_code : blocked ? 'blocked' : '',
    blockedEvidence: blocked && typeof blocked.evidence === 'string' ? blocked.evidence : '',
    reportKind: report.kind,
    reportAt: report.at,
    reportText: report.text
  }
}

/** Flatten the forest depth-first, in tree order, grouped by room (first-seen order). */
export function shapeSnapshot(snapshot, now = Date.now(), openCtx = {}) {
  const counts = new Map()
  const roots = snapshot && Array.isArray(snapshot.roots) ? snapshot.roots : []
  const rooms = new Map()
  const visit = (node, depth, seen, parentRoom) => {
    if (!node || typeof node !== 'object' || seen > 64) return
    // A member on another machine is listed under the member that works with it, not as a room of its own.
    const room = node.remote === true && parentRoom !== null ? parentRoom : roomOf(node.ref)
    if (!rooms.has(room)) rooms.set(room, [])
    const ref = typeof node.ref === 'string' ? node.ref : ''
    const occurrence = counts.get(ref) ?? 0
    counts.set(ref, occurrence + 1)
    rooms.get(room).push(nodeRow(node, depth, now, occurrence, openCtx))
    const kids = Array.isArray(node.children) ? node.children : []
    for (const kid of kids) visit(kid, depth + 1, seen + 1, room)
  }
  for (const root of roots) visit(root, 0, 0, null)
  return [...rooms].map(([room, members]) => ({ room, members }))
}

function sumTotals(rooms) {
  const t = { members: 0, unread: 0, blocked: 0, running: 0 }
  for (const { members } of rooms) {
    for (const m of members) {
      if (m.remote) continue // the owning machine counts it
      t.members += 1
      t.unread += m.unread
      if (m.state === 'blocked') t.blocked += 1
      if (m.state === 'running') t.running += 1
    }
  }
  return t
}

/**
 * entries: [{ name, kind: 'local' | 'remote', snapshot, fetchedAt, error, stale }]
 *   snapshot: last good parsed tree (or null); error: newest failure message (or null).
 * Returns the view model the panel renders and the status bar summarises.
 */
export function buildBoard(entries, { now = Date.now(), refreshedAt = null, codexHosts = new Map(), claudeSessions = new Map(), platform = process.platform } = {}) {
  const totals = { machines: 0, members: 0, unread: 0, blocked: 0, running: 0, errors: 0 }
  const machines = []
  let newerSchema = false
  const list = Array.isArray(entries) ? entries : []
  const ordered = [...list.filter((e) => e.kind === 'local'), ...list.filter((e) => e.kind !== 'local')]
  for (const entry of ordered) {
    const snap = entry.snapshot && typeof entry.snapshot === 'object' ? entry.snapshot : null
    const newer = !!snap && typeof snap.schema_version === 'number' && snap.schema_version > SUPPORTED_SCHEMA
    if (newer) newerSchema = true
    const rooms = snap ? shapeSnapshot(snap, now, { machine: { kind: entry.kind === 'local' ? 'local' : 'remote', name: String(entry.name ?? '?') }, codexHosts, claudeSessions, platform }) : []
    const t = sumTotals(rooms)
    totals.machines += 1
    totals.members += t.members
    totals.unread += t.unread
    totals.blocked += t.blocked
    totals.running += t.running
    if (entry.error) totals.errors += 1
    machines.push({
      name: String(entry.name ?? '?'),
      kind: entry.kind === 'local' ? 'local' : 'remote',
      host: snap && typeof snap.host === 'string' ? snap.host : '',
      generatedAt: snap ? toMillis(snap.generated_at) : null,
      fetchedAt: typeof entry.fetchedAt === 'number' ? entry.fetchedAt : null,
      error: entry.error ? String(entry.error) : null,
      stale: !!entry.error && !!snap,
      newerSchema: newer,
      totals: t,
      rooms
    })
  }
  return { totals, machines, newerSchema, refreshedAt, builtAt: now }
}

/** Status bar text, tone and tooltip for a board. */
export function statusBarOf(board) {
  const t = board.totals
  if (!board.machines.length || board.machines.every((m) => m.error && !m.rooms.length)) {
    return { text: 'DNS ✕ 无数据', tone: 'danger', tooltip: 'session-dns board: 没有可用的快照' }
  }
  return {
    text: `DNS ● ${t.unread} 未读 · ${t.blocked} 卡住`,
    tone: t.blocked > 0 ? 'warning' : t.unread > 0 ? 'accent' : 'neutral',
    tooltip: `${t.machines} 台机器 · ${t.members} 个成员 · ${t.running} 运行中` + (t.errors ? ` · ${t.errors} 台出错` : '')
  }
}
