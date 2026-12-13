// Board: the worker shapes the data, this panel only draws it. Actions: refresh, and opening a
// member's session (Enter or double click on a row; the panel sends only machine name and ref).
import {
  atom,
  Badge,
  Callout,
  Collapsible,
  Heading,
  IconButton,
  plugin,
  read,
  RelativeTime,
  Row,
  set,
  Stack,
  Table,
  Text,
  type PanelContext,
  type TableColumn,
  type TableRow
} from 'orca'
import type { Board, BoardMachine, BoardRoom, BoardRow, OpenResult } from './protocol'

const board = atom<Board | null>(null)
const failure = atom<string | null>(null)
const refreshing = atom(false)
const notice = atom<{ ok: boolean; text: string } | null>(null)
let noticeTimer: ReturnType<typeof setTimeout> | null = null

function showNotice(next: { ok: boolean; text: string }): void {
  if (noticeTimer) clearTimeout(noticeTimer)
  set(notice, next)
  noticeTimer = setTimeout(() => set(notice, null), 6000)
}

const COLUMNS: TableColumn[] = [
  { key: 'member', label: '成员', minWidth: 'md' },
  { key: 'harness', label: '宿主', width: 'xs' },
  { key: 'role', label: '角色', hideBelow: 'md' },
  { key: 'state', label: '状态', minWidth: 'sm' },
  { key: 'unread', label: '未读', align: 'end', width: 'xs' },
  { key: 'flight', label: '进行中', minWidth: 'sm' },
  { key: 'blocked', label: '卡住', minWidth: 'sm' },
  { key: 'report', label: '最近汇报', hideBelow: 'sm' }
]

const STATE_MARK: Record<string, string> = {
  running: '▶',
  idle: '○',
  blocked: '⏸',
  offline: '✕',
  unknown: '?',
  remote: '↗'
}

function memberCell(row: BoardRow): string {
  const indent = row.depth > 0 ? `${'  '.repeat(row.depth - 1)}└ ` : ''
  // A trailing mark tells which rows Enter or a double click can open.
  return `${indent}${row.alias}${row.openable ? ' ›' : ''}`
}

async function openMember(machine: BoardMachine, row: BoardRow): Promise<void> {
  try {
    const res: OpenResult = await plugin.request(
      'board.open',
      { machine: machine.name, kind: machine.kind, ref: row.ref, occurrence: row.occurrence },
      { timeoutMs: 20_000 }
    )
    showNotice({ ok: res.ok, text: res.ok ? `打开 ${row.alias}: ${res.message}` : `未打开 ${row.alias}: ${res.message}` })
  } catch (err) {
    showNotice({ ok: false, text: `未打开 ${row.alias}: ${(err as Error).message || '请求失败'}` })
  }
}

function toRow(machine: string, room: string, row: BoardRow, index: number): TableRow {
  const flight = row.inFlight > 0 ? `${row.inFlight} · ${row.oldestAge || '-'}` : '-'
  return {
    key: `${machine}/${room}/${index}`,
    cells: {
      member: memberCell(row),
      harness: row.remote ? '' : row.harness || '-',
      role: row.role,
      state: `${STATE_MARK[row.state] ?? '?'} ${row.stateLabel}`,
      unread: row.unread > 0 ? row.unread : '-',
      flight,
      blocked: row.blockedCode || '-',
      report: row.remote ? '' : row.reportText || '-'
    }
  }
}

async function load(refresh: boolean): Promise<void> {
  set(refreshing, true)
  try {
    const next = refresh ? await plugin.request('board.refresh', undefined, { timeoutMs: 90_000 }) : await plugin.request('board.get')
    set(board, next)
    set(failure, null)
  } catch (err) {
    set(failure, (err as Error).message || 'request failed')
  } finally {
    set(refreshing, false)
  }
}

export function setup(ctx: PanelContext): void {
  ctx.subscriptions.push(plugin.on('board.updated', (next) => set(board, next)))
  ctx.subscriptions.push({
    dispose: () => {
      if (noticeTimer) clearTimeout(noticeTimer)
      noticeTimer = null
    }
  })
  void load(false)
}

function Room({ machine, room }: { machine: BoardMachine; room: BoardRoom }) {
  const blockedRows = room.members.filter((m) => m.blockedCode && m.blockedEvidence)
  return (
    <Stack gap="xs">
      <Row gap="xs" align="center">
        <Text weight="semibold">{room.room}</Text>
        <Text muted size="xs">
          {room.members.filter((m) => !m.remote).length} 个成员
        </Text>
      </Row>
      <Table
        label={`${machine.name} / ${room.room}`}
        columns={COLUMNS}
        rows={room.members.map((m, i) => toRow(machine.name, room.room, m, i))}
        onRowAction={({ key }) => {
          const row = room.members.find((m, i) => `${machine.name}/${room.room}/${i}` === key)
          if (row) void openMember(machine, row)
        }}
        emptyText="没有成员"
      />
      {blockedRows.length > 0 ? (
        <Collapsible title={`卡住详情 (${blockedRows.length})`}>
          <Stack gap="xs">
            {blockedRows.map((m) => (
              <Text key={m.ref} muted size="xs">
                {m.alias} · {m.blockedCode}: {m.blockedEvidence.slice(0, 160)}
              </Text>
            ))}
          </Stack>
        </Collapsible>
      ) : null}
    </Stack>
  )
}

function Machine({ machine }: { machine: BoardMachine }) {
  return (
    <Stack gap="sm">
      <Row gap="xs" align="center" wrap>
        <Heading level={3}>{machine.name}</Heading>
        {machine.host && machine.host !== machine.name ? (
          <Text muted size="xs">
            {machine.host}
          </Text>
        ) : null}
        {machine.kind === 'local' ? <Badge>本机</Badge> : null}
        {machine.stale ? <Badge tone="warning">旧数据</Badge> : null}
      </Row>
      {machine.error ? (
        <Callout tone={machine.stale ? 'warning' : 'danger'} icon="warning">
          <Text size="xs">
            {machine.stale ? '最近一次刷新失败，显示的是上次成功的快照。' : '无法读取这台机器。'} {machine.error}
          </Text>
          {machine.fetchedAt ? (
            <Text size="xs" muted>
              上次成功: <RelativeTime at={machine.fetchedAt} format="short" />
            </Text>
          ) : null}
        </Callout>
      ) : null}
      {machine.newerSchema ? (
        <Callout tone="neutral" icon="info">
          <Text size="xs">快照格式比本插件新，只显示能识别的字段。</Text>
        </Callout>
      ) : null}
      {machine.rooms.map((room) => (
        <Room key={room.room} machine={machine} room={room} />
      ))}
      {!machine.error && machine.rooms.length === 0 ? (
        <Text muted size="xs">
          没有房间。
        </Text>
      ) : null}
    </Stack>
  )
}

export default function Panel() {
  const data = read(board)
  const err = read(failure)
  const busy = read(refreshing)
  const note = read(notice)
  return (
    <Stack gap="md">
      <Row justify="between" align="center">
        <Heading>session-dns board</Heading>
        <IconButton
          icon="refresh"
          label="刷新"
          tooltip="重新读取所有机器"
          size="sm"
          variant="ghost"
          disabled={busy}
          onPress={() => load(true)}
        />
      </Row>
      {data ? (
        <Row gap="xs" align="center" wrap>
          <Badge tone={data.totals.unread > 0 ? 'accent' : 'neutral'}>未读 {data.totals.unread}</Badge>
          <Badge tone={data.totals.blocked > 0 ? 'warning' : 'neutral'}>卡住 {data.totals.blocked}</Badge>
          <Badge tone={data.totals.running > 0 ? 'success' : 'neutral'}>运行中 {data.totals.running}</Badge>
          <Text muted size="xs">
            {data.totals.machines} 台 · {data.totals.members} 个成员
          </Text>
        </Row>
      ) : null}
      <Text muted size="xs">
        {busy ? '刷新中… ' : ''}
        {data && data.refreshedAt ? (
          <>
            刷新于 <RelativeTime at={data.refreshedAt} format="short" />
          </>
        ) : (
          '等待第一次刷新'
        )}
      </Text>
      {data && data.machines.some((m) => m.rooms.some((r) => r.members.some((x) => x.openable))) ? (
        <Text muted size="xs">
          带 › 的成员：选中后按回车或双击，打开对应会话。
        </Text>
      ) : null}
      {note ? (
        <Text size="xs" tone={note.ok ? 'success' : 'warning'}>
          {note.text}
        </Text>
      ) : null}
      {data && data.newerSchema ? (
        <Callout tone="neutral" icon="info">
          <Text size="xs">有机器的快照格式比本插件新（newer snapshot format）。</Text>
        </Callout>
      ) : null}
      {err ? (
        <Callout tone="danger" icon="error">
          <Text size="xs">读取失败: {err}</Text>
        </Callout>
      ) : null}
      {data ? data.machines.map((m) => <Machine key={`${m.kind}:${m.name}`} machine={m} />) : null}
    </Stack>
  )
}
