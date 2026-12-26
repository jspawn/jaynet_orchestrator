"""web.extract — pull structured data off a web page into a JSON file.

Give a URL and a plain-language description of what to extract and where it sits
on the page; this runs the extraction in an isolated sub-agent (so the page's raw
content never bloats the caller's context) that fetches the page — rendering
JS-heavy sites when a plain fetch comes back thin — locates the described data,
builds JSON, validates that it parses, and saves it to a file. Only the file path
and a short report come back. It extracts what's actually on the page; it does not
invent values.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from runtime import eval_privacy
from runtime.tool_base import Tool, ToolContext, ToolResult
from runtime.workspace_io import open_regular

_TOOLS = ["web.fetch", "browser.screenshot", "code.run", "fs.write"]


def _fields(schema):
    """Recognize flat JSON examples and simple field lists. Leave prose alone."""
    try:
        obj = json.loads(schema)
    except (ValueError, RecursionError):
        obj = schema.strip(" []{}").split(",")
    if isinstance(obj, list) and obj and isinstance(obj[0], dict):
        obj = obj[0]
    if isinstance(obj, dict):
        return set(obj)
    if isinstance(obj, list) and all(isinstance(k, str) and re.fullmatch(r"[\w-]+", k.strip()) for k in obj):
        return {k.strip() for k in obj}
    return set()


def _present(value):
    if isinstance(value, dict):
        return any(_present(v) for v in value.values())
    if isinstance(value, list):
        return any(_present(v) for v in value)
    if isinstance(value, str):
        return value.strip().casefold() not in {"", "null", "unknown", "n/a", "not found", "unverified"}
    return value is not None


def _validate_file(directory, output, schema):
    target = directory / output
    if (Path(output).is_absolute() or not target.resolve().is_relative_to(directory)
            or target.is_symlink()):
        raise ValueError("unsafe extraction path")
    with open_regular(target) as handle:
        raw = handle.read(1_048_577)
    if len(raw) > 1_048_576:
        raise ValueError("extraction too large")
    obj = json.loads(raw)
    rows = obj if isinstance(obj, list) else [obj]
    fields = _fields(schema)
    if fields:
        return any(isinstance(row, dict) and any(_present(row.get(k)) for k in fields) for row in rows)
    return _present(obj)


def _public_output(policy, ctx, child, url, output, schema):
    if (policy.first or child.get("private_tainted") or url not in child.get("research_reads", [])
            or not policy.confined(ctx)):
        return None
    try:
        directory = Path(ctx.work_root).resolve() / child["research_dir"]
        if (directory not in policy.worker_roots or directory.resolve() != directory
                or directory.parent != Path(ctx.work_root).resolve()):
            return None
        if _validate_file(directory, output, schema):
            return str(Path(directory.name) / output)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        pass
    return None


class WebExtract(Tool):
    name = "web.extract"
    read_only = True
    description = (
        "Extract structured data from a web page into a JSON file. Give the `url` "
        "and `describe` what data to pull and where it is on the page (e.g. 'the "
        "pricing tiers in the table under Plans — name, monthly price, and included "
        "features', or 'every job listing's title, company, location, and posted "
        "date'). It fetches the page (rendering JS-heavy sites automatically), "
        "extracts the described data as JSON, validates that it parses, and saves it "
        "to a file to work with. Optionally pass `schema` (an example shape or field "
        "list) to fix the structure, `output` for the filename, and `render:true` to "
        "force the headless browser. For 'all X across N pages', pass `max_pages` "
        "(hard cap) — it then follows pagination ('next' links, ?page= patterns, or "
        "a `page_url` template with {page}) and merges every page into the file. "
        "Returns the file path and a short report — read "
        "the file for the data. It never invents values not present on the page."
    )
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "The page to extract from "
                                                     "(the start page when crawling)."},
            "describe": {"type": "string",
                         "description": "What data to extract and where it is on the page — "
                                        "the fields and the section, in plain language."},
            "schema": {"type": "string",
                       "description": "Optional example JSON shape or field list to fix the "
                                      "structure, e.g. '[{name, price, features[]}]'."},
            "output": {"type": "string",
                       "description": "Output filename (default 'extracted.json')."},
            "render": {"type": "boolean",
                       "description": "Force the headless browser (for heavily JS-rendered pages)."},
            "max_pages": {"type": "integer",
                          "description": "Crawl mode: follow pagination up to this many "
                                         "pages, merging records into one file (default 1 = "
                                         "single page)."},
            "page_url": {"type": "string",
                         "description": "Crawl mode: URL template with {page} for "
                                        "deterministic pagination, e.g. "
                                        "'https://x.com/jobs?page={page}'."},
            "start_page": {"type": "integer",
                           "description": "Crawl mode: first page number for page_url "
                                          "(default 1)."},
        },
        "required": ["url", "describe"],
    }

    async def execute(self, args: dict, ctx: ToolContext) -> ToolResult:
        try:
            pages = int(args.get("max_pages") or 1)
        except (TypeError, ValueError):
            pages = 1
        if pages > 1 or args.get("page_url"):
            # Crawl mode (absorbed web.crawl — same spawn-wrapped implementation).
            from .crawl import WebCrawl
            return await WebCrawl().execute(args, ctx)
        url = (args.get("url") or "").strip()
        describe = (args.get("describe") or "").strip()
        if not url or not describe:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error="both 'url' and 'describe' are required")
        from urllib.parse import urlparse

        from .search_fetch import video_host
        vh = video_host(urlparse(url).hostname or "")
        if vh:
            return ToolResult(
                status="error", result=None, tool_name=self.name,
                error=f"{vh} is a video platform — extraction only gets player "
                      "chrome and grinds for minutes. Use web.fetch on the URL "
                      "for title/description/metadata; the video content "
                      "itself (transcript, frames) is not accessible through "
                      "extraction — look for a transcript or article source "
                      "instead.")
        if getattr(ctx, "spawn", None) is None:
            return ToolResult(status="error", result=None, tool_name=self.name,
                              error="web.extract needs sub-agent spawning, unavailable here")
        output = (args.get("output") or "extracted.json").strip()
        schema = (args.get("schema") or "").strip()
        fetch_step = ("Use web.fetch js=true (headless browser) to load the page — "
                      "it is JS-heavy." if args.get("render") else
                      "Fetch it with web.fetch. If the page is JS-heavy or web.fetch "
                      "returns little usable content, retry with js=true.")
        validate_step = ("Validate it parses: run json.loads on the JSON string via "
                         "code.run (language=python). If it fails, fix it and re-validate.")
        if eval_privacy.current():
            fetch_step = "Fetch the public page with web.fetch without JS."
            validate_step = "Check the JSON structure and correct any missing brackets or quotes."
        schema_step = (f"Match this structure:\n{schema}\n" if schema else
                       "Use an array of objects for repeated records; pick short, "
                       "snake_case field names.\n")

        task = (
            "Extract structured data from a web page and save it as JSON.\n\n"
            f"URL: {url}\n"
            f"EXTRACT: {describe}\n\n"
            f"TARGET SHAPE: {schema_step}\n"
            "Steps:\n"
            f"1. {fetch_step}\n"
            "2. Locate exactly the data described. Ignore navigation, ads, cookie "
            "banners, and unrelated boilerplate.\n"
            "3. Build the JSON. Use null for a field that's genuinely missing; do "
            "NOT invent, guess, or fill in values that aren't on the page.\n"
            f"4. {validate_step}\n"
            f"5. Save the validated JSON to `{output}` with fs.write.\n"
            "6. Report back: the file path, how many records you extracted, the "
            "fields captured, and anything that was missing, ambiguous, or that you "
            "had to skip. Keep the report short — do NOT paste the whole dataset.\n"
        )
        child = await ctx.spawn(task, tools=_TOOLS, name="extractor")
        status = child.get("status")
        if (policy := eval_privacy.current()) and status in ("ok", None):
            saved = _public_output(policy, ctx, child, url, output, schema)
            if not saved:
                return ToolResult("error", None, tool_name=self.name,
                                  error="Unverified extraction. No readable source or no usable requested "
                                        "values in the saved JSON. Check the original document.")
            output = saved
        return ToolResult(
            status="ok" if status in ("ok", None) else "error",
            tool_name=self.name,
            result={
                "saved_to": output,
                "report": child.get("answer"),
                "files_changed": child.get("files_changed") or [],
                "sub_run_id": child.get("run_id"),
            },
            error=None if status in ("ok", None) else f"extraction sub-agent status: {status}")
