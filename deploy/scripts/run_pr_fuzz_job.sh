#!/usr/bin/env bash
# Run a timed PR fuzz job for the GitHub App worker (mirrors fuzz-pr-reusable.yml).
#
# Required env:
#   REPO_ROOT       — checked-out PR head
#   DEPLOY_DIR      — path to deploy/ (scripts)
#   GITHUB_TOKEN    — installation access token
#   GITHUB_REPOSITORY — owner/repo
#   PR_NUMBER       — empty when ONBOARD=1
#   GITHUB_SHA      — commit sha (for enqueue / logs)
#
# Optional: ONBOARD=1 reviews the default branch (no PR delta gate),
#           FUZZ_ENGINE (auto|atheris|libfuzzer), FUZZ_SECONDS, ARTIFACT_DIR,
#           CLUSTERFUZZ_UI_URL, LOCAL_GCS_ROOT, SKIP_INGEST, LLM_*, etc.
set -euo pipefail

REPO_ROOT="${REPO_ROOT:?}"
DEPLOY_DIR="${DEPLOY_DIR:?}"
ARTIFACT_DIR="${ARTIFACT_DIR:-${REPO_ROOT}/fuzz-artifacts}"
FUZZ_SECONDS="${FUZZ_SECONDS:-60}"
FUZZ_ENGINE="${FUZZ_ENGINE:-auto}"
CLUSTERFUZZ_UI_URL="${CLUSTERFUZZ_UI_URL:-http://127.0.0.1:9300}"
LOCAL_GCS_ROOT="${LOCAL_GCS_ROOT:-/data/local_gcs}"
LLM_FUZZ_ENABLED="${LLM_FUZZ_ENABLED:-1}"
SKIP_INGEST="${SKIP_INGEST:-}"
TARGET_ID="${TARGET_ID:-${GITHUB_REPOSITORY##*/}}"
ONBOARD="${ONBOARD:-0}"
PR_NUMBER="${PR_NUMBER:-}"

cd "${REPO_ROOT}"
mkdir -p "${ARTIFACT_DIR}"

log() { echo "==> $*"; }

# Reuse durable harnesses from the PR base (default branch). Do not restore
# leftover stub files from the product branch.
if [[ -n "${BASE_SHA:-}" ]]; then
  python3 "${DEPLOY_DIR}/scripts/llm_scaffold_harness.py" \
    --overlay-fuzz --repo-root "${REPO_ROOT}" \
    --base "${BASE_SHA}" --head "${GITHUB_SHA:-HEAD}" || true
fi

# Apply deploy/targets/<id>.yaml defaults when present (env wins over YAML).
# YAML is optional — missing config continues with auto defaults.
if [[ -f "${DEPLOY_DIR}/scripts/load_target_config.py" ]]; then
  _cfg_applied=0
  while IFS= read -r line || [[ -n "${line}" ]]; do
    # Only accept valid shell KEY=value lines (ignore chatter / blank lines).
    if [[ ! "${line}" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]]; then
      continue
    fi
    key="${line%%=*}"
    val="${line#*=}"
    if [[ -n "${key}" && -z "${!key:-}" ]]; then
      export "${key}=${val}"
      _cfg_applied=1
    fi
  done < <(
    TARGET_ID="${TARGET_ID}" GITHUB_REPOSITORY="${GITHUB_REPOSITORY:-}" \
      DEPLOY_DIR="${DEPLOY_DIR}" \
      python3 "${DEPLOY_DIR}/scripts/load_target_config.py" --export-env || true
  )
  if [[ "${_cfg_applied}" -eq 0 ]]; then
    log "no farm target YAML — continuing with auto defaults"
  fi
  # Refresh locals that may have been set from YAML
  FUZZ_SECONDS="${FUZZ_SECONDS:-60}"
  FUZZ_ENGINE="${FUZZ_ENGINE:-auto}"
  CLUSTERFUZZ_UI_URL="${CLUSTERFUZZ_UI_URL:-http://127.0.0.1:9300}"
  LLM_FUZZ_ENABLED="${LLM_FUZZ_ENABLED:-1}"
  unset _cfg_applied
fi

post_skip() {
  local title="$1"
  local msg="$2"
  mkdir -p "${ARTIFACT_DIR}"
  echo "${msg}" > "${ARTIFACT_DIR}/fuzz.log"
  REVIEW_TITLE="${title}" \
    COMMENT_SOURCE="${COMMENT_SOURCE:-github-app}" \
    GITHUB_TOKEN="${GITHUB_TOKEN}" GITHUB_REPOSITORY="${GITHUB_REPOSITORY}" \
    PR_NUMBER="${PR_NUMBER}" ARTIFACT_DIR="${ARTIFACT_DIR}" \
    CLUSTERFUZZ_UI_URL="${CLUSTERFUZZ_UI_URL}" \
    python3 "${DEPLOY_DIR}/scripts/post_pr_comments.py"
}

# --- .clusterfuzz.yml opt-out (tertiary disable) ---
if [[ -f .clusterfuzz.yml ]] || [[ -f .clusterfuzz.yaml ]]; then
  CFG="$([[ -f .clusterfuzz.yml ]] && echo .clusterfuzz.yml || echo .clusterfuzz.yaml)"
  if python3 - <<'PY' "${CFG}"
import sys
from pathlib import Path
text = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
# Minimal parse: enabled: false
for line in text.splitlines():
    s = line.split("#", 1)[0].strip().lower()
    if s in ("enabled: false", "enabled:false", "enabled: 0", "enabled: no"):
        sys.exit(0)
sys.exit(1)
PY
  then
    log "skip: ${CFG} has enabled: false"
    if [[ "${ONBOARD:-0}" == "1" ]]; then
      log "onboard opt-out — no report issue"
      exit 0
    fi
    post_skip "ClusterFuzz local — skipped (repo config)" \
      "Skipped: repository has enabled: false in ${CFG}"
    exit 0
  fi
fi

# --- Coverage map (YAML covers + AST imports) for selective delta ---
COVERS_JSON="${ARTIFACT_DIR}/harness_covers.json"
SELECTED_OUT="${ARTIFACT_DIR}/selected_harnesses.txt"
: > "${SELECTED_OUT}"
python3 "${DEPLOY_DIR}/scripts/harness_coverage.py" \
  --repo-root "${REPO_ROOT}" \
  --yaml-harnesses-json "${FUZZ_HARNESS_ENTRIES_JSON:-}" \
  --out "${COVERS_JSON}" >/dev/null || true
export FUZZ_COVERS_JSON="${COVERS_JSON}"

# --- Diff-aware gating (harness paths, covers, or propose uncovered product) ---
BASE_SHA="${BASE_SHA:-}"
PROPOSE_HARNESS=0
if [[ "${ONBOARD:-0}" == "1" ]]; then
  log "onboard mode — default branch, no pull-request delta gate"
  if python3 "${DEPLOY_DIR}/scripts/llm_scaffold_harness.py" \
      --check-bootstrap --repo-root "${REPO_ROOT}"; then
    PROPOSE_HARNESS=1
    log "onboard — bootstrap/improve harnesses"
  fi
elif [[ -n "${BASE_SHA}" && "${FUZZ_DELTA_FORCE:-0}" != "1" ]]; then
  set +e
  DELTA_OUT="$(python3 "${DEPLOY_DIR}/scripts/pr_fuzz_delta.py" \
    --repo-root "${REPO_ROOT}" --base "${BASE_SHA}" --head "${GITHUB_SHA:-HEAD}" \
    --covers-json "${COVERS_JSON}" --selected-out "${SELECTED_OUT}" 2>&1)"
  DELTA_RC=$?
  set -e
  echo "${DELTA_OUT}"
  if [[ "${DELTA_RC}" -eq 2 ]]; then
    if python3 "${DEPLOY_DIR}/scripts/llm_scaffold_harness.py" \
        --check-bootstrap --repo-root "${REPO_ROOT}"; then
      PROPOSE_HARNESS=1
      log "no fuzzable delta — bootstrap/improve harnesses (stubs or uncovered modules)"
    else
      log "skip: no fuzzable paths in PR diff"
      post_skip "ClusterFuzz local — skipped (no fuzzable delta)" \
        "Skipped timed fuzz: PR diff does not touch fuzz/, demo/, *_fuzzer sources, or harness-covered product paths.
${DELTA_OUT}"
      exit 0
    fi
  fi
  if [[ "${DELTA_RC}" -eq 3 ]]; then
    PROPOSE_HARNESS=1
    log "uncovered product delta — will propose harness PR"
  fi
  if [[ "${DELTA_RC}" -eq 0 ]]; then
    if python3 "${DEPLOY_DIR}/scripts/llm_scaffold_harness.py" \
        --check-bootstrap --repo-root "${REPO_ROOT}"; then
      PROPOSE_HARNESS=1
      log "covered delta — still improving remaining stubs/uncovered modules"
    fi
  fi
fi

# --- detect engine ---
ENGINE="${FUZZ_ENGINE}"
if [[ "${ENGINE}" == "auto" || -z "${ENGINE}" ]]; then
  if find . -type f \( -path './fuzz/*_fuzzer.py' -o -path './fuzz/**/*_fuzzer.py' \) 2>/dev/null | grep -q .; then
    ENGINE=atheris
  elif [[ -x fuzz/build.sh ]] || grep -Rsl 'LLVMFuzzerTestOneInput' \
      --include='*.c' --include='*.cc' --include='*.cpp' . 2>/dev/null | head -1 | grep -q .; then
    ENGINE=libfuzzer
  else
    ENGINE=auto_scaffold
  fi
fi
log "FUZZ_ENGINE=${ENGINE}"

# --- Propose durable harness PR (no ephemeral in-job scaffold on App path) ---
if [[ "${PROPOSE_HARNESS}" -eq 1 || "${ENGINE}" == "auto_scaffold" ]]; then
  SCAFFOLD_ENGINE=atheris
  if ! find . -type f -name '*.py' 2>/dev/null | head -1 | grep -q .; then
    if find . -type f \( -name '*.c' -o -name '*.cc' -o -name '*.cpp' -o -name '*.h' \) 2>/dev/null | head -1 | grep -q .; then
      SCAFFOLD_ENGINE=libfuzzer
    fi
  fi

  if [[ "${HARNESS_PR_ENABLED:-1}" == "1" && -n "${GITHUB_TOKEN:-}" && -n "${GITHUB_REPOSITORY:-}" ]]; then
    log "proposing harness PR via agent (${SCAFFOLD_ENGINE})"
    set +e
    PROPOSE_OUT="$(
      LLM_FUZZ_ENABLED="${LLM_FUZZ_ENABLED}" \
      BASE_SHA="${BASE_SHA:-}" \
      GITHUB_SHA="${GITHUB_SHA:-HEAD}" \
      python3 "${DEPLOY_DIR}/scripts/propose_harness.py" \
        --engine "${SCAFFOLD_ENGINE}" \
        --repo-root "${REPO_ROOT}" \
        --out-dir "${ARTIFACT_DIR}/proposed_harness" \
        --open-pr \
        --repo "${GITHUB_REPOSITORY}" \
        --token-env GITHUB_TOKEN \
        --trigger-pr "${PR_NUMBER:-}" \
        2>&1
    )"
    PROPOSE_RC=$?
    set -e
    echo "${PROPOSE_OUT}"
    if [[ "${PROPOSE_RC}" -ne 0 ]]; then
      echo "Harness setup failed." > "${ARTIFACT_DIR}/setup_note.txt"
    fi
    if [[ "${PROPOSE_RC}" -eq 0 ]]; then
      proposed_fuzz="${ARTIFACT_DIR}/proposed_harness/fuzz"
      proposed_ok=0
      if [[ -d "${proposed_fuzz}" ]]; then
        if find "${proposed_fuzz}" -type f -name '*_fuzzer.py' | grep -q .; then
          proposed_ok=1
        elif [[ -f "${proposed_fuzz}/target.cc" || -x "${proposed_fuzz}/build.sh" ]]; then
          proposed_ok=1
        fi
      fi
      if [[ "${proposed_ok}" -eq 1 ]]; then
        log "copying proposed harness into PR checkout and continuing timed fuzz"
        mkdir -p "${REPO_ROOT}/fuzz"
        cp -a "${proposed_fuzz}/." "${REPO_ROOT}/fuzz/"
        python3 -c "
import sys
from pathlib import Path
sys.path.insert(0, '${DEPLOY_DIR}/scripts')
from llm_scaffold_harness import stub_harness_rels
for rel in stub_harness_rels(Path('.')):
    Path(rel).unlink(missing_ok=True)
" || true
        python3 "${DEPLOY_DIR}/scripts/harness_coverage.py" \
          --repo-root "${REPO_ROOT}" \
          --yaml-harnesses-json "${FUZZ_HARNESS_ENTRIES_JSON:-}" \
          --out "${COVERS_JSON}" >/dev/null || true
        set +e
        python3 "${DEPLOY_DIR}/scripts/pr_fuzz_delta.py" \
          --repo-root "${REPO_ROOT}" --base "${BASE_SHA}" --head "${GITHUB_SHA:-HEAD}" \
          --covers-json "${COVERS_JSON}" --selected-out "${SELECTED_OUT}" >/dev/null 2>&1
        set -e
        # Bootstrap/improve: fuzz every non-stub harness now in the checkout
        # (reused + newly proposed), not only the original PR delta.
        find fuzz -type f -name '*_fuzzer.py' | sort > "${SELECTED_OUT}" || true
        ENGINE="${SCAFFOLD_ENGINE}"
        log "FUZZ_ENGINE=${ENGINE} (proposed harness)"
      else
        post_skip "ClusterFuzz local — harness proposal empty" \
          "Harness PR step succeeded but no fuzz/*_fuzzer.py was written. Timed fuzz skipped.
${PROPOSE_OUT}"
        exit 0
      fi
    else
      if find fuzz -type f -name '*_fuzzer.py' 2>/dev/null | grep -q . \
        || [[ -s "${SELECTED_OUT:-}" ]]; then
        log "proposal failed; continuing timed fuzz with existing harnesses"
        ENGINE="${SCAFFOLD_ENGINE}"
      else
        post_skip "ClusterFuzz local — harness proposal failed" \
          "Could not propose a durable harness PR (smoke failed or API error). Timed fuzz skipped.
${PROPOSE_OUT}"
        exit 0
      fi
    fi
  elif [[ "${ENGINE}" == "auto_scaffold" && "${HARNESS_PR_ENABLED:-1}" != "1" ]]; then
    log "scaffolding ${SCAFFOLD_ENGINE} harness locally (HARNESS_PR_ENABLED=0)"
    LLM_FUZZ_ENABLED="${LLM_FUZZ_ENABLED}" \
      BASE_SHA="${BASE_SHA:-}" GITHUB_SHA="${GITHUB_SHA:-HEAD}" \
      python3 "${DEPLOY_DIR}/scripts/llm_scaffold_harness.py" \
        --engine "${SCAFFOLD_ENGINE}" --out-dir "${REPO_ROOT}" --repo-root "${REPO_ROOT}" \
        --allow-stub || true
    ENGINE="${SCAFFOLD_ENGINE}"
  else
    log "no harness and cannot open PR — posting skip"
    post_skip "ClusterFuzz local — skipped (no harness)" \
      "No fuzz harness found and harness PR open is disabled or token missing."
    exit 0
  fi
fi

export FUZZ_ENGINE="${ENGINE}"
export ARTIFACT_DIR LOCAL_GCS_ROOT CLUSTERFUZZ_UI_URL TARGET_ID
export COMMENT_SOURCE="${COMMENT_SOURCE:-github-app}"

SOURCE_PATHS=""
USED_DEMO=0

if [[ "${ENGINE}" == "libfuzzer" ]]; then
  if ! command -v clang++ >/dev/null 2>&1; then
    echo "error: clang++ required for libFuzzer jobs" >&2
    exit 1
  fi
  if [[ -x fuzz/build.sh ]]; then
    OUT_DIR="${REPO_ROOT}/fuzz/out" fuzz/build.sh "${PR_NUMBER:-0}"
    BINARY="$(find "${REPO_ROOT}/fuzz/out" -type f -executable ! -name '*.sh' | head -1 || true)"
    ZIP="$(ls -1 "${REPO_ROOT}/fuzz/out"/*-[0-9]*.zip 2>/dev/null | tail -1 || true)"
    mapfile -t SRC < <(find fuzz -type f \( -name '*.cc' -o -name '*.cpp' -o -name '*.c' \) | head -5)
    SOURCE_PATHS="${SRC[*]:-}"
  elif [[ -x "${DEPLOY_DIR}/demo/build.sh" && "${TARGET_ID}" == "clusterfuzz" ]]; then
    USED_DEMO=1
    OUT_DIR="${REPO_ROOT}/out" "${DEPLOY_DIR}/demo/build.sh" "${PR_NUMBER:-0}"
    BINARY="${REPO_ROOT}/out/demo-fuzz"
    ZIP="$(ls -1 "${REPO_ROOT}/out"/demo-fuzz-*.zip 2>/dev/null | tail -1 || true)"
    SOURCE_PATHS="${DEPLOY_DIR}/demo/demo_fuzz.cc"
  else
    log "no fuzz/build.sh — skip with comment"
    post_skip "ClusterFuzz local — skipped (no build)" \
      "No fuzz/build.sh after scaffold attempt."
    exit 0
  fi
  if [[ -z "${BINARY:-}" || ! -x "${BINARY}" ]]; then
    echo "error: libFuzzer binary missing" >&2
    exit 1
  fi

  if [[ "${LLM_FUZZ_ENABLED}" == "1" && "${USED_DEMO}" != "1" ]]; then
    # shellcheck disable=SC2086
    python3 "${DEPLOY_DIR}/scripts/llm_fuzz_prepare.py" --github-env ${SOURCE_PATHS:-} || true
    # shellcheck disable=SC1091
    [[ -f "${ARTIFACT_DIR}/llm_prepare.env" ]] && source "${ARTIFACT_DIR}/llm_prepare.env" || true
  fi

  "${DEPLOY_DIR}/scripts/run_timed_fuzz.sh" "${BINARY}" "${FUZZ_SECONDS}" "${ARTIFACT_DIR}"

  if [[ "${SKIP_INGEST}" != "1" && -n "${ZIP:-}" && -f "${ZIP}" ]]; then
    LOCAL_GCS_ROOT="${LOCAL_GCS_ROOT}" "${DEPLOY_DIR}/scripts/ingest_build.sh" "${ZIP}" || true
  fi

elif [[ "${ENGINE}" == "atheris" ]]; then
  python3 -m venv "${REPO_ROOT}/.venv-fuzz"
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/.venv-fuzz/bin/activate"
  python -m pip install --upgrade pip >/dev/null
  if [[ -f fuzz/requirements.txt ]]; then
    python -m pip install -r fuzz/requirements.txt
  else
    python -m pip install atheris
  fi
  if [[ -f pyproject.toml ]] || [[ -f setup.py ]]; then
    python -m pip install -e . || true
  fi
  export PYTHON="${REPO_ROOT}/.venv-fuzz/bin/python"
  HARNESSES=()
  if [[ -s "${SELECTED_OUT:-}" ]]; then
    mapfile -t HARNESSES < "${SELECTED_OUT}"
  elif [[ -n "${FUZZ_HARNESSES:-}" ]]; then
    IFS=',' read -r -a HARNESSES <<< "${FUZZ_HARNESSES}"
  fi
  # Drop empties / missing files; fall back to find
  _filtered=()
  for h in "${HARNESSES[@]:-}"; do
    h="${h#"${h%%[![:space:]]*}"}"
    h="${h%"${h##*[![:space:]]}"}"
    [[ -z "${h}" ]] && continue
    [[ -f "${h}" ]] && _filtered+=("${h}")
  done
  HARNESSES=("${_filtered[@]:-}")
  unset _filtered
  if [[ ${#HARNESSES[@]} -eq 0 ]]; then
    mapfile -t HARNESSES < <(find fuzz -type f -name '*_fuzzer.py' | sort)
  fi
  if [[ ${#HARNESSES[@]} -gt 0 ]]; then
    mapfile -t HARNESSES < <(
      printf '%s\n' "${HARNESSES[@]}" | python3 -c "
import sys
from pathlib import Path
sys.path.insert(0, '${DEPLOY_DIR}/scripts')
from harness_coverage import harness_file_is_stub
for line in sys.stdin:
    p = line.strip()
    if p and Path(p).is_file() and not harness_file_is_stub(Path(p)):
        print(p)
"
    )
  fi
  if [[ ${#HARNESSES[@]} -eq 0 ]]; then
    log "no Atheris harnesses — skip"
    post_skip "ClusterFuzz local — skipped (no harness)" \
      "No fuzz/*_fuzzer.py found."
    exit 0
  fi
  log "selected harnesses: ${HARNESSES[*]}"
  SOURCE_PATHS="${HARNESSES[*]}"
  if [[ "${LLM_FUZZ_ENABLED}" == "1" ]]; then
    # shellcheck disable=SC2086
    python3 "${DEPLOY_DIR}/scripts/llm_fuzz_prepare.py" --github-env ${SOURCE_PATHS:-} || true
    # shellcheck disable=SC1091
    [[ -f "${ARTIFACT_DIR}/llm_prepare.env" ]] && source "${ARTIFACT_DIR}/llm_prepare.env" || true
  fi
  PER=$(( FUZZ_SECONDS / ${#HARNESSES[@]} ))
  if [[ "${PER}" -lt 5 ]]; then PER=5; fi
  for h in "${HARNESSES[@]}"; do
    log "Harness ${h} (${PER}s)"
    "${DEPLOY_DIR}/scripts/run_timed_atheris.sh" "${h}" "${PER}" "${ARTIFACT_DIR}"
  done
else
  echo "error: unknown FUZZ_ENGINE=${ENGINE}" >&2
  exit 1
fi

# --- Demo / BOOM smoke labeling ---
SMOKE_DEMO=0
if [[ "${USED_DEMO}" == "1" ]]; then
  SMOKE_DEMO=1
fi
if [[ -d "${ARTIFACT_DIR}/crashes" ]]; then
  while IFS= read -r -d '' cfile; do
    if python3 -c "import sys; sys.exit(0 if open(sys.argv[1],'rb').read()==b'BOOM' else 1)" "${cfile}"; then
      SMOKE_DEMO=1
    fi
  done < <(find "${ARTIFACT_DIR}/crashes" -type f -print0 2>/dev/null || true)
fi
export SMOKE_DEMO
export SOURCE_PATHS

if [[ "${SMOKE_DEMO}" == "1" ]]; then
  export REVIEW_TITLE="ClusterFuzz smoke (expected demo crash)"
  export SKIP_LLM_TRIAGE=1
  log "labeling as expected demo smoke (BOOM / demo-fuzz)"
elif [[ "${LLM_FUZZ_ENABLED}" == "1" ]]; then
  python3 "${DEPLOY_DIR}/scripts/llm_crash_triage.py" || true
fi

export GITHUB_TOKEN GITHUB_REPOSITORY PR_NUMBER ARTIFACT_DIR CLUSTERFUZZ_UI_URL FUZZ_ENGINE
export ONBOARD SMOKE_DEMO
REVIEW_CMD=(python3 "${DEPLOY_DIR}/scripts/llm_repo_review.py"
  --repo-root "${REPO_ROOT}" --artifact-dir "${ARTIFACT_DIR}")
if [[ "${ONBOARD}" == "1" ]]; then
  REVIEW_CMD+=(--tree)
else
  REVIEW_CMD+=(--base "${BASE_SHA:-}" --head "${GITHUB_SHA:-HEAD}")
fi
"${REVIEW_CMD[@]}" || true

# --- Mutation stage (opt-in via target YAML mutation.enabled; Python targets
# only, and only on PR jobs — runs AFTER llm_repo_review so review.diff exists,
# BEFORE publish so the score lands in the same bot comment). Fail-open: the
# job outcome and crash reporting never depend on this stage. ---
if [[ "${MUTATION_PR_ENABLED:-0}" == "1" && "${ONBOARD:-0}" != "1" && -n "${BASE_SHA:-}" ]]; then
  if [[ "${ENGINE}" != "atheris" ]]; then
    log "mutation stage skipped (engine ${ENGINE} — mutmut is Python-only)"
  else
    log "mutation stage (budget ${MUTATION_PR_SECONDS:-300}s)"
    # Paths passed via argv (never interpolated into the python source, so
    # quote characters in paths cannot break the script).
    python3 -c "
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from publish_findings import touched_lines_from_diff
diff = Path(sys.argv[2])
text = diff.read_text(encoding='utf-8', errors='replace') if diff.is_file() else ''
changed = sorted(p for p in touched_lines_from_diff(text) if p.endswith('.py'))
Path(sys.argv[3]).write_text(json.dumps(changed))
print('changed py files:', changed)
" "${DEPLOY_DIR}/scripts" "${ARTIFACT_DIR}/review.diff" "${ARTIFACT_DIR}/changed_py.json" || true
    GEN_ARGS=()
    if [[ "${MUTATION_LLM_MUTANTS:-0}" == "1" ]]; then
      python3 "${DEPLOY_DIR}/scripts/llm_mutant_generate.py" \
        --repo-root "${REPO_ROOT}" --artifact-dir "${ARTIFACT_DIR}" || true
      GEN_ARGS+=(--llm-mutants-json "${ARTIFACT_DIR}/llm_mutants.json")
    fi
    python3 "${DEPLOY_DIR}/scripts/mutation_score.py" \
      --repo-root "${REPO_ROOT}" --artifact-dir "${ARTIFACT_DIR}" \
      --phase quick \
      --cache-dir "${MUTATION_QUICK_DIR:-/data/mutation_quick}/${TARGET_ID}" \
      --head-sha "${GITHUB_SHA:-}" \
      --base-sha "${BASE_SHA:-}" \
      --changed-json "${ARTIFACT_DIR}/changed_py.json" \
      --budget-s "${MUTATION_PR_SECONDS:-120}" \
      ${GEN_ARGS+"${GEN_ARGS[@]}"} || true
    python3 "${DEPLOY_DIR}/scripts/llm_mutant_triage.py" || true
    # Refresh the quick cache with the TRIAGED report (pointer written by
    # mutation_score.py) so cache hits keep their classifications.
    if [[ -f "${ARTIFACT_DIR}/mutation_cache_path.txt" && -f "${ARTIFACT_DIR}/mutation.json" ]]; then
      CACHE_TARGET="$(cat "${ARTIFACT_DIR}/mutation_cache_path.txt" 2>/dev/null || true)"
      if [[ -n "${CACHE_TARGET:-}" ]]; then
        cp "${ARTIFACT_DIR}/mutation.json" "${CACHE_TARGET}" || true
      fi
    fi
  fi
fi

python3 "${DEPLOY_DIR}/scripts/publish_findings.py"

if [[ "${LLM_FUZZ_BG_ENABLED:-0}" == "1" && "${SMOKE_DEMO}" != "1" ]]; then
  export GITHUB_SHA="${GITHUB_SHA:-}"
  python3 "${DEPLOY_DIR}/scripts/llm_fuzz_enqueue.py" || true
fi

if [[ -x "${DEPLOY_DIR}/scripts/report_fuzz_otel.py" ]] || [[ -f "${DEPLOY_DIR}/scripts/report_fuzz_otel.py" ]]; then
  python3 "${DEPLOY_DIR}/scripts/report_fuzz_otel.py" || true
fi

log "done ${GITHUB_REPOSITORY}#${PR_NUMBER}"
