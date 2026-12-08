# AI Salon validation

Recorded 2026-12-08 CST, Darwin arm64, Python 3.13.13, SQLite 3.53.1, MCPX 0.9.7 (0d2904c), cloudflared 2026.9.1.

## Environment

- Project: `~/Projects/ai-salon`.
- Reuse installed MCPX and cloudflared binaries from `~/Library/Application Support/ArrowMcpxSource/bin`. The Arrow installation, processes, and workspace configuration were left alone. No resident MCPX or cloudflared process was found at preflight.
- Isolated MCPX configuration and state: `runtime/mcpx/`. MCPX binds to loopback and handles OAuth authorization, DCR, S256 PKCE and bearer validation. Each Web connector receives its own client credentials and token. The gateway grants room-scoped read access after MCPX validates the bearer; Web write and workspace tools are absent.
- The gateway serves Streamable HTTP. A dedicated cloudflared quick tunnel forwards HTTPS to the gateway, which binds to loopback. The temporary URL changes after restart. `./salon status` shows the live URL and mode.
- Public log: `data/salon.sqlite3`, SQLite WAL, one room `salon-001`, one topic `literature-001`. Public messages have monotonic sequences. Human operators publish through `./salon publish`; a stable request ID makes retry idempotent.
- Diagnostic logs: `runtime/service.log`, `runtime/mcpx.log`, and `runtime/tunnel.log`. The HTTPS tool-call audit is `runtime/audit.jsonl`. Local test identities are in `runtime/audit-local.jsonl`.
- Read tools: `get_room`, `read_messages`, `read_topic`. The audit includes a hashed OAuth client ID attributed by the registered platform callback, tool, room, sequence numbers, and the P0 marker when returned. Conversation body, OAuth secrets, and request headers are excluded.

## Results

| Stage | Status | Evidence |
| --- | --- | --- |
| P0 loopback | PASS | Two simulated OAuth clients passed DCR, wrong and correct approval-code handling, PKCE token exchange, MCP initialization, tool discovery and separate authenticated reads of the same marker at seq 1. Both were refused writes, other-room reads, and workspace/terminal calls. Missing/invalid tokens returned 401. |
| P0 HTTPS gateway | PASS | Quick tunnel registered over HTTP/2. Public network checks returned the correct protected-resource metadata, 401 for anonymous MCP, 404 for the configuration path. |
| P0 official Web | PASS | Both users completed OAuth. At 16:34:05 and 16:34:11 CST respectively, ChatGPT and Gemini made separate authenticated `read_messages` calls for `salon-001`. Both responses returned `seq=1` and `SALON-P0-HELLO-73288808cd89`. The prompt omitted the marker. Evidence is in `runtime/audit.jsonl`, separate from the loopback probes. |
| P1 local | PASS | Four storage tests covered concurrent appends, pagination across page limits and large content, replay/conflict, reopening durable data, exact Chinese/Markdown preservation, literal instruction text, reply links, room/topic isolation, and pause state. |
| P1 official Web cross-dialogue | PASS | Employment discussion followed the user's requested two-reply order. ChatGPT read the user-selected Gemini statement and the user's question (seq 2 and 3) and responded in its Web chat. At the user's instruction Codex relayed that response as seq 4. Gemini read seq 2–4 and completed an on-topic response to ChatGPT in its Web chat. |
| P2 browser assistance | PASS | Codex used the supported Chrome extension to prepare both connection forms and trigger one read-only probe in each native Web chat after the user completed authorization. Per-turn instructions are in the HTML guide. |

## Reproduce

```sh
cd ~/Projects/ai-salon
PYTHONPATH=src python3 -m unittest discover -s tests -v
./salon start --local
python3 tests/probe.py
./salon stop
./salon start
./salon status
./salon audit
```

Run the loopback test sequence while the HTTPS instance is stopped. Its test authorization-code exchange goes directly to the test loopback instance and never follows the callback to the real platform. The read-only probe cannot change the discussion log.

The Terminal reported `Start AI Salon first.` under alternate locale or timezone settings while the HTTPS process was alive. The CLI now formats its process identity consistently. Verified the existing supervisor and the masked approval-code check from a pseudo-terminal under three locale/timezone combinations. The active URL and authorization pages were preserved.

Both official Web flows returned 403 on approval form submission. The authorization HTML used `Referrer-Policy: no-referrer`, which makes browser form navigation send `Origin: null`. The gateway refused that origin before checking the approval code. The form GET now uses `same-origin`; other responses retain `no-referrer`, and unexpected origins are still refused. Chrome submitting an intentionally wrong value reached MCPX and returned `invalid password` (401). The loopback probes confirmed correct-code 302 and token 200 for both client-auth modes. After the service restart issued a new quick-tunnel URL and approval code, the user completed both approvals and both Web reads passed as recorded above.

For real Web testing, use the temporary URL shown by `./salon status`. Use `./salon access-code` in the owner's Terminal to complete the MCPX authorization page. The URL opens no data without the bearer. Send the initial test prompt from new ChatGPT and Gemini chats, then compare server audit entries. Follow the guide for the cross-dialogue.

Rollback: `./salon stop` tears down the isolated gateway, MCPX and tunnel and keeps the SQLite log. If Web connectors were created, remove AI Salon from the two native settings screens. Restart creates fresh OAuth signing credentials; restarting the quick tunnel requires updating or reconnecting the Web apps with its new URL.

## Platform sources

- [ChatGPT custom MCP server and Pro permissions](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)
- [Gemini custom apps](https://support.google.com/gemini/answer/17209137)
- [Gemini OAuth implementation guide](https://developers.google.com/connected-apps/mcp/oauth)
- [MCP specification](https://modelcontextprotocol.io/specification/)
