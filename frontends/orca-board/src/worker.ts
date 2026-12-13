// Worker: runs `session-dns tree --json --live` (and the same on each listed machine),
// keeps the last good snapshot per machine and serves the shaped board to the panel and the
// status bar. It sends nothing to any terminal or agent and uses no network of its own. Its only
// action besides refreshing is opening a session: `orca terminal switch`, or `open` with a Codex or Claude
// desktop link (for Claude it reads, never writes, the desktop app's own session files to find the link),
// chosen from its own snapshot (the panel sends only a machine name and a ref).
import type { OrcaWorkerApi } from 'orca/worker'
import type { Board, OpenResult } from './protocol'
// @ts-ignore
import { claudeDesktopSessions, executePlan, findNode, resolveOpen } from '../lib/open.mjs'
// @ts-ignore plain ESM helpers without typings
import { buildBoard, statusBarOf } from '../lib/rows.mjs'
// @ts-ignore
import { createStore } from '../lib/store.mjs'
// @ts-ignore
import { clampSeconds, createCollector } from '../lib/collect.mjs'

let stopper: (() => void) | null = null

/** Test seam: replaces the command runner so no real command runs. */
export const opener: { execute: ((plan: unknown) => Promise<OpenResult>) | null; claudeSessions: (() => Map<string, string>) | null } = {
  execute: null,
  claudeSessions: null
}

export default function activate(orca: OrcaWorkerApi): void {
  const store = createStore()
  let board: Board = buildBoard([], { refreshedAt: null })
  let localTimer: ReturnType<typeof setTimeout> | null = null
  let remoteTimer: ReturnType<typeof setTimeout> | null = null
  let stopped = false
  const generation = { local: 0, remote: 0 }

  const readSettings = async (): Promise<Record<string, unknown>> => {
    try {
      return ((await orca.settings.get()) as Record<string, unknown>) ?? {}
    } catch {
      return {}
    }
  }

  let codexHosts: Map<string, string> = new Map()
  let claudeSessions: Map<string, string> = new Map()
  const rebuild = (refreshedAt: number | null): void => {
    board = buildBoard(store.list(), { refreshedAt, codexHosts, claudeSessions })
  }

  const collector = createCollector({
    store,
    getSettings: readSettings,
    scanClaude: () => (opener.claudeSessions ?? claudeDesktopSessions)(),
    onChange: async () => {
      const cfg = await collector.settings()
      codexHosts = cfg.codexHosts
      claudeSessions = cfg.claudeSessions
      rebuild(Date.now())
      orca.panels.post('board.updated', board)
      const bar = statusBarOf(board)
      try {
        await orca.host.call('statusBar.update', { id: 'unread', text: bar.text, tone: bar.tone, tooltip: bar.tooltip })
      } catch (err) {
        orca.log(`statusBar.update failed: ${(err as Error).message}`)
      }
    }
  })

  // Each loop waits for its own refresh to finish before arming the next timer: no overlap.
  const loop = (kind: 'local' | 'remote'): void => {
    if (stopped) return
    const mine = ++generation[kind]
    void (async () => {
      const cfg = await collector.settings()
      if (stopped || mine !== generation[kind]) return
      try {
        await (kind === 'local' ? collector.refreshLocal() : collector.refreshRemote())
      } catch (err) {
        orca.log(`${kind} refresh failed: ${(err as Error).message}`)
      }
      if (stopped || mine !== generation[kind]) return
      const seconds = clampSeconds(kind === 'local' ? cfg.refreshSeconds : cfg.remoteRefreshSeconds, 30)
      const timer = setTimeout(() => loop(kind), seconds * 1000)
      if (kind === 'local') localTimer = timer
      else remoteTimer = timer
    })()
  }

  orca.panels.handle('board.get', () => board)
  orca.panels.handle('board.refresh', async () => {
    await collector.refreshAll()
    return board
  })

  orca.panels.handle('board.open', async (input): Promise<OpenResult> => {
    const name = input && typeof input.machine === 'string' ? input.machine : ''
    const ref = input && typeof input.ref === 'string' ? input.ref : ''
    const occurrence = input && Number.isInteger(input.occurrence) && input.occurrence >= 0 ? input.occurrence : 0
    const kind = input && input.kind === 'local' ? 'local' : 'remote'
    const entry = store.list().find((e: { name: string; kind: string }) => e.name === name && e.kind === kind)
    const node = entry && entry.snapshot ? findNode(entry.snapshot, ref, occurrence) : null
    if (!entry || !node) return { ok: false, message: '快照里找不到这个成员，请先刷新' }
    const cfg = await collector.settings()
    const plan = resolveOpen(node, { machine: { kind: entry.kind, name: entry.name }, codexHosts: cfg.codexHosts, claudeSessions: cfg.claudeSessions, platform: process.platform })
    if (plan.kind === 'none') return { ok: false, message: plan.reason }
    const result = await (opener.execute ?? executePlan)(plan)
    if (!result.ok) orca.log(`open failed: ${plan.kind}`)
    return result
  })

  loop('local')
  loop('remote')

  orca.settings.onDidChange(() => {
    // New cadence or command: restart both loops (an in-flight run finishes first).
    if (localTimer) clearTimeout(localTimer)
    if (remoteTimer) clearTimeout(remoteTimer)
    void collector.settings().then((cfg: { codexHosts: Map<string, string>; claudeSessions: Map<string, string> }) => {
      codexHosts = cfg.codexHosts
      claudeSessions = cfg.claudeSessions
      rebuild(board.refreshedAt)
      orca.panels.post('board.updated', board)
    })
    loop('local')
    loop('remote')
  })

  stopper = () => {
    stopped = true
    if (localTimer) clearTimeout(localTimer)
    if (remoteTimer) clearTimeout(remoteTimer)
  }
}

export function deactivate(): void {
  stopper?.()
}
