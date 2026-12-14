"""Read-only JSON-RPC transport for the local App Server control socket."""

import base64
import hashlib
import json
import os
import socket
import struct
import sys
import time

from .. import portable


_ACCEPT_SUFFIX = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_MESSAGE = 8 * 1024 * 1024
_MAX_HEADERS = 64 * 1024


class ProtocolError(Exception):
    pass


class RpcError(Exception):
    def __init__(self, code, message=None):
        super().__init__(message or f"RPC error {code}")
        self.code = code
        self.message = message


class AppServerRpc:
    def __init__(self, path, timeout=3):
        limit = 103 if sys.platform == "darwin" else 107
        encoded_path = os.fsencode(path)
        if not os.path.isabs(path) or b"\0" in encoded_path or len(encoded_path) > limit:
            raise ValueError("Invalid App Server Unix socket path.")
        self.path = path
        self.timeout = timeout
        self.socket = None
        self.buffer = bytearray()
        self.next_id = 0

    def __enter__(self):
        self.deadline = time.monotonic() + self.timeout
        if portable.WINDOWS:
            # Python on Windows has no AF_UNIX: the connection is made there, within the call's time.
            self.socket = portable.connect_unix(self.path, timeout=self.timeout)
        else:
            self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self._set_timeout()
            if not portable.WINDOWS:
                self.socket.connect(self.path)
            self._upgrade()
            self.request("initialize", {
                "clientInfo": {"name": "session-dns", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            })
            self._send_json({"method": "initialized"})
            return self
        except BaseException:
            self.socket.close()
            raise

    def __exit__(self, *exc):
        try:
            self._send_frame(8, b"\x03\xe8")
        except OSError:
            pass
        finally:
            self.socket.close()

    def _set_timeout(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("App Server probe deadline expired.")
        self.socket.settimeout(remaining)

    def _send(self, data):
        self._set_timeout()
        self.socket.sendall(data)

    def _receive(self):
        self._set_timeout()
        chunk = self.socket.recv(8192)
        if not chunk:
            raise ProtocolError("App Server closed the WebSocket connection.")
        self.buffer.extend(chunk)

    def _take(self, length):
        while len(self.buffer) < length:
            self._receive()
        result = bytes(self.buffer[:length])
        del self.buffer[:length]
        return result

    def _upgrade(self):
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self._send((
            "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii"))
        while True:
            separator = self.buffer.find(b"\r\n\r\n")
            if separator >= 0 or len(self.buffer) >= _MAX_HEADERS:
                break
            self._receive()
        if separator < 0 or separator >= _MAX_HEADERS:
            raise ProtocolError("App Server WebSocket Upgrade headers exceed the size limit.")
        raw = self._take(separator + 4)
        lines = raw.decode("latin-1").split("\r\n")
        if lines[0].split()[:2] != ["HTTP/1.1", "101"]:
            raise ProtocolError("App Server rejected WebSocket Upgrade.")
        headers = {}
        for line in lines[1:-2]:
            name, sep, value = line.partition(":")
            if not name or not sep:
                raise ProtocolError("App Server returned an invalid WebSocket Upgrade header.")
            headers.setdefault(name.lower(), []).append(value.strip())
        accept = base64.b64encode(
            hashlib.sha1((key + _ACCEPT_SUFFIX).encode("ascii"), usedforsecurity=False).digest()
        ).decode("ascii")
        connection_values = ",".join(headers.get("connection", [])).lower().split(",")
        if (
            headers.get("sec-websocket-accept") != [accept]
            or "upgrade" not in (token.strip() for token in connection_values)
            or [value.lower() for value in headers.get("upgrade", [])] != ["websocket"]
            or "sec-websocket-extensions" in headers
            or "sec-websocket-protocol" in headers
        ):
            raise ProtocolError("App Server returned an invalid WebSocket Upgrade response.")

    def _send_frame(self, opcode, data):
        length = len(data)
        if length < 126:
            header = bytes((0x80 | opcode, 0x80 | length))
        elif length <= 65535:
            header = struct.pack(">BBH", 0x80 | opcode, 0xFE, length)
        else:
            header = struct.pack(">BBQ", 0x80 | opcode, 0xFF, length)
        mask = os.urandom(4)
        payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(data))
        self._send(header + mask + payload)

    def _send_json(self, fields):
        self._send_frame(1, json.dumps({"jsonrpc": "2.0", **fields}).encode("utf-8"))

    def _receive_json(self):
        data = bytearray()
        fragmented = False
        while True:
            first, second = self._take(2)
            opcode, final = first & 0x0F, bool(first & 0x80)
            if first & 0x70 or second & 0x80 or opcode not in (0, 1, 8, 9, 10):
                raise ProtocolError("App Server sent an invalid WebSocket frame.")
            length = second
            if opcode >= 8 and (not final or length > 125):
                raise ProtocolError("App Server sent an invalid WebSocket control frame.")
            if length == 126:
                length, = struct.unpack(">H", self._take(2))
            elif length == 127:
                length, = struct.unpack(">Q", self._take(8))
            if opcode < 8 and len(data) + length > _MAX_MESSAGE:
                raise ProtocolError("App Server WebSocket message exceeds the size limit.")
            payload = self._take(length)
            if opcode == 8:
                raise ProtocolError("App Server closed the WebSocket connection.")
            if opcode == 9:
                self._send_frame(10, payload)
                continue
            if opcode == 10:
                continue
            if (opcode == 0) != fragmented:
                raise ProtocolError("App Server sent an invalid WebSocket continuation.")
            data.extend(payload)
            if final:
                break
            fragmented = True
        try:
            result = json.loads(data.decode("utf-8"))
        except ValueError as exc:
            raise ProtocolError("App Server returned invalid JSON.") from exc
        if not isinstance(result, dict):
            raise ProtocolError("App Server returned an invalid JSON-RPC message.")
        return result

    def request(self, method, params):
        self.next_id += 1
        request_id = self.next_id
        self._send_json({"id": request_id, "method": method, "params": params})
        while True:
            result = self._receive_json()
            # Notifications and server-initiated requests belong to interactive clients.
            if "method" in result or type(result.get("id")) is not int or result["id"] != request_id:
                continue
            error = result.get("error")
            if isinstance(error, dict) and type(error.get("code")) is int:
                message = error.get("message") if isinstance(error.get("message"), str) else None
                raise RpcError(error["code"], message)
            if "result" in result and ("error" not in result or error is None):
                return result["result"]
            raise ProtocolError("App Server returned an invalid JSON-RPC response.")
