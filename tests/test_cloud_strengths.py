"""Cloud specialist priority and per-chat scope. No model connections."""
import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from runtime import cloud_gate, preset_store
from runtime.cloud_store import CloudStore
from tests.test_cloud_store import _row
from tests.test_delegate_review import _ctx
from tests.test_preset_store import _store
from tools.model import catalog
from tools.specialist.delegate import SpecialistDelegate


def test_migrate_cloud_tags_and_mixed_order(tmp_path):
    local = _store(tmp_path)
    cloud = CloudStore(local.db_path)
    cloud.replace_all([_row(name="brain")])
    with sqlite3.connect(local.db_path) as db:
        db.execute("ALTER TABLE cloud_models DROP COLUMN strengths")
    assert cloud.list()[0]["strengths"] == []
    cloud.replace_all([_row(name="brain", strengths=[" Coding ", "coding", "research"])])
    assert cloud.list()[0]["strengths"] == ["coding", "research"]
    with pytest.raises(ValueError):
        cloud.replace_all([_row(strengths="coding")])
    local.set_order(["brain", "cloud:brain", "tess"])
    assert local.model_order() == ["brain", "cloud:brain", "tess"]
    local.set_order(["tess", "brain"])
    assert local.model_order() == ["tess", "cloud:brain", "brain"]
    assert list(local.load()[0]) == ["tess", "brain"]


@pytest.fixture
def models(monkeypatch):
    local = dict(alias="local-specialist", strengths=["coding"])
    monkeypatch.setattr(catalog, "_live_routes", AsyncMock(return_value=[dict(local, preset="gpu")]))
    return dict(presets={"gpu": local}, cloud={
        "nova": _row(key_env="", strengths=["coding", "verify"]),
        "off": _row("off", "off-cloud", enabled=False, strengths=["coding"]),
        "missing": _row("missing", "no-key", key_env="JAYNET_TEST_NO_KEY", strengths=["coding"]),
        "general": _row("general", "general-cloud", key_env="", strengths=["allround"])},
        routing_order=["cloud:general", "cloud:off", "cloud:missing", "cloud:nova", "gpu"])


@pytest.mark.asyncio
async def test_concurrent_scopes_and_priority(models):
    config = {"models": models}

    async def plans(scope):
        token = cloud_gate.chat_scope.set(scope)
        try:
            await asyncio.sleep(0)
            first = await catalog.route_strength(config, "coding")
            attempts = await catalog.strength_plans(config, "coding")
            assert attempts[0]["alias"] == first
            return [p["preset"] for p in attempts]
        finally:
            cloud_gate.chat_scope.reset(token)

    assert await asyncio.gather(plans("local"), plans("all")) == [
        ["gpu"], ["cloud:nova", "gpu", "cloud:general"]]
    assert await plans("") == ["gpu"]
    models["routing_order"].insert(0, models["routing_order"].pop())
    assert await plans("all") == ["gpu", "cloud:nova", "cloud:general"]
    models["allowed_presets"] = ["gpu"]
    assert await plans("all") == ["gpu"]


@pytest.mark.asyncio
async def test_cloud_delegate_uses_spawn_without_gpu_or_unapproved_review(tmp_path, models, monkeypatch):
    spawn = AsyncMock(return_value={"status": "ok", "answer": "done", "budget": {}})
    ctx = _ctx(tmp_path, model=None, spawn=spawn)
    ctx.config["models"] = dict(models, model_scope="all")
    review = AsyncMock()
    monkeypatch.setattr("runtime.verify.review_delegation", review)
    result = await SpecialistDelegate().execute({"task": "implement parser", "strength": "coding"}, ctx)
    assert result.status == "ok", result.error
    assert spawn.await_args.kwargs["model"] == "nova-1"
    review.assert_not_called()
    assert cloud_gate.spawn_gate("nova-1", ctx.config, private_taint=True, share_private=False) == "privacy"


def test_local_only_explicit_models_and_proxy_chain(models):
    config = {"models": dict(models, model_scope="local")}
    ctx = SimpleNamespace(config=config, share_private=True)
    assert cloud_gate.privacy_refusal(ctx, ["nova-1"])
    assert not preset_store.alias_allowed(config, "nova-1")
    assert preset_store.alias_allowed(config, "local-specialist")
    with pytest.raises(ValueError, match="Local only"):
        cloud_gate.guard_model_request(config, {"model": "nova-1"})
    body = {"model": "local-specialist", "fallbacks": [{"local-specialist": ["nova-1"]}]}
    cloud_gate.guard_model_request(config, body)
    assert body == {"model": "local-specialist", "disable_fallbacks": True}


@pytest.mark.asyncio
async def test_cloud_swarm_skips_replica_placement(models, monkeypatch):
    from tools.agent import fanout
    models["cloud"]["nova"]["strengths"].append("swarm")
    ctx = SimpleNamespace(config={"models": dict(models, model_scope="all")})
    placement = AsyncMock()
    monkeypatch.setattr(fanout, "_resolve_swarm_targets", placement)
    targets, started, error = await fanout._resolve_strength_targets(ctx, "swarm", 3)
    assert targets == [("nova-1", "cloud:nova")]
    assert not started and not error
    placement.assert_not_called()


@pytest.mark.asyncio
async def test_cloud_delegate_falls_back_to_local_on_denial(tmp_path, models, monkeypatch):
    calls = []

    async def fake_spawn(task, **kwargs):
        calls.append(kwargs.get("model"))
        if kwargs.get("model") == "nova-1":
            return {"status": "error", "answer": "",
                    "error": "blocked by privacy: user declined cloud"}
        return {"status": "ok", "answer": "local fixed it", "budget": {}}

    ctx = _ctx(tmp_path, model=None, spawn=fake_spawn)
    ctx.config["models"] = dict(models, model_scope="all")
    monkeypatch.setattr("runtime.verify.review_delegation", AsyncMock())
    result = await SpecialistDelegate().execute(
        {"task": "implement parser", "strength": "coding"}, ctx)
    assert result.status == "ok", result.error
    assert calls[0] == "nova-1" and len(calls) == 2 and calls[1] != "nova-1"


@pytest.mark.asyncio
async def test_fanout_boots_higher_ranked_local_over_cloud(monkeypatch):
    from tools.agent import fanout
    monkeypatch.setattr(catalog, "_live_routes", AsyncMock(return_value=[]))
    models = dict(
        presets={"local-r": {"alias": "local-specialist", "strengths": ["research"]}},
        cloud={"nova": _row(key_env="", strengths=["research"])},
        routing_order=["local-r", "cloud:nova"],
        model_scope="all",
    )
    boot = AsyncMock(return_value=([("local-preset-local-r", "local-r")], ["local-r"]))
    monkeypatch.setattr(fanout, "_co_resident_boot_strength", boot)
    ctx = SimpleNamespace(config={"models": models})
    targets, started, err = await fanout._resolve_strength_targets(ctx, "research", 2)
    assert not err and started == ["local-r"]
    assert targets == [("local-preset-local-r", "local-r")]
    boot.assert_awaited_once()


@pytest.mark.asyncio
async def test_local_only_skips_confirm_blocks_jev_and_enforces_v1(
        models, web_app, web_client, monkeypatch):
    from plugins.jev import hooks as jev_hooks
    from plugins.jev.tools.jev import JevDecide
    cfg = {"models": dict(models, model_scope="local"),
           "confirmation": {"confirm_cloud_calls": True},
           "plugins": {"jev": {"backend": "openrouter", "allow_cloud_route": True, "route": True}}}
    assert cloud_gate.confirm_cloud_enabled(cfg) is False
    assert "Local only" in (cloud_gate.local_only_refusal("nova-1", cfg) or "")
    assert jev_hooks.route_request("write a python parser", cfg) is None
    res = await JevDecide().execute(
        {"state": "x", "questions": {"q": {"type": "choice", "criteria": {"a": "a"}}}},
        SimpleNamespace(config=cfg, private_taint=False, share_private=False))
    assert res.status == "error" and "Local only" in (res.error or "")

    # /api/v1/runs enforces ChatRequest.model_scope (default "local" rejects cloud /imp with 409)
    app = web_app()
    app.state.users.set_brain_override("admin", {"alias": "kimi-k3", "kind": "cloud", "label": "kimi-k3"})
    async with web_client(app) as c:
        r = await c.post("/api/v1/runs", json={"message": "hello"})
        assert r.status_code == 409
        assert "Local only" in r.json().get("detail", "")
