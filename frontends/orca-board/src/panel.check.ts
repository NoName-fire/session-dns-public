// `orca plugin check` / `orca plugin shot --scenario` render the panel from these synthetic boards.
// Every scenario also points the worker's CLI path nowhere, so a check never runs a real session-dns.
import { defineCheck } from 'orca/testing'
// @ts-ignore plain ESM fixtures
import { entries, NOW, localTree } from '../test/fixtures.mjs'
// @ts-ignore
import { buildBoard } from '../lib/rows.mjs'

const offline = { command: '/nonexistent/session-dns', includeMachines: false, refreshSeconds: 3600 }
const shifted = entries.map((e: { fetchedAt: number | null }) => ({ ...e, fetchedAt: e.fetchedAt ? Date.now() - (NOW - e.fetchedAt) : null }))
const full = buildBoard(shifted, { now: NOW, refreshedAt: Date.now() - 12_000 })
const single = buildBoard([{ name: 'alpha', kind: 'local', snapshot: localTree, fetchedAt: NOW, error: null }], { now: NOW, refreshedAt: Date.now() - 4_000 })

export default defineCheck({
  empty: { settings: offline },
  full: { settings: offline, requests: { 'board.get': () => full, 'board.refresh': () => full } },
  single: { settings: offline, requests: { 'board.get': () => single, 'board.refresh': () => single } }
})
