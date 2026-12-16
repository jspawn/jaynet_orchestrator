# benchlab — public agent benchmarks as JayNet eval cases

Imports tasks from public agent benchmarks and converts them into eval cases
that run through the existing JayNet eval harness:

- **Terminal-Bench 4.1** (`harbor-framework/terminal-bench@v4.1.0`, Harbor
  format, Apache-2.0): containerized coding, systems, and ops tasks. At import,
  each task's `environment/Dockerfile` (or prebuilt `environment.docker_image`)
  is built/pulled into a cached podman image (`benchlab-tb-<name>-<hash>`),
  with short `FROM` image names automatically qualified. For tasks using
  Harbor's `separate` verifier mode (`tests/Dockerfile`), a cached verifier
  image (`benchlab-tb-<name>-v-<hash>`) is built too and receives the task's
  declared `artifacts` at grade time; single-container tasks stage `tests/`
  host-side under `benchlab/tests/<name>/` (never visible to the agent). The
  generated case carries `container: {image, workdir: /app, network}`
  plus `tags: [bench, tb, tb-4.1]` and `judge: false` (deterministic grading).
  At run time the eval runner starts the container over the case sandbox,
  routes `code.execute` INTO it, and the checker `podman cp`s `/tests` in,
  runs `bash /tests/test.sh`, and reads Harbor's `/logs/verifier/reward.txt`
  (or `reward.json`, falling back to exit code when neither exists — a zero
  reward fails even if `test.sh` exits 0). Tasks requiring GPUs (`gpus > 0`)
  are skipped automatically. **Multi-service tasks** (a `docker-compose.yaml`
  in `environment/` or the task root with more than one service) get
  `container.compose` + `client_service` (`main`, `client`, or first service).
  At import the task dir is staged to `benchlab/compose/<name>/`, sibling
  image names and `FROM` lines are rewritten to fully-qualified form and
  pre-pulled, and at run time the runner launches the stack under a unique
  per-run project (`MAIN_IMAGE_NAME` + override `image`/`container_name`) and
  tears it down with `down -v`. Requires `podman-compose` on the host; without
  it multi-service cases skip cleanly.
- **BrowseComp** (OpenAI Simple Evals, `browse_comp_test_set.csv`, public —
  **no token**): hard multi-hop web research questions whose problem and answer
  fields are decrypted per row with the row's canary key and graded
  deterministically via `expect.answer_exact_any` (`FINAL ANSWER:` marker,
  `tags: [bench, browsecomp]`, IDs `bc-0001..`). Maps to the `research`
  strength in the eval strength matrix.
- **BFCL v4** (Berkeley Function Calling Leaderboard, Apache-2.0, **no
  token**): the single-turn Python + live categories (`simple_python`,
  `multiple`, `parallel`, `parallel_multiple`, `irrelevance`, `live_simple`,
  `live_multiple`, `live_irrelevance`) as **stub-tool cases** — the run sees
  ONLY the row's function schemas as recording stubs, and grading is
  deterministic BFCL-style argument matching (`expect.tool_calls` against
  the trace; `judge: off`, so no judge spend or noise). Irrelevance rows
  pass when NO stub fires. Skipped upstream: java/JS (tree-sitter graders),
  multi_turn (stateful simulated backends), web_search/memory (Berkeley's
  execution environments), format_sensitivity (a re-run axis, not data).

## Enable and use

1. Enable in **Admin → Harness → Plugins** (builtin plugins are disabled by default).
2. Open the plugin's admin pane or ask the agent (or use the tools directly):
   - `bench.sources` — what's supported and already imported (`tb` 4.1,
     `browsecomp`, `bfcl`, plus any retired `legacy` TB 1.0 / GAIA cases).
   - `bench.fetch` — clone the Terminal-Bench 4.1 Harbor catalog
     (`harbor-framework/terminal-bench@v4.1.0`) into the data-dir cache
     (`benchlab/terminal-bench`). Replaces a stale clone cleanly.
   - `bench.import` — write eval YAMLs to the custom evals dir:
     - `source: "terminal-bench"` (default `limit: 25`, optional `tasks`
       allowlist) — requires **rootless podman**; images are cached by content
       hash so re-imports only rebuild changed tasks.
     - `source: "browsecomp"` (default `limit: 25`) — downloads the public CSV
       directly, no token required.
     - `source: "bfcl"` (default `limit: 15` per category) — downloads the
       public BFCL v4 JSON files directly, no token required.
   - **Clean legacy TB 1.0 / GAIA** (in the plugin admin UI,
     `POST /api/admin/plugins/benchlab/api/clean`) — removes retired
     `gaia-*.yaml` and pre-4.1 `tb-*.yaml` files from the custom evals dir
     while keeping `tb-4.1`, `bc-*`, `bfcl-*`, and your own cases.
3. Run the cases in **Admin → Eval**, and compare brains in **Benchmark**
   tab (tags `bench`, `tb`, `tb-4.1`, `browsecomp`, `bfcl`).

## Preview an import

In the Benchlab pane choose a source and **Max per category**, enter the
shared cap and click **Preview**. The table shows eligible, selected, new
and existing cases for each category. Change a row to override its cap,
enter zero to exclude it, or clear it to inherit the shared cap. **Max
overall** takes the first eligible cases across the source.

Terminal-Bench uses Harbor metadata and skips unsupported tasks before
counting. Preview requires a fetched catalog and builds no images. BFCL
uses its upstream categories. BrowseComp topics are estimates based on
keywords in the question alone. Each question goes in one group, with
ties resolved in a fixed order. Original row numbers, content and grading
stay unchanged, including the checks for public research.

The preview reads the upstream data once and reuses it for limit changes.
Refresh to download again. The latest selection expires after ten minutes
or when another Benchlab job starts. Import overwrites selected IDs only.
A smaller import does **not** remove other installed cases or shrink a
running suite. Build or write errors can reduce the final count.

For example, call `bench.import` with the following arguments and remove
`preview` to write the selected cases.

```json
{"source":"browsecomp","preview":true,"per_category":3,"category_limits":{"Sports":1,"Other":0}}
```

With `per_category`, an optional `limit` also caps the combined selection.
Existing `limit`-only calls keep their original behavior.

## Clean up installed cases

Choose **Clean up installed cases**, choose a benchmark and set the number
to **keep**. Preview compares installed YAML files with the current source.
BrowseComp and BFCL need network access for this check. Terminal-Bench uses
the fetched catalog without pulling or building images. Edited files,
symlinks and IDs that cannot be matched stay protected. The preview lists
protected IDs separately, so the final count can exceed your cap.

Review **IDs to archive** and confirm the batch. Only the confirmed files
move out of the active suite. No cases are imported. A per-category override
of zero archives all eligible cases in that category. Eval history, traces,
container images and staged tests remain in place. Wait for active evals
or Benchlab jobs to finish before archiving or restoring.

**Archived cases** lists saved batches across restarts. Restore returns
the original files only if their hashes still match and all destination
IDs are free. Batches live under `custom/evals/.benchlab-archive/` in the
data directory. Include that hidden folder in backups. The separate
legacy TB 1.0 / GAIA cleanup still deletes retired files permanently.

## Honesty note

These are **JayNet-condition runs**: the agent's own toolset and prompts, our
own budgets. Scores are comparable over time and across your own brain
variants — they are **not** leaderboard-official Terminal-Bench, BrowseComp,
or BFCL numbers. (BFCL cases come closest to the official single-turn
condition — same schemas, nothing else on the table — and Terminal-Bench 4.1
runs the real Harbor task containers and verifier scripts; remaining
divergences are the agent's `code.execute` + `fs.*` tool surface instead of a
raw TTY shell and JayNet's per-case wall-clock budgets.)

Upstream licenses apply to the imported task content: Terminal-Bench 4.1 and
BFCL v4 are Apache-2.0; BrowseComp is published under OpenAI's simple-evals
MIT license.
