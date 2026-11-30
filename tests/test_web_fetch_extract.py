"""web.fetch extraction: trafilatura main-content extraction is the default
(drops nav/footer/cookie boilerplate a plain tag-strip would send to the
model), with the regex tag-strip as fallback when trafilatura finds nothing,
is disabled, or isn't installed."""
import asyncio

import pytest

from tools.web import search_fetch as sf


class _Ctx:
    def __init__(self, cfg=None):
        self.config = {"tools": {"web": cfg or {}}}


_BOILER_HTML = (
    "<html><body>"
    "<nav>Home | Products | About | Contact</nav>"
    "<div class='cookie-banner'>We use cookies! Accept all.</div>"
    "<article><h1>Local Models</h1>"
    "<p>JayNet runs local models first. The orchestrator routes tasks "
    "to a brain and a specialist over a unified proxy.</p></article>"
    "<footer>Copyright 2026 — impressum, privacy policy, careers</footer>"
    "</body></html>")


def _fetch(html, cfg=None):
    return asyncio.run(sf.WebFetch().execute({"url": "https://ex.com/page"},
                                             _Ctx(cfg)))


@pytest.fixture
def _no_ssrf(monkeypatch):
    """Keep the test off DNS/network: the SSRF pre-check is stubbed clean and
    _fetch_direct serves the fixture HTML."""
    async def ok(host):
        return None
    monkeypatch.setattr(sf, "ssrf_refusal", ok)


def _serve(monkeypatch, html):
    async def direct(self, url, timeout):
        return html
    monkeypatch.setattr(sf.WebFetch, "_fetch_direct", direct)


def test_extract_main_text_drops_boilerplate():
    text = sf.extract_main_text(_BOILER_HTML)
    assert text is not None
    assert "local models first" in text.lower()
    for junk in ("cookie", "impressum", "Products"):
        assert junk not in text


def test_execute_prefers_trafilatura(monkeypatch, _no_ssrf):
    _serve(monkeypatch, _BOILER_HTML)
    res = _fetch(_BOILER_HTML)
    assert res.status == "ok"
    assert res.result["via"] == "trafilatura"
    assert "local models first" in res.result["content"].lower()
    assert "cookie" not in res.result["content"]


def test_execute_falls_back_to_tagstrip(monkeypatch, _no_ssrf):
    """No main content found → the plain strip still returns the page."""
    _serve(monkeypatch, _BOILER_HTML)
    monkeypatch.setattr(sf, "extract_main_text", lambda h: None)
    res = _fetch(_BOILER_HTML)
    assert res.status == "ok"
    assert res.result["via"] == "direct"
    assert "local models first" in res.result["content"].lower()
    assert "cookie" in res.result["content"]      # strip keeps boilerplate


def test_execute_trafilatura_disabled_by_config(monkeypatch, _no_ssrf):
    _serve(monkeypatch, _BOILER_HTML)
    res = _fetch(_BOILER_HTML, {"trafilatura_enabled": False})
    assert res.result["via"] == "direct"


def test_execute_trafilatura_not_installed(monkeypatch, _no_ssrf):
    """Partial/minimal install without the dep: silently the old behavior."""
    _serve(monkeypatch, _BOILER_HTML)
    monkeypatch.setattr(sf, "trafilatura", None)
    res = _fetch(_BOILER_HTML)
    assert res.status == "ok"
    assert res.result["via"] == "direct"


def test_extract_main_text_preserves_stanza_breaks_and_indentation():
    """Paragraph/stanza boundaries (</p><p> and <br><br>) stay blank lines
    distinct from intra-stanza <br>, while keeping NBSP indentation intact."""
    poem_p = (
        "<html><body><nav>Home | Poems</nav><article><h1>Father Son</h1>\n"
        "<p>I have not ever seen my father's grave.<br>\n"
        "Not that his judgment eyes have been forgotten<br>\n"
        "nor his great hands' print on our evening doorknobs</p>\n"
        "<p>\u00a0\u00a0\u00a0\u00a0one half turn each night<br>\n"
        "\u00a0\u00a0\u00a0\u00a0and he would come</p>\n"
        "<p>Each week a different woman passes his grave<br>\n"
        "and remembers the silence of his house.</p>\n"
        "</article><footer>Copyright 2026</footer></body></html>"
    )
    text = sf.extract_main_text(poem_p)
    assert text is not None
    assert "evening doorknobs\n\n\u00a0\u00a0\u00a0\u00a0one half turn each night\n" in text
    assert "\u00a0\u00a0\u00a0\u00a0and he would come\n\nEach week a different woman" in text
    assert "Copyright" not in text

    poem_br = (
        "<html><body><article><h1>Father Son and Holy Ghost</h1>\n"
        "<p>I have not ever seen my father's grave.<br>\n"
        "Not that his judgment eyes have been forgotten<br>\n"
        "nor his great hands' print on our evening doorknobs<br><br>\n"
        "\u00a0\u00a0\u00a0\u00a0one half turn each night<br>\n"
        "\u00a0\u00a0\u00a0\u00a0and he would come<br><br>\n"
        "Each week a different woman passes his grave<br>\n"
        "and remembers the silence of his house.</p>\n"
        "</article></body></html>"
    )
    text_br = sf.extract_main_text(poem_br)
    assert text_br is not None
    assert "evening doorknobs\n\n\u00a0\u00a0\u00a0\u00a0one half turn each night\n" in text_br
    assert "\u00a0\u00a0\u00a0\u00a0and he would come\n\nEach week a different woman" in text_br


def test_web_fetch_detects_localized_bot_wall(monkeypatch, _no_ssrf):
    """Non-English Cloudflare interstitials (German 'Nur einen Moment') must
    still trip the bot-wall detector instead of returning silent status=ok."""
    cf_de = (
        "<html><head><title>Nur einen Moment…</title></head><body>"
        "<article><p>Nur einen Moment… www.example.org "
        "Sicherheitsüberprüfung wird durchgeführt. " + ("x" * 600) +
        "</p></article></body></html>"
    )
    _serve(monkeypatch, cf_de)
    res = _fetch(cf_de)
    assert res.status == "ok"
    assert res.result.get("thin") is True
    assert "js=true" in (res.result.get("hint") or "")


def test_web_render_detects_bot_wall(monkeypatch):
    """When headless rendering (web.fetch js=true) still lands on a bot wall,
    flag it as thin and direct the model to another source instead of retrying."""
    from tools.browser import session
    from tools.web import render as wr

    async def ok_ssrf(host):
        return None

    async def fake_render(bcfg, url, **kw):
        html = ("<html><title>Nur einen Moment…</title><body>"
                "Sicherheitsüberprüfung wird durchgeführt. " + ("x" * 600) +
                "</body></html>")
        return html, "Nur einen Moment…"

    monkeypatch.setattr(wr, "ssrf_refusal", ok_ssrf)
    monkeypatch.setattr(session, "render_html", fake_render)
    res = asyncio.run(wr.WebRender().execute(
        {"url": "https://www.poetryfoundation.org/poems/46462"}, _Ctx()))
    assert res.status == "ok"
    assert res.result.get("thin") is True
    assert "another source" in (res.result.get("hint") or "")
