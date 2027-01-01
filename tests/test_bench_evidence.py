import httpx
import pytest

from scripts.bench_evidence import ask, measure


def test_table_candidates_and_labels_are_separate():
    question = "Which 90s TV series starred a French actor?"
    page = {"url": "https://example.org/gold-secret", "content": (
        "Jane Example\nFrench actor in a TV series. " + "other " * 100 +
        "\n| 1987 | Old Show | Alice | 10 episodes |\n"
        "| 1994 | Blue Sky | Alice | 19 episodes |\n"
        "| 1996 | Red Planet | Alice | 7 episodes |")}
    calls = []

    def predict(q, text):
        assert q == question and "gold-secret" not in text
        calls.append(text)
        return "Red Planet", "stop", 3

    results = measure([dict(id="test", question=question, pages=[page],
                            answers=["Red Planet", "gold-secret"])], predict)
    assert [r["present"] for r in results] == [True, True, True]
    assert "Red Planet" in calls[0] and "Old Show" not in calls[0]
    assert "Blue Sky" in calls[1] and "Old Show" not in calls[1]
    assert all(r["exact"] for r in results)


def test_busy_server_receives_no_prompt():
    def dispatch(request):
        assert request.method == "GET"
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "local"}]})
        return httpx.Response(200, text='saber:num_requests_running{engine="0"} 1')

    with httpx.Client(base_url="http://127.0.0.1", transport=httpx.MockTransport(dispatch)) as client:
        with pytest.raises(RuntimeError, match="busy"):
            ask(client, "local", "question", "context")


def test_retain_multiple_events_in_period_and_skip_thin_pages():
    from runtime.discovery import Discovery
    d = Discovery("Which player joined a club between 2006 and 2009?", {"web.fetch"})
    text = ("Anne Example\nAnne Example is a player who joined a club.\n"
            "| Date of birth | 1 January 1983 |\n"
            "| 2004 | Old Town | 5 |\n| 2006 | First Club | 12 |\n"
            "| 2008–2009 | Second Club | 10 |")
    page = {"url": "https://example.org/athlete", "content": text}
    d._observe_one("web.fetch", {**page, "thin": True})
    assert not d.page_options()
    d._observe_one("web.fetch", page)
    option, = d.page_options()
    assert option["dates"]["date of birth"] == "1 January 1983"
    assert [entry[1] for entry in option["dated_rows"]] == ["First Club", "Second Club"]


def test_offline_passage_regressions(tmp_path, monkeypatch, capsys):
    import json

    from scripts.bench_evidence import main
    cases = []
    for label, question, fact in [
        ("design", "Who designed the cover of the annual transport report?", "Cover design by Alex Sample"),
        ("bio", "Which school did this painter graduate from?", "The painter graduated from Amber Academy"),
        ("record", "Which author was born in the harbor district?", "Rae Rivers was born in the harbor district"),
    ]:
        target = {"design": "Alex Sample", "bio": "Amber Academy", "record": "Rae Rivers"}[label]
        content = "Annual directory\n" + "Public directory of regional records. " * 110
        content += "\n" + fact + ".\n" + "Reference material. " * 90
        cases.append(dict(id=label, question=question, answers=[target],
                          pages=[dict(url="https://archive.example/records", content=content)]))
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(cases))
    monkeypatch.setattr("sys.argv", ["bench_evidence", str(path), "--check-coverage"])
    assert main() == 0
    assert len(json.loads(capsys.readouterr().out)["results"]) == 9
    cases[0]["answers"] = ["Missing Person"]
    path.write_text(json.dumps(cases))
    assert main() == 1
    assert "design/passages" in json.loads(capsys.readouterr().out)["failures"]


def test_long_page_retains_distinct_clues_and_heading():
    from runtime.discovery import Discovery
    question = "Which painter worked in Green Valley? Who founded Glass Museum?"
    d = Discovery(question, {"web.fetch"})
    content = "River directory\n" + ("The painter worked in Green Valley. " * 70)
    content += "Mila Example founded Glass Museum in 1980. " + "Details here. " * 50
    item = d.select_source(dict(url="https://archive.example/people", content=content))
    assert item.heading == "River directory"
    assert 2 <= len(item.passages()) <= 4
    assert all(len(p) <= 500 for p in item.passages())
    assert any("Green Valley" in p for p in item.passages())
    assert any("Mila Example" in p for p in item.passages())


def test_same_page_does_not_connect_names_to_unrelated_passages():
    from runtime.discovery import Discovery
    from runtime.research import Source

    d = Discovery("Who founded Glass Museum? Which painter worked in Green Valley?", {"web.fetch"})
    d._remember_passages(Source("https://archive.example/people", "Anne Smith founded Glass Museum.", 10,
                                additional=("A different painter worked in Green Valley.",)))
    links, _ = d._links("anne smith")
    assert set(links) == {1}
    assert not d.unresolved()


def test_coverage_excludes_question_and_metadata():
    from scripts.bench_evidence import contains

    assert not contains('["No connection"]\n{"clues":{"1":"Jane Example"},"url":"Jane Example"}',
                        {"jane example"})
    assert contains('["Credits\\nJane Example"]', {"jane example"})


def test_thinking_replay_changes_only_thinking_flag():
    import json
    bodies = []

    def serve(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "local"}]})
        if request.url.path == "/metrics":
            return httpx.Response(200, text='saber:num_requests_running{} 0\nsaber:num_requests_waiting{} 0')
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"model": "local", "choices": [
            {"message": {"content": "FINAL ANSWER: Ada"}, "finish_reason": "stop"}]})

    with httpx.Client(base_url="http://127.0.0.1", transport=httpx.MockTransport(serve)) as client:
        for think in (False, True):
            assert ask(client, "local", "question", "same context", think=think, max_tokens=2048)[0] == "Ada"
    assert [b.pop("chat_template_kwargs")["enable_thinking"] for b in bodies] == [False, True]
    assert bodies[0] == bodies[1] and bodies[0]["max_tokens"] == 2048
