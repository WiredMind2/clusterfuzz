# Multi-repo PR fuzzing (minimal enable)

One local ClusterFuzz farm serves many repos.

**Preferred for “all repos by default”:** the Sourcery-style **GitHub App** ([github-app.md](github-app.md)) — install once on WiredMind2 with **All repositories**, webhook via host `fuzzing.tetrazero.com`, no thin workflow per target. Disable via App install settings, `github/app/deny-repos.txt`, or `.clusterfuzz.yml`.

**Actions fallback:** **one** self-hosted runner on `WiredMind2/clusterfuzz` + thin callers (`cf_enable_repo.sh --with-actions`). Personal accounts have no org runners, so that path uses **central `repository_dispatch`**. Do not leave App + thin workflow both enabled (duplicate jobs).

---

## GitHub App (default-on)

See [github-app.md](github-app.md). After the App + host tunnel are up, new PRs on installed repos are fuzzed **without** `cf_enable_repo.sh` and **without** a `deploy/targets/<slug>.yaml` — that YAML is **optional by default** (overrides only: engine, seconds, harness list + `covers:`, LLM knobs). Missing YAML → auto-detect engine, AST import coverage when harnesses exist, or harness-PR proposal when product code is uncovered.

Use `cf_enable_repo.sh` only when you want an intentional harness PR and/or a farm-side overrides file.

Pilots (`AnimeManager`, `OpenRouterClient`, `SkillsMaker`) are **App-only** (thin `fuzz-pr.yml` removed).

Optional target YAML harness shape:

```yaml
harnesses:
  - path: fuzz/is_safe_url_fuzzer.py
    covers:
      - shared/security.py
      - shared/security/**
```

`covers:` globs widen PR delta so product-code changes re-fuzz **only** matching harnesses. Without YAML, AST imports from `fuzz/*_fuzzer.py` fill the map.

---

## Enable script (optional overrides / harness scaffold)

`deploy/targets/<slug>.yaml` is **not** required for App PR jobs. The enable script is an opt-in helper:

### One-command enable

On this farm host:

```bash
cd /home/william/Documents/clusterfuzz/deploy

# Optional: harness scaffold + farm targets YAML + App notes (no thin workflow)
./scripts/cf_enable_repo.sh WiredMind2/MyProject

# Also open a farm PR for deploy/targets/<slug>.yaml
./scripts/cf_enable_repo.sh WiredMind2/MyProject --farm-pr

# Actions fallback only (sets vars; secrets require CLUSTERFUZZ_DISPATCH_TOKEN env)
CLUSTERFUZZ_DISPATCH_TOKEN=ghp_… \
  ./scripts/cf_enable_repo.sh WiredMind2/MyProject --with-actions

# options: --engine auto|atheris|libfuzzer   --no-scaffold   --dry-run
```

The script will (default):

1. Detect Python → Atheris / C++ → libFuzzer (or honor `--engine`)
2. Scaffold a harness under `fuzz/` if missing (LLM via tetrazero Grok, Ollama, or OpenRouter, fail-open to a static template)
3. Open an enablement PR on the target (**harness only** — no workflow)
4. Write `deploy/targets/<slug>.yaml` on this checkout (optional overrides for later jobs)
5. With `--farm-pr`, commit/push and open a PR on `WiredMind2/clusterfuzz` for that YAML

With `--with-actions` it additionally adds a thin dispatch workflow and Actions variables. Secrets are written **only** when `CLUSTERFUZZ_DISPATCH_TOKEN` is set in the environment (fine-grained PAT / installation token). The operator’s `gh auth token` is **never** copied automatically.

Merge the enablement PR, then open any PR on that project to exercise App fuzzing.

## Architecture

```
Preferred:
  Target repo PR
    → GitHub App webhook (fuzzing.tetrazero.com)
    → cf-github-app worker
    → run_pr_fuzz_job.sh → post_pr_comments.py

Actions fallback:
  Target repo PR
    → thin workflow (GitHub-hosted ubuntu-latest)
    → repository_dispatch → WiredMind2/clusterfuzz
    → self-hosted clusterfuzz-local runner
    → reusable fuzz job
```

| Piece | Path |
| --- | --- |
| Enable script | [`scripts/cf_enable_repo.sh`](../scripts/cf_enable_repo.sh) |
| Harness scaffold | [`scripts/llm_scaffold_harness.py`](../scripts/llm_scaffold_harness.py) |
| Harness propose + PR | [`scripts/propose_harness.py`](../scripts/propose_harness.py), [`scripts/open_harness_pr.py`](../scripts/open_harness_pr.py) |
| Coverage / delta | [`scripts/harness_coverage.py`](../scripts/harness_coverage.py), [`scripts/pr_fuzz_delta.py`](../scripts/pr_fuzz_delta.py) |
| Thin caller template | [`github/actions/fuzz-pr-caller.yml.template`](../github/actions/fuzz-pr-caller.yml.template) |
| Reusable job | `WiredMind2/clusterfuzz/.github/workflows/fuzz-pr-reusable.yml` |
| Dispatch entry | `.github/workflows/fuzz-dispatch.yml` |
| Target registry | [`targets/`](../targets/) (optional overrides; not required for App jobs) |

## Runner (farm — Actions fallback)

Keep the runner registered to **this** repo only if you still use `--with-actions`:

```bash
# deploy/env/runner.env
REPO_URL=https://github.com/WiredMind2/clusterfuzz
RUNNER_SCOPE=repo
# ACCESS_TOKEN=… or RUNNER_TOKEN=…
```

```bash
docker compose -f docker-compose.yml -f docker-compose.runner.yml \
  --env-file env/runner.env up -d gha-runner
```

### Optional: GitHub Organization later

1. Create an org and move repos (or mirror).
2. Set `RUNNER_SCOPE=org`, `ORG_NAME=…`, PAT with org runner admin; re-register.
3. In org Settings → Actions → Runners, allow the runner group for member repos.
4. Point member repos at a thin caller that uses org runners (adapt `github/actions/fuzz-pr-caller.yml.template`).
