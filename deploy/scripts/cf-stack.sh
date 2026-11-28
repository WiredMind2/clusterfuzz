#!/usr/bin/env bash
# Manage the heavy ClusterFuzz farm (cf-server / cf-bot / optional runners).
# Leaves cf-github-app running so PR webhooks keep working.
#
# Usage (from deploy/ or any cwd):
#   ./scripts/cf-stack.sh down      # stop farm; keep github-app
#   ./scripts/cf-stack.sh up        # start cf-server + cf-bot
#   ./scripts/cf-stack.sh up-full   # up + gha-runner + llm-fuzz-worker
#   ./scripts/cf-stack.sh status    # show related containers
set -euo pipefail

DEPLOY="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${DEPLOY}"

CORE=(docker compose -f docker-compose.yml)
RUNNER=(docker compose -f docker-compose.runner.yml --env-file env/runner.env)
LLM=(docker compose -f docker-compose.llm-worker.yml --env-file env/llm-worker.env)
APP=(docker compose -f docker-compose.github-app.yml --env-file env/github-app.env)

usage() {
  sed -n '2,12p' "$0"
  exit "${1:-0}"
}

cmd_status() {
  echo "==> ClusterFuzz containers"
  docker ps -a --filter name=clusterfuzz- --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
}

cmd_down() {
  echo "==> Stopping farm (keeping cf-github-app)"
  "${LLM[@]}" stop llm-fuzz-worker 2>/dev/null || true
  "${LLM[@]}" rm -f llm-fuzz-worker 2>/dev/null || true
  "${RUNNER[@]}" stop gha-runner 2>/dev/null || true
  "${RUNNER[@]}" rm -f gha-runner 2>/dev/null || true
  "${CORE[@]}" stop cf-bot cf-server 2>/dev/null || true
  "${CORE[@]}" rm -f cf-bot cf-server 2>/dev/null || true
  # Ensure webhook app stays up
  if ! docker ps --format '{{.Names}}' | grep -qx 'clusterfuzz-cf-github-app'; then
    echo "==> Starting cf-github-app (was not running)"
    "${APP[@]}" up -d cf-github-app
  else
    echo "==> cf-github-app still running"
  fi
  cmd_status
}

cmd_up() {
  echo "==> Starting cf-server + cf-bot"
  "${CORE[@]}" up -d cf-server cf-bot
  cmd_status
}

cmd_up_full() {
  cmd_up
  echo "==> Starting gha-runner + llm-fuzz-worker"
  if [[ -f env/runner.env ]]; then
    "${RUNNER[@]}" up -d gha-runner
  else
    echo "warn: env/runner.env missing; skip gha-runner"
  fi
  if [[ -f env/llm-worker.env ]]; then
    "${LLM[@]}" up -d llm-fuzz-worker
  else
    echo "warn: env/llm-worker.env missing; skip llm-fuzz-worker"
  fi
  cmd_status
}

case "${1:-}" in
  down) cmd_down ;;
  up) cmd_up ;;
  up-full) cmd_up_full ;;
  status) cmd_status ;;
  -h|--help|help) usage 0 ;;
  *) usage 1 ;;
esac
