import {randomUUID} from 'node:crypto';
import {isAbsolute} from 'node:path';
import {clientName, connect, RpcError} from './rpc.mjs';

// What this bridge writes into a thread it creates (thread/start threadSource), so that it recognises the
// thread later whatever originator the App Server recorded.
const threadSource = 'session-dns';
// Originators of threads created through the managed daemon by this toolchain. The App Server stamps new
// threads with the name of the client that initialized it first, which is this bridge or the Python client.
const ownOriginators = new Set([clientName, 'session-dns']);

const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
export const defaultTimeoutMs = 30 * 60 * 1000;

export class BridgeError extends Error {
  constructor(receipt, cause) {
    super(receipt.error, {cause});
    this.receipt = receipt;
  }
}

async function isLoaded(rpc, threadId) {
  const cursors = new Set();
  let cursor;
  do {
    const page = await rpc.request('thread/loaded/list', {cursor, limit: 100});
    if (!Array.isArray(page?.data)) throw new Error('Invalid thread/loaded/list response');
    if (page.data.includes(threadId)) return true;
    cursor = page.nextCursor;
    if (cursor && (typeof cursor !== 'string' || cursors.has(cursor))) {
      throw new Error('Invalid thread/loaded/list cursor');
    }
    cursors.add(cursor);
  } while (cursor);
  return false;
}

async function resumeOrSelectQueue(rpc, threadId, desktopQueue) {
  if (desktopQueue && !(await isLoaded(rpc, threadId))) {
    const {thread} = await rpc.request('thread/read', {threadId, includeTurns: false});
    if (thread?.id !== threadId || thread.ephemeral !== false ||
        typeof thread.path !== 'string' || !isAbsolute(thread.path)) {
      throw new Error('Desktop queue requires a matching persistent thread with an absolute rollout path');
    }
    // A thread of ours is resumed here. Any other unloaded thread belongs to the app that created it, which
    // takes messages from the thread's queue once it loads the thread.
    if (thread.threadSource !== threadSource && !ownOriginators.has(thread.originator)) {
      return 'desktop-queue';
    }
  }
  let thread;
  try {
    ({thread} = await rpc.request('thread/resume', {threadId, excludeTurns: true}));
  } catch (error) {
    // Another process holds the thread's writer, such as the Desktop app once it has opened a thread this
    // bridge created. That process takes messages from the thread's queue, so add to the queue without resuming.
    if (desktopQueue && /already has an active writer/.test(error?.message ?? '')) return 'desktop-queue';
    throw error;
  }
  if (thread?.id !== threadId) throw new Error('thread/resume returned a different thread');
  return 'app-server';
}

// The server may emit the entire turn before it acknowledges queue/add.
// Only the echoed user-message ID establishes ownership of a turn.
function observeTurn(receipt) {
  const finished = Promise.withResolvers();
  let finalText;
  let unphasedText;
  function collect(item) {
    if (item?.type !== 'agentMessage' || typeof item.text !== 'string') return;
    if (item.phase === 'final_answer') finalText = item.text;
    if (item.phase == null) unphasedText = item.text;
  }
  function onNotification({method, params}) {
    if (!receipt.threadId || params?.threadId !== receipt.threadId || !receipt.clientUserMessageId) return;
    if (method === 'item/started' || method === 'item/completed') {
      const {item, turnId} = params;
      if (!receipt.turnId && item?.type === 'userMessage' && item.clientId === receipt.clientUserMessageId &&
          typeof turnId === 'string' && turnId) receipt.turnId = turnId;
      if (receipt.turnId && turnId === receipt.turnId && method === 'item/completed') collect(item);
    } else if (method === 'turn/completed' && receipt.turnId && params.turn?.id === receipt.turnId) {
      const turn = params.turn;
      for (const item of turn.items ?? []) collect(item);
      finished.resolve({status: turn.status, reply: finalText ?? unphasedText ?? '', error: turn.error?.message});
    }
  }
  return {finished, onNotification};
}

function parseThreadId(value) {
  if (typeof value !== 'string') throw new Error('Expected a Codex thread UUID');
  let raw = value.trim();
  if (raw.startsWith('codex://threads/')) {
    try {
      raw = decodeURIComponent(new URL(raw).pathname).replace(/^\/+|\/+$/g, '');
    } catch {
      throw new Error('Invalid Codex thread link');
    }
  } else if (raw.startsWith('codex:')) {
    raw = raw.slice(6);
  }
  if (!uuid.test(raw)) throw new Error('Expected a Codex thread UUID');
  return raw.toLowerCase();
}

function recordThread(receipt, threadId) {
  receipt.threadId = parseThreadId(threadId);
  receipt.sessionView = 'session-view read codex:' + receipt.threadId + ' --last 5';
}

async function connectWithAutoStart(connectRpc, socketPath, connectOptions, startDaemon, signal) {
  try {
    return await connectRpc(socketPath, connectOptions);
  } catch (error) {
    const code = error?.code ?? error?.cause?.code;
    if (typeof startDaemon !== 'function' || signal.aborted || !['ENOENT', 'ECONNREFUSED'].includes(code)) {
      throw error;
    }
    try {
      await startDaemon({signal});
    } catch (startError) {
      if (signal.aborted) throw signal.reason;
      throw new Error(`App Server socket unavailable (${code}) and daemon auto-start failed: ${startError.message}`, {
        cause: startError,
      });
    }
    signal.throwIfAborted();
    return await connectRpc(socketPath, connectOptions);
  }
}

/**
 * Run one local bridge operation. The caller owns socket selection and any retry decision. `transport` and
 * `codex` go to connect: on Windows the socket is reached through `<codex> app-server proxy`.
 */
export async function runBridge({
  action, threadId, text, cwd, model, effort, name, socketPath, desktopQueue, startDaemon, wait = true,
  timeoutMs = defaultTimeoutMs, transport, codex,
}, connectRpc = connect) {
  if (!['send', 'new', 'rename'].includes(action)) throw new Error('Expected send, new, or rename');
  if (typeof socketPath !== 'string' || !isAbsolute(socketPath)) throw new Error('Expected an absolute socket path');
  if (typeof desktopQueue !== 'boolean') throw new Error('Expected a desktop_queue setting');
  if (text !== undefined || action === 'send') {
    if (typeof text !== 'string' || !text.trim()) throw new Error('Expected a nonempty prompt');
  }
  if (action === 'rename' && text !== undefined) throw new Error('rename does not take a prompt');
  if (action !== 'new' && cwd !== undefined) throw new Error('--cwd is only valid with new');
  if (action !== 'new' && (model !== undefined || effort !== undefined)) {
    throw new Error('--model and --effort are only valid with new');
  }
  if (action === 'send' && name !== undefined) throw new Error('--name is only valid with new or rename');
  if ((action === 'rename' || name !== undefined) && (typeof name !== 'string' || !name.trim())) {
    throw new Error('Expected a nonempty --name');
  }
  const title = name?.trim();
  if (cwd !== undefined && !isAbsolute(cwd)) throw new Error('Expected an absolute working directory');
  if (model !== undefined && (typeof model !== 'string' || !model.trim())) {
    throw new Error('Expected a nonempty model name');
  }
  if (effort !== undefined && (typeof effort !== 'string' || !effort.trim())) {
    throw new Error('Expected a nonempty reasoning effort');
  }
  if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 2 ** 31 - 1) {
    throw new Error('Timeout must be positive and fit a Node timer');
  }

  const receipt = {};
  if (action !== 'new') recordThread(receipt, threadId);
  if (text !== undefined) receipt.clientUserMessageId = randomUUID();
  const {finished, onNotification} = observeTurn(receipt);
  const controller = new AbortController();
  const {signal} = controller;
  const deadline = new Error('Timed out waiting for Codex');
  const timer = setTimeout(() => controller.abort(deadline), timeoutMs);
  signal.addEventListener('abort', () => finished.resolve(null), {once: true});
  let rpc;
  let pendingWrite;
  try {
    rpc = await connectWithAutoStart(connectRpc, socketPath, {
      signal, onNotification, onDisconnect: error => controller.abort(error),
      ...(transport === undefined ? {} : {transport}), ...(codex === undefined ? {} : {codex}),
    }, startDaemon, signal);
    if (action === 'rename') {
      // Persisted threads can be named directly, including while unloaded.
      receipt.delivery = 'app-server';
      pendingWrite = 'thread/name/set';
      await rpc.request(pendingWrite, {threadId: receipt.threadId, name: title});
      return {...receipt, name: title, status: 'renamed'};
    }
    if (action === 'new') {
      receipt.delivery = 'app-server';
      pendingWrite = 'thread/start';
      const startParams = {ephemeral: false, cwd: cwd ?? process.cwd(), threadSource};
      if (model !== undefined) startParams.model = model.trim();
      if (effort !== undefined) startParams.config = {model_reasoning_effort: effort.trim()};
      const started = await rpc.request('thread/start', startParams);
      const {thread} = started;
      recordThread(receipt, thread.id);
      if (typeof started.model === 'string' && started.model) receipt.model = started.model;
      if (typeof started.reasoningEffort === 'string' && started.reasoningEffort) {
        receipt.effort = started.reasoningEffort;
      }
      pendingWrite = undefined;
      if (thread.ephemeral !== false) throw new Error('thread/start did not return a persistent thread');
      if (title !== undefined || text === undefined) {
        // An empty thread has no rollout until its first persistent write.
        pendingWrite = 'thread/name/set';
        await rpc.request(pendingWrite, {threadId: receipt.threadId, name: title ?? 'Codex bridge'});
        pendingWrite = undefined;
        if (title !== undefined) receipt.name = title;
      }
      if (text === undefined) return {...receipt, status: 'created'};
    } else {
      receipt.delivery = await resumeOrSelectQueue(rpc, receipt.threadId, desktopQueue);
    }
    signal.throwIfAborted();
    pendingWrite = 'thread/queue/add';
    const {queuedSubmission} = await rpc.request(pendingWrite, {
      threadId: receipt.threadId, clientUserMessageId: receipt.clientUserMessageId, input: [{type: 'text', text}],
    });
    if (typeof queuedSubmission?.id !== 'string' || !queuedSubmission.id ||
        (queuedSubmission.clientUserMessageId != null && queuedSubmission.clientUserMessageId !== receipt.clientUserMessageId)) {
      throw new Error('Invalid thread/queue/add acknowledgment');
    }
    receipt.queue_id = queuedSubmission.id;
    pendingWrite = undefined;
    if (!wait || receipt.delivery === 'desktop-queue') return {...receipt, status: 'queued'};

    const turn = await finished.promise;
    if (!turn) throw signal.reason;
    if (turn.status !== 'completed') {
      const status = ['failed', 'interrupted'].includes(turn.status) ? turn.status : 'error';
      throw new BridgeError({...receipt, status, reply: turn.reply, error: turn.error ?? 'Codex turn ' + turn.status});
    }
    return {...receipt, status: 'completed', reply: turn.reply};
  } catch (error) {
    if (error instanceof BridgeError) throw error;
    const cause = signal.reason ?? error;
    if (error instanceof RpcError) receipt.rpcCode = error.code;
    else if (pendingWrite) receipt.unconfirmed = pendingWrite;
    throw new BridgeError({...receipt, status: cause === deadline ? 'timed_out' : 'error', error: cause.message}, cause);
  } finally {
    clearTimeout(timer);
    rpc?.close();
  }
}
