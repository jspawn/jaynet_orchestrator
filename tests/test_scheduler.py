"""schedule.*: time parsing, the JSON store, and the tools (owner scoping,
validation). The web server's tick/fire loop itself is not covered here."""
import asyncio
import time

import pytest

from runtime.scheduler import ScheduleStore, ScheduleStoreError, parse_every, parse_when
from runtime.tool_base import ToolContext
from runtime.work_store import WorkStore
from tools.schedule.schedule import ScheduleAdd, ScheduleList, ScheduleRemove


def _ctx(owner="alice", store_path=None):
    cfg = {"tools": {"schedule": {"store": str(store_path)}}} if store_path else {}
    if store_path:
        cfg["web"] = {"chats_db": str(store_path) + ".chats"}
    return ToolContext(request_id="t", config=cfg, budget=None, owner=owner)


def _run(tool, args, ctx):
    return asyncio.run(tool.execute(args, ctx))


# ---- parsing ----
def test_parse_every():
    assert parse_every("30m") == 1800
    assert parse_every("2h") == 7200
    assert parse_every("1d") == 86400
    assert parse_every("1w") == 604800
    for bad in ("soon", "0m", "0h", "0d", "0w"):
        with pytest.raises(ValueError):
            parse_every(bad)
    # Relative one-shot parsing stays independent
    now = 1_000_000.0
    assert parse_when("+0m", now) == now


def test_parse_when_relative_and_iso():
    now = 1_000_000.0
    assert parse_when("+15m", now) == now + 900
    ts = parse_when("2030-01-01T10:00:00+00:00", now)
    assert ts == 1893492000.0
    with pytest.raises(ValueError):
        parse_when("next tuesday-ish", now)


# ---- store ----
def test_store_add_list_remove(tmp_path):
    s = ScheduleStore(str(tmp_path / "s.json"))
    a = s.add({"owner": "alice", "prompt": "p1", "kind": "once",
               "next_fire": time.time() + 100})
    s.add({"owner": "bob", "prompt": "p2", "kind": "once",
           "next_fire": time.time() + 100})
    assert [e["prompt"] for e in s.list("alice")] == ["p1"]
    assert len(s.list()) == 2
    # persists across instances
    assert len(ScheduleStore(str(tmp_path / "s.json")).list()) == 2
    assert s.remove(a["id"], "bob") is False          # not yours
    assert s.remove(a["id"], "alice") is True
    assert len(s.list()) == 1


def test_store_due_and_mark_fired_once(tmp_path):
    s = ScheduleStore(str(tmp_path / "s.json"))
    e = s.add({"owner": "a", "prompt": "x", "kind": "once", "next_fire": time.time() - 1})
    future = s.add({"owner": "a", "prompt": "y", "kind": "once",
                    "next_fire": time.time() + 3600})
    due = s.due()
    assert [d["id"] for d in due] == [e["id"]]
    s.mark_fired(e["id"])
    after = {x["id"]: x for x in s.list()}
    assert after[e["id"]]["enabled"] is False and after[e["id"]]["fire_count"] == 1
    assert after[future["id"]]["enabled"] is True


def test_store_recurring_advances_without_drift(tmp_path):
    s = ScheduleStore(str(tmp_path / "s.json"))
    t0 = time.time() - 10_000                     # scheduled long ago
    e = s.add({"owner": "a", "prompt": "x", "kind": "every", "every_s": 3600,
               "next_fire": t0})
    s.mark_fired(e["id"])
    after = s.list()[0]
    assert after["enabled"] is True
    # anchored on the scheduled time: lands on a future multiple of the interval
    assert after["next_fire"] > time.time()
    assert (after["next_fire"] - t0) % 3600 == 0


def test_mark_fired_requires_expected_enabled_occurrence(tmp_path):
    s = ScheduleStore(str(tmp_path / "s.json"))
    e = s.add({"owner": "a", "prompt": "x", "kind": "once", "next_fire": 100.0})
    assert not s.mark_fired(e["id"], expected_next_fire=99.0)
    assert s.list()[0]["fire_count"] == 0
    assert s.mark_fired(e["id"], expected_next_fire=100.0)
    consumed = s.list()[0]
    assert consumed["last_occurrence"] == 100.0
    assert not consumed["enabled"] and not consumed.get("manual_disabled")
    assert not s.mark_fired(e["id"], expected_next_fire=100.0)
    assert s.list()[0]["fire_count"] == 1


def test_manual_disable_is_distinct_from_consumed_one_shot(tmp_path):
    s = ScheduleStore(str(tmp_path / "s.json"))
    e = s.add({"owner": "a", "prompt": "x", "kind": "once", "next_fire": 100.0})
    s.mark_fired(e["id"], expected_next_fire=100.0)
    s.set_enabled(e["id"], False)
    assert s.list()[0]["manual_disabled"] is True
    s.set_enabled(e["id"], True)
    assert "manual_disabled" not in s.list()[0]


def test_store_missing_is_empty_and_corrupt_preserves_file(tmp_path):
    s = ScheduleStore(str(tmp_path / "missing.json"))
    assert s.list() == []

    bad = tmp_path / "bad.json"
    bad_raw = '[{"id": "keep", "prompt": "important"'
    bad.write_text(bad_raw)
    bad_store = ScheduleStore(str(bad))
    with pytest.raises(ScheduleStoreError):
        bad_store.list()
    with pytest.raises(ScheduleStoreError):
        bad_store.add({"owner": "a", "prompt": "new", "kind": "once", "next_fire": 1.0})
    assert bad.read_text() == bad_raw

    wrong_type = tmp_path / "obj.json"
    wrong_raw = '{"not": "a list"}'
    wrong_type.write_text(wrong_raw)
    wt_store = ScheduleStore(str(wrong_type))
    with pytest.raises(ScheduleStoreError):
        wt_store.list()
    with pytest.raises(ScheduleStoreError):
        wt_store.add({"owner": "a", "prompt": "new", "kind": "once", "next_fire": 1.0})
    assert wrong_type.read_text() == wrong_raw

    ctx = _ctx("alice", bad)
    r = _run(ScheduleAdd(), {"prompt": "x", "every": "1h"}, ctx)
    assert r.status == "error" and "corrupt" in r.error
    assert bad.read_text() == bad_raw
    r0 = _run(ScheduleAdd(), {"prompt": "x", "every": "0m"}, _ctx("alice", tmp_path / "ok.json"))
    assert r0.status == "error" and "positive" in r0.error


# ---- tools ----
def test_add_requires_exactly_one_of_run_at_every(tmp_path):
    ctx = _ctx(store_path=tmp_path / "s.json")
    r = _run(ScheduleAdd(), {"prompt": "x"}, ctx)
    assert r.status == "error" and "exactly one" in r.error
    r = _run(ScheduleAdd(), {"prompt": "x", "run_at": "+1h", "every": "1d"}, ctx)
    assert r.status == "error" and "exactly one" in r.error


def test_add_list_remove_roundtrip(tmp_path):
    store = tmp_path / "s.json"
    ctx = _ctx(store_path=store)
    r = _run(ScheduleAdd(), {"prompt": "check the deploy", "run_at": "+30m"}, ctx)
    assert r.status == "ok" and r.result["kind"] == "once"
    r = _run(ScheduleAdd(), {"prompt": "morning report", "every": "1d"}, ctx)
    assert r.status == "ok" and r.result["kind"] == "every"
    lst = _run(ScheduleList(), {}, ctx).result
    assert lst["count"] == 2
    sid = lst["schedules"][0]["id"]
    assert _run(ScheduleRemove(), {"id": sid}, ctx).status == "ok"
    assert _run(ScheduleList(), {}, ctx).result["count"] == 1


def test_remove_cancels_queued_work(tmp_path):
    store = tmp_path / "s.json"
    ctx = _ctx(store_path=store)
    saved = ScheduleStore(str(store)).add(
        {"owner": "alice", "prompt": "x", "kind": "every",
                             "every_s": 60, "next_fire": time.time() + 60})
    work = WorkStore(ctx.config["web"]["chats_db"])
    work.enqueue_occurrence(saved)
    assert _run(ScheduleRemove(), {"id": saved["id"]}, ctx).status == "ok"
    assert work.history(saved["id"])[0]["status"] == "cancelled"


def test_owner_scoping(tmp_path):
    store = tmp_path / "s.json"
    alice, bob = _ctx("alice", store), _ctx("bob", store)
    _run(ScheduleAdd(), {"prompt": "alice's", "run_at": "+1h"}, alice)
    _run(ScheduleAdd(), {"prompt": "bob's", "run_at": "+1h"}, bob)
    assert _run(ScheduleList(), {}, alice).result["count"] == 1
    aid = _run(ScheduleList(), {}, alice).result["schedules"][0]["id"]
    assert _run(ScheduleRemove(), {"id": aid}, bob).status == "error"


def test_add_is_confirmation_gated():
    assert ScheduleAdd().requires_confirmation is True
    assert ScheduleList().requires_confirmation is False


def test_due_quarantines_malformed_entry(tmp_path):
    store = tmp_path / "s.json"
    store.write_text(
        '[{"id": "bad", "enabled": true, "next_fire": "not-a-number"},'
        ' {"id": "ok", "enabled": true, "next_fire": 1}]')
    due = ScheduleStore(store).due(now=1000)
    assert [e["id"] for e in due] == ["ok"]


def test_concurrent_adds_and_mark_fired_atomic(tmp_path):
    import threading
    path = str(tmp_path / "s.json")

    def worker(n):
        store = ScheduleStore(path)
        for i in range(20):
            store.add({"owner": "t", "prompt": f"{n}-{i}", "kind": "once",
                       "next_fire": time.time() + 3600})

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ScheduleStore(path).list()) == 80

    path2 = str(tmp_path / "s2.json")
    s = ScheduleStore(path2)
    e = s.add({"owner": "a", "prompt": "x", "kind": "once",
               "next_fire": time.time() - 1})
    errors = []

    def adder():
        try:
            for i in range(20):
                ScheduleStore(path2).add({"owner": "b", "prompt": f"y{i}",
                                          "kind": "once",
                                          "next_fire": time.time() + 3600})
        except Exception as exc:
            errors.append(exc)

    t = threading.Thread(target=adder)
    t.start()
    for _ in range(20):
        s.mark_fired(e["id"])
    t.join()
    assert not errors and len(ScheduleStore(path2).list()) == 21


def test_leftover_tmp_does_not_corrupt_main(tmp_path):
    path = tmp_path / "s.json"
    s = ScheduleStore(str(path))
    s.add({"owner": "a", "prompt": "x", "kind": "once", "next_fire": 1.0})
    path.with_suffix(".tmp").write_text('{"partial"')
    assert [e["prompt"] for e in ScheduleStore(str(path)).list()] == ["x"]
    s.add({"owner": "a", "prompt": "y", "kind": "once", "next_fire": 1.0})
    assert len(ScheduleStore(str(path)).list()) == 2
