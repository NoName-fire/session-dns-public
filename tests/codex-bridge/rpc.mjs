import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {createHash} from 'node:crypto';
import {once} from 'node:events';
import {mkdir, mkdtemp, readFile, rm, writeFile} from 'node:fs/promises';
import {createServer} from 'node:http';
import {join} from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import test, {after} from 'node:test';
import {fileURLToPath} from 'node:url';
import {
  codexProgram, connect, daemonStartRefusal, defaultTransport, startManagedDaemon,
} from '../../bridges/codex-bridge/lib/rpc.mjs';

const tempRoot = process.env.TMPDIR || fileURLToPath(new URL('../../tmp/', import.meta.url));
await mkdir(tempRoot, {recursive: true});

// What `codex app-server proxy --sock PATH` does: pipe stdio to the Unix socket, print the OS error as Rust does
// and exit 1 when it cannot connect, exit when the socket closes. FAKE_PROXY_FAIL prints that line instead of
// connecting; FAKE_PROXY_HOLD keeps it running after stdin and the socket end; FAKE_PROXY_PID names a pid file.
const fakeProxySource = `
const net = require('node:net');
const fs = require('node:fs');
const args = process.argv.slice(2);
const at = args.indexOf('--sock');
if (args[0] !== 'app-server' || args[1] !== 'proxy' || at < 0 || args.length !== 4) {
  process.stderr.write('usage: codex app-server proxy --sock PATH\\n');
  process.exit(2);
}
if (process.env.FAKE_PROXY_PID) fs.writeFileSync(process.env.FAKE_PROXY_PID, String(process.pid));
const fail = (line) => {
  process.stderr.write('Error: failed to connect to socket at ' + args[at + 1] + '\\n\\nCaused by:\\n    ' + line + '\\n');
  process.exit(1);
};
if (process.env.FAKE_PROXY_FAIL) fail(process.env.FAKE_PROXY_FAIL);
const hold = Boolean(process.env.FAKE_PROXY_HOLD);
const socket = net.connect(args[at + 1]);
socket.once('connect', () => {
  process.stdin.pipe(socket, {end: !hold});
  socket.pipe(process.stdout);
});
socket.once('error', (error) => {
  fail({ECONNREFUSED: 'Connection refused (os error 61)', ENOENT: 'No such file or directory (os error 2)'}[error.code] ??
    error.message);
});
socket.once('close', () => {
  if (hold) setInterval(() => {}, 1000);
  else process.stdin.destroy();
});
`;
const proxyHome = await mkdtemp(join(tempRoot, 'proxy-'));
const fakeCodex = join(proxyHome, 'codex');
await writeFile(fakeCodex, '#!' + process.execPath + '\n' + fakeProxySource, {mode: 0o755});
after(() => rm(proxyHome, {recursive: true, force: true}));

const transports = {unix: {}, proxy: {transport: 'proxy', codex: fakeCodex}};
// The fake App Server listens on a Unix socket and the fake proxy is a script run through its #! line: neither
// works on Windows, where the proxy is checked against the real codex.exe.
const unixOnly = process.platform === 'win32' && 'needs a Unix socket and a #! script';
const named = (via, title) => via === 'unix' ? title : title + ' (through codex app-server proxy)';

async function withEnv(values, body) {
  const saved = Object.fromEntries(Object.keys(values).map((key) => [key, process.env[key]]));
  Object.assign(process.env, values);
  try {
    return await body();
  } finally {
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  }
}

async function gone(pid, withinMs) {
  const end = Date.now() + withinMs;
  for (;;) {
    try {
      process.kill(pid, 0);
    } catch (error) {
      if (error.code === 'ESRCH') return true;
      throw error;
    }
    if (Date.now() > end) return false;
    await delay(20);
  }
}

function textFrame(message) {
  const payload = Buffer.from(typeof message === 'string' ? message : JSON.stringify(message));
  assert(payload.length < 65_536);
  const header = payload.length < 126 ? Buffer.from([0x81, payload.length]) : Buffer.alloc(4);
  if (header.length === 4) {
    header.set([0x81, 126]);
    header.writeUInt16BE(payload.length, 2);
  }
  return Buffer.concat([header, payload]);
}

async function fixture(t, {
  onRequest = () => {}, initialFrames = [], acknowledgeInitialize = true, httpStatus, stallUpgrade = false,
} = {}) {
  const directory = await mkdtemp(join(tempRoot, 'rpc-'));
  const path = join(directory, 's');
  const sockets = new Set();
  const messages = [];
  const upgraded = Promise.withResolvers();
  const server = createServer();
  server.on('connection', (socket) => {
    sockets.add(socket);
    socket.on('close', () => sockets.delete(socket));
    socket.on('end', () => socket.end());
    socket.on('error', () => {});
  });
  server.on('upgrade', (request, socket) => {
    upgraded.resolve(socket);
    if (stallUpgrade) return;
    if (httpStatus) {
      socket.end(`HTTP/1.1 ${httpStatus} Rejected\r\nContent-Length: 0\r\n\r\n`);
      return;
    }
    const key = request.headers['sec-websocket-key'];
    const accept = createHash('sha1').update(key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest('base64');
    const headers = Buffer.from(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
    socket.write(Buffer.concat([headers, ...initialFrames.map(textFrame)]));
    let buffered = Buffer.alloc(0);
    socket.on('data', (chunk) => {
      buffered = Buffer.concat([buffered, chunk]);
      while (buffered.length >= 6) {
        const opcode = buffered[0] & 15;
        const size = buffered[1] & 127;
        const headerSize = size === 126 ? 4 : 2;
        assert(size !== 127);
        if (buffered.length < headerSize + 4) return;
        const length = size === 126 ? buffered.readUInt16BE(2) : size;
        if (buffered.length < headerSize + 4 + length) return;
        assert(buffered[1] & 128, 'client frames must be masked');
        const mask = buffered.subarray(headerSize, headerSize + 4);
        const payload = buffered.subarray(headerSize + 4, headerSize + 4 + length);
        buffered = buffered.subarray(headerSize + 4 + length);
        if (opcode === 8) return socket.end();
        assert.equal(opcode, 1);
        for (let index = 0; index < length; index++) payload[index] ^= mask[index % 4];
        const request = JSON.parse(payload.toString());
        messages.push(request);
        const send = (message) => socket.write(textFrame(message));
        if (request.method === 'initialize' && acknowledgeInitialize) {
          send({id: request.id, result: {}});
        }
        onRequest(request, send, socket);
      }
    });
  });
  t.after(async () => {
    sockets.forEach((socket) => socket.destroy());
    await new Promise((resolve) => server.close(resolve));
    await rm(directory, {recursive: true});
  });
  server.listen(path);
  await once(server, 'listening');
  return {path, messages, upgraded: upgraded.promise};
}

for (const [via, dial] of Object.entries(transports)) {
  test(named(via, 'opens through Unix Upgrade, initializes, dispatches notifications and matches concurrent RPCs'), {timeout: 3000, skip: unixOnly}, async (t) => {
    const early = {method: 'thread/status/changed', params: {threadId: 't'}};
    const notifications = [];
    let firstId;
    const {path, messages} = await fixture(t, {
      initialFrames: [early],
      onRequest(request, send) {
        if (request.method === 'slow') firstId = request.id;
        if (request.method === 'fast') {
          send({id: 90, method: 'item/commandExecution/requestApproval', params: {}});
          send({method: 'item/completed', params: {turnId: 'turn'}});
          send({id: request.id, result: 'fast'});
          send({id: firstId, result: 'slow'});
        }
        if (request.method === 'barrier') send({id: request.id, result: null});
      },
    });
    const rpc = await connect(path, {...dial, onNotification: (event) => notifications.push(event)});
    assert.deepEqual(await Promise.all([rpc.request('slow'), rpc.request('fast')]), ['slow', 'fast']);
    await rpc.request('barrier');
    rpc.close();
    assert.deepEqual(messages.map((message) => message.method), ['initialize', 'initialized', 'slow', 'fast', 'barrier']);
    assert.equal(messages[0].params.capabilities.experimentalApi, true);
    assert.equal(messages[0].jsonrpc, '2.0');
    assert.equal(messages[1].id, undefined);
    assert.deepEqual(notifications, [early, {method: 'item/completed', params: {turnId: 'turn'}}]);
  });

  test(named(via, 'preserves JSON-RPC rejections across successful requests'), {timeout: 3000, skip: unixOnly}, async (t) => {
    const {path} = await fixture(t, {
      onRequest(request, send) {
        if (request.method === 'fail') send({id: request.id, error: {code: -32602, message: 'bad input', data: {}}});
        if (request.method === 'ok') send({id: request.id, result: false});
      },
    });
    const rpc = await connect(path, dial);
    await assert.rejects(rpc.request('fail'), {message: 'fail: bad input', code: -32602, data: {}});
    assert.equal(await rpc.request('ok'), false);
    rpc.close();
  });

  test(named(via, 'rejects missing and overlong Unix paths and HTTP Upgrade failures'), {timeout: 3000, skip: unixOnly}, async (t) => {
    const {path} = await fixture(t, {httpStatus: 403});
    await assert.rejects(connect(join(path, '../missing'), dial), {code: 'ENOENT'});
    await assert.rejects(connect(path + 'a'.repeat(128), dial), /Invalid App Server Unix socket path/);
    await assert.rejects(connect(path, dial), /HTTP 403/);
  });

  test(named(via, 'abort before and during initialize retains the reason and closes the socket'), {timeout: 3000, skip: unixOnly}, async (t) => {
    const abort = new Error('cancelled by caller');
    const controller = new AbortController();
    const receivedInitialize = Promise.withResolvers();
    const {path, upgraded} = await fixture(t, {
      acknowledgeInitialize: false,
      onRequest(request) {
        if (request.method === 'initialize') receivedInitialize.resolve();
      },
    });
    await assert.rejects(connect(path, {...dial, signal: AbortSignal.abort(abort)}), (error) => error === abort);
    const dialing = connect(path, {...dial, signal: controller.signal});
    const socket = await upgraded;
    const closed = once(socket, 'close');
    await receivedInitialize.promise;
    controller.abort(abort);
    await assert.rejects(dialing, (error) => error === abort);
    await closed;
  });

  test(named(via, 'abort cancels an in-flight HTTP Upgrade even with a non-Error reason'), {timeout: 3000, skip: unixOnly}, async (t) => {
    const {path, upgraded} = await fixture(t, {stallUpgrade: true});
    const controller = new AbortController();
    const dialing = connect(path, {...dial, signal: controller.signal});
    const socket = await upgraded;
    socket.resume();
    const closed = once(socket, 'close');
    controller.abort('stop');
    await assert.rejects(dialing, {message: 'App Server connection aborted', cause: 'stop'});
    await closed;
  });

  test(named(via, 'abort after initialize rejects all pending RPCs and notifies once'), {timeout: 3000, skip: unixOnly}, async (t) => {
    const controller = new AbortController();
    const disconnects = [];
    const {path} = await fixture(t);
    const rpc = await connect(path, {...dial, signal: controller.signal, onDisconnect: (error) => disconnects.push(error)});
    const first = rpc.request('first');
    const second = rpc.request('second');
    const abort = new Error('cancelled by caller');
    controller.abort(abort);
    for (const request of [first, second, rpc.request('late')]) {
      await assert.rejects(request, (error) => error === abort);
    }
    rpc.close();
    assert.deepEqual(disconnects, [abort]);
  });

  test(named(via, 'server disconnect rejects pending and future RPCs'), {timeout: 3000, skip: unixOnly}, async (t) => {
    const disconnect = Promise.withResolvers();
    const {path} = await fixture(t, {
      onRequest(request, _send, socket) {
        if (request.method === 'drop') socket.destroy();
      },
    });
    const rpc = await connect(path, {...dial, onDisconnect: disconnect.resolve});
    await assert.rejects(rpc.request('drop'), /WebSocket closed/);
    const error = await disconnect.promise;
    await assert.rejects(rpc.request('late'), (reason) => reason === error);
  });

  test(named(via, 'explicit close rejects pending RPCs without notifying of a disconnection'), {timeout: 3000, skip: unixOnly}, async (t) => {
    const {path, upgraded} = await fixture(t);
    const rpc = await connect(path, {...dial, onDisconnect: assert.fail});
    const pending = rpc.request('pending');
    const closed = once(await upgraded, 'close');
    rpc.close();
    rpc.close();
    await assert.rejects(pending, /closed by client/);
    await closed;
  });

  test(named(via, 'invalid JSON fails pending requests and disconnects'), {timeout: 3000, skip: unixOnly}, async (t) => {
    const {path} = await fixture(t, {
      onRequest(request, send) {
        if (request.method === 'invalid') send('{broken json');
      },
    });
    const disconnect = Promise.withResolvers();
    const rpc = await connect(path, {...dial, onDisconnect: disconnect.resolve});
    await assert.rejects(rpc.request('invalid'), SyntaxError);
    assert(await disconnect.promise instanceof SyntaxError);
  });

  test(named(via, 'unanswered requests time out and the connection stays usable'), {timeout: 3000, skip: unixOnly}, async (t) => {
    const {path} = await fixture(t, {
      onRequest(request, send) {
        if (request.method === 'ok') send({id: request.id, result: true});
      },
    });
    const rpc = await connect(path, dial);
    t.mock.timers.enable({apis: ['setTimeout']});
    const pending = rpc.request('unanswered');
    t.mock.timers.tick(8_000);
    await assert.rejects(pending, /unanswered: App Server response timed out/);
    assert.equal(await rpc.request('ok'), true);
    rpc.close();
  });

  test(named(via, 'requests with a signal can outlast the fallback timeout until the caller deadline'), {timeout: 3000, skip: unixOnly}, async (t) => {
    const {path} = await fixture(t);
    const controller = new AbortController();
    const rpc = await connect(path, {...dial, signal: controller.signal});
    t.mock.timers.enable({apis: ['setTimeout']});
    const deadline = new Error('caller deadline reached');
    setTimeout(() => controller.abort(deadline), 12_000);
    const pending = rpc.request('thread/resume');
    let settled = false;
    pending.catch(() => { settled = true; });
    t.mock.timers.tick(8_000);
    await Promise.resolve();
    assert.equal(settled, false);
    t.mock.timers.tick(4_000);
    await assert.rejects(pending, (error) => error === deadline);
  });
}

const proxy = transports.proxy;

test('the proxy reports a refused socket as ECONNREFUSED with its last stderr line', {timeout: 5000, skip: unixOnly}, async (t) => {
  const directory = await mkdtemp(join(tempRoot, 'rpc-'));
  t.after(() => rm(directory, {recursive: true, force: true}));
  // A socket file nobody listens on, as a daemon that died leaves it.
  const stale = join(directory, 's');
  const binder = spawn(process.execPath, ['-e',
    `require('node:net').createServer().listen(${JSON.stringify(stale)}, () => process.kill(process.pid, 'SIGKILL'))`]);
  await once(binder, 'exit');
  await assert.rejects(connect(stale, proxy), (error) => {
    assert.equal(error.code, 'ECONNREFUSED');
    assert.match(error.message, /^codex app-server proxy exited with status 1: Connection refused \(os error 61\)$/);
    return true;
  });
});

test('the proxy failure codes follow the OS error the proxy prints, as on Windows', {timeout: 5000, skip: unixOnly}, async (t) => {
  const {path} = await fixture(t);
  for (const [line, code] of [
    ['No connection could be made because the target machine actively refused it. (os error 10061)', 'ECONNREFUSED'],
    ['The system cannot find the path specified. (os error 3)', 'ENOENT'],
    ['socket directory is not private to the current user', 'ERR_CODEX_PROXY'],
  ]) {
    await withEnv({FAKE_PROXY_FAIL: line}, () => assert.rejects(connect(path, proxy), (error) => {
      assert.equal(error.code, code, line);
      assert.ok(error.message.endsWith(': ' + line), error.message);
      return true;
    }));
  }
});

test('a codex program that cannot run is not taken for a missing socket', {timeout: 3000, skip: unixOnly}, async (t) => {
  const {path} = await fixture(t);
  const codex = join(proxyHome, 'no-such-codex');
  await assert.rejects(connect(path, {transport: 'proxy', codex}), (error) => {
    assert.equal(error.code, 'ERR_CODEX_PROXY');
    assert.match(error.message, /codex app-server proxy could not start \(.*no-such-codex\): spawn .* ENOENT/);
    return true;
  });
});

test('abort kills the proxy at once; close lets it exit and kills it when it does not', {timeout: 5000, skip: unixOnly}, async (t) => {
  const pidFile = join(proxyHome, 'pid');
  await withEnv({FAKE_PROXY_HOLD: '1', FAKE_PROXY_PID: pidFile}, async () => {
    const {path} = await fixture(t);
    const controller = new AbortController();
    const rpc = await connect(path, {...proxy, signal: controller.signal});
    const aborted = Number(await readFile(pidFile, 'utf8'));
    controller.abort(new Error('stop'));
    await assert.rejects(rpc.request('late'), /stop/);
    assert.ok(await gone(aborted, 500), 'the proxy outlived the abort');

    const closing = await connect(path, proxy);
    const held = Number(await readFile(pidFile, 'utf8'));
    assert.notEqual(held, aborted);
    const started = Date.now();
    closing.close();
    // This proxy ignores the end of its stdin and of the socket, so only the grace kill ends it.
    assert.ok(await gone(held, 3000), 'the proxy outlived close');
    assert.ok(Date.now() - started >= 900, 'the proxy was killed before its grace period');
  });
});

test('the proxy is the default transport on Windows only, and needs the codex program', async () => {
  assert.equal(defaultTransport('win32'), 'proxy');
  assert.equal(defaultTransport('darwin'), 'unix');
  assert.equal(defaultTransport('linux'), 'unix');
  assert.equal(defaultTransport(), process.platform === 'win32' ? 'proxy' : 'unix');
  await assert.rejects(connect('/x.sock', {transport: 'proxy'}), /proxy transport needs the codex program/);
  await assert.rejects(connect('/x.sock', {transport: 'tcp'}), /Unknown App Server transport: tcp/);
});

test('codexProgram keeps the configured program elsewhere and finds the native codex.exe on Windows', () => {
  assert.equal(codexProgram('codex', {platform: 'darwin'}), 'codex');
  assert.equal(codexProgram('/opt/codex/bin/codex', {platform: 'linux'}), '/opt/codex/bin/codex');
  assert.equal(codexProgram(undefined, {platform: 'darwin'}), undefined);
  const native = 'C:\\Tools\\Codex\\codex.exe';
  const exists = (path) => path === native || path === 'C:\\Program Files\\nodejs\\codex.exe';
  const win = (configured, env = {}) => codexProgram(configured, {platform: 'win32', env, exists});
  // paths.json names the exe: used as it is.
  assert.equal(win(native), native);
  assert.equal(win(' D:/codex/codex.exe '), 'D:/codex/codex.exe');
  // No paths.json (the default 'codex'), or a bare name: the exe on PATH, in PATH order, quotes allowed.
  const env = {PATH: 'relative\\dir;C:\\Windows;"C:\\Tools\\Codex";C:\\Program Files\\nodejs;'};
  assert.equal(win('codex', env), native);
  assert.equal(win(undefined, env), native);
  assert.equal(win('codex.exe', env), native);
  assert.throws(() => win('codex', {PATH: 'C:\\Windows'}), /codex\.exe not found on PATH/);
  assert.throws(() => win('codex', {}), /codex\.exe not found on PATH/);
  // npm's shims would need a shell, which would parse the prompt.
  for (const shim of ['C:\\npm\\codex.cmd', 'codex.CMD', 'C:\\npm\\codex.bat', 'C:\\npm\\codex.cmd.',
    'C:\\npm\\codex.Bat. .']) {
    assert.throws(() => win(shim, env), /is a batch file; set codex in config\/paths\.json to the native codex\.exe/);
  }
  assert.throws(() => win('bin\\codex.exe', env), /must be an absolute path or a name/);
  // \Tools lies on the drive of the current directory and C:Tools in C:'s current directory: neither is searched,
  // though win32.isAbsolute counts \Tools as absolute. A UNC share is.
  const anything = () => true;
  assert.throws(() => codexProgram('codex', {platform: 'win32', env: {PATH: '\\Tools;C:Tools;/Tools'}, exists: anything}),
    /codex\.exe not found on PATH/);
  assert.equal(codexProgram('codex', {platform: 'win32', env: {PATH: '\\Tools;\\\\server\\codex'}, exists: anything}),
    '\\\\server\\codex\\codex.exe');
});

test('an elevated process on Windows does not start the managed daemon, nor one whose elevation is unknown', async () => {
  const label = level => `"BUILTIN\\Users","Alias","S-1-5-32-545","Mandatory group"\r\n` +
    `"Mandatory Label\\${level} Mandatory Level","Label","S-1-16-${{Medium: 8192, High: 12288, System: 16384}[level]}",""\r\n`;
  let asked = 0;
  const groups = text => async () => { asked += 1; return text; };
  for (const platform of ['darwin', 'linux']) {
    assert.equal(await daemonStartRefusal({platform, groups: groups(label('High'))}), undefined);
  }
  assert.equal(asked, 0);
  assert.equal(await daemonStartRefusal({platform: 'win32', groups: groups(label('Medium'))}), undefined);
  for (const level of ['High', 'System']) {
    assert.match(await daemonStartRefusal({platform: 'win32', groups: groups(label(level))}),
      /^this process is elevated \(administrator\).*non-elevated terminal: codex app-server daemon start$/);
  }
  assert.match(await daemonStartRefusal({platform: 'win32', groups: groups('"BUILTIN\\Users","Alias"\r\n')}),
    /^could not tell whether this process is elevated; start it from a non-elevated terminal/);
  const failing = async () => { throw new Error('spawn whoami.exe ENOENT'); };
  assert.match(await daemonStartRefusal({platform: 'win32', groups: failing}),
    /^could not tell whether this process is elevated \(spawn whoami.exe ENOENT\)/);
  if (process.platform === 'win32') {
    // The real whoami: a token always carries a mandatory label, so the answer is known either way.
    const refusal = await daemonStartRefusal();
    assert.ok(refusal === undefined || refusal.startsWith('this process is elevated'), refusal);
  }
});

test('the bridge starts the managed daemon only when the elevation check has no objection', async () => {
  const runs = [];
  const run = async (codexPath, signal) => { runs.push([codexPath, signal]); };
  const {signal} = new AbortController();
  const asked = [];
  const allow = async options => { asked.push(options.signal); return undefined; };
  await startManagedDaemon('C:\\npm\\codex.exe', {refusal: allow, run})({signal});
  assert.deepEqual(runs, [['C:\\npm\\codex.exe', signal]]);
  assert.deepEqual(asked, [signal]);
  const refuse = async () => 'this process is elevated (administrator)';
  await assert.rejects(startManagedDaemon('C:\\npm\\codex.exe', {refusal: refuse, run})({signal}),
    /^Error: not started: this process is elevated \(administrator\)$/);
  assert.equal(runs.length, 1);
  // Without a refusal given, the check is daemonStartRefusal's: nothing to say off Windows; on Windows the
  // real whoami decides.
  const refusal = await daemonStartRefusal();
  const started = startManagedDaemon('C:\\npm\\codex.exe', {run})({signal});
  if (refusal) {
    await assert.rejects(started, error => error.message === 'not started: ' + refusal);
    assert.equal(runs.length, 1);
  } else {
    await started;
    assert.equal(runs.length, 2);
  }
});
