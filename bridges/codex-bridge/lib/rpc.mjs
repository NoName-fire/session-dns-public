import {request as httpRequest} from 'node:http';

const fallbackTimeoutMs = 8_000;
const maxPayloadSize = 8 * 1024 * 1024;
export const clientName = 'waystone-codex-bridge';

export class RpcError extends Error {
  constructor(method, {code, message, data}) {
    super(method + ': ' + message);
    this.code = code;
    this.data = data;
  }
}

// Undici's WebSocket handles the protocol. The dispatcher only routes the
// HTTP Upgrade over a Unix socket and hands the resulting stream back to it.
function unixUpgrade(socketPath, onError) {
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
        socketPath, method, path, headers: Object.fromEntries(upgradeHeaders), agent: false,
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

export async function connect(socketPath, {signal, onNotification, onDisconnect} = {}) {
  function abortError() {
    return signal.reason instanceof Error ? signal.reason :
      new Error('App Server connection aborted', {cause: signal.reason});
  }

  if (signal?.aborted) throw abortError();
  // Node can silently truncate overlong Unix addresses.
  const socketPathLimit = process.platform === 'darwin' ? 103 : 107;
  if (typeof socketPath !== 'string' || !socketPath || socketPath.includes('\0') ||
      Buffer.byteLength(socketPath) > socketPathLimit) {
    throw new Error(`Invalid App Server Unix socket path (expected 1–${socketPathLimit} bytes without NUL)`);
  }

  const opened = Promise.withResolvers();
  const pending = new Map();
  let nextId = 0;
  let initialized = false;
  let failure;
  const transport = unixUpgrade(socketPath, stop);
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
