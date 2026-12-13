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
