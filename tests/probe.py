"""Black-box probe for an isolated local run; simulates two OAuth clients."""

import base64
import hashlib
import http.client
import json
from pathlib import Path
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[1]
TARGET = json.loads((ROOT / "runtime" / "status.json").read_text())
if TARGET["mode"] != "local":
    raise SystemExit("Run with ./salon start --local first. Probes must stay out of Web audit logs.")
BASE = urlsplit(TARGET["url"])
PASSWORD = json.loads((ROOT / "runtime" / "mcpx" / "config.yaml").read_text())["auth"]["oauth"]["password"]


def send(path, data=None, *, form=False, token=None, origin=None, expect_referrer=None):
    headers = {"Accept": "application/json, text/event-stream"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
        data = urlencode(data) if form else json.dumps(data)
    if token:
        headers["Authorization"] = "Bearer " + token
    if origin:
        headers["Origin"] = origin
    conn = http.client.HTTPConnection(BASE.hostname, BASE.port, timeout=8)
    try:
        conn.request("POST" if data is not None else "GET", path, data, headers)
        response = conn.getresponse()
        if expect_referrer:
            assert response.getheader("Referrer-Policy") == expect_referrer
        payload = response.read()
        if response.getheader("Content-Type", "").startswith("application/json"):
            payload = json.loads(payload)
        return response.status, response.getheader("Location"), payload
    finally:
        conn.close()


def rpc(method, params=None, token=None):
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    status, _, result = send("/mcp", request, token=token)
    return status, result


def authorize(callback, client_name, auth_method):
    status, _, result = send("/mcp/oauth/register", {
        "redirect_uris": [callback], "token_endpoint_auth_method": auth_method, "client_name": client_name,
    })
    assert status == 201, (client_name, "registration", status)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = {
        "client_id": result["client_id"], "redirect_uri": callback, "code_challenge": challenge,
        "code_challenge_method": "S256", "response_type": "code", "scope": "mcp",
        "state": "local-probe", "resource": TARGET["url"],
    }
    client_auth = {"client_secret": result["client_secret"]} if "client_secret" in result else {}
    status, _, _ = send("/mcp/oauth/authorize?" + urlencode(params), expect_referrer="same-origin")
    assert status == 200, (client_name, "authorize GET", status)
    for bad_origin in ("null", "https://example.com"):
        status, _, _ = send("/mcp/oauth/authorize", {**params, "password": "incorrect"},
                            form=True, origin=bad_origin)
        assert status == 403, (client_name, "strict origin", status)
    origin = f"{BASE.scheme}://{BASE.netloc}"
    status, _, _ = send("/mcp/oauth/authorize", {**params, "password": "incorrect"}, form=True, origin=origin)
    assert status == 401, (client_name, "wrong password", status)
    status, location, _ = send("/mcp/oauth/authorize", {**params, "password": PASSWORD},
                               form=True, origin=origin, expect_referrer="no-referrer")
    assert status == 302, (client_name, "authorize POST", status)
    # Extract only from our local server's response. Never follow the platform callback.
    redirect = urlsplit(location)
    code = parse_qs(redirect.query)["code"][0]
    status, _, result = send("/mcp/oauth/token", {
        "grant_type": "authorization_code", "client_id": params["client_id"],
        "redirect_uri": callback, "code": code, "code_verifier": verifier, "resource": TARGET["url"],
        **client_auth,
    }, form=True)
    assert status == 200, (client_name, "token", status)
    return result["access_token"]


status, _, metadata = send("/.well-known/oauth-protected-resource/mcp")
assert status == 200 and metadata["resource"] == TARGET["url"]
assert send("/mcp/oauth/register", {"redirect_uris": ["https://example.com/"]})[0] == 400
assert rpc("tools/list")[0] == 401
assert rpc("tools/list", token="invalid.claim.signature")[0] == 401
assert rpc("tools/list", token="bad-token")[0] == 401
assert send("/runtime/mcpx/config.yaml")[0] == 404

markers = []
for platform, callback, auth_method in (
    ("ChatGPT simulation", "https://chatgpt.com/connector/oauth/local-probe", "none"),
    ("Gemini simulation", "https://oauth-redirect.googleusercontent.com/a/local-probe", "client_secret_post"),
):
    token = authorize(callback, platform, auth_method)
    status, result = rpc("initialize", {
        "clientInfo": {"name": "Local probe", "version": "1"},
        "protocolVersion": "2025-03-26", "capabilities": {},
    }, token=token)
    assert status == 200 and result["result"]["capabilities"] == {"tools": {}}, (platform, "initialize", status)
    status, result = rpc("tools/list", token=token)
    assert status == 200, (platform, "tools/list", status)
    assert {item["name"] for item in result["result"]["tools"]} == {"get_room", "read_messages", "read_topic"}
    status, result = rpc("tools/call", {"name": "read_messages", "arguments": {"room_id": "salon-001"}}, token)
    assert status == 200, (platform, "read_messages", status)
    data = result["result"]["structuredContent"]
    assert data == json.loads(result["result"]["content"][0]["text"])
    row = data["messages"][0]
    assert row["seq"] == 1 and row["content"].startswith("SALON-P0-HELLO-")
    markers.append(row["content"])
    for name, args in (
        ("read_messages", {"room_id": "another-room"}),
        ("post_message", {"room_id": "salon-001", "content": "blocked"}),
        ("workspace", {}),
        ("terminal", {}),
    ):
        status, result = rpc("tools/call", {"name": name, "arguments": args}, token)
        assert status == 200 and result["result"].get("isError") is True, (platform, "tool refusal", name)
    print(f"{platform}: OAuth PKCE, MCP initialize, 3 read tools, marker read, room and write isolation PASS")
assert len(set(markers)) == 1
print(f"Same marker: {markers[0]}")
