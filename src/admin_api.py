"""Bearer-authenticated loopback API for the local console and tab bridge."""

from functools import partial
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from inspect import signature
import json
from math import isfinite
import re
from urllib.parse import parse_qs, unquote
import uuid

from console_ui import load_console_html
from orchestrator import Orchestrator
from salon_store import SalonError, encode

EXTENSION_ORIGIN = re.compile(r"chrome-extension://[a-z0-9_-]+")
MAX_BODY = 512 * 1024


def finite_number(value):
    number = float(value)
    if not isfinite(number):
        raise ValueError("Expected a finite JSON number.")
    return number


class AdminServer(ThreadingHTTPServer):
    def __init__(self, port, store, token, *, mcp_write_enabled=False):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", token):
            raise ValueError("Invalid persisted Admin token.")
        super().__init__(("127.0.0.1", port), AdminHandler)
        self.store = store
        self.mcp_write_enabled = bool(mcp_write_enabled)
        self.bearer = ("Bearer " + token).encode("ascii")
        self.origins = {f"http://{host}:{self.server_port}" for host in ("127.0.0.1", "localhost")}

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}"

    def snapshot_state(self, topic_id=None):
        state = self.store.snapshot_state(topic_id)
        state["room"]["mcp_write_enabled"] = self.mcp_write_enabled
        return state

    def post_message(self, content, author="human", reply_seq=None, request_id=None, *,
                     topic_id=None, channel="public", structured=None, auto_continue=False):
        message = self.store.post(author, content, reply_seq, str(uuid.uuid4()) if request_id is None else request_id,
                                  topic_id=topic_id, channel=channel, structured=structured)
        if auto_continue and channel == "public" and author == "human":
            message["loop"] = Orchestrator(self.store).continue_after_human_message(message["topic_id"])
        return message

    def capture(self, seat, turn_id, dispatch_nonce, content, structured=None, manual=False):
        if self.mcp_write_enabled and not manual:
            raise SalonError("MCP write mode is active; DOM capture is disabled to prevent dual writers.")
        return self.store.submit_draft(turn_id, dispatch_nonce, seat, content,
                                       "manual_rescue" if manual else "web_bridge", structured=structured)

    def sync_reply(self, seat, content, topic_id=None, resume_loop=True):
        return self.store.recover_existing_reply(seat, content, topic_id=topic_id, source="page_sync",
                                                 resume_loop=resume_loop)

    def start_loop(self, topic_id=None, first_seat="chatgpt", focus_instruction=None, cited_seqs=None):
        return Orchestrator(self.store).start_loop(topic_id, first_seat=first_seat,
                                                   focus_instruction=focus_instruction, cited_seqs=cited_seqs)

    def route(self, method, path):
        store = self.store
        direct = {
            ("GET", "/api/state"): self.snapshot_state,
            ("GET", "/api/topics"): store.list_topics,
            ("POST", "/api/topics"): store.create_topic,
            ("POST", "/api/turns"): store.create_turn,
            ("POST", "/api/loop/start"): self.start_loop,
            ("POST", "/api/messages"): self.post_message,
            ("POST", "/api/room/pause"): partial(store.pause, True),
            ("POST", "/api/room/resume"): partial(store.pause, False),
            ("POST", "/api/bridge/bind"): store.upsert_seat_binding,
            ("POST", "/api/bridge/heartbeat"): store.heartbeat_seat_binding,
            ("POST", "/api/bridge/poll"): store.claim_next_dispatch,
            ("POST", "/api/bridge/capture"): self.capture,
            ("POST", "/api/bridge/sync-reply"): self.sync_reply,
            ("POST", "/api/bridge/report-issue"): store.report_bridge_issue,
        }
        if (method, path) in direct:
            return direct[method, path]
        match = re.fullmatch(r"/api/(topics|turns|messages)/([^/]+)(?:/([^/]+))?", path)
        if match is None:
            return None
        collection, key, action = match.groups()
        handler = {
            ("PATCH", "topics", None): store.update_topic,
            ("POST", "topics", "activate"): store.activate_topic,
            ("POST", "topics", "approve"): store.approve_topic_scope,
            ("GET", "turns", None): store.get_turn,
            ("POST", "turns", "publish"): store.publish_turn,
            ("POST", "turns", "cancel"): store.cancel_turn,
            ("POST", "turns", "needs-human"): store.mark_turn_needs_human,
            ("POST", "turns", "nudge"): store.request_nudge,
            ("POST", "messages", "retract"): store.retract_message,
            ("POST", "messages", "supersede"): store.supersede_message,
        }.get((method, collection, action))
        if handler is None:
            return None
        key = unquote(key)
        if collection == "messages":
            if not key.isascii() or not key.isdecimal() or len(key) > 19:
                raise SalonError("Invalid message sequence.")
            key = int(key)
        return partial(handler, key)


class AdminHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, _format, *_args):
        # Admin paths, bodies and credentials are not written to the public audit log.
        pass

    def respond(self, status, value=None, *, origin=None):
        payload = b"" if status == 204 else encode(value).encode()
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        if status == 204:
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def respond_console(self):
        payload = load_console_html().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(payload)

    def arguments(self, query):
        if self.command in ("GET", "HEAD"):
            values = parse_qs(query, keep_blank_values=True)
            if any(len(items) != 1 for items in values.values()):
                raise SalonError("Query parameters must not be repeated.")
            return {key: items[0] for key, items in values.items()}
        lengths = self.headers.get_all("Content-Length", ["0"])
        if (self.headers.get("Transfer-Encoding") or len(lengths) != 1 or
                not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0]) > 10):
            raise SalonError("Invalid Content-Length.")
        size = int(lengths[0])
        if size > MAX_BODY:
            raise SalonError("JSON body is too large.")
        if not size:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise SalonError("Expected an application/json body.")
        body = self.rfile.read(size)
        if len(body) != size:
            raise SalonError("Incomplete JSON body.")
        try:
            value = json.loads(body, parse_constant=finite_number, parse_float=finite_number)
        except (ValueError, RecursionError) as exc:
            raise SalonError("Invalid JSON body.") from exc
        if not isinstance(value, dict):
            raise SalonError("Expected a JSON object.")
        return value

    def handle_request(self):
        path, _, query = self.path.partition("?")
        console = self.command in ("GET", "HEAD") and path in ("/", "/ui")
        if not console and not path.startswith("/api/"):
            return self.respond(404, {"error": "Not found."})
        origins = self.headers.get_all("Origin", [""])
        origin = origins[0]
        if len(origins) != 1 or (origin and origin not in self.server.origins and not EXTENSION_ORIGIN.fullmatch(origin)):
            return self.respond(403, {"error": "Origin is not allowed."})
        if console:
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1 or f"http://{hosts[0].lower()}" not in self.server.origins:
                return self.respond(403, {"error": "Host is not allowed."})
            return self.respond_console()
        if self.command == "OPTIONS" and origin:
            return self.respond(204, origin=origin)
        auth = self.headers.get_all("Authorization", [""])
        if len(auth) != 1 or not hmac.compare_digest(auth[0].encode("latin1"), self.server.bearer):
            return self.respond(401, {"error": "Unauthorized."}, origin=origin)
        if self.command == "OPTIONS":
            return self.respond(204, origin=origin)
        try:
            method = "GET" if self.command == "HEAD" else self.command
            handler = self.server.route(method, path)
            if handler is None:
                return self.respond(404, {"error": "Not found."}, origin=origin)
            arguments = self.arguments(query)
            try:
                signature(handler).bind(**arguments)
            except TypeError as exc:
                raise SalonError("Invalid endpoint arguments.") from exc
            value = handler(**arguments)
        except (SalonError, UnicodeError) as exc:
            return self.respond(400, {"error": str(exc)}, origin=origin)
        self.respond(200, value, origin=origin)

    do_GET = do_HEAD = do_POST = do_PATCH = do_OPTIONS = do_PUT = do_DELETE = handle_request
