# Mutation testing

Mutation testing ("mutant testing") injects small bugs (mutants) into the
target repo's own code and checks whether its pytest suite catches them: a
failing run **kills** the mutant, a passing run means the mutant **survived**
— a test gap. The **mutation score** measures test *quality*; coverage only
measures execution. It complements fuzzing: fuzzing finds crashes, mutation
testing grades whether tests/harnesses would catch bugs.

## Two phases

| | Phase 1 — quick (PR stage) | Phase 2 — deep (nightly worker) |
| --- | --- | --- |
| Budget | 120s default (`mutation.seconds`) | 3600s default (`MUTATION_NIGHTLY_BUDGET_S`) |
| Scope | changed modules only | full repo |
| Runs | per PR job, before the bot comment | nightly per target, one at a time |
| Pre-check | pytest `--co` collection check (fail-fast, ≤90s) | same |
| Cache | per-SHA: same commit reuses the report | persistent checkout, mutmut resumes |
| Comment label | "Mutation (quick pass)" | "Mutation (full baseline)" |

The quick pass answers within a couple of minutes (varying with the suite:
collection time is suite-dependent), flags obvious mistakes in the diff, and
labels partial results. The nightly pass does the deep full-repo work.

Engine: **mutmut**, pinned (`MUTMUT_VERSION`, default `3.8.1`), installed at
run time into the target repo's venv (pytest arrives as a mutmut dependency —
we never install a bare unpinned pytest that could fight the repo's pin).
Score semantics follow mutmut's own badge formula, verified in the 3.8.1
wheel source: `score = (killed + timeout) / (total - skipped) * 100`.

## What shipped (US-002…US-006)

| Piece | File(s) | Role |
| --- | --- | --- |
| Executor | `deploy/scripts/mutation_score.py` | mutmut wrapper: venv, config inject, budget kill, report (`mutation.json`), LLM-mutant execution |
| Nightly worker | `deploy/scripts/mutation_worker.py` | Queue consumer + nightly scheduler; persistent per-repo checkout so mutmut resumes incrementally |
| Nightly service | `deploy/docker-compose.mutation.yml`, `docker/Dockerfile.mutation`, `env/mutation.env.example` | `cf-mutation-worker` (`cpus: 2.0`; same companion-file pattern as the runner/llm-worker) |
| LLM mutant generation | `deploy/scripts/llm_mutant_generate.py` | LLMorpheus-style placeholder prompts over `review.diff`; every candidate AST-validated before use |
| LLM survivor triage | `deploy/scripts/llm_mutant_triage.py` | Classifies survivors (actionable / likely-equivalent / dead-code); fail-open |
| PR comment section | `publish_findings.py` (`## Mutation`) | Single-comment contract preserved; section appears only when the stage ran |
| Harness evidence | `propose_harness.py` + `open_harness_pr.py --body-extra` | Harness PR body gains a Mutation-evidence line (opt-in `mutation.gate`) |
| Self-test | `scripts/mutation_selftest.sh` + `tests/fixtures/mutation_selftest/` | Known-outcome fixture: ≥1 killed, ≥1 surviving |

## Triggers and skipping (no wasted work)

- **Quick pass**: runs automatically on PRs for opted-in targets; results are
  cached **per commit SHA** — re-running the same commit reuses the report
  (marked "cached" in the comment). Only changed code is ever mutated.
- **Nightly pass**: the scheduler compares each repo's remote HEAD SHA with
  the SHA of its last result; unchanged repos are skipped entirely (logged).
  Only `budget_interrupted` runs re-enqueue on an unchanged SHA (mutmut
  resumes where it stopped).

### Triggering a deep run from GitHub: `/cf-mutation-full`

Comment `/cf-mutation-full` (first token of the first line) on any installed
repo's PR or issue. The GitHub App verifies the commenter has **write access**
(collaborator-permission API — drive-by outsiders are rejected with a bot
reply), enqueues a forced full-scope baseline, and acknowledges on the same
thread. Duplicate commands while a run for that repo is already pending are
acknowledged and ignored.

For humans and agents alike:

```bash
gh pr comment 63 --repo WiredMind2/AnimeManager --body "/cf-mutation-full"
# or on an issue:
gh issue comment 12 --repo WiredMind2/AnimeManager --body "/cf-mutation-full"
```

**App requirement:** the App's webhook must subscribe to **Issue comments**
(`issue_comment`). New Apps created from `deploy/github/app/app-manifest.yml`
already include it; the existing App needs the checkbox flipped once
(GitHub → Settings → Developer settings → GitHub Apps → ClusterFuzz Local →
Permissions & events → Event subscriptions → Issue comments). Without it the
command is a silent no-op.

**Server-side alternative** (no GitHub round-trip):

```bash
docker exec clusterfuzz-cf-mutation-worker \
  python3 /opt/clusterfuzz/deploy/scripts/mutation_worker.py \
  --enqueue-full WiredMind2/AnimeManager
```

Both paths write the same forced job (`force: true`) to `MUTATION_QUEUE_DIR`,
bypassing the unchanged-SHA skip. Dropping a raw job file with `"force": true`
into that queue is equivalent.

## Enabling it

Per target repo in `deploy/targets/<id>.yaml` (env wins over YAML, but
`MUTATION_PR_ENABLED` is deliberately absent from `env/mutation.env.example`
so one container-wide var cannot flip every target on at once):

```yaml
mutation:
  enabled: true      # PR-time diff-scoped mutation runs (default: off)
  seconds: 300       # wall-clock budget for the PR stage (default 300)
  llm_mutants: true  # also execute LLM-proposed mutants (default: off)
  gate: true         # harness proposals carry mutation evidence (default: off)
  nightly: true      # include in the nightly baseline queue (worker reads this)
```

Nightly worker:

```bash
cp env/mutation.env.example env/mutation.env   # add GITHUB_TOKEN only for private targets
cd deploy
docker compose -f docker-compose.mutation.yml --env-file env/mutation.env \
  up -d --build cf-mutation-worker
# results: /data/mutation_results/<slug>/latest.json + history.jsonl
```

The scheduler enqueues at most one full run per repo per `MUTATION_NIGHTLY_HOURS`
(default 24). Jobs are files in `/data/mutation_queue` (claim/rename pattern);
the heartbeat file `worker-heartbeat` feeds the compose healthcheck.

## How the PR stage works (when enabled)

1. `llm_repo_review` writes `review.diff` (as today).
2. Changed `.py` paths → mutmut `only_mutate` globs + positional mutant-name
   wildcards (`shared/calc.py` → `shared.calc*`). Module-level granularity:
   mutants of unchanged functions in changed modules are included.
3. `mutation_score.py` runs `python -m mutmut run --max-children N` under the
   wall-clock budget. mutmut's baseline stats pass runs the whole suite once
   first, so very slow suites can consume the budget before any mutant is
   tested — the report then shows `partial` accounting instead of a misleading
   score.
4. Budget kill: the whole mutmut process group gets SIGINT (mutmut's interrupt
   path keeps state consistent for resume), SIGKILL only after a 20 s grace.
5. `export-cicd-stats` → counters; `results --all` → survivors + partial
   scoring; `show <key>` → survivor diffs (≤5, 2000 chars each).
6. Optional LLM mutants (each applied/reverted with `PYTHONDONTWRITEBYTECODE=1`
   and `__pycache__` clearing so stale bytecode cannot fake a "survived"):
   baseline suite must pass first, per-mutant pytest timeout, invalid mutants
   recorded and skipped. LLM counts are reported **separately** and never
   folded into the mutmut score.
7. `llm_mutant_triage.py` classifies survivors (fail-open like
   `llm_crash_triage.py`; `@`-handles neutralized, lengths capped).
8. `publish_findings.py` appends the `## Mutation` section to the existing
   single bot comment. Any failure degrades the section, never the job.

## First-live-run checklist (mutmut needs POSIX fork — not runnable on Windows)

1. `bash deploy/scripts/mutation_selftest.sh` → must print `selftest PASS`.
2. Start the worker compose service and watch one nightly job:
   `docker logs -f clusterfuzz-cf-mutation-worker`; confirm `latest.json`.
3. Flip `mutation.enabled: true` on one small pilot target; open a one-line PR
   and confirm the `## Mutation` section appears in the bot comment.
4. Only then enable `gate:` / `llm_mutants:` on that pilot.

## Known limitations & design decisions

- **pytest-only, fork-only**: mutmut 3.x runs pytest and `os.fork` — Linux
  containers only; non-Python (libFuzzer/demo) targets skip the stage.
- **Target repos need a `tests/` (or `test/`) pytest suite**; without one the
  section reports `no_tests` rather than a fake 0%.
- **mutmut config**: only CWD's `pyproject.toml` (preferred even when the
  section is absent) or `setup.cfg` — we inject-and-restore our section,
  validated by tomllib; if a repo already defines its own mutmut config we
  respect it (and refuse to run scoped when its `mutants_dir` is absolute or
  contains `..`). We never set `mutants_dir`: mutmut hardcodes stats/resume
  paths relative to CWD, so the default `./mutants` is the supported layout.
- **Budget semantics**: `total` also counts never-tested mutants, so after a
  budget interrupt the badge score reads low; the report adds `partial_score`
  over only mutants that reached a final verdict and marks the section
  `partial (x/y checked)`.
- **Equivalent mutants** cap any score below 100% and are undecidable — gate
  on score *deltas*, never absolute thresholds.
- **LLM mutants are additive, not a replacement**: research says they detect
  ~1.8× more real-bug-like faults but are slower per mutant and dirtier
  (~+26pp non-compilable); generation is capped and every candidate must
  re-parse before execution.
- **Corpus replay against mutant builds ("fuzz the mutants") and LLM-proposed
  killing-test PRs are iceboxed** — see `docs/work/README.md`.
