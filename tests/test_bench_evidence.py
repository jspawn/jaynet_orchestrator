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
    assert [r["present"] for r in results] == [False, True, True]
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
