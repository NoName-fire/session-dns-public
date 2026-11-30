import {execFile} from 'node:child_process';
import {readFileSync} from 'node:fs';
import {homedir} from 'node:os';
import {isAbsolute, join, resolve} from 'node:path';
import {parseArgs} from 'node:util';
import {runBridge} from './bridge.mjs';

const daemonStartTimeoutMs = 30_000;

function startManagedDaemon(codexPath) {
  return ({signal}) => new Promise((resolveStart, rejectStart) => {
    const startSignal = signal ? AbortSignal.any([signal, AbortSignal.timeout(daemonStartTimeoutMs)]) :
      AbortSignal.timeout(daemonStartTimeoutMs);
    execFile(codexPath, ['app-server', 'daemon', 'start'], {
      signal: startSignal, maxBuffer: 1024 * 1024,
    }, (error, _stdout, stderr) => {
      if (!error) return resolveStart();
      const detail = typeof stderr === 'string' ? stderr.trim().split('\n').filter(Boolean).at(-1) : '';
      rejectStart(new Error(detail || error.message, {cause: error}));
    });
  });
}

const help = `codex-bridge send THREAD TEXT [--wait | --no-wait]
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

function output(result, json) {
  if (json) return JSON.stringify(result);
  const {status, delivery, reply, sessionView, error, ...ids} = result;
  const lines = [[status, delivery].filter(Boolean).join(' · ')];
  if (error) lines.push(error);
  for (const [key, value] of Object.entries(ids)) lines.push(key + '=' + value);
  if (reply) lines.push('', reply);
  if (sessionView) lines.push('', sessionView);
  return lines.join('\n');
}

function readConfig() {
  try {
    return JSON.parse(readFileSync(new URL('../config/paths.json', import.meta.url), 'utf8'));
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    return undefined;
  }
}

const args = process.argv.slice(2);
let json = args.slice(0, args.includes('--') ? args.indexOf('--') : args.length).includes('--json');
try {
  const {values, positionals} = parseArgs({
    args, allowPositionals: true, allowNegative: true,
    options: {
      help: {type: 'boolean', short: 'h'}, json: {type: 'boolean'}, wait: {type: 'boolean', default: true},
      socket: {type: 'string'}, cwd: {type: 'string'}, model: {type: 'string'}, effort: {type: 'string'},
      name: {type: 'string'}, timeout: {type: 'string'},
    },
  });
  json = values.json;
  if (values.help) {
    console.log(help);
  } else {
    const [action, ...fields] = positionals;
    if (!['send', 'new', 'rename'].includes(action) || (action === 'send' && fields.length !== 2) ||
        (action === 'new' && fields.length > 1) || (action === 'rename' && fields.length !== 1)) {
      throw new Error('Use send THREAD TEXT, new [TEXT], or rename THREAD --name TITLE. See codex-bridge --help');
    }
    const config = readConfig();
    const {socket, codex, desktop_queue: desktopQueue} =
      config === undefined ? {codex: 'codex', desktop_queue: false} : config;
    const usingDefaultSocket = values.socket === undefined && socket === undefined;
    const socketPath = values.socket ?? socket ?? join(process.env.CODEX_HOME || join(homedir(), '.codex'),
      'app-server-control', 'app-server-control.sock');
    const canStartDaemon = config === undefined || (typeof codex === 'string' && isAbsolute(codex));
    const startDaemon = usingDefaultSocket && canStartDaemon ? startManagedDaemon(codex) : undefined;
    const message = action === 'new' ? fields[0] : fields[1];
    const receipt = await runBridge({
      action, threadId: action === 'new' ? undefined : fields[0],
      text: message === '-' ? readFileSync(0, 'utf8') : message,
      cwd: values.cwd === undefined ? undefined : resolve(values.cwd),
      model: values.model, effort: values.effort, name: values.name,
      socketPath, desktopQueue, startDaemon, wait: values.wait,
      timeoutMs: values.timeout === undefined ? undefined : Number(values.timeout) * 1000,
    });
    console.log(output(receipt, json));
  }
} catch (error) {
  console.error(output(error.receipt ?? {status: 'error', error: error.message}, json));
  process.exitCode = 1;
}
