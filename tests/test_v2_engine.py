import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import plistlib
import signal
import sqlite3
import stat
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import quote_plus, urlencode

from admin_api import AdminServer
from gateway import Gateway
import runtime
from salon_store import QUESTION, ROOM, TOPIC, SalonError, Store


class MigrationTest(unittest.TestCase):
    def test_v1_migration_and_reopen_preserve_rows_and_pause(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.sqlite3"
            store = Store(path)
            legacy = [
                (2, "m-1", "human", "2025-01-01T00:00:00+00:00", None, "原文\r\n", "p0-seed"),
                (8, "m-2", "gemini", "2025-01-02T00:00:00+00:00", "m-1", "回信\n", "r-2"),
                (19, "m-3", "chatgpt", "2025-01-03T00:00:00+00:00", "m-2", "Third", "r-3"),
            ]
            with store.connect() as db:
                db.executescript("""
                    PRAGMA journal_mode=WAL;
                    CREATE TABLE room_state (
                        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                        paused INTEGER NOT NULL CHECK (paused IN (0, 1))
                    );
                    INSERT INTO room_state VALUES (1, 1);
                    CREATE TABLE messages (
                        seq INTEGER PRIMARY KEY,
                        message_id TEXT NOT NULL UNIQUE,
                        author TEXT NOT NULL CHECK (author IN ('human', 'chatgpt', 'gemini')),
                        created_at TEXT NOT NULL,
                        reply_to TEXT REFERENCES messages(message_id),
                        content TEXT NOT NULL,
                        client_request_id TEXT NOT NULL UNIQUE
                    );
                """)
                db.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?)", legacy)
            store.initialize()
            original = store.snapshot_state()
            self.assertTrue(original["room"]["paused"])
            self.assertEqual(original["room"]["latest_seq"], 19)
            self.assertEqual(original["topic"]["topic_id"], TOPIC)
            self.assertEqual(original["topic"]["title"], "Legacy Salon")
            self.assertEqual(original["topic"]["goal"], QUESTION)
            self.assertEqual(original["topic"]["phase"], "debate")
            self.assertEqual(original["topic"]["status"], "active")
            keys = ("seq", "message_id", "author", "created_at", "reply_to", "content", "client_request_id")
            for message, old in zip(original["public_messages"], legacy, strict=True):
                self.assertEqual(tuple(message[key] for key in keys), old)
                self.assertEqual((message["topic_id"], message["channel"], message["visibility"], message["turn_id"]),
                                 (TOPIC, "public", "active", None))
            reopened = Store(path)
            self.assertEqual(reopened.seed(), original["public_messages"][0])
            reopened.initialize()
            self.assertEqual(original, reopened.snapshot_state())
            with reopened.connect() as db:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(reopened.post("human", "Append", 19, "append")["seq"], 20)
            reopened.create_topic("Next", "New goal", topic_id="next")
            reopened.initialize()
            self.assertEqual(reopened.get_topic()["topic_id"], "next")


class EngineFixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "salon.sqlite3")
        self.seed = self.store.seed()

    def post(self, content, *, topic_id=None, channel="public", author="human"):
        return self.store.post(author, content, None, content, topic_id=topic_id, channel=channel)

    def draft(self, turn, *, author=None, nonce=None, content=None, source="web_bridge"):
        return self.store.submit_draft(turn["turn_id"], nonce or turn["dispatch_nonce"],
                                       author or turn["assignee"], content or turn["turn_tag"] + "\nDraft", source)


class EngineTest(EngineFixture):
    def test_multi_topic_isolation_activation_and_global_inflight_index(self):
        second = self.store.create_topic("Another topic", "A different goal", ["Premise"],
                                         activate=False, topic_id="second")
        one = self.post("one")
        two = self.post("two", topic_id=second["topic_id"])
        self.assertEqual(self.store.read(ROOM)["messages"], [self.seed, one])
        self.assertEqual(self.store.read(ROOM, topic_id="second")["messages"], [two])
        self.assertEqual(self.store.read_topic(ROOM, topic_id="second")["topic"]["goal"], "A different goal")
        self.assertEqual(self.store.room(ROOM)["latest_seq"], one["seq"])
        with self.assertRaises(SalonError):
            self.store.post("human", "Cross-topic reply", two["seq"], "cross-topic")
        with self.assertRaises(SalonError):
            self.store.post("human", "one", None, "one", topic_id="second")
        turn = self.store.create_turn("chatgpt", "Discuss the first topic")
        with self.assertRaisesRegex(SalonError, "in-flight"):
            self.store.create_turn("chatgpt", "Other topic", topic_id="second")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "turns.assignee"), self.store.connect() as db:
            db.execute("""INSERT INTO turns (turn_id, topic_id, round_no, dispatch_nonce, turn_tag, assignee,
                       focus_instruction, frozen_packet_json, status, created_at, updated_at)
                       VALUES ('duplicate', 'second', 1, 'nonce', 'tag', 'chatgpt', 'focus', '{}', 'queued', 't', 't')""")
        other = self.store.create_turn("gemini", "Discuss the second topic", topic_id="second")
        self.assertEqual(other["round_no"], 1)
        self.assertNotEqual(other["turn_tag"], turn["turn_tag"])
        self.assertEqual(self.store.get_turn_packet("gemini")["new_messages"], [two])
        with self.assertRaisesRegex(SalonError, "in-flight"):
            self.store.activate_topic("second")
        with self.assertRaisesRegex(SalonError, "in-flight"):
            self.store.create_topic("Uncommitted topic", "goal", topic_id="failed")
        self.assertEqual([t["topic_id"] for t in self.store.list_topics()], [TOPIC, "second"])
        self.store.activate_topic("second", cancel_inflight=True)
        for item in (turn, other):
            self.assertEqual(self.store.get_turn(item["turn_id"])["status"], "cancelled")
        self.assertEqual(self.store.read(ROOM)["messages"], [two])
        turn = self.store.create_turn("chatgpt", "Discuss actively")
        self.assertEqual(turn["round_no"], 2)
        self.store.create_topic("New active topic", "goal", topic_id="new", cancel_inflight=True)
        self.assertEqual(self.store.get_turn(turn["turn_id"])["status"], "cancelled")
        self.assertEqual(self.store.room(ROOM)["current_topic"]["topic_id"], "new")

    def test_concurrent_creation_has_one_winner(self):
        def create():
            try:
                return self.store.create_turn("chatgpt", "Same seat")
            except SalonError as exc:
                self.assertIn("in-flight", str(exc))
                return None

        with ThreadPoolExecutor(max_workers=4) as workers:
            turns = list(workers.map(lambda _: create(), range(8)))
        self.assertEqual(len([turn for turn in turns if turn is not None]), 1)
        self.assertEqual(len(self.store.snapshot_state()["turns"]), 1)

    def test_frozen_packet_human_interjection_and_explicit_citations(self):
        n = self.post("original", author="gemini")
        self.store.update_topic(TOPIC, premises=["First premise"], summary_state={"consensus": ["First point"]})
        turn = self.store.create_turn("chatgpt", "Focus", auto_dispatch=True)
        turn_id = turn["turn_id"]
        self.assertRegex(turn["turn_tag"], r"^\[TURN-01-[0-9A-F]{4}\]$")
        self.assertEqual(turn["packet_high_water_seq"], n["seq"])
        self.assertEqual(self.store.snapshot_state()["cursors"], [])
        frozen = self.store.get_turn_packet("chatgpt")
        first_ack = self.store.get_turn(turn_id)
        self.assertEqual(first_ack["status"], "read_acked")
        self.assertIsNotNone(first_ack["read_at"])
        self.assertEqual(frozen, turn["frozen_packet"])
        self.assertEqual(frozen["new_messages"], [n])
        self.assertEqual(frozen["topic_charter"]["premises"], ["First premise"])
        self.assertEqual(frozen["rolling_summary"]["consensus"], ["First point"])
        self.assertEqual(self.store.get_turn_packet("gemini")["reason"], "not_your_turn")
        interjection = self.post("interjection")
        self.store.update_topic(TOPIC, premises=["Edited premise"], summary_state={"consensus": ["Edited point"]})
        self.assertEqual(self.store.get_turn_packet("chatgpt"), frozen)
        self.assertEqual(self.store.get_turn(turn_id), first_ack)
        self.assertEqual(self.store.snapshot_state()["cursors"], [])
        self.draft(turn)
        published = self.store.publish_turn(turn_id)["message"]
        self.assertEqual(interjection["seq"], n["seq"] + 1)
        self.assertEqual(published["seq"], n["seq"] + 2)
        cursor, = self.store.snapshot_state()["cursors"]
        self.assertEqual(cursor["last_committed_seq"], n["seq"])
        self.assertEqual(cursor["last_turn_id"], turn_id)
        next_turn = self.store.create_turn("chatgpt", "Continue", cited_seqs=[n["seq"], self.seed["seq"]])
        self.assertEqual(next_turn["packet_high_water_seq"], published["seq"])
        packet = self.store.get_turn_packet("chatgpt")
        self.assertEqual(packet["new_messages"], [interjection])
        self.assertEqual(packet["cited_messages"], [n, self.seed])
        self.assertEqual(packet["topic_charter"]["premises"], ["Edited premise"])
        self.assertEqual(self.store.snapshot_state()["cursors"], [cursor])
        gemini = self.store.create_turn("gemini", "Respond to ChatGPT")
        self.assertIn(published, gemini["frozen_packet"]["new_messages"])

    def test_draft_binding_and_terminal_rejections(self):
        turn = self.store.create_turn("chatgpt", "Focus", auto_dispatch=True)
        with self.assertRaisesRegex(SalonError, "another seat"):
            self.draft(turn, author="gemini")
        with self.assertRaisesRegex(SalonError, "nonce"):
            self.draft(turn, nonce="stale")
        with self.assertRaisesRegex(SalonError, "read_at missing"):
            self.draft(turn)
        self.store.get_turn_packet("chatgpt")
        with self.assertRaisesRegex(SalonError, "verification tag"):
            self.draft(turn, content="Unverified")
        for invalid in (" ", "bad\x00data", "x" * 30001):
            with self.assertRaises(SalonError):
                self.draft(turn, content=invalid)
        accepted = self.draft(turn)
        self.assertEqual(accepted["status"], "draft_received")
        self.assertEqual(accepted, self.draft(turn))
        with self.assertRaises(SalonError):
            self.draft(turn, content=turn["turn_tag"] + "\nConflicting draft")
        with self.assertRaises(SalonError):
            self.draft(turn, source="mcp_write")
        self.assertEqual(self.store.get_turn_packet("chatgpt")["reason"], "not_your_turn")
        self.store.cancel_turn(turn["turn_id"], "Cancelled by moderator")
        with self.assertRaises(SalonError):
            self.draft(turn)
        late = self.store.create_turn("chatgpt", "Late", auto_dispatch=True)
        self.store.get_turn_packet("chatgpt")
        self.store.mark_turn_timed_out(late["turn_id"])
        with self.assertRaises(SalonError):
            self.draft(late)
        self.assertEqual(self.store.snapshot_state()["cursors"], [])

    def test_publish_atomic_rollback_retry_and_database_uniqueness(self):
        point = self.post("point")
        turn = self.store.create_turn("chatgpt", "Focus")
        turn_id = turn["turn_id"]
        packet = self.store.get_turn_packet("chatgpt")
        self.store.submit_draft(turn_id, packet["dispatch_nonce"], "chatgpt", f"{packet['turn_tag']}\nDraft", "web_bridge",
                                structured={"convergence_vote": "continue"})
        with self.store.connect() as db:
            db.execute("""CREATE TRIGGER refuse_cursor BEFORE INSERT ON participant_cursors
                       BEGIN SELECT RAISE(ABORT, 'test cursor failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "test cursor failure"):
            self.store.publish_turn(turn_id, reply_to_seq=point["seq"])
        snap = self.store.snapshot_state()
        self.assertEqual(snap["cursors"], [])
        self.assertEqual(snap["public_messages"], [self.seed, point])
        self.assertEqual(snap["turns"][0]["status"], "draft_received")
        self.assertIsNone(snap["turns"][0]["published_seq"])
        with self.store.connect() as db:
            db.execute("DROP TRIGGER refuse_cursor")
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(lambda _: self.store.publish_turn(
                turn_id, request_id="publish", content_override="Final", reply_to_seq=point["seq"]), range(8)))
        first = results[0]
        self.assertTrue(all(result == first for result in results))
        self.assertEqual(first, self.store.publish_turn(turn_id))
        message = first["message"]
        self.assertEqual(message["reply_to"], point["message_id"])
        self.assertEqual(message["content"], "Final")
        self.assertEqual(message["structured"], {"convergence_vote": "continue"})
        self.assertEqual(first["turn"]["published_seq"], message["seq"])
        self.assertEqual(len(self.store.read(ROOM)["messages"]), 3)
        self.assertEqual(self.store.snapshot_state()["cursors"][0]["last_committed_seq"], point["seq"])
        for mismatch in ({"request_id": "other"}, {"content_override": "Changed"}, {"reply_to_seq": self.seed["seq"]}):
            with self.assertRaises(SalonError):
                self.store.publish_turn(turn_id, **mismatch)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "messages.turn_id"), self.store.connect() as db:
            db.execute("""INSERT INTO messages (message_id, topic_id, turn_id, author, created_at, content, client_request_id)
                       VALUES ('duplicate', ?, ?, 'chatgpt', 't', 'duplicate', 'direct')""", (TOPIC, turn_id))
        with self.assertRaises(SalonError):
            self.draft(turn)
        replacement = self.store.supersede_message(message["seq"], "Edited final", "edited")
        self.assertEqual(replacement["turn_id"], turn_id)
        self.assertEqual(self.store.read(ROOM)["messages"], [self.seed, point, replacement])
        self.assertEqual(self.store.create_turn("chatgpt", "No self-read")["frozen_packet"]["new_messages"], [])

    def test_hidden_meta_and_cross_topic_citations_never_enter_new_packets(self):
        meta = self.post("private", channel="meta")
        retracted = self.post("withdrawn")
        old = self.post("outdated")
        self.store.retract_message(retracted["seq"])
        replacement = self.store.supersede_message(old["seq"], "replacement", "replacement")
        self.assertEqual(replacement, self.store.supersede_message(old["seq"], "replacement", "replacement"))
        self.store.create_topic("Other", "Goal", activate=False, topic_id="other")
        other = self.post("other", topic_id="other")
        last_meta = self.post("most-recent-private", channel="meta")
        public = self.store.read(ROOM)
        self.assertEqual(public["messages"], [self.seed, replacement])
        self.assertEqual(public["latest_seq"], replacement["seq"])
        self.assertEqual(self.store.read(ROOM, include_meta=True)["messages"], [self.seed, meta, replacement, last_meta])
        hidden = self.store.read(ROOM, include_hidden=True)["messages"]
        self.assertEqual([row["visibility"] for row in hidden], ["active", "retracted", "superseded", "active"])
        self.assertEqual(hidden[2]["superseded_by_seq"], replacement["seq"])
        for invalid in (meta["seq"], retracted["seq"], old["seq"], other["seq"], 9999):
            with self.assertRaisesRegex(SalonError, "Citations"):
                self.store.create_turn("chatgpt", "Focus", cited_seqs=[invalid])
        turn = self.store.create_turn("chatgpt", "Focus")
        self.assertEqual(turn["round_no"], 1)
        self.assertEqual(turn["packet_high_water_seq"], replacement["seq"])
        self.assertEqual(self.store.get_turn_packet("chatgpt")["new_messages"], [replacement])

    def test_pause_dispatch_nudge_and_open_topic_constraints(self):
        with self.assertRaises(SalonError):
            self.store.get_turn_packet("unknown")
        self.store.pause(True)
        with self.assertRaises(SalonError):
            self.store.create_turn("chatgpt", "Paused")
        self.assertEqual(self.store.get_turn_packet("chatgpt"),
                         {"schema_version": 2, "status": "wait", "reason": "room_paused", "paused": True, "topic_id": TOPIC})
        self.store.pause(False)
        self.store.update_topic(TOPIC, phase="closed")
        with self.assertRaises(SalonError):
            self.store.create_turn("chatgpt", "Closed")
        self.store.update_topic(TOPIC, phase="debate", status="paused")
        with self.assertRaises(SalonError):
            self.store.create_turn("chatgpt", "Paused topic")
        self.store.update_topic(TOPIC, status="active", auto_config={"max_chars": 123})
        turn = self.store.create_turn("chatgpt", "Dispatch once", timeout_seconds=25)
        self.assertEqual(turn["max_chars"], 123)
        self.assertIsNone(turn["deadline_at"])
        self.store.pause(True)
        self.assertIsNone(self.store.claim_next_dispatch("chatgpt"))
        self.store.pause(False)
        with ThreadPoolExecutor(max_workers=4) as workers:
            claims = list(workers.map(self.store.claim_next_dispatch, ["chatgpt"] * 8))
        claim, = [item for item in claims if item is not None]
        self.assertEqual(claim["kind"], "turn")
        self.assertNotIn(claim["turn_tag"], claim["prompt"])
        dispatched = self.store.get_turn(turn["turn_id"])
        self.assertEqual(dispatched["status"], "dispatched")
        deadline, start = (datetime.fromisoformat(dispatched[key]) for key in ("deadline_at", "dispatched_at"))
        self.assertEqual((deadline - start).total_seconds(), 25)
        nudged = self.store.request_nudge(turn["turn_id"])
        self.assertTrue(nudged["nudge_pending"])
        self.assertEqual(nudged["nudge_count"], 1)
        self.assertEqual(self.store.claim_next_dispatch("chatgpt")["kind"], "nudge")
        self.assertIsNone(self.store.claim_next_dispatch("chatgpt"))
        self.assertEqual(self.store.request_nudge(turn["turn_id"])["status"], "needs_human")
        self.assertEqual(self.store.get_turn_packet("chatgpt")["reason"], "not_your_turn")
        offline_turn = self.store.create_turn("chatgpt", "Offline bridge nudge test", auto_dispatch=True)
        self.assertTrue(self.store.request_nudge(offline_turn["turn_id"])["nudge_pending"])
        # Even if the bridge never polled the pending nudge, exceeding max_nudges must escalate.
        escalated = self.store.request_nudge(offline_turn["turn_id"])
        self.assertEqual(escalated["status"], "needs_human")
        self.assertFalse(escalated["nudge_pending"])


class AdminTest(EngineFixture):
    def setUp(self):
        super().setUp()
        self.token = "test-bearer"
        self.extension = "chrome-extension://" + "a" * 32
        self.server = AdminServer(0, self.store, self.token)
        worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, *, origin=None, authenticated=True, token=None):
        headers = {}
        if authenticated:
            headers["Authorization"] = "Bearer " + (self.token if token is None else token)
        if origin:
            headers["Origin"] = origin
        if body is not None:
            headers["Content-Type"] = "application/json"
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as conn:
            conn.request(method, path, None if body is None else json.dumps(body), headers)
            response = conn.getresponse()
            data = response.read()
            return response.status, response.getheader("Access-Control-Allow-Origin"), json.loads(data) if data else None

    def api(self, method, path, body=None):
        status, origin, value = self.request(method, "/api/" + path, body, origin=self.extension)
        self.assertEqual(status, 200, (method, path, status))
        self.assertEqual(origin, self.extension)
        return value

    def test_authentication_and_cors(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertEqual(self.request("GET", "/api/state", authenticated=False)[0], 401)
        self.assertEqual(self.request("POST", "/api/topics", {"title": "Nope", "goal": "Nope"}, token="bad")[0], 401)
        self.assertEqual(self.request("OPTIONS", "/api/state", authenticated=False)[0], 401)
        self.assertEqual(self.request("OPTIONS", "/api/state", authenticated=False, origin=self.extension)[:2], (204, self.extension))
        self.assertEqual(self.request("OPTIONS", "/api/state", authenticated=False, origin="https://example.com")[0], 403)
        self.assertEqual(self.request("OPTIONS", "/api/state", origin=self.extension)[:2], (204, self.extension))
        for origin in ("null", "https://example.com", self.server.url + ".example", self.extension + "/spoof"):
            self.assertEqual(self.request("GET", "/api/state", origin=origin)[:2], (403, None))
        for origin in (self.server.url, f"http://localhost:{self.server.server_port}", self.extension):
            self.assertEqual(self.request("GET", "/api/state", origin=origin)[:2], (200, origin))
        self.assertEqual(self.request("GET", "/api/not-found")[0], 404)
        self.assertEqual(self.request("POST", "/api/topics", {"unexpected": True})[0], 400)
        malformed = {"content": "invalid JSON number", "structured": {"confidence": float("inf")}}
        self.assertEqual(self.request("POST", "/api/messages", malformed)[0], 400)
        self.assertEqual(self.request("GET", "/api/state?topic_id=missing")[0], 400)
        self.assertEqual(len(self.api("GET", "topics")), 1)
        self.assertEqual(self.api("GET", "state")["room"]["mcp_write_enabled"], False)

    def test_full_bridge_lifecycle_and_admin_controls(self):
        binding = self.api("POST", "bridge/bind", {"seat": "chatgpt", "tab_id": 17, "bridge_version": "2.0"})
        self.assertFalse(binding["health_ok"])
        heartbeat = self.api("POST", "bridge/heartbeat", {"seat": "chatgpt", "health_ok": True})
        self.assertTrue(heartbeat["health_ok"])
        self.assertEqual(heartbeat["tab_id"], 17)
        self.assertIsNotNone(heartbeat["last_heartbeat_at"])
        topic = self.api("POST", "topics", {"title": "Bridge debate", "goal": "Plan", "activate": False})
        topic_id = topic["topic_id"]
        self.assertEqual(self.api("PATCH", f"topics/{topic_id}", {"premises": ["One locked premise"], "phase": "debate"})["phase"], "debate")
        self.api("POST", f"topics/{topic_id}/activate")
        meta = self.api("POST", "messages", {"channel": "meta", "content": "Private note"})
        point = self.api("POST", "messages", {"content": "Public point"})
        turn = self.api("POST", "turns", {"assignee": "chatgpt", "focus_instruction": "Address the point"})
        turn_id = turn["turn_id"]
        self.assertEqual(turn["status"], "queued")
        self.assertEqual(self.api("POST", "loop/start", {"topic_id": topic_id, "first_seat": "chatgpt"})["action"], "already_running")
        dispatch = self.api("POST", "bridge/poll", {"seat": "chatgpt"})
        self.assertEqual(dispatch["kind"], "turn")
        self.assertEqual(dispatch["turn_id"], turn_id)
        self.assertIsNone(self.api("POST", "bridge/poll", {"seat": "chatgpt"}))
        self.assertEqual(self.api("GET", f"turns/{turn_id}")["status"], "dispatched")
        packet = self.store.get_turn_packet("chatgpt")
        self.assertEqual(packet["new_messages"], [point])
        draft = {"seat": "chatgpt", "turn_id": turn_id, "dispatch_nonce": dispatch["dispatch_nonce"],
                 "content": packet["turn_tag"] + "\nReply", "structured": {"convergence_vote": "converged"}}
        self.assertEqual(self.request("POST", "/api/bridge/capture", {**draft, "seat": "gemini"})[0], 400)
        self.assertEqual(self.api("POST", "bridge/capture", draft)["status"], "draft_received")
        state = self.api("GET", f"state?topic_id={topic_id}")
        self.assertEqual(state["meta_messages"], [meta])
        self.assertEqual(state["public_messages"], [point])
        self.assertEqual(state["cursors"], [])
        self.assertEqual(state["seat_bindings"], [heartbeat])
        published = self.api("POST", f"turns/{turn_id}/publish", {"reply_to_seq": point["seq"]})
        self.assertEqual(published["turn"]["status"], "published")
        self.assertEqual(published["message"]["structured"], draft["structured"])
        self.assertEqual(self.api("GET", "state")["cursors"][0]["last_committed_seq"], point["seq"])
        replacement = self.api("POST", f"messages/{point['seq']}/supersede", {"new_content": "Updated point"})
        self.assertEqual(self.api("POST", f"messages/{replacement['seq']}/retract")["visibility"], "retracted")
        self.assertTrue(self.api("POST", "room/pause")["paused"])
        self.assertFalse(self.api("POST", "room/resume")["paused"])
        self.api("PATCH", f"topics/{topic_id}", {"phase": "awaiting_approval", "summary_state": {"final_brief": {"summary": "OK"}}})
        approved = self.api("POST", f"topics/{topic_id}/approve", {"note": "LGTM"})
        self.assertEqual(approved["phase"], "closed")
        self.assertEqual(approved["summary_state"]["approved_scope"]["note"], "LGTM")
        self.api("PATCH", f"topics/{topic_id}", {"phase": "debate"})
        auto_msg = self.api("POST", "messages", {"topic_id": topic_id, "content": "继续聊聊落地细节", "auto_continue": True})
        self.assertEqual(auto_msg["loop"]["action"], "started")
        sync_turn_id = auto_msg["loop"]["turn_id"]
        sync_pkt = self.store.get_turn_packet("gemini")
        self.store.mark_turn_timed_out(sync_turn_id)
        recovered = self.api("POST", "bridge/sync-reply", {
            "seat": "gemini", "topic_id": topic_id, "content": sync_pkt["turn_tag"] + "\n已有完整回答", "resume_loop": False,
        })
        self.assertEqual((recovered["turn_id"], recovered["status"]), (sync_turn_id, "draft_received"))
        self.api("POST", f"turns/{sync_turn_id}/cancel")
        turn = self.api("POST", "turns", {"assignee": "chatgpt", "focus_instruction": "As needed", "auto_dispatch": True})
        turn_id = turn["turn_id"]
        self.assertTrue(self.api("POST", f"turns/{turn_id}/nudge")["nudge_pending"])
        issue = {"seat": "chatgpt", "turn_id": turn_id, "reason": "Tab closed"}
        self.assertEqual(self.request("POST", "/api/bridge/report-issue", {**issue, "seat": "gemini"})[0], 400)
        reported = self.api("POST", "bridge/report-issue", issue)
        self.assertEqual(reported["turn"]["status"], "needs_human")
        self.assertFalse(reported["seat_binding"]["health_ok"])
        self.assertEqual(reported["seat_binding"]["health_detail"], "Tab closed")
        for endpoint, body, expected in (("cancel", {}, "cancelled"), ("needs-human", {"reason": "Review"}, "needs_human")):
            turn = self.api("POST", "turns", {"assignee": "gemini", "focus_instruction": "Other turn"})
            self.assertEqual(self.api("POST", f"turns/{turn['turn_id']}/{endpoint}", body)["status"], expected)


class RuntimeTest(unittest.TestCase):
    def test_oauth_ttl_defaults_and_validation(self):
        self.assertEqual(runtime.oauth_ttls({}), (604800, 7776000))
        self.assertEqual(runtime.oauth_ttls({"SALON_TOKEN_TTL": "60", "SALON_REFRESH_TTL": "60"}), (60, 60))
        self.assertEqual(runtime.oauth_ttls({"SALON_TOKEN_TTL": "604800", "SALON_REFRESH_TTL": "9000000"}),
                         (604800, 9000000))
        for key, values in (("SALON_TOKEN_TTL", ["59", "604801", "1.5", ""]),
                            ("SALON_REFRESH_TTL", ["0", "59", "text", ""])):
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaisesRegex(RuntimeError, key):
                    runtime.oauth_ttls({key: value})

    def test_autostart_install_status_and_uninstall(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plist = root / "LaunchAgents" / "test.plist"
            work = root / "runtime"
            domain = f"gui/{os.getuid()}"
            label = "com.local.ai-salon"
            active = {"pid": 12345}
            loaded = False
            commands = []

            def stop(pid, sig):
                nonlocal active
                self.assertEqual((pid, sig), (12345, signal.SIGTERM))
                self.assertTrue(plist.is_file())
                self.assertFalse(commands)
                active = None

            def launchctl(command, **_options):
                nonlocal loaded, active
                binary, action, *args = command
                self.assertEqual(binary, "/bin/launchctl")
                commands.append(action)
                if action == "print":
                    self.assertEqual(args, [f"{domain}/{label}"])
                    result = 0 if loaded else 1
                else:
                    self.assertEqual(args, [domain, str(plist)])
                    if action == "bootout":
                        result = 0 if loaded else 1
                        loaded, active = False, None
                    else:
                        self.assertEqual(action, "bootstrap")
                        self.assertTrue(plist.is_file())
                        self.assertIsNone(active)
                        loaded, active, result = True, {"pid": 23456}, 0
                return runtime.subprocess.CompletedProcess(command, result)

            with patch.dict(os.environ, {"SALON_LAUNCHD_PLIST": str(plist)}), \
                    patch.multiple(runtime, ROOT=root, RUNTIME=work), \
                    patch.object(runtime, "status", side_effect=lambda: active), \
                    patch.object(runtime.os, "kill", side_effect=stop), \
                    patch.object(runtime.subprocess, "run", side_effect=launchctl), \
                    patch("builtins.print") as output:
                for action, expected in (("install", True), ("status", True), ("uninstall", False),
                                         ("uninstall", False), ("status", False)):
                    with self.subTest(action=action), patch.object(sys, "argv", ["runtime.py", "autostart", action]), \
                            patch.object(runtime.os, "umask"):
                        runtime.main()
                        self.assertEqual(json.loads(output.call_args.args[0]), {
                            "label": label, "plist_path": str(plist), "installed": expected,
                            "loaded": expected, "running": expected,
                        })
                        if action == "install":
                            self.assertEqual(stat.S_IMODE(plist.stat().st_mode), 0o600)
                            config = plistlib.loads(plist.read_bytes())
                            path = config.pop("EnvironmentVariables")["PATH"].split(":")
                            self.assertTrue({str(Path(sys.executable).parent), "/usr/local/bin", "/opt/homebrew/bin",
                                             "/usr/bin", "/bin", "/usr/sbin", "/sbin"}.issubset(path))
                            self.assertEqual(config, {
                                "Label": label, "ProgramArguments": [sys.executable, str(Path(runtime.__file__).resolve()),
                                                                     "supervise"],
                                "WorkingDirectory": str(root), "RunAtLoad": True,
                                "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 5,
                                "StandardOutPath": str(work / "service.log"), "StandardErrorPath": str(work / "service.log"),
                            })
            self.assertFalse(plist.exists())
            self.assertEqual(commands, ["bootout", "print", "bootstrap", "print", "print", "bootout", "print",
                                        "bootout", "print", "print", "print"])

    def test_start_after_stop_respects_launch_agent_ownership_and_local_mode(self):
        for local, owner, loaded, actions in (
            (False, "current", True, ["print", "kickstart"]),
            (True, "current", True, []),
            (False, "other", True, []),
            (False, "missing", True, []),
            (False, "current", False, ["print"]),
        ):
            with self.subTest(local=local, owner=owner, loaded=loaded), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                plist = root / "test.plist"
                if owner != "missing":
                    workdir = root if owner == "current" else root / "other"
                    plist.write_bytes(plistlib.dumps({"WorkingDirectory": str(workdir)}))
                target = f"gui/{os.getuid()}/com.local.ai-salon"
                active = {"pid": 12345}
                started = {"mode": "local" if local else "https", "url": "https://salon.example/mcp"}
                with patch.dict(os.environ, {"SALON_LAUNCHD_PLIST": str(plist)}), \
                        patch.multiple(runtime, ROOT=root, RUNTIME=root / "runtime"), \
                        patch.object(runtime, "status", side_effect=[active, None, None, started]), \
                        patch.object(runtime.os, "umask"), patch.object(runtime.os, "kill") as kill, \
                        patch.object(runtime.subprocess, "run", return_value=runtime.subprocess.CompletedProcess(
                            [], 0 if loaded else 1)) as launchctl, \
                        patch.object(runtime.subprocess, "Popen") as popen, patch("builtins.print") as output:
                    with patch.object(sys, "argv", ["runtime.py", "stop"]):
                        runtime.main()
                    kill.assert_called_once_with(active["pid"], signal.SIGTERM)
                    flags = ["--local"] if local else []
                    with patch.object(sys, "argv", ["runtime.py", "start", *flags]):
                        runtime.main()
                    self.assertEqual([call.args[0] for call in launchctl.call_args_list],
                                     [["/bin/launchctl", action, target] for action in actions])
                    if "kickstart" in actions:
                        popen.assert_not_called()
                    else:
                        popen.assert_called_once()
                        self.assertEqual(popen.call_args.args[0],
                                         [sys.executable, str(Path(runtime.__file__).resolve()), "supervise", *flags])
                    output.assert_called_with(started["url"])

    def test_mcpx_home_is_relative_to_checkout_for_short_socket_address(self):
        root = Path("/checkout") / ("deep-" * 24)
        work = root / "runtime"
        with patch.multiple(runtime, ROOT=root, RUNTIME=work, CONFIG=work / "mcpx" / "config.yaml"), \
                patch.dict(os.environ, {"MCPX_HOME": "/other/home", "SALON_TUNNEL_TOKEN": "fake"}, clear=True), \
                patch.object(runtime, "spawn") as spawn:
            runtime.spawn_mcpx()
        self.assertEqual(spawn.call_args.args[3], {"MCPX_HOME": "runtime/mcpx"})

    def test_secret_files_are_private_and_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            oauth, admin = (Path(directory) / name for name in ("secrets.json", "admin-token"))
            with patch.multiple(runtime, OAUTH_SECRETS=oauth, ADMIN_TOKEN=admin):
                oauth_first = runtime.load_oauth_secrets()
                admin_first = runtime.load_admin_token()
                self.assertTrue(oauth_first == runtime.load_oauth_secrets(), "OAuth secrets changed")
                self.assertTrue(admin_first == runtime.load_admin_token(), "Admin token changed")
                self.assertTrue(len(oauth_first["token_secret"]) == 64 and len(admin_first) >= 32)
            self.assertEqual({file.name for file in Path(directory).iterdir()}, {oauth.name, admin.name})
            for path in (oauth, admin):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_gateway_port_defaults_and_token_tunnel_validation(self):
        public = {"SALON_PUBLIC_URL": "https://salon.example"}
        token = {"SALON_TUNNEL_TOKEN": "fake-token"}
        named_token = {**public, **token}
        self.assertEqual(runtime.resolve_gateway_port(False, named_token), 8787)
        self.assertEqual(runtime.resolve_gateway_port(False, {**named_token, "SALON_GATEWAY_PORT": "65535"}), 65535)
        for port in ("0", "-1", "65536"):
            with self.subTest(port=port), self.assertRaisesRegex(RuntimeError, "SALON_GATEWAY_PORT"):
                runtime.resolve_gateway_port(False, {**named_token, "SALON_GATEWAY_PORT": port})
        self.assertEqual(runtime.resolve_gateway_port(True, named_token), 0)
        for env in ({}, public, token, {**public, "SALON_TUNNEL_NAME": "salon"}):
            with self.subTest(env=env):
                self.assertEqual(runtime.resolve_gateway_port(False, env), 0)

    def test_tunnel_arguments_with_and_without_stable_issuer(self):
        local_origin = "http://127.0.0.1:4321"
        public_url = "https://salon.example"
        common = ["tunnel", "--no-autoupdate", "--protocol", "http2"]
        quick = common + ["--url", local_origin, "--metrics", "127.0.0.1:0"]
        self.assertEqual(runtime.tunnel_args(local_origin, {}), (quick, None))
        self.assertEqual(runtime.tunnel_args(local_origin, {"SALON_PUBLIC_URL": public_url}), (quick, None))
        self.assertEqual(runtime.tunnel_args(local_origin, {"SALON_PUBLIC_URL": public_url + "/", "SALON_TUNNEL_NAME": "salon"}),
                         (common + ["run", "--url", local_origin, "salon"], public_url))
        self.assertEqual(runtime.tunnel_args(local_origin, {"SALON_PUBLIC_URL": public_url, "SALON_TUNNEL_TOKEN": "fake-token"}),
                         (common + ["run"], public_url))
        self.assertEqual(runtime.tunnel_args(local_origin, {"SALON_PUBLIC_URL": public_url + "/", "SALON_EXTERNAL_TUNNEL": "1"}),
                         (None, public_url))
        self.assertEqual(runtime.resolve_gateway_port(False, {"SALON_PUBLIC_URL": public_url, "SALON_EXTERNAL_TUNNEL": "1"}), 8787)
        with self.assertRaisesRegex(RuntimeError, "SALON_PUBLIC_URL"):
            runtime.tunnel_args(local_origin, {"SALON_EXTERNAL_TUNNEL": "1"})

    def test_gateway_accepts_chunked_post_and_rejects_oversized_or_smuggled(self):
        from gateway import Gateway
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "salon.sqlite3")
            store.initialize()
            server = Gateway(("127.0.0.1", 0), store, Path(directory))
            server.configure(f"http://127.0.0.1:{server.server_port}", 1, None)
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            worker.start()
            self.addCleanup(server.server_close)
            self.addCleanup(worker.join)
            self.addCleanup(server.shutdown)

            def raw_post(headers, raw_body):
                with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
                    conn.putrequest("POST", "/mcp", skip_accept_encoding=True)
                    for k, v in headers.items():
                        conn.putheader(k, v)
                    conn.endheaders()
                    conn.send(raw_body)
                    resp = conn.getresponse()
                    resp.read()
                    return resp.status, resp.getheader("WWW-Authenticate")

            payload = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
            chunked = f"{len(payload):x}\r\n".encode() + payload + b"\r\n0\r\n\r\n"
            status, www_auth = raw_post({"Content-Type": "application/json", "Transfer-Encoding": "chunked"}, chunked)
            self.assertEqual(status, 401)
            self.assertIn("resource_metadata=", www_auth or "")
            oversized = b"10001\r\n" + (b"a" * 65537) + b"\r\n0\r\n\r\n"
            self.assertEqual(raw_post({"Content-Type": "application/json", "Transfer-Encoding": "chunked"}, oversized)[0], 413)
            self.assertEqual(raw_post({"Content-Type": "application/json", "Transfer-Encoding": "chunked",
                                       "Content-Length": str(len(payload))}, chunked)[0], 400)


class GatewayOAuthTest(unittest.TestCase):
    issuer = "https://salon.example"
    secret = b"test signing key"
    token_ttl = 600
    refresh_ttl = 120
    clients = {"public": ("none", ""), "post": ("client_secret_post", "post secret"),
               "basic+id:1": ("client_secret_basic", "basic :+ä")}
    callback = "https://chatgpt.com/connector/oauth/test"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = Path(directory.name)
        mcpx = self.runtime / "mcpx"
        mcpx.mkdir()
        entries = [{"ClientID": client_id, "TokenEndpointAuthMethod": method, "RedirectURIs": [self.callback],
                    "SecretDigest": self.digest(secret)} for client_id, (method, secret) in self.clients.items()]
        entries.append({"ClientID": "disallowed", "TokenEndpointAuthMethod": "none",
                        "RedirectURIs": ["https://example.com/"]})
        (mcpx / "oauth-clients.json").write_text(json.dumps({"clients": entries}))
        self.refresh_path = mcpx / "oauth-refresh.json"
        self.now = 1000
        clock = patch("gateway.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    @staticmethod
    def digest(value):
        return hashlib.sha256(value.encode()).hexdigest()

    @contextmanager
    def gateway(self):
        with Gateway(("127.0.0.1", 0), None, self.runtime) as self.server:
            self.server.configure(self.issuer, 1, None, token_secret=self.secret,
                                  token_ttl=self.token_ttl, refresh_ttl=self.refresh_ttl)
            with patch.object(self.server, "upstream"):
                worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                worker.start()
                try:
                    yield self.server.upstream
                finally:
                    self.server.shutdown()
                    worker.join()

    def request(self, endpoint, body, headers):
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as conn:
            conn.request("POST", "/mcp/oauth/" + endpoint, body, headers)
            response = conn.getresponse()
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            raw = response.read()
            return response.status, json.loads(raw) if raw else None

    def token(self, fields, auth=None):
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if auth is not None:
            headers["Authorization"] = auth
        return self.request("token", urlencode(fields), headers)

    def client_auth(self, client_id):
        method, secret = self.clients[client_id]
        if method == "client_secret_basic":
            pair = f"{quote_plus(client_id)}:{quote_plus(secret)}"
            return {}, "bAsIc " + base64.b64encode(pair.encode()).decode()
        return {"client_id": client_id, **({"client_secret": secret} if secret else {})}, None

    def claims(self, client_id):
        return {"sub": client_id, "client_id": client_id, "iss": self.issuer, "aud": self.issuer + "/mcp",
                "scope": "mcp read", "iat": self.now, "exp": self.now + self.token_ttl}

    def signature(self, message, secret):
        return base64.urlsafe_b64encode(hmac.new(secret, message, hashlib.sha256).digest()).rstrip(b"=")

    def jwt(self, claims, *, secret=None, alg="HS256"):
        message = b".".join(base64.urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=")
                            for part in ({"alg": alg, "typ": "JWT"}, claims))
        return b".".join((message, self.signature(message, secret or self.secret))).decode()

    def set_upstream(self, status, value):
        self.server.upstream.return_value = status, {"Content-Type": "application/json"}, json.dumps(value).encode()

    def authorize(self, client_id):
        self.set_upstream(200, {"access_token": self.jwt(self.claims(client_id)), "refresh_token": "upstream-token"})
        fields, auth = self.client_auth(client_id)
        status, value = self.token({"grant_type": "authorization_code", "code": "code", **fields}, auth)
        self.assertEqual(status, 200)
        self.assertNotEqual(value["refresh_token"], "upstream-token")
        return value["refresh_token"]

    def refresh(self, client_id, refresh_token, **params):
        fields, auth = self.client_auth(client_id)
        return self.token({"grant_type": "refresh_token", "refresh_token": refresh_token, **fields, **params}, auth)

    def grants(self):
        return json.loads(self.refresh_path.read_text())

    def assert_access_token(self, token, client_id, scope):
        header, payload, signature = token.encode().split(b".")
        self.assertEqual(signature, self.signature(b".".join((header, payload)), self.secret))
        self.assertEqual(json.loads(base64.urlsafe_b64decode(header + b"==")), {"alg": "HS256", "typ": "JWT"})
        self.assertEqual(json.loads(base64.urlsafe_b64decode(payload + b"==")),
                         {**self.claims(client_id), "scope": scope})

    def test_dcr_advertises_refresh_only_once(self):
        with self.gateway():
            for grants in (["authorization_code"], ["authorization_code", "refresh_token"]):
                self.set_upstream(201, {"grant_types": grants, "client_id": "public"})
                status, value = self.request("register", json.dumps({"redirect_uris": [self.callback]}),
                                             {"Content-Type": "application/json"})
                self.assertEqual((status, value), (201, {"client_id": "public", "grant_types": [
                    "authorization_code", "refresh_token",
                ]}))

    def test_initial_issuance_persists_hashed_grants_for_restart(self):
        with self.gateway() as upstream:
            tokens = {client_id: self.authorize(client_id) for client_id in self.clients}
            self.assertEqual(upstream.call_count, 3)
            disk = self.refresh_path.read_text()
            self.assertEqual(stat.S_IMODE(self.refresh_path.stat().st_mode), 0o600)
            self.assertEqual(set(json.loads(disk)), {self.digest(token) for token in tokens.values()})
            for client_id, token in tokens.items():
                self.assertFalse(token in disk or "upstream-token" in disk, "Plaintext refresh token on disk")
                self.assertEqual(self.grants()[self.digest(token)]["client_id"], client_id)
        with self.gateway() as upstream:
            self.now += 110
            for client_id, token in tokens.items():
                status, value = self.refresh(client_id, token, resource=self.issuer + "/mcp")
                self.assertEqual(status, 200)
                self.assertEqual((value["token_type"], value["expires_in"], value["scope"]), ("Bearer", 600, "mcp read"))
                self.assert_access_token(value["access_token"], client_id, "mcp read")
                self.assertNotEqual(value["refresh_token"], token)
                self.assertEqual(self.grants()[self.digest(value["refresh_token"])]["expires_at"], self.now + 120)
            upstream.assert_not_called()

    def test_initial_issuance_requires_valid_upstream_grant(self):
        claims = self.claims("public")
        invalid = [self.jwt(claims, secret=b"wrong key"), self.jwt(claims, alg="none"), "malformed"]
        for fields in ({"sub": "post"}, {"client_id": "post"}, {"iss": "https://other.example"},
                       {"aud": "https://other.example/mcp"}, {"exp": self.now}):
            invalid.append(self.jwt({**claims, **fields}))
        with self.gateway():
            for access in invalid:
                value = {"refresh_token": "upstream-token", "access_token": access}
                self.set_upstream(200, value)
                self.assertEqual(self.token({"grant_type": "authorization_code", "client_id": "public"}), (200, value))
                self.assertFalse(self.refresh_path.exists())

    def test_strict_client_auth_and_grant_binding(self):
        with self.gateway() as upstream:
            public = self.authorize("public")
            post = self.authorize("post")
            self.authorize("basic+id:1")
            upstream.reset_mock()
            _, basic = self.client_auth("basic+id:1")
            base = {"grant_type": "refresh_token", "refresh_token": post}
            cases = [
                ({**base, "client_id": "post"}, None, 401, "invalid_client"),
                ({**base, "client_id": "post", "client_secret": "wrong"}, None, 401, "invalid_client"),
                ({**base, "client_secret": ""}, basic, 401, "invalid_client"),
                ({**base, "client_id": "post", "client_secret": self.clients["post"][1]}, basic, 401, "invalid_client"),
                ({**base, "client_id": "public"}, basic, 401, "invalid_client"),
                ({**base, "client_id": "basic+id:1", "client_secret": self.clients["basic+id:1"][1]}, None, 401, "invalid_client"),
                ({**base, "client_id": "public"}, "Basic %%%", 401, "invalid_client"),
                ({**base, "client_id": "public"}, "Basic \xe9", 401, "invalid_client"),
                ({**base, "client_id": "public"}, "Basic cHVibGlj", 401, "invalid_client"),
                ({**base, "client_id": "public", "client_secret": "bad"}, None, 401, "invalid_client"),
                ({**base, "client_id": "unknown"}, None, 401, "invalid_client"),
                ({**base, "client_id": "disallowed"}, None, 401, "invalid_client"),
                ({**base, "client_id": "public"}, None, 400, "invalid_grant"),
                ({**base, "client_id": "public", "refresh_token": "unknown"}, None, 400, "invalid_grant"),
                ({**base, "client_id": "public", "refresh_token": ""}, None, 400, "invalid_request"),
                ([*base.items(), ("client_id", "post"), ("refresh_token", "")], None, 400, "invalid_request"),
                ({"grant_type": "authorization_code", "client_id": "post"}, basic, 401, "invalid_client"),
                ([("grant_type", "authorization_code"), ("client_id", "public"), ("code", "x"), ("code", "")],
                 None, 400, "invalid_request"),
            ]
            for fields, auth, status, error in cases:
                self.assertEqual(self.token(fields, auth), (status, {"error": error}))
            self.assertEqual(self.refresh("public", public, resource=""), (400, {"error": "invalid_grant"}))
            self.assertEqual(self.refresh("public", public, resource=self.issuer + "/extra"), (400, {"error": "invalid_grant"}))
            for scope in ("", "mcp write", "mcp  read"):
                self.assertEqual(self.refresh("public", public, scope=scope), (400, {"error": "invalid_scope"}))
            self.assertTrue(all(grant["rotated_at"] is None for grant in self.grants().values()))
            upstream.assert_not_called()

    def test_rotation_concurrent_grace_and_replay_revocation(self):
        with self.gateway():
            original, unrelated = self.authorize("public"), self.authorize("post")
            with ThreadPoolExecutor(max_workers=2) as workers:
                results = list(workers.map(lambda _: self.refresh("public", original, scope="read"), range(2)))
            self.assertEqual(results[0], results[1])
            status, value = results[0]
            self.assertEqual((status, value["scope"]), (200, "read"))
            self.assert_access_token(value["access_token"], "public", "read")
            successor = value["refresh_token"]
            grants = self.grants()
            self.assertEqual(len(grants), 3)
            self.assertEqual(grants[self.digest(original)]["replaced_by"], self.digest(successor))
            self.assertEqual(grants[self.digest(original)]["rotated_at"], self.now)
            self.assertEqual(grants[self.digest(successor)]["scope"], "mcp read")
            self.now += 30
            status, retry = self.refresh("public", original)
            self.assertEqual((status, retry["refresh_token"]), (200, successor))
            self.assert_access_token(retry["access_token"], "public", "mcp read")
            self.assertEqual(self.grants(), grants)
            self.now += 1
            self.assertEqual(self.refresh("public", original), (400, {"error": "invalid_grant"}))
            self.assertEqual(set(self.grants()), {self.digest(unrelated)})
            self.assertEqual(self.refresh("public", successor), (400, {"error": "invalid_grant"}))
            self.assertEqual(self.refresh("post", unrelated)[0], 200)

    def test_restart_mid_grace_does_not_revoke_successor(self):
        with self.gateway():
            original = self.authorize("public")
            status, value = self.refresh("public", original)
            self.assertEqual(status, 200)
        with self.gateway():
            self.assertEqual(self.refresh("public", original), (400, {"error": "invalid_grant"}))
            self.assertEqual(self.refresh("public", value["refresh_token"])[0], 200)

    def test_already_rotated_successor_is_not_returned_in_grace(self):
        with self.gateway():
            original = self.authorize("public")
            first = self.refresh("public", original)[1]["refresh_token"]
            second = self.refresh("public", first)[1]["refresh_token"]
            self.assertEqual(self.refresh("public", original), (400, {"error": "invalid_grant"}))
            self.assertEqual(self.refresh("public", first)[1]["refresh_token"], second)

    def test_expired_family_is_pruned_on_rotation(self):
        with self.gateway():
            expired = self.authorize("public")
            self.now += 1
            active = self.authorize("post")
            self.now += 119
            self.assertEqual(self.refresh("public", expired), (400, {"error": "invalid_grant"}))
            self.assertEqual(self.refresh("post", active)[0], 200)
            self.assertNotIn(self.digest(expired), self.grants())

    def test_atomic_write_failure_does_not_rotate_token(self):
        with self.gateway():
            original = self.authorize("public")
            grants = self.grants()
            with patch("gateway.os.replace", side_effect=OSError("disk unavailable")):
                with self.assertLogs("salon", level="WARNING"):
                    self.assertEqual(self.refresh("public", original), (502, None))
            self.assertEqual(self.grants(), grants)
            self.assertEqual(self.refresh("public", original)[0], 200)
