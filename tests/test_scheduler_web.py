"""Scheduler web layer: per-user schedule.* tool gating in the run launcher,
ticker revocation of a disallowed owner, and the fire path (project work_root,
run-history rows). runtime.run is mocked — no real model."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from conftest import run

from runtime.scheduler import ScheduleStore
from web import projects as PJ
from web import routes_procs
from web.store import ChatStore, ScheduleRunStore


# ---- launcher gating (schedule.add/remove need the flag or admin) ------------
def _make_non_admin(app, username="bob", password="bobpass123"):
    app.state.users.create(username, password, is_admin=False)
    return username, password


@pytest.mark.asyncio
async def test_schedule_tools_disabled_for_non_allowed_user(
        web_app, web_client, record_run, monkeypatch):
    monkeypatch.setattr("runtime.quick_reply.QuickReply.match",
                        lambda self, msg, username="": None)
    app = web_app()
    _make_non_admin(app)
    seen = record_run(app)
    async with web_client(app, username="bob", password="bobpass123") as c:
        r = await c.post("/api/chat", json={"message": "hi"})
        assert r.status_code == 200
        await asyncio.sleep(0.05)
    assert {"schedule.add", "schedule.remove"} <= seen.get("disabled_tools", set())
    # schedule.list stays: read-only, own entries only
    assert "schedule.list" not in seen.get("disabled_tools", set())


@pytest.mark.asyncio
async def test_schedule_tools_kept_for_allowed_user_and_admin(
        web_app, web_client, record_run, monkeypatch):
    monkeypatch.setattr("runtime.quick_reply.QuickReply.match",
                        lambda self, msg, username="": None)
    app = web_app()
    _make_non_admin(app)
    app.state.users.set_schedules_allowed("bob", True)
    seen = record_run(app)
    async with web_client(app, username="bob", password="bobpass123") as c:
        assert (await c.post("/api/chat", json={"message": "hi"})).status_code == 200
        await asyncio.sleep(0.05)
    assert "schedule.add" not in seen.get("disabled_tools", set())

    seen.clear()
    async with web_client(app) as c:                       # admin
        assert (await c.post("/api/chat", json={"message": "hi"})).status_code == 200
        await asyncio.sleep(0.05)
    assert "schedule.add" not in seen.get("disabled_tools", set())


# ---- tick / fire harness (same shape as tests/test_audit_scheduler.py) ------
class _App:
    def get(self, _path):
        return lambda fn: fn

    def post(self, _path):
        return lambda fn: fn


class _Chats:
    def __init__(self, db_path):
        self.db_path = db_path
        self.upserts = []

    def list(self, owner):
        return []

    def get(self, chat_id, owner):
        return None

    def upsert(self, chat_id, title, turns, owner=None):
        self.upserts.append({"chat_id": chat_id, "turns": turns, "owner": owner})

    def append_scheduled_turn(self, owner, prompt, turn):
        self.upsert(None, "⏰ Scheduled runs", [turn], owner=owner)
        return {"duplicate": False}


class _Bus:
    async def publish(self, run_id, event):
        pass


class _Users:
    """Fake UserStore: `allowed` holds the accounts with the schedules flag."""
    def __init__(self, admins=(), allowed=(), disabled=()):
        self._admins = set(admins)
        self._allowed = set(allowed)
        self._disabled = list(disabled)

    def get_global_disabled_tools(self):
        return list(self._disabled)

    def get_schedules_allowed(self, username):
        return username in self._allowed

    def get(self, username):
        if username is None:
            return None
        return {"username": username, "is_admin": username in self._admins}


def _wired(tmp_path, run_impl, users=None, scratch=None):
    """register() against fakes; returns (state, store, run-history store)."""
    store_path = tmp_path / "schedules.json"
    s = SimpleNamespace(
        runtime=SimpleNamespace(
            config={"tools": {"schedule": {"store": str(store_path),
                                           "max_per_tick": 10}}},
            run=run_impl),
        bus=_Bus(), tasks={}, run_owner={}, users=users or _Users(),
        chats=_Chats(str(tmp_path / "chats.db")),
        projects_dir=tmp_path / "projects",
        _scratch_root=lambda owner, chat_id: scratch,
        goal_kick=lambda u: None,
        startup_hooks=[], shutdown_hooks=[],
    )
    routes_procs.register(_App(), s)
    return s, ScheduleStore(str(store_path)), ScheduleRunStore(str(tmp_path / "chats.db"))


async def _wait(pred, tries=300):
    for _ in range(tries):
        if pred():
            return True
        await asyncio.sleep(0.01)
    return False


# ---- revocation at the tick --------------------------------------------------
def test_revoked_owner_is_disabled_not_fired(tmp_path, capsys):
    async def main():
        calls = []

        async def fake_run(msg, **kw):
            calls.append(1)
            return {"answer": "", "status": "ok"}

        users = _Users(admins=["root"], allowed=["kim"])
        s, store, runs = _wired(tmp_path, fake_run, users=users)
        revoked = store.add({"owner": "mallory", "prompt": "x", "kind": "every",
                             "every_s": 60, "next_fire": time.time() - 1})
        allowed = store.add({"owner": "kim", "prompt": "y", "kind": "once",
                             "next_fire": time.time() - 1})
        admin = store.add({"owner": "root", "prompt": "z", "kind": "once",
                           "next_fire": time.time() - 1})
        await s.scheduler_tick()
        # 2 fired-run rows (kim + root) + 1 revocation row, all async
        assert await _wait(lambda: len(runs.history()) == 3)
        entries = {e["id"]: e for e in store.list()}
        assert entries[revoked["id"]]["enabled"] is False
        assert entries[allowed["id"]]["enabled"] is False   # one-shot consumed
        rows = runs.history(schedule_id=revoked["id"])
        assert [r["status"] for r in rows] == ["disabled: schedules revoked"]
        assert runs.history(schedule_id=admin["id"])        # fired + recorded

    run(main())
    out = capsys.readouterr().out
    assert "lost schedules access" in out and "mallory" in out


# ---- fire path: project work_root + history ---------------------------------
def test_project_entry_fires_in_project_root_and_records_history(tmp_path):
    async def main():
        seen = {}

        async def fake_run(msg, **kw):
            seen.update(kw)
            return {"answer": "shipped the report", "status": "ok",
                    "total_tokens": 42}

        projects_dir = tmp_path / "projects"
        meta = PJ.create_project(projects_dir, "alice", "Demo")
        s, store, runs = _wired(tmp_path, fake_run,
                             users=_Users(allowed=["alice"]))
        e = store.add({"owner": "alice", "prompt": "report", "kind": "once",
                       "project_id": meta["id"], "next_fire": time.time() - 1})
        await s.scheduler_tick()
        assert await _wait(lambda: bool(runs.history(schedule_id=e["id"])))
        assert seen.get("work_root") == str(
            PJ.files_root(projects_dir, "alice", meta["id"]))
        row = runs.history(schedule_id=e["id"])[0]
        assert row["status"] == "ok" and row["excerpt"] == "shipped the report"
        assert row["tokens"] == 42 and row["run_id"] == seen.get("run_id")
        assert row["duration_s"] is not None
        assert store.list()[0]["last_status"] == "ok"

    run(main())


def test_missing_project_falls_back_to_scratch_with_note(tmp_path):
    async def main():
        seen = {}
        scratch = tmp_path / "scratch" / "alice"

        async def fake_run(msg, **kw):
            seen.update(kw)
            return {"answer": "done", "status": "ok"}

        s, store, runs = _wired(tmp_path, fake_run, scratch=scratch,
                             users=_Users(allowed=["alice"]))
        e = store.add({"owner": "alice", "prompt": "x", "kind": "once",
                       "project_id": "gone-123", "next_fire": time.time() - 1})
        await s.scheduler_tick()
        assert await _wait(lambda: bool(runs.history(schedule_id=e["id"])))
        assert seen.get("work_root") == str(scratch)
        row = runs.history(schedule_id=e["id"])[0]
        assert row["excerpt"].startswith("project missing, used scratch")
        assert "done" in row["excerpt"]

    run(main())


def test_failed_run_records_error_history(tmp_path):
    async def main():
        async def boom(msg, **kw):
            raise RuntimeError("model exploded")

        s, store, runs = _wired(tmp_path, boom,
                             users=_Users(allowed=["alice"]))
        e = store.add({"owner": "alice", "prompt": "x", "kind": "once",
                       "next_fire": time.time() - 1})
        await s.scheduler_tick()
        assert await _wait(lambda: bool(runs.history(schedule_id=e["id"])))
        row = runs.history(schedule_id=e["id"])[0]
        assert row["status"] == "error" and "model exploded" in row["excerpt"]
        assert store.list()[0]["last_status"] == "error"

    run(main())


def test_admin_planted_entry_survives_flag_less_owner(tmp_path):
    """An entry the admin planted for a user without the schedules flag keeps
    firing — the revocation sweep only auto-disables SELF-created entries
    (code audit 2026-10-14)."""
    async def main():
        calls = []

        async def fake_run(msg, **kw):
            calls.append(kw)
            return {"answer": "ok", "status": "ok"}

        s, store, runs = _wired(tmp_path, fake_run,
                                users=_Users(allowed=["kim"]))
        e = store.add({"owner": "mallory", "prompt": "x", "kind": "once",
                       "created_by": "admin", "next_fire": time.time() - 1})
        await s.scheduler_tick()
        assert await _wait(lambda: bool(runs.history(schedule_id=e["id"])))
        row = runs.history(schedule_id=e["id"])[0]
        assert row["status"] == "ok"
        assert calls                                 # fired, not disabled

    run(main())


def test_scheduled_run_gets_deny_confirm_provider(tmp_path):
    """No human at the screen: the fire path passes a confirm provider that
    refuses everything, so the loop never falls back to its TTY prompt on a
    server started from an interactive shell (code audit 2026-10-14)."""
    async def main():
        seen = {}

        async def fake_run(msg, **kw):
            seen.update(kw)
            return {"answer": "x", "status": "ok"}

        s, store, runs = _wired(tmp_path, fake_run,
                                users=_Users(allowed=["alice"]))
        e = store.add({"owner": "alice", "prompt": "x", "kind": "once",
                       "next_fire": time.time() - 1})
        await s.scheduler_tick()
        assert await _wait(lambda: bool(runs.history(schedule_id=e["id"])))
        provider = seen.get("confirm_provider")
        assert provider is not None
        assert seen.get("auto_confirm") is False
        assert await provider.confirm("r", "ops.run", {}) is False

    run(main())


def test_admin_schedule_auto_approves_only_named_tools(tmp_path):
    async def main():
        seen = {}

        async def fake_run(msg, **kw):
            seen.update(kw)
            return {"answer": "x", "status": "ok"}

        s, store, runs = _wired(tmp_path, fake_run,
                                users=_Users(admins=["root"]))
        e = store.add({"owner": "root", "prompt": "x", "kind": "once",
                       "auto_approve_tools": ["job.start"],
                       "next_fire": time.time() - 1})
        await s.scheduler_tick()
        assert await _wait(lambda: bool(runs.history(schedule_id=e["id"])))
        provider = seen["confirm_provider"]
        assert seen["auto_confirm"] is False
        assert await provider.confirm("r", "job.start", {}) is True
        assert await provider.confirm("r", "ops.run", {}) is False
        assert await provider.confirm("r", "git.push", {}) is False

    run(main())


def test_startup_marks_launched_work_interrupted_without_replay(tmp_path):
    async def main():
        calls = []

        async def fake_run(msg, **kw):
            calls.append(kw)
            return {"answer": "should not run", "status": "ok"}

        s, store, runs = _wired(tmp_path, fake_run,
                                users=_Users(allowed=["alice"]))
        entry = store.add({"owner": "alice", "prompt": "x", "kind": "once",
                           "next_fire": time.time() - 1})
        s.work_store.enqueue_occurrence(entry)
        work = s.work_store.claim_next()
        s.work_store.mark_launched(work["attempt"]["id"])
        store.mark_fired(entry["id"], expected_next_fire=entry["next_fire"])

        await s.startup_hooks[-1]()
        s.prompt_sched_task.cancel()
        await asyncio.sleep(0)
        assert calls == []
        row = runs.history(schedule_id=entry["id"])[0]
        assert row["status"] == "interrupted"
        enriched = s.work_store.history(entry["id"])[0]
        assert enriched["attempt_status"] == "interrupted"
        assert enriched["work_status"] == "interrupted"

    run(main())


def test_outbox_retry_after_apply_before_ack_is_not_duplicated(tmp_path):
    async def main():
        s, store, _ = _wired(tmp_path, lambda msg, **kw: None)
        entry = store.add({"owner": "alice", "prompt": "report", "kind": "once",
                           "next_fire": time.time() - 1})
        s.work_store.enqueue_occurrence(entry)
        work = s.work_store.claim_next()
        s.work_store.finish_attempt(
            work["attempt"]["id"], result_status="ok", answer="done",
            duration_s=1, tokens=2)
        effect = s.work_store.next_effect()
        payload = effect["payload"]
        real = ChatStore(s.chats.db_path)
        turn = {"user_message": "⏰ report", "answer": "done",
                "run_id": payload["run_id"], "status": "ok", "events": []}
        real.append_scheduled_turn("alice", "report", turn)  # crash before ack
        s.chats.append_scheduled_turn = real.append_scheduled_turn

        await s.deliver_scheduled_effects()
        chats = real.list("alice")
        assert len(chats) == 1 and chats[0]["turns"] == 1
        assert s.work_store.history(entry["id"])[0]["delivery_status"] == "applied"

    run(main())


def test_deleted_schedule_is_revalidated_before_launch(tmp_path):
    async def main():
        calls = []

        async def fake_run(msg, **kw):
            calls.append(kw)
            return {"answer": "bad", "status": "ok"}

        s, store, runs = _wired(tmp_path, fake_run,
                                users=_Users(allowed=["alice"]))
        entry = store.add({"owner": "alice", "prompt": "x", "kind": "once",
                           "next_fire": time.time() - 1})
        s.work_store.enqueue_occurrence(entry)
        store.mark_fired(entry["id"], expected_next_fire=entry["next_fire"])
        store.remove(entry["id"], "alice")

        await s.dispatch_scheduled_work()
        assert calls == []
        row = runs.history(schedule_id=entry["id"])[0]
        assert row["status"] == "error"
        assert "deleted before launch" in row["excerpt"]

    run(main())


# ---- observe-only arXiv triggers ---------------------------------------------
class _ArxivTool:
    read_only = True
    admin_only = False

    def __init__(self, papers=(), error=None, during=None):
        self.papers = list(papers)
        self.error = error
        self.during = during
        self.calls = []

    async def execute(self, args, ctx):
        from runtime.tool_base import ToolResult
        self.calls.append(args)
        if self.during:
            self.during()
        if self.error:
            return ToolResult(status="error", result=None, error=self.error)
        return ToolResult(status="ok", result={"papers": self.papers})


def _observe_entry(store, **overrides):
    from web.trigger_runtime import observe_mandate
    entry = {"owner": "alice", "prompt": "summarize the new paper",
             "kind": "every", "every_s": 900, "next_fire": time.time() - 1,
             "query": "cat:cs.LG", "created_by": "admin"}
    entry.update(observe_mandate(entry))
    entry.update(overrides)
    return store.add(entry)


def _attach_arxiv(s, tool):
    s.runtime.registry = SimpleNamespace(
        get=lambda name: tool if name in ("arxiv.search", "arxiv.get") else None)


def test_observe_tick_records_decision_without_agent_work_or_chat(tmp_path):
    async def main():
        import sqlite3
        calls = []

        async def fake_run(msg, **kw):
            calls.append(kw)
            return {"answer": "must not run", "status": "ok"}

        s, store, _ = _wired(tmp_path, fake_run,
                             users=_Users(allowed=["alice"]))
        tool = _ArxivTool([{"id": "2301.12345v1", "title": "Paper"}])
        _attach_arxiv(s, tool)
        entry = _observe_entry(store)
        old_fire = entry["next_fire"]
        await s.scheduler_tick()
        rows = s.trigger_store.history(entry["id"])
        assert len(rows) == 1 and rows[0]["outcome"] == "baseline"
        assert rows[0]["external_id"] == "2301.12345v1"
        assert tool.calls[0]["sort_by"] == "lastUpdatedDate"
        assert tool.calls[0]["max_results"] == 20
        assert calls == [] and s.chats.upserts == []
        assert store.list()[0]["next_fire"] > old_fire
        assert store.list()[0]["last_status"] == "ok"
        with sqlite3.connect(s.chats.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM work_attempts").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM work_effects").fetchone()[0] == 0

    run(main())


def test_observe_disabled_source_gate_fails_closed_without_fetch(tmp_path):
    async def main():
        class DisabledUsers(_Users):
            def get_global_disabled_tools(self):
                return {"arxiv.search"}

        s, store, _ = _wired(tmp_path, lambda msg, **kw: None,
                             users=DisabledUsers(allowed=["alice"]))
        tool = _ArxivTool([{"id": "2301.12345v1"}])
        _attach_arxiv(s, tool)
        entry = _observe_entry(store)
        old_fire = entry["next_fire"]
        await s.scheduler_tick()
        assert tool.calls == []
        assert s.trigger_store.history(entry["id"]) == []
        assert store.list()[0]["next_fire"] > old_fire  # no 30-second hot loop
        assert store.list()[0]["last_status"] == "error"

    run(main())


def test_observe_pause_during_fetch_records_nothing(tmp_path):
    async def main():
        s, store, _ = _wired(tmp_path, lambda msg, **kw: None,
                             users=_Users(allowed=["alice"]))
        entry = _observe_entry(store)
        tool = _ArxivTool([{"id": "2301.12345v1"}],
                          during=lambda: store.set_enabled(entry["id"], False))
        _attach_arxiv(s, tool)
        await s.scheduler_tick()
        assert s.trigger_store.history(entry["id"]) == []
        assert store.list()[0]["enabled"] is False
        assert store.list()[0]["fire_count"] == 0

    run(main())


def test_observe_source_error_advances_without_recording(tmp_path):
    async def main():
        s, store, _ = _wired(tmp_path, lambda msg, **kw: None,
                             users=_Users(allowed=["alice"]))
        tool = _ArxivTool(error="upstream unavailable")
        _attach_arxiv(s, tool)
        entry = _observe_entry(store)
        old_fire = entry["next_fire"]
        await s.scheduler_tick()
        assert s.trigger_store.history(entry["id"]) == []
        assert store.list()[0]["next_fire"] > old_fire
        assert store.list()[0]["last_status"] == "error"

    run(main())


# ---- Tick fire-and-track, in-flight guard, orphan/disabled/bus hygiene ------

def test_blocking_run_does_not_stall_other_due_entries(tmp_path):
    async def main():
        release = asyncio.Event()
        started = []

        async def fake_run(msg, **kw):
            prompt = msg.split("TASK:\n")[-1]
            started.append(prompt)
            if prompt == "slow":
                await release.wait()
            return {"answer": "done", "status": "done"}

        s, store, _ = _wired(tmp_path, fake_run, users=_Users(allowed=["a"]))
        store.add({"owner": "a", "prompt": "slow", "kind": "once",
                   "next_fire": time.time() - 1})
        store.add({"owner": "a", "prompt": "fast", "kind": "once",
                   "next_fire": time.time() - 1})

        await s.scheduler_tick()
        assert await _wait(lambda: len(started) == 2, 200)
        assert sorted(started) == ["fast", "slow"]
        assert any(t["turns"][-1]["user_message"] == "⏰ fast"
                   for t in s.chats.upserts)
        release.set()
        assert await _wait(lambda: len(s.chats.upserts) == 2, 200)

    run(main())


def test_in_flight_entry_is_not_refired(tmp_path):
    async def main():
        release = asyncio.Event()
        calls = []

        async def fake_run(msg, **kw):
            calls.append(1)
            await release.wait()
            return {"answer": "", "status": "done"}

        s, store, _ = _wired(tmp_path, fake_run, users=_Users(allowed=["a"]))
        store.add({"owner": "a", "prompt": "recur", "kind": "every",
                   "every_s": 60, "next_fire": time.time() - 1})

        await s.scheduler_tick()
        await asyncio.sleep(0.05)
        assert len(calls) == 1
        entry = store.list()[0]
        assert entry["fire_count"] == 1 and entry["next_fire"] > time.time()

        data = json.loads(store.path.read_text())
        data[0]["next_fire"] = time.time() - 1
        store.path.write_text(json.dumps(data))
        await s.scheduler_tick()
        await asyncio.sleep(0.05)
        assert len(calls) == 1

        release.set()
        await asyncio.sleep(0.05)
        data = json.loads(store.path.read_text())
        data[0]["next_fire"] = time.time() - 1
        store.path.write_text(json.dumps(data))
        await s.scheduler_tick()
        await asyncio.sleep(0.05)
        assert len(calls) == 2
        release.set()
        await asyncio.sleep(0.05)

    run(main())


def test_failing_run_is_logged_and_guard_released(tmp_path, capsys):
    async def main():
        calls = []

        async def boom(msg, **kw):
            calls.append(1)
            raise RuntimeError("model exploded")

        s, store, _ = _wired(tmp_path, boom, users=_Users(allowed=["a"]))
        store.add({"owner": "a", "prompt": "recur", "kind": "every",
                   "every_s": 60, "next_fire": time.time() - 1})

        await s.scheduler_tick()
        await asyncio.sleep(0.05)
        assert len(calls) == 1

        data = json.loads(store.path.read_text())
        data[0]["next_fire"] = time.time() - 1
        store.path.write_text(json.dumps(data))
        await s.scheduler_tick()
        await asyncio.sleep(0.05)
        assert len(calls) == 2

    run(main())
    out = capsys.readouterr().out
    assert "[scheduler] run" in out and "model exploded" in out


def test_orphaned_entry_is_skipped_and_logged_once(tmp_path, capsys):
    async def main():
        calls = []

        async def fake_run(msg, **kw):
            calls.append(1)
            return {"answer": "", "status": "ok"}

        class _GhostUsers(_Users):
            def get(self, username):
                if username == "ghost":
                    return None
                return super().get(username)

        s, store, _ = _wired(tmp_path, fake_run,
                             users=_GhostUsers(allowed=["ghost", "live"]))
        store.add({"owner": "ghost", "prompt": "recur", "kind": "every",
                   "every_s": 60, "next_fire": time.time() - 1})
        await s.scheduler_tick()
        await asyncio.sleep(0.05)
        assert calls == []
        store.add({"owner": "live", "prompt": "ok", "kind": "once",
                   "next_fire": time.time() - 1})
        data = json.loads(store.path.read_text())
        for e in data:
            e["next_fire"] = time.time() - 1
        store.path.write_text(json.dumps(data))
        await s.scheduler_tick()
        assert await _wait(lambda: bool(calls), 200)
        assert len(calls) == 1

    run(main())
    out = capsys.readouterr().out
    assert out.count("no longer exists") == 1 and "ghost" in out


def test_scheduled_run_respects_disabled_tools_and_scratch_key(tmp_path):
    async def main():
        seen = {}

        async def fake_run(msg, **kw):
            seen.update(kw)
            return {"answer": "done", "status": "ok"}

        s, store, _ = _wired(
            tmp_path, fake_run,
            users=_Users(allowed=["a"], disabled=["web.request", "web.fetch"]))
        store.add({"owner": "a", "prompt": "recur", "kind": "once",
                   "next_fire": time.time() - 1})
        await s.scheduler_tick()
        assert await _wait(lambda: bool(seen), 200)
        assert seen.get("disabled_tools") == {"web.request", "web.fetch"}
        assert seen.get("scratch_key") and seen["scratch_key"] == seen.get("run_id")

    run(main())


def test_scheduled_run_bus_buffer_is_retired(tmp_path, monkeypatch):
    async def main():
        from web import server as srv
        monkeypatch.setattr(srv, "_FORGET_AFTER_S", 0.01)

        class _BusRec(_Bus):
            def __init__(self):
                self.published = []
                self.forgotten = []

            async def publish(self, run_id, event):
                self.published.append(run_id)

            def forget(self, run_id):
                self.forgotten.append(run_id)

        async def fake_run(msg, **kw):
            if kw.get("on_event"):
                await kw["on_event"]({"type": "run_finish"})
            return {"answer": "done", "status": "ok"}

        s, store, _ = _wired(tmp_path, fake_run, users=_Users(allowed=["a"]))
        rec = _BusRec()
        s.bus = rec
        routes_procs.register(_App(), s)
        store.add({"owner": "a", "prompt": "x", "kind": "once",
                   "next_fire": time.time() - 1})
        await s.scheduler_tick()
        assert await _wait(lambda: bool(rec.forgotten), 300)
        assert rec.published and rec.forgotten == rec.published[:1]

    run(main())


def test_scheduled_run_enforces_user_budget_defaults():
    from web.scheduler_runtime import _layered_schedule_budget

    class _FakeUsers:
        def get_budget_defaults(self, owner):
            return {"max_total_tokens": 5000, "max_cost_usd": 0.25} if owner == "alice" else {}

    cfg = {"budgets": {"max_total_tokens": 100000, "max_cost_usd": 5.0, "max_iterations": 20}}
    merged = _layered_schedule_budget(
        cfg, _FakeUsers(), "alice",
        {"max_total_tokens": 50000, "max_iterations": 6})
    assert merged is not None
    assert merged["max_total_tokens"] == 5000
    assert merged["max_cost_usd"] == 0.25
    assert merged["max_iterations"] == 6
