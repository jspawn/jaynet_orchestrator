"""Isolated subprocess worker for `doc.index(action="build")`.

Running `PageIndexClient.submit_document()` in its own process group (via
`runtime.proc.run`) ensures a pathological PDF parser spin or stalled indexing
pass can always be terminated cleanly with SIGTERM/SIGKILL — Python threads
inside `asyncio.to_thread` cannot be killed and would otherwise pin a CPU core
in `jaynet-web` indefinitely.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

RESULT_PREFIX = "__PAGEINDEX_RESULT__:"
ERROR_PREFIX = "__PAGEINDEX_ERROR__:"


def _parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Isolated PageIndex build worker")
    ap.add_argument("--model", required=True)
    ap.add_argument("--storage-path", required=True)
    ap.add_argument("--api-base", required=True)
    ap.add_argument("--pdf", required=True)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    api_key = os.environ.get("PAGEINDEX_API_KEY") or "sk-local"
    try:
        from pageindex import PageIndexClient

        Path(args.storage_path).mkdir(parents=True, exist_ok=True)
        client = PageIndexClient(index={
            "model": args.model,
            "storage_path": args.storage_path,
            "backend": {"api_base": args.api_base, "api_key": api_key},
        })
        out = client.submit_document(args.pdf)
        payload = dict(out) if isinstance(out, dict) else {}
        doc_id = payload.get("doc_id") or payload.get("id")
        if doc_id and not (payload.get("pages") or payload.get("num_pages")
                           or payload.get("page_count")):
            try:
                meta = client.get_document(doc_id)
                if isinstance(meta, dict):
                    pages = meta.get("pageNum") or (
                        (meta.get("result") or {}).get("pageNum")
                        if isinstance(meta.get("result"), dict) else None)
                    if pages is not None:
                        payload["pages"] = pages
            except Exception as meta_exc:
                sys.stderr.write(f"pageindex get_document meta lookup failed: {meta_exc}\n")
        sys.stdout.write(f"\n{RESULT_PREFIX}{json.dumps(payload, default=str)}\n")
        sys.stdout.flush()
        return 0
    except Exception as exc:
        err = {"error": str(exc), "type": type(exc).__name__}
        sys.stdout.write(f"\n{ERROR_PREFIX}{json.dumps(err, default=str)}\n")
        sys.stdout.flush()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
