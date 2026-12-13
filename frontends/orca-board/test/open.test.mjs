import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { buildClaudeUrl, buildCodexUrl, claudeDesktopSessions, discoveredCodexHosts, executePlan, findNode, parseCodexHosts, resolveExecutable, resolveOpen } from '../lib/open.mjs'
import { buildBoard } from '../lib/rows.mjs'

const U1 = '11111111-1111-1111-1111-111111111111'
const U2 = '22222222-2222-2222-2222-222222222222'
const local = { kind: 'local', name: 'local' }
const betaSection = { kind: 'remote', name: 'beta' }
const hosts = new Map([['beta', 'remote-ssh-discovered:example-host']])
const node = (over = {}) => ({ ref: 'demo/lead', native: `codex:${U1}`, shown: null, children: [], ...over })
const mac = { machine: local, codexHosts: hosts, platform: 'darwin' }

test('parseCodexHosts: commas and newlines, bad entries dropped', () => {
  const m = parseCodexHosts(' beta = remote-ssh-discovered:example-host ,gamma=h2\nbad name=x\ndelta=\n=x\nnoequals\nepsilon=has space\n')
  assert.deepEqual([...m], [['beta', 'remote-ssh-discovered:example-host'], ['gamma', 'h2']])
  assert.equal(parseCodexHosts(undefined).size, 0)
})

test('buildCodexUrl encodes the host id and rejects bad input', () => {
  assert.equal(buildCodexUrl(U1), `codex://threads/${U1}`)
  assert.equal(buildCodexUrl(U1, 'remote-ssh-discovered:example-host'), `codex://threads/${U1}?hostId=remote-ssh-discovered%3Aexample-host`)
  assert.equal(buildCodexUrl('not-a-uuid'), null)
  assert.equal(buildCodexUrl(`${U1}/../x`), null)
  assert.equal(buildCodexUrl(U1, 'a&b=c'), null)
  assert.equal(buildCodexUrl(U1, '../x'), null)
  assert.equal(buildCodexUrl(U1, ''), null)
})

test('1. a local member shown in an Orca terminal switches to that terminal', () => {
  assert.deepEqual(resolveOpen(node({ shown: 'orca term_abc123' }), mac), { kind: 'orca-terminal', handle: 'term_abc123' })
  // Orca wins over the Codex link, and works for any harness and platform.
  assert.deepEqual(resolveOpen(node({ native: 'claude:x', shown: 'orca term_1' }), { ...mac, platform: 'linux' }), { kind: 'orca-terminal', handle: 'term_1' })
})

test('1. a bad terminal handle is refused, not passed on', () => {
  for (const bad of ['orca ', 'orca --help', 'orca a b', 'orca $(x)', 'orca a;b', 'orca ../x', 'orca ' + 'a'.repeat(65)]) {
    const plan = resolveOpen(node({ shown: bad }), mac)
    assert.equal(plan.kind, 'none', bad)
    assert.match(plan.reason, /终端句柄/)
  }
})

test('shown in Orca on a remote machine is not a local terminal', () => {
  const plan = resolveOpen(node({ shown: 'orca term_abc123', native: 'claude:x', host: 'beta' }), { ...mac, machine: betaSection })
  assert.equal(plan.kind, 'none')
})

test('2. a local Codex member opens its thread without a host id', () => {
  assert.deepEqual(resolveOpen(node(), mac), { kind: 'url', url: `codex://threads/${U1}` })
  // shown on another front-end does not stop the Codex link
  assert.equal(resolveOpen(node({ shown: 'herdr p1' }), mac).kind, 'url')
})

test('2. a bad UUID gives no link', () => {
  for (const native of ['codex:abc', 'codex:', 'codex', `codex:${U1}x`, `codex:${U1}/../..`, 'codex:11111111-1111-1111-1111-11111111111g']) {
    assert.equal(resolveOpen(node({ native }), mac).kind, 'none', native)
  }
})

test('2. outside macOS there is no Codex link', () => {
  const plan = resolveOpen(node(), { ...mac, platform: 'linux' })
  assert.equal(plan.kind, 'none')
  assert.match(plan.reason, /macOS/)
})

test('2. a row of a remote machine section needs that machine\'s host id', () => {
  const remoteNode = node({ ref: 'demo/far', host: 'beta' })
  assert.deepEqual(resolveOpen(remoteNode, { ...mac, machine: betaSection }), {
    kind: 'url',
    url: `codex://threads/${U1}?hostId=remote-ssh-discovered%3Aexample-host`
  })
  const missing = resolveOpen(remoteNode, { ...mac, machine: betaSection, codexHosts: new Map() })
  assert.equal(missing.kind, 'none')
  assert.match(missing.reason, /codexHosts/)
  assert.match(missing.reason, /beta/)
})

test('2. a remote row under a local parent uses the machine named in its ref', () => {
  const far = node({ ref: 'beta:demo/far', native: `beta:codex:${U2}`, remote: true })
  assert.deepEqual(resolveOpen(far, mac), { kind: 'url', url: `codex://threads/${U2}?hostId=remote-ssh-discovered%3Aexample-host` })
  const other = node({ ref: 'gamma:demo/far', native: `gamma:codex:${U2}`, remote: true })
  const plan = resolveOpen(other, mac)
  assert.equal(plan.kind, 'none')
  assert.match(plan.reason, /gamma/)
  // A remote row never uses a terminal, even if it carries a `shown`.
  assert.equal(resolveOpen({ ...far, shown: 'orca term_1' }, mac).kind, 'url')
  // Native that does not carry the same machine prefix is not trusted.
  assert.equal(resolveOpen({ ...far, native: `codex:${U2}` }, mac).kind, 'none')
})

test('a host id in the settings is always percent-encoded', () => {
  const m = parseCodexHosts('beta=a:b.c-d_e')
  const plan = resolveOpen(node(), { ...mac, machine: betaSection, codexHosts: m })
  assert.equal(plan.url, `codex://threads/${U1}?hostId=${encodeURIComponent('a:b.c-d_e')}`)
})

test('3. everything else gives a short Chinese reason', () => {
  assert.match(resolveOpen(node({ native: 'claude:x' }), mac).reason, /Claude Code/)
  assert.match(resolveOpen(node({ native: `claude:${U1}` }), mac).reason, /桌面应用里没有/)
  assert.match(resolveOpen(node({ native: `claude:${U1}`, shown: 'herdr p1' }), mac).reason, /herdr/)
  assert.match(resolveOpen(node({ native: 'agy:x', shown: 'herdr p1' }), mac).reason, /herdr/)
  for (const h of ['agy', 'dsh', 'kimi', 'other']) {
    const plan = resolveOpen(node({ native: `${h}:x` }), mac)
    assert.equal(plan.kind, 'none')
    assert.match(plan.reason, /暂时没有/)
  }
  assert.equal(resolveOpen(node({ native: undefined }), mac).kind, 'none')
  assert.equal(resolveOpen(null, mac).kind, 'none')
  // A remote row of a non-Codex harness
  assert.equal(resolveOpen(node({ ref: 'beta:a/b', native: 'beta:claude:x', remote: true }), mac).kind, 'none')
})

test('findNode picks the n-th node with a ref in tree order', () => {
  const snap = {
    roots: [
      node({ ref: 'a/one', children: [node({ ref: 'beta:a/x', remote: true }), node({ ref: 'a/two', children: [node({ ref: 'beta:a/x', remote: true, native: 'second' })] })] })
    ]
  }
  assert.equal(findNode(snap, 'a/two').ref, 'a/two')
  assert.equal(findNode(snap, 'beta:a/x', 1).native, 'second')
  assert.equal(findNode(snap, 'beta:a/x', 2), null)
  assert.equal(findNode(snap, 'nope'), null)
  assert.equal(findNode(null, 'a/one'), null)
})

test('resolveExecutable prefers ~/.local/bin, then PATH, then the bare name', () => {
  const has = (set) => (p) => set.includes(p)
  assert.equal(resolveExecutable('orca', { env: { HOME: '/h', PATH: '/p' }, isExecutable: has(['/h/.local/bin/orca', '/p/orca']) }), '/h/.local/bin/orca')
  assert.equal(resolveExecutable('orca', { env: { HOME: '/h', PATH: '/p' }, isExecutable: has(['/p/orca']) }), '/p/orca')
  assert.equal(resolveExecutable('orca', { env: { HOME: '/h', PATH: '' }, isExecutable: () => false }), 'orca')
})

function fakeExec(outcome = {}) {
  const calls = []
  const execFile = (cmd, args, opts, cb) => {
    calls.push({ cmd, args, opts })
    cb(outcome.err || null, '', outcome.stderr || '')
  }
  return { calls, execFile }
}

test('executePlan: orca terminal switch through execFile, with a timeout', async () => {
  const { calls, execFile } = fakeExec()
  const res = await executePlan({ kind: 'orca-terminal', handle: 'term_abc123' }, { execFile, env: {}, resolveExe: () => '/bin/orca' })
  assert.equal(res.ok, true)
  assert.deepEqual(calls.map((c) => [c.cmd, c.args]), [['/bin/orca', ['terminal', 'switch', '--terminal', 'term_abc123']]])
  assert.ok(calls[0].opts.timeout > 0)
})

test('executePlan: open with the absolute macOS path', async () => {
  const { calls, execFile } = fakeExec()
  const url = `codex://threads/${U1}?hostId=h%3Ax`
  const res = await executePlan({ kind: 'url', url }, { execFile, env: {} })
  assert.equal(res.ok, true)
  assert.deepEqual(calls.map((c) => [c.cmd, c.args]), [['/usr/bin/open', [url]]])
})

test('executePlan: refuses anything that is not one of the two plans, runs nothing', async () => {
  const { calls, execFile } = fakeExec()
  for (const plan of [
    { kind: 'url', url: 'https://example.com/' },
    { kind: 'url', url: `codex://threads/${U1}?hostId=a&b=c` },
    { kind: 'url', url: `codex://other/${U1}` },
    { kind: 'orca-terminal', handle: '--help' },
    { kind: 'orca-terminal', handle: 'a b' },
    { kind: 'none', reason: '原因' },
    { kind: 'shell', cmd: 'ls' },
    null
  ]) {
    const res = await executePlan(plan, { execFile, env: {} })
    assert.equal(res.ok, false)
  }
  assert.equal(calls.length, 0)
})

test('executePlan: failures become short messages', async () => {
  const enoent = fakeExec({ err: Object.assign(new Error('x'), { code: 'ENOENT' }) })
  assert.match((await executePlan({ kind: 'orca-terminal', handle: 't1' }, { execFile: enoent.execFile, env: {} })).message, /找不到命令/)
  const killed = fakeExec({ err: Object.assign(new Error('x'), { killed: true }) })
  assert.match((await executePlan({ kind: 'orca-terminal', handle: 't1' }, { execFile: killed.execFile, env: {} })).message, /超时/)
  const failed = fakeExec({ err: Object.assign(new Error('x'), { code: 1 }), stderr: '\nno such terminal\n' })
  const res = await executePlan({ kind: 'url', url: `codex://threads/${U1}` }, { execFile: failed.execFile, env: {} })
  assert.equal(res.ok, false)
  assert.match(res.message, /no such terminal/)
  const throwing = await executePlan({ kind: 'orca-terminal', handle: 't1' }, { execFile: () => { throw new Error('boom') }, env: {} })
  assert.equal(throwing.ok, false)
})

test('rows carry the openable hint and occurrence, computed with the same rules', () => {
  const snap = (host, roots) => ({ schema_version: 1, host, roots })
  const local = snap('alpha', [
    node({
      ref: 'demo/lead',
      shown: 'orca term_1',
      children: [
        node({ ref: 'demo/cx', native: `codex:${U1}` }),
        node({ ref: 'demo/cl', native: 'claude:x' }),
        node({ ref: 'beta:demo/far', native: `beta:codex:${U2}`, remote: true }),
        node({ ref: 'gamma:demo/far', native: `gamma:codex:${U2}`, remote: true }),
        node({ ref: 'beta:demo/far', native: `beta:codex:${U2}`, remote: true })
      ]
    })
  ])
  const remote = snap('beta', [node({ ref: 'demo/far' }), node({ ref: 'demo/cl', native: 'claude:y' })])
  const entries = [
    { name: 'local', kind: 'local', snapshot: local, fetchedAt: 1, error: null },
    { name: 'beta', kind: 'remote', snapshot: remote, fetchedAt: 1, error: null }
  ]
  const board = buildBoard(entries, { codexHosts: hosts, platform: 'darwin' })
  const rowsOf = (name) => board.machines.find((m) => m.name === name).rooms.flatMap((r) => r.members)
  assert.deepEqual(rowsOf('local').map((r) => [r.alias, r.openable, r.occurrence]), [
    ['lead', true, 0],
    ['cx', true, 0],
    ['cl', false, 0],
    ['beta:demo/far', true, 0],
    ['gamma:demo/far', false, 0],
    ['beta:demo/far', true, 1]
  ])
  assert.deepEqual(rowsOf('beta').map((r) => [r.alias, r.openable]), [['far', true], ['cl', false]])
  // The same rows agree with resolveOpen, and findNode finds the row's own node by occurrence.
  for (const m of board.machines) {
    const snapshot = entries.find((e) => e.name === m.name).snapshot
    for (const row of m.rooms.flatMap((r) => r.members)) {
      const n = findNode(snapshot, row.ref, row.occurrence)
      assert.ok(n)
      assert.equal(resolveOpen(n, { machine: { kind: m.kind, name: m.name }, codexHosts: hosts, platform: 'darwin' }).kind !== 'none', row.openable)
    }
  }
  // No host ids configured: the remote rows stop looking openable.
  const bare = buildBoard(entries, { platform: 'darwin' })
  assert.equal(bare.machines.find((m) => m.name === 'beta').rooms[0].members[0].openable, false)
  assert.equal(buildBoard(entries, { platform: 'linux' }).machines[0].rooms[0].members[1].openable, false)
})

test('discoveredCodexHosts: a machine with a plain SSH destination gets the discovered host id', () => {
  const hosts = discoveredCodexHosts([
    { name: 'beta', ssh: 'beta-box' },
    { name: 'gamma', ssh: 'user@gamma' },
    { name: '-bad', ssh: 'x' },
    { name: 'delta' },
    null
  ])
  assert.deepEqual([...hosts], [['beta', 'remote-ssh-discovered:beta-box']])
  assert.equal(discoveredCodexHosts(undefined).size, 0)
})

const L1 = 'local_aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
const L2 = 'local_bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
const L3 = 'local_cccccccc-cccc-cccc-cccc-cccccccccccc'

test('buildClaudeUrl: only from a desktop session id', () => {
  assert.equal(buildClaudeUrl(L1), `claude://claude.ai/epitaxy/${L1}`)
  for (const bad of [U1, `local_${U1}/x`, `${L1}?a=b`, 'local_', '', null, undefined, 7]) assert.equal(buildClaudeUrl(bad), null)
})

test('claudeDesktopSessions: maps Claude Code ids to desktop ids, read-only and forgiving', () => {
  const root = mkdtempSync(join(tmpdir(), 'board-claude-'))
  try {
    const dir = join(root, 'acct', 'org')
    mkdirSync(dir, { recursive: true })
    const put = (name, data) => writeFileSync(join(dir, name), typeof data === 'string' ? data : JSON.stringify(data))
    // L1 runs U1 now and ran U2 before; L2 runs U2 now; L3 is archived and also claims U1 as current, more recently.
    put(`${L1}.json`, { cliSessionId: U1, priorCliSessionIds: [U2, 'not-an-id', 5], lastActivityAt: 100, isArchived: false })
    put(`${L2}.json`, { cliSessionId: U2.toUpperCase(), lastActivityAt: '1970-01-01T00:00:00.050Z' })
    put(`${L3}.json`, { cliSessionId: U1, lastActivityAt: 900, isArchived: true })
    put('local_broken.json', '{')
    put(`${L3.replace('c', 'd')}.json`, 'not json')
    put('notes.json', { cliSessionId: U1 })
    writeFileSync(join(root, 'acct', 'stray-file'), 'x')
    const found = claudeDesktopSessions({ platform: 'darwin', root })
    assert.deepEqual([...found].sort(), [[U1, L1], [U2, L2]])
    assert.equal(claudeDesktopSessions({ platform: 'linux', root }).size, 0)
    assert.equal(claudeDesktopSessions({ platform: 'darwin', root: join(root, 'missing') }).size, 0)
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})

test('3. a local Claude Code session the desktop app shows opens with the app link', () => {
  const claudeSessions = new Map([[U1, L1]])
  const ctx = { ...mac, claudeSessions }
  assert.deepEqual(resolveOpen(node({ native: `claude:${U1}` }), ctx), { kind: 'url', url: `claude://claude.ai/epitaxy/${L1}` })
  assert.deepEqual(resolveOpen(node({ native: `claude:${U1.toUpperCase()}` }), ctx).kind, 'url')
  // An Orca terminal still wins, another platform has no opener, another machine's session has no link.
  assert.equal(resolveOpen(node({ native: `claude:${U1}`, shown: 'orca term_1' }), ctx).kind, 'orca-terminal')
  assert.match(resolveOpen(node({ native: `claude:${U1}` }), { ...ctx, platform: 'linux' }).reason, /macOS/)
  assert.equal(resolveOpen(node({ native: `claude:${U1}` }), { ...ctx, machine: betaSection }).kind, 'none')
  assert.equal(resolveOpen(node({ ref: 'beta:a/b', native: `beta:claude:${U1}`, remote: true }), ctx).kind, 'none')
  assert.equal(resolveOpen(node({ native: `claude:${U2}` }), ctx).kind, 'none')
  // A map entry that is not a desktop id never becomes a URL.
  assert.equal(resolveOpen(node({ native: `claude:${U1}` }), { ...mac, claudeSessions: new Map([[U1, 'x; rm -rf /']]) }).kind, 'none')
  const entries = [{ name: 'local', kind: 'local', snapshot: { schema_version: 1, host: 'alpha', roots: [node({ ref: 'demo/cl', native: `claude:${U1}` })] }, fetchedAt: 1, error: null }]
  assert.equal(buildBoard(entries, { claudeSessions, platform: 'darwin' }).machines[0].rooms[0].members[0].openable, true)
  assert.equal(buildBoard(entries, { platform: 'darwin' }).machines[0].rooms[0].members[0].openable, false)
})

test('executePlan: a Claude link runs open, look-alikes run nothing', async () => {
  const { calls, execFile } = fakeExec()
  const url = `claude://claude.ai/epitaxy/${L1}`
  const res = await executePlan({ kind: 'url', url }, { execFile, env: {} })
  assert.equal(res.ok, true)
  assert.match(res.message, /Claude/)
  assert.deepEqual(calls.map((c) => [c.cmd, c.args]), [['/usr/bin/open', [url]]])
  for (const bad of [`claude://claude.ai/epitaxy/${L1}?x=1`, `claude://example.com/epitaxy/${L1}`, `claude://claude.ai/other/${L1}`, `claude://claude.ai/epitaxy/${U1}`]) {
    assert.equal((await executePlan({ kind: 'url', url: bad }, { execFile, env: {} })).ok, false)
  }
  assert.equal(calls.length, 1)
})
