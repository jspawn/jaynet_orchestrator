"""Skills — `skill.load` / `skill.list`.

Skills are packaged playbooks on disk (see runtime/skills.py). Their catalog
(name + when-to-use) is already injected into the system prompt; these tools let
the model pull a skill's full instructions — and the paths of any bundled files —
into the conversation on demand, then act on them with their normal tools.

Not private (skill bodies are local instructions, not user data) and not
confirmation-gated (loading instructions is harmless; any action the skill then
suggests goes through that action's own tool, with its own gating).
"""

from __future__ import annotations

from runtime import paths
from runtime.skills import discover_skills_layered_cached, load_skill
from runtime.tool_base import Tool, ToolContext, ToolResult


def _skills_dir(ctx: ToolContext) -> str:
    sk = (ctx.config.get("skills", {}) or {})
    return sk.get("dir", str(paths.SKILLS_DIR))


class SkillLoad(Tool):
    name = "skill.load"
    read_only = True
    description = (
        "Load a skill's full instructions (and the absolute paths of any bundled "
        "files, e.g. helper scripts) by name. Call this when a task matches one of "
        "the skills listed under 'Available skills'. Then follow the returned "
        "instructions using your normal tools."
    )
    parameters = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The skill name to load."},
        },
        "required": ["name"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        # Accept `skill` as an alias for `name` (models occasionally call
        # skill.load(skill="image") and previously got "no such skill: ''").
        name = (args.get("name") or args.get("skill") or "").strip()
        user_dir = paths.user_skills_dir(getattr(ctx, "owner", None))
        if not name:
            available = ", ".join(discover_skills_layered_cached(
                _skills_dir(ctx), paths.CUSTOM_SKILLS_DIR,
                user_dir=user_dir).keys()) or "(none)"
            return ToolResult(
                status="error", result=None,
                error=f"missing 'name' parameter — pass name='<skill>'. Available: {available}")
        if name in (getattr(ctx, "disabled_skills", None) or ()):
            return ToolResult(status="error", result=None,
                              error=f"skill {name!r} is not available in this run")
        payload = load_skill(_skills_dir(ctx), name,
                             custom_dir=paths.CUSTOM_SKILLS_DIR,
                             user_dir=user_dir)
        if payload is None:
            available = ", ".join(discover_skills_layered_cached(
                _skills_dir(ctx), paths.CUSTOM_SKILLS_DIR,
                user_dir=user_dir).keys()) or "(none)"
            return ToolResult(status="error", result=None,
                              error=f"no such skill: {name!r}. Available: {available}")
        addition = (getattr(ctx, "skill_additions", None) or {}).get(name)
        if addition:
            payload = {**payload, "instructions": (
                str(payload["instructions"]).rstrip()
                + "\n\n— Experiment addition —\n" + str(addition).strip())}
        return ToolResult(status="ok", result=payload)


class SkillList(Tool):
    name = "skill.list"
    read_only = True
    description = ("List the available skills with their descriptions. (The same "
                   "catalog is already in your system prompt; use this only if you "
                   "need to re-check what's available.)")
    parameters = {"type": "object", "properties": {}}

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        user_dir = paths.user_skills_dir(getattr(ctx, "owner", None))
        skills = discover_skills_layered_cached(
            _skills_dir(ctx), paths.CUSTOM_SKILLS_DIR, user_dir=user_dir)
        hidden = getattr(ctx, "disabled_skills", None) or ()
        return ToolResult(status="ok", result={"skills": [
            {"name": s["name"], "description": s["description"],
             "origin": s.get("origin", "builtin"),
             "resources": s["resources"]}
            for s in skills.values() if s["name"] not in hidden
        ]})
