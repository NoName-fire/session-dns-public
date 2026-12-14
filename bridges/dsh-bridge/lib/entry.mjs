import {readFileSync} from 'node:fs';
import {resolve} from 'node:path';
import {parseArgs} from 'node:util';
import {chooseSocket, runBridge} from './bridge.mjs';
import {defaultSocketPath} from './protocol.mjs';

const help = `dsh-bridge send SESSION TEXT [--wait | --no-wait] [--request-id ID]
dsh-bridge new [--cwd DIR] [--preset PRESET] [--model MODEL] [--effort EFFORT] [--title TITLE] [TEXT] [--wait | --no-wait]
dsh-bridge status SESSION
dsh-bridge turn SESSION REQUEST_ID
dsh-bridge queue SESSION
dsh-bridge queue-update SESSION REQUEST_ID TEXT
dsh-bridge queue-delete SESSION REQUEST_ID
dsh-bridge health

Use - for TEXT to read stdin. SESSION is session-UUID, dsh:session-UUID, dsh:UUID, or bare UUID.
--cwd DIR           Working directory for new session (auto-attaches matching Workspace)
--preset PRESET     Agent preset for new session (default: DSH host default)
--model MODEL       Model for new session (model or provider/model)
--effort EFFORT     Reasoning effort for new session (e.g. medium, high)
--title TITLE       Title for new session (default for empty new: 'DSH bridge')
--request-id ID     Explicit idempotency key for queued prompt delivery
--timeout SECONDS   Total deadline including queue time (default 1800)
--socket PATH       Unix socket (default: $DSH_BRIDGE_SOCKET or $DSH_HOME/dsh-bridge/dsh-bridge.sock; with
                    several DSH hosts running, the one that has the session, else the desktop app)
--json              Print a machine-readable receipt; errors go to stderr

turn is read-only: reports how the turn that took in REQUEST_ID ended (completed, aborted, error, ..., running, absent, or unknown when the session is not loaded).
queue lists the prompts this bridge queued that still wait (requestId, text, editable), or queue=null when the host cannot say. queue-update replaces the text of one and queue-delete removes one, by REQUEST_ID; each reports updated or deleted false when the entry is gone or not ours. They never touch a running turn.
Prompts are always queued at turn boundaries (never steer). Waits for turn completion by default.`;

function output(result, json) {
  if (json) return JSON.stringify(result);
  const {ok, status, delivery, reply, sessionView, error, ...fields} = result;
  const lines = [[status ?? (result.ok ? 'ok' : undefined), delivery].filter(Boolean).join(' · ')];
  if (error) lines.push(error);
  for (const [key, value] of Object.entries(fields)) {
    if (value !== undefined) lines.push(key + '=' + value);
  }
  if (reply) lines.push('', reply);
  if (sessionView) lines.push('', sessionView);
  return lines.join('\n');
}

function readConfigSocket() {
  try {
    const config = JSON.parse(readFileSync(new URL('../config/paths.json', import.meta.url), 'utf8'));
    if (typeof config?.socket === 'string' && config.socket.trim()) return config.socket.trim();
  } catch {
    // Allow running directly from source checkout without generated config/paths.json.
  }
  return undefined;
}

const args = process.argv.slice(2);
let json = args.slice(0, args.includes('--') ? args.indexOf('--') : args.length).includes('--json');
try {
  const {values, positionals} = parseArgs({
    args,
    allowPositionals: true,
    allowNegative: true,
    options: {
      help: {type: 'boolean', short: 'h'},
      json: {type: 'boolean'},
      wait: {type: 'boolean', default: true},
      socket: {type: 'string'},
      cwd: {type: 'string'},
      preset: {type: 'string'},
      model: {type: 'string'},
      effort: {type: 'string'},
      title: {type: 'string'},
      'request-id': {type: 'string'},
      timeout: {type: 'string'},
    },
  });
  json = values.json;
  if (values.help) {
    console.log(help);
  } else {
    const [action, ...fields] = positionals;
    const validArity = (action === 'health' && fields.length === 0)
      || (action === 'status' && fields.length === 1)
      || (action === 'turn' && fields.length === 2)
      || (action === 'queue' && fields.length === 1)
      || (action === 'queue-update' && fields.length === 3)
      || (action === 'queue-delete' && fields.length === 2)
      || (action === 'send' && fields.length === 2)
      || (action === 'new' && fields.length <= 1);
    if (!validArity) {
      throw new Error('Use health, status SESSION, turn SESSION REQUEST_ID, queue SESSION, queue-update SESSION REQUEST_ID TEXT, queue-delete SESSION REQUEST_ID, send SESSION TEXT, or new [TEXT]. See dsh-bridge --help');
    }
    const byId = action === 'turn' || action === 'queue-update' || action === 'queue-delete';
    if (byId && values['request-id'] !== undefined) {
      throw new Error(`${action} takes REQUEST_ID as an argument, not --request-id`);
    }
    const envSocket = process.env.DSH_BRIDGE_SOCKET?.trim() || undefined;
    const sessionField = ['send', 'status', 'turn', 'queue', 'queue-update', 'queue-delete'].includes(action)
      ? fields[0] : undefined;
    // A socket that was named is used as it is. Otherwise several DSH hosts may be running: see chooseSocket.
    const socketPath = values.socket ?? envSocket ?? readConfigSocket()
      ?? await chooseSocket(defaultSocketPath(), {action, sessionId: sessionField});
    const message = action === 'send' ? fields[1] : (action === 'new' ? fields[0] : (action === 'queue-update' ? fields[2] : undefined));
    let resolvedCwd;
    if (values.cwd !== undefined) {
      if (!values.cwd.trim()) throw new Error('Expected a nonempty --cwd directory');
      resolvedCwd = resolve(values.cwd);
    }
    let timeoutMs;
    if (values.timeout !== undefined) {
      if (!/^\d+(?:\.\d+)?$/.test(values.timeout.trim())) {
        throw new Error('Expected a positive numeric --timeout in seconds');
      }
      timeoutMs = Math.round(Number(values.timeout.trim()) * 1000);
    }
    const receipt = await runBridge({
      action,
      sessionId: sessionField,
      text: message === '-' ? readFileSync(0, 'utf8') : message,
      cwd: resolvedCwd,
      preset: values.preset,
      model: values.model,
      effort: values.effort,
      title: values.title,
      requestId: byId ? fields[1] : values['request-id'],
      socketPath,
      wait: values.wait,
      timeoutMs,
    });
    console.log(output(receipt, json));
  }
} catch (error) {
  console.error(output(error.receipt ?? {status: 'error', error: error.message}, json));
  process.exitCode = 1;
}
