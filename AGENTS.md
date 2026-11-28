## Learned User Preferences

- Prefers full official ClusterFuzz (not ClusterFuzzLite), fully Dockerized, with no GCP dependency—local butler mode only.
- Wants Sourcery-style account/org-wide PR fuzzing (WiredMind2 and Buddimm by default) with easy per-repo opt-out; prefer GitHub App comments (`clusterfuzz[bot]`) over Actions/`github-actions[bot]`; guarantee a bot comment on every PR job outcome including errors, and allow comments on recently merged PRs.
- Keep custom glue outside `upstream/`; do not modify official ClusterFuzz sources for deploy/docs/demo ownership splits unless required for local patches.
- Wants detailed project documentation of what was implemented plus known gaps and limitations (including no GCP).
- Do not bind the ClusterFuzz UI to host port 9000; that port is already in use on this machine—use the remapped 930x range instead.
- Single-developer local-only ops: keep compute and primary storage on this server; no real GCS or offsite backup needed (losing local fuzz data is acceptable).
- Design deploy glue for minimal auto-onboarding of many repositories (App-first; App install alone is enough—`deploy/targets/<slug>.yaml` is optional overrides only; `cf_enable_repo.sh` for optional Actions pilots); AnimeManager (WiredMind2) and SkillsMaker (Buddimm) are pilots, not one-offs.
- Prefer light integration with TetrazeroDashboard and local OTLP/observability when useful (no fight over host `:9000`).
- Prefer the tetrazero Grok proxy for LLM assist (`LLM_FUZZ_PROVIDER=grok`, GrokServer on `127.0.0.1:9120`, model `grok-4.7`); Ollama and OpenRouter remain available. Fail-open if the proxy is down, signed out, or the proxy key is missing.
- Prefer the existing host cloudflared tunnel with an explicit `fuzzing.tetrazero.com` hostname (not Caddy wildcard routing).
- Prefer durable bot-opened harness PRs (`fuzz/` via `clusterfuzz[bot]`), auto-merged by default (`HARNESS_PR_AUTO_MERGE=1`), over ephemeral-only scaffolds. An installed-repo PR with uncovered product code should bootstrap useful harnesses, merge them, and timed-fuzz in that same job; later PRs reuse and improve those harnesses when covered product code changes, including when `fuzz/` paths are unchanged.

## Learned Workspace Facts

- Workspace layout: `upstream/` is official google/clusterfuzz (pinned release tag, e.g. v2.35.0); `deploy/` holds Compose entrypoints plus domain folders (`docker/`, `env/`, `github/{app,actions}/`, `demo/`, `targets/`, `patches/`, `scripts/`, `docs/`, `status/`); `data/` holds persistent local storage (`local_gcs/`, bot state, runner state); glue must not live inside `upstream/`.
- Local stack runs `cf-server` and `cf-bot` with `network_mode: host` so Datastore/Pub/Sub/GCS emulators on localhost work; filesystem under `data/local_gcs` replaces cloud GCS.
- Upstream local mode hardcodes ports in `constants.py`; this deploy remaps 900x → 930x via `deploy/scripts/apply_local_ports.sh` and `deploy/patches/local_butler_ports.patch` (UI `:9300`, local GCS `:9308`).
- Host port conflicts are fatal under host networking; TetrazeroDashboard previously occupied CF UI ports—keep CF on 930x so other services can keep `:9000`.
- Farm GitHub repo is public `WiredMind2/clusterfuzz` (push `deploy/` + docs; ignore `data/`, `env/*.env`, nested `upstream/`). Because `WiredMind2` is a personal account (no org runners), multi-repo Actions pilots use central `repository_dispatch` into this farm (`fuzz-dispatch.yml` → reusable `fuzz-pr-reusable.yml`).
- Preferred PR path is a GitHub App (`cf-github-app` on `127.0.0.1:9310`) exposed by host cloudflared at `fuzzing.tetrazero.com` → webhook `/github/webhooks`, with deny-list / `.clusterfuzz.yml` opt-out; Actions + self-hosted `gha-runner` remain a fallback for pilots (`post_pr_comments.py` / `cf_enable_repo.sh`). App installs are per GitHub account/org—a WiredMind2 install does not cover Buddimm; the App must allow Any-account installs (public) and is installed on both WiredMind2 and Buddimm (SkillsMaker, buddimm-tools). App manifest needs `contents: write`; each install must accept permission upgrades before bot harness PRs work.
- GitHub App installation tokens work for REST but fail `git clone` over HTTPS unless git HTTP auth uses Basic `x-access-token` (not Bearer); silent PR-job crashes at clone usually mean this auth mismatch.
- Targets include self-test `clusterfuzz` (libFuzzer demo under `deploy/demo/`), `openrouterclient`, `animemanager`, SkillsMaker (Python/Atheris), and `etic-citeos` (WiredMind2, Python/Atheris, no target YAML); `deploy/targets/<slug>.yaml` is optional (engine/timing/harnesses/`covers`/llm overrides)—missing config yields empty `--export-env` stdout and auto-detect/scaffold defaults. Secrets live in gitignored `deploy/env/*.env` and `deploy/github/app/private-key.pem` (never commit tokens or PEMs).
- PR delta gating uses `pr_fuzz_delta.py` + `harness_coverage.py` (YAML `covers:` plus AST imports): fuzz when harness/demo paths or covered product code change; uncovered product code can open a `chore/cf-harness-*` PR via `propose_harness.py` / `open_harness_pr.py` as `clusterfuzz[bot]`, auto-merge it (`HARNESS_PR_AUTO_MERGE` defaults on), and continue timed fuzz in the same job. Bot `chore/cf-harness-*` PRs are ignored by the job.
- Optional LLM path: `LLM_FUZZ_PROVIDER=grok|ollama|openrouter` via `llm_chat.py` / `llm_fuzz_prepare.py` / `llm_crash_triage.py` / `llm_fuzz_worker.py` and `docker-compose.llm-worker.yml`. This farm uses `grok` against GrokServer (`http://127.0.0.1:9120/v1`, model `grok-4.7`); Compose mounts `GrokServer/data/proxy.key` and does not copy the key into the image. App and Actions PR jobs export fail-open OTLP spans to tetrazero-observability at `http://127.0.0.1:4318` (no-op if the collector is down); Tetrazero can register ClusterFuzz on `:9300` via `services.yaml`.
- Ubuntu 24.04 server images need deadsnakes (or equivalent) for Python 3.11; bot image needs a `copytree`/`dirs_exist_ok` fix so bot restarts do not fail on `update_dir`.
- Docs live under `deploy/docs/` (including `multi-repo.md`, `github-integration.md`, `github-app.md`); bootstrap outcome and port notes are in `deploy/status/BOOTSTRAP_STATUS.md`.

## Work register

- Edit story files in `docs/work/items/` directly.
- Scan `docs/work/items/` and `docs/work/archive/` before minting an id; ids are stable and never reused.
- Never delete `docs/work/archive/` (or `docs/agile/`, if one ever appears; copy it to `docs/work/archive/agile/` first).
