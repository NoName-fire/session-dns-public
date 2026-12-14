import {execFile, spawn} from 'node:child_process';
import {lstatSync, statSync} from 'node:fs';
import {request as httpRequest} from 'node:http';
import {win32} from 'node:path';
import {Duplex} from 'node:stream';

const fallbackTimeoutMs = 8_000;
const maxPayloadSize = 8 * 1024 * 1024;
// After the client ends the proxy's stdin, how long the proxy has to exit by itself before it is killed.
const proxyStopGraceMs = 1_000;
export const clientName = 'waystone-codex-bridge';

export class RpcError extends Error {
  constructor(method, {code, message, data}) {
    super(method + ': ' + message);
    this.code = code;
    this.data = data;
  }
}

/** How connect reaches the App Server when no transport is named: Node cannot open an AF_UNIX socket on
 * Windows (libuv takes the path for a named pipe there), so it goes through `codex app-server proxy`. */
export function defaultTransport(platform = process.platform) {
  return platform === 'win32' ? 'proxy' : 'unix';
}

function isFile(path) {
  try {
    return statSync(path).isFile();
  } catch {
    return false;
  }
}

/**
 * The codex program to run. Elsewhere it is used as configured. On Windows it must be the native codex.exe:
 * Node runs a .cmd or .bat (such as npm's codex.cmd) only through a shell, and the shell would parse the
 * prompt. A configured absolute path is used as it is; a name (default codex.exe) is looked up on PATH.
 */
export function codexProgram(configured, {platform = process.platform, env = process.env, exists = isFile} = {}) {
  if (platform !== 'win32') return configured;
  const name = typeof configured === 'string' && configured.trim() ? configured.trim() : 'codex.exe';
  // Windows drops trailing dots and spaces from a file name: codex.cmd. runs as codex.cmd.
  if (/\.(?:cmd|bat)[. ]*$/i.test(name)) {
    throw new Error(`codex-bridge: ${name} is a batch file; set codex in config/paths.json to the native codex.exe`);
  }
  if (win32.isAbsolute(name)) return name;
  if (/[\\/]/.test(name)) throw new Error(`codex-bridge: the codex program must be an absolute path or a name: ${name}`);
  const file = win32.extname(name) ? name : name + '.exe';
  for (const entry of (env.PATH ?? '').split(';')) {
    const directory = entry.trim().replace(/^"(.*)"$/, '$1');
    if (!rootedFolder(directory)) continue;
    const candidate = win32.join(directory, file);
    if (exists(candidate)) return candidate;
  }
  throw new Error(`codex-bridge: ${file} not found on PATH; set codex in config/paths.json`);
}

/**
 * Whether a PATH entry names one folder wherever the process runs: a drive and a root (C:\tools) or a UNC share.
 * A root-relative \tools lies on the drive of the current directory, and C:tools in the current directory of C:,
 * so neither is searched (win32.isAbsolute counts \tools as absolute).
 */
function rootedFolder(directory) {
  return /^(?:[A-Za-z]:[\\/]|[\\/]{2}[^\\/])/.test(directory);
}

// The High and System mandatory labels: the token of an elevated (administrator) process carries one of them.
const ELEVATED_LABELS = ['S-1-16-12288', 'S-1-16-16384'];

/**
 * Why this process must not start the managed Codex daemon, or undefined. On Windows an elevated process would
 * start a daemon that every Codex client of the user then shares with administrator rights; Codex refuses that
 * as well, but after it has been asked, and without saying who asked. When elevation cannot be told, the start is
 * refused too. `groups` gives the output of `whoami /groups /fo csv /nh`, whose SIDs do not depend on the
 * language of Windows. `signal` ends the question early.
 */
export async function daemonStartRefusal({platform = process.platform, groups = tokenGroups, signal} = {}) {
  if (platform !== 'win32') return undefined;
  const advice = 'start it from a non-elevated terminal: codex app-server daemon start';
  let text;
  try {
    text = String(await groups({signal}));
  } catch (error) {
    return `could not tell whether this process is elevated (${error.message}); ${advice}`;
  }
  if (!text.includes('S-1-16-')) return `could not tell whether this process is elevated; ${advice}`;
  if (ELEVATED_LABELS.some(label => text.includes(label))) {
    return 'this process is elevated (administrator), and every Codex client would share a daemon it started; ' +
      advice;
  }
  return undefined;
}

function tokenGroups({signal} = {}) {
  const whoami = win32.join(process.env.SystemRoot || 'C:\\Windows', 'System32', 'whoami.exe');
  return new Promise((resolve, reject) => {
    execFile(whoami, ['/groups', '/fo', 'csv', '/nh'],
      {windowsHide: true, timeout: 10_000, maxBuffer: 1024 * 1024, ...(signal ? {signal} : {})},
      (error, stdout) => (error ? reject(error) : resolve(stdout)));
  });
}

const daemonStartTimeoutMs = 30_000;

/**
 * The bridge's daemon starter: `startDaemon` for runBridge. It asks `refusal` first and runs
 * `codex app-server daemon start` (through `run`) only when that has no objection; a refusal rejects with
 * `not started: <why>`.
 */
export function startManagedDaemon(codexPath, {refusal = daemonStartRefusal, run = runDaemonStart} = {}) {
  return async ({signal} = {}) => {
    const why = await refusal({signal});
    if (why) throw new Error('not started: ' + why);
    await run(codexPath, signal);
  };
}

function runDaemonStart(codexPath, signal) {
  return new Promise((resolveStart, rejectStart) => {
    const startSignal = signal ? AbortSignal.any([signal, AbortSignal.timeout(daemonStartTimeoutMs)]) :
      AbortSignal.timeout(daemonStartTimeoutMs);
    execFile(codexPath, ['app-server', 'daemon', 'start'], {
      signal: startSignal, maxBuffer: 1024 * 1024, windowsHide: true,
    }, (error, _stdout, stderr) => {
      if (!error) return resolveStart();
      const detail = typeof stderr === 'string' ? stderr.trim().split(/\r?\n/).filter(Boolean).at(-1) : '';
      rejectStart(new Error(detail || error.message, {cause: error}));
    });
  });
}

function proxyFailure(codex, {code, signal, spawnError}, stderr, connected) {
  if (spawnError) {
    // Not ENOENT: a missing codex is no reason to start the daemon with it.
    return Object.assign(new Error(`codex app-server proxy could not start (${codex}): ${spawnError.message}`),
      {code: 'ERR_CODEX_PROXY', cause: spawnError});
  }
  const detail = stderr.split(/\r?\n/).map((line) => line.trim()).filter(Boolean).at(-1);
  const how = signal ? 'was ended by ' + signal : code === 0 ? 'closed before the App Server answered' :
    'exited with status ' + code;
  const error = new Error(`codex app-server proxy ${how}${detail ? ': ' + detail : ''}`);
  error.code = 'ERR_CODEX_PROXY';
  // A proxy that could not reach the socket says so in its last line, as Rust prints the OS error. These codes
  // let the caller start the managed daemon, as it does when a Unix socket connect fails the same way.
  if (!connected && detail) {
    if (/\(os error (?:61|111|10061)\)|connection refused|actively refused/i.test(detail)) error.code = 'ECONNREFUSED';
    else if (/\(os error (?:2|3)\)|no such file|cannot find the (?:file|path)/i.test(detail)) error.code = 'ENOENT';
  }
  return error;
}

/**
 * A stream over the stdio of `<codex> app-server proxy --sock <socketPath>`, which pipes it to the App Server's
 * Unix socket. Destroying the stream kills the proxy; when the proxy fails, the stream fails with its last
 * stderr line. destroySoon ends the proxy's stdin and lets it exit, as a socket's destroySoon ends the socket.
 */
function proxyStream(codex, socketPath) {
  try {
    lstatSync(socketPath);
  } catch (error) {
    // As connecting to a Unix socket that is not there fails, so the caller may start the daemon.
    if (error.code === 'ENOENT') throw error;
  }
  const child = spawn(codex, ['app-server', 'proxy', '--sock', socketPath], {
    stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true,
  });
  let stderr = '';
  let received = false;
  let ended;
  let graceTimer;
  const waiting = [];
  const stream = new Duplex({
    allowHalfOpen: false,
    read() {
      child.stdout.resume();
    },
    write(chunk, _encoding, callback) {
      child.stdin.write(chunk, (error) => {
        if (!error) return callback();
        // The proxy is gone: its exit says why better than the broken pipe does.
        afterEnd(() => callback(ended.failure ?? new Error('codex app-server proxy has exited', {cause: error})));
      });
    },
    final(callback) {
      // Node destroys a child's stdin when the child exits, and ending a destroyed stream never calls back.
      let done = false;
      const complete = () => {
        if (done) return;
        done = true;
        callback();
      };
      if (!child.stdin.destroyed) child.stdin.end(complete);
      afterEnd(complete);
    },
    destroy(error, callback) {
      clearTimeout(graceTimer);
      if (!ended) child.kill();
      for (const pipe of [child.stdin, child.stdout, child.stderr]) pipe.destroy();
      callback(error);
    },
  });
  function afterEnd(fn) {
    if (ended) fn();
    else waiting.push(fn);
  }
  function finish(outcome) {
    if (ended) return;
    const failed = outcome.spawnError || outcome.signal || outcome.code !== 0 || !received;
    ended = {failure: failed ? proxyFailure(codex, outcome, stderr, received) : undefined};
    clearTimeout(graceTimer);
    for (const fn of waiting.splice(0)) fn();
    if (stream.destroyed) return;
    if (ended.failure) stream.destroy(ended.failure);
    else stream.push(null);
  }
  child.stdin.on('error', () => { /* reported through the write callback or the exit */ });
  child.stdout.on('data', (chunk) => {
    received = true;
    if (!stream.push(chunk)) child.stdout.pause();
  });
  child.stderr.setEncoding('utf8');
  child.stderr.on('data', (text) => {
    stderr = (stderr + text).slice(-4096);
  });
  child.once('error', (spawnError) => finish({spawnError}));
  // Close comes after the exit and the end of all output, so the whole of stderr is known by then.
  child.once('close', (code, signal) => finish({code, signal}));
  stream.destroySoon = () => {
    stream.end();
    const stop = () => {
      graceTimer = setTimeout(() => stream.destroy(), proxyStopGraceMs);
    };
    if (stream.writableFinished) stop();
    else stream.once('finish', stop);
  };
  return stream;
}

// Undici's WebSocket handles the protocol. The dispatcher only routes the HTTP Upgrade over a Unix socket, or
// over the proxy's stdio, and hands the resulting stream back to it.
function upgradeDispatcher(connection, onError) {
  let request;
  let socket;
  return {
    webSocketOptions: {maxPayloadSize},
    dispatch({method, path, headers}, handler) {
      // Undici 7 uses legacy callbacks; Undici 8 passes a controller to each callback.
      const modern = typeof handler.onRequestStart === 'function';
      const controller = {abort: (reason) => (socket ?? request).destroy(reason), rawHeaders: null};
      const upgradeHeaders = new Headers(headers);
      upgradeHeaders.delete('sec-websocket-extensions');
      upgradeHeaders.set('connection', 'Upgrade');
      upgradeHeaders.set('upgrade', 'websocket');
      request = httpRequest({
        ...connection, method, path, headers: Object.fromEntries(upgradeHeaders),
      });
      request.on('error', (error) => {
        if (modern) handler.onResponseError(controller, error);
        else handler.onError(error);
        onError(error);
      });
      request.on('response', (response) => {
        request.destroy(new Error(`App Server rejected WebSocket Upgrade (HTTP ${response.statusCode})`));
      });
      request.once('upgrade', (response, upgraded, head) => {
        socket = upgraded;
        socket.pause();
        if (head.length) socket.unshift(head);
        socket.on('error', onError);
        const rawHeaders = response.rawHeaders.map((value) => Buffer.from(value, 'latin1'));
        if (modern) {
          controller.rawHeaders = rawHeaders;
          handler.onRequestUpgrade(controller, response.statusCode, response.headers, socket);
        } else {
          handler.onUpgrade(response.statusCode, rawHeaders, socket);
        }
      });
      if (modern) handler.onRequestStart(controller);
      else handler.onConnect(controller.abort);
      request.end();
      return true;
    },
    resume() {
      socket.resume();
    },
    disconnect(graceful = false) {
      if (socket) {
        if (graceful) socket.destroySoon();
        else socket.destroy();
      } else {
        request?.destroy();
      }
    },
  };
}

/**
 * Open the App Server's control socket and initialize. `transport` is 'unix' (Node connects to the socket) or
 * 'proxy' (`<codex> app-server proxy --sock <socketPath>` connects, and Node speaks over its stdio); the
 * default is defaultTransport().
 */
export async function connect(socketPath, {
  signal, onNotification, onDisconnect, transport: via = defaultTransport(), codex,
} = {}) {
  function abortError() {
    return signal.reason instanceof Error ? signal.reason :
      new Error('App Server connection aborted', {cause: signal.reason});
  }

  if (signal?.aborted) throw abortError();
  // Node can silently truncate overlong Unix addresses. Windows' AF_UNIX has the same 108-byte sun_path.
  const socketPathLimit = process.platform === 'darwin' ? 103 : 107;
  if (typeof socketPath !== 'string' || !socketPath || socketPath.includes('\0') ||
      Buffer.byteLength(socketPath) > socketPathLimit) {
    throw new Error(`Invalid App Server Unix socket path (expected 1–${socketPathLimit} bytes without NUL)`);
  }
  let connection;
  if (via === 'unix') {
    connection = {socketPath, agent: false};
  } else if (via === 'proxy') {
    if (typeof codex !== 'string' || !codex) throw new Error('The proxy transport needs the codex program');
    // No agent: http then takes the connection from createConnection.
    connection = {createConnection: () => proxyStream(codex, socketPath)};
  } else {
    throw new Error(`Unknown App Server transport: ${via}`);
  }

  const opened = Promise.withResolvers();
  const pending = new Map();
  let nextId = 0;
  let initialized = false;
  let failure;
  const transport = upgradeDispatcher(connection, stop);
  const client = new WebSocket('ws://localhost/', {dispatcher: transport});
  const openingTimer = setTimeout(() => stop(new Error('App Server WebSocket Upgrade timed out')), fallbackTimeoutMs);
  const abort = () => stop(abortError());

  function stop(error, graceful = false) {
    if (failure) return;
    failure = error;
    clearTimeout(openingTimer);
    signal?.removeEventListener('abort', abort);
    opened.reject(error);
    for (const request of pending.values()) {
      clearTimeout(request.timer);
      request.reject(error);
    }
    pending.clear();
    if (graceful && client.readyState === WebSocket.OPEN) client.close(1000);
    transport.disconnect(graceful);
    if (initialized && !graceful) onDisconnect?.(error);
  }

  function send(message) {
    client.send(JSON.stringify({jsonrpc: '2.0', ...message}));
  }

  client.addEventListener('open', () => {
    clearTimeout(openingTimer);
    transport.resume();
    opened.resolve();
  });
  client.addEventListener('close', ({code, reason}) => {
    stop(new Error(`App Server WebSocket closed (${code}${reason ? `: ${reason}` : ''})`));
  });
  client.addEventListener('message', ({data}) => {
    if (failure) return;
    try {
      if (typeof data !== 'string' || Buffer.byteLength(data) > maxPayloadSize) {
        throw new Error('App Server emitted an invalid WebSocket message');
      }
      const message = JSON.parse(data);
      if (!message || typeof message !== 'object' || Array.isArray(message)) {
        throw new Error('App Server emitted an invalid JSON-RPC message');
      }
      if (typeof message.method === 'string') {
        // Leave server-initiated approvals and other requests to interactive clients.
        if (!Object.hasOwn(message, 'id')) onNotification?.(message);
        return;
      }
      const request = pending.get(message.id);
      if (!request) return;
      if (message.error && Number.isInteger(message.error.code)) {
        request.reject(new RpcError(request.method, message.error));
      } else if (Object.hasOwn(message, 'result')) {
        request.resolve(message.result);
      } else {
        throw new Error(`App Server emitted an invalid ${request.method} response`);
      }
      clearTimeout(request.timer);
      pending.delete(message.id);
    } catch (error) {
      stop(error);
    }
  });

  const rpc = {
    request(method, params) {
      if (failure) return Promise.reject(failure);
      const id = ++nextId;
      return new Promise((resolve, reject) => {
        send({id, method, params});
        const timer = signal ? undefined : setTimeout(() => {
          pending.delete(id);
          reject(new Error(`${method}: App Server response timed out`));
        }, fallbackTimeoutMs);
        pending.set(id, {method, timer, resolve, reject});
      });
    },
    close() {
      stop(new Error('App Server connection closed by client'), true);
    },
  };

  signal?.addEventListener('abort', abort, {once: true});
  try {
    await opened.promise;
    await rpc.request('initialize', {
      clientInfo: {name: clientName, version: '0.1.0'},
      capabilities: {experimentalApi: true},
    });
    if (failure) throw failure;
    send({method: 'initialized'});
    initialized = true;
    return rpc;
  } catch (error) {
    stop(error);
    throw error;
  }
}
