"""Headless screenshot sweep of the web console (for docs/README).

Visits every page of a running instance with the JAYNET_WEB_TOKEN admin
bearer — login, chat, all admin tabs, all account tabs — and saves PNGs
into screenshots/. Before each shot, sensitive content is blurred:
usernames, chat/project titles, message and run text. UI labels and
titles stay untouched.

Usage (live venv, from the dev checkout):
  /srv/jaynet-orchestrator/.venv/bin/python scripts/screenshot_pages.py
  /srv/jaynet-orchestrator/.venv/bin/python scripts/screenshot_pages.py --base http://127.0.0.1:8071 --out screenshots

Uses the SYSTEM chromium — Playwright's bundled build does not run on
Arch (same rule as tools/browser/session.py).
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ENV_FILE = os.path.expanduser("~/.config/jaynet.env")
if not os.path.exists(ENV_FILE):
    ENV_FILE = os.path.expanduser("~/.config/orchestrator.env")  # legacy name
VIEWPORT = {"width": 1480, "height": 940}

# Blurred before the shot. Selectors are per page/tab; missing elements
# are fine. Keep this list in sync when the GUI grows new data views.
REDACT_CSS = ".jnredact{filter:blur(7px)!important;opacity:.85;user-select:none!important}"
CHAT_REDACT = ["#who", "#mmWho", "#chatList .ttl", "#chatList .pbadge",
               "#chatList .cfolder", "#chatList .csnip",
               "#projSelect", "#projActive .chip-name", "#log",
               # ToDos side panel: item titles/descs/notes are model content
               "#todoPanel .ttitle", "#todoPanel .tdesc", "#todoPanel .tnote"]

# The admin console is 8 top tabs with subtabs (admin reorg 2026-10-14):
# Status & Usage / Models / Harness / Studio / Eval / Schedules /
# Flagged Chats / Users.
# One shot per subtab: (top data-tab, sub data-sub or None, output file,
# selectors to redact). Click path: the top tab, then the subtab pill in
# .subtabs[data-for=<top>] (tabs without subtabs click the top tab only).
ADMIN_SHOTS = [
    ("status", "overview", "admin-status.png", []),
    # Usage tab: tool/skill names are shipped public content; the per-user
    # table's first column is usernames.
    ("status", "usage", "admin-status-usage.png",
     ["#usageRows td:first-child",
      # custom connector tools (erp_demo.*/tocco.*) name the operator's systems
      ("text", "#tab-usage td", "^(erp_demo|tocco)")]),
    ("status", "runs", "admin-status-runs.png", ["#logs"]),
    ("models", "servers", "admin-models-servers.png", [".proc-log pre"]),
    ("models", "presets", "admin-presets.png", []),
    ("models", "files", "admin-models-files.png", []),
    ("models", "cloud", "admin-models-cloud.png", []),
    ("harness", "runtime", "admin-harness-runtime.png", []),
    ("harness", "prompts", "admin-harness-prompts.png", []),
    ("harness", "tools", "admin-harness-tools.png",
     # the tools grid groups by namespace — blur custom connector groups
     [("text", "#toolGrid .tool-ns-group", "erp_demo|tocco")]),
    # MCP: user-configured server names and URLs (LAN addresses) — blur.
    ("harness", "mcp", "admin-harness-mcp.png", ["#mcpList"]),
    ("harness", "data", "admin-harness-data.png",
     ["#ragRows td:nth-child(1)", "#ragRows td:nth-child(2)"]),
    ("studio", "content", "admin-studio.png",
     # Studio's connector table names the operator's custom integrations —
     # blur name+description (custom rows only; built-ins are public).
     ["#stConnRows td"]),
    # Connectors: descriptions name the operator's systems (ERP vendor,
    # institution, data domains) — blur the whole card list.
    ("studio", "connectors", "admin-studio-connectors.png", ["#connList"]),
    # Studio → Plugins: names/descriptions/states are shipped public content.
    ("studio", "plugins", "admin-studio-plugins.png", []),
    # Eval: cases/results/result details/proposals/experiments/benchmark.
    ("eval", "eval", "admin-eval.png", []),
    ("eval", "results", "admin-eval-results.png",
     # Results judge notes are model-generated free text — blur them.
     ["#evResultRows .ev-notes"]),
    ("eval", "details", "admin-eval-result-details.png",
     # Tool telemetry can name custom connector tools.
     [("text", "#evTvOut", "erp_demo|tocco")]),
    ("eval", "proposals", "admin-eval-proposals.png",
     ["#evPropRows td:nth-child(3)"]),
    ("eval", "experiments", "admin-eval-experiments.png", []),
    ("eval", "benchmark", "admin-eval-benchmark.png", []),
    # Schedules: owner usernames, prompt texts, project names and history
    # excerpts are user content — blur those columns + the form's selects.
    ("schedules", None, "admin-schedules.png",
     ["#schedOwner", "#schedProject", "#schedRows td:first-child",
      "#schedRows td:nth-child(2)", "#schedRows td:nth-child(4)",
      ".schedHistRow"]),
    ("flags", None, "admin-flags.png",
     ["#flagRows td:nth-child(2)", "#flagRows td:nth-child(3)",
      "#flagRows td:nth-child(4)", "#flagDetail",
      "#reportRows td:nth-child(2)", "#reportRows td:nth-child(3)",
      "#reportRows td:nth-child(5)"]),
    ("users", None, "admin-users.png", ["#users td:first-child"]),
]
ACCOUNT_REDACT = {
    "usage": ["#who", "#runs tr td:nth-child(6)"],
    "instructions": ["#who", "#ciAbout", "#ciStyle"],
    "library": [
        "#who", "#uPromptRows td", "#uPersonaRows td", "#uMcpRows td",
        ("text", "#uSkillRows td", r"\bpersonal\b"),
        ("text", "#uChainRows td", r"\bpersonal\b"),
    ],
    "memory": ["#who", "#memList"],
    "knowledge": ["#who", "#ragCollRows td:nth-child(1)", "#ragSrcRows td:nth-child(1)"],
    "schedules": ["#who", "#schProj", "#schRows td:nth-child(2)", "#schHistRows td:nth-child(3)"],
    "settings": ["#who"],
    "security": ["#who"],
}


def read_env(path: str) -> dict:
    out = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def redact(page, selectors: list) -> int:
    """Blur by CSS selector; a ("text", within, pattern) tuple additionally
    blurs elements under `within` whose text matches the regex `pattern`
    (for rows naming operator-specific integrations, e.g. a custom ERP
    connector in the usage table)."""
    page.add_style_tag(content=REDACT_CSS)
    n = page.evaluate(
        """sels => { let n = 0;
           for (const s of sels)
             for (const el of document.querySelectorAll(s))
               { el.classList.add("jnredact"); n++; }
           return n; }""", [s for s in selectors if isinstance(s, str)])
    for kind, within, pattern in (s for s in selectors if not isinstance(s, str)):
        n += page.evaluate(
            """([within, pattern]) => { let n = 0; const rx = new RegExp(pattern, "i");
               for (const el of document.querySelectorAll(within))
                 if (rx.test(el.textContent))
                   { (el.closest("tr") || el).classList.add("jnredact"); n++; }
               return n; }""", [within, pattern])
    return n


def settle(page, ms: int = 800):
    try:
        page.wait_for_load_state("networkidle", timeout=6000)
    except Exception:
        pass   # polling tabs (process logs) never go fully idle
    page.wait_for_timeout(ms)


def shot(page, out: Path, name: str, full: bool, selectors: list):
    n = redact(page, selectors)
    page.screenshot(path=str(out / name), full_page=full)
    print(f"  {name:28s} redacted {n} element(s)")


DEMO_REDACT = ["#who", "#mmWho", "#chatList .ttl", "#chatList .pbadge",
               "#chatList .cfolder", "#chatList .csnip",
               "#projSelect", "#projActive .chip-name"]

DEMO_PROMPT = (
    "Use agent.fanout with strength=\"swarm\" to analyze these 4 local inference "
    "engines in parallel (one swarm worker per engine: llama.cpp, vLLM, SGLang, "
    "Ollama): for each, summarize its core strength and best use case in a few "
    "words (no web search needed). Then merge all 4 reports into a compact "
    "Markdown comparison table.")


def _http(method: str, url: str, token: str, body=None):
    """Tiny JSON helper for chat cleanup — the demo chat must not survive."""
    import json as _json
    import urllib.request
    data = _json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("content-type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as r:
        return _json.loads(r.read() or b"{}")


def demo_chat(page, base: str, token: str, out: Path, prompt: str):
    """Stage a REAL delegation run through the UI and screenshot it clean.

    The demo content is generated for the shot (no redaction needed — nothing
    private on screen): a fresh chat, one prompt engineered so the brain must
    delegate to the coding specialist (the brain code gate gives it no coding
    tools), an in-flight shot while the child works (chat-delegating.png) and
    the finished turn (chat-run.png — the README hero source). The demo chat
    is deleted afterwards and the user's synced current chat restored.
    """
    saved_current = None
    try:
        saved_current = _http("GET", base + "/api/current-chat", token)
    except Exception as e:
        print(f"  note: could not snapshot the synced current chat ({e})")
    chat_id = None
    try:
        page.goto(base + "/", wait_until="domcontentloaded")
        page.wait_for_selector("#input", timeout=10000)
        page.click("#newChatTop")
        page.wait_for_timeout(600)
        page.click("#input")
        page.keyboard.type(prompt)
        page.keyboard.press("Enter")
        # Drive the run: auto-approve confirm cards (nobody is at the
        # keyboard — an unclicked card stalls the demo), shoot in-flight
        # once the delegate's activity feed has lines, stop at "done".
        import time as _time
        shot_taken = False
        deadline = _time.time() + 900
        while _time.time() < deadline:
            card = page.query_selector("#log .confirm:not(.done) .approve")
            if card:
                card.click()
                page.wait_for_timeout(400)
                continue
            if not shot_taken and (
                    page.query_selector(".callrow.swarm-batch.run .sb-workers .callrow")
                    or page.query_selector(".callrow.delegated.agent.run .cractivity .act-line")):
                page.wait_for_timeout(800)
                redact(page, DEMO_REDACT)
                page.screenshot(path=str(out / "chat-delegating.png"))
                print("  chat-delegating.png         (in-flight)")
                shot_taken = True
                continue
            status = page.text_content("#status") or ""
            if status.startswith("done"):
                break
            page.wait_for_timeout(500)
        else:
            print("  WARN: demo run did not finish within 900s")
        if not shot_taken:
            print("  note: delegation/swarm row never appeared — "
                  "no in-flight shot")
        page.wait_for_timeout(1200)
        # expand finished swarm batch or delegate activity feed so workers are visible
        sb = page.query_selector(".callrow.swarm-batch:not(.open) .sb-head")
        if sb:
            sb.click()
            page.wait_for_timeout(400)
        tog = page.query_selector(".callrow.delegated.agent .act-toggle")
        if tog:
            tog.click()
            page.wait_for_timeout(400)
        redact(page, DEMO_REDACT)
        page.screenshot(path=str(out / "chat-run.png"))
        print("  chat-run.png                (finished turn)")
        chat_id = page.evaluate("() => (typeof chat !== 'undefined') "
                                "&& chat.saved ? chat.id : null")
    finally:
        if saved_current is not None:
            try:
                _http("PUT", base + "/api/current-chat", token,
                      saved_current)
            except Exception as e:
                print(f"  WARN: restoring the synced current chat failed: {e}")
        if chat_id:
            try:
                _http("DELETE", base + f"/api/chats/{chat_id}", token)
                print(f"  demo chat {chat_id} deleted")
            except Exception as e:
                print(f"  WARN: demo chat {chat_id} survived — delete it "
                      f"by hand ({e})")
        elif chat_id is None:
            print("  note: demo chat was never saved — nothing to delete; "
                  "clear the browser's current chat if it lingers")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--env-file", default=ENV_FILE)
    ap.add_argument("--base", default=None,
                    help="base URL (default: http://127.0.0.1:$JAYNET_WEB_PORT)")
    ap.add_argument("--out", default=str(Path(__file__).parent.parent / "screenshots"))
    ap.add_argument("--demo-chat", action="store_true",
                    help="stage a real delegation run in a throwaway chat and "
                         "screenshot it unblurred (chat-run.png + "
                         "chat-delegating.png); skips the normal sweep")
    ap.add_argument("--demo-prompt", default=DEMO_PROMPT,
                    help="override the staged prompt")
    args = ap.parse_args()

    env = read_env(args.env_file) if Path(args.env_file).exists() else {}
    token = env.get("JAYNET_WEB_TOKEN") or env.get("ORCH_WEB_TOKEN", "")
    if not token:
        sys.exit(f"JAYNET_WEB_TOKEN not found in {args.env_file}")
    base = args.base or f"http://127.0.0.1:{env.get('JAYNET_WEB_PORT') or env.get('ORCH_WEB_PORT', '8071')}"
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        sys.exit("playwright missing from this venv")
    import shutil
    chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    if not chromium:
        sys.exit("no system chromium found (bundled build does not run on Arch)")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=chromium)

        if args.demo_chat:
            ctx = browser.new_context(
                viewport=VIEWPORT,
                extra_http_headers={"Authorization": f"Bearer {token}"})
            page = ctx.new_page()
            demo_chat(page, base, token, out, args.demo_prompt)
            browser.close()
            hero_crop(out)
            print(f"done — demo shots in {out}")
            return

        # login page: anonymous context (a valid bearer would redirect home)
        ctx = browser.new_context(viewport=VIEWPORT)
        page = ctx.new_page()
        print(f"GET {base}/login")
        page.goto(base + "/login", wait_until="domcontentloaded")
        settle(page)
        shot(page, out, "login.png", full=False, selectors=[])
        ctx.close()

        # everything else rides the admin bearer
        ctx = browser.new_context(viewport=VIEWPORT,
                                  extra_http_headers={"Authorization": f"Bearer {token}"})
        page = ctx.new_page()

        print(f"GET {base}/")
        page.goto(base + "/", wait_until="domcontentloaded")
        page.wait_for_selector("#chatList .chatItem, #chatList .empty", timeout=10000)
        # open the most recent chat so the shot shows a real conversation
        # (its content is blurred below — structure is the point)
        if page.query_selector("#chatList .chatItem"):
            page.click("#chatList .chatItem")
            page.wait_for_selector("#log .msg", timeout=10000)
        settle(page, 1200)
        shot(page, out, "chat.png", full=False, selectors=CHAT_REDACT)

        # Also capture the sidebar Library tab + brain switcher
        if page.query_selector("#sideTabLib"):
            page.click("#sideTabLib")
            settle(page, 600)
            shot(page, out, "chat-library.png", full=False,
                 selectors=CHAT_REDACT + [("text", "#libList .lib-row", r"\bmine\b")])
            page.click("#sideTabChats")
            settle(page, 300)

        print(f"GET {base}/admin")
        page.goto(base + "/admin", wait_until="domcontentloaded")
        settle(page, 1000)
        for top, sub, name, selectors in ADMIN_SHOTS:
            page.click(f'.tab[data-tab="{top}"]')
            settle(page, 400)
            if sub:
                page.click(f'.subtabs[data-for="{top}"] '
                           f'.subtab[data-sub="{sub}"]')
            settle(page)
            if name == "admin-status-runs.png":
                # 40 blurred run rows make the page absurdly tall; six read fine
                page.evaluate("""() => { const l = document.querySelector("#logs");
                     if (l) [...l.children].slice(6).forEach(el => el.remove()); }""")
            elif name == "admin-eval.png":
                page.evaluate("""() => { const tb = document.querySelector("#evCaseRows");
                     if (tb) [...tb.children].slice(25).forEach(el => el.remove()); }""")
            elif name == "admin-eval-results.png":
                page.evaluate("""() => {
                     for (const [sel, cap] of [["#evMatchedRows", 25], ["#evResultRows", 10]]) {
                       const el = document.querySelector(sel);
                       if (el) [...el.children].slice(cap).forEach(c => c.remove());
                     }
                }""")
            elif name == "admin-eval-result-details.png":
                page.evaluate("""() => { const tb = document.querySelector("#evCaseStatRows");
                     if (tb) [...tb.children].slice(25).forEach(el => el.remove()); }""")
            elif name == "admin-eval-proposals.png":
                page.evaluate("""() => { const tb = document.querySelector("#evPropRows");
                     if (tb) [...tb.children].slice(20).forEach(el => el.remove()); }""")
            shot(page, out, name, full=True, selectors=selectors)

        print(f"GET {base}/account")
        page.goto(base + "/account", wait_until="domcontentloaded")
        settle(page, 1000)
        for tab in ACCOUNT_REDACT:
            page.click(f'.tab[data-tab="{tab}"]')
            settle(page)
            shot(page, out, f"account-{tab}.png", full=True,
                 selectors=ACCOUNT_REDACT[tab])

        browser.close()

    hero_crop(out)
    print(f"done — {len(list(out.glob('*.png')))} PNGs in {out}")


def hero_crop(out: Path):
    # README hero: full clean frame of chat-run.png (includes the swarm/delegate
    # card, merged answer table, action bar, composer, and live models footer).
    src = out / "chat-run.png"
    if src.exists():
        try:
            from PIL import Image
            img = Image.open(src)
            img.crop((0, 0, img.width, min(940, img.height))).save(out / "chat-hero.png")
        except ImportError:
            print("note: PIL not installed — skipping chat-hero.png crop")


if __name__ == "__main__":
    main()
