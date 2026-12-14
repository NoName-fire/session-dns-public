import {randomUUID} from 'node:crypto';
import net from 'node:net';
import {isAbsolute} from 'node:path';
import {StringDecoder} from 'node:string_decoder';
import {parseSessionId, siblingSocketPaths, validateRequestId, validateSocketPath} from './protocol.mjs';

export const defaultTimeoutMs = 30 * 60 * 1000;

export class BridgeError extends Error {
  constructor(receipt, cause) {
    super(receipt.error, {cause});
    this.receipt = receipt;
  }
}

function recordSession(receipt, sessionId) {
  receipt.sessionId = parseSessionId(sessionId);
  receipt.sessionView = 'session-view read dsh:' + receipt.sessionId + ' --last 5';
}

function copyMeta(receipt, frame) {
  if (typeof frame.sessionId === 'string' && frame.sessionId) recordSession(receipt, frame.sessionId);
  for (const key of ['delivery', 'requestId', 'agentPreset', 'workspaceId', 'provider', 'model', 'effort', 'title', 'turn']) {
    if (frame[key] !== undefined) receipt[key] = frame[key];
  }
}

function sendSocketRequest(socketPath, request, {timeoutMs, onFrame}) {
  return new Promise((resolvePromise, rejectPromise) => {
    let settled = false;
    let buffer = '';
    const decoder = new StringDecoder('utf8');
    const socket = net.connect(socketPath);
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      socket.destroy();
      const err = new Error('Timed out waiting for DSH host');
      err.code = 'ETIMEDOUT';
      rejectPromise(err);
    }, timeoutMs);

    function finish(fn, value) {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      socket.destroy();
      fn(value);
    }

    function drainLines() {
      let idx;
      while ((idx = buffer.indexOf('\n')) !== -1) {
        const line = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 1);
        if (!line.trim()) continue;
        let frame;
        try {
          frame = JSON.parse(line);
        } catch {
          finish(rejectPromise, new Error('DSH host returned invalid JSON'));
          return;
        }
        try {
          const done = onFrame(frame);
          if (done !== undefined) {
            finish(resolvePromise, done);
            return;
          }
        } catch (err) {
          finish(rejectPromise, err);
          return;
        }
      }
    }

    socket.once('connect', () => {
      socket.write(JSON.stringify(request) + '\n');
    });

    socket.on('data', chunk => {
      buffer += decoder.write(chunk);
      drainLines();
    });

    socket.once('end', () => {
      buffer += decoder.end();
      drainLines();
      if (!settled) finish(rejectPromise, new Error('DSH host closed connection unexpectedly'));
    });

    socket.once('close', () => {
      if (!settled) finish(rejectPromise, new Error('DSH host closed connection unexpectedly'));
    });

    socket.once('error', err => {
      finish(rejectPromise, err);
    });
  });
}

// Transport errors that mean the request never reached a host, so nothing it asked for can have happened.
const unsentCodes = ['ENOENT', 'ECONNREFUSED', 'EACCES'];
const unsentCodesWin32 = [...unsentCodes, 'EPERM'];

// The DSH host a request goes to when several run and none has the session loaded.
export const PREFERRED_PROFILE = 'desktop';
const HOST_PROBE_MS = 1500;

/**
 * Pick the socket for a request that named none. One host: its socket, without a probe. Several (a second
 * host binds `dsh-bridge-<profile>.sock` beside the default, on Windows the pipe `<default pipe>-<profile>`):
 * the host that has the session loaded; else the desktop app's; else the default socket's host; else the
 * first that answers.
 */
export async function chooseSocket(defaultPath, {action, sessionId, platform} = {}, transport = sendSocketRequest,
  siblings = siblingSocketPaths) {
  const others = siblings(defaultPath);
  if (!others.length) return defaultPath;
  const hosts = [];
  for (const socketPath of [defaultPath, ...others]) {
    try {
      const health = await runBridge({action: 'health', socketPath, timeoutMs: HOST_PROBE_MS, platform}, transport);
      if (health.ok) hosts.push({socketPath, profile: health.profile});
    } catch { /* no host behind this socket */ }
  }
  if (!hosts.length) return defaultPath;
  hosts.sort((a, b) => Number(b.profile === PREFERRED_PROFILE) - Number(a.profile === PREFERRED_PROFILE));
  if (sessionId !== undefined && hosts.length > 1 && action !== 'health' && action !== 'new') {
    for (const host of hosts) {
      try {
        const status = await runBridge(
          {action: 'status', sessionId, socketPath: host.socketPath, timeoutMs: HOST_PROBE_MS * 2, platform}, transport);
        if (typeof status.state === 'string' && status.state.startsWith('live')) return host.socketPath;
      } catch { /* this host cannot say */ }
    }
  }
  return hosts[0].socketPath;
}

/** Run one local DSH bridge operation. On Windows (`platform` win32) the socket is a named pipe. */
export async function runBridge({
  action, sessionId, text, cwd, preset, model, effort, title, requestId,
  socketPath, wait = true, timeoutMs = defaultTimeoutMs, platform = process.platform,
}, transport = sendSocketRequest) {
  if (!['health', 'status', 'turn', 'send', 'new', 'queue', 'queue-update', 'queue-delete'].includes(action)) {
    throw new Error('Expected health, status, turn, send, new, queue, queue-update, or queue-delete');
  }
  validateSocketPath(socketPath, platform);
  if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 2 ** 31 - 1) {
    throw new Error('Timeout must be positive and fit a Node timer');
  }
  if (action !== 'new' && (cwd !== undefined || preset !== undefined || model !== undefined || effort !== undefined || title !== undefined)) {
    throw new Error('--cwd, --preset, --model, --effort, and --title are only valid with new');
  }
  if (action === 'send') {
    if (typeof text !== 'string' || !text.trim()) throw new Error('Expected a nonempty prompt');
  }
  if (action === 'turn' || action === 'queue-update' || action === 'queue-delete') validateRequestId(requestId);
  if (action === 'queue-update' && (typeof text !== 'string' || !text.trim())) {
    throw new Error('Expected nonblank replacement text');
  }
  if ((action === 'health' || action === 'status' || action === 'queue' || (action === 'new' && text === undefined)) && requestId !== undefined) {
    throw new Error('--request-id is only valid when sending a prompt');
  }
  if (action === 'new') {
    if (text !== undefined && (typeof text !== 'string' || !text.trim())) {
      throw new Error('Expected a nonempty prompt');
    }
    if (cwd !== undefined && (typeof cwd !== 'string' || !isAbsolute(cwd))) {
      throw new Error('Expected an absolute working directory');
    }
    for (const [label, val] of [['preset', preset], ['model', model], ['effort', effort], ['title', title]]) {
      if (val !== undefined && (typeof val !== 'string' || !val.trim())) {
        throw new Error(`Expected a nonempty ${label}`);
      }
    }
  }

  const receipt = {delivery: 'dsh-host'};
  const payload = {action};
  if (action === 'turn' || action === 'queue-update' || action === 'queue-delete') {
    receipt.sessionId = parseSessionId(sessionId);
    payload.sessionId = receipt.sessionId;
    payload.requestId = validateRequestId(requestId);
    if (action === 'queue-update') payload.text = text;
  }
  if (action === 'queue') {
    receipt.sessionId = parseSessionId(sessionId);
    payload.sessionId = receipt.sessionId;
  }
  if (action === 'status' || action === 'send') {
    recordSession(receipt, sessionId);
    payload.sessionId = receipt.sessionId;
  }
  if (action === 'send' || (action === 'new' && text !== undefined)) {
    const rid = requestId !== undefined ? validateRequestId(requestId) : randomUUID();
    receipt.requestId = rid;
    payload.requestId = rid;
    payload.text = text;
    payload.wait = Boolean(wait);
  }
  if (action === 'new') {
    if (cwd !== undefined) payload.cwd = cwd;
    if (preset !== undefined) payload.preset = preset.trim();
    if (model !== undefined) payload.model = model.trim();
    if (effort !== undefined) payload.effort = effort.trim();
    if (title !== undefined) payload.title = title.trim();
  }

  let accepted = false;
  let pendingWrite = action === 'send' ? 'prompt' : (action === 'new' ? 'create' : undefined);

  try {
    return await transport(socketPath, payload, {
      timeoutMs,
      onFrame(frame) {
        if (!frame || typeof frame !== 'object') {
          throw new Error('DSH host returned an invalid frame');
        }
        copyMeta(receipt, frame);
        if (frame.type === 'error') {
          const err = new Error(frame.error || 'DSH host rejected request');
          err.remoteCode = frame.code;
          throw err;
        }
        if (frame.type === 'accepted') {
          accepted = true;
          pendingWrite = undefined;
          if (!wait) return {...receipt, status: 'queued'};
          return undefined;
        }
        if (frame.type === 'result') {
          pendingWrite = undefined;
          if (action === 'health') {
            return {
              ok: Boolean(frame.ok), version: frame.version, delivery: 'dsh-host',
              ...(Array.isArray(frame.actions) ? {actions: frame.actions} : {}),
              ...(typeof frame.profile === 'string' && frame.profile ? {profile: frame.profile} : {}),
            };
          }
          if (action === 'queue') {
            // queue is null when the host cannot say what waits: unknown, never empty.
            return {
              ok: true, sessionId: receipt.sessionId, known: frame.known === true,
              queue: Array.isArray(frame.queue) ? frame.queue : null,
              ...(frame.reason !== undefined ? {reason: frame.reason} : {}),
            };
          }
          if (action === 'queue-update' || action === 'queue-delete') {
            const key = action === 'queue-update' ? 'updated' : 'deleted';
            return {
              ok: true, sessionId: receipt.sessionId, requestId: payload.requestId, [key]: frame[key] === true,
              known: frame.known === true,
              ...(frame.reason !== undefined ? {reason: frame.reason} : {}),
            };
          }
          if (action === 'turn') {
            if (typeof frame.status !== 'string' || !frame.status) {
              throw new Error('DSH host returned no turn status');
            }
            return {
              ok: true,
              sessionId: receipt.sessionId,
              requestId: payload.requestId,
              status: frame.status,
              turn: frame.turn ?? null,
              ...(frame.error !== undefined ? {error: frame.error} : {}),
              ...(frame.reason !== undefined ? {reason: frame.reason} : {}),
            };
          }
          if (action === 'status') {
            return {
              ...receipt,
              state: frame.state,
              reason: frame.reason,
              ...(frame.cwd !== undefined ? {cwd: frame.cwd} : {}),
              ...(frame.origin !== undefined ? {origin: frame.origin} : {}),
              ...(frame.archived !== undefined ? {archived: frame.archived} : {}),
              ...(frame.known !== undefined ? {known: frame.known} : {}),
            };
          }
          if (action === 'new' && text === undefined) {
            if (frame.status !== 'created' || !receipt.sessionId) {
              throw new Error('DSH host did not confirm session creation');
            }
            return {...receipt, status: 'created'};
          }
          const status = frame.status || (frame.ok ? 'completed' : 'error');
          if (status !== 'completed') {
            throw new BridgeError({
              ...receipt,
              status,
              ...(frame.reply !== undefined ? {reply: frame.reply} : {}),
              error: frame.error || `DSH turn ${status}`,
            });
          }
          return {...receipt, status: 'completed', reply: frame.reply ?? ''};
        }
        throw new Error(`Unexpected frame type from DSH host: ${String(frame.type)}`);
      },
    });
  } catch (error) {
    if (error instanceof BridgeError) throw error;
    const isTimeout = error?.code === 'ETIMEDOUT';
    // A connect that failed sent nothing. On Windows EPERM too: it is how a pipe that denies this user access
    // refuses. Elsewhere EPERM leaves the write unconfirmed, as it always has.
    const unsent = platform === 'win32' ? unsentCodesWin32 : unsentCodes;
    if (error?.remoteCode) {
      receipt.remoteCode = error.remoteCode;
    } else if (!accepted && pendingWrite && !unsent.includes(error?.code)) {
      receipt.unconfirmed = pendingWrite;
    }
    throw new BridgeError({
      ...receipt,
      status: isTimeout ? 'timed_out' : 'error',
      error: error?.message || String(error),
    }, error);
  }
}
