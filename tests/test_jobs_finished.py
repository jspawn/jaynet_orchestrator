"""The job completion feed (/api/jobs/finished): the chat UI polls it to
announce detached jobs (job.start) when they reach a terminal state.

Terminal = exit_code file present (succeeded/failed); "ended" (pid gone, no
exit code) and running jobs stay out; jobs owned by someone else stay out.
"""

import json
import os
import time

import pytest


def _mkjob(root, jid, name, exit_code=None, owner=None, *,
           notify=..., mtime=None, stdout=None):
    d = root / jid
    d.mkdir()
    meta = {"job_id": jid, "name": name, "pid": 999999,
            "started_at_epoch": time.time() - 60, "owner": owner}
    if notify is not ...:
        meta["notify"] = notify
    (d / "meta.json").write_text(json.dumps(meta))
    if stdout is not None:
        (d / "stdout.log").write_text(stdout)
    if exit_code is not None:
        ec = d / "exit_code"
        ec.write_text(str(exit_code))
        if mtime is not None:
            os.utime(ec, (mtime, mtime))
    return d


@pytest.mark.asyncio
async def test_jobs_finished_feed(web_app, web_client, tmp_path, monkeypatch):
    monkeypatch.setattr("runtime.paths.JOBS_DIR", tmp_path)
    _mkjob(tmp_path, "job-ok", "test-suite", exit_code=0, owner="admin", notify=True)
    _mkjob(tmp_path, "job-bad", "train", exit_code=1, owner="admin")  # legacy (no notify key)
    _mkjob(tmp_path, "job-muted", "quiet", exit_code=0, owner="admin", notify=False)
    _mkjob(tmp_path, "job-legacy", "unknown-owner", exit_code=0)
    _mkjob(tmp_path, "job-ended", "crashed", owner="admin")            # no exit_code
    _mkjob(tmp_path, "job-other", "not-yours", exit_code=0,
           owner="someone-else")

    app = web_app()
    async with web_client(app) as c:
        r = await c.get("/api/jobs/finished")
        assert r.status_code == 200, r.text
        jobs = {j["job_id"]: j for j in r.json()["jobs"]}

    assert jobs["job-ok"]["state"] == "succeeded"
    assert jobs["job-ok"]["exit_code"] == 0
    assert jobs["job-ok"]["finished_at"] is not None
    assert jobs["job-bad"]["state"] == "failed"       # legacy without notify key stays visible
    assert "job-muted" not in jobs                    # notify=false excluded from feed (B7)
    assert "job-ended" not in jobs                    # no exit code → not terminal
    assert "job-other" not in jobs                    # owner-filtered
    assert "job-legacy" not in jobs                   # unknown ownership fails closed


@pytest.mark.asyncio
async def test_jobs_finished_limits_before_tail_reads_and_orders_newest_first(
    web_app, web_client, tmp_path, monkeypatch,
):
    """B8: route filters and slices the newest 20 BEFORE reading log tails,
    and tolerates jobs whose log files are missing."""
    import tools.job.runner as runner

    monkeypatch.setattr("runtime.paths.JOBS_DIR", tmp_path)
    base = time.time() - 1000
    for i in range(24):
        # Leave even-numbered jobs without log files to verify missing-log handling
        _mkjob(
            tmp_path, f"job-{i:02d}", f"task-{i:02d}",
            exit_code=0, owner="admin", notify=True,
            mtime=base + i * 10,
            stdout=f"line-{i}\n" if i % 2 else None,
        )
    # Plus muted jobs with even newer timestamps that must never be tailed
    for i in range(4):
        _mkjob(
            tmp_path, f"muted-{i}", f"muted-{i}",
            exit_code=0, owner="admin", notify=False,
            mtime=base + 500 + i * 10,
            stdout="should not be read\n",
        )

    tailed: list[str] = []
    real_tail = runner.job_log_tail

    def _spy_tail(jdir, **kw):
        tailed.append(jdir.name)
        return real_tail(jdir, **kw)

    monkeypatch.setattr(runner, "job_log_tail", _spy_tail)

    app = web_app()
    async with web_client(app) as c:
        r = await c.get("/api/jobs/finished")
        assert r.status_code == 200, r.text
        rows = r.json()["jobs"]

    assert len(rows) == 20
    assert len(tailed) == 20                          # never tails discarded or muted jobs
    expected_ids = [f"job-{i:02d}" for i in range(23, 3, -1)]
    assert [j["job_id"] for j in rows] == expected_ids
    assert rows[0]["log_tail"] == "line-23"
    assert rows[1]["log_tail"] == ""                  # missing stdout/stderr handled cleanly
