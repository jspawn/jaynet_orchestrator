"""Writing checks and pairwise review run entirely on synthetic data."""
import json
import sqlite3

import pytest

from runtime.eval_cases import validate_case_dict
from runtime.eval_prose import prose_failures
from runtime.eval_runner import check_expectations
from scripts import eval_writing


def test_prose_requires_every_fact_in_final_answer():
    case = next(c for c in eval_writing.cases() if "email" in c.id)
    answer = "Thursday 9–11. Contact NOOR by Wednesday noon for courtyard access."
    turns = [{"answer": answer, "tools": ["specialist.delegate"]}]
    assert not check_expectations(case, turns)
    assert "unexpected named sign-off" in check_expectations(case, turns + [
        {"answer": answer + "\nCheers,\nAndrew"}])
    assert "missing phrase for recipient" in check_expectations(case, turns + [
        {"answer": answer.replace("NOOR", "Noora")}])
    assert prose_failures({"min_words": 2}, "one")
    assert prose_failures({"max_words": 1}, "one two")
    assert prose_failures({"forbidden": ["extra claim"]}, "EXTRA\nclaim")
    assert not prose_failures({"unsigned": True}, "Thanks!")
    assert prose_failures({}, "")


@pytest.mark.parametrize("bad", [{"facts": {"key": []}}, {"facts": {"key": [" "]}},
                                 {"min_words": 7, "max_words": 3}, {"unsigned": "yes"},
                                 {"forbidden": [""]}, {"wrong": True}])
def test_reject_invalid_prose_rules(bad):
    errors = validate_case_dict("sample", {"name": "Test", "turns": [{"user": "Hello"}],
                                           "judge_rubric": "Hi", "expect": {"prose": bad}})
    assert any("expect.prose" in err for err in errors)


def _db():
    db = sqlite3.connect(":memory:")
    db.execute("create table results(id integer primary key, test_id, brain, transcript, status, fallback)")
    for case in eval_writing.cases():
        for label, answer in [("left-model", "First"), ("right-model", "Second")]:
            raw = json.dumps([{"user": case.turns[0], "answer": answer}])
            db.execute("insert into results values(null,?,?,?,'ok','')", (case.id, label, raw))
    db.commit()
    return db


def test_review_blinds_identity_and_does_not_publish_answers(monkeypatch, capsys):
    db = _db()
    monkeypatch.setattr(eval_writing.secrets, "randbelow", lambda n: 1)

    def choose(prompt):
        text = capsys.readouterr().out
        assert "left-model" not in text and "right-model" not in text
        assert text.index("Second") < text.index("First")
        return "a"

    monkeypatch.setattr("builtins.input", choose)
    report = eval_writing.review(db, ("left-model", "right-model"), "v2")
    assert len(report) == 5 and all(r["preference"] == "right-model" for r in report)
    assert "Second" not in json.dumps(report)


@pytest.mark.parametrize("update", [
    "update results set status='invalid' where id=1",
    "update results set fallback='different' where id=1",
    "update results set transcript='[]' where id=1",
    "insert into results select null,test_id,brain,transcript,status,fallback from results where id=1",
])
def test_review_refuses_unpaired_runs(update):
    db = _db()
    db.execute(update)
    with pytest.raises(ValueError):
        eval_writing.review(db, ("left-model", "right-model"), "v2", checks_only=True)
