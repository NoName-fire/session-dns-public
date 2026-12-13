// Read-only worker: runs `session-dns tree --json --live` (and the same on each listed machine),
// keeps the last good snapshot per machine and serves the shaped board to the panel and the
// status bar. It sends nothing to any terminal or agent and uses no network of its own.
import type { OrcaWorkerApi } from 'orca/worker'
import type { Board } from './protocol'
// @ts-ignore plain ESM helpers without typings
import { buildBoard, statusBarOf } from '../lib/rows.mjs'
// @ts-ignore
import { createStore } from '../lib/store.mjs'
// @ts-ignore
import { clampSeconds, createCollector } from '../lib/collect.mjs'

let stopper: (() => void) | null = null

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

  const collector = createCollector({
    store,
    getSettings: readSettings,
    onChange: async () => {
      board = buildBoard(store.list(), { refreshedAt: Date.now() })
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

  loop('local')
  loop('remote')

  orca.settings.onDidChange(() => {
    // New cadence or command: restart both loops (an in-flight run finishes first).
    if (localTimer) clearTimeout(localTimer)
    if (remoteTimer) clearTimeout(remoteTimer)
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
