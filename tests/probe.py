"""Black-box probe for an isolated local run; simulates two OAuth clients."""

import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[1]
TARGET = json.loads((ROOT / "runtime" / "status.json").read_text())
if TARGET["mode"] != "local":
    raise SystemExit("Run with ./salon start --local first. Probes must stay out of Web audit logs.")
BASE = urlsplit(TARGET["url"])
ADMIN = urlsplit(TARGET["admin_url"])
EXPECT_WRITE = os.environ.get("SALON_EXPECT_MCP_WRITE") == "1"
ADMIN_TOKEN = (ROOT / "runtime" / "admin-token").read_text().strip()
EXTENSION = "chrome-extension://" + "a" * 32
PASSWORD = json.loads((ROOT / "runtime" / "mcpx" / "config.yaml").read_text())["auth"]["oauth"]["password"]


def send(path, data=None, *, form=False, token=None, origin=None, expect_referrer=None, target=BASE):
    headers = {"Accept": "application/json, text/event-stream"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
        data = urlencode(data) if form else json.dumps(data)
    if token:
        headers["Authorization"] = "Bearer " + token
    if origin:
        headers["Origin"] = origin
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=8)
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


def admin(path, data=None):
    status, _, value = send("/api/" + path, data, token=ADMIN_TOKEN, origin=EXTENSION, target=ADMIN)
    assert status == 200, (path, status)
    return value


def call(name, token, **arguments):
    status, response = rpc("tools/call", {"name": name, "arguments": arguments}, token)
    assert status == 200, (name, status)
    return response["result"]


def authorize(callback, client_name, auth_method):
    status, _, result = send("/mcp/oauth/register", {
        "redirect_uris": [callback], "token_endpoint_auth_method": auth_method, "client_name": client_name,
    })
    assert status == 201, (client_name, "registration", status)
    assert "refresh_token" in result["grant_types"]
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
    assert rpc("tools/list", token=result["access_token"])[0] == 200
    refresh_token = result["refresh_token"]
    status, _, refreshed = send("/mcp/oauth/token", {
        "grant_type": "refresh_token", "client_id": params["client_id"], "refresh_token": refresh_token,
        "resource": TARGET["url"], **client_auth,
    }, form=True)
    assert status == 200, (client_name, "refresh", status)
    assert refreshed["expires_in"] == result["expires_in"]
    assert refreshed["refresh_token"] and refreshed["refresh_token"] != refresh_token
    return refreshed["access_token"]


audit_path = ROOT / "runtime" / "audit-local.jsonl"
try:
    audit_offset = audit_path.stat().st_size
except FileNotFoundError:
    audit_offset = 0

status, _, metadata = send("/.well-known/oauth-protected-resource/mcp")
assert status == 200 and metadata["resource"] == TARGET["url"]
assert send("/mcp/oauth/register", {"redirect_uris": ["https://example.com/"]})[0] == 400
assert rpc("tools/list")[0] == 401
assert rpc("tools/list", token="invalid.claim.signature")[0] == 401
assert rpc("tools/list", token="bad-token")[0] == 401
assert send("/runtime/mcpx/config.yaml")[0] == 404
assert send("/api/state")[0] == 404
assert ADMIN.scheme == "http" and ADMIN.hostname == "127.0.0.1" and ADMIN.port != BASE.port
assert send("/api/state", target=ADMIN)[0] == 401
assert send("/api/state", token="bad", target=ADMIN)[0] == 401
assert send("/api/state", token=ADMIN_TOKEN, origin="https://example.com", target=ADMIN)[0] == 403
assert admin("state")["room"]["room_id"] == "salon-001"

markers, tokens = [], []
for platform, callback, auth_method in (
    ("ChatGPT simulation", "https://chatgpt.com/connector/oauth/local-probe", "none"),
    ("Gemini simulation", "https://oauth-redirect.googleusercontent.com/a/local-probe", "client_secret_post"),
):
    token = authorize(callback, platform, auth_method)
    tokens.append(token)
    status, result = rpc("initialize", {
        "clientInfo": {"name": "Local probe", "version": "1"},
        "protocolVersion": "2025-03-26", "capabilities": {},
    }, token=token)
    assert status == 200 and result["result"]["capabilities"] == {"tools": {}}, (platform, "initialize", status)
    status, result = rpc("tools/list", token=token)
    assert status == 200, (platform, "tools/list", status)
    tools = {item["name"]: item for item in result["result"]["tools"]}
    expected = {"get_room", "read_messages", "read_topic", "get_turn_packet"}
    if EXPECT_WRITE:
        expected.add("submit_turn_reply")
        annotations = tools["submit_turn_reply"]["annotations"]
        assert not annotations["readOnlyHint"] and not annotations["destructiveHint"] and annotations["idempotentHint"]
    assert set(tools) == expected
    assert tools["get_turn_packet"]["inputSchema"]["properties"] == {}
    assert tools["get_turn_packet"]["inputSchema"]["required"] == []
    assert tools["get_turn_packet"]["annotations"]["readOnlyHint"]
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
    print(f"{platform}: OAuth PKCE and refresh, MCP initialize, tool inventory, marker read, room and write isolation PASS")
assert len(set(markers)) == 1
print("Both clients read the same P0 marker.")

chatgpt, gemini = tokens
assert send("/api/state", token=chatgpt)[0] == 404
assert call("get_turn_packet", chatgpt)["structuredContent"]["status"] == "wait"
assert call("get_turn_packet", chatgpt, seat="gemini")["isError"]
default_topic = call("get_room", chatgpt)["structuredContent"]["current_topic"]["topic_id"]
topic_id = admin("topics", {"title": "Local turn probe", "goal": "Verify the v2 flow", "activate": False})["topic_id"]
public_text = "Probe public point"
meta_text = "Probe private note"
point = admin("messages", {"topic_id": topic_id, "content": public_text})
admin("messages", {"topic_id": topic_id, "content": meta_text, "channel": "meta"})
assert call("read_messages", gemini)["structuredContent"]["topic_id"] == default_topic
scoped = call("read_topic", gemini, topic_id=topic_id)["structuredContent"]
assert scoped["topic"]["topic_id"] == topic_id and scoped["messages"] == [point]
admin("bridge/bind", {"seat": "chatgpt", "topic_id": topic_id, "tab_id": 1})
turn = admin("turns", {"assignee": "chatgpt", "focus_instruction": "Respond to the point", "topic_id": topic_id})
turn_id = turn["turn_id"]
dispatch = admin("bridge/poll", {"seat": "chatgpt"})
assert dispatch["turn_id"] == turn_id and dispatch["kind"] == "turn"
assert call("get_turn_packet", gemini)["structuredContent"]["status"] == "wait"
packet = call("get_turn_packet", chatgpt)["structuredContent"]
assert packet["schema_version"] == 2 and packet["turn_id"] == turn_id and packet["new_messages"] == [point]
assert call("get_turn_packet", chatgpt)["structuredContent"] == packet
reply = {"turn_id": turn_id, "dispatch_nonce": dispatch["dispatch_nonce"],
         "content": packet["turn_tag"] + "\nProbe draft reply"}
assert call("submit_turn_reply", gemini, **reply)["isError"]
if EXPECT_WRITE:
    assert call("submit_turn_reply", chatgpt, **reply, convergence_vote="invalid")["isError"]
    accepted = call("submit_turn_reply", chatgpt, **reply, convergence_vote="continue")["structuredContent"]
    assert accepted["status"] == "draft_received"
    assert call("submit_turn_reply", chatgpt, **reply, convergence_vote="continue")["structuredContent"] == accepted
else:
    assert call("submit_turn_reply", chatgpt, **reply)["isError"]
    assert admin("bridge/capture", {"seat": "chatgpt", **reply})["status"] == "draft_received"
state = admin(f"state?topic_id={topic_id}")
assert state["cursors"] == [] and state["public_messages"] == [point]
assert state["turns"][0]["draft_source"] == ("mcp_write" if EXPECT_WRITE else "web_bridge")
published = admin(f"turns/{turn_id}/publish", {})
assert published["turn"]["status"] == "published" and published["message"]["turn_id"] == turn_id
assert admin(f"state?topic_id={topic_id}")["cursors"][0]["last_committed_seq"] == point["seq"]
assert call("get_turn_packet", chatgpt)["structuredContent"]["status"] == "wait"

with audit_path.open("rb") as stream:
    stream.seek(audit_offset)
    audit = stream.read().decode("utf-8")
entries = [row for line in audit.splitlines() if (row := json.loads(line)).get("turn_id") == turn_id]
assert any(row["client"] == "chatgpt" and row["client_fingerprint"] and row["tool"] == "get_turn_packet"
           and row["topic_id"] == topic_id and row["status"] == "your_turn" and row["returned_seq"] == [point["seq"]]
           for row in entries)
assert all(value not in audit for value in (*markers, ADMIN_TOKEN, PASSWORD, dispatch["dispatch_nonce"],
                                             public_text, meta_text, "Probe draft reply"))
print(f"Turn packets, authenticated loopback bridge, metadata-only audit, and MCP write {'enabled' if EXPECT_WRITE else 'disabled'} PASS")
