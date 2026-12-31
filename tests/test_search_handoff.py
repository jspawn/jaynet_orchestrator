from runtime.research import ResearchNotes
from tools.web import quality, source_checks
from tools.web.direct_search import Relevance
from tools.web.search_fetch import _check_sources


def test_original_clue_dates_survive_shortened_query():
    query = "athlete won River Festival"
    clues = ["An athlete won the River Festival between 1971 and 1974.", "A museum opened in 2008."]
    rows = [{"title": f"An athlete won River Festival in {year}", "url": f"https://sport.example/{year}",
             "rerank_score": score} for year, score in [(2008, .999), (1972, .81)]]
    ordered = source_checks.prioritize(_check_sources(rows, query, clues))
    assert ordered[0] is rows[1] and "source_warning" not in ordered[0]
    assert rows[0]["source_warning"] == "clue_date_mismatch"
    notes = ResearchNotes(" ".join(clues))
    notes.unread.add(rows, query)
    suspect = notes.unread.ranked()[-1]
    assert suspect["query_fit"] == "manual_review"
    assert suspect["relevance"] == .999 and not suspect.get("explorable")


def test_ambiguous_or_absent_dates_do_not_disqualify():
    query = Relevance("artist founded museum")
    row = {"title": "Artist founded museum in 1995"}
    assert not source_checks.warning(query, row, ["Artist founded museum in the 90s"])
    assert not source_checks.warning(query, row, ["Artist founded museum in 1901", "Artist founded museum"])
    assert not source_checks.warning(query, {}, ["Artist founded museum in 1901"])
    assert source_checks.warning(query, row, ["Artist founded museum in 1901"]) == "clue_date_mismatch"


def test_generated_listings_and_unrelated_paths():
    assert quality.query_echo("https://www.etsy.com/fr/market/river")
    assert quality.query_echo("https://es.trabajo.org/empleo-actor+born+in+tennessee")
    assert not quality.query_echo("https://www.etsy.com/fr/listing/369")
    assert not quality.query_echo("https://es.trabajo.org/empleo-124")
    query = Relevance("actor born Tennessee series")
    row = {"title": "Actor born Tennessee series", "url": "https://site.example/annual_trade_report_2024.pdf"}
    assert source_checks.warning(query, row) == "unrelated_path"
    row["url"] = "https://site.example/456"
    assert not source_checks.warning(query, row)
