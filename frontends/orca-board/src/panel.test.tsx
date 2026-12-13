import { assert, mockHost, mount, test } from 'orca/testing'
import * as panel from './panel'
// @ts-ignore plain ESM fixtures
import { entries, NOW } from '../test/fixtures.mjs'
// @ts-ignore
import { buildBoard } from '../lib/rows.mjs'

const board = buildBoard(entries, { now: NOW, refreshedAt: NOW })

test('draws totals, machines, rooms and rows; refresh asks the worker', async () => {
  let refreshed = 0
  const host = mockHost({
    requests: {
      'board.get': () => board,
      'board.refresh': () => {
        refreshed += 1
        return board
      }
    }
  })
  const view = await mount(panel, { host })
  const tables = view.findAll({ type: 'Table' })
  assert.ok(tables.length >= 3)
  assert.equal(view.rowsOf({ type: 'Table', label: 'local / demo' }).length, 4)
  assert.ok(view.find({ text: '未读 6' }))
  assert.ok(view.find({ text: '卡住 1' }))
  await view.press({ label: '刷新' })
  assert.equal(refreshed, 1)
  assert.ok(!JSON.stringify(view.tree()).includes('SECRET-BODY'))
  assert.deepEqual(view.errors, [])
  assert.deepEqual(view.refusals, [])
  await view.unmount()
})

test('shows a request failure instead of throwing', async () => {
  const host = mockHost({ requests: { 'board.get': () => { throw new Error('worker down') } } })
  const view = await mount(panel, { host })
  assert.ok(view.find({ text: '读取失败: worker down' }) || JSON.stringify(view.tree()).includes('worker down'))
  await view.unmount()
})

test('Enter or double click on a row asks the worker to open it, by machine name and ref only', async () => {
  const asked: unknown[] = []
  let reply = { ok: true, message: '已请求 Codex 打开该会话' }
  const host = mockHost({
    requests: {
      'board.get': () => board,
      'board.open': (input: unknown) => {
        asked.push(input)
        return reply
      }
    }
  })
  const view = await mount(panel, { host })
  const table = { type: 'Table', label: 'local / demo' } as const
  assert.ok(view.find({ text: /带 › 的成员/ }))
  // The lead row shows the openable mark, the unreachable remote row does not.
  const text = JSON.stringify(view.tree())
  assert.ok(text.includes('lead ›'))
  assert.ok(!text.includes('beta:demo/far ›'))
  await view.activateRow(table, 'local/demo/0')
  assert.deepEqual(asked, [{ machine: 'local', kind: 'local', ref: 'demo/lead', occurrence: 0 }])
  assert.ok(view.find({ text: /打开 lead: 已请求 Codex/ }))
  reply = { ok: false, message: '这类会话暂时没有可打开的链接' }
  await view.activateRow(table, 'local/demo/3')
  assert.deepEqual(asked[1], { machine: 'local', kind: 'local', ref: 'beta:demo/far', occurrence: 0 })
  assert.ok(view.find({ text: /未打开 beta:demo\/far: 这类会话/ }))
  assert.deepEqual(Object.keys(asked[1] as object).sort(), ['kind', 'machine', 'occurrence', 'ref'])
  assert.deepEqual(view.errors, [])
  await view.unmount()
})
