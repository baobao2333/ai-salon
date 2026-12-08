from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import http.client
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from admin_api import AdminServer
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
