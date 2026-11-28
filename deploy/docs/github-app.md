# Sourcery-style GitHub App (all-repo PR fuzz)

Official ClusterFuzz has no GitHub App. This deploy adds a **private GitHub App** that receives `pull_request`, `installation`, and `installation_repositories` webhooks for every installed repo, runs timed fuzz on this server, and posts review comments and crash issues as the **ClusterFuzz** bot — similar to how [Sourcery](https://github.com/marketplace/sourcery-ai) reviews PRs.

| Piece | Detail |
| --- | --- |
| Public URL | `https://fuzzing.tetrazero.com` |
| Webhook path | `https://fuzzing.tetrazero.com/github/webhooks` |
| Local listen | `127.0.0.1:9310` (`cf-github-app`) |
| Tunnel | **Host** `cloudflared` (TetrazeroDashboard) — not Compose |
| Disable | App install repos, `github/app/deny-repos.txt`, or `.clusterfuzz.yml` |

Pilots are **App-only** (thin `fuzz-pr.yml` removed). Actions + `gha-runner` remain an opt-in fallback (`cf_enable_repo.sh --with-actions`). **New targets do not need** a thin workflow or a `deploy/targets/*.yaml` once the App is installed — that YAML is optional overrides only.

---

## 1. Register the GitHub App

1. Open [GitHub → Settings → Developer settings → GitHub Apps → New GitHub App](https://github.com/settings/apps/new).
2. Use values from [`github/app/app-manifest.yml`](../github/app/app-manifest.yml) (or paste that manifest if “Create from manifest” is available):
   - **Name:** `ClusterFuzz Local` (or similar)
   - **Homepage:** `https://github.com/WiredMind2/clusterfuzz`
   - **Webhook URL:** `https://fuzzing.tetrazero.com/github/webhooks`
   - **Webhook secret:** generate a long random string (save it)
   - **Permissions:** Repository → Contents **Read & write**, Issues **Read & write**, Pull requests **Read & write**, Metadata **Read-only**
   - **Events:** Pull request, Installation, Installation repositories
   - **Where can this GitHub App be installed?** Only on this account
3. Create the App → note the **App ID**.
4. **Generate a private key** → download the `.pem` → store as `deploy/github/app/private-key.pem` (gitignored).
5. **Install App** → WiredMind2 → **All repositories** (Sourcery-style default-on). Also install on other accounts (e.g. Buddimm) if those repos should be fuzzed.

### Permission upgrade (existing installs)

Harness PRs need **Contents: Read & write**. After updating [`app-manifest.yml`](../github/app/app-manifest.yml) / App settings on GitHub:

1. GitHub → Settings → Developer settings → GitHub Apps → ClusterFuzz Local → **Permissions** → set Contents to **Read & write** → Save.
2. Each install (WiredMind2, Buddimm, …) must **accept the new permission request** (GitHub emails / Settings → Applications → Configure → review request).
3. Until accepted, timed fuzz and comments still work; **opening harness PRs will fail** with a Contents API 403.

Crash issues and the install-time report need **Issues: Read & write**. After adding that permission on the App:

1. GitHub → Settings → Developer settings → GitHub Apps → ClusterFuzz Local → **Permissions** → set Issues to **Read & write** → Save.
2. Subscribe to **Installation** and **Installation repositories** events (in addition to Pull request).
3. Each install (WiredMind2, Buddimm, …) must **accept the new permission request**.
4. Restart `cf-github-app` so the one-time backfill can file reports.
5. Until accepted, pull-request reviews still post and say crash issues were not filed. The onboard pass writes a local blocked marker and does not retry on every restart.
---

## 2. Public URL: host cloudflared

This host already runs `cloudflared.service` with config managed from TetrazeroDashboard. There is no Compose tunnel service in this deploy.

| Piece | Value |
| --- | --- |
| Hostname | `fuzzing.tetrazero.com` |
| Origin | `http://127.0.0.1:9310` (`cf-github-app`) |
| Path | bypasses Caddy — **explicit** tunnel ingress (not `*.tetrazero.com`) |

Ingress is declared in [`TetrazeroDashboard/cloudflared/config.yml`](/home/william/TetrazeroDashboard/cloudflared/config.yml). Deploy (needs sudo):

```bash
cd /home/william/TetrazeroDashboard
./scripts/deploy-cloudflared.sh
```

Also ensure Cloudflare DNS has a proxied CNAME/record for `fuzzing.tetrazero.com` pointing at this tunnel (same as your other `*.tetrazero.com` names).

### Signal quality (App worker)

- **Diff-aware + coverage:** timed fuzz runs when the PR touches `fuzz/` / `demo/` / `*_fuzzer` **or** product paths listed in harness `covers:` / discovered via AST imports (`harness_coverage.py` + `pr_fuzz_delta.py`). Only **matching** harnesses run (CPU-bounded).
- **Uncovered product code:** if the diff looks like product source with no covering harness, the agent proposes durable harnesses for useful modules (`propose_harness.py` → `open_harness_pr.py`: LLM first, then AST fallback). Stubs without project imports are **not** opened as PRs, are **deleted** on later harness PRs, and are ignored for coverage. Docs-only PRs still **bootstrap** when stubs or uncovered modules remain (`--check-bootstrap`). Jobs overlay `fuzz/` from the PR **base** (skipping leftover stubs on the product branch) so later PRs **reuse** harnesses already on the default branch. By default (`HARNESS_PR_AUTO_MERGE=1`) the harness PR is **auto-merged**; the **same job** copies new `fuzz/` into the PR checkout and runs timed fuzz. Bot `chore/cf-harness-*` PRs are not fuzzed again (avoids error comments). One `chore/cf-harness-*` PR per repo at a time (idempotent reuse, still updated with the latest files).
- **Noise diffs:** docs/CI/etc. still get a short skip note.
- **Demo smoke:** `BOOM` / `demo-fuzz` crashes are titled as expected smoke; LLM triage is skipped. They do not become GitHub issues.
- **Crash issues:** a reproduced crash becomes one GitHub issue titled `cf-crash:<signature>` (ASan summary or Python exception, plus the top in-repo frame). The same open issue is reused. Filing needs Issues **Read & write** on the install.
- **Inferred review:** after fuzz, `llm_repo_review.py` reads the pull-request diff (or the whole default branch on install). Likely bugs and risky patterns are marked inferred. They stay in the review comment or the one onboard report. They are not separate issues. If the model is down, the fuzz result still posts and the report says the review was skipped.
- **Comments:** lead with ASan type + top frame; LLM under `<details>`; `COMMENT_SOURCE=github-app`.
- **Farm repo:** same-repo Actions `fuzz-pr.yml` removed so only the App comments (avoids double posts).
- **OTLP:** after each job, `report_fuzz_otel.py` posts a fail-open span to `http://127.0.0.1:4318` (tetrazero-observability), same as the Actions path. Defaults come from compose / `env/github-app.env` (`OTEL_SERVICE_NAME=clusterfuzz-pr-fuzz`). Set `OTEL_DISABLED=1` to skip.

Checks:

```bash
curl -fsS http://127.0.0.1:9310/healthz
curl -fsS https://fuzzing.tetrazero.com/healthz
```

GitHub App webhook URL remains `https://fuzzing.tetrazero.com/github/webhooks`.

---

## 3. Start the farm services

```bash
cd /home/william/Documents/clusterfuzz/deploy
cp env/github-app.env.example env/github-app.env   # if not already filled
# Fill GITHUB_APP_ID, GITHUB_APP_WEBHOOK_SECRET; place private-key.pem under github/app/

# App only (public URL via host cloudflared — see §2)
docker compose -f docker-compose.yml -f docker-compose.github-app.yml \
  --env-file env/github-app.env up -d --build cf-github-app
```

Then deploy the host tunnel ingress (see §2) if you have not already.

---

## 4. Disable a repo

| Method | How |
| --- | --- |
| **Primary (Sourcery-like)** | GitHub → Settings → Applications → ClusterFuzz Local → Configure → remove repo or use “Only select repositories” |
| **Farm deny list** | Add `WiredMind2/RepoName` to [`github/app/deny-repos.txt`](../github/app/deny-repos.txt); restart not required (re-read each webhook/job) |
| **In-repo** | Commit `.clusterfuzz.yml` with `enabled: false` |

---

## 5. What runs on install

1. Webhook `installation` (`created`) or `installation_repositories` (`added`) queues `kind: onboard`. On process start, a backfill queues the same job for repos already on the install.
2. Skip a repo that is on the deny list, has `.clusterfuzz.yml` `enabled: false`, already has an open issue marked `cf-onboard-report`, has a local `onboard-blocked-*` marker, or already has an onboard job queued. The backfill (boot-time scan only, not explicit install/add webhooks) also skips archived repos and repos whose last push is older than `GITHUB_APP_ONBOARD_MAX_AGE_DAYS` days (default 90, `0` disables the age check; repos with no parseable `pushed_at` count as stale). `GITHUB_APP_SKIP_BACKFILL=1` disables the boot-time scan entirely.
3. The worker shallow-clones the default branch and runs [`run_pr_fuzz_job.sh`](../scripts/run_pr_fuzz_job.sh) with `ONBOARD=1`: harness bootstrap, timed fuzz, then [`llm_repo_review.py`](../scripts/llm_repo_review.py) over product source (not `fuzz/`, vendored, generated, or docs).
4. [`publish_findings.py`](../scripts/publish_findings.py) files one issue per new crash signature and one **ClusterFuzz review** issue for inferred findings. A clean pass still opens that one report so the repo is not scanned again.

Python and C/C++ are fuzzed. Other languages are reviewed only.

## 6. What runs on each PR

1. Webhook `pull_request` (`opened` / `synchronize` / `reopened`) → ack fast → queue under `/data/github_app_queue` as `kind: pr`. Bot `chore/cf-harness-*` pull requests are ignored.
2. Worker mints an **installation token**, shallow-checkouts the PR head.
3. [`scripts/run_pr_fuzz_job.sh`](../scripts/run_pr_fuzz_job.sh): coverage map → delta gate → timed Atheris/libFuzzer. Uncovered product deltas **or remaining stubs/uncovered modules** open a harness PR, copy it into the checkout, then **continue** timed fuzz on this job → triage → diff review → [`publish_findings.py`](../scripts/publish_findings.py).
4. The publisher posts one App review. Proven crashes also become GitHub issues. Inferred findings that are already in the onboard report are omitted when the diff does not touch the cited line. A finding with no line is omitted on path and summary alone.
5. Comments appear as the **GitHub App** identity. Early skips (opt-out, no fuzzable delta) still use [`post_pr_comments.py`](../scripts/post_pr_comments.py). An onboard opt-out exits without opening an issue.

Repos without harnesses (or with uncovered product deltas) get a **harness PR** when Contents write is granted; by default it is auto-merged (`HARNESS_PR_AUTO_MERGE=1`) and that same job still fuzzes the PR. Set `HARNESS_PR_AUTO_MERGE=0` to leave PRs open for review (timed fuzz still runs from the proposed files). Mute noisy repos via deny list. Set `HARNESS_PR_ENABLED=0` to disable opening harness PRs (local scaffold only for operator flows).

---

## 7. Secrets checklist (never commit)

| File | Contents |
| --- | --- |
| `env/github-app.env` | App ID, webhook secret, paths |
| `github/app/private-key.pem` | App private key |

Public URL uses the **host** cloudflared tunnel (TetrazeroDashboard), not a Compose service.

---

## Cutover vs Actions runner

- Pilots (`AnimeManager`, `OpenRouterClient`) are App-only (thin `fuzz-pr.yml` removed).
- Keep `gha-runner` only as an **Actions fallback** (`cf_enable_repo.sh --with-actions`).
- New repos: **App install (all repos)** is enough for PR comments. `deploy/targets/*.yaml` is **optional by default** (overrides only). Use `cf_enable_repo.sh` only for intentional harness scaffold / farm YAML / Actions fallback.

See also: [github-integration.md](github-integration.md), [multi-repo.md](multi-repo.md), [limitations.md](limitations.md).
