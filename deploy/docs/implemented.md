# Implemented inventory

Inventory of deliverables for the **Local Docker ClusterFuzz + GitHub PR comments (no GCP)** plan. Paths are relative to the workspace root `/home/william/Documents/clusterfuzz`.

Status legend:

- **Present** — exists in the workspace / verified running as of the last refresh
- **Optional / not started** — present as files but not running (needs secrets or operator action)

> Last refresh: 2026-07-29. Continuous farm is **up** (`cf-server` healthy, `cf-bot` running). GitHub App, host tunnel, `gha-runner`, and `llm-fuzz-worker` are **running**. UI answers HTTP 200 on `http://127.0.0.1:9300/`. See also `deploy/status/BOOTSTRAP_STATUS.md`.

## Top-level layout

| Path | Intent | Status |
| --- | --- | --- |
| `upstream/` | Official `google/clusterfuzz` checkout | **Present** — tag **v2.35.0** |
| `deploy/` | Compose entrypoints + domain folders (`docker/`, `env/`, `github/`, `demo/`, …) | **Present** |
| `data/` | Shared host storage: `local_gcs/`, `bot/`, `runner/`, `github_app_*`, `llm_fuzz_queue/`, `env.yaml`, `WEB-INF/` | **Present** (populated by bootstrap) |
| `deploy/data` | Symlink → `../data` (so runner/ingest paths under `deploy/` resolve) | **Present** |

## Official upstream

| Item | Detail | Status |
| --- | --- | --- |
| Clone | `upstream/` = `google/clusterfuzz` | **Present** |
| Pin | Tag **v2.35.0** | **Present** |
| Local mode | `butler.py run_server` / `run_bot`; filesystem GCS under `/data` | **Present** (running) |

## Docker images and Compose

| Path | Role | Status |
| --- | --- | --- |
| `deploy/docker-compose.yml` | Main stack: `cf-server`, `cf-bot`; **`network_mode: host`**; volume `../data:/data` | **Present** |
| `deploy/docker/Dockerfile.server` | Builds `clusterfuzz-server:local` | **Present** |
| `deploy/docker/Dockerfile.bot` | Builds `clusterfuzz-bot:local` (FROM server image) | **Present** |
| `deploy/docker/Dockerfile.runner` | Builds `clusterfuzz-gha-runner:local` | **Present** |
| `deploy/docker/Dockerfile.github-app` | Builds `clusterfuzz-github-app:local` | **Present** |
| `deploy/docker/Dockerfile.llm-worker` | Builds `clusterfuzz-llm-worker:local` (no apt on start) | **Present** |
| `deploy/docker-compose.runner.yml` | **Override** for `gha-runner` | **Present** |
| `deploy/docker-compose.github-app.yml` | **Override** for `cf-github-app` only (host cloudflared; no Compose tunnel) | **Present** |
| `deploy/docker-compose.llm-worker.yml` | **Override** for `llm-fuzz-worker` | **Present** |
| `deploy/env/runner.env.example` | Template for `REPO_URL` / tokens / labels | **Present** |
| `deploy/env/github-app.env.example` | App ID, webhook secret, key path | **Present** |
| `deploy/env/llm-worker.env.example` | Optional LLM worker secrets | **Present** |
| `deploy/patches/local_butler_ports.patch` | Port remap 900x→930x (verify/docs; applied by `apply_local_ports.sh`) | **Present** |
| `deploy/patches/bot_copytree_dirs_exist_ok.patch` | Bot restart `copytree`/`dirs_exist_ok` fix | **Present** |
| `deploy/docs/github-app.md` | Sourcery-style App + host cloudflared setup | **Present** |
| `deploy/status/BOOTSTRAP_STATUS.md` | Bootstrap result, port conflict note, verified checks | **Present** |
| `deploy/tests/test_glue.py` | Glue unit tests | **Present** |

**Compose services (runtime):**

| Service | Intent | Status |
| --- | --- | --- |
| `cf-server` | Local UI on host `127.0.0.1:9300` (+ `9308` GCS emulator); shared `/data` | **Running** (healthy) |
| `cf-bot` | `run_bot` with `--server-storage-path /data`; host network | **Running** |
| `cf-github-app` | Webhooks on `127.0.0.1:9310`; timed PR fuzz; App comments | **Running** (healthy) |
| Host `cloudflared` | `fuzzing.tetrazero.com` → `:9310` (TetrazeroDashboard) | **Running** |
| `gha-runner` | Labels `self-hosted`, `linux`, `clusterfuzz-local`; Actions **fallback** | **Running** |
| `llm-fuzz-worker` | Background deep fuzz + follow-up comments | **Running** |

Images in use: `clusterfuzz-server:local`, `clusterfuzz-bot:local`, `clusterfuzz-github-app:local`, `clusterfuzz-gha-runner:local`, `clusterfuzz-llm-worker:local`.

No Firebase, App Engine, real GCS, or service-account JSON.

## Bootstrap and storage

| Path / item | Role | Status |
| --- | --- | --- |
| `deploy/scripts/bootstrap.sh` | Build images, `run_server --bootstrap`, start stack, write `status/BOOTSTRAP_STATUS.md` | **Present** (already run successfully) |
| `data/local_gcs/` | Filesystem GCS (`test-*-bucket`, …) | **Present** |
| `data/bot/clusterfuzz/bot/logs/bot.log` | Bot log | **Present** |
| `data/runner/` | Actions runner registration dir | **Present** (registered) |
| `data/github_app_queue/` | App job queue | **Present** |
| `data/llm_fuzz_queue/` | LLM background job queue | **Present** |
| `deploy/data` → `../data` | Symlink for compose.runner / ingest defaults | **Present** |

## Demo fuzz target

| Path | Role | Status |
| --- | --- | --- |
| `deploy/demo/demo_fuzz.cc` | Tiny C++ buffer-overflow libFuzzer target | **Present** |
| `deploy/demo/build.sh` | Build → revisioned zip under `out/` | **Present** |
| `deploy/demo/Dockerfile` | Optional containerized demo build | **Present** |
| `deploy/demo/out/` | Built artifacts (gitignored; rebuild via `./build.sh`) | Rebuild on demand |

## Scripts

| Path | Role | Status |
| --- | --- | --- |
| `deploy/scripts/bootstrap.sh` | First-time / wipe bootstrap + status file | **Present** |
| `deploy/scripts/run_timed_fuzz.sh` | Time-boxed libFuzzer run for PR path | **Present** |
| `deploy/scripts/ingest_build.sh` | Drop builds/crashes into `local_gcs` | **Present** |
| `deploy/scripts/post_pr_comments.py` | Crash artifacts → GitHub PR review comments (early skips; body reused by the publisher) | **Present** |
| `deploy/scripts/llm_repo_review.py` | Diff or default-branch review → `review.json` (fail-open) | **Present** |
| `deploy/scripts/publish_findings.py` | Deduped `cf-crash` issues, one `cf-onboard-report` issue, PR review section | **Present** |
| `deploy/scripts/github_app_server.py` | GitHub App webhooks + job queue worker | **Present** |
| `deploy/scripts/github_app_auth.py` | App JWT + installation tokens | **Present** |
| `deploy/scripts/run_pr_fuzz_job.sh` | App-path timed fuzz (mirrors reusable workflow) | **Present** |
| `deploy/scripts/report_fuzz_otel.py` | Fail-open OTLP/HTTP `pr_fuzz_job` span → `:4318` | **Present** |
| `deploy/scripts/pr_fuzz_delta.py` | Diff-aware gate: harness paths, covers, or propose uncovered product | **Present** |
| `deploy/scripts/harness_coverage.py` | AST + YAML `covers:` map; selective harness selection | **Present** |
| `deploy/scripts/asan_helpers.py` | ASan SUMMARY/frame parse + demo BOOM helpers | **Present** |
| `deploy/scripts/load_target_config.py` | Load `deploy/targets/<id>.yaml` for App/Actions jobs | **Present** |
| `deploy/scripts/cf_farm_health.sh` | Probe UI / App / tunnel / queues / OTLP | **Present** |
| `deploy/scripts/verify_patches.sh` | Dry-run ports + bot `copytree` patches vs upstream pin | **Present** |
| `deploy/github/app/deny-repos.txt` | Farm-side mute list | **Present** |
| `deploy/github/app/app-manifest.yml` | App registration helper (Contents write for harness PRs) | **Present** |
| `deploy/scripts/llm_chat.py` | Shared Ollama / tetrazero Grok / OpenRouter chat client | **Present** |
| `deploy/scripts/llm_fuzz_prepare.py` | LLM seeds + libFuzzer dict (fail-open) | **Present** |
| `deploy/scripts/llm_crash_triage.py` | LLM triage → `triage.md` | **Present** |
| `deploy/scripts/llm_fuzz_enqueue.py` | Queue deep-fuzz job after PR run | **Present** |
| `deploy/scripts/llm_fuzz_worker.py` | Background deep fuzz + follow-up comments | **Present** |
| `deploy/scripts/cf_enable_repo.sh` | App-first multi-repo enable + optional Actions fallback | **Present** |
| `deploy/scripts/llm_scaffold_harness.py` | Diff-aware LLM then AST harness scaffold + smoke | **Present** |
| `deploy/scripts/propose_harness.py` | Scaffold → smoke → open harness PR | **Present** |
| `deploy/scripts/open_harness_pr.py` | Idempotent `chore/cf-harness-*` PR via App token | **Present** |
| `deploy/docker-compose.llm-worker.yml` | Optional `llm-fuzz-worker` service | **Present** |
| `deploy/targets/*.yaml` | Per-repo farm registry (`clusterfuzz`, pilots, `_example`) | **Present** |

## GitHub workflow templates (Actions fallback)

| Path | Role | Status |
| --- | --- | --- |
| `deploy/github/actions/fuzz-pr-caller.yml.template` | Thin `repository_dispatch` caller (`cf_enable_repo.sh --with-actions`) | **Present** |
| `.github/workflows/fuzz-pr-reusable.yml` | Farm reusable timed-fuzz job | **Present** |
| `.github/workflows/fuzz-dispatch.yml` | Central `repository_dispatch` entry | **Present** |
| `.github/workflows/glue-ci.yml` | Glue unit tests + patch dry-run | **Present** |

Preferred path needs **no** thin workflow once the GitHub App is installed. Use `--with-actions` on `cf_enable_repo.sh` only for the Actions fallback. Farm same-repo `fuzz-pr.yml` is removed (App-only).

## Documentation

| Path | Role | Status |
| --- | --- | --- |
| `deploy/docs/*.md` | Full docs set (README, architecture, setup, ops, GitHub, inventory, limitations) | **Present** |
| `deploy/status/BOOTSTRAP_STATUS.md` | Bootstrap verification + port conflict | **Present** |

## Config defaults (live)

| Default | Value |
| --- | --- |
| Deployment mode | Local butler only (no GCP) |
| Host deps | Docker + Compose |
| Upstream pin | **v2.35.0** |
| Networking | **`network_mode: host`** for farm services |
| UI | `http://127.0.0.1:9300/` (binds host loopback) |
| Aux port | `127.0.0.1:9308` (local GCS emulator) |
| App webhooks | `127.0.0.1:9310` behind host `fuzzing.tetrazero.com` |
| Storage | Repo-root `data/` ↔ container `/data` (`/data/local_gcs`) |
| Symlink | `deploy/data` → `../data` |
| Preferred PR path | GitHub App + `run_pr_fuzz_job.sh` + `llm_repo_review.py` + `publish_findings.py` |
| Install pass | One `kind: onboard` job per repo (webhook or startup backfill) |
| Actions fallback | `gha-runner` + thin dispatch callers |
| Continuous farm | `cf-server` + `cf-bot` + shared `data/local_gcs` — **running** |
| PR-job OTLP | `report_fuzz_otel.py` → `127.0.0.1:4318` (tetrazero-observability); App + Actions — **running** |

## Known host conflict (bootstrap)

Host **`:9000`** is reserved for Tetrazero. This deploy remaps ClusterFuzz local ports to **`9300–9309`** at image build (`deploy/scripts/apply_local_ports.sh`) so both can coexist. See `deploy/status/BOOTSTRAP_STATUS.md`.

## Explicitly not implemented (see limitations)

- GCP production stack (`create_config`, App Engine, Firebase, real GCS, Datastore, Pub/Sub, BigQuery, Stackdriver, GCE bots)
- Native ClusterFuzz GitHub / PR integration
- BigQuery / Stackdriver crash-stats dashboards (PR-job OTLP spans only; no continuous farm metrics)
- Windows / macOS bots
- Org-wide runner groups / multi-host farm
