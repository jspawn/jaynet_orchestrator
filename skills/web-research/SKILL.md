---
name: web-research
shape: research-and-verify
checkpoints:
  - Artifact definition note.set written (what, format, "right" means)
  - Every item has 2-3 candidates, not one
  - Every accepted candidate has TWO independent signals
  - Deliverable file written as items verified, not one end-burst
  - Output diffed against the required schema; file exists (fs.list)
description: >
  Multi-source web research and ground-truth lookup: plan facets, search
  broadly, verify every claim against two independent sources, and cite or
  deliver in the exact requested format.
---
# Web research & verification

For an exhaustive, budgeted crawl with dedup into a temporary RAG collection,
use `deep-research`. For quick multi-source synthesis or ground-truth lookups
("find the official X / current Y"), follow these steps in order. Training data
rots — never answer current or "official" lookups from memory.

## 1. Define the target (one pass)
Break open questions into 2–5 facets, or for ground-truth lookups `note.set`:
- **Exact target:** URL, version, name, or number per item.
- **Deliverable format:** if a named output file/schema is requested, write
  partial verified results early and refresh as items confirm.
- **What "right" means:** e.g. "official" = author/org's own page/repo, not a
  fork, mirror, or aggregator.

## 2. Search broadly & read primary sources
- `web.search` each facet separately (distinct queries beat one broad query);
  include the current year for time-sensitive facts and shortlist 2–3 candidates
  per item.
- `web.fetch` promising primary sources (docs, papers, filings, vendor releases)
  — snippets are thin. For broad sweeps, fan out via `agent.spawn` with
  `tools=["web.search","web.fetch"]`.
- **Empty / JS-only pages (SPAs, geoportals, dashboards):** don't retry plain
  `web.fetch`. Pivot in order:
  1. **Find the backing API/data** (best) — e.g. WFS/WMS/OGC (`GetCapabilities`),
     open-data registries, or REST/JSON APIs; read error text for exact formats.
  2. **`web.fetch` with `js=true`** — headless browser fallback when no API exists.

## 3. Cross-check against TWO independent signals
One source is a rumor. Corroborate key claims across ≥2 independent sources
(e.g. paper page links the repo AND org's GitHub hosts it; vendor docs + release
note). Mirrors/aggregators do not count as a second signal. Flag disagreements
explicitly rather than averaging them away.

## 4. Deliver & state limits
- Organize by facet with source URLs attached to each claim; note the date for
  fast-moving topics and state clearly what stayed unverifiable or paywalled.
- If a deliverable file was requested, diff against the schema and confirm it
  exists with `fs.list`.

## 5. Escalation rungs (when stuck)
1. Rephrase with exact title in quotes, `site:` filters, or org name.
2. Go one level up (paper/vendor landing page instead of search snippets).
3. `specialist.delegate` a bulk lookup batch with your tally.
4. Still unverifiable → deliver the verified items and name the gap; never guess.
