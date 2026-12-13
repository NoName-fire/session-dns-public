// Synthetic fixtures only: rooms like `demo`, hosts like `alpha`. Nothing here comes from real data.

export const NOW = Date.parse('2030-01-01T12:00:00.000Z')

const node = (ref, over = {}) => ({
  ref,
  native: 'codex:11111111-1111-1111-1111-111111111111',
  role: 'worker',
  status_note: 'SECRET-BODY-MUST-NOT-RENDER',
  unread: 0,
  shown: null,
  last_dispatch: null,
  id: 'codex:11111111-1111-1111-1111-111111111111',
  host: 'alpha',
  parent: null,
  in_flight: [],
  last_report: null,
  children: [],
  state: 'live:idle',
  blocked: null,
  ...over
})

export const localTree = {
  schema_version: 1,
  host: 'alpha',
  generated_at: '2030-01-01T11:59:50.000Z',
  roots: [
    node('demo/lead', {
      role: 'lead',
      state: 'live:running',
      unread: 2,
      in_flight: [
        { dispatch_id: 'd1', idempotency_key: 'k1', kind: 'task', from: 'demo/other', stage: 'read', age_seconds: 45 },
        { dispatch_id: 'd2', idempotency_key: 'k2', kind: 'question', from: 'demo/other', stage: 'queued', age_seconds: 720 }
      ],
      last_report: { id: 'r1', kind: 'done', at: '2030-01-01T11:48:00.000Z', handoff: 'HANDOFF-BODY' },
      children: [
        node('demo/helper', {
          native: 'claude:22222222-2222-2222-2222-222222222222',
          parent: 'demo/lead',
          state: 'live:blocked',
          unread: 1,
          blocked: { reason_code: 'needs_approval', evidence: 'waiting on a prompt', observed_at: '2030-01-01T11:59:00.000Z' },
          last_report: { id: 'r2', kind: 'failed', at: '2030-01-01T09:00:00.000Z', handoff: 'x' },
          children: [node('demo/leaf', { parent: 'demo/helper', state: 'offline' })]
        }),
        { ref: 'beta:demo/far', native: 'beta:codex:33333333-3333-3333-3333-333333333333', remote: true, unread: 9, last_dispatch: null, children: [] }
      ]
    }),
    node('solo/one', { state: 'live:loaded', unread: 0 })
  ]
}

export const remoteTree = {
  schema_version: 1,
  host: 'beta',
  generated_at: '2030-01-01T11:59:40.000Z',
  roots: [
    node('demo/far', { host: 'beta', state: 'live:running', unread: 3, in_flight: [{ kind: 'task', stage: 'stored', age_seconds: 4000 }] })
  ]
}

export const newerTree = { schema_version: 2, host: 'gamma', generated_at: '2030-01-01T11:59:00.000Z', roots: [node('demo/x', { host: 'gamma', future_field: true })] }

export const sparseTree = { schema_version: 1, host: 'delta', roots: [{ ref: 'demo/bare' }, { ref: 'noslash' }, {}] }

export const entries = [
  { name: 'beta', kind: 'remote', snapshot: remoteTree, fetchedAt: NOW - 30_000, error: null },
  { name: 'local', kind: 'local', snapshot: localTree, fetchedAt: NOW - 5_000, error: null },
  { name: 'epsilon', kind: 'remote', snapshot: null, fetchedAt: null, error: 'timed out' },
  { name: 'zeta', kind: 'remote', snapshot: newerTree, fetchedAt: NOW - 60_000, error: 'exit 1: ssh failed' }
]
