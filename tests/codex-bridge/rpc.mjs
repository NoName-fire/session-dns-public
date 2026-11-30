import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {once} from 'node:events';
import {mkdir, mkdtemp, rm} from 'node:fs/promises';
import {createServer} from 'node:http';
import {join} from 'node:path';
import test from 'node:test';
import {fileURLToPath} from 'node:url';
import {connect} from '../../bridges/codex-bridge/lib/rpc.mjs';

const tempRoot = process.env.TMPDIR || fileURLToPath(new URL('../../tmp/', import.meta.url));
await mkdir(tempRoot, {recursive: true});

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

test('opens through Unix Upgrade, initializes, dispatches notifications and matches concurrent RPCs', {timeout: 3000}, async (t) => {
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
  const rpc = await connect(path, {onNotification: (event) => notifications.push(event)});
  assert.deepEqual(await Promise.all([rpc.request('slow'), rpc.request('fast')]), ['slow', 'fast']);
  await rpc.request('barrier');
  rpc.close();
  assert.deepEqual(messages.map((message) => message.method), ['initialize', 'initialized', 'slow', 'fast', 'barrier']);
  assert.equal(messages[0].params.capabilities.experimentalApi, true);
  assert.equal(messages[0].jsonrpc, '2.0');
  assert.equal(messages[1].id, undefined);
  assert.deepEqual(notifications, [early, {method: 'item/completed', params: {turnId: 'turn'}}]);
});

test('preserves JSON-RPC rejections across successful requests', {timeout: 3000}, async (t) => {
  const {path} = await fixture(t, {
    onRequest(request, send) {
      if (request.method === 'fail') send({id: request.id, error: {code: -32602, message: 'bad input', data: {}}});
      if (request.method === 'ok') send({id: request.id, result: false});
    },
  });
  const rpc = await connect(path);
  await assert.rejects(rpc.request('fail'), {message: 'fail: bad input', code: -32602, data: {}});
  assert.equal(await rpc.request('ok'), false);
  rpc.close();
});

test('rejects missing and overlong Unix paths and HTTP Upgrade failures', {timeout: 3000}, async (t) => {
  const {path} = await fixture(t, {httpStatus: 403});
  await assert.rejects(connect(join(path, '../missing')), {code: 'ENOENT'});
  await assert.rejects(connect(path + 'a'.repeat(128)), /Invalid App Server Unix socket path/);
  await assert.rejects(connect(path), /HTTP 403/);
});

test('abort before and during initialize retains the reason and closes the socket', {timeout: 3000}, async (t) => {
  const abort = new Error('cancelled by caller');
  const controller = new AbortController();
  const receivedInitialize = Promise.withResolvers();
  const {path, upgraded} = await fixture(t, {
    acknowledgeInitialize: false,
    onRequest(request) {
      if (request.method === 'initialize') receivedInitialize.resolve();
    },
  });
  await assert.rejects(connect(path, {signal: AbortSignal.abort(abort)}), (error) => error === abort);
  const dialing = connect(path, {signal: controller.signal});
  const socket = await upgraded;
  const closed = once(socket, 'close');
  await receivedInitialize.promise;
  controller.abort(abort);
  await assert.rejects(dialing, (error) => error === abort);
  await closed;
});

test('abort cancels an in-flight HTTP Upgrade even with a non-Error reason', {timeout: 3000}, async (t) => {
  const {path, upgraded} = await fixture(t, {stallUpgrade: true});
  const controller = new AbortController();
  const dialing = connect(path, {signal: controller.signal});
  const socket = await upgraded;
  socket.resume();
  const closed = once(socket, 'close');
  controller.abort('stop');
  await assert.rejects(dialing, {message: 'App Server connection aborted', cause: 'stop'});
  await closed;
});

test('abort after initialize rejects all pending RPCs and notifies once', {timeout: 3000}, async (t) => {
  const controller = new AbortController();
  const disconnects = [];
  const {path} = await fixture(t);
  const rpc = await connect(path, {signal: controller.signal, onDisconnect: (error) => disconnects.push(error)});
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

test('server disconnect rejects pending and future RPCs', {timeout: 3000}, async (t) => {
  const disconnect = Promise.withResolvers();
  const {path} = await fixture(t, {
    onRequest(request, _send, socket) {
      if (request.method === 'drop') socket.destroy();
    },
  });
  const rpc = await connect(path, {onDisconnect: disconnect.resolve});
  await assert.rejects(rpc.request('drop'), /WebSocket closed/);
  const error = await disconnect.promise;
  await assert.rejects(rpc.request('late'), (reason) => reason === error);
});

test('explicit close rejects pending RPCs without notifying of a disconnection', {timeout: 3000}, async (t) => {
  const {path, upgraded} = await fixture(t);
  const rpc = await connect(path, {onDisconnect: assert.fail});
  const pending = rpc.request('pending');
  const closed = once(await upgraded, 'close');
  rpc.close();
  rpc.close();
  await assert.rejects(pending, /closed by client/);
  await closed;
});

test('invalid JSON fails pending requests and disconnects', {timeout: 3000}, async (t) => {
  const {path} = await fixture(t, {
    onRequest(request, send) {
      if (request.method === 'invalid') send('{broken json');
    },
  });
  const disconnect = Promise.withResolvers();
  const rpc = await connect(path, {onDisconnect: disconnect.resolve});
  await assert.rejects(rpc.request('invalid'), SyntaxError);
  assert(await disconnect.promise instanceof SyntaxError);
});

test('unanswered requests time out and the connection stays usable', {timeout: 3000}, async (t) => {
  const {path} = await fixture(t, {
    onRequest(request, send) {
      if (request.method === 'ok') send({id: request.id, result: true});
    },
  });
  const rpc = await connect(path);
  t.mock.timers.enable({apis: ['setTimeout']});
  const pending = rpc.request('unanswered');
  t.mock.timers.tick(8_000);
  await assert.rejects(pending, /unanswered: App Server response timed out/);
  assert.equal(await rpc.request('ok'), true);
  rpc.close();
});

test('requests with a signal can outlast the fallback timeout until the caller deadline', {timeout: 3000}, async (t) => {
  const {path} = await fixture(t);
  const controller = new AbortController();
  const rpc = await connect(path, {signal: controller.signal});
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
