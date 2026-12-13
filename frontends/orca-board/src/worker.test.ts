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

// A throwaway stand-in for session-dns that prints one synthetic tree; the opener is mocked,
// so no orca or open command runs.
test('board.open resolves from the worker snapshot and runs only the planned command', async () => {
  const { mkdtempSync, writeFileSync, chmodSync, rmSync } = await import('node:fs')
  const { tmpdir } = await import('node:os')
  const { join } = await import('node:path')
  const dir = mkdtempSync(join(tmpdir(), 'orca-board-'))
  const u = '11111111-1111-1111-1111-111111111111'
  const tree = {
    schema_version: 1,
    host: 'alpha',
    roots: [
      { ref: 'demo/lead', native: `codex:${u}`, shown: 'orca term_abc123', children: [] },
      { ref: 'demo/cx', native: `codex:${u}`, shown: null, children: [] },
      { ref: 'demo/cl', native: 'claude:x', shown: null, children: [] }
    ]
  }
  const script = join(dir, 'session-dns')
  writeFileSync(script, `#!/bin/sh\ncat <<'EOF'\n${JSON.stringify(tree)}\nEOF\n`)
  chmodSync(script, 0o755)
  const ran: unknown[] = []
  main.opener.claudeSessions = () => new Map()
  main.opener.execute = async (plan) => {
    ran.push(plan)
    return { ok: true, message: 'ok' }
  }
  const host = mockHost({
    capabilities: ['settings:own'],
    settings: { command: script, includeMachines: false, refreshSeconds: 3600, codexHosts: 'beta=remote-ssh-discovered:example-host' }
  })
  const worker = await mountWorker(main, { host })
  try {
    const board = (await worker.request('board.refresh')) as { machines: { rooms: { members: { ref: string; openable: boolean }[] }[] }[] }
    assert.deepEqual(board.machines[0].rooms[0].members.map((m) => m.openable), [true, true, false])
    const open = (ref: string, extra: object = {}) => worker.request('board.open', { machine: 'local', kind: 'local', ref, occurrence: 0, ...extra }) as Promise<{ ok: boolean; message: string }>
    assert.equal((await open('demo/lead')).ok, true)
    assert.equal((await open('demo/cx')).ok, true)
    assert.deepEqual(ran, [{ kind: 'orca-terminal', handle: 'term_abc123' }, { kind: 'url', url: `codex://threads/${u}` }])
    const refused = await open('demo/cl')
    assert.equal(refused.ok, false)
    assert.match(refused.message, /Claude Code/)
    // Unknown ref, unknown machine, or an ID/URL smuggled in place of a ref: nothing runs.
    assert.equal((await open('nope/none')).ok, false)
    assert.equal((await open('demo/lead', { machine: 'other' })).ok, false)
    assert.equal((await open(`codex://threads/${u}`)).ok, false)
    assert.equal((await worker.request('board.open', {})) !== undefined, true)
    assert.equal(ran.length, 2)
    assert.deepEqual(worker.refusals, [])
  } finally {
    main.opener.execute = null
    main.opener.claudeSessions = null
    await worker.deactivate()
    rmSync(dir, { recursive: true, force: true })
  }
})
