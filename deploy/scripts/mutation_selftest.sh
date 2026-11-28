#!/usr/bin/env bash
# Mutmut self-test: run the bundled fixture with known outcomes.
#
# Expected: >=1 killed mutant (add operator swap) and >=1 surviving mutant
# (cap boundary). Requires POSIX fork (Linux containers / WSL) — mutmut
# cannot run on plain Windows; this script is the first-live-run gate from
# deploy/docs/mutation-testing.md.
#
#   bash deploy/scripts/mutation_selftest.sh
#
# Env:
#   MUTATION_SELFTEST_PYTHON — interpreter (default python3)
#   MUTMUT_VERSION           — pinned mutmut (default 3.8.1)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FIXTURE_DIR="$(cd "${SCRIPT_DIR}/../tests/fixtures/mutation_selftest" && pwd)"
PYTHON_BIN="${MUTATION_SELFTEST_PYTHON:-python3}"
MUTMUT_VERSION="${MUTMUT_VERSION:-3.8.1}"

log() { echo "==> mutation_selftest: $*"; }

log "fixture: ${FIXTURE_DIR}"
cd "${FIXTURE_DIR}"

# Bootstrap a dedicated venv: bare `pip install` is refused on externally
# managed hosts (PEP 668, e.g. Ubuntu 24.04), and mutmut needs POSIX fork
# anyway, so the interpreter choice must not depend on system packages.
VENV_DIR="${FIXTURE_DIR}/.venv"
if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
  log "creating ${VENV_DIR} (mutmut==${MUTMUT_VERSION})"
  "${PYTHON_BIN}" -m venv "${VENV_DIR}"
  "${VENV_DIR}/bin/python" -m pip install --quiet "mutmut==${MUTMUT_VERSION}"
fi
VPY="${VENV_DIR}/bin/python"

"${VPY}" -m mutmut run --max-children 2 || true
"${VPY}" -m mutmut export-cicd-stats

MUTMUT_VERSION="${MUTMUT_VERSION}" python3 - <<'PY'
import json, os
from pathlib import Path

stats_path = Path("mutants/mutmut-cicd-stats.json")
if not stats_path.is_file():
    print("selftest FAILED: mutmut-cicd-stats.json missing")
    raise SystemExit(1)
stats = json.loads(stats_path.read_text(encoding="utf-8"))
killed, survived = stats.get("killed", 0), stats.get("survived", 0)
total, skipped = stats.get("total", 0), stats.get("skipped", 0)
tested = total - skipped
score = round((killed + stats.get("timeout", 0)) / tested * 100, 1) if tested > 0 else None
print(f"selftest: killed={killed} survived={survived} score={score} (mutmut {os.environ.get('MUTMUT_VERSION')})")
if killed < 1 or survived < 1:
    print("selftest FAILED: expected >=1 killed and >=1 surviving mutant")
    raise SystemExit(1)
print("selftest PASS (phase 1: repo-config run)")
PY

# --- Phase 2: exercise the WRAPPER (config injection + diff scoping) ---
# The fixture ships its own setup.cfg, which phase 1 exercises via the
# "repo config respected" path. Phase 2 copies the sources WITHOUT setup.cfg
# and drives mutation_score.py with --changed-json, so the injected
# only_mutate/do_not_mutate keys and the changed-file wildcards are live.
log "phase 2: wrapper config injection + diff scoping"
STAGE_DIR="$(mktemp -d)"
cp -r "${FIXTURE_DIR}/src" "${FIXTURE_DIR}/tests" "${STAGE_DIR}/"
printf '["src/mini.py"]' > "${STAGE_DIR}/changed.json"
python3 "${SCRIPT_DIR}/mutation_score.py" \
  --repo-root "${STAGE_DIR}" \
  --artifact-dir "${STAGE_DIR}" \
  --changed-json "${STAGE_DIR}/changed.json" \
  --budget-s 240 || true

MUTMUT_VERSION="${MUTMUT_VERSION}" python3 - "${STAGE_DIR}/mutation.json" <<'PY'
import json, sys
from pathlib import Path

report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
status = report.get("status")
wildcards = report.get("wildcards") or []
score = report.get("score")
print(f"selftest phase 2: status={status} wildcards={wildcards} score={score}")
if status != "ok":
    print("selftest FAILED: phase 2 wrapper run did not succeed")
    raise SystemExit(1)
if wildcards != ["mini*"]:
    print("selftest FAILED: phase 2 wildcards wrong (expected ['mini*'])")
    raise SystemExit(1)
if score is None:
    print("selftest FAILED: phase 2 produced no score")
    raise SystemExit(1)
print("selftest PASS (phase 2: wrapper injection + scoping)")
PY
