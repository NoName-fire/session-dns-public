// The panel <-> worker contract, declared once: src/panel.tsx and src/worker.ts both read it.
export {}

/** One member row, already shaped by lib/rows.mjs. */
export interface BoardRow {
  ref: string
  alias: string
  depth: number
  host: string
  harness: string
  role: string
  remote: boolean
  state: string
  stateLabel: string
  stateTone: string
  unread: number
  inFlight: number
  oldestAge: string
  blockedCode: string
  blockedEvidence: string
  reportText: string
}
export interface BoardRoom {
  room: string
  members: BoardRow[]
}
export interface BoardMachine {
  name: string
  kind: 'local' | 'remote'
  host: string
  fetchedAt: number | null
  error: string | null
  stale: boolean
  newerSchema: boolean
  rooms: BoardRoom[]
}
export interface Board {
  totals: { machines: number; members: number; unread: number; blocked: number; running: number; errors: number }
  machines: BoardMachine[]
  newerSchema: boolean
  refreshedAt: number | null
}

declare module 'orca' {
  interface PluginRequests {
    /** The latest board; empty until the first refresh finished. */
    'board.get': { output: Board }
    /** Re-runs session-dns now (waits for any refresh already running) and answers the board. */
    'board.refresh': { output: Board }
  }
  interface PluginPanelEvents {
    /** Posted to every open panel after each refresh. */
    'board.updated': Board
  }
}
