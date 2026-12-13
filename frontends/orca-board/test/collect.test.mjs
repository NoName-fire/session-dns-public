import { test } from 'node:test'
import assert from 'node:assert/strict'
import { childEnv, collectLocal, collectRemotes, createCollector, resolveCommand } from '../lib/collect.mjs'
import { createStore } from '../lib/store.mjs'
import { localTree, remoteTree } from './fixtures.mjs'

/** A fake execFile: routes on the argv, records every call. */
function fake(routes) {
  const calls = []
  const execFile = (cmd, args, opts, cb) => {
    calls.push({ cmd, args, opts })
    const key = args.join(' ')
    const hit = routes[key]
    queueMicrotask(() => {
      if (!hit) return cb(Object.assign(new Error('no route'), { code: 2 }), '', 'no route: ' + key)
      if (hit instanceof Error) return cb(hit, '', hit.stderr || '')
      cb(null, typeof hit === 'string' ? hit : JSON.stringify(hit), '')
    })
  }
  return { execFile, calls }
}

test('resolveCommand: setting, then ~/.local/bin, then PATH, then bare name', () => {
  assert.equal(resolveCommand({ setting: ' /x/sd ' }), '/x/sd')
  const home = '/home/demo'
  const only = (p) => (path) => path === p
  assert.equal(resolveCommand({ env: { HOME: home, PATH: '/a:/b' }, isExecutable: only('/home/demo/.local/bin/session-dns') }), '/home/demo/.local/bin/session-dns')
  assert.equal(resolveCommand({ env: { HOME: home, PATH: '/a:/b' }, isExecutable: only('/b/session-dns') }), '/b/session-dns')
  assert.equal(resolveCommand({ env: { HOME: home, PATH: '/a' }, isExecutable: () => false }), 'session-dns')
})

test('childEnv appends the usual bin dirs once', () => {
  const path = childEnv({ PATH: '/usr/bin', HOME: '/home/demo' }).PATH.split(':')
  assert.ok(path.includes('/home/demo/.local/bin') && path.includes('/opt/homebrew/bin'))
  assert.equal(path.filter((p) => p === '/usr/bin').length, 1)
})

test('collectLocal runs argv without a shell, 30 s timeout, 8 MB buffer', async () => {
  const { execFile, calls } = fake({ 'tree --json --live': localTree })
  const res = await collectLocal({ command: 'sd', execFile })
  assert.equal(res.ok, true)
  assert.equal(calls[0].cmd, 'sd')
  assert.deepEqual(calls[0].args, ['tree', '--json', '--live'])
  assert.equal(calls[0].opts.timeout, 30_000)
  assert.equal(calls[0].opts.maxBuffer, 8 * 1024 * 1024)
  assert.equal(calls[0].opts.shell, undefined)
})

test('collectLocal reports bad JSON and wrong shape as errors', async () => {
  assert.equal((await collectLocal({ command: 'sd', execFile: fake({ 'tree --json --live': 'nope' }).execFile })).error, 'invalid JSON from session-dns')
  assert.equal((await collectLocal({ command: 'sd', execFile: fake({ 'tree --json --live': { roots: 1 } }).execFile })).error, 'unexpected snapshot shape')
})

test('collectRemotes: one failing machine does not block the others', async () => {
  const { execFile, calls } = fake({
    'machine list --json': { machines: [{ name: 'beta', ssh: 'beta-box' }, { name: 'epsilon' }, { name: '-bad' }, { name: 'beta' }] },
    'on beta -- tree --json --live': remoteTree
  })
  const res = await collectRemotes({ command: 'sd', execFile })
  assert.equal(res.ok, true)
  assert.deepEqual(res.machines.map((m) => [m.name, m.ok]), [['beta', true], ['epsilon', false]])
  assert.match(res.machines[1].error, /^exit 2/)
  assert.equal(calls.find((c) => c.args[0] === 'on').opts.timeout, 25_000)
})

test('collectRemotes: a failing machine list is one error', async () => {
  const res = await collectRemotes({ command: 'sd', execFile: fake({}).execFile })
  assert.equal(res.ok, false)
  assert.match(res.error, /^machine list: /)
})

test('collector never overlaps itself and keeps the last good snapshot', async () => {
  const store = createStore()
  let release
  let started = 0
  const execFile = (cmd, args, opts, cb) => {
    started += 1
    if (started === 1) release = () => cb(null, JSON.stringify(localTree), '')
    else cb(Object.assign(new Error('boom'), { code: 1 }), '', 'boom')
  }
  const changes = []
  const c = createCollector({ store, getSettings: () => ({ includeMachines: false }), onChange: () => changes.push(1), execFile })
  const a = c.refreshLocal()
  const b = c.refreshLocal()
  assert.equal(a, b)
  await new Promise((r) => setImmediate(r))
  release()
  await a
  assert.equal(started, 1)
  await c.refreshLocal()
  const [e] = store.list()
  assert.equal(e.error, 'exit 1: boom')
  assert.deepEqual(e.snapshot, localTree)
  assert.equal(changes.length, 2)
})

test('includeMachines=false skips machine list entirely', async () => {
  const { execFile, calls } = fake({})
  const store = createStore()
  store.record('beta', 'remote', { ok: true, snapshot: remoteTree })
  const c = createCollector({ store, getSettings: () => ({ includeMachines: false }), onChange() {}, execFile })
  await c.refreshRemote()
  assert.equal(calls.length, 0)
  assert.equal(store.list().length, 0)
})
