import { test } from 'node:test'
import assert from 'node:assert/strict'
import { buildBoard, humanizeSeconds, shapeSnapshot, statusBarOf } from '../lib/rows.mjs'
import { createStore } from '../lib/store.mjs'
import { entries, localTree, NOW, remoteTree, sparseTree, newerTree } from './fixtures.mjs'

test('humanizeSeconds', () => {
  assert.equal(humanizeSeconds(45), '45s')
  assert.equal(humanizeSeconds(720), '12m')
  assert.equal(humanizeSeconds(3 * 3600 + 5), '3h')
  assert.equal(humanizeSeconds(2 * 86400), '2d')
  assert.equal(humanizeSeconds(undefined), null)
})

test('nested children keep tree order and depth, grouped by room', () => {
  const rooms = shapeSnapshot(localTree, NOW)
  assert.deepEqual(rooms.map((r) => r.room), ['demo', 'solo'])
  assert.deepEqual(rooms[0].members.map((m) => [m.alias, m.depth]), [['lead', 0], ['helper', 1], ['leaf', 2], ['beta:demo/far', 1]])
  const lead = rooms[0].members[0]
  assert.equal(lead.harness, 'codex')
  assert.equal(lead.inFlight, 2)
  assert.equal(lead.oldestAge, '12m')
  assert.equal(lead.reportText, '完成 12m 前')
  assert.equal(lead.stateLabel, '运行中')
})

test('a remote child is marked and carries no state or report', () => {
  const far = shapeSnapshot(localTree, NOW)[0].members[3]
  assert.equal(far.remote, true)
  assert.equal(far.state, 'remote')
  assert.equal(far.reportText, '')
})

test('a blocked node shows its reason code and evidence', () => {
  const helper = shapeSnapshot(localTree, NOW)[0].members[1]
  assert.equal(helper.state, 'blocked')
  assert.equal(helper.stateLabel, '等待输入')
  assert.equal(helper.blockedCode, 'needs_approval')
  assert.equal(helper.blockedEvidence, 'waiting on a prompt')
  assert.equal(helper.reportText, '失败 3h 前')
})

test('missing optional fields do not throw and fall back to unknown', () => {
  const rooms = shapeSnapshot(sparseTree, NOW)
  const all = rooms.flatMap((r) => r.members)
  assert.equal(all.length, 3)
  assert.ok(all.every((m) => m.state === 'unknown' && m.unread === 0 && m.inFlight === 0))
  assert.deepEqual(rooms.map((r) => r.room), ['demo', 'noslash', '?'])
  assert.deepEqual(shapeSnapshot(null, NOW), [])
})

test('status_note and handoff text never reach the rows', () => {
  const json = JSON.stringify(shapeSnapshot(localTree, NOW))
  assert.ok(!json.includes('SECRET-BODY'))
  assert.ok(!json.includes('HANDOFF-BODY'))
})

test('board totals count own members only, local machine first', () => {
  const board = buildBoard(entries, { now: NOW, refreshedAt: NOW })
  assert.deepEqual(board.machines.map((m) => m.name), ['local', 'beta', 'epsilon', 'zeta'])
  // local: lead 2 + helper 1 (+ far remote 9 excluded) ; beta: 3 ; zeta: 0
  assert.equal(board.totals.unread, 6)
  assert.equal(board.totals.blocked, 1)
  assert.equal(board.totals.running, 2)
  assert.equal(board.totals.errors, 2)
  assert.equal(board.totals.machines, 4)
})

test('machine error: stale when a last good snapshot exists, plain error otherwise', () => {
  const board = buildBoard(entries, { now: NOW })
  const byName = Object.fromEntries(board.machines.map((m) => [m.name, m]))
  assert.equal(byName.epsilon.error, 'timed out')
  assert.equal(byName.epsilon.stale, false)
  assert.equal(byName.epsilon.rooms.length, 0)
  assert.equal(byName.zeta.stale, true)
  assert.equal(byName.local.stale, false)
})

test('a newer schema_version is flagged but still rendered', () => {
  const board = buildBoard([{ name: 'g', kind: 'remote', snapshot: newerTree, fetchedAt: NOW, error: null }], { now: NOW })
  assert.equal(board.newerSchema, true)
  assert.equal(board.machines[0].newerSchema, true)
  assert.equal(board.machines[0].rooms[0].members[0].alias, 'x')
})

test('status bar text and tone', () => {
  const bar = statusBarOf(buildBoard(entries, { now: NOW }))
  assert.equal(bar.text, 'DNS ● 6 未读 · 1 卡住')
  assert.equal(bar.tone, 'warning')
  assert.equal(statusBarOf(buildBoard([], { now: NOW })).tone, 'danger')
})

test('store keeps the last good snapshot and marks it stale on failure', () => {
  const store = createStore()
  store.record('local', 'local', { ok: true, snapshot: remoteTree }, 100)
  store.record('local', 'local', { ok: false, error: 'timed out' }, 200)
  const [e] = store.list()
  assert.equal(e.snapshot, remoteTree)
  assert.equal(e.fetchedAt, 100)
  assert.equal(e.error, 'timed out')
  store.record('local', 'local', { ok: true, snapshot: localTree }, 300)
  assert.equal(store.list()[0].error, null)
  store.record('beta', 'remote', { ok: true, snapshot: remoteTree }, 300)
  store.retainRemotes([])
  assert.deepEqual(store.list().map((x) => x.name), ['local'])
})
