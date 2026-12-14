import {readdirSync} from 'node:fs';
import {homedir, userInfo} from 'node:os';
import {basename, dirname, join, posix, win32} from 'node:path';

// On Windows Node listens and connects on named pipes, not Unix sockets: `\\.\pipe\NAME` (or `\\?\pipe\NAME`),
// where NAME has no backslash and the whole path is at most 256 characters.
const pipeRoot = '\\\\.\\pipe\\';
const pipePattern = /^\\\\[.?]\\pipe\\([^\\\0]+)$/i;
const pipePathLimit = 256;

/** The path rules of the platform a caller names (tests name one other than the host's). */
function pathsOf(platform) {
  return platform === 'win32' ? win32 : posix;
}

export function isPipePath(value) {
  return typeof value === 'string' && pipePattern.test(value);
}

// The label a second host adds to the default pipe's name (see secondarySocketPath).
const secondaryLabel = /^[A-Za-z0-9_-]{1,24}$/;

/**
 * The user part of the default pipe name. ASCII letters become lowercase (Windows compares account names and
 * pipe names without case); a-z and 0-9 stay as they are; every other UTF-8 byte is written `_` and two hex
 * digits (`ann-may` -> `ann_2dmay`). So two accounts never share a name, and the part holds no `-`: in
 * `dsh-bridge-<user>-<label>` the first `-` after the user ends it, and one user's pipes never look like
 * another's. Nor does it end in `.` or a space, which Windows would drop from a `\\.\` path.
 */
export function pipeUser(username) {
  const bytes = Buffer.from(String(username ?? '').replace(/[A-Z]/g, letter => letter.toLowerCase()), 'utf8');
  let part = '';
  for (const byte of bytes) {
    const kept = (byte >= 0x61 && byte <= 0x7a) || (byte >= 0x30 && byte <= 0x39);
    part += kept ? String.fromCharCode(byte) : '_' + byte.toString(16).padStart(2, '0');
  }
  return part;
}

function currentUser(env) {
  try {
    return userInfo().username;
  } catch {
    return env.USERNAME ?? env.USER ?? '';
  }
}

function listPipes() {
  return readdirSync(pipeRoot);
}

const bareUuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const sessionUuid = /^session-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/i;
const genericSession = /^session-[A-Za-z0-9-]{1,120}$/;
const requestIdPattern = /^[A-Za-z0-9._:-]{1,128}$/;

export function parseSessionId(value) {
  if (typeof value !== 'string') throw new Error('Expected a DSH session ID');
  let raw = value.trim();
  if (raw.startsWith('dsh:')) raw = raw.slice(4);
  if (bareUuid.test(raw)) return 'session-' + raw.toLowerCase();
  const matched = sessionUuid.exec(raw);
  if (matched) return 'session-' + matched[1].toLowerCase();
  if (genericSession.test(raw)) return raw;
  throw new Error('Expected a DSH session ID (session-<UUID>, dsh:session-<UUID>, or UUID)');
}

export function validateRequestId(value) {
  if (typeof value !== 'string' || !requestIdPattern.test(value)) {
    throw new Error('Expected a valid requestId (1..128 of A-Za-z0-9._:-)');
  }
  return value;
}

/**
 * The socket the bridge uses when none is named: $DSH_BRIDGE_SOCKET, else `$DSH_HOME/dsh-bridge/dsh-bridge.sock`;
 * on Windows the named pipe `\\.\pipe\dsh-bridge-<user>`, the user written as pipeUser writes it.
 */
export function defaultSocketPath(env = process.env, {platform = process.platform, username} = {}) {
  if (typeof env.DSH_BRIDGE_SOCKET === 'string' && env.DSH_BRIDGE_SOCKET.trim()) {
    return env.DSH_BRIDGE_SOCKET.trim();
  }
  if (platform === 'win32') return `${pipeRoot}dsh-bridge-${pipeUser(username ?? currentUser(env))}`;
  const dshHome = (typeof env.DSH_HOME === 'string' && env.DSH_HOME.trim())
    ? env.DSH_HOME.trim()
    : pathsOf(platform).join(homedir(), '.dsh');
  return pathsOf(platform).join(dshHome, 'dsh-bridge', 'dsh-bridge.sock');
}

/**
 * The socket a second DSH host binds beside the default one: `dsh-bridge-<profile>.sock`, or for the pipe
 * `\\.\pipe\dsh-bridge-<user>` the pipe `\\.\pipe\dsh-bridge-<user>-<profile>`.
 */
export function secondarySocketPath(defaultPath, name) {
  const label = String(name ?? '').replace(/[^A-Za-z0-9_-]/g, '').slice(0, 24) || String(process.pid);
  if (isPipePath(defaultPath)) return `${defaultPath}-${label}`;
  const base = basename(defaultPath).replace(/\.sock$/, '');
  return join(dirname(defaultPath), `${base}-${label}.sock`);
}

/**
 * The sockets second hosts have bound beside the default one, by name. For a pipe, the pipes named as
 * secondarySocketPath names them: the default's name, `-` and a label (Windows compares pipe names without
 * case), from `list` (default: the entries of `\\.\pipe\`). Another user's default pipe is never among them,
 * as a user part holds no `-` (see pipeUser).
 */
export function siblingSocketPaths(defaultPath, {list = listPipes} = {}) {
  const pipe = pipePattern.exec(defaultPath ?? '');
  if (pipe) {
    const root = defaultPath.slice(0, defaultPath.length - pipe[1].length);
    const prefix = pipe[1].toLowerCase() + '-';
    try {
      return list()
        .filter(name => typeof name === 'string' && name.toLowerCase().startsWith(prefix)
          && secondaryLabel.test(name.slice(prefix.length)) && isPipePath(root + name))
        .sort()
        .map(name => root + name);
    } catch {
      return [];
    }
  }
  const base = basename(defaultPath).replace(/\.sock$/, '');
  try {
    return readdirSync(dirname(defaultPath))
      .filter(name => name.startsWith(base + '-') && name.endsWith('.sock'))
      .sort()
      .map(name => join(dirname(defaultPath), name));
  } catch {
    return [];
  }
}

export function validateSocketPath(socketPath, platform = process.platform) {
  if (platform === 'win32') {
    // Node on Windows takes any socket path for a pipe name, so only a pipe path can work there.
    if (!isPipePath(socketPath) || socketPath.length > pipePathLimit) {
      throw new Error(`Expected a named pipe path (\\\\.\\pipe\\NAME, at most ${pipePathLimit} characters)`);
    }
    return socketPath;
  }
  if (typeof socketPath !== 'string' || !pathsOf(platform).isAbsolute(socketPath) || socketPath.includes('\0')) {
    throw new Error('Expected an absolute Unix socket path');
  }
  const maxBytes = platform === 'darwin' ? 103 : 107;
  if (Buffer.byteLength(socketPath, 'utf8') > maxBytes) {
    throw new Error(`Unix socket path exceeds ${maxBytes} bytes`);
  }
  return socketPath;
}

export function extractAssistantText(event) {
  const blocks = event?.data?.message?.content;
  if (!Array.isArray(blocks)) return '';
  const parts = [];
  for (const block of blocks) {
    if (block?.type === 'text' && typeof block.text === 'string' && block.text.length > 0) {
      parts.push(block.text);
    }
  }
  return parts.join('\n');
}

export function turnEndKind(reason) {
  if (typeof reason === 'string' && reason) return reason;
  if (reason && typeof reason === 'object' && typeof reason.kind === 'string' && reason.kind) {
    return reason.kind;
  }
  return 'error';
}

export function turnEndMessage(reason) {
  if (typeof reason === 'string' && reason) return reason;
  if (reason && typeof reason === 'object') {
    if (typeof reason.message === 'string' && reason.message) return reason.message;
    if (typeof reason.error === 'string' && reason.error) return reason.error;
    if (typeof reason.error?.message === 'string' && reason.error.message) return reason.error.message;
    if (typeof reason.kind === 'string' && reason.kind) {
      const sub = typeof reason.reason?.kind === 'string' && reason.reason.kind ? ` (${reason.reason.kind})` : '';
      return `DSH turn ${reason.kind}${sub}`;
    }
  }
  return 'DSH turn failed';
}

/**
 * Locate the turn that took in the user message sent with `requestId` and say how that turn ended.
 * Pure scan over a session event list; open-turn tracking mirrors the plugin's turn observer.
 * Returns {status, turn, error?}: status is 'absent' (no such message), 'running' (its turn has no
 * turn/end yet, or the turn has not started), 'completed', or another turn/end kind with error.
 * The last occurrence of the request ID wins.
 */
export function turnOfRequest(events, requestId) {
  let open = null;
  let found = false;
  let awaiting = false;
  let turn = null;
  let ended = false;
  let reason;
  for (const event of Array.isArray(events) ? events : []) {
    if (!event || typeof event !== 'object') continue;
    const {type, data} = event;
    if (type === 'turn/start') {
      if (data?.turn !== undefined && data?.turn !== null) open = data.turn;
      if (awaiting && open !== null) { turn = open; awaiting = false; }
    } else if (type === 'step/start') {
      if (open === null && data?.turn !== undefined && data?.turn !== null) open = data.turn;
      if (awaiting && open !== null) { turn = open; awaiting = false; }
    } else if (type === 'user/message') {
      if (data?.source?.kind === 'user' && data?.source?.rpcId === requestId) {
        found = true;
        turn = open;
        awaiting = open === null;
        ended = false;
        reason = undefined;
      }
    } else if (type === 'turn/end') {
      if (found && !awaiting && !ended && data?.turn === turn) {
        ended = true;
        reason = data?.reason;
      }
      if (data?.turn === open) open = null;
    }
  }
  if (!found) return {status: 'absent', turn: null};
  if (awaiting || !ended) return {status: 'running', turn: awaiting ? null : turn};
  const kind = turnEndKind(reason);
  if (kind === 'completed') return {status: 'completed', turn};
  return {status: kind, turn, error: turnEndMessage(reason)};
}
