"""Model alias resolution — shared by llm.call and agent.spawn.

The brain may pass either a friendly short name ('glm', 'gemini', 'qwen') or a
raw litellm.yaml alias ('glm-5.2', 'local-specialist'); both resolve through
resolve_model_alias so a short name never 400s at LiteLLM.
"""
from tools.llm.cloud_models import resolve_model_alias, valid_model_names


def test_friendly_aliases_map_to_litellm_names():
    assert resolve_model_alias("kimi") == "kimi-k3"
    assert resolve_model_alias("glm") == "glm-5.2"
    assert resolve_model_alias("gemini") == "gemini-pro"
    assert resolve_model_alias("qwen") == "qwen-plus"


def test_raw_litellm_aliases_pass_through():
    for a in ("glm-5.2", "gemini-pro", "qwen-plus",
              "local-orchestrator", "local-specialist"):
        assert resolve_model_alias(a) == a


def test_case_and_separator_tolerant():
    assert resolve_model_alias("Kimi-K3") == "kimi-k3"
    assert resolve_model_alias("GLM") == "glm-5.2"
    assert resolve_model_alias("Gemini-Pro") == "gemini-pro"
    assert resolve_model_alias("qwen_plus") == "qwen-plus"
    assert resolve_model_alias("LOCAL_SPECIALIST") == "local-specialist"


def test_unknown_and_empty_return_none():
    for bad in ("gpt-4", "banana", "haiku", "qwen-coder", "", None):
        assert resolve_model_alias(bad) is None


def test_valid_names_includes_both_forms():
    names = valid_model_names()
    assert "glm" in names and "glm-5.2" in names        # friendly + raw
    assert "local-specialist" in names
    # exactly the friendly keys + litellm aliases, no dupes
    assert len(names) == len(set(names))


def _load_yaml(rel):
    from pathlib import Path

    import yaml
    return yaml.safe_load((Path(__file__).resolve().parent.parent / rel).read_text())


def _litellm_names():
    return {m["model_name"] for m in _load_yaml("config/litellm.yaml")["model_list"]}


def test_static_alias_set_matches_litellm():
    from tools.llm.cloud_models import _DEFAULT_MODEL_MAP as _MODEL_MAP
    aliases = set(_MODEL_MAP.values()) | {"local-orchestrator", "local-specialist"}
    missing = aliases - _litellm_names()
    assert not missing, f"aliases cloud_models accepts but LiteLLM can't route: {missing}"


def test_every_litellm_model_has_a_cost_row():
    costs = set(_load_yaml("config/runtime.yaml")["costs"])
    names = _litellm_names()
    assert not (names - costs), f"no costs row (bills silent $0): {names - costs}"
    assert not (costs - names), f"orphan costs rows: {costs - names}"


def test_local_ids_match_default_preset_served_ids():
    by_alias = {m["model_name"]: m["litellm_params"]["model"]
                for m in _load_yaml("config/litellm.yaml")["model_list"]}
    presets = _load_yaml("config/runtime.yaml")["models"]["presets"]
    default_on_alias = {}
    for p in presets.values():
        if p.get("alias") and p.get("served_id"):
            default_on_alias.setdefault(p["alias"], p["served_id"])
    for alias, sid in default_on_alias.items():
        assert by_alias.get(alias) == f"openai/{sid}", (
            f"{alias}: litellm id {by_alias.get(alias)!r} != default preset served id "
            f"'openai/{sid}'")
