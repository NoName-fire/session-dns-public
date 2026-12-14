/** Local-only DSH bridge Cordis Host plugin: reuses the active host, never opens a second session writer. */
import {spawn} from 'node:child_process';
import {randomUUID} from 'node:crypto';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import {delimiter, dirname, isAbsolute, join, resolve, win32} from 'node:path';
import {
  defaultSocketPath, extractAssistantText, parseSessionId, secondarySocketPath,
  turnEndKind, turnEndMessage, turnOfRequest, validateRequestId, validateSocketPath,
} from '../lib/protocol.mjs';

export const name = 'dsh-bridge';
export const inject = ['agents', 'sessionController'];
export const PROTOCOL_VERSION = 1;
// What this plugin can do beyond send/new/status/turn; health lists it so a loaded older plugin shows up.
export const ACTIONS = ['health', 'status', 'turn', 'send', 'new', 'queue', 'queue-update', 'queue-delete'];
const QUEUE_ITEM_GONE = 'session/queue-item-not-found';
const MAX_REQUEST_BYTES = 2 * 1024 * 1024;
const MAX_TEXT_BYTES = 1024 * 1024;
const PRE_REQUEST_TIMEOUT_MS = 10_000;
// The session-dns tools this plugin registers in DSH are named with this prefix.
export const TOOL_PREFIX = 'session_dns_';
// One call's limit inside session-dns, and DSH's own deadline for the tool a little above it.
const TOOL_CALL_SECONDS = 240;
const TOOL_TIMEOUT_MS = (TOOL_CALL_SECONDS + 30) * 1000;
const TOOL_LIST_TIMEOUT_MS = 20_000;
const MAX_TOOL_OUTPUT_BYTES = 4 * 1024 * 1024;
// After the request to end, how long a session-dns process has before it is killed. It needs a few seconds to
// end the command it started.
const TOOL_STOP_GRACE_MS = 8_000;

/** The socket to bind: {path, named}. `named` is false for the default, which a second host may not get. */
function readConfiguredSocket(pluginConfig) {
  if (process.env.DSH_BRIDGE_SOCKET?.trim()) return {path: process.env.DSH_BRIDGE_SOCKET.trim(), named: true};
  if (typeof pluginConfig?.socket === 'string' && pluginConfig.socket.trim()) {
    return {path: pluginConfig.socket.trim(), named: true};
  }
  try {
    const configUrl = new URL('../config/paths.json', import.meta.url);
    const config = JSON.parse(fs.readFileSync(configUrl, 'utf8'));
    if (typeof config?.socket === 'string' && config.socket.trim()) return {path: config.socket.trim(), named: true};
  } catch {
    // Unstaged checkout or no generated config/paths.json: fall back to $DSH_HOME default.
  }
  return {path: defaultSocketPath(), named: false};
}

/** The DSH profile this host booted (desktop, web, ...), or undefined when the host does not say. */
export function hostProfile(ctx) {
  try {
    const name = ctx.get?.('profileContext')?.name;
    return typeof name === 'string' && name ? name : undefined;
  } catch {
    return undefined;
  }
}

/**
 * Bind the bridge socket. Two DSH hosts can run at once (the desktop app and `dsh web`): the second finds the
 * default socket answered and binds `dsh-bridge-<profile>.sock` beside it (on Windows the pipe
 * `<default pipe>-<profile>`). A socket that was named is never replaced by another. Resolves the path that
 * was bound.
 */
export async function bindBridgeSocket(server, {path, named}, profile, platform = process.platform) {
  try {
    await bindSocket(server, path, platform);
    return path;
  } catch (error) {
    if (named || error?.message !== 'bridge_already_running') throw error;
  }
  const secondary = secondarySocketPath(path, profile);
  await bindSocket(server, secondary, platform);
  return secondary;
}

function bridgeError(code, message, meta) {
  const error = new Error(message);
  error.bridgeCode = code;
  if (meta) error.bridgeMeta = meta;
  return error;
}

function getOptionalService(ctx, serviceName) {
  if (typeof ctx.get === 'function') {
    const svc = ctx.get(serviceName);
    if (svc !== undefined) return svc;
  }
  return ctx[serviceName];
}

function normalizeRealPath(targetPath) {
  try {
    return fs.realpathSync(targetPath);
  } catch {
    return resolve(targetPath);
  }
}

function findMatchingWorkspace(ctx, cwd) {
  const registry = getOptionalService(ctx, 'workspaceRegistry');
  if (!registry || typeof registry.list !== 'function') return undefined;
  const target = normalizeRealPath(cwd);
  for (const workspace of registry.list() ?? []) {
    if (
      typeof workspace?.id === 'string' && workspace.id
      && typeof workspace?.path === 'string'
      && normalizeRealPath(workspace.path) === target
    ) {
      return workspace;
    }
  }
  return undefined;
}

function optionalNonEmptyString(value, fieldName) {
  if (value === undefined) return undefined;
  if (typeof value !== 'string' || !value.trim()) {
    throw bridgeError('invalid_request', `Expected a nonempty string for ${fieldName}`);
  }
  return value.trim();
}

function resolveModelSelection(ctx, model, effort) {
  let provider;
  let modelId;
  if (model !== undefined) {
    const slash = model.indexOf('/');
    if (slash !== -1) {
      if (slash === 0 || slash === model.length - 1 || model.indexOf('/', slash + 1) !== -1) {
        throw bridgeError('invalid_model', 'Expected model or provider/model');
      }
      provider = model.slice(0, slash);
      modelId = model.slice(slash + 1);
    } else {
      modelId = model;
    }
  }
  const defaults = getOptionalService(ctx, 'agentDefaultModel')?.currentSelection?.();
  if (!provider) provider = defaults?.provider || 'deepseek-official';
  if (!modelId) modelId = defaults?.model;
  if (!modelId) {
    throw bridgeError('missing_model', 'Specify --model when default model is unavailable');
  }
  return {
    provider,
    model: modelId,
    ...(effort ? {reasoningEffort: effort} : {}),
  };
}

function createTurnObserver(ctx, sessionId, requestId) {
  let currentTurn = null;
  let targetTurn = null;
  let lastText = '';
  let settled = false;
  let resolveTurn;
  const promise = new Promise(r => { resolveTurn = r; });

  function finish(outcome) {
    if (settled) return;
    settled = true;
    dispose();
    resolveTurn(outcome);
  }

  function processEvent(event) {
    if (!event || typeof event !== 'object' || settled) return;
    const {type, data} = event;
    if (type === 'turn/start') {
      const turn = data?.turn;
      if (turn !== undefined && turn !== null) currentTurn = turn;
      if (targetTurn === null) lastText = '';
    } else if (type === 'step/start') {
      const turn = data?.turn;
      if (currentTurn === null && turn !== undefined && turn !== null) currentTurn = turn;
    } else if (type === 'user/message') {
      const source = data?.source;
      if (source?.kind === 'user' && source?.rpcId === requestId && targetTurn === null && currentTurn !== null) {
        targetTurn = currentTurn;
        lastText = '';
      }
    } else if (type === 'assistant/message') {
      if (targetTurn !== null && data?.turn === targetTurn) {
        const text = extractAssistantText(event);
        if (text) lastText = text;
      }
    } else if (type === 'turn/end') {
      const turn = data?.turn;
      if (targetTurn !== null && turn === targetTurn) {
        const kind = turnEndKind(data?.reason);
        finish({
          status: kind === 'completed' ? 'completed' : kind,
          turn: targetTurn,
          reply: lastText,
          error: kind === 'completed' ? undefined : turnEndMessage(data?.reason),
        });
        return;
      }
      if (turn === currentTurn) currentTurn = null;
    }
  }

  function initOpenTurn(agent) {
    const events = agent?.session?.snapshotEvents?.();
    if (!Array.isArray(events)) return;
    let scanTurn = null;
    for (const event of events) {
      if (!event || typeof event !== 'object') continue;
      if (event.type === 'turn/start') {
        scanTurn = event.data?.turn ?? null;
      } else if (event.type === 'step/start') {
        if (scanTurn === null && event.data?.turn !== undefined && event.data?.turn !== null) {
          scanTurn = event.data.turn;
        }
      } else if (event.type === 'turn/end') {
        if (event.data?.turn === scanTurn) scanTurn = null;
      }
    }
    if (currentTurn === null && scanTurn !== null) currentTurn = scanTurn;
  }

  function replayAfterPrompt() {
    if (settled) return;
    const events = ctx.agents?.get?.(sessionId)?.session?.snapshotEvents?.();
    if (!Array.isArray(events)) return;
    let scanTurn = null;
    let foundTurn = null;
    let foundText = '';
    let foundEnded = false;
    let foundEndReason;
    for (const event of events) {
      if (!event || typeof event !== 'object') continue;
      if (event.type === 'turn/start') {
        scanTurn = event.data?.turn ?? null;
      } else if (event.type === 'step/start') {
        if (scanTurn === null && event.data?.turn !== undefined && event.data?.turn !== null) {
          scanTurn = event.data.turn;
        }
      } else if (event.type === 'user/message') {
        const source = event.data?.source;
        if (source?.kind === 'user' && source?.rpcId === requestId && scanTurn !== null) {
          // Always bind to the latest matching occurrence in the snapshot.
          foundTurn = scanTurn;
          foundText = '';
          foundEnded = false;
          foundEndReason = undefined;
        }
      } else if (event.type === 'assistant/message') {
        if (foundTurn !== null && !foundEnded && event.data?.turn === foundTurn) {
          const text = extractAssistantText(event);
          if (text) foundText = text;
        }
      } else if (event.type === 'turn/end') {
        if (foundTurn !== null && !foundEnded && event.data?.turn === foundTurn) {
          foundEnded = true;
          foundEndReason = event.data?.reason;
        }
        if (event.data?.turn === scanTurn) scanTurn = null;
      }
    }
    if (foundTurn !== null && foundEnded) {
      const kind = turnEndKind(foundEndReason);
      finish({
        status: kind === 'completed' ? 'completed' : kind,
        turn: foundTurn,
        reply: foundText,
        error: kind === 'completed' ? undefined : turnEndMessage(foundEndReason),
      });
      return;
    }
    if (foundTurn !== null && targetTurn === null) {
      targetTurn = foundTurn;
      lastText = foundText;
    }
    if (currentTurn === null && scanTurn !== null) currentTurn = scanTurn;
  }

  const disposes = [];
  if (typeof ctx.on === 'function') {
    const d1 = ctx.on('session/event', (session, event) => {
      if (session?.id === sessionId) processEvent(event);
    }, {global: true});
    if (typeof d1 === 'function') disposes.push(d1);
    const d2 = ctx.on('session/disposed', session => {
      const id = typeof session === 'string' ? session : session?.id;
      if (id === sessionId) {
        finish({status: 'error', turn: targetTurn, reply: lastText, error: 'DSH session was disposed before turn completed'});
      }
    }, {global: true});
    if (typeof d2 === 'function') disposes.push(d2);
  }

  function dispose() {
    while (disposes.length) {
      const fn = disposes.pop();
      try { fn(); } catch { /* ignore */ }
    }
  }

  // Only inspect open-turn state pre-prompt; never settle before prompt() accepts.
  initOpenTurn(ctx.agents?.get?.(sessionId));

  return {promise, replayAfterPrompt, dispose};
}

function sendLine(socket, payload) {
  if (!socket.destroyed && socket.writable) {
    socket.write(JSON.stringify(payload) + '\n');
  }
}

function formatError(error) {
  const code = (typeof error?.bridgeCode === 'string' && error.bridgeCode)
    || (typeof error?.code === 'string' && error.code)
    || error?.name
    || 'request_rejected';
  const message = typeof error?.message === 'string' && error.message
    ? error.message
    : 'DSH bridge request failed';
  const meta = error?.bridgeMeta && typeof error.bridgeMeta === 'object' ? error.bridgeMeta : {};
  return {code, message, meta};
}

function itemText(item) {
  const parts = Array.isArray(item?.content) ? item.content : [];
  return parts.filter(part => part?.type === 'text' && typeof part.text === 'string').map(part => part.text).join('');
}

function itemIsPlainText(item) {
  const parts = Array.isArray(item?.content) ? item.content : [];
  return parts.length > 0 && parts.every(part => part?.type === 'text' && typeof part.text === 'string');
}

/**
 * Read the session's queue afresh. Returns {items} with only the entries this bridge queued (placement
 * 'queued' and a request ID), or {unknown: reason} when the host cannot say: no live agent, no queue
 * (null is unknown, never empty) or a host without the queue controls. Never loads a session.
 */
async function readQueue(ctx, sessionId, signal) {
  const controller = ctx.sessionController;
  if (typeof controller?.state !== 'function' || typeof controller?.updateQueue !== 'function') {
    return {unknown: 'This DSH host does not offer queue controls.'};
  }
  if (!ctx.agents?.get?.(sessionId)) return {unknown: 'No live agent loaded in DSH host.'};
  const state = await controller.state({sessionId}, signal ?? new AbortController().signal);
  if (!Array.isArray(state?.queue)) return {unknown: 'DSH host reports no queue for this session.'};
  return {
    items: state.queue.filter(item => item && item.placement === 'queued'
      && typeof item.rpcId === 'string' && item.rpcId && typeof item.id === 'string' && item.id),
  };
}

async function handleQueue(ctx, req, emit, signal) {
  const sessionId = parseSessionId(req.sessionId);
  const base = {type: 'result', ok: true, delivery: 'dsh-host', sessionId};
  const read = await readQueue(ctx, sessionId, signal);
  if (req.action === 'queue') {
    if (read.unknown) emit({...base, known: false, queue: null, reason: read.unknown});
    else {
      emit({...base, known: true, queue: read.items.map(item => (
        {requestId: item.rpcId, text: itemText(item), editable: itemIsPlainText(item)}))});
    }
    return;
  }
  const requestId = validateRequestId(req.requestId);
  const edit = req.action === 'queue-update';
  const key = edit ? 'updated' : 'deleted';
  if (edit && (typeof req.text !== 'string' || !req.text.trim())) {
    throw bridgeError('invalid_text', 'Expected nonblank replacement text');
  }
  const result = {...base, requestId};
  if (read.unknown) {
    // Nothing is called: updateQueue could wake a cold session.
    emit({...result, [key]: false, known: false, reason: read.unknown});
    return;
  }
  // Exactly one queued entry of this request: anything else is not ours to touch.
  const matches = read.items.filter(item => item.rpcId === requestId);
  if (matches.length !== 1) {
    emit({...result, [key]: false, known: true,
      reason: matches.length ? 'More than one queued entry carries this request ID.' : 'No queued entry carries this request ID.'});
    return;
  }
  const [item] = matches;
  if (edit && !itemIsPlainText(item)) {
    emit({...result, updated: false, known: true, reason: 'The queued entry has content other than text.'});
    return;
  }
  try {
    const action = edit ? {kind: 'edit', content: [{type: 'text', text: req.text}]} : {kind: 'remove'};
    const done = await ctx.sessionController.updateQueue({sessionId, itemId: item.id, action});
    emit({...result, [key]: done?.accepted === true, known: true});
  } catch (error) {
    // The entry started or was removed between the read and the call.
    if (error?.code === QUEUE_ITEM_GONE || String(error?.message ?? '').includes(QUEUE_ITEM_GONE)) {
      emit({...result, [key]: false, known: true, reason: 'The queued entry already left the queue.'});
      return;
    }
    throw error;
  }
}

export async function handleBridgeRequest(ctx, req, emit, signal) {
  if (!req || typeof req !== 'object' || Array.isArray(req)) {
    throw bridgeError('invalid_request', 'Expected a JSON object request');
  }

  if (req.action === 'health') {
    const profile = hostProfile(ctx);
    emit({type: 'result', ok: true, version: PROTOCOL_VERSION, delivery: 'dsh-host', actions: ACTIONS,
      ...(profile ? {profile} : {})});
    return;
  }

  if (req.action === 'queue' || req.action === 'queue-update' || req.action === 'queue-delete') {
    await handleQueue(ctx, req, emit, signal);
    return;
  }

  if (req.action === 'status') {
    const sessionId = parseSessionId(req.sessionId);
    const live = ctx.agents?.get?.(sessionId);
    if (live) {
      const state = live.status === 'running' ? 'live:running' : 'live:idle';
      emit({
        type: 'result',
        ok: true,
        delivery: 'dsh-host',
        sessionId,
        state,
        reason: state === 'live:running'
          ? 'DSH host reports an active turn.'
          : 'DSH host holds an idle live agent.',
        ...(live.session?.header?.cwd ? {cwd: live.session.header.cwd} : {}),
        ...(live.session?.header?.origin ? {origin: live.session.header.origin} : {}),
      });
      return;
    }
    const registry = getOptionalService(ctx, 'workspaceRegistry');
    const archived = Array.isArray(registry?.archivedSessionIds)
      && registry.archivedSessionIds.includes(sessionId);
    if (archived) {
      emit({
        type: 'result',
        ok: true,
        delivery: 'dsh-host',
        sessionId,
        state: 'offline',
        archived: true,
        reason: 'DSH host reports the session is archived.',
      });
      return;
    }
    if (typeof registry?.sessionKnown === 'function') {
      const known = await registry.sessionKnown(sessionId);
      emit({
        type: 'result',
        ok: true,
        delivery: 'dsh-host',
        sessionId,
        state: 'offline',
        known: Boolean(known),
        reason: known
          ? 'DSH host knows the persisted session; no live agent is loaded.'
          : 'DSH host has no record of this session.',
      });
      return;
    }
    emit({
      type: 'result',
      ok: true,
      delivery: 'dsh-host',
      sessionId,
      state: 'offline',
      reason: 'No live agent loaded in DSH host.',
    });
    return;
  }

  if (req.action === 'turn') {
    // Read-only: inspects an already-loaded session's events; never loads or prompts a session.
    const sessionId = parseSessionId(req.sessionId);
    const requestId = validateRequestId(req.requestId);
    const live = ctx.agents?.get?.(sessionId);
    const base = {type: 'result', ok: true, delivery: 'dsh-host', sessionId, requestId};
    if (!live) {
      emit({...base, status: 'unknown', reason: 'No live agent loaded in DSH host.'});
      return;
    }
    const snapshot = typeof live.session?.snapshotEvents === 'function' ? live.session.snapshotEvents() : undefined;
    if (!Array.isArray(snapshot)) {
      emit({...base, status: 'unknown', reason: 'DSH host session does not expose snapshotEvents.'});
      return;
    }
    emit({...base, ...turnOfRequest(snapshot, requestId)});
    return;
  }

  if (req.action === 'new') {
    const cwd = req.cwd;
    if (cwd !== undefined && (typeof cwd !== 'string' || !isAbsolute(cwd))) {
      throw bridgeError('invalid_cwd', 'Expected an absolute working directory');
    }
    const preset = optionalNonEmptyString(req.preset, 'preset');
    const model = optionalNonEmptyString(req.model, 'model');
    const effort = optionalNonEmptyString(req.effort, 'effort');
    const title = optionalNonEmptyString(req.title, 'title');
    const hasText = req.text !== undefined;
    if (hasText && (typeof req.text !== 'string' || !req.text.trim() || Buffer.byteLength(req.text, 'utf8') > MAX_TEXT_BYTES)) {
      throw bridgeError('invalid_prompt', 'Expected a nonempty prompt within size limits');
    }
    if (!hasText && req.requestId !== undefined) {
      throw bridgeError('invalid_request', 'requestId is only valid when sending an initial prompt');
    }
    // Validate model selection and requestId BEFORE creating any session to avoid orphans.
    const selectionReq = (model || effort) ? resolveModelSelection(ctx, model, effort) : undefined;
    const requestId = hasText ? (req.requestId !== undefined ? validateRequestId(req.requestId) : randomUUID()) : undefined;

    const createParams = {};
    let matchedWorkspace;
    if (cwd) {
      matchedWorkspace = findMatchingWorkspace(ctx, cwd);
      if (matchedWorkspace) createParams.workspaceId = matchedWorkspace.id;
      else createParams.cwd = cwd;
    }
    if (preset) createParams.agentPreset = preset;

    let created;
    try {
      created = await ctx.sessionController.create(createParams);
    } catch (error) {
      if (typeof error?.data?.sessionId === 'string' && error.data.sessionId) {
        error.bridgeMeta = {delivery: 'dsh-host', sessionId: error.data.sessionId};
      }
      throw error;
    }

    const sessionId = parseSessionId(created?.sessionId);
    const meta = {
      delivery: 'dsh-host',
      sessionId,
      ...(created?.agentPreset ? {agentPreset: created.agentPreset} : {}),
      ...(matchedWorkspace?.id ? {workspaceId: matchedWorkspace.id} : {}),
    };

    try {
      if (selectionReq) {
        const selected = await ctx.sessionController.selectModel({sessionId, ...selectionReq});
        const sel = selected?.selected ?? selectionReq;
        if (sel.provider) meta.provider = sel.provider;
        if (sel.model) meta.model = sel.model;
        if (sel.reasoningEffort) meta.effort = String(sel.reasoningEffort);
      }

      const desiredTitle = title ?? (!hasText ? 'DSH bridge' : undefined);
      if (desiredTitle && typeof ctx.sessionController.rename === 'function') {
        try {
          await ctx.sessionController.rename({sessionId, title: desiredTitle});
          meta.title = desiredTitle;
        } catch (error) {
          if (title) throw error;
        }
      }

      if (!hasText) {
        emit({type: 'result', ok: true, status: 'created', ...meta});
        return;
      }

      await dispatchPrompt(ctx, sessionId, req.text, requestId, req.wait !== false, meta, emit, signal);
    } catch (error) {
      error.bridgeMeta = {...meta, ...(error.bridgeMeta || {})};
      throw error;
    }
    return;
  }

  if (req.action === 'send') {
    const sessionId = parseSessionId(req.sessionId);
    if (typeof req.text !== 'string' || !req.text.trim() || Buffer.byteLength(req.text, 'utf8') > MAX_TEXT_BYTES) {
      throw bridgeError('invalid_prompt', 'Expected a nonempty prompt within size limits');
    }
    const requestId = req.requestId !== undefined ? validateRequestId(req.requestId) : randomUUID();
    const live = ctx.agents?.get?.(sessionId);
    if (live?.session?.header?.origin === 'subagent') {
      throw bridgeError('subagent_session_rejected', 'Refusing to send directly to a subagent session');
    }
    await dispatchPrompt(ctx, sessionId, req.text, requestId, req.wait !== false, {
      delivery: 'dsh-host',
      sessionId,
    }, emit, signal);
    return;
  }

  throw bridgeError('unsupported_action', `Unsupported action: ${String(req.action)}`);
}

async function dispatchPrompt(ctx, sessionId, text, requestId, wait, meta, emit, signal) {
  const promptSignal = signal ?? new AbortController().signal;
  const observer = wait ? createTurnObserver(ctx, sessionId, requestId) : null;
  let resolveAbort;
  const onAbort = () => {
    observer?.dispose();
    if (resolveAbort) resolveAbort(null);
  };
  promptSignal.addEventListener('abort', onAbort, {once: true});
  try {
    const result = await ctx.sessionController.prompt({
      sessionId,
      requestId,
      mode: 'queue',
      content: [{type: 'text', text}],
    }, promptSignal);
    if (result?.accepted !== true) {
      throw bridgeError('prompt_not_accepted', 'DSH host did not accept prompt', meta);
    }
    emit({type: 'accepted', ok: true, status: 'queued', requestId, ...meta});
    if (!wait) return;

    observer.replayAfterPrompt();
    const abortPromise = new Promise(r => {
      resolveAbort = r;
      if (promptSignal.aborted) r(null);
    });
    const outcome = await Promise.race([observer.promise, abortPromise]);
    if (!outcome) return;
    emit({
      type: 'result',
      ok: outcome.status === 'completed',
      status: outcome.status,
      requestId,
      ...meta,
      ...(outcome.turn !== null && outcome.turn !== undefined ? {turn: outcome.turn} : {}),
      ...(outcome.reply !== undefined ? {reply: outcome.reply} : {}),
      ...(outcome.error ? {error: outcome.error} : {}),
    });
  } finally {
    promptSignal.removeEventListener('abort', onAbort);
    observer?.dispose();
  }
}

export function createBridgeServer(ctx) {
  const activeControllers = new Set();
  const activeSockets = new Set();
  const server = net.createServer(socket => {
    let chunks = [];
    let totalBytes = 0;
    let submitted = false;
    const controller = new AbortController();
    activeControllers.add(controller);
    activeSockets.add(socket);

    const cleanup = () => {
      activeControllers.delete(controller);
      activeSockets.delete(socket);
      chunks = [];
      totalBytes = 0;
      if (!controller.signal.aborted) controller.abort();
    };
    socket.on('close', cleanup);
    socket.on('error', cleanup);
    socket.setTimeout(PRE_REQUEST_TIMEOUT_MS, () => {
      if (!submitted) {
        submitted = true;
        chunks = [];
        totalBytes = 0;
        sendLine(socket, {type: 'error', ok: false, code: 'request_timeout', error: 'Timed out waiting for request line'});
        socket.destroy();
      }
    });

    socket.on('data', chunk => {
      if (submitted) return;
      const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk, 'utf8');
      totalBytes += buf.length;
      if (totalBytes > MAX_REQUEST_BYTES) {
        submitted = true;
        chunks = [];
        totalBytes = 0;
        sendLine(socket, {type: 'error', ok: false, code: 'request_too_large', error: 'Request exceeds size limit'});
        socket.destroy();
        return;
      }
      const nl = buf.indexOf(0x0a);
      if (nl === -1) {
        chunks.push(buf);
        return;
      }
      submitted = true;
      socket.setTimeout(0);
      chunks.push(buf.subarray(0, nl));
      const line = Buffer.concat(chunks).toString('utf8');
      chunks = [];
      totalBytes = 0;

      Promise.resolve()
        .then(() => JSON.parse(line))
        .then(req => handleBridgeRequest(ctx, req, payload => sendLine(socket, payload), controller.signal))
        .then(() => { if (!socket.destroyed) socket.end(); })
        .catch(error => {
          const formatted = formatError(error);
          ctx.logger?.warn?.(`dsh-bridge request failed: ${formatted.code}: ${formatted.message}`);
          sendLine(socket, {type: 'error', ok: false, code: formatted.code, error: formatted.message, ...formatted.meta});
          if (!socket.destroyed) socket.end();
        });
    });
  });

  server.abortAll = () => {
    for (const controller of activeControllers) {
      if (!controller.signal.aborted) controller.abort();
    }
    activeControllers.clear();
    for (const socket of activeSockets) {
      if (!socket.destroyed) socket.destroy();
    }
    activeSockets.clear();
  };
  return server;
}

function listen(server, socketPath) {
  return new Promise((resolveListen, rejectListen) => {
    server.once('error', rejectListen);
    server.listen(socketPath, () => {
      server.off('error', rejectListen);
      resolveListen();
    });
  });
}

/**
 * Listen on `socketPath`. A Unix socket is made private (0600) in a private directory, and one left by a host
 * that is gone is replaced. A named pipe (Windows) exists only while a server holds it, so there is nothing to
 * create, replace or chmod: a name in use is another host's.
 */
export async function bindSocket(server, socketPath, platform = process.platform) {
  validateSocketPath(socketPath, platform);
  if (platform === 'win32') {
    try {
      await listen(server, socketPath);
    } catch (error) {
      if (error?.code === 'EADDRINUSE') throw new Error('bridge_already_running', {cause: error});
      throw error;
    }
    return;
  }
  const parentDir = dirname(socketPath);
  fs.mkdirSync(parentDir, {recursive: true, mode: 0o700});
  let existingStat = null;
  try {
    existingStat = fs.lstatSync(socketPath);
  } catch (err) {
    if (err.code !== 'ENOENT') throw err;
  }
  if (existingStat) {
    if (!existingStat.isSocket()) {
      throw new Error(`Refusing to overwrite non-socket path: ${socketPath}`);
    }
    await new Promise((resolveProbe, rejectProbe) => {
      const probe = net.connect(socketPath);
      probe.setTimeout(1000, () => { probe.destroy(); rejectProbe(new Error('bridge_probe_timeout')); });
      probe.once('connect', () => { probe.destroy(); rejectProbe(new Error('bridge_already_running')); });
      probe.once('error', error => {
        probe.destroy();
        if (error.code === 'ECONNREFUSED' || error.code === 'ENOENT') {
          try {
            fs.unlinkSync(socketPath);
            resolveProbe();
          } catch (unlinkErr) {
            if (unlinkErr.code === 'ENOENT') resolveProbe();
            else rejectProbe(unlinkErr);
          }
        } else {
          rejectProbe(error);
        }
      });
    });
  }
  await new Promise((resolveListen, rejectListen) => {
    server.once('error', rejectListen);
    server.listen(socketPath, () => {
      server.off('error', rejectListen);
      try {
        fs.chmodSync(socketPath, 0o600);
        resolveListen();
      } catch (chmodErr) {
        server.close(() => rejectListen(chmodErr));
      }
    });
  });
}

/** Stop serving `socketPath`: a Unix socket file is removed; a named pipe (Windows) goes with its server. */
export function releaseSocket(socketPath, platform = process.platform) {
  if (platform === 'win32') return;
  try {
    if (fs.lstatSync(socketPath).isSocket()) fs.unlinkSync(socketPath);
  } catch { /* ignore */ }
}

function isFile(path) {
  try {
    return fs.statSync(path).isFile();
  } catch {
    return false;
  }
}

/** The session-dns command as [program, ...arguments]: the plugin's `sessionDns` setting, SESSION_DNS_COMMAND,
 * the generated config/paths.json, then `session-dns` on PATH or in ~/.local/bin. Undefined when none is found.
 * On Windows (`platform` win32) the last two are `session-dns.exe` on PATH (and `.com` as PATHEXT orders them)
 * and `%USERPROFILE%\.local\bin\session-dns.exe`; a .cmd or .bat is never taken, as Node runs those only
 * through a shell, which would parse the arguments. `exists` tells whether a file is there. */
export function sessionDnsCommand(config, env = process.env, {platform = process.platform, exists = isFile} = {}) {
  const given = config?.sessionDns ?? env.SESSION_DNS_COMMAND;
  if (Array.isArray(given) && given.length && given.every(word => typeof word === 'string' && word)) return [...given];
  if (typeof given === 'string' && given.trim()) return [given.trim()];
  try {
    const paths = JSON.parse(fs.readFileSync(new URL('../config/paths.json', import.meta.url), 'utf8'));
    if (typeof paths?.sessionDns === 'string' && paths.sessionDns.trim()) return [paths.sessionDns.trim()];
  } catch { /* no generated config */ }
  if (platform === 'win32') {
    const extensions = (env.PATHEXT || '.COM;.EXE').split(';').map(ext => ext.trim().toLowerCase())
      .filter(ext => ext === '.exe' || ext === '.com');
    const names = (extensions.length ? extensions : ['.exe']).map(ext => 'session-dns' + ext);
    const home = env.USERPROFILE?.trim() || os.homedir();
    // Only folders with a drive and a root, or a UNC share: \tools and C:tools depend on the current directory.
    const directories = (env.PATH ?? '').split(';').map(entry => entry.trim().replace(/^"(.*)"$/, '$1'))
      .filter(entry => /^(?:[A-Za-z]:[\\/]|[\\/]{2}[^\\/])/.test(entry));
    for (const directory of directories) {
      for (const name of names) {
        const candidate = win32.join(directory, name);
        if (exists(candidate)) return [candidate];
      }
    }
    const installed = win32.join(home, '.local', 'bin', 'session-dns.exe');
    return exists(installed) ? [installed] : undefined;
  }
  const places = [...(env.PATH ?? '').split(delimiter).filter(Boolean), join(os.homedir(), '.local', 'bin')];
  for (const place of places) {
    const candidate = join(place, 'session-dns');
    try {
      fs.accessSync(candidate, fs.constants.X_OK);
      return [candidate];
    } catch { /* next */ }
  }
  return undefined;
}

/** Run session-dns once: resolves {code, stdout, stderr}. Ends the child when `signal` aborts or `timeoutMs` passes. */
function runSessionDns(command, args, {input = '', signal, timeoutMs} = {}) {
  return new Promise((resolveRun, rejectRun) => {
    // A session-dns that inherits another harness's session variables would name the wrong caller.
    const env = {...process.env};
    for (const name of ['CODEX_THREAD_ID', 'CLAUDE_CODE_SESSION_ID', 'ANTIGRAVITY_CONVERSATION_ID', 'DSH_SESSION_ID']) {
      delete env[name];
    }
    if (signal?.aborted) {
      rejectRun(new Error('session-dns: the call was cancelled before it started.'));
      return;
    }
    const child = spawn(command[0], [...command.slice(1), ...args], {env, stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true});
    const chunks = {stdout: [], stderr: []};
    let size = 0;
    let settled = false;
    let killer;
    // SIGTERM lets `mcp call` end the command it started; a process that ignores it is killed.
    const stop = () => {
      try { child.kill('SIGTERM'); } catch { /* gone */ }
      killer ??= setTimeout(() => { try { child.kill('SIGKILL'); } catch { /* gone */ } }, TOOL_STOP_GRACE_MS);
    };
    const timer = timeoutMs ? setTimeout(stop, timeoutMs) : undefined;
    signal?.addEventListener?.('abort', stop, {once: true});
    const finish = (fn, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      clearTimeout(killer);
      signal?.removeEventListener?.('abort', stop);
      fn(value);
    };
    for (const name of ['stdout', 'stderr']) {
      child[name].on('data', chunk => {
        size += chunk.length;
        if (size > MAX_TOOL_OUTPUT_BYTES) stop();
        else chunks[name].push(chunk);
      });
    }
    child.on('error', error => finish(rejectRun, error));
    child.on('close', code => finish(resolveRun, {
      code, stdout: Buffer.concat(chunks.stdout).toString('utf8'), stderr: Buffer.concat(chunks.stderr).toString('utf8'),
    }));
    child.stdin.on('error', () => { /* the child ended before reading */ });
    child.stdin.end(input);
  });
}

/** One DSH tool for one session-dns tool. The caller is the session whose agent runs the call, as DSH names it. */
export function sessionDnsTool(command, tool, run = runSessionDns) {
  // No `self`: the host names the caller, and `mcp call --self` refuses a call that names another.
  const {self: _self, ...properties} = tool.inputSchema?.properties ?? {};
  const parameters = {...tool.inputSchema, properties};
  if (Array.isArray(parameters.required)) parameters.required = parameters.required.filter(name => name !== 'self');
  return {
    name: `${TOOL_PREFIX}${tool.name}`,
    description: tool.description ?? '',
    parameters,
    output: {
      schema: {type: 'object', properties: {text: {type: 'string'}}, required: ['text'], additionalProperties: false},
      render: (_args, value) => [{type: 'text', text: value.text}],
    },
    timeoutMs: TOOL_TIMEOUT_MS,
    async execute(args, exec) {
      const sessionId = exec?.agent?.session?.header?.id;
      if (typeof sessionId !== 'string' || !sessionId) throw new Error('session-dns: this call has no DSH session.');
      const done = await run(command, ['mcp', 'call', tool.name, '--self', `dsh:${sessionId}`,
        '--call-timeout', String(TOOL_CALL_SECONDS)], {
        input: JSON.stringify(args ?? {}), signal: exec.signal, timeoutMs: TOOL_TIMEOUT_MS,
      });
      let answer;
      try {
        answer = JSON.parse(done.stdout);
      } catch {
        throw new Error((done.stderr || done.stdout).trim() || `session-dns ended with status ${done.code}.`);
      }
      if (typeof answer?.text !== 'string') throw new Error('session-dns returned no text.');
      // DSH records a thrown error as the tool's failed result, with this text.
      if (answer.isError) throw new Error(answer.text);
      return {text: answer.text};
    },
  };
}

/** Ask session-dns for its tools and register each in DSH. Resolves a function that removes them; registers
 * nothing (and says why in the log) when session-dns is missing or too old to list tools. */
export async function registerSessionDnsTools(ctx, config, run = runSessionDns, signal = undefined) {
  const command = sessionDnsCommand(config);
  if (!command) {
    ctx.logger?.info?.('dsh-bridge: no session-dns command found; its tools are not registered');
    return () => {};
  }
  let listed;
  try {
    const done = await run(command, ['mcp', 'tools'], {timeoutMs: TOOL_LIST_TIMEOUT_MS, signal});
    listed = JSON.parse(done.stdout).tools;
    if (!Array.isArray(listed)) throw new Error('no tool list');
  } catch (error) {
    ctx.logger?.warn?.(`dsh-bridge: ${command[0]} listed no tools (${error?.message ?? error}); none registered`);
    return () => {};
  }
  const disposers = [];
  const dispose = () => { while (disposers.length) { try { disposers.pop()(); } catch { /* ignore */ } } };
  try {
    for (const tool of listed) {
      if (typeof tool?.name !== 'string' || typeof tool.inputSchema !== 'object') continue;
      const registered = ctx.tools.register(sessionDnsTool(command, tool, run));
      if (typeof registered === 'function') disposers.push(registered);
    }
  } catch (error) {
    dispose();
    ctx.logger?.warn?.(`dsh-bridge: session-dns tools were not registered: ${error?.message ?? error}`);
  }
  return dispose;
}

export async function apply(ctx, config) {
  const configured = readConfiguredSocket(config);
  // The tools need DSH's tool registry; the bridge itself does not, so a host without one still gets the socket.
  if (config?.tools !== false && typeof ctx.inject === 'function') {
    ctx.inject(['tools'], async inner => {
      // Unloading the plugin while session-dns is still listing ends that listing.
      const listing = new AbortController();
      inner.effect(() => () => listing.abort());
      await inner.effect(async () => registerSessionDnsTools(inner, config, undefined, listing.signal));
    });
  }
  await ctx.effect(async () => {
    const server = createBridgeServer(ctx);
    const socketPath = await bindBridgeSocket(server, configured, hostProfile(ctx));
    if (socketPath !== configured.path) {
      ctx.logger?.info?.(`dsh-bridge: another DSH host has ${configured.path}; this one listens on ${socketPath}`);
    }
    return () => new Promise(resolveClose => {
      server.abortAll();
      server.close(() => {
        releaseSocket(socketPath);
        resolveClose();
      });
    });
  });
}
