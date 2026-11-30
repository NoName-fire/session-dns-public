// node tests/codex-bridge/integration/run.mjs [path/to/codex-bridge] [path/to/codex]
import assert from 'node:assert/strict';
import {execFile, spawn} from 'node:child_process';
import {randomUUID} from 'node:crypto';
import {once} from 'node:events';
import * as fs from 'node:fs/promises';
import http from 'node:http';
import path from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import {fileURLToPath, pathToFileURL} from 'node:url';
import {promisify} from 'node:util';

const exec = promisify(execFile);
const scratch = process.env.TMPDIR || fileURLToPath(new URL('../../../tmp/', import.meta.url));
const prompts = ['hold', 'busy', 'other', 'tail', 'idle', 'after restart'];

function modelFixture() {
  const seen = [];
  const gate = Promise.withResolvers();
  const server = http.createServer(async (req, res) => {
    if (req.method !== 'POST' || req.url !== '/v1/responses') {
      res.writeHead(404).end();
      return;
    }
    try {
      const buffers = [];
      for await (const chunk of req) buffers.push(chunk);
      const {input} = JSON.parse(Buffer.concat(buffers));
      const prompt = input.findLast(item => item.role === 'user').content.at(-1).text;
      assert.ok(prompts.includes(prompt), 'unexpected fixture prompt');
      seen.push(prompt);
      if (prompt === 'hold') {
        await gate.promise;
      }
      const answer = 'answer-' + prompt;
      const message = {id: 'msg_' + randomUUID(), type: 'message', role: 'assistant',
        phase: 'final_answer', content: []};
      const response = {id: 'resp_' + randomUUID(), object: 'response', output: []};
      res.writeHead(200, {'Content-Type': 'text/event-stream'});
      const emit = (type, fields) => res.write('event: ' + type + '\ndata: ' +
        JSON.stringify({type, ...fields}) + '\n\n');
      emit('response.created', {response});
      emit('response.output_item.added', {output_index: 0, item: message});
      emit('response.output_text.delta', {item_id: message.id, output_index: 0,
        content_index: 0, delta: answer});
      message.content.push({type: 'output_text', text: answer, annotations: []});
      emit('response.output_item.done', {output_index: 0, item: message});
      emit('response.completed', {response: {...response, status: 'completed', output: [message]}});
      res.end();
    } catch (error) {
      res.writeHead(500).end(String(error));
    }
  });
  return {server, seen, release: gate.resolve};
}

async function until(probe, description) {
  const deadline = Date.now() + 8_000;
  do {
    const value = await probe();
    if (value) return value;
    await delay(40);
  } while (Date.now() < deadline);
  throw new Error('Timed out waiting for ' + description);
}

async function withDaemon(codex, socket, env, cwd, run) {
  const child = spawn(codex, ['app-server', '--listen', 'unix://' + socket], {cwd, env});
  child.stdin.end();
  child.stdout.resume();
  let log = '';
  child.stderr.on('data', chunk => { log = (log + chunk).slice(-6000); });
  const exited = once(child, 'close');
  // Startup failures are reported even before the socket is ready.
  const failure = exited.then(([code, signal]) => {
    throw new Error('App Server exited (' + (signal ?? code) + ')\n' + log);
  });
  try {
    const ready = until(async () => (await fs.stat(socket).catch(() => null))?.isSocket(), 'socket');
    await Promise.race([failure, ready]);
    await Promise.race([failure, run()]);
  } finally {
    child.kill();
    const kill = setTimeout(() => child.kill('SIGKILL'), 3000);
    try { await exited; } finally { clearTimeout(kill); }
    await fs.rm(socket, {force: true});
  }
}

async function exercise(cli, codex, base, model) {
  const cwd = path.join(base, 'workspace');
  const home = path.join(base, 'home');
  const codexHome = path.join(base, 'codex');
  const socket = path.join(base, 'control.sock');
  await Promise.all([cwd, home, codexHome].map(dir => fs.mkdir(dir)));
  const env = {
    PATH: process.env.PATH, HOME: home, CODEX_HOME: codexHome, TMPDIR: base, TMP: base, TEMP: base,
    XDG_CONFIG_HOME: path.join(home, 'config'), XDG_CACHE_HOME: path.join(home, 'cache'),
    XDG_STATE_HOME: path.join(home, 'state'), XDG_DATA_HOME: path.join(home, 'data'),
    HTTP_PROXY: 'http://127.0.0.1:9', HTTPS_PROXY: 'http://127.0.0.1:9',
    ALL_PROXY: 'http://127.0.0.1:9', NO_PROXY: '127.0.0.1,localhost',
  };
  await fs.writeFile(path.join(codexHome, 'config.toml'), `model_provider = "fixture"
model = "gpt-5.4"
approval_policy = "never"
sandbox_mode = "read-only"
cli_auth_credentials_store = "file"
[model_providers.fixture]
name = "local fixture"
base_url = "http://127.0.0.1:${model.server.address().port}/v1"
wire_api = "responses"
[analytics]
enabled = false
`);
  const item = path.resolve(path.dirname(cli), '..');
  const {connect, clientName} = await import(pathToFileURL(path.join(item, 'lib/rpc.mjs')));
  const bridge = async (...args) => {
    const {stdout} = await exec(cli, ['--json', '--socket', socket, '--timeout', '20', ...args],
      {cwd, env, timeout: 25_000});
    return JSON.parse(stdout);
  };
  const read = async (rpc, threadId) => (await rpc.request('thread/read', {threadId, includeTurns: false})).thread;
  let main, other, tail, idle, empty;
  await withDaemon(codex, socket, env, cwd, async () => {
    main = await bridge('new', '--cwd', cwd);
    assert.equal(main.status, 'created');
    const held = await bridge('--no-wait', 'send', main.threadId, 'hold');
    assert.equal(held.status, 'queued');
    assert.ok(held.queue_id);
    await until(() => model.seen.includes('hold'), 'held model request');
    const rpc = await connect(socket);
    let waiting;
    try {
      const renamed = await bridge('rename', 'codex:' + main.threadId, '--name', ' Active queue ');
      assert.equal(renamed.status, 'renamed');
      assert.equal(renamed.name, 'Active queue');
      assert.equal((await read(rpc, main.threadId)).name, renamed.name);
      const queued = await bridge('--no-wait', 'send', main.threadId, 'busy');
      assert.equal(queued.status, 'queued');
      assert.ok(queued.queue_id);
      assert.notEqual(queued.clientUserMessageId, held.clientUserMessageId);
      waiting = bridge('send', main.threadId, 'tail');
      // Keep any early subprocess error for the final await.
      waiting.catch(() => {});
      const queue = await until(async () => {
        const {data} = await rpc.request('thread/queue/list', {threadId: main.threadId});
        return data.length === 2 && data;
      }, 'both pending submissions');
      assert.equal(queue[0].id, queued.queue_id);
      assert.equal(queue[0].clientUserMessageId, queued.clientUserMessageId);
      other = await bridge('new', '--cwd', cwd, '--name= Other task ', 'other');
      assert.notEqual(other.threadId, main.threadId);
      assert.equal(other.reply, 'answer-other');
      assert.equal(other.name, 'Other task');
      assert.equal((await read(rpc, other.threadId)).name, other.name);
      assert.deepEqual(model.seen, ['hold', 'other']);
      model.release();
      tail = await waiting;
      assert.equal(tail.status, 'completed');
      assert.equal(tail.threadId, main.threadId);
      assert.equal(tail.queue_id, queue[1].id);
      assert.equal(tail.clientUserMessageId, queue[1].clientUserMessageId);
      assert.equal(tail.reply, 'answer-tail');
      idle = await bridge('send', main.threadId, 'idle');
      assert.equal(idle.reply, 'answer-idle');
      assert.deepEqual(model.seen, ['hold', 'other', 'busy', 'tail', 'idle']);
      empty = await bridge('new', '--cwd', cwd, '--name', ' Empty fixture ');
      assert.equal(empty.status, 'created');
      assert.equal(empty.name, 'Empty fixture');
    } finally {
      model.release();
      rpc.close();
      await waiting?.catch(() => {});
    }
  });

  // A fresh process can read both the completed work and the never-prompted thread.
  await withDaemon(codex, socket, env, cwd, async () => {
    const rpc = await connect(socket);
    try {
      const metadata = await read(rpc, empty.threadId);
      assert.equal(metadata.ephemeral, false);
      assert.equal(metadata.originator, clientName);
      assert.equal(metadata.cwd, cwd);
      assert.equal(metadata.id, empty.threadId);
      assert.equal(metadata.name, empty.name);
      assert.ok(!(await rpc.request('thread/loaded/list', {})).data.includes(empty.threadId));
      const renamed = await bridge('rename', 'codex://threads/' + empty.threadId, '--name= After restart ');
      assert.equal(renamed.threadId, empty.threadId);
      assert.equal(renamed.status, 'renamed');
      assert.equal(renamed.name, 'After restart');
      assert.equal((await read(rpc, empty.threadId)).name, renamed.name);
      assert.ok(!(await rpc.request('thread/loaded/list', {})).data.includes(empty.threadId));
      const rollout = async thread => {
        assert.equal(path.relative(codexHome, thread.path).split(path.sep)[0], 'sessions');
        return (await fs.readFile(thread.path, 'utf8')).trim().split('\n').map(line => JSON.parse(line));
      };
      const emptyRecords = await rollout(metadata);
      assert.ok(emptyRecords.some(row => row.type === 'session_meta' && row.payload.id === empty.threadId));
      assert.ok(emptyRecords.every(row => row.payload.type !== 'task_started'));
      const records = await rollout(await read(rpc, main.threadId));
      const turns = records.filter(row => row.type === 'event_msg' && row.payload.type === 'task_complete')
        .map(row => row.payload);
      assert.deepEqual(turns.map(turn => turn.last_agent_message),
        ['answer-hold', 'answer-busy', 'answer-tail', 'answer-idle']);
      assert.equal(new Set(turns.map(turn => turn.turn_id)).size, 4);
      assert.deepEqual(turns.slice(-2).map(turn => turn.turn_id), [tail.turnId, idle.turnId]);
      assert.ok(turns.every(turn => turn.turn_id !== other.turnId));
      const after = await bridge('send', empty.threadId, 'after restart');
      assert.equal(after.delivery, 'app-server');
      assert.equal(after.reply, 'answer-after restart');
    } finally { rpc.close(); }
  });
}

const checkoutLauncher = fileURLToPath(new URL('../../../bridges/codex-bridge/bin/codex-bridge', import.meta.url));
const [cliPath = checkoutLauncher, codex = 'codex'] = process.argv.slice(2);
const cli = await fs.realpath(cliPath);
await fs.mkdir(scratch, {recursive: true});
const base = await fs.mkdtemp(path.join(scratch, 'bridge-'));
const model = modelFixture();
try {
  model.server.listen(0, '127.0.0.1');
  await once(model.server, 'listening');
  await exercise(cli, codex, base, model);
  console.log('Passed real App Server queue, receipt correlation, naming, and restart checks with a local model fixture.');
} finally {
  model.release();
  model.server.closeAllConnections();
  await new Promise(resolve => model.server.close(resolve));
  await fs.rm(base, {recursive: true, force: true});
}
