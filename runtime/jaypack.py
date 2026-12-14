"""jaypack — export/import of Studio artifacts as shareable `.jaypack` bundles.

A .jaypack is a small zip:

    jaypack.yaml      # {kind, name, version, description, author, files: [...]}
    payload/...       # the artifact's natural files, relative shape preserved:
                      #   skill     payload/<name>/SKILL.md (+resources)
                      #   chain     payload/<name>.yaml
                      #   connector payload/<name>.yaml
                      #   tool      payload/<ns>/<verb>.py
                      #   eval      payload/<id>.yaml
                      #   plugin    payload/<name>/plugin.yaml (+tools/, ui/, …)
                      #   preset    payload/<name>.yaml (the preset DB record,
                      #             incl. the conf launch text — model paths are
                      #             machine-specific; adjust after import)

Skills and chains may be exported from EITHER the builtin or the custom layer
(custom first — that's how sharing a tweaked builtin starts); eval cases too
(builtin seeds live in <repo>/evals); tools and
connectors only exist in the custom area. Plugins export from the installed
layer first, then builtin. Presets export from presets.db (Roots.presets_db).
Installs always land in the custom
area (JAYNET_DATA/custom) — plugins in JAYNET_DATA/plugins — created lazily here;
presets install back into presets.db (upsert, never a slot change).
A plugin pack carries executable Python: the trust model is the same as the
"tool" kind and manual drop-in — only install code you audited.

Guards: kind whitelist, name regex (shared with chains), 5 MB compressed and
20 MB uncompressed size caps, zip-slip rejection (every member must stay under
the target dir), the expected primary file must be present, and installs
refuse to clobber an existing artifact unless overwrite=True. A plugin pack's
inner plugin.yaml must additionally parse as a mapping and (when it names the
plugin) match the pack name — otherwise install fails at upload time instead
of surfacing as "unavailable" after a restart.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass
from pathlib import Path

import yaml

from tools.chain.engine import _NAME_OK

_MAX_BYTES = 5 * 1024 * 1024          # compressed cap
_MAX_UNCOMPRESSED = 20 * 1024 * 1024  # uncompressed payload cap (zip-bomb guard)
KINDS = ("skill", "chain", "connector", "tool", "eval", "plugin", "preset")
_MANIFEST = "jaypack.yaml"
_PAYLOAD = "payload/"

# Fields a preset pack carries (the DB record minus the materialized-conf
# cache path and the machine-specific source_path — the conf text itself is
# the launch config and travels with the pack).
_PRESET_FIELDS = ("name", "role", "alias", "port", "gpu", "served_id",
                  "vram_gib", "strengths", "binary", "remote_host", "backend",
                  "caps", "api_key_env", "measured", "conf")


class JaypackError(Exception):
    """User-actionable pack failure (bad kind/name, malformed zip, guards)."""


@dataclass
class Roots:
    """Filesystem roots a pack is built against / installed into. Tests point
    these at tmp_path; production uses default_roots() (runtime.paths).
    presets_db is the preset store's SQLite path (kind 'preset' only)."""
    skills_builtin: Path
    skills_custom: Path
    chains_builtin: Path
    chains_custom: Path
    conn_custom: Path
    tools_custom: Path
    evals_builtin: Path
    evals_custom: Path
    plugins_builtin: Path
    plugins_installed: Path
    presets_db: str = ""


def default_roots() -> Roots:
    from runtime import paths, preset_store
    from tools.chain.engine import chains_dir
    return Roots(
        skills_builtin=paths.SKILLS_DIR,
        skills_custom=paths.CUSTOM_SKILLS_DIR,
        chains_builtin=chains_dir({}),
        chains_custom=paths.CUSTOM_CHAINS_DIR,
        conn_custom=paths.CUSTOM_CONN_DIR,
        tools_custom=paths.CUSTOM_TOOLS_DIR,
        evals_builtin=paths.HOME / "evals",
        evals_custom=paths.CUSTOM_EVALS_DIR,
        plugins_builtin=paths.PLUGINS_BUILTIN_DIR,
        plugins_installed=paths.PLUGINS_DIR,
        presets_db=preset_store.db_path_for(None),
    )


def _check(kind: str, name: str) -> None:
    if kind not in KINDS:
        raise JaypackError(f"invalid kind '{kind}' (one of {', '.join(KINDS)})")
    if not _NAME_OK.match(name or ""):
        raise JaypackError(f"invalid {kind} name '{name}' "
                           f"(letters, digits, dash, underscore)")


def _payload_files(kind: str, name: str, roots: Roots) -> dict[str, bytes]:
    """Collect {payload-relative path: content} for an export, custom first."""
    if kind == "skill":
        src = roots.skills_custom / name
        if not src.is_dir():
            src = roots.skills_builtin / name
        if not src.is_dir():
            raise JaypackError(f"no skill '{name}' in {roots.skills_custom} "
                               f"or {roots.skills_builtin}")
        return {f"{name}/{p.relative_to(src).as_posix()}": p.read_bytes()
                for p in sorted(src.rglob("*")) if p.is_file()}
    if kind == "chain":
        for base in (roots.chains_custom, roots.chains_builtin):
            f = base / f"{name}.yaml"
            if f.is_file():
                return {f"{name}.yaml": f.read_bytes()}
        raise JaypackError(f"no chain '{name}' in {roots.chains_custom} "
                           f"or {roots.chains_builtin}")
    if kind == "connector":
        src = roots.conn_custom / name
        if src.is_dir():
            # Package shape (<id>/connector.yaml + README.md …): the whole
            # dir — state never lives there, so a pack is shareable as-is.
            return {f"{name}/{p.relative_to(src).as_posix()}": p.read_bytes()
                    for p in sorted(src.rglob("*")) if p.is_file()
                    and "__pycache__" not in p.parts}
        f = roots.conn_custom / f"{name}.yaml"
        if not f.is_file():
            raise JaypackError(f"no connector '{name}' in {roots.conn_custom}")
        return {f"{name}.yaml": f.read_bytes()}
    if kind == "eval":
        for base in (roots.evals_custom, roots.evals_builtin):
            f = base / f"{name}.yaml"
            if f.is_file():
                return {f"{name}.yaml": f.read_bytes()}
        raise JaypackError(f"no eval case '{name}' in {roots.evals_custom} "
                           f"or {roots.evals_builtin}")
    if kind == "plugin":
        src = roots.plugins_installed / name
        if not src.is_dir():
            src = roots.plugins_builtin / name
        if not src.is_dir():
            raise JaypackError(f"no plugin '{name}' in {roots.plugins_installed} "
                               f"or {roots.plugins_builtin}")
        return {f"{name}/{p.relative_to(src).as_posix()}": p.read_bytes()
                for p in sorted(src.rglob("*")) if p.is_file()
                and "__pycache__" not in p.parts}
    if kind == "preset":
        from runtime import preset_store
        rec = preset_store.PresetStore(
            roots.presets_db or preset_store.db_path_for(None)).get(name)
        if not rec:
            raise JaypackError(f"no preset '{name}' in the preset store")
        doc = {k: rec.get(k) for k in _PRESET_FIELDS if rec.get(k) not in (None, "")}
        doc["name"] = name
        return {f"{name}.yaml": yaml.safe_dump(doc, sort_keys=False)
                .encode("utf-8")}
    # tool: one .py, relative shape <ns>/<verb>.py preserved
    matches = sorted(roots.tools_custom.rglob(f"{name}.py")) \
        if roots.tools_custom.is_dir() else []
    if len(matches) != 1:
        raise JaypackError(f"expected exactly one custom tool '{name}.py' under "
                           f"{roots.tools_custom}, found {len(matches)}")
    f = matches[0]
    return {f.relative_to(roots.tools_custom).as_posix(): f.read_bytes()}


def build_pack(kind: str, name: str, roots: Roots | None = None, *,
               version: str = "1.0", description: str = "",
               author: str = "") -> bytes:
    """Zip the named artifact into .jaypack bytes."""
    roots = roots or default_roots()
    _check(kind, name)
    files = _payload_files(kind, name, roots)
    manifest = {"kind": kind, "name": name, "version": str(version),
                "description": str(description), "author": str(author),
                "files": sorted(files)}
    if kind == "skill":
        # A shape-tagged skill is a procedure — carry the tag in the manifest
        # so inspect/import on the other side shows the procedure trust line.
        from runtime.skills import _parse_frontmatter
        md = files.get(f"{name}/SKILL.md")
        if md:
            meta, _body = _parse_frontmatter(
                md.decode("utf-8", errors="replace"))
            shape = str(meta.get("shape") or "").strip()
            if shape:
                manifest["shape"] = shape
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(_MANIFEST, yaml.safe_dump(manifest))
        for rel, content in files.items():
            z.writestr(_PAYLOAD + rel, content)
    return buf.getvalue()


def _read_limited(z: zipfile.ZipFile, name: str, limit: int) -> bytes:
    with z.open(name) as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise JaypackError(f"{name} expands past its {limit}-byte cap")
    return data


def _check_expanded(z: zipfile.ZipFile, members: list[str]) -> None:
    total = 0
    try:
        for m in members:
            with z.open(m) as f:
                while chunk := f.read(1024 * 1024):
                    total += len(chunk)
                    if total > _MAX_UNCOMPRESSED:
                        raise JaypackError(
                            f"pack payload expands past {_MAX_UNCOMPRESSED} bytes uncompressed")
    except (OSError, zipfile.BadZipFile) as e:
        raise JaypackError(f"could not decompress pack payload: {e}") from e


def _primary_ok(kind: str, name: str, rels: set[str]) -> bool:
    if kind == "skill":
        return f"{name}/SKILL.md" in rels
    if kind == "plugin":
        return f"{name}/plugin.yaml" in rels
    if kind == "connector":
        return f"{name}.yaml" in rels or f"{name}/connector.yaml" in rels
    if kind in ("chain", "eval", "preset"):
        return f"{name}.yaml" in rels
    return len(rels) == 1 and all(r.endswith(".py") for r in rels)


def _check_scope(kind: str, name: str, rels: set[str]) -> None:
    if kind in ("skill", "plugin"):
        scoped = all(r.startswith(f"{name}/") for r in rels)
    elif kind == "connector":
        scoped = rels == {f"{name}.yaml"} or all(r.startswith(f"{name}/") for r in rels)
    elif kind == "tool":
        scoped = len(rels) == 1 and all(Path(r).name == f"{name}.py" for r in rels)
    else:
        scoped = rels == {f"{name}.yaml"}
    if not scoped:
        raise JaypackError(f"pack contains payload outside {kind} {name!r}")


def _load(data: bytes) -> tuple[zipfile.ZipFile, dict]:
    """Open a pack and apply every guard that doesn't touch the filesystem."""
    if len(data) > _MAX_BYTES:
        raise JaypackError(f"pack is {len(data)} bytes (max {_MAX_BYTES})")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise JaypackError(f"not a zip file: {e}") from e
    names = z.namelist()
    if _MANIFEST not in names:
        raise JaypackError(f"pack has no {_MANIFEST}")
    try:
        manifest = yaml.safe_load(_read_limited(z, _MANIFEST, 1024 * 1024).decode("utf-8"))
    except yaml.YAMLError as e:
        raise JaypackError(f"bad {_MANIFEST}: {e}") from e
    if not isinstance(manifest, dict):
        raise JaypackError(f"{_MANIFEST} must be a mapping")
    _check(str(manifest.get("kind") or ""), str(manifest.get("name") or ""))
    members = [n for n in names if n.startswith(_PAYLOAD) and not n.endswith("/")]
    # Zip-bomb guard: the compressed cap above says nothing about expansion and
    # members are read fully into memory on install, so cap the declared
    # uncompressed payload total too.
    if sum(z.getinfo(m).file_size for m in members) > _MAX_UNCOMPRESSED:
        raise JaypackError(f"pack payload expands past {_MAX_UNCOMPRESSED} "
                           f"bytes uncompressed")
    # Headers are attacker-controlled. Actually decompress every member with a
    # running byte counter before any filesystem write or full z.read().
    _check_expanded(z, members)
    if any(n != _MANIFEST and not n.startswith(_PAYLOAD) for n in names):
        raise JaypackError("pack contains files outside payload/")
    for m in members:
        rel = m[len(_PAYLOAD):]
        p = Path(rel)
        if p.is_absolute() or ".." in p.parts:
            raise JaypackError(f"unsafe path in pack: {m}")
    kind, name = manifest["kind"], manifest["name"]
    rels = {m[len(_PAYLOAD):] for m in members}
    ok = _primary_ok(kind, name, rels)
    if not members or not ok:
        raise JaypackError(f"pack payload is missing the expected {kind} file")
    _check_scope(kind, name, rels)
    if kind == "plugin":
        # A malformed inner plugin.yaml would install fine and only surface
        # as "unavailable" after a restart — catch it at install time. Boot
        # treats name as optional (falls back to the dir name), but when it
        # IS present it must match the pack name, or the plugin would scan
        # under a different name than it was installed as.
        try:
            inner = yaml.safe_load(z.read(f"{_PAYLOAD}{name}/plugin.yaml")) or {}
        except yaml.YAMLError as e:
            raise JaypackError(f"plugin.yaml in pack is not valid YAML: {e}")
        if not isinstance(inner, dict):
            raise JaypackError("plugin.yaml in pack is not a mapping")
        if inner.get("name") is not None and str(inner["name"]) != name:
            raise JaypackError(
                f"plugin.yaml name '{inner['name']}' does not match "
                f"pack name '{name}'")
    if kind == "preset":
        # Same fail-at-upload reasoning as plugin.yaml: a malformed record
        # would import fine and only surface as a broken preset at launch.
        try:
            inner = yaml.safe_load(z.read(f"{_PAYLOAD}{name}.yaml")) or {}
        except yaml.YAMLError as e:
            raise JaypackError(f"preset yaml in pack is not valid YAML: {e}")
        if not isinstance(inner, dict):
            raise JaypackError("preset yaml in pack is not a mapping")
        if inner.get("name") is not None and str(inner["name"]) != name:
            raise JaypackError(
                f"preset name '{inner['name']}' does not match "
                f"pack name '{name}'")
    return z, manifest


def inspect_pack(data: bytes) -> dict:
    """Validate a pack and return its manifest {kind, name, version, ...}.
    Skill packs carrying a `shape:` frontmatter tag are PROCEDURES — the
    manifest gains a `shape` key so the import UI can show the procedure
    trust line (auto-loads at run start on matching requests — review the
    checkpoints before installing)."""
    z, manifest = _load(data)
    if manifest.get("kind") == "skill":
        try:
            text = z.read(
                f"{_PAYLOAD}{manifest['name']}/SKILL.md").decode(
                    "utf-8", errors="replace")
            from runtime.skills import _parse_frontmatter
            meta, _body = _parse_frontmatter(text)
            shape = str(meta.get("shape") or "").strip()
            if shape:
                manifest["shape"] = shape
        except (KeyError, UnicodeError):
            pass   # presence of SKILL.md is already guaranteed by _load
    z.close()
    return manifest


def _target_base(kind: str, roots: Roots) -> Path:
    return {"skill": roots.skills_custom, "chain": roots.chains_custom,
            "connector": roots.conn_custom, "tool": roots.tools_custom,
            "eval": roots.evals_custom,
            "plugin": roots.plugins_installed}[kind]


def install_pack(data: bytes, overwrite: bool = False,
                 roots: Roots | None = None) -> dict:
    """Install a pack into the custom area (presets: back into presets.db).
    Raises FileExistsError when the target already exists and overwrite is
    False."""
    roots = roots or default_roots()
    z, manifest = _load(data)
    kind, name = manifest["kind"], manifest["name"]
    if kind == "preset":
        from runtime import preset_store
        store = preset_store.PresetStore(
            roots.presets_db or preset_store.db_path_for(None))
        exists = store.get(name)
        if exists and not overwrite:
            z.close()
            raise FileExistsError(
                f"preset '{name}' already exists — pass overwrite=True "
                "to replace it")
        rec = yaml.safe_load(z.read(f"{_PAYLOAD}{name}.yaml")) or {}
        z.close()
        conf = str(rec.pop("conf", "") or "")
        rec.pop("name", None)
        conf = preset_store.portable_conf(conf)
        try:
            store.upsert(name, rec, conf=conf, create=not exists)
            store.get(name)                  # refresh the materialized .conf
        except ValueError as e:
            raise JaypackError(f"invalid preset record: {e}") from e
        return {"installed": name, "path": store.db_path}
    base = _target_base(kind, roots).resolve()
    members = [n for n in z.namelist()
               if n.startswith(_PAYLOAD) and not n.endswith("/")]
    targets: list[tuple[str, Path]] = []
    for m in members:
        rel = m[len(_PAYLOAD):]
        dest = (base / rel).resolve()
        if dest != base and base not in dest.parents:   # zip-slip backstop
            raise JaypackError(f"unsafe path in pack: {m}")
        targets.append((m, dest))
    if not overwrite:
        existing = [str(d) for _, d in targets if d.exists()]
        if existing:
            z.close()
            raise FileExistsError(
                f"{kind} '{name}' already exists at {existing[0]} "
                f"— pass overwrite=True to replace it")
    for m, dest in targets:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(z.read(m))
    z.close()
    if kind in ("skill", "plugin"):
        installed_path = base / name
    elif kind == "connector" and (base / name).is_dir():
        installed_path = base / name                # package shape
    elif kind in ("chain", "connector", "eval"):
        installed_path = base / f"{name}.yaml"
    else:
        installed_path = targets[0][1]
    return {"installed": name, "path": str(installed_path)}
