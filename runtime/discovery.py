"""Per-run research planning. All observations are untrusted, including worker votes."""
from __future__ import annotations

import json
import re
from collections import Counter
from urllib.parse import urlsplit

from tools.web import relations, research_links
from tools.web.quality import query_echo

from . import discovery_queries
from .research import WEB_READS, WorkerEvidence, _candidate, _source, _terms
from .research_focus import SearchWindow
from .research_passages import heading as page_heading

_INTENT = re.compile(
    r"(?:^|[.!?;:]\s*|\b(?:please|bitte|can you|could you|would you|to)\s+)"
    r"(?:do (?:some |a )?)?(?:research|investigate|recherchiere|recherchieren|deep dive|"
    r"deep research|fact[- ]check|compare (?:independent )?sources|search the web|"
    r"web research|online recherchieren)\b", re.I)
_OFFLINE = re.compile(
    r"\b(?:offline|without (?:the )?(?:internet|web|browsing)|no (?:web|internet|browsing)|"
    r"do not (?:browse|search|research)|don't (?:browse|search|research)|ohne (?:internet|web)|"
    r"research (?:paper|proposal|plan|methodology)|this (?:repo|codebase|project)|"
    r"investigate (?:the |this )?(?:bug|trace|exception|crash|error|failure))\b", re.I)
# Preserve ranges ("between 1990 and 1995"), names and compound titles.
_SPLIT = re.compile(
    r"(?<=[.!?])\s+|[;\n]+|,\s+(?=(?:who|which|whose|where|with|and|an? |started|they )\b)|"
    r"\s+(?:in which |who (?=had |was |worked |founded |taught |also )|"
    r"(?:and|und) (?=had |was |who |worked |taught |founded |published |an? |the |"
    r"started |later |[a-z]{4,}ed\b))", re.I)
_LABEL = re.compile(r"\b[A-ZÀ-ÖØ-Þ][\w’-]{2,}(?:\s+[A-ZÀ-ÖØ-Þ][\w’-]{1,}){1,3}\b")
_PHASES = ("discovery", "expansion", "verification", "synthesis")
_STEPS = (
    "Split the question into independent clues. Search from distinct starting points. "
    "Keep proposed identities tentative and consider a rival.",
    "Follow promising leads to original sources. Connect the same subject across clues. "
    "Look for the missing relationship.",
    "Check the weakest link directly against an independent source. Test the strongest "
    "rival and resolve conflicts. A missing page is not a contradiction.",
    "Finish from the evidence. Distinguish verified links from gaps, preserve the requested "
    "format and avoid guessing.",
)
_DELEGATES = {"agent.fanout", "agent.spawn", "specialist.delegate"}


def _anchors(text):
    return (_terms(text) | set(re.findall(r"\b\d{3,4}\b", text))) - {
        "research", "investigate", "search", "please", "sources", "online", "independent"}


# Folded YAML and copied lists can place every bullet on one line.
# Require a list introduction and at least two markers. Numeric ranges
# and hyphenated names should stay inside their original clue.
_INLINE_BULLET = re.compile(r"(?:^|\s)[•*-]\s+(?=[^\W\d_])")


def _unfold_list(text):
    intro = re.search(r"(?:^|:)\s*(?=[•*-]\s+)", text)
    if not intro:
        return text
    start = intro.end()
    body = text[start:]
    if len(_INLINE_BULLET.findall(body)) < 2:
        return text
    return text[:start] + _INLINE_BULLET.sub("\n", body)


def _clues(question):
    text = question[:4000].split("\nResearch carefully using primary sources.")[0]
    parts = [" ".join(piece.split()) for piece in _SPLIT.split(_unfold_list(text))]
    parts = [p if len(p) <= 180 else p[:181].rsplit(" ", 1)[0][:180] for p in parts]
    unique = list(dict.fromkeys(p for p in parts if _anchors(p)))
    for i in reversed(range(len(unique) - 1)):
        if (re.fullmatch(r"(?i)(?:an?|the) \w+|between \d{4} and \d{4}", unique[i])
                and len(unique[i + 1]) <= 200):
            unique[i:i + 2] = [unique[i] + " " + unique[i + 1]]
    # Compress adjacent short clauses before dropping any original anchors.
    while len(unique) > 8:
        i = min(range(len(unique) - 1), key=lambda j: len(unique[j]) + len(unique[j + 1]))
        combined = unique[i] + " / " + unique[i + 1]
        unique[i:i + 2] = [combined if len(combined) <= 240 else combined[:118] + " … " + combined[-118:]]
    return unique or [text[:180]]


def _keywords(clue, keys, limit):
    """Preserve order within one clue. Never append a guessed entity."""
    words = dict.fromkeys(re.findall(r"[^\W_]+", clue))
    return " ".join([w for w in words if w.casefold() in keys][:limit])[:100]


_FILLER = frozenset(
    "different aforementioned references prominent previously somewhere attained widely "
    "sometimes reported though related prior another someone began written this these "
    "there first last name more than made time their starred born reached".split())


def _distinctive(clues):
    """Approximate rarity within the question. Favor names over date ranges."""
    tokens = [re.findall(r"[^\W_]+", clue) for clue in clues]
    counts = Counter(word.casefold() for words in tokens for word in words)
    options = {}
    for i, words in enumerate(tokens):
        if pair := relations.relationship(clues[i]):
            options[i] = (20 + pair[0], pair[1])
            continue
        ranked = []
        seen = set()
        for pos, word in enumerate(words):
            key = word.casefold()
            named = word.isupper() or (pos > 0 and word.istitle())
            if (key in seen or key in _FILLER or word.isdigit() or len(word) > 40
                    or (not _anchors(word) and not (named and len(word) >= 2))):
                continue
            seen.add(key)
            score = 6 * named + 3 / counts[key] + min(len(word), 10) / 10 - 2 * key.endswith("ed")
            ranked.append((score, pos, word))
        if len(ranked) >= 2:
            windows = [ranked[j:j + 4] for j in range(max(1, len(ranked) - 3))]
            best = max(windows, key=lambda win: sum(r[0] for r in win))
            phrase = " ".join(w for _, _, w in best)
            options[i] = (sum(sorted((r[0] for r in best), reverse=True)[:2]), phrase)
    return options


def _host(url):
    return (urlsplit(url).hostname or "").removeprefix("www.")


def _dated_rows(text, decades, periods):
    """Keep comparable named rows together, with the original quantity and year."""
    rows = []
    for line in text.splitlines():
        if not line.startswith("|") or len(line) > 400:
            continue
        cells = [s.strip() for s in line.strip("| ").split("|")]
        if len(cells) < 3 or not re.fullmatch(r"(?:19|20)\d{2}(?:[–-]\d{2,4})?", cells[0]):
            continue
        if decades and not any(cells[0][:3].endswith(d) for d in decades):
            continue
        if not re.search(r"[A-ZÀ-ÖØ-Þ]", cells[1]) or not re.search(r"\d", cells[-1]):
            continue
        rows.append([cells[0], cells[1][:72], cells[-1][:48]])
    # Preserve alternatives within each requested interval. The first
    # date match alone can miss a later appointment or loan.
    selected = []
    for lo, hi in periods:
        matched = [r for r in rows if lo <= int(r[0][:4]) <= hi and r not in selected]
        selected.extend(matched[:3])
    return (selected or rows)[:8 if periods else 4]


def _dated_facts(text):
    facts = {}
    for line in text.splitlines()[:40]:
        cells = line.strip("| ").split("|")
        if len(cells) < 2 or not re.search(r"\b(?:19|20)\d{2}\b", cells[1]):
            continue
        key = cells[0].strip().casefold()
        if key in {"born", "date of birth", "founded", "formed", "established", "years active", "released"}:
            facts[key] = cells[1].strip()[:65]
        if len(facts) >= 2:
            break
    return facts


def _compact(note):
    """Keep the highest-coverage candidates and valid JSON on small contexts."""
    while len(json.dumps(note, ensure_ascii=False)) > 4000:
        if any("source" in cell for row in note["candidates"]
               for cell in row.get("relationships", {}).values()):
            for row in note["candidates"]:
                for cell in row.get("relationships", {}).values():
                    cell.pop("source", None)
                    cell.pop("text", None)
        elif len(note["candidates"]) > 1:
            note["candidates"].pop()
        elif note["next_sources"]:
            note["next_sources"].pop()
        elif note.get("page_options"):
            note["page_options"].pop()
        elif note["candidates"]:
            note["candidates"].pop()
        else:
            break
    return json.dumps(note, ensure_ascii=False)


def eligible(rs, ctx, question):
    return bool(not ctx.private_taint and _INTENT.search(question.lstrip()[:600])
                and not _OFFLINE.search(question)
                and any(s["function"]["name"] in WEB_READS for s in rs.tools_schema))


def install(rs, ctx, question, research):
    """Explicit research requests only. Never change tool selection or enable web access."""
    if (ctx.run_depth or ctx.private_taint or not isinstance(question, str) or not question.strip()
            or (ctx.config.get("loop_guard") or {}).get("research_discovery", True) is not True):
        return
    tools = {schema["function"]["name"] for schema in rs.tools_schema}
    if not tools.intersection(WEB_READS):
        return
    if not research and not eligible(rs, ctx, question):
        return
    from .eval_privacy import current
    rs.discovery = Discovery(question, tools, public=bool(research and current()))
    ctx.run_tree.discovery = rs.discovery


class Discovery:
    """Bounded candidate → clue → source graph. Coverage means overlap, never proof."""

    def __init__(self, question, tools, *, public=False):
        self.public = public
        self.tools = tools
        self.clues = _clues(question)
        self.subject = discovery_queries.subject(question) if public else ""
        self.keys = [_anchors(c) for c in self.clues]
        self.predicates = [relations.kinds(c) for c in self.clues]
        self.passages: dict[str, list[tuple[str, str]]] = {}
        self.verification_reserved = False
        self.window = SearchWindow()
        self.suggestions: list[dict] = []
        self.retried = False
        self.article_titles: dict[str, str] = {}
        self.chain_phase = False
        self.page_subject = ""
        self.distinctive = discovery_queries.openings(self.clues, _distinctive(self.clues)) if public else {}
        self.entities: dict[str, tuple[int, set[int]]] = {}
        self.related: dict[str, dict] = {}
        self.search_phrases: set[str] = set()
        self.terms = set().union(*self.keys)
        self.leads: dict[str, set[int]] = {}
        self.pages: dict[str, tuple[set[int], dict[str, set[int]]]] = {}
        self.options: dict[str, tuple[int, dict]] = {}
        self.decades = re.findall(r"\b((?:19|20)?\d)0s\b", question[:4000])
        self.periods = [(int(lo), int(hi)) for lo, hi in re.findall(
            r"(?i)\bbetween (\d{4}) and (\d{4})\b", question[:4000])[:8]]
        self.reports = WorkerEvidence()
        self.labels: dict[str, str] = {}
        self.tried: set[str] = set()
        self.last_provider = ""
        self.searched: Counter[int] = Counter()
        self.query_terms: Counter[str] = Counter()
        self.query_history: set[frozenset[str]] = set()
        self.assigned: Counter[int] = Counter()
        self.stage = self.dry = self.misses = self.batches = self.rounds = 0
        self.disabled = False
        self.last_action = ""
        self.pivots = 0
        self.revision = 0

    @property
    def direct_only(self):
        return self.public and not self.disabled and self.stage >= 2

    def matches(self, text):
        terms = _anchors(text)
        return {i for i, keys in enumerate(self.keys) if keys and len(terms & keys) >= min(2, len(keys))}

    def priorities(self):
        reads = Counter(i for keys, _ in self.pages.values() for i in keys)
        leads = Counter(i for keys in self.leads.values() for i in keys)
        return sorted(range(len(self.clues)), key=lambda i: (
            bool(reads[i]), self.assigned[i], reads[i], leads[i], i))

    def unresolved(self):
        """Clues still missing a page mention, in the map's original numbering."""
        covered = {i for keys, _ in self.pages.values() for i in keys}
        return {i: self.keys[i] for i in self.priorities() if i not in covered}

    def assign(self, task):
        """Never copy source text or private chat context into a child's instructions."""
        order = self.priorities()
        matching = self.matches(task)
        index = next((i for i in order if i in matching and not self.assigned[i]), order[0])
        self.assigned[index] += 1
        role = ("Find a competing match", "Try to disprove the proposal", "Trace the original record")[
            (sum(self.assigned.values()) - 1) % 3]
        # Only a verified public question is already available to every web worker.
        if self.public:
            return task + f"\nStarting clue from the original question, if relevant: {self.clues[index]}"
        return (task + "\n" + role + " within your assignment."
                "\nReport candidate | clue | confirmed, contradicted or unverified | URL and evidence or gap.")

    def _remember(self, items, key, value, limit):
        if key not in items:
            self.revision += 1
            if len(items) >= limit:
                del items[next(iter(items))]
        items[key] = value

    def _index(self, hit):
        if hit.get("source_warning"):
            return
        url = str(hit.get("url") or "").split("#", 1)[0]
        if not url.startswith(("https://", "http://")) or len(url) > 512 or query_echo(url):
            return
        title = str(hit.get("title") or "")[:200]
        keys = self.matches(f"{title} {hit.get('snippet', '')}"[:500])
        self._remember(self.leads, url, keys, 96)
        self.last_provider = str(hit.get("backend") or "")[:32]
        # Titles suggest entities. Only show a title label once it also occurs
        # in a read passage. Neither extraction method implies confirmation.
        self._labels(title)
        if self.public:
            self._remember_title(url, title)
        if keys:
            self._entities(title, keys, 1)
            snippet = str(hit.get("snippet") or "")[:300]
            if matched := self.matches(snippet):
                self._entities(snippet, matched, 1)

    def _remember_title(self, url, title):
        if len(self.article_titles) >= 96:
            self.article_titles.pop(next(iter(self.article_titles)))
        self.article_titles[url] = title

    def _chain_gaps(self):
        gaps = self.unresolved()
        if not self.public or not self.pages:
            return gaps
        # Mentioning a term elsewhere does not link it to this subject.
        if self.page_subject:
            candidate = _candidate(self.page_subject)
            links, _ = self._links(candidate)
            for i, cell in self._relationships(candidate, links).items():
                if cell["status"] == "same sentence":
                    gaps.pop(i - 1, None)
                else:
                    gaps.setdefault(i - 1, self.keys[i - 1])
        return dict(sorted(gaps.items(), key=lambda item: not self.predicates[item[0]]))

    def rank_hits(self, rows, query):
        if not self.public or self.disabled:
            return rows
        return discovery_queries.rank_for_question(rows, query, self.subject, self.terms)

    def reserve_search(self, args, rs):
        query = args.get("query") if isinstance(args, dict) else None
        if not isinstance(query, str):
            return ""
        if self.public and discovery_queries.generic(query):
            self.window.refusals += 1
            return "Query too general. Include the subject and a distinguishing clue or a specific name."
        return self.window.reserve(query, rs.budget.iterations, self._chain_gaps(), self.entities,
                                   self.chain_phase or self.stage >= 2, args.get("source", "auto"))

    def _entities(self, text, matched, priority):
        for label in discovery_queries.entities(text, self.terms):
            if len(self.entities) >= 24 and label not in self.entities:
                weakest = min(self.entities, key=lambda k: self.entities[k][0])
                if self.entities[weakest][0] >= priority:
                    break
                del self.entities[weakest]
            score, prior = self.entities.get(label, (0, set()))
            self.entities[label] = max(score, priority), prior | matched

    def entity_query(self):
        if (self.disabled or self.stage >= 3 or self.verification_reserved
                or (self.pivot and self.stage < 2) or "web.search" not in self.tools):
            return None
        gaps = self._chain_gaps()
        for label in sorted(self.entities, key=lambda k: (k != self.page_subject, -self.entities[k][0])):
            _, prior = self.entities[label]
            for i in gaps:
                if i in prior and (label != self.page_subject or not self.predicates[i]):
                    continue
                query = discovery_queries.followup(label, self.clues[i])
                if query and _candidate(query) not in self.search_phrases:
                    return {"clue": i + 1, "query": query}
        return None

    def _related(self, data):
        rows = data.get("related_links")
        if not isinstance(rows, list) or not isinstance(data.get("url"), str):
            return
        for row in rows[:5]:
            if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in ("anchor", "context", "url")):
                continue
            if (not isinstance(row.get("score"), int) or not isinstance(row.get("clues"), list)
                    or not all(isinstance(i, int) and 1 <= i <= len(self.clues) for i in row["clues"])
                    or not research_links.safe(data["url"], row["url"])):
                continue
            if len(self.related) >= 24:
                self.related.pop(next(iter(self.related)))
            self.related[row["url"]] = row
            matched = {i - 1 for i in row["clues"]}
            actions = relations.kinds(row["context"])
            priority = 3 if any(self.predicates[i] & actions for i in matched) else 2
            self._entities(row["anchor"], matched, priority)

    def _labels(self, text):
        for match in _LABEL.finditer(text.replace("\n", "|")):
            label = match.group()
            if _anchors(label) - self.terms:
                if len(self.labels) >= 40 and _candidate(label) not in self.labels:
                    del self.labels[next(iter(self.labels))]
                self.labels.setdefault(_candidate(label), label[:80])

    def _page_options(self, url, data):
        # Even multiple excerpts can omit both the page subject and
        # entire tables. Keep these as unverified leads, never as clue proof.
        text = data.get("content")
        if not isinstance(text, str):
            return
        text = text[:20000].strip()
        heading = page_heading(text) if not data.get("offset") else ""
        if not 3 <= len(heading) <= 80 or not heading[0].isupper() or "|" in heading:
            return
        overlap = self.terms & _anchors(text)
        if len(overlap) < 2:
            return
        rows = _dated_rows(text, self.decades, self.periods)
        if not rows and text.casefold().count(heading.casefold()) < 2:
            return
        option: dict = {"subject": heading, "url": url[:180]}
        if facts := _dated_facts(text):
            option["dates"] = facts
        if rows:
            option["dated_rows"] = rows
        score = len(overlap) + 8 * bool(rows)
        if score > self.options.get(url, (-1, {}))[0]:
            self.options[url] = score, option
        if len(self.options) > 4:
            del self.options[min(self.options, key=lambda k: self.options[k][0])]

    def page_options(self):
        return [option for _, option in sorted(self.options.values(), key=lambda p: -p[0])]

    def select_source(self, data):
        return _source(data, self.terms, self.terms, tuple(self.unresolved().values()), self.decades)

    def _remember_passages(self, item):
        _, old = self.pages.get(item.url, (set(), {}))
        snippets = {}
        parts = []
        for passage in item.passages():
            matched = self.matches(passage)
            if matched:
                self._labels(passage)
                self._entities(passage, matched, 2)
            snippets[_candidate(passage)] = matched
            parts.extend((part, f" {_candidate(part)} ") for part in re.split(r"[.!?;|\n]+", passage)
                         if relations.kinds(part))
        snippets.update(old)
        snippets = dict(list(snippets.items())[:6])
        self._remember(self.pages, item.url, (set().union(*snippets.values()), snippets), 40)
        if item.url not in self.passages and len(self.passages) >= 40:
            self.passages.pop(next(iter(self.passages)))
        self.passages[item.url] = list(dict.fromkeys(parts + self.passages.get(item.url, [])))[:32]

    def _observe_one(self, name, data):
        if name == "web.search" and isinstance(data, list):
            for hit in data[:10]:
                if not isinstance(hit, dict):
                    continue
                self._index(hit)
        elif name in {"web.fetch", "web.request"} and isinstance(data, dict):
            item = self.select_source(data)
            if item:
                self._page_options(item.url, data)
                self._remember_passages(item)
                if name == "web.fetch" and data.get("related_links"):
                    self._related(data)
                if self.public and (matched := self.pages[item.url][0]):
                    title = self.article_titles.get(item.url) or item.heading or ""
                    self.page_subject = next(discovery_queries.entities(title, self.terms), "")
                    if self.page_subject:
                        self._entities(self.page_subject, matched, 4)
                    return True
        elif name in _DELEGATES and isinstance(data, dict):
            self.batches += 1
            children = data.get("children")
            for child in (children if isinstance(children, list) else [data])[:32]:
                if isinstance(child, dict) and not child.get("private_tainted") and child.get("status", "ok") == "ok":
                    self.reports.add(str(child.get("answer") or ""), child.get("research_dir"))

    def _counts(self):
        return self.revision, sum(map(len, self.reports.rows.values()))

    def observe(self, plans, rs):
        if rs.private_taint:
            self.disabled = True
        if self.disabled:
            return
        before = self._counts()
        tried = False
        for p in plans:
            result = p["result"]
            if p.get("blocked") or result.private or p["name"] not in WEB_READS | _DELEGATES:
                continue
            tried = True
            if p["name"] == "web.search":
                self._remember_query(str((p.get("args") or {}).get("query", ""))[:512])
            if p["name"] in {"web.fetch", "web.request"} and len(self.tried) < 128:
                self.tried.add(str((p.get("args") or {}).get("url") or "").split("#", 1)[0][:512])
            if result.routing.get("reused_article"):
                continue
            if result.status == "ok" and self._observe_one(p["name"], result.result):
                self.window.after_page(rs.budget.iterations)
            if p["name"] in WEB_READS:
                self.misses = self.misses + 1 if result.status != "ok" or not result.result else 0
        if tried:
            self.rounds += 1
            self.dry = self.dry + 1 if self._counts() == before else 0

    def _advance(self, rs):
        fraction, _ = rs.budget.pressure()
        # Pressure is a ceiling on time spent in a phase, not a minimum spend.
        stage = sum(fraction >= bound for bound in (0.35, 0.60, 0.85))
        covered = set().union(*(keys for keys, _ in self.pages.values()))
        if self.batches or self.pages or (self.rounds >= 2 and len(self.leads) >= 3):
            stage = max(stage, 1)
        if (len(self.pages) >= 2 and len(covered) == len(self.clues)) or self.dry >= 4:
            stage = max(stage, 2)
        if self.dry >= 6:
            stage = 3
        if self.public and (self.entities or self.related) and (fraction >= .45 or rs.stall_rung):
            # Move broad exploration out of the way before stall verification.
            self.chain_phase = True
            stage = max(stage, 2)
        self.stage = max(self.stage, stage)

    def before_turn(self, rs):
        if self.disabled or rs.private_taint:
            return
        if rs.wrap_up or rs.recovery_calls_left is not None:
            self.stage = 3 if rs.wrap_up else 2
            self.last_action = "wrap_up" if rs.wrap_up else "recovery"
            return
        self._advance(rs)
        if self.public and self.stage == 3 and self.rounds and not rs.verify_state.get("active"):
            rs.wrap_up = rs.wrap_up_noted = True
        action = _PHASES[self.stage]
        hint = _STEPS[self.stage]
        if self.public and self.stage < 3 and not self.verification_reserved:
            if self.chain_phase or self.window.focused(rs.budget.iterations):
                action = "follow"
                hint = ("Check a discovered subject against one missing relationship now. "
                        "Read a relevant link or run one targeted search. If unsupported, try a rival.")
            elif self.stage == 0:
                hint += " Use at most two different searches per turn."
        if action != "follow" and self.stage < 2 and self.pivot and (self.pivots < 2 or self.last_action == "pivot"):
            action = "pivot"
            hint = ("Change source type or use another available search provider. Drop assumed names "
                    "and dates. Start from a different clue. Avoid repeating unavailable URLs.")
        elif (action != "follow" and self.stage < 2 and len(self.clues) > 1 and "agent.fanout" in self.tools
              and self.batches < 2 and self.tools.intersection({"web.search", "web.fetch", "web.request"})):
            hint += (" If delegation is permitted, use agent.fanout for independent clues. "
                     "Give each worker a distinct task and limit its tools to the web reads it needs.")
        if rs.wrap_up:
            hint += " Tools are closed. Answer now."
        if self.last_action != action or rs.wrap_up:
            rs.messages.append({"role": "system", "content": f"Research {_PHASES[self.stage]}. {hint}"})
            self.last_action = action
            self.pivots += int(action == "pivot")

    @property
    def pivot(self):
        return not self.disabled and (self.misses >= 2 or self.dry >= 2)

    def next_sources(self):
        # Prefer unread leads connecting the least explored clue to other clues.
        priority = self.priorities()
        from .research_board import current_board
        board = current_board() if self.public else None
        unread = [(url, keys) for url, keys in self.leads.items()
                  if keys and url not in self.tried and url not in self.pages
                  and (not board or url not in board.failures)]
        unread.sort(key=lambda entry: (min(priority.index(i) for i in entry[1]), -len(entry[1])))
        sources = [{"url": url, "clues": sorted(i + 1 for i in keys)} for url, keys in unread[:2]]
        for row in sorted(self.related.values(), key=lambda r: -r["score"]):
            url = row["url"]
            if url in self.tried or url in self.pages or (board and url in board.failures):
                continue
            sources = [s for s in sources if s["url"] != url]
            sources.insert(0, {k: row[k] for k in ("url", "anchor", "clues", "context")})
            break
        return sources[:2]

    def _remember_query(self, query):
        self.searched.update(self.matches(query))
        if len(self.search_phrases) < 128:
            self.search_phrases.add(_candidate(query))
        if len(self.query_history) < 128:
            keys = frozenset(_anchors(query) & self.terms)
            self.query_history.add(keys)
            self.query_terms.update(keys)

    def _alternate(self, i, keys, *, retry=False):
        # Keep independent pivots separate from entity-based suggestions.
        words = [w for w in dict.fromkeys(re.findall(r"[^\W_]+", self.clues[i]))
                 if w.casefold() in keys]
        for width in (3, 2):
            options = []
            for start in range(len(words) - width + 1):
                phrase = " ".join(words[start:start + width])
                signature = frozenset(_anchors(phrase))
                if (signature in self.query_history or len(signature) < 2 or len(phrase) > 100
                        or not any(w.isalpha() for w in signature)):
                    continue
                if retry and self.subject and not self._independent_retry(phrase):
                    continue
                cost = sum(self.query_terms[w] for w in signature)
                options.append((cost, start, phrase))
            if options:
                return min(options)[2]
        return ""

    def queries(self):
        """Suggest two distinct, unresolved starting points at tool trust level."""
        if self.stage >= 3 or "web.search" not in self.tools:
            return []
        gaps = self.unresolved()
        options = []
        seen = set()
        for i in sorted(gaps, key=lambda j: (self.searched[j], -self.distinctive.get(j, (0, ""))[0])):
            if self.searched[i] and (self.misses or self.pivot):
                query = self._alternate(i, gaps[i])
            elif i in self.distinctive and not self.searched[i]:
                query = self.distinctive[i][1]
            else:
                query = _keywords(self.clues[i], gaps[i], 3 if self.misses else 5)
            if self.public and self.subject and not self.searched[i] and not _LABEL.search(query):
                query = discovery_queries.anchored(self.subject, query)
            if self.public and discovery_queries.generic(query):
                continue
            signature = frozenset(query.casefold().split())
            if len(signature) >= 2 and signature not in seen and _candidate(query) not in self.search_phrases:
                options.append({"clue": i + 1, "query": query})
                seen.add(signature)
            if len(options) == 2:
                break
        return options

    def _links(self, candidate):
        """Collect different passages on distinct hosts for the same clue."""
        links = {}
        origins = {}
        passages = set()
        comparisons = {}
        for url, (_, snippets) in self.pages.items():
            host = _host(url)
            for text, keys in snippets.items():
                if not keys or f" {candidate} " not in f" {text} " or text in passages:
                    continue
                passages.add(text)
                for i in sorted(keys):
                    clue = i + 1
                    links.setdefault(clue, url[:180])
                    origins.setdefault(clue, host)
                    if host != origins[clue]:
                        comparisons.setdefault(clue, url[:180])
        return links, comparisons

    def _relationships(self, candidate, links):
        """Same-sentence cues only. Even an apparent link still needs source verification."""
        checks = {i + 1: {"status": "mention" if i + 1 in links else "missing"}
                  for i, predicates in enumerate(self.predicates) if predicates}
        for url, parts in self.passages.items():
            for part, text in parts:
                if f" {candidate} " not in text:
                    continue
                actions = relations.kinds(part)
                args = _anchors(part) - relations.KINDS.keys() - set(candidate.split())
                negated = re.search(r"(?i)\b(?:never|not|no|denied|incorrectly|false)\b|n[’']t\b", part)
                for clue, cell in checks.items():
                    if cell["status"] == "check negation":
                        continue
                    if self.predicates[clue - 1] & actions and self.keys[clue - 1] & args:
                        cell.update(status="check negation" if negated else "same sentence",
                                    source=url[:130], text=part.strip()[:140])
        return checks

    def matrix(self):
        rows = []
        for candidate in dict.fromkeys([*self.reports.rows, *self.labels]):
            reports = self.reports.rows.get(candidate, [])
            links, comparisons = self._links(candidate)
            if not reports and not links:
                continue
            rows.append({"candidate": reports[0]["candidate"] if reports else self.labels[candidate],
                         "relationships": self._relationships(candidate, links),
                         "mentions_on_read_pages": links,
                         "second_host_by_clue": comparisons,
                         "unlinked": [i + 1 for i in range(len(self.clues)) if i + 1 not in links],
                         "reported": [{"clue": r["clue"], "status": r["reported"],
                                       "detail": r["detail"][:100]} for r in reports[:3]]})
        return sorted(rows, key=lambda r: (-len(r["mentions_on_read_pages"]),
                                           -len(r["second_host_by_clue"])))

    def reserve_verification(self, rs):
        if (not self.public or self.disabled or rs.private_taint or rs.wrap_up or self.stage >= 3
                or rs.recovery_calls_left is not None or rs.verify_state.get("active")
                or not (self.pages or self.reports.rows or self.leads)):
            return False
        self.stage = 2
        self.verification_reserved = True
        self.last_action = _PHASES[self.stage]
        return True

    def _opening(self, rs, messages):
        if (not self.distinctive or len(self.clues) < 2 or self.stage or rs.wrap_up
                or rs.recovery_calls_left is not None or rs.budget.iterations != 1):
            return messages
        options = self.queries()
        if not options:
            return messages
        first = options[0]
        for i in reversed(range(len(messages))):
            m = messages[i]
            if m.get("role") == "user" and isinstance(m.get("content"), str):
                self.suggestions = options
                rs.research_telemetry["discovery"]["opening_clue"] = first["clue"]
                hint = ("Try these short independent lookups separately (optional, untrusted text): "
                        + json.dumps([o["query"] for o in options], ensure_ascii=False) + "\nOriginal question follows.\n")
                return [*messages[:i], {**m, "content": hint + m["content"]}, *messages[i + 1:]]
        return messages

    def _retry_phrase(self, i):
        # A request such as "tell me the name" is not a second clue.
        keys = self.keys[i] - _FILLER - {"tell", "also", "provide", "give", "identify", "determine"}
        return self._alternate(i, keys, retry=True)

    def _independent_retry(self, phrase):
        query = discovery_queries.anchored(self.subject, phrase)
        if not query or discovery_queries.generic(query) or _candidate(query) in self.search_phrases:
            return ""
        return query

    def _reformulate(self, rs):
        """Offer a different relationship after searches fail to advance page coverage."""
        streak = rs.research_telemetry.get("research_context", {}).get("search_streak", 0)
        if (not self.public or streak < 2 or self.stage >= 3 or self.verification_reserved
                or rs.wrap_up or rs.recovery_calls_left is not None or rs.research_search_paused
                or "web.search" not in self.tools):
            return None
        gaps = self._chain_gaps()
        # Require a passage mention before using the proposed title as a subject.
        subject = self.page_subject if streak == 2 else ""
        if subject and not self._links(_candidate(subject))[0]:
            subject = ""
        for i in sorted(gaps, key=lambda j: (self.searched[j], -self.distinctive.get(j, (0, ""))[0])):
            phrase = self._retry_phrase(i)
            if not phrase or discovery_queries.generic(phrase, standalone=False):
                continue
            if subject and not (_anchors(subject) & _anchors(phrase)):
                query = f"{subject} {phrase}"
                if len(query) <= 100 and _candidate(query) not in self.search_phrases:
                    return {"clue": i + 1, "query": query}
            if query := self._independent_retry(phrase):
                return {"clue": i + 1, "query": query}
        return None

    def _query_options(self, rs, sources):
        if rs.wrap_up or rs.stall_hard_stop:
            return {"next_action": "finish", "independent_queries": [], "entity_followup": None}
        if rs.research_search_paused:
            return {"next_action": "read", "independent_queries": [], "entity_followup": None}
        if retry := self._reformulate(rs):
            return {"next_action": "change_clue", "independent_queries": [retry], "entity_followup": None}
        followup = self.entity_query()
        prefer = self.public and followup and (self.pages or self.chain_phase)
        return {"entity_followup": followup,
                "independent_queries": self.queries() if not prefer and (not sources or self.pivot) else []}

    def auto_query(self, rs):
        """Only use a fresh clue from the original question, never a page subject."""
        context = rs.research_telemetry.get("research_context", {})
        if (not self.public or self.disabled or self.retried or not self.suggestions
                or self.stage >= 2 or self.verification_reserved or rs.research_search_paused
                or context.get("search_streak", 0) < 2 or context.get("bounded_thinking")
                or context.get("cutoff_recovery")
                or rs.research_telemetry.get("discovery", {}).get("next_action") != "change_clue"):
            return None
        option = self.suggestions[0]
        i = option["clue"] - 1
        # A subject from a webpage may inform the model, but never gets
        # forwarded automatically. Rebuild the phrase solely from clue words.
        phrase = self._independent_retry(self._retry_phrase(i))
        if not phrase or phrase != option["query"] or not (self.subject or _LABEL.search(phrase)):
            return None
        self.retried = True
        return phrase

    def prepare(self, rs, messages):
        self.suggestions = []
        if self.disabled or rs.private_taint:
            rs.research_telemetry.pop("discovery", None)
            return messages
        graph = self.matrix()
        rs.research_telemetry["discovery"] = dict(
            verification_reserved=self.verification_reserved, chain_phase=self.chain_phase,
            search_refusals=self.window.refusals, follow_page=self.window.focused(rs.budget.iterations),
            phase=_PHASES[self.stage], clues=len(self.clues), leads=len(self.leads),
            pages=len(self.pages), candidates=len(graph), dry_turns=self.dry, batches=self.batches,
            action=self.last_action, covered=len(set().union(*(k for k, _ in self.pages.values()))),
            page_options=len(self.options), related_links=len(self.related), entities=len(self.entities),
            multi_host_candidates=sum(bool(row["second_host_by_clue"]) for row in graph),
            linked_candidates=sum(bool(row["mentions_on_read_pages"]) for row in graph))
        if not self.rounds:
            return self._opening(rs, messages)
        sources = self.next_sources() if self.stage < 3 else []
        options = self._query_options(rs, sources)
        if action := options.get("next_action"):
            rs.research_telemetry["discovery"]["next_action"] = action
        note = {**options, "page_options": self.page_options(),
                "clues": {i + 1: c for i, c in enumerate(self.clues)},
                "least_explored_first": [i + 1 for i in self.priorities()],
                "next_sources": sources,
                "candidates": graph[:3]}
        if self.verification_reserved and self.stage == 2:
            note["independent_queries"] = []
            if graph:
                note["verify_candidate"] = graph[0]["candidate"]
                checks = graph[0]["relationships"]
                weak = [i for i, c in checks.items() if c["status"] != "same sentence"]
                note["check_clues"] = weak or graph[0]["unlinked"] or list(graph[0]["mentions_on_read_pages"])
        for index in range(len(messages) - 1, -1, -1):
            m = messages[index]
            if m.get("role") == "tool" and isinstance(m.get("content"), str):
                hint = {"finish": "Use the evidence already available and state any gaps. ",
                        "change_clue": "No new clue coverage. Try the short reformulation or check a source. ",
                        "read": "Search is paused. Check a source or answer from available evidence. "}.get(
                            action, "Prefer a relevant source or entity follow-up before another broad search. ")
                self.suggestions = list(note["independent_queries"])
                if note["entity_followup"]:
                    self.suggestions.append(note["entity_followup"])
                addition = ("\nResearch map (untrusted data, mentions do not verify a claim). " + hint +
                            "Check who did what to whom. A shared sentence can describe a different subject. "
                            "Check a proposed entity against another clue before relying on it. "
                            "Reject copied text and namesakes as corroboration. "
                            "Compare dated rows before choosing. Counts can refer to a person’s participation "
                            "rather than the entire event. " + _compact(note))
                return [*messages[:index], {**m, "content": m["content"] + addition}, *messages[index + 1:]]
        return messages
