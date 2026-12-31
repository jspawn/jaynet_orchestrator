import pytest

from scripts.bench_discovery import measure, terms


def test_link_reachability_and_article_ranking_are_separate():
    seed = "https://museum.example/archive"
    target = "https://museum.example/Blue_River"
    other = "https://museum.example/other"
    pages = [dict(url=seed, content="River archive", links=[
        dict(url=seed + "#top", anchor="River"),
        dict(url=target + "#about", anchor="Blue River", context="1930 opening"),
        dict(url=target, anchor="Blue River")]),
        dict(url=other, content="Unrelated", links=[dict(url="https://example.com", anchor="River")])]
    case = dict(id="archive", seeds=[seed], urls=[target], queries=["blue river", "1930 opening"])
    result, = measure([case], pages)
    assert result["outgoing"] == result["linked"] == 1
    assert result["link_ranks"] == [1] and result["local_ranks"] == []
    pages.append(dict(url=target, title="Blue River", content="1930 opening " * 300))
    updated, = measure([case], pages)
    assert updated["local_ranks"] == [1]
    assert updated["local_top5"].count(target) == 1
    changed, = measure([{**case, "urls": [other]}], pages)
    assert changed["local_top5"] == updated["local_top5"]
    assert changed["links"] == updated["links"]


def test_discovery_queries_are_literal_and_unmatched_links_count():
    assert terms('foo "bar" OR foo*') == ["foo", "bar", "or"]
    result, = measure([dict(id="query", seeds=["a"], urls=["b"], queries=['"*() OR -xyz'])],
                      [dict(url="a", content="Museum", links=[dict(url="b", anchor="Other")])])
    assert result["linked"] == 1 and result["link_ranks"] == []
    assert not result["local_ranks"]
    with pytest.raises(ValueError):
        measure([], [])
