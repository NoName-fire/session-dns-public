import http.client
import ipaddress
import json
from urllib.parse import urlsplit

from .base import HarnessAdapter


CONVERSATION_PATH = "/product.v1.ConversationService/GetConversation"
MAX_RESPONSE = 1024 * 1024
SOURCE = "agy.ConversationService/GetConversation"


def _loopback_addresses(address):
    # ANTIGRAVITY_LS_ADDRESS is documented as host:port without a scheme.
    url = urlsplit("//" + address)
    if (
        not url.hostname or not url.port or url.username is not None
        or url.password is not None or url.path or url.query or url.fragment
    ):
        raise ValueError("Invalid AGY language-server address.")
    if url.hostname == "localhost":
        return ("127.0.0.1", "::1"), url.port
    host = ipaddress.ip_address(url.hostname)
    if not host.is_loopback:
        raise ValueError("AGY language-server address must use loopback.")
    return (str(host),), url.port


class AgyAdapter(HarnessAdapter):
    harness = "agy"
    supports_probe = True

    def __init__(self, config):
        self.address = config.agy_address
        self.token = config.agy_token

    def probe(self, native_id: str) -> dict:
        def status(state, reason):
            return {"state": state, "source": SOURCE, "reason": reason}

        if not (self.address and self.token):
            return status("unknown", "AGY language-server address or CSRF token is missing.")
        try:
            hosts, port = _loopback_addresses(self.address)
        except ValueError:
            return status("unknown", "AGY language-server address must be a loopback host:port.")
        result = None
        response_status = None
        last_error = None
        for host in hosts:
            try:
                # HTTPConnection uses the selected address directly, with no proxies or redirects.
                connection = http.client.HTTPConnection(host, port, timeout=3)
                try:
                    connection.request("POST", CONVERSATION_PATH, json.dumps({"conversationId": native_id}), {
                        "Content-Type": "application/json",
                        "Connect-Protocol-Version": "1",
                        "x-antigravity-csrf-token": self.token,
                    })
                    response = connection.getresponse()
                    response_status = response.status
                    if response_status not in (200, 404):
                        return status("unknown", f"AGY language server returned HTTP {response_status}.")
                    body = response.read(MAX_RESPONSE + 1)
                    if len(body) > MAX_RESPONSE:
                        return status("unknown", "AGY language-server response exceeds the size limit.")
                    result = json.loads(body)
                    last_error = None
                    break
                finally:
                    connection.close()
            except OSError as exc:
                last_error = exc
                continue
            except (http.client.HTTPException, ValueError):
                return status("unknown", "Could not read a valid AGY language-server response.")
        if last_error is not None:
            return status("unknown", "Could not read a valid AGY language-server response.")
        if response_status == 404:
            if isinstance(result, dict) and result.get("code") == "not_found":
                return status("offline", "AGY language server could not find the conversation.")
            return status("unknown", "AGY language server returned HTTP 404.")

        if not isinstance(result, dict) or result.get("id") != native_id:
            return status("unknown", "AGY language server returned a different or missing conversation.")
        state = result.get("state")
        run_state = state.get("runState") if isinstance(state, dict) else None
        if run_state == "RUN_STATE_IDLE":
            return status("live:idle", "AGY conversation is running no turn.")
        if run_state == "RUN_STATE_RUNNING":
            return status("live:running", "AGY conversation is running a turn.")
        if run_state == "RUN_STATE_CANCELLING":
            return status("live:running", "AGY conversation is cancelling a turn.")
        return status("unknown", "AGY language server returned an unknown run state.")
