"""Advance the active salon topic one step at a time; never execute its brief."""

import argparse
from datetime import datetime, timedelta, timezone
import fcntl
from math import isfinite
import os
import sqlite3
import subprocess
import time

from moderator import DirectModerator, Moderator, ModeratorError, synthesize_cap_brief
from salon_store import ROOT, SEATS, SalonError, Store, show

IN_FLIGHT = ("queued", "dispatched", "read_acked", "draft_received")
MULTIPLE_IN_FLIGHT = "当前话题有两个在途回合；请先手动处理，最多保留一个。"
SUMMARY_LABELS = (("consensus", "共识"), ("disagreements", "保留分歧"), ("open_questions", "待解问题"))
BRIEF_LABELS = (("consensus", "共识"), ("preserved_disagreements", "保留分歧"),
                ("recommended_scope", "建议范围"), ("acceptance_criteria", "验收标准"))


def _idle_reason(state):
    topic = state["topic"]
    if state["room"]["paused"]:
        return "room_paused"
    if topic["status"] != "active":
        return "topic_inactive"
    if not topic["auto_config"]["auto_loop"]:
        return "auto_loop_disabled"
    if topic["phase"] not in ("debate", "converge"):
        return "topic_phase"
    return None


def _active_public_messages(state):
    return [message for message in state["public_messages"] if message["visibility"] == "active"]


class Orchestrator:
    def __init__(self, store, moderator=None):
        self.store = store
        if moderator is not None:
            self.moderator = moderator
        elif os.environ.get("SALON_USE_EXTERNAL_MODERATOR") == "1" or os.environ.get("SALON_MODERATOR_CMD"):
            self.moderator = Moderator()
        else:
            self.moderator = DirectModerator()
        # The supervisor, foreground runner and manual tick share this lock. SQLite keeps its own locks.
        self._loop_lock = store.path.with_suffix(".loop.lock")

    def continue_after_human_message(self, topic_id=None):
        """Naturally resume multi-AI discussion when the user posts a public message."""
        with self._loop_lock.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self.store.snapshot_state(topic_id)
            topic = state["topic"]
            topic_id = topic["topic_id"]
            if state["room"]["paused"] or topic["status"] != "active" or topic["phase"] == "closed":
                return {"action": "idle", "reason": "room_or_topic_closed"}
            if state["room"]["current_topic"]["topic_id"] != topic_id:
                return {"action": "idle", "reason": "not_active_topic"}
            inflight = [turn for turn in state["turns"] if turn["status"] in IN_FLIGHT]
            if inflight:
                return {"action": "already_running", "topic_id": topic_id, "turn_id": inflight[0]["turn_id"]}
            turns = state["turns"]
            published = [t for t in turns if t["status"] == "published"]
            last_seat = published[-1]["assignee"] if published else None
            next_seat = "gemini" if last_seat == "chatgpt" else "chatgpt"
            auto_updates = {"auto_loop": True}
            max_rounds = topic["auto_config"]["max_rounds"]
            if max_rounds > 0 and len(published) >= max_rounds:
                auto_updates["max_rounds"] = len(published) + 6
            phase_update = "debate" if topic["phase"] in ("framing", "awaiting_approval") else None
            self.store.update_topic(topic_id, auto_config=auto_updates, phase=phase_update)
            focus = "结合讨论记录和用户刚发的最新消息，直接回应具体问题并推进讨论，避免泛泛而谈。"
            turn = self.store.create_turn(next_seat, focus, topic_id=topic_id)
            return {"action": "started", "topic_id": topic_id, "turn_id": turn["turn_id"], "assignee": next_seat}

    def start_loop(self, topic_id=None, *, first_seat="chatgpt", focus_instruction=None, cited_seqs=None):
        with self._loop_lock.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self.store.snapshot_state(topic_id)
            topic = state["topic"]
            topic_id = topic["topic_id"]
            if state["room"]["paused"] or topic["status"] != "active" or topic["phase"] == "closed":
                raise SalonError("自动流转要求房间未暂停，且话题处于启用、未关闭状态。")
            if state["room"]["current_topic"]["topic_id"] != topic_id:
                raise SalonError("请先将目标话题设为当前话题。")
            if topic["phase"] == "awaiting_approval":
                raise SalonError("话题正在等待范围审批，不能开启新一轮自动流转。")

            inflight = [turn for turn in state["turns"] if turn["status"] in IN_FLIGHT]
            if len(inflight) > 1:
                raise SalonError(MULTIPLE_IN_FLIGHT)
            if inflight:
                turn, action = inflight[0], "already_running"
            else:
                if result := self._converge_if_capped(state):
                    return result
                if focus_instruction is None:
                    premises = "；".join(topic["premises"]) or "无额外前提"
                    focus_instruction = (f"围绕目标「{topic['goal']}」，遵守锁定前提：{premises}。"
                                         "请给出具体论点、依据和待验证问题，避免泛泛而谈。")
                turn = self.store.create_turn(first_seat, focus_instruction, topic_id=topic_id, cited_seqs=cited_seqs)
                action = "started"
            self.store.update_topic(topic_id, auto_config={"auto_loop": True},
                                    phase="debate" if topic["phase"] == "framing" else None)
            return {"action": action, "topic_id": topic_id, "turn_id": turn["turn_id"]}

    def tick(self, now_dt=None):
        with self._loop_lock.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"action": "idle", "reason": "loop_busy"}
            return self._tick(datetime.now(timezone.utc) if now_dt is None else now_dt)

    def _disable(self, topic_id):
        self.store.update_topic(topic_id, auto_config={"auto_loop": False})

    def _needs_human(self, turn, reason):
        self.store.mark_turn_needs_human(turn["turn_id"], reason)
        self._disable(turn["topic_id"])
        return {"action": "needs_human", "turn_id": turn["turn_id"], "reason": reason}

    def _tick(self, now_dt):
        state = self.store.snapshot_state()
        if reason := _idle_reason(state):
            return {"action": "idle", "reason": reason}
        turns = state["turns"]
        if not turns:
            return {"action": "idle", "reason": "no_turns"}
        topic = state["topic"]
        topic_id = topic["topic_id"]
        inflight = [turn for turn in turns if turn["status"] in IN_FLIGHT]
        if len(inflight) > 1:
            self._disable(topic_id)
            return {"action": "halted", "status": "multiple_in_flight", "reason": MULTIPLE_IN_FLIGHT}
        if not inflight:
            latest = turns[-1]  # snapshot_state orders turns by round_no.
            status = latest["status"]
            if status in ("needs_human", "timed_out"):
                self._disable(topic_id)
                return {"action": "halted", "turn_id": latest["turn_id"], "status": status,
                        "reason": latest["needs_human_reason"] or status}
            if result := self._converge_if_capped(state):
                return result
            return {"action": "idle", "reason": status}

        turn = inflight[0]
        turn_id, status = turn["turn_id"], turn["status"]
        config = topic["auto_config"]
        read_window = timedelta(seconds=config["read_timeout_sec"])
        if status == "queued":
            if now_dt >= datetime.fromisoformat(turn["created_at"]) + read_window:
                return self._needs_human(turn, "Queued turn was not claimed by the browser bridge before read timeout.")
            return {"action": "waiting_bridge", "turn_id": turn_id}
        if status == "dispatched":
            stamp = turn["deadline_at"]
            deadline = datetime.fromisoformat(stamp) if stamp else datetime.fromisoformat(turn["dispatched_at"]) + read_window
            if turn["nudge_count"] >= 1:
                deadline = max(deadline, datetime.fromisoformat(turn["updated_at"]) + read_window)
            if now_dt < deadline:
                return {"action": "waiting_read", "turn_id": turn_id}
            turn = self.store.request_nudge(turn_id, max_nudges=1)
            if turn["status"] == "needs_human":
                self._disable(topic_id)
                return {"action": "needs_human", "turn_id": turn_id, "reason": turn["needs_human_reason"]}
            return {"action": "nudged", "turn_id": turn_id}
        if status == "read_acked":
            deadline = datetime.fromisoformat(turn["read_at"]) + timedelta(seconds=config["reply_timeout_sec"])
            if now_dt < deadline:
                return {"action": "waiting_reply", "turn_id": turn_id}
            self.store.mark_turn_timed_out(turn_id)
            self._disable(topic_id)
            return {"action": "timed_out", "turn_id": turn_id}
        return self._review(state, turn)

    def _review(self, state, turn):
        turn_id = turn["turn_id"]
        topic = state["topic"]
        turns = state["turns"]
        published_count = sum(t["status"] == "published" for t in turns)
        active_public = _active_public_messages(state)
        valid_seqs = {m["seq"] for m in active_public}
        moderator_error = None
        try:
            result = self.moderator.evaluate({**topic, "published_count": published_count}, turn, active_public,
                                             state["meta_messages"], valid_seqs=valid_seqs)
        except (ModeratorError, subprocess.SubprocessError, OSError) as exc:
            moderator_error = f"Moderator failed: {exc}"

        # A review can take longer than a human pause, edit, cancellation or topic switch.
        # Don't apply a verdict based on a stale draft, charter or discussion.
        current = self.store.snapshot_state()
        if _idle_reason(current) or any(current[key] != state[key] for key in (
                "topic", "turns", "public_messages", "meta_messages")):
            return {"action": "idle", "reason": "review_state_changed"}
        if moderator_error is not None:
            return self._needs_human(turn, moderator_error)

        decision = result["decision"]
        if decision == "needs_human":
            return self._needs_human(turn, result["reason"])
        if decision == "reject_and_refocus":
            # A streak reaches the retry cap iff the immediately preceding round is a match.
            index = turns.index(turn)
            if index > 0:
                previous = turns[index - 1]
                if (previous["status"], previous["assignee"]) == ("cancelled", turn["assignee"]):
                    return self._needs_human(turn, f"Refocus limit reached: {result['reason']}")
            self.store.cancel_turn(turn_id, result["reason"])
            nxt = self.store.create_turn(turn["assignee"], result["refocus_instruction"], topic_id=topic["topic_id"],
                                         cited_seqs=[seq for seq in turn["cited_seqs"] if seq in valid_seqs])
            return {"action": "refocused", "turn_id": turn_id, "next_turn_id": nxt["turn_id"]}

        config = topic["auto_config"]
        if decision == "publish_and_converge" and not config["allow_moderator_closure"]:
            return self._needs_human(turn, "Moderator proposed closure, but this topic requires a human to close it.")
        summary = result["rolling_summary"]
        if decision == "publish_and_converge":
            brief = result["final_brief"]
            committed = self.store.commit_moderator_decision(
                turn_id, summary_state={**summary, "final_brief": brief}, phase="awaiting_approval", auto_loop=False)
            return {"action": "converged", "published_seq": committed["message"]["seq"], "final_brief": brief}
        count = published_count + 1
        max_rounds = config["max_rounds"]
        if max_rounds > 0 and count >= max_rounds:
            brief = synthesize_cap_brief(topic, summary, active_public + [{"seq": 0}], "已达轮次上限；保留共识与分歧。")
            committed = self.store.commit_moderator_decision(
                turn_id, summary_state={**summary, "final_brief": brief}, phase="awaiting_approval", auto_loop=False)
            return {"action": "converged_max_rounds", "published_seq": committed["message"]["seq"], "final_brief": brief}

        phase = "converge" if (max_rounds > 0 and count >= max(2, max_rounds - 1)) else "debate"
        next_turn = result["next_turn"]
        cited = [s for s in next_turn["cited_seqs"] if s in valid_seqs]
        committed = self.store.commit_moderator_decision(
            turn_id, summary_state={**summary, "final_brief": None}, phase=phase,
            next_turn={"assignee": next_turn["assignee"], "focus_instruction": next_turn["focus_instruction"],
                       "cited_seqs": cited})
        nxt = committed["next_turn"]
        return {"action": "advanced", "published_seq": committed["message"]["seq"],
                "next_turn_id": nxt["turn_id"], "next_assignee": nxt["assignee"]}

    def _converge_if_capped(self, state):
        topic = state["topic"]
        max_rounds = topic["auto_config"]["max_rounds"]
        if max_rounds <= 0:
            return None
        published_seqs = [turn["published_seq"] for turn in state["turns"] if turn["status"] == "published"]
        if len(published_seqs) < max_rounds:
            return None
        return self._converge_at_cap(topic, max(published_seqs), topic["summary_state"], _active_public_messages(state))

    def _converge_at_cap(self, topic, seq, summary, public_messages):
        brief = synthesize_cap_brief(topic, summary, public_messages, "已达轮次上限；保留共识与分歧。")
        return self._converge(topic, seq, summary, brief, "converged_max_rounds")

    def _converge(self, topic, seq, summary, brief, action):
        self.store.update_topic(topic["topic_id"], summary_state={**summary, "final_brief": brief},
                                phase="awaiting_approval", auto_config={"auto_loop": False})
        return {"action": action, "published_seq": seq, "final_brief": brief}

    def format_brief(self, topic_id=None):
        topic = self.store.get_topic(topic_id)
        summary = topic["summary_state"]
        lines = [f"话题：{topic['title']}", f"目标：{topic['goal']}", f"阶段：{topic['phase']}"]
        _append_list(lines, "锁定前提", topic["premises"])
        for key, label in SUMMARY_LABELS:
            _append_list(lines, label, summary[key])
        if brief := summary["final_brief"]:
            lines.extend(["", "最终简报", brief["summary"]])
            for key, label in BRIEF_LABELS:
                _append_list(lines, label, brief[key])
        if approved := summary.get("approved_scope"):
            lines.extend(["", f"执行范围已获批准（{approved['approved_at']}）：{approved.get('note') or '按最终简报范围执行'}"])
        else:
            lines.extend(["", "执行任务前，必须由人明确审批执行范围。"])
        return "\n".join(lines)


def _append_list(lines, label, items):
    lines.append(f"{label}：")
    lines.extend(f"- {item}" for item in (items or ["暂无"]))


def positive_interval(value):
    interval = float(value)
    if not isfinite(interval) or interval <= 0:
        raise ValueError("轮询间隔必须是有限的正数。")
    return interval


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="AI Salon 自动流转与简报")
    commands = parser.add_subparsers(dest="command", required=True)
    loop = commands.add_parser("loop").add_subparsers(dest="action", required=True)
    start = loop.add_parser("start")
    start.add_argument("--topic-id")
    start.add_argument("--first-seat", choices=SEATS, default="chatgpt")
    start.add_argument("--focus")
    loop.add_parser("tick")
    loop.add_parser("status").add_argument("--topic-id")
    loop.add_parser("run").add_argument("--interval", type=positive_interval, default=2.0)
    commands.add_parser("brief").add_argument("--topic-id")
    args = parser.parse_args()
    store = Store(ROOT / "data" / "salon.sqlite3")
    try:
        store.initialize()
        orchestrator = Orchestrator(store)
        if args.command == "brief":
            print(orchestrator.format_brief(args.topic_id))
        elif args.action == "start":
            show(orchestrator.start_loop(args.topic_id, first_seat=args.first_seat, focus_instruction=args.focus))
        elif args.action == "status":
            state = store.snapshot_state(args.topic_id)
            topic, room, turns = state["topic"], state["room"], state["turns"]
            show({"topic_id": topic["topic_id"], "title": topic["title"], "phase": topic["phase"],
                  "status": topic["status"], "room_paused": room["paused"], "auto_loop": topic["auto_config"]["auto_loop"],
                  "latest_turn": {key: turns[-1][key] for key in ("turn_id", "round_no", "assignee", "status",
                                                                "needs_human_reason")} if turns else None})
        elif args.action == "tick":
            show(orchestrator.tick())
        else:
            while True:
                show(orchestrator.tick())
                time.sleep(args.interval)
    except KeyboardInterrupt:
        parser.exit()
    except (OSError, SalonError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
