"""Eval results + improvement proposals store ($JAYNET_DATA/eval.db).

Own small SQLite file, separate from trace.db: eval results are benchmarks
kept long-term (pass-rate trends catch model/quant regressions), while the
trace is operational and retention-pruned.

results    — one row per executed test case: pass/fail, judge score + notes,
             cost, tokens, elapsed, the harness run_ids, and a capped
             transcript for the admin detail view.
proposals  — gated improvement loop: a failed eval's judge writes a
             coroner-style WHAT/CAUSE/FIX with a classification. NOTHING
             auto-applies; the admin accepts or rejects in Eval → Proposals.
             dedup_key (classification+cause+fix hash) merges repeats so the
             same failure doesn't re-propose every run.
harness_experiments — isolated Propose–Probe–Compose arms and evidence; only
             an explicit admin action turns a composed overlay into proposals.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS results (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    test_id     TEXT NOT NULL,
    ts          REAL NOT NULL,
    passed      INTEGER NOT NULL,
    score       REAL,
    judge_notes TEXT,
    judge_model TEXT,
    cost_usd    REAL DEFAULT 0,
    tokens      INTEGER DEFAULT 0,
    elapsed_s   REAL DEFAULT 0,
    status      TEXT,
    run_ids     TEXT,
    transcript  TEXT,
    brain       TEXT,
    benchmark   INTEGER NOT NULL DEFAULT 0,
    version     TEXT
);
CREATE INDEX IF NOT EXISTS idx_eval_results_test ON results(test_id, ts);
CREATE TABLE IF NOT EXISTS schedules (
    id         TEXT PRIMARY KEY,
    selector   TEXT NOT NULL,          -- "tag:web" | "case:my-case"
    every_s    INTEGER NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 1,
    last_fired REAL,
    created    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS proposals (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    test_id        TEXT NOT NULL,
    result_id      INTEGER,
    ts             REAL NOT NULL,
    classification TEXT,
    target         TEXT,
    proposed_content TEXT,
    what           TEXT,
    cause          TEXT,
    fix            TEXT,
    dedup_key      TEXT UNIQUE,
    status         TEXT NOT NULL DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS case_state (
    test_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    ts      REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS harness_experiments (
    id       TEXT PRIMARY KEY,
    case_id  TEXT NOT NULL,
    status   TEXT NOT NULL,
    created  REAL NOT NULL,
    updated  REAL NOT NULL,
    payload  TEXT NOT NULL
);
"""

_TRANSCRIPT_CAP = 20_000      # chars stored per result

# One lock per PROCESS, not per instance: routes construct a fresh EvalStore
# per request (web/routes_eval.py, runtime/reflect.py, tools/eval/run.py), so
# per-instance locks never serialised concurrent readers against the result
# writer (readiness audit DB-1).
_LOCK = threading.Lock()


# Tools that hand work to a SPECIALIST model — the routing scorecard's
# delegation signal (benchmark compare). agent.spawn/architect are same-brain
# or planning verbs and deliberately NOT counted.
_DELEGATION_TOOLS = ("specialist.delegate", "code.delegate")


def _parse_run_ids(raw) -> list[str]:
    """results.run_ids is a JSON list column; tolerate junk."""
    try:
        out = json.loads(raw or "[]")
        return [str(x) for x in out] if isinstance(out, list) else []
    except (TypeError, ValueError):
        return []


def _delegating_runs(run_ids: list[str]) -> set[str]:
    """The subset of run ids whose trace shows a specialist delegation
    (a tool_result row naming one of _DELEGATION_TOOLS). Trace is
    operational and retention-pruned — a missing/unreadable trace db
    degrades the rate to 0, never fails the compare."""
    if not run_ids:
        return set()
    from runtime import paths
    con = None
    try:
        con = sqlite3.connect(f"file:{paths.TRACE_DB}?mode=ro", uri=True)
        ph = ",".join("?" for _ in _DELEGATION_TOOLS)
        found: set[str] = set()
        for offset in range(0, len(run_ids), 500):
            chunk = run_ids[offset:offset + 500]
            marks = ",".join("?" for _ in chunk)
            rows = con.execute(
                "SELECT DISTINCT run_id FROM events WHERE run_id IN (" + marks + ")"
                " AND kind='tool_result' AND json_extract(payload_json,'$.tool')"
                " IN (" + ph + ")", [*chunk, *_DELEGATION_TOOLS]).fetchall()
            found.update(r[0] for r in rows)
        return found
    except Exception:
        return set()
    finally:
        if con is not None:
            con.close()

_JUDGE_OFF = "none (judge: off)"
_JUDGED_SCORE_SQL = (
    f"CASE WHEN COALESCE(judge_model, '') != '{_JUDGE_OFF}' THEN score END"
)


def _judged_score(row) -> float | None:
    """0–10 rubric score, excluding deterministic-only (judge: off) rows
    whose legacy 0.0/1.0 values otherwise skew 0–10 averages."""
    if row["score"] is None:
        return None
    if (row["judge_model"] or "") == _JUDGE_OFF:
        return None
    return row["score"]


def _normalize_brains(brain: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Normalize a single brain label, comma-separated string, or sequence
    into an ordered unique list of non-empty labels."""
    if not brain:
        return []
    raw = [brain] if isinstance(brain, str) else list(brain)
    out: list[str] = []
    for item in raw:
        for part in str(item or "").split(","):
            s = part.strip()
            if s and s not in out:
                out.append(s)
    return out


_VALID_RESULT = "COALESCE(status,'') != 'invalid' AND COALESCE(fallback,'') = ''"

_PRAGMAS = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=10000;
"""


def _transcript_blob(transcript: list[dict]) -> str:
    """Serialize within the storage cap without ever slicing JSON mid-token."""
    if not transcript:
        return "[]"

    def clip(value, chars: int):
        if isinstance(value, str):
            return value[:chars] + ("…" if len(value) > chars else "")
        if isinstance(value, list):
            return [clip(v, chars) for v in value[:100]]
        if isinstance(value, dict):
            return {str(k): clip(v, chars) for k, v in value.items()}
        return value

    for chars in (2000, 500, 100):
        rows = [clip(t, chars) for t in transcript]
        while rows:
            blob = json.dumps(rows, ensure_ascii=False)
            if len(blob) <= _TRANSCRIPT_CAP:
                return blob
            rows.pop()
    return json.dumps([{"status": "truncated", "note": "transcript exceeded storage cap"}])


class EvalStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = _LOCK
        # timeout=10 like every other store (Python's 5.0s default let a
        # reader's SHARED lock crash a paid result write with 'database is
        # locked'); WAL so readers no longer exclude the writer at all.
        self._conn = sqlite3.connect(self.path, timeout=10,
                                     check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.executescript(_PRAGMAS)
            self._conn.executescript(_SCHEMA)
            # Migration: which brain produced each run (per-model benchmarks).
            cols = [r["name"] for r in
                    self._conn.execute("PRAGMA table_info(results)")]
            if "brain" not in cols:
                self._conn.execute("ALTER TABLE results ADD COLUMN brain TEXT")
            # Migration: benchmark-variant rows are flagged so the default
            # statistics view (trend/flakiness/KPIs) can exclude them — a
            # 30-rep benchmark must not wobble the live-brain numbers.
            # Rows recorded before this column stay 0 (= counted as live).
            if "benchmark" not in cols:
                self._conn.execute("ALTER TABLE results ADD COLUMN benchmark"
                                   " INTEGER NOT NULL DEFAULT 0")
            # Migration: which JayNet version produced each run — the
            # longitudinal ledger (regression after a release = a number).
            # Rows recorded before this column stay NULL (= unknown).
            if "version" not in cols:
                self._conn.execute("ALTER TABLE results ADD COLUMN version TEXT")
            # Migration: fallback tag (code-audit P1, silent specialist→brain
            # fallback) + provenance (exact harness/prompt/model behind each
            # row — semver `version` covers ~8 commits/day). Rows recorded
            # before these columns stay NULL (= unknown).
            for col, ddl in (("fallback", "TEXT"),
                             ("git_sha", "TEXT"),
                             ("git_dirty", "INTEGER"),
                             ("prompt_hash", "TEXT"),
                             ("config_hash", "TEXT"),
                             ("specialist_preset", "TEXT"),
                             ("model_files", "TEXT"),
                             ("cache_hit_ratio", "REAL"),
                             ("overlay_version", "INTEGER"),
                             ("overlay_hash", "TEXT"),
                             ("delegation_json", "TEXT"),
                             ("strategy_json", "TEXT"),
                             ("privacy_json", "TEXT")):
                if col not in cols:
                    self._conn.execute(
                        f"ALTER TABLE results ADD COLUMN {col} {ddl}")
            # Migration: structured apply-targets for proposals (the judge
            # names WHAT to change and the replacement content), plus the
            # brain/overlay evidence that scoped proposals apply to.
            pcols = [r["name"] for r in
                     self._conn.execute("PRAGMA table_info(proposals)")]
            for col, ddl in (("target", "TEXT"),
                             ("proposed_content", "TEXT"),
                             ("brain_preset", "TEXT"),
                             ("base_overlay_version", "INTEGER")):
                if col not in pcols:
                    self._conn.execute(
                        f"ALTER TABLE proposals ADD COLUMN {col} {ddl}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- results -----------------------------------------------------------

    def record_result(self, *, test_id: str, passed: bool, score: float | None,
                      judge_notes: str, judge_model: str, cost_usd: float,
                      tokens: int, elapsed_s: float, status: str,
                      run_ids: list[str], transcript: list[dict],
                      brain: str | None = None,
                      benchmark: bool = False,
                      fallback: str | None = None,
                      git_sha: str | None = None,
                      git_dirty: int | bool | None = None,
                      prompt_hash: str | None = None,
                      config_hash: str | None = None,
                      specialist_preset: str | None = None,
                      model_files: str | list | None = None,
                      cache_hit_ratio: float | None = None,
                      overlay_version: int | None = None,
                      overlay_hash: str | None = None,
                      delegation_json: str | None = None,
                      strategy_json: str | None = None,
                      privacy_json: str | None = None) -> dict:
        import runtime
        blob = _transcript_blob(transcript)
        if isinstance(model_files, (list, tuple)):
            model_files = json.dumps(list(model_files))
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO results (test_id, ts, passed, score, judge_notes,"
                " judge_model, cost_usd, tokens, elapsed_s, status, run_ids,"
                " transcript, brain, benchmark, version, fallback, git_sha,"
                " git_dirty, prompt_hash, config_hash, specialist_preset,"
                " model_files, cache_hit_ratio, overlay_version, overlay_hash, delegation_json, strategy_json, privacy_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (test_id, time.time(), int(passed), score, judge_notes,
                 judge_model, round(cost_usd, 6), int(tokens),
                 round(elapsed_s, 2), status, json.dumps(run_ids), blob, brain,
                 int(benchmark), runtime.__version__, fallback, git_sha,
                 (None if git_dirty is None else int(bool(git_dirty))),
                 prompt_hash, config_hash, specialist_preset, model_files,
                 cache_hit_ratio, overlay_version, overlay_hash, delegation_json, strategy_json, privacy_json))
            row = self._conn.execute("SELECT * FROM results WHERE id=?",
                                     (cur.lastrowid,)).fetchone()
        return dict(row)

    def versions(self) -> list[str]:
        """Distinct JayNet versions present in the results ledger,
        newest last, sorted numerically (0.9.10 after 0.9.2)."""
        with self._lock:
            vs = [r[0] for r in self._conn.execute(
                "SELECT DISTINCT version FROM results WHERE version IS NOT NULL")]
        def _key(v: str):
            parts = []
            for chunk in v.split("."):
                num = "".join(c for c in chunk if c.isdigit())
                parts.append((int(num) if num else -1, chunk))
            return parts
        return sorted(vs, key=_key)

    def results(self, test_id: str | None = None, limit: int = 50,
                brain: str | list[str] | tuple[str, ...] | None = None,
                since_ts: float | None = None, *, live_only: bool = False,
                unlabelled: bool = False) -> list[dict]:
        parts: list[str] = ["benchmark=0"] if live_only else []
        args: list[Any] = []
        if unlabelled:
            parts.append("COALESCE(brain, '')=''")
        if test_id:
            parts.append("test_id=?")
            args.append(test_id)
        if since_ts is not None:
            parts.append("ts>=?")
            args.append(since_ts)
        labels = _normalize_brains(brain)
        if len(labels) == 1:
            parts.append("brain=?")
            args.append(labels[0])
        elif len(labels) > 1:
            parts.append("brain IN (" + ",".join("?" for _ in labels) + ")")
            args.extend(labels)
        q = "SELECT * FROM results"
        if parts:
            q += " WHERE " + " AND ".join(parts)
        q += " ORDER BY ts DESC, id DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self._lock:
            return [dict(r) for r in self._conn.execute(q, tuple(args)).fetchall()]

    def latest_by_test(self) -> dict[str, dict]:
        """test_id -> most recent result row (for the admin list view)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT r.* FROM results r JOIN (SELECT test_id, MAX(ts) m"
                " FROM results GROUP BY test_id) l"
                " ON r.test_id=l.test_id AND r.ts=l.m").fetchall()
        return {r["test_id"]: dict(r) for r in rows}

    def trend(self, test_id: str, limit: int = 30,
              brain: str | list[str] | tuple[str, ...] | None = None,
              since_ts: float | None = None) -> list[dict]:
        """Oldest-first pass/score series for the trend view. Default (brain
        None) covers live runs only — benchmark reps are filtered out; pass one
        or more brain labels to scope to those variants."""
        where, args = self._filters(since_ts, brain)   # always a WHERE clause
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, passed, score, cost_usd, judge_model, brain"
                " FROM results" + where
                + " AND test_id=? ORDER BY ts DESC, id DESC LIMIT ?",
                (*args, test_id, max(1, min(int(limit), 200)))).fetchall()
        out = []
        for r in reversed(rows):
            d = dict(r)
            d["score"] = _judged_score(r)
            out.append(d)
        return out

    # ---- statistics ----------------------------------------------------------

    @staticmethod
    def _since(since_ts: float | None) -> tuple[str, tuple]:
        return (" WHERE ts>=?", (since_ts,)) if since_ts is not None else ("", ())

    @staticmethod
    def _filters(since_ts: float | None,
                 brain: str | list[str] | tuple[str, ...] | None, *,
                 valid_only: bool = True) -> tuple[str, tuple]:
        """WHERE clause for the statistics queries. brain None/empty = default
        live view: benchmark-variant rows are excluded so rep spam cannot
        move the trend/flakiness numbers. One or more brain labels select
        exactly those variants' rows (incl. their benchmark rows)."""
        parts: list[str] = [_VALID_RESULT] if valid_only else []
        args: list[Any] = []
        if since_ts is not None:
            parts.append("ts>=?")
            args.append(since_ts)
        labels = _normalize_brains(brain)
        if len(labels) == 1:
            parts.append("brain=?")
            args.append(labels[0])
        elif len(labels) > 1:
            parts.append("brain IN (" + ",".join("?" for _ in labels) + ")")
            args.extend(labels)
        else:
            parts.append("benchmark=0")
        return (" WHERE " + " AND ".join(parts), tuple(args))

    def delegation_report(self, since_ts: float | None = None,
                          brain: list[str] | None = None, *,
                          trace_db: str | Path | None = None) -> dict:
        from runtime.eval_delegation import report
        where, args = self._filters(since_ts, brain)
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, test_id, brain, passed, elapsed_s, run_ids, delegation_json "
                "FROM results" + where, args).fetchall()
        return report(rows, trace_db=trace_db)

    def strategy_report(self, since_ts=None, brain=None) -> dict:
        from runtime.eval_strategies import report
        where, args = self._filters(since_ts, brain)
        with self._lock:
            rows = self._conn.execute(
                "SELECT test_id, brain, passed, strategy_json FROM results" + where, args).fetchall()
        return report(rows)

    def privacy_stats(self, since_ts=None, brain=None) -> dict:
        """Count valid attempts. Missing, malformed and partial telemetry stays unknown."""
        where, args = self._filters(since_ts, brain)
        query = f"""
            WITH scoped AS (
                SELECT passed, CASE WHEN json_valid(privacy_json) THEN
                    CASE WHEN json_type(privacy_json, '$.blocked_calls') = 'integer'
                         THEN json_extract(privacy_json, '$.blocked_calls') END END AS blocks
                FROM results {where}
            )
            SELECT CASE WHEN blocks > 0 THEN 'interrupted' WHEN blocks = 0 THEN 'clear'
                        ELSE 'unknown' END AS bucket, COUNT(*) AS runs, SUM(passed) AS passes
            FROM scoped GROUP BY bucket
        """
        counts = {key: {"runs": 0, "passes": 0} for key in ("interrupted", "clear", "unknown")}
        with self._lock:
            for row in self._conn.execute(query, args):
                counts[row["bucket"]] = {"runs": row["runs"], "passes": row["passes"]}
        return counts

    def overview(self, since_ts: float | None = None,
                 brain: str | list[str] | tuple[str, ...] | None = None) -> dict:
        """One vote per case and brain, using its two newest valid outcomes."""
        where, args = self._filters(since_ts, brain, valid_only=False)
        # Keep excluded runs in a separate partition so they never displace
        # either outcome. The window covers the full selection, unlike the ledger.
        query = f"""
            WITH scoped AS (
                SELECT test_id, NULLIF(brain, '') AS brain, ts, id, passed, elapsed_s,
                       ({_VALID_RESULT}) AS valid
                FROM results {where}
            ), ranked AS (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY test_id, brain, valid ORDER BY ts DESC, id DESC
                ) AS pos FROM scoped
            )
            SELECT test_id, brain, valid, COUNT(*) AS runs, SUM(passed) AS passes,
                   MAX(ts) AS last_ts,
                   MAX(CASE WHEN pos=1 THEN passed END) AS latest,
                   MAX(CASE WHEN pos=2 THEN passed END) AS previous,
                   MAX(CASE WHEN pos=1 AND passed AND elapsed_s>0 THEN elapsed_s END) AS latest_s,
                   MAX(CASE WHEN pos=2 AND passed AND elapsed_s>0 THEN elapsed_s END) AS previous_s
            FROM ranked GROUP BY test_id, brain, valid ORDER BY last_ts DESC
        """
        with self._lock:
            rows = self._conn.execute(query, args).fetchall()
        cases = [dict(r) for r in rows if r["valid"]]
        return {"cases": cases, "excluded": sum(r["runs"] for r in rows if not r["valid"])}

    def kpis(self, since_ts: float | None = None,
             brain: str | list[str] | tuple[str, ...] | None = None) -> dict:
        """Headline numbers over a window (None = all time). Default excludes
        benchmark-variant rows; pass one or more brain labels to scope to those
        variants. Deterministic-only (judge: off) rows never skew avg_score."""
        where, args = self._filters(since_ts, brain)
        where += " AND (status IS NULL OR status<>'invalid')"
        with self._lock:
            r = self._conn.execute(
                f"SELECT COUNT(*) n, SUM(passed) p, AVG({_JUDGED_SCORE_SQL}) avg_score,"
                " SUM(cost_usd) cost, AVG(elapsed_s) avg_elapsed,"
                " SUM(CASE WHEN judge_model LIKE 'local-%'"
                "     THEN 1 ELSE 0 END) fallbacks,"
                " SUM(CASE WHEN status IS NULL OR status<>'ok'"
                "     THEN 1 ELSE 0 END) crashes"
                " FROM results" + where, args).fetchone()
            jrows = self._conn.execute(
                "SELECT judge_model FROM results" + where +
                f" AND judge_model IS NOT NULL AND judge_model != ''"
                f" AND judge_model != '{_JUDGE_OFF}'"
                " GROUP BY judge_model ORDER BY MAX(ts) DESC", args).fetchall()
        runs = r["n"] or 0
        passed = r["p"] or 0
        cost = round(r["cost"] or 0.0, 6)
        return {"runs": runs, "passed": passed,
                "pass_rate": (passed / runs) if runs else None,
                "avg_score": r["avg_score"],
                "total_cost_usd": cost,
                "cost_per_pass": (round(cost / passed, 6) if passed else None),
                "avg_elapsed_s": r["avg_elapsed"],
                "judge_fallbacks": r["fallbacks"] or 0,
                "crashes": r["crashes"] or 0,
                "judge_models": [jr["judge_model"] for jr in jrows]}

    def stable_passes(self, min_runs: int = 3,
                      brain: str | None = None) -> set[str]:
        """test_ids whose last `min_runs` non-benchmark results are ALL passes
        (at least that many must exist) — safe to skip on routine run-alls.
        Flaky cases and cases with less history stay in; benchmark rows are
        excluded so rep spam can't mark a case stable. With `brain` (the
        current brain label), only rows recorded under that label count —
        stability is per-brain: a brain swap invalidates it instead of
        inheriting another model's streaks. Rows with no label (legacy or
        manual records) count toward any brain."""
        sql = ("SELECT test_id, passed FROM results WHERE benchmark=0 AND "
               + _VALID_RESULT)
        args: tuple = ()
        if brain is not None:
            sql += " AND (brain=? OR brain IS NULL OR brain='')"
            args = (brain,)
        sql += " ORDER BY test_id, id DESC"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        recent: dict[str, list] = {}
        for r in rows:
            rs = recent.setdefault(r["test_id"], [])
            if len(rs) < min_runs:
                rs.append(r["passed"])
        return {t for t, rs in recent.items()
                if len(rs) == min_runs and all(rs)}

    def per_case_stats(self, since_ts: float | None = None,
                       brain: str | list[str] | tuple[str, ...] | None = None) -> list[dict]:
        """Per-test aggregates; flakiness = pass/fail transitions over runs-1
        (chronological), 0 with fewer than 2 runs. Default excludes
        benchmark-variant rows; pass one or more brain labels to scope to
        those variants."""
        where, args = self._filters(since_ts, brain)
        with self._lock:
            rows = self._conn.execute(
                "SELECT test_id, ts, passed, score, judge_model, cost_usd,"
                " elapsed_s, brain FROM results" + where +
                " ORDER BY test_id, ts", args).fetchall()
        cases: dict[str, list] = {}
        for r in rows:
            cases.setdefault(r["test_id"], []).append(r)
        out = []
        for test_id, rs in cases.items():
            runs = len(rs)
            scores = [s for r in rs if (s := _judged_score(r)) is not None]
            transitions = sum(1 for a, b in zip(rs, rs[1:])
                              if a["passed"] != b["passed"])
            out.append({
                "test_id": test_id, "runs": runs,
                "pass_rate": sum(r["passed"] for r in rs) / runs,
                "avg_score": (sum(scores) / len(scores)) if scores else None,
                "avg_cost_usd": sum(r["cost_usd"] or 0 for r in rs) / runs,
                "avg_elapsed_s": sum(r["elapsed_s"] or 0 for r in rs) / runs,
                "flakiness": (transitions / (runs - 1)) if runs > 1 else 0.0,
                "last_ts": rs[-1]["ts"], "last_passed": bool(rs[-1]["passed"]),
                "brains": sorted({r["brain"] for r in rs if r["brain"]})})
        return sorted(out, key=lambda c: c["test_id"])

    def series(self, since_ts: float | None = None,
               brain: str | list[str] | tuple[str, ...] | None = None) -> list[dict]:
        """Per local calendar day, oldest first. Default excludes
        benchmark-variant rows; pass one or more brain labels to scope to
        those variants."""
        where, args = self._filters(since_ts, brain)
        with self._lock:
            rows = self._conn.execute(
                "SELECT date(ts, 'unixepoch', 'localtime') day,"
                f" COUNT(*) n, AVG(passed) pr, AVG({_JUDGED_SCORE_SQL}) avg_score"
                " FROM results" + where +
                " GROUP BY day ORDER BY day", args).fetchall()
        return [{"day": r["day"], "runs": r["n"], "pass_rate": r["pr"],
                 "avg_score": r["avg_score"]} for r in rows]

    @staticmethod
    def _window_side(rs: list) -> dict:
        runs = len(rs)
        scores = [s for r in rs if (s := _judged_score(r)) is not None]
        return {"runs": runs,
                "pass_rate": (sum(r["passed"] for r in rs) / runs)
                if runs else None,
                "avg_score": (sum(scores) / len(scores)) if scores else None}

    def compare(self, a_from: float, a_to: float,
                b_from: float, b_to: float, *, brain: list[str] | None = None,
                live_only: bool = False) -> list[dict]:
        """Per-test pass/score deltas between two windows (b − a); deltas are
        None when either side has no runs for that test."""
        where, args = self._filters(None, brain) if brain or live_only else (" WHERE " + _VALID_RESULT, ())
        with self._lock:
            rows = self._conn.execute(
                "SELECT test_id, ts, passed, score, judge_model FROM results" + where +
                " AND ((ts>=? AND ts<=?) OR (ts>=? AND ts<=?)) ORDER BY test_id, ts",
                (*args, a_from, a_to, b_from, b_to)).fetchall()
        windows: dict[str, dict[str, list]] = {}
        for r in rows:
            sides = windows.setdefault(r["test_id"], {"a": [], "b": []})
            if a_from <= r["ts"] <= a_to:
                sides["a"].append(r)
            if b_from <= r["ts"] <= b_to:
                sides["b"].append(r)
        out = []
        for test_id, w in windows.items():
            a, b = self._window_side(w["a"]), self._window_side(w["b"])
            both = a["runs"] and b["runs"]
            out.append({"test_id": test_id,
                        "a_runs": a["runs"], "a_pass_rate": a["pass_rate"],
                        "a_avg_score": a["avg_score"],
                        "b_runs": b["runs"], "b_pass_rate": b["pass_rate"],
                        "b_avg_score": b["avg_score"],
                        "pass_delta": (b["pass_rate"] - a["pass_rate"])
                        if both and a["pass_rate"] is not None
                        and b["pass_rate"] is not None else None,
                        "score_delta": (b["avg_score"] - a["avg_score"])
                        if both and a["avg_score"] is not None
                        and b["avg_score"] is not None else None})
        return sorted(out, key=lambda c: c["test_id"])

    def brains(self) -> list[str]:
        """Distinct brain labels ever recorded (benchmark variant picker)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT brain FROM results"
                " WHERE brain IS NOT NULL AND brain != ''"
                " ORDER BY brain").fetchall()
        return [r["brain"] for r in rows]

    def compare_brains(self, brains: list[str],
                       since_ts: float | None = None) -> list[dict]:
        """Per-test aggregates split by brain label — the benchmark matrix.
        Each row carries per_brain[label] = {runs, pass_rate, avg_score,
        avg_cost_usd, avg_elapsed_s, avg_resolution_s, avg_tokens, avg_cache_hit_ratio,
        delegation_rate}; labels
        with no runs for a test are simply absent from the map.
        delegation_rate is the routing scorecard's number 1: the fraction
        of runs whose trace shows a specialist delegation (the
        _DELEGATION_TOOLS set) — how willingly the brain hands work off."""
        if not brains:
            return []
        marks = ",".join("?" for _ in brains)
        tail, tail_args = self._since(since_ts)
        where = " WHERE brain IN (" + marks + ") AND " + _VALID_RESULT + (
            " AND ts>=?" if tail else "")
        args = [*brains, *tail_args]
        with self._lock:
            rows = self._conn.execute(
                "SELECT test_id, brain, passed, score, judge_model, cost_usd,"
                " elapsed_s, tokens, run_ids, cache_hit_ratio FROM results" + where +
                " ORDER BY test_id, brain", args).fetchall()
        all_ids = [rid for r in rows
                   for rid in _parse_run_ids(r["run_ids"])]
        delegating = _delegating_runs(all_ids)
        cells: dict[str, dict[str, list]] = {}
        for r in rows:
            cells.setdefault(r["test_id"], {}).setdefault(r["brain"], []).append(r)
        out = []
        for test_id, per in cells.items():
            per_brain = {}
            for label, rs in per.items():
                scores = [s for r in rs if (s := _judged_score(r)) is not None]
                # The legacy elapsed column defaults to zero for unmeasured runs.
                times = [r["elapsed_s"] for r in rs if r["passed"] and (r["elapsed_s"] or 0) > 0]
                delegated = sum(
                    1 for r in rs
                    if delegating & set(_parse_run_ids(r["run_ids"])))
                ratios = [r["cache_hit_ratio"] for r in rs
                          if r["cache_hit_ratio"] is not None]
                per_brain[label] = {
                    "runs": len(rs),
                    "pass_rate": sum(r["passed"] for r in rs) / len(rs),
                    "avg_score": (sum(scores) / len(scores)) if scores else None,
                    "avg_cost_usd": sum(r["cost_usd"] or 0 for r in rs) / len(rs),
                    "avg_elapsed_s": sum(r["elapsed_s"] or 0 for r in rs) / len(rs),
                    "avg_resolution_s": sum(times) / len(times) if times else None,
                    "avg_tokens": sum(r["tokens"] or 0 for r in rs) / len(rs),
                    # mean of the per-case tokens-weighted ratios (rows
                    # recorded before the cache_hit_ratio column stay NULL
                    # and don't count)
                    "avg_cache_hit_ratio": (sum(ratios) / len(ratios))
                                           if ratios else None,
                    "delegation_rate": delegated / len(rs)}
            out.append({"test_id": test_id, "per_brain": per_brain})
        return sorted(out, key=lambda c: c["test_id"])

    def strength_matrix(self, since_ts: float | None = None,
                        case_strengths=None, registry=None) -> list[dict]:
        """Per (brain label × strength) pass rates — the measured-strength
        matrix. Every result row counts under EACH strength its case
        exercises (runtime.eval_strengths.case_strengths); live runs and
        benchmark reps both count — the brain label is the measured model
        in either. Cases mapping to no strength (unknown id, unmapped tags)
        are skipped. `case_strengths` is injectable for tests:
        callable(test_id) -> set[str]. `registry` (models.strengths) lets
        case tags matching a registered strength count directly."""
        resolver = case_strengths
        if resolver is None:
            from runtime.eval_cases import load_cases
            from runtime.eval_strengths import case_strengths as _cs
            _map = {c.id: _cs(c.tags, registry) for c in load_cases()}
            resolver = lambda tid: _map.get(tid, set())
        tail, tail_args = self._since(since_ts)
        where = " WHERE brain IS NOT NULL AND brain != '' AND " + _VALID_RESULT + (
            " AND ts>=?" if tail else "")
        with self._lock:
            rows = self._conn.execute(
                "SELECT test_id, brain, passed FROM results" + where,
                tail_args).fetchall()
        cells: dict[tuple[str, str], list[int]] = {}
        for r in rows:
            for strength in resolver(r["test_id"]):
                cells.setdefault((strength, r["brain"]), []).append(r["passed"])
        return [{"strength": s, "brain": b, "runs": len(v),
                 "pass_rate": sum(v) / len(v)}
                for (s, b), v in sorted(cells.items())]

    @staticmethod
    def _dedup_key(classification: str, cause: str, fix: str,
                   brain_preset: str | None = None) -> str:
        norm = "|".join(s.strip().lower() for s in (classification, cause, fix))
        # Legacy global keys stay stable across the schema upgrade.
        if brain_preset:
            norm += "|" + brain_preset.strip().lower()
        return hashlib.sha1(norm.encode("utf-8")).hexdigest()

    def add_proposal(self, *, test_id: str, result_id: int | None,
                     classification: str, what: str, cause: str,
                     fix: str, target: str | None = None,
                     proposed_content: str | None = None,
                     brain_preset: str | None = None,
                     base_overlay_version: int | None = None) -> dict | None:
        """Insert a proposal. On a duplicate dedup key (same cause+fix): a
        still-pending proposal gets its structured payload refreshed — a
        re-run may have produced a better target/replacement (audit A1);
        accepted/rejected proposals stay frozen and the insert is dropped
        (None)."""
        key = self._dedup_key(classification, cause, fix, brain_preset)
        with self._lock, self._conn:
            try:
                cur = self._conn.execute(
                    "INSERT INTO proposals (test_id, result_id, ts,"
                    " classification, target, proposed_content,"
                    " what, cause, fix, dedup_key, brain_preset,"
                    " base_overlay_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (test_id, result_id, time.time(), classification,
                     target, proposed_content, what, cause, fix, key,
                     brain_preset, base_overlay_version))
            except sqlite3.IntegrityError:
                cur = self._conn.execute(
                    "UPDATE proposals SET target=?, proposed_content=?, ts=?,"
                    " brain_preset=?, base_overlay_version=?"
                    " WHERE dedup_key=? AND status='pending'",
                    (target, proposed_content, time.time(), brain_preset,
                     base_overlay_version, key))
                if not cur.rowcount:
                    return None
                row = self._conn.execute(
                    "SELECT * FROM proposals WHERE dedup_key=?",
                    (key,)).fetchone()
                return dict(row)
            row = self._conn.execute("SELECT * FROM proposals WHERE id=?",
                                     (cur.lastrowid,)).fetchone()
            # One open item per (case, class, brain): the judge paraphrases
            # across runs, so exact-key dedup alone lets near-identical advice
            # pile up. Different brains keep independent pending lessons.
            self._conn.execute(
                "DELETE FROM proposals WHERE test_id=? AND classification=?"
                " AND COALESCE(brain_preset,'')=COALESCE(?,'')"
                " AND status='pending' AND id<>?",
                (test_id, classification, brain_preset, cur.lastrowid))
        return dict(row)

    def proposals(self, status: str | None = None, limit: int = 100) -> list[dict]:
        q, args = "SELECT * FROM proposals", ()
        if status:
            q += " WHERE status=?"
            args = (status,)
        q += " ORDER BY ts DESC LIMIT ?"
        args += (max(1, min(int(limit), 500)),)
        with self._lock:
            return [dict(r) for r in self._conn.execute(q, args).fetchall()]

    def get_proposal(self, proposal_id: int) -> dict | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM proposals WHERE id=?",
                                   (proposal_id,)).fetchone()
        return dict(r) if r else None

    def set_proposal_status(self, proposal_id: int, status: str) -> dict | None:
        if status not in ("pending", "accepted", "rejected"):
            raise ValueError(f"bad proposal status '{status}'")
        with self._lock, self._conn:
            self._conn.execute("UPDATE proposals SET status=? WHERE id=?",
                               (status, proposal_id))
        return self.get_proposal(proposal_id)

    # ---- contrastive harness experiments -------------------------------------

    def create_harness_experiment(self, exp: dict) -> dict:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO harness_experiments"
                " (id, case_id, status, created, updated, payload)"
                " VALUES (?,?,?,?,?,?)",
                (exp["id"], exp["case_id"], exp["status"], exp["created"],
                 exp["updated"], json.dumps(exp, ensure_ascii=False)))
        return exp

    def update_harness_experiment(self, exp: dict) -> dict:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE harness_experiments SET status=?, updated=?, payload=?"
                " WHERE id=?",
                (exp["status"], exp["updated"],
                 json.dumps(exp, ensure_ascii=False), exp["id"]))
        return exp

    def get_harness_experiment(self, experiment_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM harness_experiments WHERE id=?",
                (experiment_id,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def harness_experiments(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM harness_experiments"
                " ORDER BY updated DESC LIMIT ?",
                (max(1, min(int(limit), 200)),)).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    # ---- scheduled suite runs ------------------------------------------------
    # Recurring unattended suites (admin-configured, e.g. a nightly tag run).
    # The web server ticks due entries and fires them through the same suite
    # path as the admin Run button — results carry version+brain, so eval.db
    # becomes the longitudinal ledger without anyone pressing Run.

    def add_schedule(self, *, selector: str, every_s: int) -> dict:
        import uuid
        row = {"id": uuid.uuid4().hex[:12], "selector": selector,
               "every_s": int(every_s), "enabled": 1, "last_fired": None,
               "created": time.time()}
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO schedules (id, selector, every_s, enabled,"
                " last_fired, created) VALUES (?,?,?,?,?,?)",
                (row["id"], selector, row["every_s"], 1, None, row["created"]))
        return row

    def schedules(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM schedules ORDER BY created").fetchall()]

    def delete_schedule(self, sid: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM schedules WHERE id=?", (sid,))
        return cur.rowcount > 0

    def set_schedule_enabled(self, sid: str, enabled: bool) -> dict | None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE schedules SET enabled=? WHERE id=?",
                               (int(enabled), sid))
            r = self._conn.execute("SELECT * FROM schedules WHERE id=?",
                                   (sid,)).fetchone()
        return dict(r) if r else None

    def due_schedules(self, now: float | None = None) -> list[dict]:
        """Enabled schedules whose interval has elapsed (never-fired = due)."""
        now = time.time() if now is None else now
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM schedules WHERE enabled=1 AND"
                " (last_fired IS NULL OR last_fired + every_s <= ?)",
                (now,)).fetchall()]

    def mark_schedule_fired(self, sid: str) -> None:
        """Stamp BEFORE firing: a crash means at-most-once, never a double
        suite."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE schedules SET last_fired=? WHERE id=?",
                (time.time(), sid))

    # ---- per-case enabled state ----------------------------------------------
    # Lives in the DB (not the case YAML) so it applies to builtin AND custom
    # cases and survives bench.import rewrites. Disabled cases are excluded
    # from bulk selectors (run-all / tag / scheduled) but can still be run
    # explicitly by id — deactivation is "stop running this in suites", not
    # "this case is broken".

    def disabled_cases(self, opt_in: set[str] | None = None) -> set[str]:
        """Explicit admin choices always override the opt-in tag."""
        with self._lock:
            states = {r["test_id"]: r["enabled"] for r in self._conn.execute(
                "SELECT test_id,enabled FROM case_state").fetchall()}
        return {k for k, v in states.items() if not v} | ((opt_in or set()) - states.keys())

    def set_case_enabled(self, test_id: str, enabled: bool) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO case_state (test_id, enabled, ts) VALUES (?,?,?) "
                "ON CONFLICT(test_id) DO UPDATE SET enabled=excluded.enabled,"
                " ts=excluded.ts",
                (test_id, int(enabled), time.time()))
