"""Admin eval comparisons use only shared cases."""
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "web" / "static"
ADMIN_JS = STATIC / "admin.js"


def test_admin_eval_comparisons():
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")
    src = ADMIN_JS.read_text(encoding="utf-8")
    fn = src[src.index("function matchedBenchmark("):src.index("async function evBmCompare(")]
    fn += src[src.index("function resolutionDelta("):src.index("function renderMatchedRows(")]
    subprocess.run([node, "-e", fn + """
        const assert = require("node:assert/strict");
        const cards = {};
        const $ = () => cards;
        function renderMatchedRows(){}
        renderMatchedResults({cases:[
            {previous:0, latest:1, runs:80},
            {previous:1, latest:0, runs:2},
            {previous:null, latest:1, runs:1}
        ],excluded:1});
        assert.ok(cards.innerHTML.includes("50.0% → 50.0%"));
        assert.ok(cards.textContent.includes("2 of 3"));
        renderMatchedResults({cases:[{previous:null, latest:1, runs:1}],excluded:0});
        assert.ok(!cards.innerHTML.includes("%"));
        renderMatchedResults({cases:[
            {previous:1, latest:1, previous_s:60, latest_s:40, runs:100},
            {previous:1, latest:1, previous_s:36, latest_s:32, runs:2},
            {previous:1, latest:0, previous_s:5, latest_s:null, runs:2},
            {previous:1, latest:1, previous_s:0, latest_s:99, runs:2}
        ],excluded:0});
        assert.ok(cards.innerHTML.includes("48.0s → 36.0s"));
        assert.ok(cards.innerHTML.includes("-25% across 2 timed pairs"));
        const compare = (...rows) => matchedBenchmark(rows, ["a", "b"]);
        const single = {per_brain:{a:{runs:100, pass_rate:1}}};
        const first = {per_brain:{a:{runs:10, pass_rate:0}, b:{runs:1, pass_rate:1}}};
        const second = {per_brain:{a:{runs:1, pass_rate:1}, b:{runs:1, pass_rate:0}}};
        assert.equal(compare(single).win, null);
        assert.equal(compare(first, single).win.b, "b");
        const tie = compare(first, single, second);
        assert.equal(tie.shared.length, 2);
        assert.deepEqual(tie.rates.map(x=>x.pct), ["50.0", "50.0"]);
        assert.equal(tie.win, null);
        assert.deepEqual(tie.times, [null,null]);
        const measured = (a,b,n) => ({per_brain:{
            a:{runs:n, pass_rate:1, avg_resolution_s:a},
            b:{runs:1, pass_rate:1, avg_resolution_s:b}
        }});
        const result = compare(measured(60,40,100),measured(36,32,2),measured(10,null,2));
        assert.equal(result.timedCount, 2);
        assert.deepEqual(result.times, [48,36]);
        assert.equal(result.win, null);
    """], check=True)
