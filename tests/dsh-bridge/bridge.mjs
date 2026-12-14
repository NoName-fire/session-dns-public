import assert from 'node:assert/strict';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import {join} from 'node:path';
import {spawn} from 'node:child_process';
import test from 'node:test';
import {fileURLToPath} from 'node:url';
import {BridgeError, chooseSocket, runBridge} from '../../bridges/dsh-bridge/lib/bridge.mjs';
import {
  parseSessionId, secondarySocketPath, siblingSocketPaths, turnOfRequest, validateRequestId,
} from '../../bridges/dsh-bridge/lib/protocol.mjs';
import {
  apply, bindBridgeSocket, bindSocket, createBridgeServer, registerSessionDnsTools, sessionDnsCommand,
  sessionDnsTool,
} from '../../bridges/dsh-bridge/plugin/index.mjs';

const SID_A = 'session-10000000-0000-4000-8000-00000000000a';
const SID_B = 'session-20000000-0000-4000-8000-00000000000b';
const ENTRY = fileURLToPath(new URL('../../bridges/dsh-bridge/lib/entry.mjs', import.meta.url));

function createFakeHost(options = {}) {
  const agents = new Map();
  const listeners = new Map();
  const calls = {create: [], selectModel: [], rename: [], prompt: [], state: [], updateQueue: []};
  let queue = options.queue ?? [];
  const workspaces = options.workspaces ?? [];
  const archivedSessionIds = options.archivedSessionIds ?? [];
  const knownSessions = new Set(options.knownSessions ?? []);
  const defaultSelection = options.defaultSelection ?? {
    provider: 'deepseek-official',
    model: 'deepseek-flash',
    reasoningEffort: 'high',
  };

  function emit(eventName, ...args) {
    for (const fn of [...(listeners.get(eventName) ?? [])]) fn(...args);
  }

  function addAgent(id, {status = 'idle', cwd = '/tmp', origin = 'user', events = []} = {}) {
    const record = {
      id,
      status,
      session: {
        id,
        header: {id, cwd, origin},
        events: [...events],
        snapshotEvents() { return [...this.events]; },
      },
    };
    agents.set(id, record);
    knownSessions.add(id);
    return record;
  }

  function pushSessionEvent(sessionId, event) {
    const agent = agents.get(sessionId);
    if (agent) agent.session.events.push(event);
    emit('session/event', {id: sessionId}, event);
  }

  const ctx = {
    agents: {
      get: id => agents.get(id),
    },
    workspaceRegistry: {
      list: () => workspaces,
      archivedSessionIds,
      sessionKnown: async id => knownSessions.has(id),
    },
    agentDefaultModel: {
      currentSelection: () => ({...defaultSelection}),
    },
    get(service) {
      if (service === 'workspaceRegistry') return this.workspaceRegistry;
      if (service === 'agentDefaultModel') return this.agentDefaultModel;
      return undefined;
    },
    on(eventName, fn) {
      if (!listeners.has(eventName)) listeners.set(eventName, new Set());
      listeners.get(eventName).add(fn);
      return () => listeners.get(eventName)?.delete(fn);
    },
    sessionController: {
      async create(request) {
        calls.create.push(request);
        const id = options.nextSessionId ?? SID_B;
        const cwd = request.workspaceId
          ? workspaces.find(w => w.id === request.workspaceId)?.path ?? '/tmp'
          : (request.cwd ?? '/tmp');
        addAgent(id, {status: 'idle', cwd});
        return {sessionId: id, agentPreset: request.agentPreset ?? 'standard'};
      },
      async selectModel(request) {
        calls.selectModel.push(request);
        return {
          selected: {
            provider: request.provider,
            model: request.model,
            ...(request.reasoningEffort ? {reasoningEffort: request.reasoningEffort} : {}),
          },
        };
      },
      async rename(request) {
        calls.rename.push(request);
        return {title: request.title, seq: 1};
      },
      async prompt(request, signal) {
        if (!signal || typeof signal.throwIfAborted !== 'function') {
          throw new TypeError("Cannot read properties of undefined (reading 'throwIfAborted')");
        }
        signal.throwIfAborted();
        calls.prompt.push(request);
        if (options.onPrompt) return options.onPrompt(request, {agents, pushSessionEvent, emit});
        return {accepted: true};
      },
      async state(request, signal) {
        if (!signal || typeof signal.throwIfAborted !== 'function') throw new TypeError('state needs a signal');
        calls.state.push(request);
        return {cursor: 1, active: true, running: false, queue, pendingInput: null};
      },
      async updateQueue(request) {
        calls.updateQueue.push(request);
        const index = Array.isArray(queue) ? queue.findIndex(item => item.id === request.itemId) : -1;
        if (index < 0) throw Object.assign(new Error('session/queue-item-not-found'), {code: 'session/queue-item-not-found'});
        if (request.action.kind === 'remove') queue.splice(index, 1);
        else queue[index] = {...queue[index], content: request.action.content};
        return {accepted: true};
      },
    },
  };

  return {ctx, agents, calls, listeners, addAgent, pushSessionEvent, emit, setQueue: value => { queue = value; }};
}

async function withServer(ctx, fn) {
  const dir = fs.mkdtempSync(join(os.tmpdir(), 'dshb-'));
  const sock = join(dir, 'bridge.sock');
  const server = createBridgeServer(ctx);
  await bindSocket(server, sock);
  try {
    return await fn(sock);
  } finally {
    server.abortAll();
    await new Promise(resolve => server.close(resolve));
    fs.rmSync(dir, {recursive: true, force: true});
  }
}

test('parseSessionId and validateRequestId normalize and validate cleanly', () => {
  assert.equal(parseSessionId(SID_A), SID_A);
  assert.equal(parseSessionId('dsh:' + SID_A), SID_A);
  const bareUppercase = SID_A.slice('session-'.length).toUpperCase();
  assert.equal(parseSessionId(bareUppercase), SID_A);
  assert.equal(parseSessionId('dsh:' + bareUppercase), SID_A);
  assert.throws(() => parseSessionId('../bad'));
  assert.throws(() => parseSessionId('codex:1234'));
  assert.equal(validateRequestId('req-1_a:b.c'), 'req-1_a:b.c');
  assert.throws(() => validateRequestId('bad space'));
});

test('health and read-only status cover live, archived, persisted, and unknown sessions', async () => {
  const host = createFakeHost({
    archivedSessionIds: ['session-archived-1'],
    knownSessions: ['session-cold-1'],
  });
  host.addAgent(SID_A, {status: 'running', cwd: '/repo'});
  host.addAgent(SID_B, {status: 'idle', cwd: '/repo'});

  await withServer(host.ctx, async sock => {
    const health = await runBridge({action: 'health', socketPath: sock});
    assert.equal(health.ok, true);
    assert.equal(health.version, 1);
    // A plugin without these actions is an older one.
    assert.ok(['queue', 'queue-update', 'queue-delete'].every(action => health.actions.includes(action)));

    const running = await runBridge({action: 'status', sessionId: 'dsh:' + SID_A, socketPath: sock});
    assert.equal(running.state, 'live:running');
    assert.equal(running.cwd, '/repo');

    const idle = await runBridge({action: 'status', sessionId: SID_B, socketPath: sock});
    assert.equal(idle.state, 'live:idle');

    const archived = await runBridge({action: 'status', sessionId: 'session-archived-1', socketPath: sock});
    assert.equal(archived.state, 'offline');
    assert.equal(archived.archived, true);

    const cold = await runBridge({action: 'status', sessionId: 'session-cold-1', socketPath: sock});
    assert.equal(cold.state, 'offline');
    assert.equal(cold.known, true);

    const unknown = await runBridge({action: 'status', sessionId: 'session-missing-1', socketPath: sock});
    assert.equal(unknown.state, 'offline');
    assert.equal(unknown.known, false);

    assert.equal(host.calls.prompt.length, 0);
  });
});

test('new attaches matching workspace, configures model/effort/preset, and sets default title when empty', async () => {
  const dir = fs.mkdtempSync(join(os.tmpdir(), 'dshws-'));
  const realDir = fs.realpathSync(dir);
  const host = createFakeHost({
    workspaces: [{id: 'ws-42', path: realDir}],
  });

  try {
    await withServer(host.ctx, async sock => {
      const created = await runBridge({
        action: 'new',
        cwd: dir,
        preset: 'standard-300k',
        model: 'deepseek-chat',
        effort: 'medium',
        socketPath: sock,
      });
      assert.equal(created.status, 'created');
      assert.equal(created.sessionId, SID_B);
      assert.equal(created.workspaceId, 'ws-42');
      assert.equal(created.agentPreset, 'standard-300k');
      assert.equal(created.provider, 'deepseek-official');
      assert.equal(created.model, 'deepseek-chat');
      assert.equal(created.effort, 'medium');
      assert.equal(created.title, 'DSH bridge');
      assert.deepEqual(host.calls.create[0], {workspaceId: 'ws-42', agentPreset: 'standard-300k'});
      assert.deepEqual(host.calls.selectModel[0], {
        sessionId: SID_B,
        provider: 'deepseek-official',
        model: 'deepseek-chat',
        reasoningEffort: 'medium',
      });
      assert.deepEqual(host.calls.rename[0], {sessionId: SID_B, title: 'DSH bridge'});
    });
  } finally {
    fs.rmSync(dir, {recursive: true, force: true});
  }
});

test('send always queues, ignores unrelated active turn, and returns exact correlated turn reply', async () => {
  const host = createFakeHost({
    onPrompt(req, {pushSessionEvent}) {
      assert.equal(req.mode, 'queue');
      setTimeout(() => {
        // Prior turn finishes first — must be ignored!
        pushSessionEvent(req.sessionId, {
          type: 'assistant/message',
          data: {turn: 1, message: {content: [{type: 'text', text: 'wrong prior turn'}]}},
        });
        pushSessionEvent(req.sessionId, {type: 'turn/end', data: {turn: 1, reason: {kind: 'completed'}}});
        // Now our queued turn runs:
        pushSessionEvent(req.sessionId, {type: 'turn/start', data: {turn: 2}});
        pushSessionEvent(req.sessionId, {
          type: 'user/message',
          data: {source: {kind: 'user', rpcId: req.requestId}},
        });
        pushSessionEvent(req.sessionId, {
          type: 'assistant/message',
          data: {
            turn: 2,
            message: {content: [{type: 'reasoning', text: 'thinking...'}, {type: 'tool-call'}]},
          },
        });
        pushSessionEvent(req.sessionId, {
          type: 'assistant/message',
          data: {
            turn: 2,
            message: {content: [{type: 'reasoning', text: 'more'}, {type: 'text', text: 'Final verified answer'}]},
          },
        });
        pushSessionEvent(req.sessionId, {type: 'turn/end', data: {turn: 2, reason: {kind: 'completed'}}});
      }, 15);
      return {accepted: true};
    },
  });
  host.addAgent(SID_A, {
    status: 'running',
    events: [{type: 'turn/start', data: {turn: 1}}],
  });

  await withServer(host.ctx, async sock => {
    const res = await runBridge({
      action: 'send',
      sessionId: SID_A,
      text: 'check tests',
      requestId: 'req-correlated-1',
      socketPath: sock,
      wait: true,
    });
    assert.equal(res.status, 'completed');
    assert.equal(res.turn, 2);
    assert.equal(res.reply, 'Final verified answer');
    assert.equal(res.requestId, 'req-correlated-1');
    assert.equal(res.sessionView, `session-view read dsh:${SID_A} --last 5`);
    assert.equal(host.listeners.get('session/event')?.size ?? 0, 0);
  });
});

test('send replays already-completed duplicate requestId from snapshot without hanging', async () => {
  const host = createFakeHost();
  host.addAgent(SID_A, {
    status: 'idle',
    events: [
      {type: 'turn/start', data: {turn: 3}},
      {type: 'user/message', data: {source: {kind: 'user', rpcId: 'dup-key-1'}}},
      {type: 'assistant/message', data: {turn: 3, message: {content: [{type: 'text', text: 'Already done'}]}}},
      {type: 'turn/end', data: {turn: 3, reason: {kind: 'completed'}}},
    ],
  });

  await withServer(host.ctx, async sock => {
    const res = await runBridge({
      action: 'send',
      sessionId: SID_A,
      text: 'retry',
      requestId: 'dup-key-1',
      socketPath: sock,
      wait: true,
    });
    assert.equal(res.status, 'completed');
    assert.equal(res.turn, 3);
    assert.equal(res.reply, 'Already done');
  });
});

test('send --no-wait returns queued immediately; timeout after accept is confirmed (not unconfirmed)', async () => {
  const host = createFakeHost();
  host.addAgent(SID_A, {status: 'idle'});

  await withServer(host.ctx, async sock => {
    const queued = await runBridge({
      action: 'send',
      sessionId: SID_A,
      text: 'async task',
      requestId: 'req-nowait-1',
      socketPath: sock,
      wait: false,
    });
    assert.equal(queued.status, 'queued');
    assert.equal(queued.requestId, 'req-nowait-1');

    await assert.rejects(
      runBridge({
        action: 'send',
        sessionId: SID_A,
        text: 'slow task',
        requestId: 'req-timeout-1',
        socketPath: sock,
        wait: true,
        timeoutMs: 80,
      }),
      err => {
        assert.ok(err instanceof BridgeError);
        assert.equal(err.receipt.status, 'timed_out');
        assert.equal(err.receipt.requestId, 'req-timeout-1');
        assert.equal(err.receipt.unconfirmed, undefined);
        return true;
      },
    );
  });
});

test('subagent session is rejected and disconnect before accepted marks unconfirmed', async () => {
  const host = createFakeHost();
  host.addAgent(SID_A, {status: 'idle', origin: 'subagent'});

  await withServer(host.ctx, async sock => {
    await assert.rejects(
      runBridge({action: 'send', sessionId: SID_A, text: 'hi', socketPath: sock}),
      err => {
        assert.ok(err instanceof BridgeError);
        assert.equal(err.receipt.remoteCode, 'subagent_session_rejected');
        assert.equal(err.receipt.unconfirmed, undefined);
        return true;
      },
    );
  });

  // Disconnect before accepted must flag unconfirmed: 'prompt'
  const dir = fs.mkdtempSync(join(os.tmpdir(), 'dshb-drop-'));
  const sock = join(dir, 'drop.sock');
  const dropServer = net.createServer(socket => {
    socket.once('data', () => socket.destroy());
  });
  await new Promise(resolve => dropServer.listen(sock, resolve));
  try {
    await assert.rejects(
      runBridge({action: 'send', sessionId: SID_A, text: 'hi', socketPath: sock}),
      err => {
        assert.ok(err instanceof BridgeError);
        assert.equal(err.receipt.unconfirmed, 'prompt');
        return true;
      },
    );
  } finally {
    await new Promise(resolve => dropServer.close(resolve));
    fs.rmSync(dir, {recursive: true, force: true});
  }
});

function runCli(args, input) {
  return new Promise((resolvePromise, rejectPromise) => {
    const child = spawn(process.execPath, [ENTRY, ...args], {stdio: ['pipe', 'pipe', 'pipe']});
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', d => { stdout += d.toString('utf8'); });
    child.stderr.on('data', d => { stderr += d.toString('utf8'); });
    child.once('error', rejectPromise);
    child.once('close', status => resolvePromise({status, stdout, stderr}));
    if (input !== undefined) child.stdin.end(input);
    else child.stdin.end();
  });
}

test('CLI entry supports stdin, --json, and --help cleanly', async () => {
  const help = await runCli(['--help']);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /dsh-bridge send SESSION TEXT/);

  const host = createFakeHost();
  host.addAgent(SID_A, {status: 'idle'});
  await withServer(host.ctx, async sock => {
    const res = await runCli(
      ['send', SID_A, '-', '--no-wait', '--socket', sock, '--json', '--request-id', 'cli-req-1'],
      'Hello from stdin\n',
    );
    assert.equal(res.status, 0, res.stderr);
    const parsed = JSON.parse(res.stdout);
    assert.equal(parsed.status, 'queued');
    assert.equal(parsed.requestId, 'cli-req-1');
    assert.equal(host.calls.prompt[0].content[0].text, 'Hello from stdin\n');
  });

  // Reject empty --cwd and accept fractional --timeout
  const badCwd = await runCli(['new', '--cwd', '', '--json']);
  assert.equal(badCwd.status, 1);
  assert.match(badCwd.stderr, /nonempty --cwd/);

  const badFlag = await runCli(['status', SID_A, '--model', 'foo', '--json']);
  assert.equal(badFlag.status, 1);
  assert.match(badFlag.stderr, /only valid with new/);
});

test('multi-chunk UTF-8, post-create error metadata, pre-create validation, and regular-file socket safety', async () => {
  // 1. bindSocket must refuse to unlink a regular file
  const dir = fs.mkdtempSync(join(os.tmpdir(), 'dshb-reg-'));
  const regFile = join(dir, 'not-a-socket');
  fs.writeFileSync(regFile, 'keep-me');
  const dummyServer = createBridgeServer(createFakeHost().ctx);
  try {
    await assert.rejects(bindSocket(dummyServer, regFile), /non-socket/);
    assert.equal(fs.readFileSync(regFile, 'utf8'), 'keep-me');
  } finally {
    fs.rmSync(dir, {recursive: true, force: true});
  }

  // 2. Pre-create validation rejects malformed model without creating an orphan session
  const host1 = createFakeHost();
  await withServer(host1.ctx, async sock => {
    await assert.rejects(
      runBridge({action: 'new', model: '/bad', socketPath: sock}),
      err => {
        assert.ok(err instanceof BridgeError);
        assert.equal(err.receipt.remoteCode, 'invalid_model');
        assert.equal(err.receipt.sessionId, undefined);
        return true;
      },
    );
    assert.equal(host1.calls.create.length, 0);
  });

  // 3. Post-create selectModel failure preserves created sessionId in error receipt
  const host2 = createFakeHost();
  host2.ctx.sessionController.selectModel = async () => {
    const err = new Error('model unavailable');
    err.code = 'session/model-unavailable';
    throw err;
  };
  await withServer(host2.ctx, async sock => {
    await assert.rejects(
      runBridge({action: 'new', model: 'deepseek-chat', socketPath: sock}),
      err => {
        assert.ok(err instanceof BridgeError);
        assert.equal(err.receipt.sessionId, SID_B);
        assert.equal(err.receipt.remoteCode, 'session/model-unavailable');
        return true;
      },
    );
  });

  // 4. Multi-chunk split UTF-8 (Chinese + emoji) and nested aborted turn reason
  const longChinese = '跨会话测试🚀'.repeat(400);
  const host3 = createFakeHost({
    onPrompt(req, {pushSessionEvent}) {
      assert.equal(req.content[0].text, longChinese);
      setTimeout(() => {
        pushSessionEvent(req.sessionId, {type: 'step/start', data: {turn: 9}});
        pushSessionEvent(req.sessionId, {type: 'user/message', data: {source: {kind: 'user', rpcId: req.requestId}}});
        pushSessionEvent(req.sessionId, {
          type: 'assistant/message',
          data: {turn: 9, message: {content: [{type: 'text', text: longChinese}]}},
        });
        pushSessionEvent(req.sessionId, {
          type: 'turn/end',
          data: {turn: 9, reason: {kind: 'aborted', reason: {kind: 'user'}}},
        });
      }, 10);
      return {accepted: true};
    },
  });
  host3.addAgent(SID_A, {status: 'idle'});
  await withServer(host3.ctx, async sock => {
    // Send request split byte-by-byte across multi-byte UTF-8 boundaries directly
    const reqBuf = Buffer.from(JSON.stringify({
      action: 'send', sessionId: SID_A, text: longChinese, requestId: 'utf8-req-1', wait: true,
    }) + '\n', 'utf8');
    const frames = await new Promise((resolvePromise, rejectPromise) => {
      const sockClient = net.connect(sock);
      const chunks = [];
      sockClient.once('connect', () => {
        // Split right inside a 4-byte UTF-8 emoji sequence
        const cut = reqBuf.indexOf(Buffer.from('🚀')) + 2;
        sockClient.write(reqBuf.subarray(0, cut));
        setTimeout(() => sockClient.write(reqBuf.subarray(cut)), 5);
      });
      sockClient.on('data', c => chunks.push(c));
      sockClient.once('end', () => resolvePromise(Buffer.concat(chunks).toString('utf8').trim().split('\n').map(l => JSON.parse(l))));
      sockClient.once('error', rejectPromise);
    });
    assert.equal(frames[0].type, 'accepted');
    assert.equal(frames[1].status, 'aborted');
    assert.equal(frames[1].reply, longChinese);
    assert.match(frames[1].error, /aborted \(user\)/);
  });
});

const ev = (type, data) => ({type, data});
const userMsg = (rpcId, turn) => ev('user/message', {turn, source: {kind: 'user', rpcId}});
const asst = (turn, text) => ev('assistant/message', {turn, message: {content: [{type: 'text', text}]}});
const turnEnd = (turn, reason) => ev('turn/end', {turn, reason});

test('turnOfRequest classifies completed, aborted, running, queued, steered, repeated, and absent', () => {
  assert.deepEqual(
    turnOfRequest([ev('turn/start', {turn: 1}), userMsg('r1', 1), asst(1, 'hi'), turnEnd(1, {kind: 'completed'})], 'r1'),
    {status: 'completed', turn: 1},
  );
  // Aborted after partial assistant text (turn 4, as seen in a real transcript).
  const aborted = turnOfRequest([
    ev('turn/start', {turn: 4}), userMsg('r4', 4), ev('step/start', {turn: 4}),
    asst(4, 'x'.repeat(141)), turnEnd(4, {kind: 'aborted'}),
  ], 'r4');
  assert.deepEqual(aborted, {status: 'aborted', turn: 4, error: 'DSH turn aborted'});
  assert.deepEqual(
    turnOfRequest([ev('turn/start', {turn: 2}), userMsg('r2', 2), asst(2, 'part')], 'r2'),
    {status: 'running', turn: 2},
  );
  // Queued while idle: user message first, its own turn starts afterwards.
  const queued = [ev('turn/start', {turn: 1}), turnEnd(1, 'completed'), userMsg('q', 2)];
  assert.deepEqual(turnOfRequest(queued, 'q'), {status: 'running', turn: null});
  queued.push(ev('turn/start', {turn: 2}), asst(2, 'ok'), turnEnd(2, {kind: 'completed'}));
  assert.deepEqual(turnOfRequest(queued, 'q'), {status: 'completed', turn: 2});
  // Steered into a running turn: belongs to the open turn, not the next one.
  const steered = [
    ev('turn/start', {turn: 3}), userMsg('s', 3), turnEnd(3, {kind: 'error', message: 'boom'}),
    ev('turn/start', {turn: 4}), turnEnd(4, {kind: 'completed'}),
  ];
  assert.deepEqual(turnOfRequest(steered, 's'), {status: 'error', turn: 3, error: 'boom'});
  // Last occurrence wins.
  assert.deepEqual(
    turnOfRequest([
      ev('turn/start', {turn: 1}), userMsg('d', 1), turnEnd(1, {kind: 'aborted'}),
      ev('turn/start', {turn: 2}), userMsg('d', 2), turnEnd(2, {kind: 'completed'}),
    ], 'd'),
    {status: 'completed', turn: 2},
  );
  assert.deepEqual(turnOfRequest([userMsg('other', 1)], 'zz'), {status: 'absent', turn: null});
  assert.deepEqual(turnOfRequest(undefined, 'zz'), {status: 'absent', turn: null});
});

test('turn action reports turn outcome read-only, unknown for unloaded sessions, and rejects bad IDs', async () => {
  const host = createFakeHost();
  host.addAgent(SID_A, {events: [
    ev('turn/start', {turn: 4}), userMsg('ask-1', 4), asst(4, 'partial'), turnEnd(4, {kind: 'aborted'}),
  ]});
  host.addAgent(SID_B, {status: 'running', events: [ev('turn/start', {turn: 1}), userMsg('ask-2', 1)]});
  const noSnapshot = host.addAgent('session-nosnap-1');
  delete noSnapshot.session.snapshotEvents;

  await withServer(host.ctx, async sock => {
    const aborted = await runBridge({action: 'turn', sessionId: SID_A, requestId: 'ask-1', socketPath: sock});
    assert.deepEqual(aborted, {
      ok: true, sessionId: SID_A, requestId: 'ask-1', status: 'aborted', turn: 4, error: 'DSH turn aborted',
    });
    const running = await runBridge({action: 'turn', sessionId: 'dsh:' + SID_B, requestId: 'ask-2', socketPath: sock});
    assert.deepEqual(running, {ok: true, sessionId: SID_B, requestId: 'ask-2', status: 'running', turn: 1});
    host.pushSessionEvent(SID_B, turnEnd(1, {kind: 'completed'}));
    const done = await runBridge({action: 'turn', sessionId: SID_B, requestId: 'ask-2', socketPath: sock});
    assert.equal(done.status, 'completed');
    const absent = await runBridge({action: 'turn', sessionId: SID_A, requestId: 'nope', socketPath: sock});
    assert.deepEqual(absent, {ok: true, sessionId: SID_A, requestId: 'nope', status: 'absent', turn: null});

    const unloaded = await runBridge({action: 'turn', sessionId: 'session-cold-1', requestId: 'x', socketPath: sock});
    assert.equal(unloaded.status, 'unknown');
    assert.equal(unloaded.turn, null);
    assert.ok(unloaded.reason);
    const nosnap = await runBridge({action: 'turn', sessionId: 'session-nosnap-1', requestId: 'x', socketPath: sock});
    assert.equal(nosnap.status, 'unknown');

    await assert.rejects(runBridge({action: 'turn', sessionId: SID_A, requestId: 'bad id', socketPath: sock}), /requestId/);
    await assert.rejects(runBridge({action: 'turn', sessionId: SID_A, socketPath: sock}), /requestId/);
    assert.equal(host.calls.prompt.length, 0);
    assert.equal(host.calls.create.length, 0);
  });
});

test('CLI turn parses SESSION REQUEST_ID and rejects wrong arity and --request-id', async () => {
  const host = createFakeHost();
  host.addAgent(SID_A, {events: [ev('turn/start', {turn: 1}), userMsg('cli-t', 1), turnEnd(1, {kind: 'completed'})]});
  await withServer(host.ctx, async sock => {
    const res = await runCli(['turn', SID_A, 'cli-t', '--socket', sock, '--timeout', '5', '--json']);
    assert.equal(res.status, 0, res.stderr);
    assert.deepEqual(JSON.parse(res.stdout), {ok: true, sessionId: SID_A, requestId: 'cli-t', status: 'completed', turn: 1});
    const text = await runCli(['turn', SID_A, 'missing', '--socket', sock]);
    assert.equal(text.status, 0, text.stderr);
    assert.match(text.stdout, /^absent/);
  });
  assert.equal((await runCli(['turn', SID_A, '--json'])).status, 1);
  assert.equal((await runCli(['turn', SID_A, 'a', 'b', '--json'])).status, 1);
  const flag = await runCli(['turn', SID_A, 'a', '--request-id', 'b', '--json']);
  assert.equal(flag.status, 1);
  assert.match(flag.stderr, /REQUEST_ID/);
  assert.match((await runCli(['--help'])).stdout, /dsh-bridge turn SESSION REQUEST_ID/);
});

test('older plugin without the turn action still fails with an unsupported_action receipt', async () => {
  const host = createFakeHost();
  await withServer(host.ctx, async sock => {
    await assert.rejects(
      runBridge({action: 'turn', sessionId: SID_A, requestId: 'r', socketPath: sock}, (path, payload, opts) => {
        assert.equal(payload.action, 'turn');
        return Promise.reject(Object.assign(new Error('Unsupported action: turn'), {remoteCode: 'unsupported_action'}));
      }),
      err => err instanceof BridgeError && err.receipt.remoteCode === 'unsupported_action',
    );
  });
});

function queued(id, rpcId, text, placement = 'queued') {
  return {id, placement, ...(rpcId ? {rpcId} : {}), content: [{type: 'text', text}]};
}

test('queue lists only our queued entries and treats a null queue as unknown', async () => {
  const host = createFakeHost({queue: [
    queued('i1', 'req-1', 'first '),
    queued('i2', undefined, 'typed by a person'),
    queued('i3', 'req-3', 'steered', 'steering'),
    queued('i4', 'req-4', 'context', 'context'),
    {id: 'i5', placement: 'queued', rpcId: 'req-5', content: [{type: 'text', text: 'a'}, {type: 'image', url: 'x'}, {type: 'text', text: 'b'}]},
    {id: 'i6', placement: 'queued', rpcId: 'req-6', content: [{type: 'text', text: 'one'}, {type: 'text', text: 'two'}]},
  ]});
  host.addAgent(SID_A);
  await withServer(host.ctx, async sock => {
    const listed = await runBridge({action: 'queue', sessionId: 'dsh:' + SID_A, socketPath: sock});
    assert.deepEqual(listed, {ok: true, sessionId: SID_A, known: true, queue: [
      {requestId: 'req-1', text: 'first ', editable: true},
      {requestId: 'req-5', text: 'ab', editable: false},
      {requestId: 'req-6', text: 'onetwo', editable: true},
    ]});
    host.setQueue(null);
    const unknown = await runBridge({action: 'queue', sessionId: SID_A, socketPath: sock});
    assert.equal(unknown.known, false);
    assert.equal(unknown.queue, null);
    host.setQueue([]);
    assert.deepEqual((await runBridge({action: 'queue', sessionId: SID_A, socketPath: sock})).queue, []);
    // No live agent: unknown, and the host is not asked.
    const before = host.calls.state.length;
    const cold = await runBridge({action: 'queue', sessionId: SID_B, socketPath: sock});
    assert.equal(cold.known, false);
    assert.equal(host.calls.state.length, before);
    assert.equal(host.calls.updateQueue.length, 0);
    assert.equal(host.calls.prompt.length, 0);
  });
});

test('queue-update and queue-delete re-read the queue and only touch one queued entry of ours', async () => {
  const host = createFakeHost({queue: [
    queued('i1', 'req-1', 'old'),
    queued('i2', 'req-2', 'keep'),
    queued('i3', 'dup', 'one'),
    queued('i4', 'dup', 'two'),
    queued('i5', 'req-5', 'steered', 'steering'),
    {id: 'i6', placement: 'queued', rpcId: 'req-6', content: [{type: 'text', text: 'a'}, {type: 'image', url: 'x'}]},
  ]});
  host.addAgent(SID_A);
  await withServer(host.ctx, async sock => {
    const call = (action, requestId, text) => runBridge({action, sessionId: SID_A, requestId, text, socketPath: sock});
    const updated = await call('queue-update', 'req-1', 'new text');
    assert.deepEqual(updated, {ok: true, sessionId: SID_A, requestId: 'req-1', updated: true, known: true});
    assert.deepEqual(host.calls.updateQueue, [
      {sessionId: SID_A, itemId: 'i1', action: {kind: 'edit', content: [{type: 'text', text: 'new text'}]}}]);
    assert.equal(host.calls.state.length, 1);
    // Refused without a call: other placement, duplicate request ID, non-text content, no such entry.
    for (const id of ['req-5', 'dup', 'req-none']) {
      assert.equal((await call('queue-update', id, 'x')).updated, false, id);
      assert.equal((await call('queue-delete', id)).deleted, false, id);
    }
    const mixed = await call('queue-update', 'req-6', 'x');
    assert.equal(mixed.updated, false);
    assert.match(mixed.reason, /other than text/);
    assert.equal(host.calls.updateQueue.length, 1);
    const removed = await call('queue-delete', 'req-2');
    assert.deepEqual(removed, {ok: true, sessionId: SID_A, requestId: 'req-2', deleted: true, known: true});
    assert.equal(host.calls.updateQueue[1].action.kind, 'remove');
    assert.equal(host.calls.updateQueue[1].itemId, 'i2');
    await assert.rejects(call('queue-update', 'req-1', '  '), /nonblank/);
  });
});

test('an entry that left the queue is not an error, and an unknown queue is never edited', async () => {
  const host = createFakeHost({queue: [queued('i1', 'req-1', 'x')]});
  host.addAgent(SID_A);
  await withServer(host.ctx, async sock => {
    // The entry starts between the read and the update: the host answers not-found.
    const original = host.ctx.sessionController.updateQueue;
    host.ctx.sessionController.updateQueue = async request => {
      host.setQueue([]);
      return original(request);
    };
    const gone = await runBridge({action: 'queue-delete', sessionId: SID_A, requestId: 'req-1', socketPath: sock});
    assert.equal(gone.deleted, false);
    assert.equal(host.calls.updateQueue.length, 1);
    host.ctx.sessionController.updateQueue = original;
    host.calls.updateQueue.length = 0;
    // Any other host error stays an error.
    host.setQueue([queued('i1', 'req-1', 'x')]);
    host.ctx.sessionController.updateQueue = async () => { throw new Error('boom'); };
    await assert.rejects(runBridge({action: 'queue-delete', sessionId: SID_A, requestId: 'req-1', socketPath: sock}), /boom/);
    host.ctx.sessionController.updateQueue = original;
    // A null queue: neither action calls updateQueue.
    host.setQueue(null);
    for (const action of ['queue-update', 'queue-delete']) {
      const result = await runBridge({action, sessionId: SID_A, requestId: 'req-1', text: 'x', socketPath: sock});
      assert.equal(result.known, false);
      assert.equal(result[action === 'queue-update' ? 'updated' : 'deleted'], false);
    }
    assert.equal(host.calls.updateQueue.length, 0);
  });
});

test('a host without queue controls answers unknown', async () => {
  const host = createFakeHost({queue: [queued('i1', 'req-1', 'x')]});
  host.addAgent(SID_A);
  delete host.ctx.sessionController.state;
  await withServer(host.ctx, async sock => {
    assert.equal((await runBridge({action: 'queue', sessionId: SID_A, socketPath: sock})).known, false);
    assert.equal((await runBridge({action: 'queue-delete', sessionId: SID_A, requestId: 'req-1', socketPath: sock})).deleted, false);
    assert.equal(host.calls.updateQueue.length, 0);
  });
});

test('the CLI takes the queue actions and reads replacement text from stdin', async () => {
  const host = createFakeHost({queue: [queued('i1', 'req-1', 'old')]});
  host.addAgent(SID_A);
  await withServer(host.ctx, async sock => {
    const run = (args, input) => new Promise(resolve => {
      const child = spawn(process.execPath, [ENTRY, ...args, '--json', '--socket', sock], {stdio: ['pipe', 'pipe', 'pipe']});
      let out = '';
      child.stdout.on('data', chunk => { out += chunk; });
      child.on('close', code => resolve({code, out}));
      child.stdin.end(input ?? '');
    });
    const listed = await run(['queue', SID_A]);
    assert.equal(listed.code, 0);
    assert.equal(JSON.parse(listed.out).queue[0].requestId, 'req-1');
    const updated = await run(['queue-update', SID_A, 'req-1', '-'], 'from stdin');
    assert.equal(JSON.parse(updated.out).updated, true);
    assert.equal(host.calls.updateQueue[0].action.content[0].text, 'from stdin');
    assert.equal(JSON.parse((await run(['queue-delete', SID_A, 'req-1'])).out).deleted, true);
    assert.notEqual((await run(['queue-delete', SID_A])).code, 0);
  });
});

const SEND_TOOL = {
  name: 'send', description: 'Send a message.',
  inputSchema: {type: 'object', properties: {to: {type: 'string'}, text: {type: 'string'}}, required: ['to', 'text']},
};

test('a session-dns tool runs as the DSH session that called it', async () => {
  const runs = [];
  const run = async (command, args, options) => {
    runs.push({command, args, input: options.input, signal: options.signal});
    return {code: 0, stdout: JSON.stringify({text: 'sent d1', isError: false}), stderr: ''};
  };
  const tool = sessionDnsTool(['/bin/session-dns'], SEND_TOOL, run);
  assert.equal(tool.name, 'session_dns_send');
  assert.deepEqual(tool.parameters, SEND_TOOL.inputSchema);
  // DSH names the caller, so the tool offers no `self`.
  const withSelf = {...SEND_TOOL, inputSchema: {type: 'object', required: ['to', 'self'],
    properties: {to: {type: 'string'}, self: {type: 'string'}}}};
  assert.deepEqual(sessionDnsTool(['x'], withSelf, run).parameters,
    {type: 'object', required: ['to'], properties: {to: {type: 'string'}}});
  const signal = new AbortController().signal;
  const exec = {agent: {session: {header: {id: SID_A}}}, signal};
  const value = await tool.execute({to: 'room/a', text: "it's -- quoted"}, exec);
  assert.deepEqual(value, {text: 'sent d1'});
  assert.deepEqual(tool.output.render({}, value), [{type: 'text', text: 'sent d1'}]);
  assert.deepEqual(runs[0].command, ['/bin/session-dns']);
  assert.deepEqual(runs[0].args.slice(0, 5), ['mcp', 'call', 'send', '--self', `dsh:${SID_A}`]);
  assert.deepEqual(JSON.parse(runs[0].input), {to: 'room/a', text: "it's -- quoted"});
  assert.equal(runs[0].signal, signal);
  // A refused command is the tool's failure, with the command's words.
  const refused = sessionDnsTool(['x'], SEND_TOOL, async () => (
    {code: 0, stdout: JSON.stringify({text: 'session-dns: alias_not_found: no room/a', isError: true}), stderr: ''}));
  await assert.rejects(refused.execute({}, exec), /alias_not_found/);
  // Output that is not an answer (an old session-dns, a crash) fails with what was printed.
  const broken = sessionDnsTool(['x'], SEND_TOOL, async () => ({code: 2, stdout: '', stderr: 'usage: session-dns'}));
  await assert.rejects(broken.execute({}, exec), /usage: session-dns/);
  // No session, no caller: nothing runs.
  const idle = [];
  const orphan = sessionDnsTool(['x'], SEND_TOOL, async (...call) => { idle.push(call); });
  await assert.rejects(orphan.execute({}, {signal}), /no DSH session/);
  assert.equal(idle.length, 0);
});

test('tools are registered from what session-dns lists, and removed with the plugin', async () => {
  const registered = new Map();
  const warnings = [];
  const ctx = {
    logger: {warn: text => warnings.push(text), info: text => warnings.push(text)},
    tools: {register(definition) {
      registered.set(definition.name, definition);
      return () => registered.delete(definition.name);
    }},
  };
  const listing = {tools: [SEND_TOOL, {name: 'whoami', description: '', inputSchema: {type: 'object'}}, {name: 7}]};
  const run = async (_command, args) => ({code: 0, stdout: args[1] === 'tools' ? JSON.stringify(listing) : '', stderr: ''});
  const dispose = await registerSessionDnsTools(ctx, {sessionDns: '/bin/session-dns'}, run);
  assert.deepEqual([...registered.keys()], ['session_dns_send', 'session_dns_whoami']);
  dispose();
  assert.equal(registered.size, 0);
  // A session-dns without the listing registers nothing and the bridge goes on.
  const old = async () => ({code: 2, stdout: '', stderr: "invalid choice: 'mcp'"});
  (await registerSessionDnsTools(ctx, {sessionDns: '/bin/session-dns'}, old))();
  assert.equal(registered.size, 0);
  assert.match(warnings.at(-1), /listed no tools/);
});

test('the session-dns command comes from the setting, the environment, then the usual places', () => {
  assert.deepEqual(sessionDnsCommand({sessionDns: ' /opt/sd '}, {}), ['/opt/sd']);
  assert.deepEqual(sessionDnsCommand({sessionDns: ['python3', '/x/session-dns']}, {}), ['python3', '/x/session-dns']);
  assert.deepEqual(sessionDnsCommand({}, {SESSION_DNS_COMMAND: '/env/sd'}), ['/env/sd']);
  const dir = fs.mkdtempSync(join(os.tmpdir(), 'dsh-bridge-path-'));
  try {
    fs.writeFileSync(join(dir, 'session-dns'), '#!/bin/sh\n', {mode: 0o755});
    assert.deepEqual(sessionDnsCommand({}, {PATH: `/nonexistent:${dir}`}), [join(dir, 'session-dns')]);
  } finally {
    fs.rmSync(dir, {recursive: true, force: true});
  }
});

test('the real session-dns answers a tool call from a DSH session', async () => {
  const dir = fs.mkdtempSync(join(os.tmpdir(), 'dsh-bridge-tools-'));
  const saved = {...process.env};
  const python = process.env.SESSION_DNS_TEST_PYTHON ?? 'python3';
  const command = [python, fileURLToPath(new URL('../../bin/session-dns', import.meta.url))];
  Object.assign(process.env, {
    SESSION_DNS_DB: join(dir, 'registry.sqlite3'), SESSION_DNS_HOST: 'here', SESSION_DNS_HOSTS: '',
    PYTHONDONTWRITEBYTECODE: '1', CODEX_THREAD_ID: 'someone-else',
  });
  try {
    const registered = new Map();
    const ctx = {logger: {}, tools: {register(definition) { registered.set(definition.name, definition); return () => {}; }}};
    await registerSessionDnsTools(ctx, {sessionDns: command});
    assert.ok(registered.has('session_dns_run') && registered.has('session_dns_send'), [...registered.keys()].join(' '));
    const exec = {agent: {session: {header: {id: SID_A}}}, signal: new AbortController().signal};
    // The caller is the DSH session, not the Codex thread the host process happens to carry.
    const who = await registered.get('session_dns_whoami').execute({}, exec);
    assert.match(who.text, new RegExp(`^Self: dsh:${SID_A} \\| in no room`));
    const version = await registered.get('session_dns_run').execute({argv: ['version']}, exec);
    assert.match(version.text, /mcp/);
    await assert.rejects(registered.get('session_dns_run').execute({argv: ['mcp']}, exec), /not_served/);
    // The caller is the host's word: a call cannot name another session.
    assert.ok(!('self' in registered.get('session_dns_whoami').parameters.properties));
    const other = 'codex:10000000-0000-4000-8000-00000000000b';
    await assert.rejects(registered.get('session_dns_whoami').execute({self: other}, exec), /named by the host/);
    await assert.rejects(registered.get('session_dns_run').execute({argv: ['whoami', '--self', other]}, exec),
      /named by the host/);
    // A call cancelled before it starts runs nothing.
    const cancelled = new AbortController();
    cancelled.abort();
    await assert.rejects(registered.get('session_dns_whoami').execute({}, {...exec, signal: cancelled.signal}),
      /cancelled before it started/);
  } finally {
    for (const key of Object.keys(process.env)) if (!(key in saved)) delete process.env[key];
    Object.assign(process.env, saved);
    fs.rmSync(dir, {recursive: true, force: true});
  }
});

test('apply registers the tools only where DSH has a tool registry', async () => {
  const dir = fs.mkdtempSync(join(os.tmpdir(), 'dsh-bridge-apply-'));
  const saved = process.env.DSH_BRIDGE_SOCKET;
  process.env.DSH_BRIDGE_SOCKET = join(dir, 'bridge.sock');
  try {
    const host = createFakeHost();
    const closers = [];
    const asked = [];
    const ctx = {
      ...host.ctx,
      effect: async fn => { closers.push(await fn()); },
      inject: (services, body) => { asked.push({services, body}); },
    };
    await apply(ctx, {});
    assert.deepEqual(asked.map(item => item.services), [['tools']]);
    // Turned off by the plugin's own setting.
    asked.length = 0;
    for (const close of closers.splice(0)) await close();
    await apply(ctx, {tools: false});
    assert.equal(asked.length, 0);
    for (const close of closers.splice(0)) await close();
  } finally {
    if (saved === undefined) delete process.env.DSH_BRIDGE_SOCKET; else process.env.DSH_BRIDGE_SOCKET = saved;
    fs.rmSync(dir, {recursive: true, force: true});
  }
});

function profiled(host, profile) {
  return {...host.ctx, get: name => (name === 'profileContext' ? {name: profile} : undefined)};
}

test('a second DSH host binds a socket of its own, and requests prefer the session\'s host, then the desktop app', async () => {
  const dir = fs.mkdtempSync(join(os.tmpdir(), 'dshb-two-'));
  const main = join(dir, 'dsh-bridge.sock');
  const web = createFakeHost();
  const desktop = createFakeHost();
  web.addAgent(SID_A);
  const servers = [createBridgeServer(profiled(web, 'web')), createBridgeServer(profiled(desktop, 'desktop'))];
  try {
    // One host: the default socket, and the client asks nobody which to use.
    assert.equal(await bindBridgeSocket(servers[0], {path: main, named: false}, 'web'), main);
    const asked = [];
    const counting = (...call) => { asked.push(call); throw new Error('not expected'); };
    assert.equal(await chooseSocket(main, {action: 'new'}, counting), main);
    assert.equal(asked.length, 0);
    assert.equal((await runBridge({action: 'health', socketPath: main})).profile, 'web');
    // The desktop app starts second: it does not take the socket over, it listens beside it.
    const second = await bindBridgeSocket(servers[1], {path: main, named: false}, 'desktop');
    assert.equal(second, join(dir, 'dsh-bridge-desktop.sock'));
    assert.deepEqual(siblingSocketPaths(main), [second]);
    assert.equal(fs.statSync(second).mode & 0o777, 0o600);
    // New sessions and sessions nobody has loaded go to the desktop app, whichever host started first.
    assert.equal(await chooseSocket(main, {action: 'new'}), second);
    assert.equal(await chooseSocket(main, {action: 'health'}), second);
    assert.equal(await chooseSocket(main, {action: 'send', sessionId: SID_B}), second);
    // A session goes to the host that has it loaded.
    assert.equal(await chooseSocket(main, {action: 'send', sessionId: SID_A}), main);
    desktop.addAgent(SID_B);
    assert.equal(await chooseSocket(main, {action: 'status', sessionId: SID_B}), second);
    // A socket left by a host that is gone is passed over.
    fs.writeFileSync(join(dir, 'dsh-bridge-gone.sock'), '');
    assert.equal(await chooseSocket(main, {action: 'send', sessionId: SID_A}), main);
    // The command line follows the same choice when no socket is named.
    const env = {...process.env, DSH_HOME: dir, DSH_BRIDGE_SOCKET: ''};
    fs.mkdirSync(join(dir, 'dsh-bridge'));
    const viaHome = join(dir, 'dsh-bridge', 'dsh-bridge.sock');
    const third = createBridgeServer(profiled(createFakeHost(), 'desktop'));
    servers.push(third);
    await bindBridgeSocket(third, {path: viaHome, named: false}, 'desktop');
    const health = await new Promise(resolve => {
      const child = spawn(process.execPath, [ENTRY, 'health', '--json'], {env, stdio: ['ignore', 'pipe', 'pipe']});
      let out = '';
      child.stdout.on('data', chunk => { out += chunk; });
      child.on('close', code => resolve({code, out}));
    });
    assert.equal(health.code, 0, health.out);
    assert.equal(JSON.parse(health.out).profile, 'desktop');
    // A socket that was named is not replaced by another.
    const fourth = createBridgeServer(profiled(createFakeHost(), 'web'));
    servers.push(fourth);
    await assert.rejects(bindBridgeSocket(fourth, {path: main, named: true}, 'web'), /bridge_already_running/);
    // No profile name: the process id tells the sockets apart.
    assert.equal(secondarySocketPath(main, undefined), join(dir, `dsh-bridge-${process.pid}.sock`));
    assert.equal(secondarySocketPath(main, '../x y'), join(dir, 'dsh-bridge-xy.sock'));
  } finally {
    for (const server of servers) {
      server.abortAll();
      if (server.listening) await new Promise(resolve => server.close(resolve));
    }
    fs.rmSync(dir, {recursive: true, force: true});
  }
});
