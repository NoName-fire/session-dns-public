import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {createHash} from 'node:crypto';
import test from 'node:test';
import {fileURLToPath} from 'node:url';
import {runBridge} from '../../bridges/codex-bridge/lib/bridge.mjs';
import {helpText} from '../../bridges/codex-bridge/lib/help.mjs';
import {RpcError, startManagedDaemon} from '../../bridges/codex-bridge/lib/rpc.mjs';

const threadId = '10000000-0000-4000-8000-00000000000a';
const otherId = '20000000-0000-4000-8000-00000000000b';
const send = {action: 'send', threadId, text: 'hello', desktopQueue: false, socketPath: '/test.sock'};

function peer(handlers) {
  const methods = [];
  let closed = false;
  const connect = async (_socket, events) => ({
    async request(method, params) {
      methods.push(method);
      assert.ok(Object.hasOwn(handlers, method), 'unexpected call ' + method);
      return handlers[method](params, events);
    },
    close() { closed = true; },
  });
  return {connect, methods, get closed() { return closed; }};
}

function resume(params) {
  assert.deepEqual(params, {threadId, excludeTurns: true});
  return {thread: {id: threadId}};
}

function ack({clientUserMessageId}) {
  return {queuedSubmission: {id: 'queued-entry', clientUserMessageId}};
}

function emitItem(notify, tid, item, method = 'item/completed', id = threadId) {
  notify({method, params: {threadId: id, turnId: tid, item}});
}

function emitEnd(notify, tid, status = 'completed', extra = {}) {
  notify({method: 'turn/completed', params: {threadId, turn: {id: tid, status, ...extra}}});
}

for (const claimEvent of ['item/started', 'item/completed']) {
  test('matches ' + claimEvent + ' across overlapping threads and turns, even before queue acknowledgment', async () => {
    const server = peer({
      'thread/resume': resume,
      'thread/queue/add'(params, {onNotification: notify}) {
        assert.deepEqual(params.input, [{type: 'text', text: 'hello'}]);
        const user = {type: 'userMessage', clientId: params.clientUserMessageId};
        emitItem(notify, 'not-ours', user, claimEvent, otherId);
        emitItem(notify, 'older-turn', {...user, clientId: 'another-caller'}, claimEvent);
        emitEnd(notify, 'older-turn');
        emitItem(notify, 'ours', user, claimEvent);
        emitItem(notify, 'ours', {type: 'agentMessage', text: 'other thread'}, 'item/completed', otherId);
        emitItem(notify, 'ours', {type: 'agentMessage', phase: 'commentary', text: 'working'});
        emitItem(notify, 'ours', {type: 'agentMessage', phase: 'final_answer', text: 'correct'});
        emitItem(notify, 'ours', {type: 'commandExecution', aggregatedOutput: 'tool noise'});
        emitItem(notify, 'later', {type: 'agentMessage', phase: 'final_answer', text: 'wrong'});
        emitEnd(notify, 'later', 'failed');
        emitEnd(notify, 'ours');
        return ack(params);
      },
    });
    const result = await runBridge(send, server.connect);
    const {clientUserMessageId, ...fields} = result;
    assert.match(clientUserMessageId, /^[\da-f-]{36}$/);
    assert.deepEqual(fields, {threadId, turnId: 'ours', status: 'completed', delivery: 'app-server',
      queue_id: 'queued-entry', reply: 'correct', sessionView: 'session-view read codex:' + threadId + ' --last 5'});
    assert.deepEqual(server.methods, ['thread/resume', 'thread/queue/add']);
    assert.ok(server.closed);
  });
}

test('waits after the acknowledgment and collects a final answer from the completion snapshot', async () => {
  const server = peer({
    'thread/resume': resume,
    'thread/queue/add'(params, {onNotification: notify}) {
      setImmediate(() => {
        emitItem(notify, 'ours', {type: 'userMessage', clientId: params.clientUserMessageId});
        emitEnd(notify, 'ours', 'completed', {items: [
          {type: 'agentMessage', text: 'old format'},
          {type: 'agentMessage', phase: 'final_answer', text: 'final'},
          {type: 'agentMessage', phase: 'partial_answer', text: 'noise'},
        ]});
      });
      return ack(params);
    },
  });
  assert.equal((await runBridge(send, server.connect)).reply, 'final');
});

test('Desktop distinguishes an unloaded persistent thread and only queues it', async () => {
  const server = peer({
    'thread/loaded/list': ({cursor}) => cursor ? {data: []} : {data: [otherId], nextCursor: 'page2'},
    'thread/read'(params) {
      assert.deepEqual(params, {threadId, includeTurns: false});
      return {thread: {id: threadId, ephemeral: false, path: '/sessions/rollout.jsonl', originator: 'Codex Desktop'}};
    },
    'thread/queue/add': ack,
  });
  const result = await runBridge({...send, desktopQueue: true}, server.connect);
  assert.equal(result.delivery, 'desktop-queue');
  assert.equal(result.status, 'queued');
  assert.equal(result.queue_id, 'queued-entry');
  assert.equal(result.turnId, undefined);
  assert.deepEqual(server.methods, ['thread/loaded/list', 'thread/loaded/list', 'thread/read', 'thread/queue/add']);
});

test('Desktop resumes an unloaded bridge-originated thread on the managed daemon and waits', async () => {
  const server = peer({
    'thread/loaded/list': () => ({data: [otherId]}),
    'thread/read'(params) {
      assert.deepEqual(params, {threadId, includeTurns: false});
      return {thread: {id: threadId, ephemeral: false, path: '/sessions/rollout.jsonl',
        originator: 'waystone-codex-bridge'}};
    },
    'thread/resume': resume,
    'thread/queue/add'(params, {onNotification: notify}) {
      emitItem(notify, 'resumed-turn', {type: 'userMessage', clientId: params.clientUserMessageId});
      emitItem(notify, 'resumed-turn', {type: 'agentMessage', phase: 'final_answer', text: 'resumed ok'});
      emitEnd(notify, 'resumed-turn');
      return ack(params);
    },
  });
  const result = await runBridge({...send, desktopQueue: true}, server.connect);
  assert.equal(result.delivery, 'app-server');
  assert.equal(result.status, 'completed');
  assert.equal(result.reply, 'resumed ok');
  assert.deepEqual(server.methods, ['thread/loaded/list', 'thread/read', 'thread/resume', 'thread/queue/add']);
});

test('Desktop resumes its own unloaded thread whatever originator the App Server recorded', async () => {
  // The App Server stamps threads with the first client that initialized it, so a thread this bridge created
  // can carry the Python client's name or any other; the threadSource the bridge wrote identifies it.
  for (const [mark, delivery] of [
    [{originator: 'session-dns'}, 'app-server'],
    [{originator: 'some other client', threadSource: 'session-dns'}, 'app-server'],
    [{originator: null, threadSource: 'session-dns'}, 'app-server'],
    [{originator: 'some other client', threadSource: 'elsewhere'}, 'desktop-queue'],
    [{originator: 'Codex Desktop', threadSource: null}, 'desktop-queue'],
  ]) {
    const server = peer({
      'thread/loaded/list': () => ({data: []}),
      'thread/read': () => ({thread: {id: threadId, ephemeral: false, path: '/sessions/rollout.jsonl', ...mark}}),
      'thread/resume': resume,
      'thread/queue/add': ack,
    });
    const result = await runBridge({...send, wait: false, desktopQueue: true}, server.connect);
    assert.equal(result.delivery, delivery, JSON.stringify(mark));
    assert.equal(server.methods.includes('thread/resume'), delivery === 'app-server');
  }
});

test('Desktop queues a bridge-originated thread whose writer another process holds', async () => {
  const server = peer({
    'thread/loaded/list': () => ({data: []}),
    'thread/read': () => ({thread: {id: threadId, ephemeral: false, path: '/sessions/rollout.jsonl',
      originator: 'waystone-codex-bridge'}}),
    'thread/resume'() { throw new Error(`thread/resume: thread ${threadId} already has an active writer`); },
    'thread/queue/add': ack,
  });
  const result = await runBridge({...send, desktopQueue: true}, server.connect);
  assert.equal(result.delivery, 'desktop-queue');
  assert.equal(result.status, 'queued');
  assert.equal(result.queue_id, 'queued-entry');
  assert.equal(result.turnId, undefined);
  assert.deepEqual(server.methods, ['thread/loaded/list', 'thread/read', 'thread/resume', 'thread/queue/add']);
});

test('a held writer still fails without the Desktop queue, and other resume errors always fail', async () => {
  const held = peer({'thread/resume'() { throw new Error('thread/resume: thread already has an active writer'); }});
  await assert.rejects(runBridge(send, held.connect), /active writer/);
  assert.deepEqual(held.methods, ['thread/resume']);
  const broken = peer({
    'thread/loaded/list': () => ({data: [threadId]}),
    'thread/resume'() { throw new Error('thread/resume: missing source rollout'); },
  });
  await assert.rejects(runBridge({...send, desktopQueue: true}, broken.connect), /missing source rollout/);
  assert.deepEqual(broken.methods, ['thread/loaded/list', 'thread/resume']);
});

test('Desktop uses the managed subscription for a loaded thread, with unique IDs for each send', async () => {
  const server = peer({
    'thread/loaded/list': () => ({data: [threadId]}), 'thread/resume': resume, 'thread/queue/add': ack,
  });
  const options = {...send, threadId: threadId.toUpperCase(), desktopQueue: true, wait: false};
  const one = await runBridge(options, server.connect);
  const two = await runBridge(options, server.connect);
  assert.deepEqual(server.methods.slice(0, 3), ['thread/loaded/list', 'thread/resume', 'thread/queue/add']);
  assert.equal(one.status, 'queued');
  assert.equal(one.threadId, threadId);
  assert.equal(one.delivery, 'app-server');
  assert.notEqual(one.clientUserMessageId, two.clientUserMessageId);
});

test('accepts codex: prefix and codex://threads/ links with query parameters', async () => {
  for (const input of [
    'codex:' + threadId.toUpperCase(),
    'codex://threads/' + threadId,
    'codex://threads/' + threadId.toUpperCase() + '?hostId=gpu-host',
  ]) {
    const server = peer({'thread/resume': resume, 'thread/queue/add': ack});
    const res = await runBridge({...send, threadId: input, wait: false}, server.connect);
    assert.equal(res.threadId, threadId);
    assert.equal(res.status, 'queued');
  }
  for (const bad of ['codex://threads/not-a-uuid', 'codex://threads/' + threadId + '/extra']) {
    const server = peer({});
    await assert.rejects(runBridge({...send, threadId: bad, wait: false}, server.connect), /Expected a Codex thread UUID/);
  }
});

test('refuses ambiguous Desktop ownership or an unavailable loaded list', async () => {
  for (const thread of [{id: otherId, ephemeral: false, path: '/p'}, {id: threadId, ephemeral: true, path: '/p'},
    {id: threadId, ephemeral: false, path: 'relative'}]) {
    const server = peer({'thread/loaded/list': () => ({data: []}), 'thread/read': () => ({thread})});
    await assert.rejects(runBridge({...send, desktopQueue: true}, server.connect), /persistent thread/);
    assert.deepEqual(server.methods, ['thread/loaded/list', 'thread/read']);
  }
  const server = peer({'thread/loaded/list'() { throw new Error('list failed'); }});
  await assert.rejects(runBridge({...send, desktopQueue: true}, server.connect), /list failed/);
  assert.deepEqual(server.methods, ['thread/loaded/list']);
});

test('new materializes an empty thread; a prompt uses the existing subscription', async () => {
  const server = peer({
    'thread/start'(params) {
      assert.deepEqual(params, {cwd: '/project', ephemeral: false, threadSource: 'session-dns'});
      return {thread: {id: threadId, ephemeral: false}};
    },
    'thread/name/set': params => {
      assert.deepEqual(params, {threadId, name: 'Codex bridge'});
      return {};
    },
    'thread/queue/add': ack,
  });
  const options = {action: 'new', cwd: '/project', desktopQueue: true, socketPath: '/test.sock'};
  const empty = await runBridge(options, server.connect);
  assert.equal(empty.status, 'created');
  assert.equal(empty.threadId, threadId);
  assert.equal(empty.name, undefined);
  assert.equal(empty.clientUserMessageId, undefined);
  assert.equal((await runBridge({...options, text: 'first', wait: false}, server.connect)).status, 'queued');
  assert.deepEqual(server.methods, ['thread/start', 'thread/name/set', 'thread/start', 'thread/queue/add']);
});

test('new names empty and prompted threads before returning or enqueueing', async () => {
  const server = peer({
    'thread/start': () => ({thread: {id: threadId, ephemeral: false}}),
    'thread/name/set'(params) {
      assert.deepEqual(params, {threadId, name: '自定义标题'});
      return {};
    },
    'thread/queue/add': ack,
  });
  const options = {...send, action: 'new', name: ' 自定义标题 ', text: undefined, wait: false};
  const empty = await runBridge(options, server.connect);
  const prompted = await runBridge({...options, text: 'first'}, server.connect);
  assert.equal(empty.status, 'created');
  assert.equal(prompted.status, 'queued');
  assert.equal(empty.name, '自定义标题');
  assert.equal(prompted.name, '自定义标题');
  assert.deepEqual(server.methods, ['thread/start', 'thread/name/set',
    'thread/start', 'thread/name/set', 'thread/queue/add']);
});

test('rename accepts all thread ID forms and sends a direct naming request', async () => {
  for (const input of [threadId, 'codex:' + threadId.toUpperCase(), 'codex://threads/' + threadId]) {
    const server = peer({
      'thread/name/set'(params) {
        assert.deepEqual(params, {threadId, name: 'New title'});
        return {};
      },
    });
    const result = await runBridge({
      ...send, action: 'rename', threadId: input, name: ' New title ', text: undefined, desktopQueue: true,
    }, server.connect);
    assert.equal(result.status, 'renamed');
    assert.equal(result.threadId, threadId);
    assert.equal(result.name, 'New title');
    assert.deepEqual(server.methods, ['thread/name/set']);
    assert.ok(server.closed);
  }
});

test('name validation rejects invalid operations before opening a connection', async () => {
  const unused = () => assert.fail('validation must precede connection');
  const rename = {...send, action: 'rename', text: undefined};
  await assert.rejects(runBridge({...send, name: 'title'}, unused), /only valid with new or rename/);
  await assert.rejects(runBridge({...send, action: 'new', name: ''}, unused), /nonempty --name/);
  await assert.rejects(runBridge(rename, unused), /nonempty --name/);
  await assert.rejects(runBridge({...rename, name: ' \t '}, unused), /nonempty --name/);
  await assert.rejects(runBridge({...rename, name: 'title', threadId: 'bad'}, unused), /thread UUID/);
});

test('surfaces naming failures and keeps the thread ID for recovery', async () => {
  for (const action of ['new', 'rename']) {
    const server = peer({
      'thread/start': () => ({thread: {id: threadId, ephemeral: false}}),
      'thread/name/set'() {
        throw new RpcError('thread/name/set', {code: -32600, message: 'no rollout found'});
      },
    });
    const text = action === 'new' ? 'first' : undefined;
    await assert.rejects(runBridge({...send, action, text, name: 'An attempted title'}, server.connect),
      error => error.receipt.status === 'error' && error.receipt.threadId === threadId &&
        error.receipt.rpcCode === -32600 && error.receipt.name === undefined &&
        error.message.includes('no rollout found'));
    assert.deepEqual(server.methods, action === 'new' ? ['thread/start', 'thread/name/set'] : ['thread/name/set']);
  }
  const server = peer({'thread/name/set'() { throw new Error('Connection lost'); }});
  await assert.rejects(runBridge({
    ...send, action: 'rename', text: undefined, name: 'An attempted title',
  }, server.connect), error => error.receipt.threadId === threadId && error.receipt.unconfirmed === 'thread/name/set');
});

test('new passes model and reasoning effort overrides and validates misuse', async () => {
  const server = peer({
    'thread/start'(params) {
      assert.deepEqual(params, {
        cwd: '/project', ephemeral: false, threadSource: 'session-dns', model: 'gpt-6.2-astra',
        config: {model_reasoning_effort: 'xhigh'},
      });
      return {thread: {id: threadId, ephemeral: false}, model: 'gpt-6.2-astra', reasoningEffort: 'xhigh'};
    },
    'thread/name/set': () => ({}),
  });
  const created = await runBridge({
    action: 'new', cwd: '/project', model: ' gpt-6.2-astra ', effort: ' xhigh ',
    desktopQueue: false, socketPath: '/test.sock',
  }, server.connect);
  assert.equal(created.status, 'created');
  assert.equal(created.model, 'gpt-6.2-astra');
  assert.equal(created.effort, 'xhigh');

  const unused = peer({});
  await assert.rejects(runBridge({...send, model: 'gpt-6.2-sol'}, unused.connect), /only valid with new/);
  await assert.rejects(runBridge({...send, effort: 'high'}, unused.connect), /only valid with new/);
  await assert.rejects(runBridge({
    action: 'new', model: '  ', desktopQueue: false, socketPath: '/test.sock',
  }, unused.connect), /nonempty model/);
  await assert.rejects(runBridge({
    action: 'new', effort: '', desktopQueue: false, socketPath: '/test.sock',
  }, unused.connect), /nonempty reasoning effort/);
});

for (const status of ['failed', 'interrupted']) {
  test('reports target turn ' + status + ' as a failure', async () => {
    const server = peer({'thread/resume': resume, 'thread/queue/add'(params, {onNotification: notify}) {
      emitItem(notify, 'ours', {type: 'userMessage', clientId: params.clientUserMessageId});
      emitEnd(notify, 'ours', status, {error: {message: 'server detail'}});
      return ack(params);
    }});
    await assert.rejects(runBridge(send, server.connect), error =>
      error.receipt.status === status && error.receipt.turnId === 'ours' && error.message === 'server detail');
  });
}

test('deadline and disconnect preserve available identifiers without re-queuing', async () => {
  for (const status of ['timed_out', 'error']) {
    const server = peer({'thread/resume': resume, 'thread/queue/add'(params, {onNotification, onDisconnect}) {
      emitItem(onNotification, 'ours', {type: 'userMessage', clientId: params.clientUserMessageId});
      if (status === 'error') setImmediate(() => onDisconnect(new Error('connection lost')));
      return ack(params);
    }});
    await assert.rejects(runBridge({...send, timeoutMs: 100}, server.connect), error => {
      assert.deepEqual([error.receipt.status, error.receipt.threadId, error.receipt.turnId, error.receipt.queue_id],
        [status, threadId, 'ours', 'queued-entry']);
      assert.ok(error.receipt.clientUserMessageId && error.receipt.sessionView);
      return true;
    });
    assert.deepEqual(server.methods, ['thread/resume', 'thread/queue/add']);
    assert.ok(server.closed);
  }
});

test('distinguishes an unacknowledged write from an explicit RPC rejection', async () => {
  for (const failure of [new Error('connection lost'), new DOMException('connection closed', 'InvalidStateError'),
    new RpcError('thread/queue/add', {code: -32602, message: 'rejected'})]) {
    const server = peer({'thread/resume': resume, 'thread/queue/add'() {
      throw failure;
    }});
    await assert.rejects(runBridge(send, server.connect), error => {
      const rejected = failure instanceof RpcError;
      assert.equal(error.receipt.unconfirmed, rejected ? undefined : 'thread/queue/add');
      assert.equal(error.receipt.rpcCode, rejected ? -32602 : undefined);
      assert.ok(error.receipt.clientUserMessageId);
      assert.equal(error.receipt.queue_id, undefined);
      return true;
    });
    assert.deepEqual(server.methods, ['thread/resume', 'thread/queue/add']);
  }
});

for (const code of ['ENOENT', 'ECONNREFUSED']) {
  test('auto-starts the managed daemon once when initial connect fails with ' + code, async () => {
    const server = peer({'thread/resume': resume, 'thread/queue/add': ack});
    let connectAttempts = 0;
    let startCalls = 0;
    const flakyConnect = async (socketPath, events) => {
      connectAttempts += 1;
      if (connectAttempts === 1) {
        const err = new Error('connect ' + code);
        err.code = code;
        throw err;
      }
      return server.connect(socketPath, events);
    };
    const result = await runBridge({
      ...send, wait: false,
      startDaemon: async ({signal}) => {
        assert.ok(signal instanceof AbortSignal);
        startCalls += 1;
      },
    }, flakyConnect);
    assert.equal(connectAttempts, 2);
    assert.equal(startCalls, 1);
    assert.equal(result.status, 'queued');
    assert.equal(result.queue_id, 'queued-entry');
    assert.ok(server.closed);
  });
}

test('auto-start handles nested cause.code, ignores non-recoverable errors, and reports start failures cleanly', async () => {
  let startCalls = 0;
  let attempts = 0;
  const server = peer({'thread/resume': resume, 'thread/queue/add': ack});
  const nestedConnect = async (socketPath, events) => {
    attempts += 1;
    if (attempts === 1) {
      const inner = Object.assign(new Error('missing'), {code: 'ENOENT'});
      throw new Error('wrapper', {cause: inner});
    }
    return server.connect(socketPath, events);
  };
  const ok = await runBridge({...send, wait: false, startDaemon: async () => { startCalls += 1; }}, nestedConnect);
  assert.equal(ok.status, 'queued');
  assert.equal(startCalls, 1);

  let eaccesStarts = 0;
  await assert.rejects(runBridge({
    ...send, wait: false, startDaemon: async () => { eaccesStarts += 1; },
  }, async () => {
    throw Object.assign(new Error('permission denied'), {code: 'EACCES'});
  }), error => error.receipt.status === 'error' && /permission denied/.test(error.message));
  assert.equal(eaccesStarts, 0);

  await assert.rejects(runBridge({
    ...send, wait: false,
    startDaemon: async () => { throw new Error('codex binary failed'); },
  }, async () => {
    throw Object.assign(new Error('missing'), {code: 'ENOENT'});
  }), error =>
    error.receipt.status === 'error' &&
    error.receipt.unconfirmed === undefined &&
    /ENOENT.*daemon auto-start failed: codex binary failed/.test(error.message));

  await assert.rejects(runBridge({
    ...send, wait: false, timeoutMs: 40,
    startDaemon: ({signal}) => new Promise((_resolve, reject) => {
      signal.addEventListener('abort', () => reject(signal.reason), {once: true});
    }),
  }, async () => {
    throw Object.assign(new Error('missing'), {code: 'ENOENT'});
  }), error => error.receipt.status === 'timed_out' && error.receipt.unconfirmed === undefined);
});

test('an elevation refusal stops the auto-start before codex runs and reaches the caller', async () => {
  let runs = 0;
  let connects = 0;
  const startDaemon = startManagedDaemon('C:\\npm\\codex.exe', {
    refusal: async () => 'this process is elevated (administrator)', run: async () => { runs += 1; },
  });
  await assert.rejects(runBridge({...send, wait: false, startDaemon}, async () => {
    connects += 1;
    throw Object.assign(new Error('missing'), {code: 'ENOENT'});
  }), error =>
    error.receipt.status === 'error' &&
    /\(ENOENT\) and daemon auto-start failed: not started: this process is elevated \(administrator\)$/
      .test(error.message));
  assert.equal(runs, 0);
  assert.equal(connects, 1);
});

test('the transport and codex program reach connect only when given', async () => {
  const seen = [];
  const server = peer({'thread/resume': resume, 'thread/queue/add': ack});
  const recording = async (socketPath, options) => {
    seen.push(options);
    return server.connect(socketPath, options);
  };
  await runBridge({...send, wait: false}, recording);
  await runBridge({...send, wait: false, transport: 'proxy', codex: 'C:\\Codex\\codex.exe'}, recording);
  assert.deepEqual(seen.map(({transport, codex}) => [transport, codex]),
    [[undefined, undefined], ['proxy', 'C:\\Codex\\codex.exe']]);
  assert.ok(!('transport' in seen[0]) && !('codex' in seen[0]));
});

// What `codex-bridge --help` printed in the last release. Outside Windows it is printed unchanged.
const POSIX_HELP = `codex-bridge send THREAD TEXT [--wait | --no-wait]
codex-bridge new [--cwd DIR] [--model MODEL] [--effort EFFORT] [--name TITLE] [TEXT] [--wait | --no-wait]
codex-bridge rename THREAD --name TITLE

Use - for TEXT to read stdin. THREAD is a UUID, codex:UUID, or codex://threads/UUID.
--name TITLE        Set the thread title with new or rename
--model MODEL       Model for new thread (default: Codex config.toml)
--effort EFFORT     Reasoning effort for new thread (e.g. medium, high, xhigh)
--timeout SECONDS   Total deadline including queue time (default 1800)
--socket PATH       Unix socket (default: $CODEX_HOME/app-server-control/app-server-control.sock)
--json              Print a machine-readable receipt; errors go to stderr

Default socket connections automatically start the managed daemon if needed.
Managed threads wait for their own turn by default. Desktop queue delivery returns at enqueue.`;

test('--help prints the last release\'s text outside Windows, and on Windows says how the socket is reached', async () => {
  // The output of `codex-bridge --help` at the last release, by hash, so this copy cannot drift from it.
  assert.equal(createHash('sha256').update(POSIX_HELP + '\n').digest('hex'),
    'af638e67c35d23ac5208b6d3f8967f8475747f84b28b820d3e9f59a49a2be1f8');
  for (const platform of ['darwin', 'linux']) assert.equal(helpText(platform), POSIX_HELP);
  const windows = helpText('win32');
  const note = '\nOn Windows the socket is reached through `codex app-server proxy` with the native codex.exe\n' +
    '(config/paths.json codex, else codex.exe on PATH).';
  assert.ok(windows.includes(note));
  assert.equal(windows.replace(note, ''), POSIX_HELP);
  assert.equal(helpText(), helpText(process.platform));
  // The command line prints the text of the platform it runs on.
  const entry = fileURLToPath(new URL('../../bridges/codex-bridge/lib/entry.mjs', import.meta.url));
  const printed = await new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [entry, '--help'], {stdio: ['ignore', 'pipe', 'pipe']});
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', chunk => { stdout += chunk; });
    child.stderr.on('data', chunk => { stderr += chunk; });
    child.once('error', reject);
    child.once('close', status => resolve({status, stdout, stderr}));
  });
  assert.equal(printed.status, 0, printed.stderr);
  assert.equal(printed.stderr, '');
  assert.equal(printed.stdout, (process.platform === 'win32' ? windows : POSIX_HELP) + '\n');
});
