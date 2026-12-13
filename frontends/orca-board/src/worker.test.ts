// Offline: the CLI path points nowhere, so no real session-dns ever runs.
import { assert, mockHost, mountWorker, test } from 'orca/testing'
import * as main from './worker'

test('serves an empty-but-valid board and reports the failure in the status bar', async () => {
  const host = mockHost({
    capabilities: ['settings:own'],
    settings: { command: '/nonexistent/session-dns', includeMachines: false, refreshSeconds: 3600 }
  })
  const worker = await mountWorker(main, { host })
  const board = (await worker.request('board.refresh')) as { machines: { name: string; error: string | null }[] }
  assert.equal(board.machines.length, 1)
  assert.equal(board.machines[0].name, 'local')
  assert.equal(board.machines[0].error, 'session-dns not found')
  assert.ok(worker.posts.some((p) => p.event === 'board.updated'))
  const bar = host.callsOf('statusBar.update')
  assert.ok(bar.length > 0)
  assert.deepEqual(worker.refusals, [])
  await worker.deactivate()
})
