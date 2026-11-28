# Setup

End-to-end setup for the local Docker ClusterFuzz stack on this host. Host software requirement is **Docker (+ Compose)**; language runtimes and ClusterFuzz deps live inside images.

Live status after bootstrap: [`../status/BOOTSTRAP_STATUS.md`](../status/BOOTSTRAP_STATUS.md) and [implemented.md](implemented.md).

## Host prerequisites

| Requirement | Notes |
| --- | --- |
| Docker Engine | Recent Docker with BuildKit recommended |
| Docker Compose | `docker compose` v2 plugin |
| Disk | Enough for upstream checkout, images, corpora, and builds (plan tens of GB for serious use; demo needs far less) |
| CPU / RAM | Continuous bots + runner builds compete; size for your target |
| **Host ports free** | **`9300`** (UI) and **`9308`** (local GCS emulator), plus `9302/9304/9306/9309`; App webhook **`9310`** (localhost only) — remapped CF from upstream `900x` by `apply_local_ports.sh`; stack uses **`network_mode: host`** |
| Git | To clone / update `upstream/` |

No host-level Python 3.11, Java, or ClusterFuzz `install_deps` is required on the bare metal for the compose path.

### Ports (this host)

Upstream local mode defaults to `:9000` (UI) / `:9008` (GCS). This deploy patches those to **`:9300` / `:9308`** (full block `9300–9309`) in the Docker image so Tetrazero can use `:9000`. If something else already listens on `:9300`, gunicorn will not start — free that port or change the remap script. Details: `deploy/status/BOOTSTRAP_STATUS.md`.

### Secrets you will need later

| Secret | Used for |
| --- | --- |
| GitHub App ID + private key + webhook secret | Sourcery-style App ([github-app.md](github-app.md)); `env/github-app.env` |
| Host cloudflared | Already managed via TetrazeroDashboard for `fuzzing.tetrazero.com` → `:9310` |
| GitHub PAT or registration token | Register `gha-runner` (optional Actions fallback) |
| Token with `pull-requests: write` | Actions `post_pr_comments.py` when not using the App |

Do **not** commit tokens. Use gitignored `deploy/env/github-app.env`, `deploy/env/runner.env`, `deploy/env/llm-worker.env`.

## Repository layout

Workspace root: `/home/william/Documents/clusterfuzz`

```
clusterfuzz/
  upstream/                         # google/clusterfuzz @ v2.35.0
  data/                             # shared storage (compose: ../data:/data)
    local_gcs/
    bot/
    runner/
    github_app_queue/
  deploy/
    docker-compose.yml              # cf-server + cf-bot (network_mode: host)
    docker-compose.github-app.yml   # cf-github-app only (host tunnel)
    docker-compose.runner.yml       # gha-runner override (Actions fallback)
    docker-compose.llm-worker.yml   # optional llm-fuzz-worker
    docker/                         # Dockerfile.server|.bot|.runner|.github-app|.llm-worker
    env/                            # *.env.example + gitignored runtime env
    github/
      app/                          # deny list, manifest, private key
      actions/                      # fuzz-pr-caller.yml.template
    patches/                        # local_butler_ports + bot copytree
    targets/                        # per-repo farm YAML registry
    demo/
    scripts/                        # bootstrap, App, PR fuzz, LLM, enable
    status/                         # BOOTSTRAP_STATUS.md
    tests/
    data -> ../data                 # symlink for runner/ingest
    docs/
```

## 1. Clone official upstream

```bash
cd /home/william/Documents/clusterfuzz
git clone https://github.com/google/clusterfuzz.git upstream
cd upstream
git checkout v2.35.0
```

Already present at **v2.35.0** in this workspace. Keep glue under `deploy/`.

## 2. Build images

### Preferred: bootstrap (builds + boots)

```bash
./deploy/scripts/bootstrap.sh
# optional wipe of bot workdir: FORCE_BOT_RESET=1 ./deploy/scripts/bootstrap.sh
```

### Manual compose build

```bash
cd /home/william/Documents/clusterfuzz/deploy
docker compose build          # cf-server (and bot via docker/Dockerfile.bot)
```

| Dockerfile | Image |
| --- | --- |
| `deploy/docker/Dockerfile.server` | `clusterfuzz-server:local` |
| `deploy/docker/Dockerfile.bot` | `clusterfuzz-bot:local` |
| `deploy/docker/Dockerfile.runner` | `clusterfuzz-gha-runner:local` |

Butler images bake their own deps via `install_deps`; no separate upstream base-image helper is required.

## 3. Bootstrap local server

First run (or full reset):

```bash
./deploy/scripts/bootstrap.sh
```

This builds images, runs `butler.py run_server --bootstrap --storage-path /data` once, starts `cf-server` + `cf-bot`, probes `http://127.0.0.1:9300/`, and writes `deploy/status/BOOTSTRAP_STATUS.md`.

**After bootstrap, do not pass `--bootstrap` on normal starts** — it resets data.

Verify:

```bash
cd deploy && docker compose ps
curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9300/
# expect 200
```

## 4. Volumes and networking

| Host path | Container | Purpose |
| --- | --- | --- |
| `data/` (repo root) | `/data` | Shared root: `local_gcs`, bot workdir, datastore files, `env.yaml` |
| `data/local_gcs` | `/data/local_gcs` | Filesystem GCS |
| `data/bot` | `/data/bot` | Bot checkout + `…/bot/logs/bot.log` |
| `data/runner` | (via symlink) `/data/runner` or runner mount | Actions runner registration |
| `deploy/data` | — | Symlink → `../data` |

Main compose mounts:

```yaml
volumes:
  - ../data:/data
network_mode: host   # required for local emulators on localhost
```

Runner override (`docker-compose.runner.yml`) mounts `./data` (the symlink) → `/data` and `.:/opt/clusterfuzz/deploy:ro`.

Butler storage path is **`/data`** (GCS objects under `/data/local_gcs`). Server and bot must share it — they do via the same host mount + host network.

## 5. Bring up server and bot

```bash
cd /home/william/Documents/clusterfuzz/deploy
docker compose up -d
# or individually:
docker compose up -d cf-server
docker compose up -d cf-bot     # waits for cf-server healthy
```

Until jobs/builds exist, bot logs may show a harmless `Failed to get any fuzzing tasks`.

```bash
docker compose logs -f cf-bot
tail -f ../data/bot/clusterfuzz/bot/logs/bot.log
```

## 6. Demo target

```bash
cd deploy/demo
./build.sh 1    # → out/demo-fuzz and out/demo-fuzz-*.zip
../scripts/ingest_build.sh   # into data/local_gcs (via deploy/data symlink)
```

`out/` is gitignored; rebuild before ingest if missing.

## 7. Register the self-hosted runner (Actions fallback)

See [github-integration.md](github-integration.md). Only needed if you use `cf_enable_repo.sh --with-actions`.

```bash
cd deploy
cp env/runner.env.example env/runner.env
# edit REPO_URL + RUNNER_TOKEN or ACCESS_TOKEN

# Prefer override alongside main stack:
docker compose -f docker-compose.yml -f docker-compose.runner.yml \
  --env-file env/runner.env up -d --build gha-runner

# Or runner-only:
docker compose -f docker-compose.runner.yml --env-file env/runner.env up -d --build
```

Labels default to `self-hosted`, `linux`, **`clusterfuzz-local`**.

```yaml
runs-on: [self-hosted, clusterfuzz-local]
```

## 8. Wiring a real repository

**Preferred (App):** install the GitHub App on the account, then:

```bash
./deploy/scripts/cf_enable_repo.sh WiredMind2/MyProject
# optional: --farm-pr to open a PR for deploy/targets/<slug>.yaml
```

See [github-app.md](github-app.md) and [multi-repo.md](multi-repo.md).

**Actions fallback only:**

```bash
CLUSTERFUZZ_DISPATCH_TOKEN=ghp_… \
  ./deploy/scripts/cf_enable_repo.sh WiredMind2/MyProject --with-actions
```

That copies `github/actions/fuzz-pr-caller.yml.template` → `.github/workflows/fuzz-pr.yml` and sets Actions vars. Do not leave App + thin workflow both enabled on the same repo.

## Config defaults (live)

| Setting | Value |
| --- | --- |
| UI | `http://127.0.0.1:9300` |
| Networking | `network_mode: host` |
| Storage | Repo-root `data/` → `/data` |
| Symlink | `deploy/data` → `../data` |
| Upstream | **v2.35.0** |
| Runner labels | `self-hosted`, `linux`, `clusterfuzz-local` |
| Runner compose | Override: `-f docker-compose.yml -f docker-compose.runner.yml` |
| GCP / Firebase / SA JSON | None |
