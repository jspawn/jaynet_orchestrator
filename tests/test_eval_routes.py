"""Eval harness admin API (web/routes_eval.py): case CRUD over the custom
layer, validation, local-only drafting, background runs + run-status, results/
trend reads, the proposals inbox (accept side effects / reject), and the
flag → make-test bridge with its include_private opt-in.

Hermetic: runtime.paths.CUSTOM_EVALS_DIR / EVAL_DB / HOME / DATA are pointed at
tmp_path — nothing touches the real JAYNET_DATA or install tree. Uses the
conftest web_app/web_client fixtures (admin/pw session).
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx
import pytest

from runtime import eval_runner, harness_experiments, paths
from runtime.eval_store import EvalStore
from runtime.stub_tool import RecordingStubTool
from runtime.tool_base import ToolResult
from runtime.trace import Trace

CASE_YAML = """\
id: smoke-case
name: Smoke case
tags: [smoke]
driver: scripted
turns:
  - user: "hello"
judge_rubric: |
  Pass if the answer is friendly.
"""


@pytest.fixture
def evalapp(web_app, tmp_path, monkeypatch):
    """(app, custom_evals_dir, builtin_evals_dir) — all tmp-rooted."""
    app = web_app()
    home = tmp_path / "home"
    builtin_evals = home / "evals"
    builtin_evals.mkdir(parents=True)
    custom_evals = tmp_path / "custom" / "evals"
    monkeypatch.setattr(paths, "HOME", home)
    monkeypatch.setattr(paths, "DATA", tmp_path)
    monkeypatch.setattr(paths, "CUSTOM_EVALS_DIR", custom_evals)
    monkeypatch.setattr(paths, "EVAL_DB", tmp_path / "eval.db")
    return app, custom_evals, builtin_evals


def _store():
    return EvalStore(paths.EVAL_DB)


# ---- auth ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_requires_auth(evalapp):
    app, *_ = evalapp
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        assert (await c.get("/api/admin/evals")).status_code == 401
        assert (await c.post("/api/admin/evals/validate",
                             json={"yaml": CASE_YAML})).status_code == 401


# ---- list / detail -----------------------------------------------------------

@pytest.mark.asyncio
async def test_list_cases_with_latest(evalapp, web_client):
    app, custom_evals, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    s = _store()
    s.record_result(test_id="smoke-case", passed=True, score=9.0,
                    judge_notes="fine", judge_model="m", cost_usd=0.01,
                    tokens=10, elapsed_s=1.0, status="ok", run_ids=[],
                    transcript=[])
    s.close()
    async with web_client(app) as c:
        r = await c.get("/api/admin/evals")
        assert r.status_code == 200
        cases = {x["id"]: x for x in r.json()["cases"]}
        assert cases["smoke-case"]["origin"] == "builtin"
        assert cases["smoke-case"]["driver"] == "scripted"
        assert cases["smoke-case"]["tags"] == ["smoke"]
        assert cases["smoke-case"]["last"]["passed"] is True
        assert cases["smoke-case"]["last"]["score"] == 9.0
        # detail: builtin file source
        d = (await c.get("/api/admin/evals/smoke-case")).json()
        assert d["yaml"] == CASE_YAML and d["origin"] == "builtin"
        assert d["name"] == "Smoke case"
        assert (await c.get("/api/admin/evals/nope")).status_code == 404
        assert (await c.get("/api/admin/evals/bad id")).status_code in (400, 404, 422)


# ---- validate ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_validate_good_and_bad(evalapp, web_client):
    app, *_ = evalapp
    async with web_client(app) as c:
        r = await c.post("/api/admin/evals/validate", json={"yaml": CASE_YAML})
        assert r.json() == {"ok": True, "errors": []}
        r = await c.post("/api/admin/evals/validate",
                         json={"yaml": "name: x\n"})
        body = r.json()
        assert body["ok"] is False and body["errors"]
        r = await c.post("/api/admin/evals/validate",
                         json={"yaml": "turns: [unclosed"})
        assert r.json()["ok"] is False


# ---- PUT / DELETE (custom layer) ----------------------------------------------

@pytest.mark.asyncio
async def test_put_creates_custom_and_delete(evalapp, web_client):
    app, custom_evals, builtin_evals = evalapp
    async with web_client(app) as c:
        r = await c.put("/api/admin/evals/smoke-case", json={"yaml": CASE_YAML})
        assert r.status_code == 200 and r.json() == {"ok": True}
        assert (custom_evals / "smoke-case.yaml").read_text() == CASE_YAML
        d = (await c.get("/api/admin/evals/smoke-case")).json()
        assert d["origin"] == "custom"
        # id mismatch between path and body is refused
        bad = CASE_YAML.replace("id: smoke-case", "id: other-id")
        r = await c.put("/api/admin/evals/smoke-case", json={"yaml": bad})
        assert r.status_code == 400
        assert "does not match" in str(r.json()["detail"])
        # invalid YAML → 400 with error list, nothing written
        r = await c.put("/api/admin/evals/broken", json={"yaml": "name: x\n"})
        assert r.status_code == 400 and r.json()["detail"]["errors"]
        assert not (custom_evals / "broken.yaml").exists()
        # delete: custom goes away …
        r = await c.delete("/api/admin/evals/smoke-case")
        assert r.json() == {"ok": True}
        assert not (custom_evals / "smoke-case.yaml").exists()
        # … builtin-only is refused …
        (builtin_evals / "seed.yaml").write_text(CASE_YAML)
        r = await c.delete("/api/admin/evals/seed")
        assert r.status_code == 403
        assert (builtin_evals / "seed.yaml").is_file()
        # … and unknown ids 404
        assert (await c.delete("/api/admin/evals/ghost")).status_code == 404


# ---- run + run-status -----------------------------------------------------------

@pytest.mark.asyncio
async def test_run_case_background_and_status(evalapp, web_client, monkeypatch):
    app, _, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    seen = {}

    async def fake_suite(runtime, cases, store, *, disabled_tools=None,
                         progress=None, should_stop=None):
        seen["cases"] = [c.id for c in cases]
        seen["disabled"] = disabled_tools
        if progress:
            progress(cases[0].id, {"test_id": cases[0].id})
        return {"cases": 1, "ran": 1, "passed": 1, "failed": 0,
                "cost_usd": 0.0, "results": []}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    async with web_client(app) as c:
        # exactly one of id/tag
        assert (await c.post("/api/admin/evals/run", json={})).status_code == 400
        r = await c.post("/api/admin/evals/run",
                         json={"id": "x", "tag": "y"})
        assert r.status_code == 400
        assert (await c.post("/api/admin/evals/run",
                             json={"id": "nope"})).status_code == 404
        assert (await c.post("/api/admin/evals/run",
                             json={"tag": "nope"})).status_code == 404
        r = await c.post("/api/admin/evals/run", json={"id": "smoke-case"})
        assert r.status_code == 200
        assert r.json() == {"started": True, "cases": 1}
        for _ in range(50):
            st = (await c.get("/api/admin/evals/run-status")).json()
            if not st["running"] and st["last"]:
                break
            await asyncio.sleep(0.1)
        assert st["running"] is False
        assert st["last"]["passed"] == 1
        assert seen["cases"] == ["smoke-case"]
        assert isinstance(seen["disabled"], set)


@pytest.mark.asyncio
async def test_run_all_cases(evalapp, web_client, monkeypatch):
    """all:true runs the whole library — and is mutually exclusive with
    id/tag, same as they are with each other."""
    app, _, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    (builtin_evals / "second-case.yaml").write_text(
        CASE_YAML.replace("id: smoke-case", "id: second-case"))
    seen = {}

    async def fake_suite(runtime, cases, store, *, disabled_tools=None,
                         progress=None, should_stop=None):
        seen["cases"] = sorted(c.id for c in cases)
        return {"cases": len(cases), "ran": len(cases), "passed": len(cases),
                "failed": 0, "cost_usd": 0.0, "results": []}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    async with web_client(app) as c:
        # all is exclusive with id and tag
        assert (await c.post("/api/admin/evals/run",
                             json={"all": True, "id": "x"})).status_code == 400
        assert (await c.post("/api/admin/evals/run",
                             json={"all": True, "tag": "y"})).status_code == 400
        r = await c.post("/api/admin/evals/run", json={"all": True})
        assert r.status_code == 200
        assert r.json() == {"started": True, "cases": 2}
        for _ in range(50):
            st = (await c.get("/api/admin/evals/run-status")).json()
            if not st["running"] and st["last"]:
                break
            await asyncio.sleep(0.1)
        assert seen["cases"] == ["second-case", "smoke-case"]


@pytest.mark.asyncio
async def test_run_all_skip_stable(evalapp, web_client, monkeypatch):
    """Delta mode (skip_stable) drops stable cases but keeps a random ~10%
    spot-check (min 1); an explicit ids selection still runs stable cases."""
    import random as _random
    app, _, builtin_evals = evalapp
    stable_ids = [f"stable-{i:02d}" for i in range(10)]
    for sid in stable_ids:
        (builtin_evals / f"{sid}.yaml").write_text(
            CASE_YAML.replace("id: smoke-case", f"id: {sid}"))
    (builtin_evals / "flaky-case.yaml").write_text(
        CASE_YAML.replace("id: smoke-case", "id: flaky-case"))
    s = _store()
    for sid in stable_ids:
        for _ in range(3):
            s.record_result(test_id=sid, passed=True, score=9.0,
                            judge_notes="n", judge_model="m", cost_usd=0.01,
                            tokens=10, elapsed_s=1.0, status="ok", run_ids=[],
                            transcript=[])
    for p in (True, True, False, True):
        s.record_result(test_id="flaky-case", passed=p, score=9.0,
                        judge_notes="n", judge_model="m", cost_usd=0.01,
                        tokens=10, elapsed_s=1.0, status="ok", run_ids=[],
                        transcript=[])
    s.close()
    seen = {}

    async def fake_suite(runtime, cases, store, *, disabled_tools=None,
                         progress=None, should_stop=None):
        seen["cases"] = sorted(c.id for c in cases)
        return {"cases": len(cases), "ran": len(cases), "passed": len(cases),
                "failed": 0, "cost_usd": 0.0, "results": []}

    async def wait_done(c):
        for _ in range(50):
            st = (await c.get("/api/admin/evals/run-status")).json()
            if not st["running"] and st["last"]:
                return
            await asyncio.sleep(0.1)
        raise AssertionError("suite did not finish")

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    async with web_client(app) as c:
        # delta: flaky + exactly one stable spot-check (10% of 10)
        r = await c.post("/api/admin/evals/run",
                         json={"all": True, "skip_stable": True})
        assert r.status_code == 200
        assert r.json() == {"started": True, "cases": 2}
        await wait_done(c)
        picked = seen["cases"]
        assert "flaky-case" in picked
        spot = [x for x in picked if x != "flaky-case"]
        assert len(spot) == 1 and spot[0] in stable_ids
        # the spot-check is random across runs, not a fixed first case
        samples = []
        real_sample = _random.sample
        monkeypatch.setattr(_random, "sample",
                            lambda seq, k: (samples.append(list(seq)),
                                            real_sample(seq, k))[1])
        r = await c.post("/api/admin/evals/run",
                         json={"all": True, "skip_stable": True})
        assert r.json() == {"started": True, "cases": 2}
        await wait_done(c)
        assert samples and sorted(c.id for c in samples[0]) == stable_ids
        monkeypatch.setattr(_random, "sample", real_sample)
        # without the flag everything runs …
        r = await c.post("/api/admin/evals/run", json={"all": True})
        assert r.json() == {"started": True, "cases": 11}
        await wait_done(c)
        assert seen["cases"] == sorted(stable_ids + ["flaky-case"])
        # … and an explicit selection runs even a stable case
        r = await c.post("/api/admin/evals/run",
                         json={"ids": ["stable-00"], "skip_stable": True})
        assert r.json() == {"started": True, "cases": 1}
        await wait_done(c)
        assert seen["cases"] == ["stable-00"]


@pytest.mark.asyncio
async def test_run_ids_multi_selection(evalapp, web_client, monkeypatch):
    """ids runs an explicit multi-selection (deduped, order kept); unknown
    ids 404; ids is mutually exclusive with id/tag/all like they are."""
    app, _, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    (builtin_evals / "second-case.yaml").write_text(
        CASE_YAML.replace("id: smoke-case", "id: second-case"))
    seen = {}

    async def fake_suite(runtime, cases, store, *, disabled_tools=None,
                         progress=None, should_stop=None):
        seen["cases"] = [c.id for c in cases]
        return {"cases": len(cases), "ran": len(cases), "passed": len(cases),
                "failed": 0, "cost_usd": 0.0, "results": []}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    async with web_client(app) as c:
        assert (await c.post("/api/admin/evals/run",
                             json={"ids": ["smoke-case"],
                                   "all": True})).status_code == 400
        assert (await c.post("/api/admin/evals/run",
                             json={"ids": ["nope"]})).status_code == 404
        r = await c.post("/api/admin/evals/run",
                         json={"ids": ["second-case", "smoke-case",
                                       "second-case", "  "]})
        assert r.status_code == 200
        assert r.json() == {"started": True, "cases": 2}
        for _ in range(50):
            st = (await c.get("/api/admin/evals/run-status")).json()
            if not st["running"] and st["last"]:
                break
            await asyncio.sleep(0.1)
        assert seen["cases"] == ["second-case", "smoke-case"]


@pytest.mark.asyncio
async def test_disabled_cases_excluded_from_bulk(evalapp, web_client,
                                                 monkeypatch):
    """The enabled toggle drops a case out of run-all and tag runs (and the
    list exposes the state) — but an explicit id run still works, and the
    state survives for builtin cases too (it lives in eval.db)."""
    app, _, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    (builtin_evals / "second-case.yaml").write_text(
        CASE_YAML.replace("id: smoke-case", "id: second-case"))
    seen = {}

    async def fake_suite(runtime, cases, store, *, disabled_tools=None,
                         progress=None, should_stop=None):
        seen["cases"] = [c.id for c in cases]
        return {"cases": len(cases), "ran": len(cases), "passed": len(cases),
                "failed": 0, "cost_usd": 0.0, "results": []}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    async with web_client(app) as c:
        listed = (await c.get("/api/admin/evals")).json()
        assert all(cs["enabled"] for cs in listed["cases"])
        # toggle requires a boolean and a real case
        assert (await c.put("/api/admin/evals/smoke-case/enabled",
                            json={})).status_code == 400
        assert (await c.put("/api/admin/evals/nope/enabled",
                            json={"enabled": False})).status_code == 404
        r = await c.put("/api/admin/evals/smoke-case/enabled",
                        json={"enabled": False})
        assert r.status_code == 200 and r.json()["enabled"] is False
        listed = (await c.get("/api/admin/evals")).json()
        by_id = {cs["id"]: cs["enabled"] for cs in listed["cases"]}
        assert by_id == {"smoke-case": False, "second-case": True}
        # run-all skips the disabled one
        r = await c.post("/api/admin/evals/run", json={"all": True})
        assert r.json() == {"started": True, "cases": 1}
        for _ in range(50):
            st = (await c.get("/api/admin/evals/run-status")).json()
            if not st["running"] and st["last"]:
                break
            await asyncio.sleep(0.1)
        assert seen["cases"] == ["second-case"]
        # tag runs skip it too
        r = await c.post("/api/admin/evals/run", json={"tag": "smoke"})
        assert r.json() == {"started": True, "cases": 1}
        for _ in range(50):
            st = (await c.get("/api/admin/evals/run-status")).json()
            if not st["running"] and st["last"]:
                break
            await asyncio.sleep(0.1)
        assert seen["cases"] == ["second-case"]
        # …but an explicit id run still goes (asked for by name)
        r = await c.post("/api/admin/evals/run", json={"id": "smoke-case"})
        assert r.json() == {"started": True, "cases": 1}
        # re-enable
        r = await c.put("/api/admin/evals/smoke-case/enabled",
                        json={"enabled": True})
        assert r.status_code == 200
        r = await c.post("/api/admin/evals/run", json={"all": True})
        assert r.json() == {"started": True, "cases": 2}


@pytest.mark.asyncio
async def test_cancel_endpoint(evalapp, web_client):
    from web import routes_eval
    app, *_ = evalapp
    async with web_client(app) as c:
        # nothing running → 409
        assert (await c.post("/api/admin/evals/cancel")).status_code == 409
        routes_eval._SUITE_STATE["running"] = True
        try:
            r = await c.post("/api/admin/evals/cancel")
            assert r.status_code == 200
            assert routes_eval._SUITE_STATE["cancelling"] is True
            st = (await c.get("/api/admin/evals/run-status")).json()
            assert st["cancelling"] is True
        finally:
            routes_eval._SUITE_STATE.update(running=False, cancelling=False)


@pytest.mark.asyncio
async def test_judge_calibration_endpoint(evalapp, web_client, monkeypatch):
    """QA-8: the route delegates to run_judge_calibration with the live eval
    config and returns its summary."""
    app, *_ = evalapp
    seen = {}

    async def fake_cal(cfg, ecfg, path=None):
        seen["cfg"], seen["ecfg"] = cfg, ecfg
        return {"pairs": [], "n": 0, "agree": 0, "agreement": None,
                "judge_model": "fake", "cost_usd": 0.0, "tokens": 0}
    monkeypatch.setattr(eval_runner, "run_judge_calibration", fake_cal)
    async with web_client(app) as c:
        r = await c.post("/api/admin/evals/judge-calibration")
        assert r.status_code == 200
        assert r.json()["judge_model"] == "fake"
    assert seen["ecfg"]["judge_model"]   # eval config resolved from runtime


# ---- results + trend -------------------------------------------------------------

@pytest.mark.asyncio
async def test_results_and_trend(evalapp, web_client):
    app, *_ = evalapp
    s = _store()
    for i, ok in enumerate([True, False, True]):
        s.record_result(test_id="smoke-case", passed=ok, score=8.0 - i,
                        judge_notes=f"run {i}", judge_model="m", cost_usd=0.01,
                        tokens=10, elapsed_s=1.0, status="ok", run_ids=[],
                        transcript=[])
    s.close()
    async with web_client(app) as c:
        r = (await c.get("/api/admin/evals/results")).json()["results"]
        assert len(r) == 3
        assert "transcript" not in r[0]      # heavy blob stays out of lists
        r = (await c.get("/api/admin/evals/results",
                         params={"test_id": "smoke-case", "limit": 2})).json()
        assert len(r["results"]) == 2
        t = (await c.get("/api/admin/evals/trend/smoke-case")).json()["trend"]
        assert [x["passed"] for x in t] == [1, 0, 1]   # oldest first


# ---- proposals inbox ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_proposals_accept_prompt_tweak(evalapp, web_client, tmp_path,
                                             monkeypatch):
    from runtime import gate_prompt
    monkeypatch.setattr(paths, "CUSTOM_DIR", tmp_path / "custom")
    app, *_ = evalapp
    overlay = gate_prompt.overlay_path(app.state.runtime.config)
    s = _store()
    p = s.add_proposal(test_id="smoke-case", result_id=1,
                       classification="prompt-tweak", what="answers undated",
                       cause="prompt never asks for dates",
                       fix="Tell the model to state the date.")
    s.close()
    async with web_client(app) as c:
        props = (await c.get("/api/admin/evals/proposals",
                             params={"status": "pending"})).json()["proposals"]
        assert [x["id"] for x in props] == [p["id"]]
        r = await c.post(f"/api/admin/evals/proposals/{p['id']}/accept")
        body = r.json()
        assert body["applied"] == "prompt" and body["path"] == str(overlay)
        assert body["proposal"]["status"] == "accepted"
        text = overlay.read_text()
        assert "<!-- eval-proposals -->" in text
        assert "Tell the model to state the date." in text
        # no longer pending
        assert (await c.get("/api/admin/evals/proposals",
                            params={"status": "pending"})).json()["proposals"] == []


@pytest.mark.asyncio
async def test_proposals_accept_bug_writes_issue(evalapp, web_client):
    app, *_ = evalapp
    s = _store()
    p = s.add_proposal(test_id="smoke-case", result_id=7,
                       classification="bug-for-dev", what="crash on empty",
                       cause="no guard", fix="add a guard")
    q = s.add_proposal(test_id="smoke-case", result_id=8,
                       classification="config", what="too slow",
                       cause="budget", fix="raise it")
    s.close()
    async with web_client(app) as c:
        r = await c.post(f"/api/admin/evals/proposals/{p['id']}/accept")
        body = r.json()
        assert body["applied"] == "issue"
        issue = paths.DATA / "eval-issues" / f"{p['id']}-smoke-case.md"
        assert body["path"] == str(issue) and issue.is_file()
        text = issue.read_text()
        assert "crash on empty" in text and "no guard" in text
        assert "add a guard" in text and "#7" in text
        # other classifications: status only
        r = await c.post(f"/api/admin/evals/proposals/{q['id']}/accept")
        assert r.json()["applied"] == "none"
        assert r.json()["proposal"]["status"] == "accepted"
        # unknown id 404s on both transitions
        assert (await c.post(
            "/api/admin/evals/proposals/999/accept")).status_code == 404
        assert (await c.post(
            "/api/admin/evals/proposals/999/reject")).status_code == 404


@pytest.mark.asyncio
async def test_proposals_reject(evalapp, web_client):
    app, *_ = evalapp
    s = _store()
    p = s.add_proposal(test_id="smoke-case", result_id=None,
                       classification="config", what="w", cause="c", fix="f")
    s.close()
    async with web_client(app) as c:
        r = await c.post(f"/api/admin/evals/proposals/{p['id']}/reject")
        assert r.json()["proposal"]["status"] == "rejected"
        assert r.json()["applied"] == "none"


# ---- draft (local model only, litellm helper mocked) -----------------------------

@pytest.mark.asyncio
async def test_draft_validates(evalapp, web_client, monkeypatch):
    app, *_ = evalapp
    from runtime.tool_base import ToolResult

    async def fake(alias, task, payload, system, want_json, think, ctx):
        assert alias == "local-orchestrator"
        return ToolResult(status="ok",
                          result="```yaml\n" + CASE_YAML + "```\n")

    monkeypatch.setattr("web.routes_eval._call_via_litellm", fake)
    async with web_client(app) as c:
        r = await c.post("/api/admin/evals/draft",
                         json={"prompt": "a smoke case"})
        body = r.json()
        assert body["ok"] is True and body["errors"] == []
        assert body["yaml"].startswith("id: smoke-case")   # fence stripped
        # an invalid draft is a 200 with errors, not an HTTP error
        async def bad(alias, task, payload, system, want_json, think, ctx):
            return ToolResult(status="ok", result="name: only a name\n")
        monkeypatch.setattr("web.routes_eval._call_via_litellm", bad)
        r = await c.post("/api/admin/evals/draft", json={"prompt": "x"})
        body = r.json()
        assert r.status_code == 200 and body["ok"] is False and body["errors"]
        assert (await c.post("/api/admin/evals/draft",
                             json={"prompt": "  "})).status_code == 400


# ---- flag include_private round-trip + make-test -----------------------------------

def _seed_private_run(db_path, run_id, owner):
    t = Trace(db_path, log_content=True)
    t.start_run(run_id, "my secret question", owner=owner)
    t.log(run_id, "run_start", 0, {"message": "my secret question"})
    t.log(run_id, "run_finish", 0, {"answer": "secret answer",
                                    "status": "ok"})
    t.finish_run(run_id, "ok", final_answer="secret answer",
                 summary={"tokens": {"total": 5}, "cost_usd": 0.0})
    t.close()


@pytest.mark.asyncio
async def test_flag_include_private_roundtrip(evalapp, web_client, tmp_path):
    app, *_ = evalapp
    rid = "a" * 32
    _seed_private_run(str(tmp_path / "trace.db"), rid, owner="admin")
    async with web_client(app) as c:
        # default: structural only, content stripped
        r = await c.post("/api/flag", json={"run_ids": [rid]})
        fid_plain = r.json()["flag_id"]
        d = (await c.get(f"/api/admin/flags/{fid_plain}")).json()
        assert d["flag"]["include_private"] is False
        ev = next(e for e in d["runs"][0]["events"] if e["kind"] == "run_start")
        assert ev["payload"]["message"] == "<stripped>"
        assert "my secret question" not in str(d)
        # opt-in: run_start/run_finish content comes through (capped)
        r = await c.post("/api/flag", json={"run_ids": [rid],
                                            "include_private": True})
        fid_priv = r.json()["flag_id"]
        listed = (await c.get("/api/admin/flags")).json()["flags"]
        assert {f["id"]: f["include_private"] for f in listed} == \
            {fid_plain: False, fid_priv: True}
        d = (await c.get(f"/api/admin/flags/{fid_priv}")).json()
        assert d["flag"]["include_private"] is True
        evs = {e["kind"]: e["payload"] for e in d["runs"][0]["events"]}
        assert evs["run_start"]["message"] == "my secret question"
        assert evs["run_finish"]["answer"] == "secret answer"


@pytest.mark.asyncio
async def test_make_test_from_flag(evalapp, web_client, tmp_path, monkeypatch):
    app, *_ = evalapp
    rid = "b" * 32
    _seed_private_run(str(tmp_path / "trace.db"), rid, owner="admin")
    seen = {}

    async def fake_draft(alias, task, payload, system, want_json, think, ctx):
        seen["task"] = task
        seen["alias"] = alias
        return ToolResult(status="ok",
                          result="```yaml\n" + CASE_YAML + "```")

    monkeypatch.setattr("web.routes_eval._call_via_litellm", fake_draft)
    async with web_client(app) as c:
        r = await c.post("/api/flag", json={"run_ids": [rid],
                                            "comment": "it broke",
                                            "include_private": True})
        fid = r.json()["flag_id"]
        r = await c.post(f"/api/admin/flags/{fid}/make-test")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and body["suggested_id"] == "smoke-case"
        assert body["yaml"].startswith("id: smoke-case")
        # audit S1: drafting stays LOCAL even with opted-in private content
        assert seen["alias"] == "local-orchestrator"
        # coroner context + private content in the prompt
        assert "it broke" in seen["task"]
        assert "my secret question" in seen["task"]
        assert "secret answer" in seen["task"]
        # unknown flag → 404
        assert (await c.post("/api/admin/flags/nope/make-test")).status_code == 404


# ---- statistics (/stats, /compare) ---------------------------------------------

def _rec(s, test_id, ts, passed, score):
    row = s.record_result(test_id=test_id, passed=passed, score=score,
                          judge_notes="n", judge_model="m", cost_usd=0.01,
                          tokens=10, elapsed_s=1.0, status="ok", run_ids=[],
                          transcript=[], brain="b1")
    with s._lock, s._conn:
        s._conn.execute("UPDATE results SET ts=? WHERE id=?", (ts, row["id"]))


@pytest.mark.asyncio
async def test_stats_endpoint(evalapp, web_client):
    app, *_ = evalapp
    s = _store()
    _rec(s, "smoke-case", time.time(), True, 8.0)
    _rec(s, "smoke-case", time.time() - 40 * 86400, False, 4.0)   # outside 30d
    s.close()
    async with web_client(app) as c:
        r = await c.get("/api/admin/evals/stats")
        assert r.status_code == 200
        body = r.json()
        # the literal route wins over the /{case_id} catch-all
        assert body["days"] == 30
        assert {"days", "kpis", "per_case", "series"} <= set(body)
        assert body["kpis"]["runs"] == 1             # the 40-day-old row is out
        assert body["kpis"]["passed"] == 1
        assert body["per_case"][0]["test_id"] == "smoke-case"
        assert body["per_case"][0]["brains"] == ["b1"]
        r = await c.get("/api/admin/evals/stats", params={"days": 0})
        assert r.json()["kpis"]["runs"] == 2         # 0 = all time
        # window validation
        assert (await c.get("/api/admin/evals/stats",
                            params={"days": -1})).status_code == 400
        assert (await c.get("/api/admin/evals/stats",
                            params={"days": 3651})).status_code == 400


@pytest.mark.asyncio
async def test_stats_and_trend_brain_filter(evalapp, web_client):
    app, *_ = evalapp
    s = _store()
    _rec(s, "smoke-case", time.time(), True, 8.0)               # live run
    s.record_result(test_id="smoke-case", passed=False, score=3.0,
                    judge_notes="n", judge_model="m", cost_usd=0.01,
                    tokens=10, elapsed_s=1.0, status="ok", run_ids=[],
                    transcript=[], brain="v1-t0", benchmark=True)
    s.close()
    async with web_client(app) as c:
        body = (await c.get("/api/admin/evals/stats",
                            params={"days": 0})).json()
        assert body["brain"] is None
        assert body["kpis"]["runs"] == 1            # benchmark rep excluded
        body = (await c.get("/api/admin/evals/stats",
                            params={"days": 0, "brain": "v1-t0"})).json()
        assert body["brain"] == "v1-t0"
        assert body["kpis"]["runs"] == 1            # only the variant's rows
        t = (await c.get("/api/admin/evals/trend/smoke-case")).json()["trend"]
        assert len(t) == 1 and t[0]["passed"] == 1
        t = (await c.get("/api/admin/evals/trend/smoke-case",
                         params={"brain": "v1-t0"})).json()["trend"]
        assert len(t) == 1 and t[0]["passed"] == 0
        assert (await c.get("/api/admin/evals/stats",
                            params={"brain": "bad label!"})).status_code == 400
        assert (await c.get("/api/admin/evals/trend/smoke-case",
                            params={"brain": "bad label!"})).status_code == 400


@pytest.mark.asyncio
async def test_compare_endpoint(evalapp, web_client):
    app, *_ = evalapp
    now = time.time()
    s = _store()
    _rec(s, "smoke-case", now - 10 * 86400, True, 8.0)    # window A
    _rec(s, "smoke-case", now - 2 * 86400, False, 4.0)    # window B
    s.close()
    day = lambda ts: time.strftime("%Y-%m-%d", time.localtime(ts))
    async with web_client(app) as c:
        # YYYY-MM-DD dates (the to-day is inclusive)
        r = await c.get("/api/admin/evals/compare", params={
            "a_from": day(now - 12 * 86400), "a_to": day(now - 8 * 86400),
            "b_from": day(now - 3 * 86400), "b_to": day(now)})
        assert r.status_code == 200
        cases = {x["test_id"]: x for x in r.json()["cases"]}
        assert cases["smoke-case"]["a_runs"] == 1
        assert cases["smoke-case"]["b_runs"] == 1
        assert cases["smoke-case"]["pass_delta"] == -1.0
        assert cases["smoke-case"]["score_delta"] == -4.0
        # epoch floats work too
        r = await c.get("/api/admin/evals/compare", params={
            "a_from": now - 12 * 86400, "a_to": now - 8 * 86400,
            "b_from": now - 3 * 86400, "b_to": now})
        assert r.status_code == 200
        assert r.json()["cases"][0]["pass_delta"] == -1.0
        # garbage → 400, not a 500
        r = await c.get("/api/admin/evals/compare", params={
            "a_from": "banana", "a_to": day(now),
            "b_from": day(now), "b_to": day(now)})
        assert r.status_code == 400


@pytest.mark.asyncio
async def test_accepted_prompt_tweak_lands_in_overlay(evalapp, web_client,
                                                      tmp_path, monkeypatch):
    """Eval proposal accept must extend the $JAYNET_DATA overlay, not the
    git-managed shipped prompt file."""
    from runtime import gate_prompt
    monkeypatch.setattr(paths, "CUSTOM_DIR", tmp_path / "custom")
    app, *_ = evalapp
    overlay = gate_prompt.overlay_path(app.state.runtime.config)
    store = EvalStore(paths.EVAL_DB)
    prop = store.add_proposal(test_id="t", result_id=None,
                              classification="prompt-tweak",
                              what="w", cause="c", fix="be stricter")
    store.close()
    shipped = Path(gate_prompt.shipped_path(app.state.runtime.config,
                                            app.state.runtime.config_path))
    shipped.parent.mkdir(parents=True, exist_ok=True)
    shipped.write_text("SHIPPED", encoding="utf-8")
    async with web_client(app) as c:
        r = await c.post(f"/api/admin/evals/proposals/{prop['id']}/accept")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["applied"] == "prompt"
        text = overlay.read_text()
        assert "SHIPPED" in text and "be stricter" in text
        assert "<!-- eval-proposals -->" in text
        assert shipped.read_text() == "SHIPPED"      # pristine
        assert "be stricter" in app.state.runtime.system_prompt


def test_clean_fix_text_strips_judge_meta_prefixes():
    from web.routes_eval import _clean_fix_text
    assert _clean_fix_text("Add a directive: do X") == "do X"
    assert _clean_fix_text("Add system-prompt instruction: do Y") == "do Y"
    assert _clean_fix_text("add a rule to the system prompt: do Z") == "do Z"
    assert _clean_fix_text("Add directives — do W") == "do W"
    # No known prefix → verbatim (only trimmed).
    assert _clean_fix_text("be stricter") == "be stricter"
    assert _clean_fix_text("Strengthen the eval-proposal to ban X") == \
        "Strengthen the eval-proposal to ban X"


@pytest.mark.asyncio
async def test_accept_prompt_tweak_strips_meta_prefix(evalapp, web_client,
                                                      tmp_path, monkeypatch):
    """Judge meta-phrasing ('Add a directive: …') must not land in the
    overlay — only the directive itself."""
    from runtime import gate_prompt
    monkeypatch.setattr(paths, "CUSTOM_DIR", tmp_path / "custom")
    app, *_ = evalapp
    overlay = gate_prompt.overlay_path(app.state.runtime.config)
    store = EvalStore(paths.EVAL_DB)
    prop = store.add_proposal(
        test_id="t", result_id=None, classification="prompt-tweak",
        what="w", cause="c", fix="Add a directive: never trust expected output")
    store.close()
    shipped = Path(gate_prompt.shipped_path(app.state.runtime.config,
                                            app.state.runtime.config_path))
    shipped.parent.mkdir(parents=True, exist_ok=True)
    shipped.write_text("SHIPPED", encoding="utf-8")
    async with web_client(app) as c:
        r = await c.post(f"/api/admin/evals/proposals/{prop['id']}/accept")
        assert r.status_code == 200, r.text
        text = overlay.read_text()
        assert "never trust expected output" in text
        assert "Add a directive" not in text


# ---- structured proposal accept paths (skill / tool / config) -----------------

def _proposal(cls, target=None, content=None, fix="f"):
    s = _store()
    p = s.add_proposal(test_id="smoke-case", result_id=1, classification=cls,
                       target=target, proposed_content=content,
                       what="w", cause="c", fix=fix)
    s.close()
    return p


@pytest.mark.asyncio
async def test_accept_skill_tweak_copies_to_custom(evalapp, web_client,
                                                   tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "CUSTOM_SKILLS_DIR", tmp_path / "custom-skills")
    builtin = tmp_path / "skills" / "tdd"
    builtin.mkdir(parents=True)
    (builtin / "SKILL.md").write_text("# TDD\nwrite tests first\n",
                                      encoding="utf-8")
    monkeypatch.setattr(paths, "SKILLS_DIR", tmp_path / "skills")
    app, *_ = evalapp
    p = _proposal("skill-tweak", target="tdd", fix="demand a failing test first")
    async with web_client(app) as c:
        r = await c.post(f"/api/admin/evals/proposals/{p['id']}/accept")
        body = r.json()
        assert body["applied"] == "skill", body
        text = (tmp_path / "custom-skills" / "tdd" / "SKILL.md").read_text()
        assert "write tests first" in text          # builtin copied down
        assert "demand a failing test first" in text
        assert "<!-- eval-proposals -->" in text
        assert "demand a failing" not in (builtin / "SKILL.md").read_text()


@pytest.mark.asyncio
async def test_accept_skill_tweak_bad_target(evalapp, web_client):
    app, *_ = evalapp
    p = _proposal("skill-tweak", target="no-such-skill")
    async with web_client(app) as c:
        r = await c.post(f"/api/admin/evals/proposals/{p['id']}/accept")
        body = r.json()
        assert body["applied"] == "none" and "no skill" in body["note"]


@pytest.mark.asyncio
async def test_accept_skill_tweak_clears_discovery_cache(evalapp, web_client,
                                                         tmp_path, monkeypatch):
    """skill.load reads through the layered discovery cache — an accepted
    tweak must drop it, or the fix only takes effect after a restart."""
    from runtime import skills as skills_mod
    monkeypatch.setattr(paths, "CUSTOM_SKILLS_DIR", tmp_path / "custom-skills")
    builtin = tmp_path / "skills" / "tdd"
    builtin.mkdir(parents=True)
    (builtin / "SKILL.md").write_text("# TDD\nwrite tests first\n",
                                      encoding="utf-8")
    monkeypatch.setattr(paths, "SKILLS_DIR", tmp_path / "skills")
    skills_mod.discover_skills_layered_cached(tmp_path / "skills",
                                              tmp_path / "custom-skills")
    assert skills_mod._LAYERED_CACHE            # warm from the eval run
    app, *_ = evalapp
    p = _proposal("skill-tweak", target="tdd", fix="demand a failing test first")
    try:
        async with web_client(app) as c:
            r = await c.post(f"/api/admin/evals/proposals/{p['id']}/accept")
            assert r.json()["applied"] == "skill"
            assert not skills_mod._LAYERED_CACHE    # next load sees the tweak
    finally:
        skills_mod.skills_cache_clear()


def _register_fake_tool(app, name="fake.tool"):
    """The web_app fixture's tmp install root has no tools/ dir, so the
    registry is empty — register one by hand for tool-target tests."""
    from runtime.tool_base import Tool

    class FakeTool(Tool):
        async def execute(self, args, context):
            pass

    t = FakeTool()
    t.name = name
    t.description = "original description"
    app.state.runtime.registry.register_instance(t)
    return t


@pytest.mark.asyncio
async def test_accept_tool_description(evalapp, web_client, tmp_path,
                                       monkeypatch):
    monkeypatch.setattr(paths, "CUSTOM_DIR", tmp_path / "custom")
    app, *_ = evalapp
    _register_fake_tool(app)
    p = _proposal("tool-description", target="fake.tool",
                  content="Read a file from the workspace.")
    async with web_client(app) as c:
        r = await c.post(f"/api/admin/evals/proposals/{p['id']}/accept")
        body = r.json()
        assert body["applied"] == "tool", body
        from runtime import tool_overrides
        assert tool_overrides.load()["fake.tool"] == "Read a file from the workspace."
        tool = app.state.runtime.registry.get("fake.tool")
        assert tool.description == "Read a file from the workspace."


@pytest.mark.asyncio
async def test_accept_tool_description_needs_content(evalapp, web_client,
                                                     tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "CUSTOM_DIR", tmp_path / "custom")
    app, *_ = evalapp
    _register_fake_tool(app)
    p = _proposal("tool-description", target="fake.tool", content=None)
    async with web_client(app) as c:
        r = await c.post(f"/api/admin/evals/proposals/{p['id']}/accept")
        body = r.json()
        assert body["applied"] == "none" and "proposed_content" in body["note"]


@pytest.mark.asyncio
async def test_accept_config_whitelisted(evalapp, web_client):
    app, *_ = evalapp
    p = _proposal("config", target="budgets.max_iterations", content="12")
    async with web_client(app) as c:
        r = await c.post(f"/api/admin/evals/proposals/{p['id']}/accept")
        body = r.json()
        assert body["applied"] == "config", body
        assert app.state.runtime.config["budgets"]["max_iterations"] == 12
        bad = _proposal("config", target="trace.db_path", content="/tmp/x",
                        fix="f2")
        r = await c.post(f"/api/admin/evals/proposals/{bad['id']}/accept")
        body = r.json()
        assert body["applied"] == "none" and "whitelisted" in body["note"]


@pytest.mark.asyncio
async def test_accept_skill_tweak_broken_dir(evalapp, web_client, tmp_path,
                                             monkeypatch):
    """Audit A2: a skill dir without SKILL.md yields a friendly note, not a
    500."""
    monkeypatch.setattr(paths, "CUSTOM_SKILLS_DIR", tmp_path / "custom-skills")
    broken = tmp_path / "skills" / "broken"
    broken.mkdir(parents=True)                    # dir exists, SKILL.md doesn't
    monkeypatch.setattr(paths, "SKILLS_DIR", tmp_path / "skills")
    app, *_ = evalapp
    p = _proposal("skill-tweak", target="broken")
    async with web_client(app) as c:
        r = await c.post(f"/api/admin/evals/proposals/{p['id']}/accept")
        body = r.json()
        assert body["applied"] == "none" and "SKILL.md" in body["note"]


# ---- benchmark ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_benchmark_run_endpoint(evalapp, web_client, monkeypatch):
    app, _, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    seen = []

    async def fake_suite(runtime, cases, store, *, disabled_tools=None,
                         variant=None, progress=None, should_stop=None):
        seen.append(variant)
        if progress:
            progress(cases[0].id, {"test_id": cases[0].id})
        return {"cases": 1, "ran": 1, "passed": 1, "failed": 0,
                "cost_usd": 0.0, "results": []}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    async with web_client(app) as c:
        # validation: no variants, duplicate labels, bad reps, no case selector
        assert (await c.post("/api/admin/evals/benchmark/run",
                             json={"id": "smoke-case",
                                   "variants": []})).status_code == 400
        dup = [{"label": "a", "reps": 1}, {"label": "a", "reps": 1}]
        assert (await c.post("/api/admin/evals/benchmark/run",
                             json={"id": "smoke-case",
                                   "variants": dup})).status_code == 400
        assert (await c.post("/api/admin/evals/benchmark/run",
                             json={"id": "smoke-case", "variants": [
                                 {"label": "a", "reps": 0}]})).status_code == 400
        assert (await c.post("/api/admin/evals/benchmark/run",
                             json={"variants": [
                                 {"label": "a"}]})).status_code == 400
        assert (await c.post("/api/admin/evals/benchmark/run",
                             json={"id": "smoke-case", "variants": [
                                 {"label": "a", "reps": 1,
                                  "harness": "solo"}]})).status_code == 400
        variants = [
            {"label": "brainA-t0", "model": "local-orchestrator",
             "sampling": {"temperature": 0, "seed": 42}, "reps": 2,
             "harness": "brain"},
            {"label": "brainA-t07", "model": "local-orchestrator",
             "sampling": {"temperature": 0.7}, "reps": 1}]
        r = await c.post("/api/admin/evals/benchmark/run",
                         json={"id": "smoke-case", "variants": variants})
        assert r.status_code == 200, r.text
        assert r.json() == {"started": True, "cases": 1, "variants": 2,
                            "runs": 3}
        for _ in range(50):
            st = (await c.get("/api/admin/evals/run-status")).json()
            if not st["running"] and st["last"]:
                break
            await asyncio.sleep(0.1)
        assert st["running"] is False
        assert st["last"]["benchmark"] is True
        assert st["last"]["suites"] == 3
        # 2 reps of A then 1 rep of B, labels/models/sampling carried through
        assert [(v["label"], v["model"]) for v in seen] == [
            ("brainA-t0", "local-orchestrator"),
            ("brainA-t0", "local-orchestrator"),
            ("brainA-t07", "local-orchestrator")]
        assert len({v["_benchmark_id"] for v in seen}) == 1
        assert seen[0]["sampling"] == {"temperature": 0, "seed": 42}
        # harness carried through; the default for an unset variant is full
        assert [v["harness"] for v in seen] == ["brain", "brain", "full"]
        # no disabled_skills requested → empty list, never None-garbage
        assert all(v["disabled_skills"] == [] for v in seen)


@pytest.mark.asyncio
async def test_benchmark_run_ids_selector(evalapp, web_client, monkeypatch):
    """Benchmarks accept an explicit multi-case selection (ids), same as
    the plain suite endpoint — needed for curated A/B case lists."""
    app, _, builtin_evals = evalapp
    (builtin_evals / "case-one.yaml").write_text(
        CASE_YAML.replace("smoke-case", "case-one"))
    (builtin_evals / "case-two.yaml").write_text(
        CASE_YAML.replace("smoke-case", "case-two"))

    async def fake_suite(runtime, cases, store, *, disabled_tools=None,
                         variant=None, progress=None, should_stop=None):
        if progress:
            for case in cases:
                progress(case.id, {"test_id": case.id})
        return {"cases": len(cases), "ran": len(cases), "passed": 0,
                "failed": len(cases), "cost_usd": 0.0, "results": []}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    async with web_client(app) as c:
        r = await c.post("/api/admin/evals/benchmark/run",
                         json={"ids": ["case-one", "case-two"],
                               "variants": [{"label": "v", "reps": 1}]})
        assert r.status_code == 200, r.text
        assert r.json() == {"started": True, "cases": 2, "variants": 1,
                            "runs": 2}


@pytest.mark.asyncio
async def test_benchmark_variant_disabled_skills(evalapp, web_client,
                                                 monkeypatch):
    """A/B variants run WITHOUT a skill: validation rejects bad skill names,
    a good list rides the variant into run_suite (run_case maps it to
    run_overrides.disabled_skills)."""
    app, _, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    seen = []

    async def fake_suite(runtime, cases, store, *, disabled_tools=None,
                         variant=None, progress=None, should_stop=None):
        seen.append(variant)
        if progress:
            progress(cases[0].id, {"test_id": cases[0].id})
        return {"cases": 1, "ran": 1, "passed": 1, "failed": 0,
                "cost_usd": 0.0, "results": []}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    async with web_client(app) as c:
        assert (await c.post("/api/admin/evals/benchmark/run",
                             json={"id": "smoke-case", "variants": [
                                 {"label": "a", "reps": 1,
                                  "disabled_skills": ["bad name!"]}]
                                 })).status_code == 400
        r = await c.post("/api/admin/evals/benchmark/run",
                         json={"id": "smoke-case", "variants": [
                             {"label": "no-longdoc", "reps": 1,
                              "disabled_skills": ["long-document"]}]})
        assert r.status_code == 200, r.text
        for _ in range(50):
            st = (await c.get("/api/admin/evals/run-status")).json()
            if not st["running"] and st["last"]:
                break
            await asyncio.sleep(0.1)
        assert seen[0]["disabled_skills"] == ["long-document"]


@pytest.mark.asyncio
async def test_benchmark_variant_guards_off(evalapp, web_client,
                                            monkeypatch):
    """Guard ablation variants (audit 2026-09-23): unknown guard names are
    rejected with a 400 naming the culprit; a valid list rides the variant
    into run_suite."""
    app, _, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    seen = []

    async def fake_suite(runtime, cases, store, *, disabled_tools=None,
                         variant=None, progress=None, should_stop=None):
        seen.append(variant)
        if progress:
            progress(cases[0].id, {"test_id": cases[0].id})
        return {"cases": 1, "ran": 1, "passed": 1, "failed": 0,
                "cost_usd": 0.0, "results": []}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    async with web_client(app) as c:
        r = await c.post("/api/admin/evals/benchmark/run",
                         json={"id": "smoke-case", "variants": [
                             {"label": "a", "reps": 1,
                              "guards_off": ["just_rply"]}]})
        assert r.status_code == 400
        assert "just_rply" in r.json()["detail"]
        r = await c.post("/api/admin/evals/benchmark/run",
                         json={"id": "smoke-case", "variants": [
                             {"label": "no-just-reply", "reps": 1,
                              "guards_off": ["just_reply"]}]})
        assert r.status_code == 200, r.text
        for _ in range(50):
            st = (await c.get("/api/admin/evals/run-status")).json()
            if not st["running"] and st["last"]:
                break
            await asyncio.sleep(0.1)
        assert seen[0]["guards_off"] == ["just_reply"]


@pytest.mark.asyncio
async def test_benchmark_variant_control_arm(evalapp, web_client, monkeypatch):
    """Bash-only control arms (docs/harness-lessons.md #1): unknown
    tools_only/base_system names are rejected with a 400 naming the culprit;
    valid values ride the variant into run_suite. An empty tools_only list
    normalizes to None (no restriction), never 'zero tools'."""
    app, _, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    # evalapp roots paths.HOME at a tmp dir — plant the prompt there
    prompts = builtin_evals.parent / "prompts"
    prompts.mkdir()
    (prompts / "eval-bash-agent.md").write_text("bash only", encoding="utf-8")
    # the test app's registry scans a tmp tools root (empty) — register the
    # one tool the control arm pins
    app.state.runtime.registry.register_instance(
        RecordingStubTool(name="code.run", description="bash",
                          parameters={}))
    seen = []

    async def fake_suite(runtime, cases, store, *, disabled_tools=None,
                         variant=None, progress=None, should_stop=None):
        seen.append(variant)
        if progress:
            progress(cases[0].id, {"test_id": cases[0].id})
        return {"cases": 1, "ran": 1, "passed": 1, "failed": 0,
                "cost_usd": 0.0, "results": []}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    async with web_client(app) as c:
        r = await c.post("/api/admin/evals/benchmark/run",
                         json={"id": "smoke-case", "variants": [
                             {"label": "a", "reps": 1,
                              "tools_only": ["no.suchtool"]}]})
        assert r.status_code == 400
        assert "no.suchtool" in r.json()["detail"]
        r = await c.post("/api/admin/evals/benchmark/run",
                         json={"id": "smoke-case", "variants": [
                             {"label": "a", "reps": 1,
                              "base_system": "../loop"}]})
        assert r.status_code == 400
        r = await c.post("/api/admin/evals/benchmark/run",
                         json={"id": "smoke-case", "variants": [
                             {"label": "a", "reps": 1,
                              "base_system": "no-such-prompt"}]})
        assert r.status_code == 400
        assert "no-such-prompt" in r.json()["detail"]
        r = await c.post("/api/admin/evals/benchmark/run",
                         json={"id": "smoke-case", "variants": [
                             {"label": "bash", "reps": 1,
                              "tools_only": ["code.run"],
                              "base_system": "eval-bash-agent"}]})
        assert r.status_code == 200, r.text
        for _ in range(50):
            st = (await c.get("/api/admin/evals/run-status")).json()
            if not st["running"] and st["last"]:
                break
            await asyncio.sleep(0.1)
        assert seen[0]["tools_only"] == ["code.run"]
        assert seen[0]["base_system"] == "eval-bash-agent"


@pytest.mark.asyncio
async def test_benchmark_variant_allowed_presets(evalapp, web_client, monkeypatch):
    """The allowlist validates active/slotted presets and rides run-locally."""
    app, _, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    app.state.runtime.config["models"] = {
        "slots": {"brain": "brain", "specialist": "coder"},
        "presets": {
            # Slotted presets stay selectable even when archived (live Q8 shape).
            "brain": {"alias": "local-orchestrator", "archived": True},
            "coder": {"alias": "local-specialist"},
            "retired": {"alias": "local-retired", "archived": True},
        },
    }
    seen = []

    async def fake_suite(runtime, cases, store, *, disabled_tools=None,
                         variant=None, progress=None, should_stop=None):
        seen.append(variant)
        if progress:
            progress(cases[0].id, {"test_id": cases[0].id})
        return {"cases": 1, "ran": 1, "passed": 1, "failed": 0,
                "cost_usd": 0.0, "results": []}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    async with web_client(app) as c:
        for label, allowed in (("unknown", ["missing"]),
                               ("inactive", ["retired"])):
            r = await c.post("/api/admin/evals/benchmark/run",
                             json={"id": "smoke-case", "variants": [
                                 {"label": label, "reps": 1,
                                  "allowed_presets": allowed}]})
            assert r.status_code == 400
        r = await c.post("/api/admin/evals/benchmark/run",
                         json={"id": "smoke-case", "variants": [
                             {"label": "wrong-model", "reps": 1,
                              "model": "local-specialist",
                              "allowed_presets": ["brain"]}]})
        assert r.status_code == 400
        r = await c.post("/api/admin/evals/benchmark/run",
                         json={"id": "smoke-case", "variants": [
                             {"label": "brain-only", "reps": 1,
                              "model": "local-orchestrator",
                              "allowed_presets": ["brain", "brain"]}]})
        assert r.status_code == 200, r.text
        for _ in range(50):
            st = (await c.get("/api/admin/evals/run-status")).json()
            if not st["running"] and st["last"]:
                break
            await asyncio.sleep(0.1)
        assert seen[0]["allowed_presets"] == ["brain"]


@pytest.mark.asyncio
async def test_eval_guards_name_list(evalapp, web_client):
    """The benchmark variant form's completion source: the legal guards_off
    names across the three guard registries + named dispatch gates."""
    app, _, _ = evalapp
    async with web_client(app) as c:
        r = await c.get("/api/admin/evals/guards")
        assert r.status_code == 200
        guards = r.json()["guards"]
        assert "just_reply" in guards
        assert guards == sorted(guards)


@pytest.mark.asyncio
async def test_benchmark_brains_and_compare(evalapp, web_client):
    app, *_ = evalapp
    s = _store()
    for label, ok, score in [("alpha", True, 9.0), ("alpha", False, 3.0),
                             ("beta", True, 7.0)]:
        s.record_result(test_id="smoke-case", passed=ok, score=score,
                        judge_notes="n", judge_model="m", cost_usd=0.02,
                        tokens=10, elapsed_s=2.0, status="ok",
                        run_ids=[], transcript=[], brain=label)
    s.close()
    async with web_client(app) as c:
        r = await c.get("/api/admin/evals/benchmark/brains")
        assert r.status_code == 200
        assert "alpha" in r.json()["brains"] and "beta" in r.json()["brains"]
        r = await c.get("/api/admin/evals/benchmark/compare",
                        params={"brains": "alpha,beta"})
        assert r.status_code == 200
        cases = {x["test_id"]: x for x in r.json()["cases"]}
        per = cases["smoke-case"]["per_brain"]
        assert per["alpha"]["runs"] == 2
        assert per["alpha"]["pass_rate"] == 0.5
        assert per["alpha"]["avg_score"] == 6.0
        assert per["beta"]["runs"] == 1
        assert per["beta"]["pass_rate"] == 1.0
        # no labels / too many labels → 400
        assert (await c.get("/api/admin/evals/benchmark/compare",
                            params={"brains": ""})).status_code == 400
        # multi-brain stats, trend, and results endpoints
        rs = await c.get("/api/admin/evals/stats",
                         params={"days": 30, "brain": "alpha,beta"})
        assert rs.status_code == 200
        js = rs.json()
        assert js["brains"] == ["alpha", "beta"]
        assert js["kpis"]["runs"] == 3
        rt_r = await c.get("/api/admin/evals/trend/smoke-case",
                           params={"brain": "alpha,beta"})
        assert rt_r.status_code == 200 and len(rt_r.json()["trend"]) == 3
        rr = await c.get("/api/admin/evals/results",
                         params={"days": 30, "brain": "alpha,beta"})
        assert rr.status_code == 200 and len(rr.json()["results"]) == 3
        # invalid label inside comma list → 400
        assert (await c.get("/api/admin/evals/stats",
                            params={"brain": "alpha,bad label!"})).status_code == 400


@pytest.mark.asyncio
async def test_benchmark_compare_tokens_and_delegation(evalapp, web_client,
                                                       tmp_path, monkeypatch):
    """Routing scorecard numbers: avg tokens per variant cell, and the
    delegation rate — the fraction of a variant's runs whose trace shows
    specialist.delegate / code.delegate (how willingly the brain hands
    work off). Trace rows live in the separate trace db."""
    import json as _json
    import sqlite3 as _sqlite3
    db = tmp_path / "trace.db"
    con = _sqlite3.connect(db)
    con.execute("CREATE TABLE IF NOT EXISTS events"
                " (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " run_id TEXT NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL,"
                " iteration INTEGER, payload_json TEXT)")
    con.execute("INSERT INTO events (run_id, ts, kind, payload_json)"
                " VALUES ('r1', 0, 'tool_result', ?)",
                (_json.dumps({"tool": "specialist.delegate"}),))
    con.execute("INSERT INTO events (run_id, ts, kind, payload_json)"
                " VALUES ('r1', 1, 'run_finish', '{}')")
    con.execute("INSERT INTO events (run_id, ts, kind, payload_json)"
                " VALUES ('r2', 0, 'tool_result', ?)",
                (_json.dumps({"tool": "fs.read"}),))
    con.execute("INSERT INTO events (run_id, ts, kind, payload_json)"
                " VALUES ('r2', 1, 'run_finish', '{}')")
    con.commit()
    con.close()
    monkeypatch.setattr(paths, "TRACE_DB", db)

    app, *_ = evalapp
    s = _store()
    s.record_result(test_id="smoke-case", passed=True, score=9.0,
                    judge_notes="n", judge_model="m", cost_usd=0.02,
                    tokens=100, elapsed_s=2.0, status="ok",
                    run_ids=["r1"], transcript=[], brain="full")
    s.record_result(test_id="smoke-case", passed=True, score=8.0,
                    judge_notes="n", judge_model="m", cost_usd=0.02,
                    tokens=300, elapsed_s=2.0, status="ok",
                    run_ids=["r2"], transcript=[], brain="full")
    s.record_result(test_id="smoke-case", passed=False, score=2.0,
                    judge_notes="n", judge_model="m", cost_usd=0.01,
                    tokens=500, elapsed_s=9.0, status="ok",
                    run_ids=["r3"], transcript=[], brain="brain-only")
    s.close()
    async with web_client(app) as c:
        r = await c.get("/api/admin/evals/benchmark/compare",
                        params={"brains": "full,brain-only"})
        assert r.status_code == 200
        per = {x["test_id"]: x for x in r.json()["cases"]}["smoke-case"]["per_brain"]
        assert per["full"]["avg_tokens"] == 200
        assert per["full"]["delegation_rate"] == 0.5      # r1 delegated, r2 not
        assert per["full"]["delegation_known"] == 2
        assert per["full"]["delegation_unknown"] == 0
        assert per["brain-only"]["delegation_rate"] is None  # r3 has no trace rows
        assert per["brain-only"]["delegation_known"] == 0
        assert per["brain-only"]["delegation_unknown"] == 1
        assert per["brain-only"]["avg_tokens"] == 500


# ---- scheduled suite runs -------------------------------------------------

@pytest.mark.asyncio
async def test_schedules_crud_and_validation(evalapp, web_client):
    app, custom_evals, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    async with web_client(app) as c:
        bad = await c.post("/api/admin/evals/schedules",
                           json={"selector": "bogus", "every_hours": 24})
        assert bad.status_code == 400
        missing = await c.post("/api/admin/evals/schedules",
                               json={"selector": "case:nope", "every_hours": 24})
        assert missing.status_code == 404
        hours = await c.post("/api/admin/evals/schedules",
                             json={"selector": "tag:smoke", "every_hours": 0.5})
        assert hours.status_code == 400
        r = await c.post("/api/admin/evals/schedules",
                         json={"selector": "tag:smoke", "every_hours": 24})
        assert r.status_code == 200 and r.json()["cases"] == 1
        sid = r.json()["schedule"]["id"]
        rows = (await c.get("/api/admin/evals/schedules")).json()["schedules"]
        assert [x["id"] for x in rows] == [sid]
        t = await c.put(f"/api/admin/evals/schedules/{sid}",
                        json={"enabled": False})
        assert t.json()["schedule"]["enabled"] == 0
        off = await c.put("/api/admin/evals/schedules/nope",
                          json={"enabled": True})
        assert off.status_code == 404
        empty = await c.put(f"/api/admin/evals/schedules/{sid}", json={})
        assert empty.status_code == 400   # no silent disable without 'enabled'
        assert (await c.delete(f"/api/admin/evals/schedules/{sid}")) \
            .status_code == 200
        assert (await c.delete(f"/api/admin/evals/schedules/{sid}")) \
            .status_code == 404


@pytest.mark.asyncio
async def test_sched_tick_fires_due_suite(evalapp, monkeypatch):
    app, custom_evals, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    fired = []

    async def fake_suite(runtime, cases, store, **kw):
        fired.append([c.id for c in cases])
        return {"ran": len(cases), "passed": 1, "failed": 0, "cost_usd": 0.0,
                "cancelled": False, "results": []}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    s = _store()
    s.add_schedule(selector="tag:smoke", every_s=3600)
    s.close()
    await app.state.eval_sched_tick()
    for _ in range(200):
        if fired:
            break
        await asyncio.sleep(0.01)
    assert fired == [["smoke-case"]]
    # stamped before firing → not due again until the interval elapses
    s = _store()
    assert s.due_schedules() == []
    s.close()


@pytest.mark.asyncio
async def test_sched_tick_disables_stale_selector(evalapp, monkeypatch):
    app, custom_evals, builtin_evals = evalapp
    called = []

    async def fake_suite(runtime, cases, store, **kw):
        called.append(1)
        return {}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    s = _store()
    s.add_schedule(selector="case:ghost", every_s=3600)
    s.close()
    await app.state.eval_sched_tick()
    s = _store()
    assert s.schedules()[0]["enabled"] == 0
    s.close()
    await asyncio.sleep(0.05)
    assert not called


@pytest.mark.asyncio
async def test_sched_tick_skips_while_suite_runs(evalapp, monkeypatch):
    """A due schedule waits for the next tick when any suite holds the lock —
    and stays due (not stamped)."""
    import web.routes_eval as re_mod
    app, custom_evals, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    fired = []

    async def fake_suite(runtime, cases, store, **kw):
        fired.append(1)
        return {"ran": 1, "passed": 1, "failed": 0, "cost_usd": 0.0,
                "cancelled": False, "results": []}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    s = _store()
    s.add_schedule(selector="tag:smoke", every_s=3600)
    s.close()
    await re_mod._RUN_LOCK.acquire()
    try:
        await app.state.eval_sched_tick()
    finally:
        re_mod._RUN_LOCK.release()
    await asyncio.sleep(0.05)
    assert not fired
    s = _store()
    assert s.due_schedules()                 # still due for the next tick
    s.close()


# ---- procedure miner endpoint ------------------------------------------------

_GOOD_PROC = """\
---
name: batch-aggregation
shape: aggregation
description: >
  Aggregate exact counts across many files without reading them whole.
checkpoints:
  - Contract note written
  - One batched pipeline per question
  - Totals cross-checked
---
Ask one batched pipeline per question, then verify the totals.
"""


def _proc_row(passed, score=7.0):
    return {"test_id": "smoke-case", "passed": passed, "score": score,
            "judge_notes": "n", "judge_model": "m", "cost_usd": 0.0,
            "tokens": 1, "elapsed_s": 1.0, "status": "ok", "run_ids": [],
            "transcript": [{"user": "do x", "status": "ok", "answer": "done",
                            "trajectory": "code.run(ok)",
                            "tools": ["code.run"], "budget": {}}]}


@pytest.mark.asyncio
async def test_mine_procedure_endpoint(evalapp, web_client, monkeypatch):
    app, custom_evals, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    async with web_client(app) as c:
        assert (await c.post("/api/admin/evals/mine-procedure",
                             json={"id": "nope"})).status_code == 404
        # no history at all → 422 with the contrast explanation
        r = await c.post("/api/admin/evals/mine-procedure",
                         json={"id": "smoke-case"})
        assert r.status_code == 422 and "PASS and one FAIL" in r.json()["detail"]
    s = _store()
    s.record_result(**_proc_row(True))
    s.record_result(**_proc_row(False, 3.0))
    s.close()
    from runtime import procedure_miner

    async def fake_judge(config, system, user):
        return {"status": "ok", "content": _GOOD_PROC, "model": "fake-judge",
                "cost_usd": 0.001}
    monkeypatch.setattr(procedure_miner, "_judge", fake_judge)
    async with web_client(app) as c:
        r = await c.post("/api/admin/evals/mine-procedure",
                         json={"id": "smoke-case"})
        assert r.status_code == 200
        j = r.json()
        assert j["ok"] and j["name"] == "batch-aggregation"
        assert j["judge_model"] == "fake-judge"
        assert "draft: true" in j["draft"]      # never auto-live


# ---- strength matrix ---------------------------------------------------------

@pytest.mark.asyncio
async def test_strength_matrix_route(evalapp, web_client):
    """GET /api/admin/evals/strength-matrix: results aggregate per
    (brain × strength) through the case-tag mapping."""
    app, custom_evals, _ = evalapp
    custom_evals.mkdir(parents=True)
    (custom_evals / "code-case.yaml").write_text(CASE_YAML.replace(
        "id: smoke-case", "id: code-case").replace(
        "tags: [smoke]", "tags: [code]"))
    s = _store()
    s.record_result(test_id="code-case", passed=True, score=9.0,
                    judge_notes="n", judge_model="m", cost_usd=0.01,
                    tokens=10, elapsed_s=1.0, status="ok", run_ids=[],
                    transcript=[], brain="qwen-dense", benchmark=True)
    s.record_result(test_id="code-case", passed=False, score=2.0,
                    judge_notes="n", judge_model="m", cost_usd=0.01,
                    tokens=10, elapsed_s=1.0, status="ok", run_ids=[],
                    transcript=[], brain="k2-moe")
    s.close()
    async with web_client(app) as c:
        assert (await c.get("/api/admin/evals/strength-matrix",
                            params={"days": -1})).status_code == 400
        r = await c.get("/api/admin/evals/strength-matrix")
        assert r.status_code == 200
        cells = {(x["strength"], x["brain"]): x for x in r.json()["cells"]}
        assert cells[("coding", "qwen-dense")]["pass_rate"] == 1.0
        assert cells[("coding", "k2-moe")]["runs"] == 1
        # The registry travels with the cells so the UI can render every
        # DEFINED strength as a column (coverage map), measured or not.
        assert "coding" in r.json()["registry"]


# ---- contrastive harness experiments -----------------------------------------

@pytest.mark.asyncio
async def test_harness_experiment_routes_and_pending_proposals(
        evalapp, web_client, monkeypatch):
    app, _, builtin_evals = evalapp
    (builtin_evals / "smoke-case.yaml").write_text(CASE_YAML)
    prompt_before = app.state.runtime.system_prompt

    async def fake_experiment(runtime, case, store, experiment_id,
                              disabled_tools=None, progress=None, should_stop=None):
        exp = store.get_harness_experiment(experiment_id)
        exp["brain_preset"] = "brain-test"
        exp["base_overlay_version"] = 0
        def measured(passed):
            return {"test_id": case.id, "passed": passed,
                    "score": 9 if passed else 2, "status": "ok",
                    "judge_error": None, "skipped": False, "cost_usd": 0,
                    "tokens": 1, "elapsed_s": 1, "transcript": []}
        exp["baseline"]["runs"] = [measured(False)]
        for name in ("invariant", "domain"):
            exp["candidates"][name] = {"rationale": name, "overlay": {},
                                       "runs": [measured(True)]}
        exp["composed"].update({
            "rationale": "the probe supported one prompt addition",
            "overlay": {"prompt_addition": "verify before final"},
            "runs": [measured(True)]})
        arms = [exp["baseline"], exp["composed"], *exp["candidates"].values()]
        for arm in arms:
            arm["summary"] = harness_experiments.summarize(arm["runs"])
        exp["status"], exp["stage"] = "done", "complete"
        store.update_harness_experiment(exp)
        return harness_experiments.list_row(exp)

    monkeypatch.setattr(harness_experiments, "run_experiment", fake_experiment)
    async with web_client(app) as c:
        assert (await c.post("/api/admin/evals/experiments",
                             json={"id": "smoke-case", "reps": 4})).status_code == 400
        assert (await c.post("/api/admin/evals/experiments",
                             json={"id": "smoke-case", "steps": 3})).status_code == 400
        assert (await c.post("/api/admin/evals/experiments",
                             json={"id": "missing"})).status_code == 404
        r = await c.post("/api/admin/evals/experiments",
                         json={"id": "smoke-case", "reps": 1})
        assert r.status_code == 200
        experiment_id = r.json()["experiment"]["id"]
        for _ in range(50):
            detail = (await c.get(
                f"/api/admin/evals/experiments/{experiment_id}")).json()["experiment"]
            if detail["status"] == "done":
                break
            await asyncio.sleep(0.05)
        assert detail["status"] == "done"
        listed = (await c.get("/api/admin/evals/experiments")).json()["experiments"]
        assert [e["id"] for e in listed] == [experiment_id]

        r = await c.post(
            f"/api/admin/evals/experiments/{experiment_id}/proposals")
        assert r.status_code == 200
        props = r.json()["proposals"]
        assert len(props) == 1 and props[0]["status"] == "pending"
        assert props[0]["classification"] == "brain-overlay"
        assert props[0]["brain_preset"] == "brain-test"
        assert (await c.post(
            f"/api/admin/evals/experiments/{experiment_id}/proposals")).status_code == 409

    assert app.state.runtime.system_prompt == prompt_before
    s = _store()
    assert s.results() == []
    assert len(s.proposals("pending")) == 1
    s.close()


@pytest.mark.asyncio
async def test_harness_experiment_rejects_adaptive_case(evalapp, web_client):
    app, _, builtin_evals = evalapp
    (builtin_evals / "adaptive.yaml").write_text(
        CASE_YAML.replace("id: smoke-case", "id: adaptive")
        .replace("driver: scripted", "driver: adaptive"))
    async with web_client(app) as c:
        r = await c.post("/api/admin/evals/experiments",
                         json={"id": "adaptive", "reps": 1})
        assert r.status_code == 400
        assert "scripted" in r.json()["detail"]


def _brain_catalog(app, name="brain-a"):
    from runtime import preset_store
    db = preset_store.db_path_for(app.state.runtime.config)
    catalog = preset_store.PresetStore(db)
    catalog.upsert(name, {"alias": "local-orchestrator"}, create=True)
    catalog.set_slot("brain", name)
    assert preset_store.load_into_config(app.state.runtime.config)
    return db


@pytest.mark.asyncio
async def test_brain_proposal_accept_retry_stale_and_rollback(
        evalapp, web_client):
    from runtime import brain_overlays, gate_prompt
    app, *_ = evalapp
    db = _brain_catalog(app)
    global_overlay = gate_prompt.overlay_path(app.state.runtime.config)
    store = _store()
    prop = store.add_proposal(
        test_id="case", result_id=1, classification="prompt-tweak",
        what="w", cause="c", fix="Ask before acting.", brain_preset="brain-a",
        base_overlay_version=0)
    store.close()
    async with web_client(app) as c:
        assert (await c.get("/api/admin/brain-overlays")).status_code == 200
        r = await c.post(f"/api/admin/evals/proposals/{prop['id']}/accept")
        assert r.status_code == 200 and r.json()["path"] == "brain-a@v1"
        assert r.json()["proposal"]["status"] == "accepted"
        # Retrying is idempotent even though the recorded base is now stale.
        again = await c.post(f"/api/admin/evals/proposals/{prop['id']}/accept")
        assert again.status_code == 200 and again.json()["path"] == "brain-a@v1"
        stale = _store().add_proposal(
            test_id="case", result_id=2, classification="prompt-tweak",
            what="w2", cause="c2", fix="Stale lesson.", brain_preset="brain-a",
            base_overlay_version=0)
        conflict = await c.post(f"/api/admin/evals/proposals/{stale['id']}/accept")
        assert conflict.status_code == 409
        history = (await c.get("/api/admin/brain-overlays/brain-a")).json()
        assert [v["version"] for v in history["versions"]] == [1, 0]
        restored = await c.post("/api/admin/brain-overlays/brain-a/rollback",
                                json={"version": 0})
        assert restored.status_code == 200 and restored.json()["path"] == "brain-a@v2"
    overlays = brain_overlays.BrainOverlayStore(db)
    assert overlays.active("brain-a")["overlay"]["prompt_addition"] == ""
    assert len(overlays.history("brain-a")) == 2
    assert not global_overlay.exists()
    pending = _store().get_proposal(stale["id"])
    assert pending["status"] == "pending"


@pytest.mark.asyncio
async def test_atomic_experiment_overlay_accept(evalapp, web_client):
    import json

    from runtime import brain_overlays
    app, *_ = evalapp
    db = _brain_catalog(app, "brain-exp")
    global_threshold = (app.state.runtime.config.get("architect") or {}).get("threshold")
    content = {"schema": 1, "base_version": 0, "experiment_id": "hx-test",
               "overlay": {"prompt_addition": "verify first",
                           "config": {"key": "architect.threshold", "value": 2}}}
    store = _store()
    prop = store.add_proposal(
        test_id="case", result_id=None, classification="brain-overlay",
        target="brain-exp", proposed_content=json.dumps(content),
        what="w", cause="c", fix="combined", brain_preset="brain-exp",
        base_overlay_version=0)
    store.close()
    async with web_client(app) as c:
        r = await c.post(f"/api/admin/evals/proposals/{prop['id']}/accept")
        assert r.status_code == 200 and r.json()["path"] == "brain-exp@v1"
    active = brain_overlays.BrainOverlayStore(db).active("brain-exp")
    assert active["experiment_id"] == "hx-test"
    assert active["overlay"]["prompt_addition"] == "verify first"
    assert active["overlay"]["config"] == {"architect.threshold": 2}
    assert (app.state.runtime.config.get("architect") or {}).get("threshold") == \
        global_threshold


@pytest.mark.asyncio
async def test_sequential_experiment_overlay_accept(evalapp, web_client):
    import json

    from runtime import brain_overlays
    app, *_ = evalapp
    db = _brain_catalog(app, "brain-seq")
    content = {"schema": 2, "base_version": 0, "experiment_id": "hx-seq",
               "overlay": {"prompt_addition": "verify first",
                           "skill_additions": {}, "tool_descriptions": {},
                           "config": {"architect.threshold": 2}}}
    store = _store()
    prop = store.add_proposal(
        test_id="case", result_id=None, classification="brain-overlay",
        target="brain-seq", proposed_content=json.dumps(content),
        what="w", cause="c", fix="combined", brain_preset="brain-seq",
        base_overlay_version=0)
    store.close()
    async with web_client(app) as c:
        r = await c.post(f"/api/admin/evals/proposals/{prop['id']}/accept")
        assert r.status_code == 200 and r.json()["path"] == "brain-seq@v1"
    active = brain_overlays.BrainOverlayStore(db).active("brain-seq")
    assert active["experiment_id"] == "hx-seq"
    assert active["overlay"]["prompt_addition"] == "verify first"
    assert active["overlay"]["config"] == {"architect.threshold": 2}


@pytest.mark.asyncio
async def test_eval_delegation_endpoint(evalapp, web_client):
    app, *_ = evalapp
    async with web_client(app) as c:
        url = "/api/admin/evals/delegations"
        response = await c.get(url, params={"days": 0, "brain": "a,b"})
        assert response.status_code == 200
        assert response.json()["routes"] == []
        assert (await c.get(url, params={"days": -1})).status_code == 400
        assert (await c.get(url, params={"brain": "bad label"})).status_code == 400


@pytest.mark.asyncio
async def test_public_research_launch_auto_and_verified(evalapp, web_client, monkeypatch):
    import yaml

    from plugins.benchlab import importer
    from runtime import eval_privacy
    from runtime.eval_cases import parse_case

    app, custom, _ = evalapp
    data = importer.browsecomp_row_to_case({"problem": "Public question", "answer": "test"}, 1)
    custom.mkdir(parents=True, exist_ok=True)
    path = custom / "bc-0001.yaml"
    path.write_text(yaml.safe_dump(data))
    digest = eval_privacy._digest(parse_case("bc-0001", path.read_text(), "custom"))
    monkeypatch.setattr(eval_privacy, "_official_cases", lambda: {"bc-0001": digest})
    started = []

    async def fake_suite(runtime, cases, store, **kwargs):
        started.append(cases[0].public_digest)
        return {"cases": 1, "ran": 1, "passed": 1, "failed": 0, "cost_usd": 0, "results": []}

    monkeypatch.setattr(eval_runner, "run_suite", fake_suite)
    async with web_client(app) as c:
        for url, body in [
            ("run", {"id": "bc-0001"}),
            ("benchmark/run", {"tag": "browsecomp", "variants": [{"label": "abc", "reps": 1}]}),
        ]:
            for enabled in (False, True, None):
                payload = body if enabled is None else {**body, "public_research": enabled}
                r = await c.post("/api/admin/evals/" + url, json=payload)
                assert r.status_code == 200, r.text
                for _ in range(30):
                    await asyncio.sleep(.01)
                    if not (await c.get("/api/admin/evals/run-status")).json()["running"]:
                        break
        assert started == ["", digest, digest] * 2
        store = _store()
        store.add_schedule(selector="case:bc-0001", every_s=3600)
        store.close()
        await app.state.eval_sched_tick()
        await asyncio.sleep(.05)
        assert started[6:] == [digest]

        (custom / "smoke-case.yaml").write_text(CASE_YAML)
        monkeypatch.setattr(eval_runner, "brain_label", lambda runtime: "local")
        labels = set()

        def stable(store, *, brain):
            labels.add(brain)
            return {"bc-0001"} if brain == "local-public" else {"smoke-case"}

        monkeypatch.setattr(EvalStore, "stable_passes", stable)
        r = await c.post("/api/admin/evals/run", json={"all": True, "skip_stable": True})
        assert r.status_code == 200 and r.json()["cases"] == 1  # one shared spot check
        assert labels == {"local", "local-public"}
        await asyncio.sleep(.05)
        path.write_text(yaml.safe_dump({**data, "name": "modified"}))
        r = await c.post("/api/admin/evals/run", json={"id": "bc-0001", "public_research": True})
        assert r.status_code == 400 and len(started) == 8


@pytest.mark.asyncio
async def test_opt_in_cases_wait_for_explicit_selection(evalapp, web_client):
    app, _, builtin = evalapp
    (builtin / "smoke-case.yaml").write_text(CASE_YAML.replace("[smoke]", "[smoke, opt-in]"))
    async with web_client(app) as client:
        async def enabled():
            data = (await client.get("/api/admin/evals")).json()
            return next(c["enabled"] for c in data["cases"] if c["id"] == "smoke-case")

        assert not await enabled()
        result = await client.post("/api/admin/evals/run", json={"tag": "smoke"})
        assert result.status_code == 404
        for flag in (True, False):
            response = await client.put("/api/admin/evals/smoke-case/enabled", json={"enabled": flag})
            assert response.status_code == 200
            assert await enabled() is flag
