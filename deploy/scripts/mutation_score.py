#!/usr/bin/env python3
"""Mutation testing stage for the ClusterFuzz farm (mutmut wrapper).

Runs mutmut on a prepared repo checkout under a wall-clock budget, optionally
executing LLM-proposed mutants through the same executor, and writes a
mutation.json report. Fail-open by contract: every failure mode degrades the
report instead of failing the calling job.

Score semantics follow mutmut's own badge formula (verified in mutmut 3.8.1
source, badge()): score = (killed + timeout) / (total - skipped) * 100.
When the budget interrupted the run, a separate ``partial_score`` is reported
over only the mutants that reached a final status (``results --all``), because
mutmut's ``total`` also counts mutants that were never tested.

mutmut 3.8.1 facts this wrapper relies on (verified against the wheel source):
  - ``python -m mutmut run [--max-children N] [wildcards...]``
  - ``python -m mutmut export-cicd-stats`` writes ``mutants/mutmut-cicd-stats.json``
  - ``python -m mutmut results [--all]`` prints ``    <key>: <status>`` lines
  - ``python -m mutmut show <key>`` prints the mutant diff
  - ``python -m mutmut --version`` prints e.g. ``3.8.1``
  - config ONLY from CWD's pyproject.toml ([tool.mutmut], preferred even when
    the section is absent) or setup.cfg ([mutmut]); no env overrides
  - pytest is a mutmut dependency (no separate install needed)

CLI:
  python3 mutation_score.py --repo-root /path/to/checkout \
    --artifact-dir /path/to/fuzz-artifacts \
    [--changed-json artifacts/changed_py_files.json]   # diff-scope wildcards
    [--budget-s 300] [--llm-mutants-json artifacts/llm_mutants.json] [--full]

Env knobs:
  MUTMUT_VERSION              — pinned mutmut version (default 3.8.1)
  MUTATION_MAX_CHILDREN       — mutmut --max-children (default 2; containers
                                see host cores, so an explicit cap avoids
                                oversubscription)
  MUTATION_PRECHECK_TIMEOUT_S — pytest --co pre-check timeout (default 90)
  MUTATION_TIMEOUT_FACTOR     — per-LLM-mutant pytest timeout factor (default 3)
  MUTATION_PER_MUTANT_TIMEOUT_S — per-LLM-mutant timeout cap (default 120)
  MUTATION_BASELINE_TIMEOUT_S — unmutated pytest baseline timeout (default 300)

Two phases (US-007): ``--phase quick`` (default — the PR stage: collection
pre-check, diff-scoped mutmut under a small budget, LLM mutants only while
budget remains, per-SHA result cache) and ``--phase nightly`` (the deep
baseline: same machinery, big budget, results labelled as the full baseline).
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

# mutmut 3.8.1 stats keys (verified against save_cicd_stats in __main__.py)
_STATS_KEYS = (
    "killed",
    "survived",
    "total",
    "no_tests",
    "skipped",
    "suspicious",
    "timeout",
    "check_was_interrupted_by_user",
    "segfault",
)
_SURVIVOR_CAP = 5
_SURVIVOR_DIFF_CHARS = 2000
# Statuses mutmut assigns to mutants that actually ran to a verdict
# (status_by_exit_code: killed, no_tests, suspicious, survived, skipped, timeout).
_FINAL_STATUSES = ("killed", "survived", "timeout", "suspicious")
_SIGNAL_GRACE_S = 20.0
_MUTMUT_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")


def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    return val if val not in (None, "") else default


def log(msg: str) -> None:
    print(f"==> mutation_score: {msg}", flush=True)


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested; no subprocess / network)
# ---------------------------------------------------------------------------


def compute_score(counters: dict[str, Any]) -> float | None:
    """mutmut badge formula: (killed + timeout) / (total - skipped) * 100."""
    try:
        total = int(counters.get("total") or 0)
        skipped = int(counters.get("skipped") or 0)
        killed = int(counters.get("killed") or 0)
        timeout = int(counters.get("timeout") or 0)
    except (TypeError, ValueError):
        return None
    tested = total - skipped
    if tested <= 0:
        return None
    return round((killed + timeout) / tested * 100.0, 1)


def parse_cicd_stats(text: str) -> dict[str, int]:
    """Parse mutants/mutmut-cicd-stats.json content; unknown keys ignored."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, int] = {}
    for key in _STATS_KEYS:
        raw = data.get(key)
        if isinstance(raw, bool):
            out[key] = int(raw)
        elif isinstance(raw, int):
            out[key] = raw
        else:
            out[key] = 0
    return out


def parse_results_text(text: str) -> list[tuple[str, str]]:
    """Parse `mutmut results` output: lines of `    <mutant_key>: <status>`."""
    out: list[tuple[str, str]] = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped or ":" not in stripped:
            continue
        key, _, status = stripped.rpartition(":")
        key = key.strip()
        status = status.strip()
        if key and status and " " not in key:
            out.append((key, status))
    return out


def status_counts_from_results(text: str) -> dict[str, int]:
    """Count mutants per status from `mutmut results --all` output."""
    counts: dict[str, int] = {}
    for _key, status in parse_results_text(text):
        counts[status] = counts.get(status, 0) + 1
    return counts


def compute_partial_score(statuses: dict[str, int]) -> float | None:
    """Score over only mutants that reached a final status (partial runs)."""
    checked = sum(statuses.get(s, 0) for s in _FINAL_STATUSES)
    if checked <= 0:
        return None
    detected = statuses.get("killed", 0) + statuses.get("timeout", 0)
    return round(detected / checked * 100.0, 1)


def survivors_from_results_text(text: str, cap: int = 50) -> list[str]:
    """Return surviving mutant keys from `mutmut results` output."""
    survivors = [key for key, status in parse_results_text(text) if status == "survived"]
    return survivors[:cap]


def module_wildcards_from_files(files: list[str]) -> list[str]:
    """Map changed .py paths to mutmut mutant-name wildcards.

    Mutant names are `<dotted.module.path>.<function>` (mutmut 3.8.1
    format_utils.get_mutant_name), with a leading `src.` stripped by mutmut.
    Module-level granularity: mutants of unchanged functions in a changed
    module are included — correct, just coarser than hunk-level scoping.
    """
    wildcards: list[str] = []
    seen: set[str] = set()
    for raw in files or []:
        path = str(raw).replace("\\", "/").strip()
        if not path.endswith(".py") or path.endswith("/__init__.py"):
            continue
        dotted = path[: -len(".py")].replace("/", ".")
        if dotted.startswith("src."):
            dotted = dotted[len("src.") :]
        wc = f"{dotted}*"
        if wc not in seen:
            seen.add(wc)
            wildcards.append(wc)
    return wildcards


def path_globs_from_files(files: list[str]) -> list[str]:
    """Normalized path globs for the only_mutate config key.

    __init__.py files are skipped to match the module-wildcard behavior:
    mutmut strips `.__init__.` from mutant names, so per-file __init__
    mutants are only reachable via the parent module wildcard anyway.
    """
    globs: list[str] = []
    seen: set[str] = set()
    for raw in files or []:
        path = str(raw).replace("\\", "/").strip()
        if not path.endswith(".py") or path.endswith("/__init__.py"):
            continue
        if path not in seen:
            seen.add(path)
            globs.append(path)
    return globs


_DO_NOT_MUTATE = [
    ".venv-fuzz/*",
    ".venv-mutation/*",
    "fuzz-artifacts/*",
    "data/*",
    "mutants/*",
]


def _setup_cfg_section(opts: dict[str, Any]) -> str:
    lines = ["[mutmut]"]
    if opts.get("only_mutate"):
        lines.append("only_mutate =")
        lines.extend(f"    {v}" for v in opts["only_mutate"])
    if opts.get("do_not_mutate"):
        lines.append("do_not_mutate =")
        lines.extend(f"    {v}" for v in opts["do_not_mutate"])
    if opts.get("timeout_multiplier"):
        lines.append(f"timeout_multiplier = {opts['timeout_multiplier']}")
    if opts.get("mutate_only_covered_lines"):
        lines.append("mutate_only_covered_lines = true")
    return "\n".join(lines) + "\n"


def _pyproject_section(opts: dict[str, Any]) -> str:
    lines = ["[tool.mutmut]"]
    if opts.get("only_mutate"):
        lines.append(f"only_mutate = {json.dumps(opts['only_mutate'])}")
    if opts.get("do_not_mutate"):
        lines.append(f"do_not_mutate = {json.dumps(opts['do_not_mutate'])}")
    if opts.get("timeout_multiplier"):
        lines.append(f"timeout_multiplier = {float(opts['timeout_multiplier'])}")
    if opts.get("mutate_only_covered_lines"):
        lines.append("mutate_only_covered_lines = true")
    return "\n".join(lines) + "\n"


def _tomllib_ok(text: str, *, expect_only_mutate: bool) -> bool:
    """True when text parses as TOML and (when expected) carries our section."""
    try:
        import tomllib
    except ImportError:
        # Python < 3.11 on the target container is out of support for this
        # wrapper; treat validation as failed (degraded, no injection).
        return False
    try:
        data = tomllib.loads(text)
    except Exception:  # noqa: BLE001 — tomllib.TOMLDecodeError and variants
        return False
    if not expect_only_mutate:
        return True
    section = ((data.get("tool") or {}).get("mutmut")) or {}
    return bool(section.get("only_mutate"))


def inject_mutmut_config(
    repo_root: Path, opts: dict[str, Any]
) -> tuple[callable | None, list[str]]:
    """Write mutmut config into the checkout; return (restore_fn, notes).

    mutmut 3.8.1 reads config ONLY from CWD's pyproject.toml (preferred, even
    when the file lacks the section) or setup.cfg — so pyproject is the only
    safe injection target when both exist. Appends are validated by re-parsing
    with tomllib; any failure restores the original bytes and degrades.
    mutants_dir is deliberately NOT set: mutmut hardcodes stats/resume paths
    relative to CWD, so the default ./mutants is the only supported layout.
    """
    notes: list[str] = []
    pyproject = repo_root / "pyproject.toml"
    setup_cfg = repo_root / "setup.cfg"

    if pyproject.is_file():
        original = pyproject.read_bytes()
        text = original.decode("utf-8", errors="replace")
        if re.search(r"^\[tool\.mutmut\]", text, re.M):
            notes.append("pyproject [tool.mutmut] present — repo config respected")
            unsafe = _repo_mutants_dir_unsafe(text)
            if unsafe:
                notes.append(f"repo mutmut config unsafe on PR path: {unsafe}")
            return None, notes
        candidate = text + ("" if text.endswith("\n") else "\n") + _pyproject_section(opts)
        if not _tomllib_ok(candidate, expect_only_mutate=bool(opts.get("only_mutate"))):
            notes.append("pyproject append failed tomllib validation — degraded")
            return None, notes
        pyproject.write_bytes(candidate.encode("utf-8"))

        def restore_pyproject() -> None:
            pyproject.write_bytes(original)

        return restore_pyproject, notes

    if setup_cfg.is_file():
        original = setup_cfg.read_bytes()
        text = original.decode("utf-8", errors="replace")
        if re.search(r"^\[mutmut\]", text, re.M):
            notes.append("setup.cfg [mutmut] present — repo config respected")
            return None, notes
        setup_cfg.write_bytes(original + _setup_cfg_section(opts).encode("utf-8"))

        def restore_setup_cfg() -> None:
            setup_cfg.write_bytes(original)

        return restore_setup_cfg, notes

    setup_cfg.write_text(_setup_cfg_section(opts), encoding="utf-8")

    def restore_created() -> None:
        try:
            setup_cfg.unlink()
        except OSError:
            pass

    return restore_created, notes


def _repo_mutants_dir_unsafe(pyproject_text: str) -> str | None:
    """Return a reason string when the repo's own mutmut config is unsafe.

    Absolute-ness is checked for both POSIX and Windows spellings so the
    guard behaves identically on the Linux deployment host and any dev box.
    """
    try:
        import tomllib
    except ImportError:
        return None
    try:
        data = tomllib.loads(pyproject_text)
    except Exception:  # noqa: BLE001 — invalid TOML is not ours to judge here
        return None
    section = ((data.get("tool") or {}).get("mutmut")) or {}
    raw = section.get("mutants_dir")
    if raw is None:
        return None
    from pathlib import PurePosixPath, PureWindowsPath

    text = str(raw)
    posix_abs = PurePosixPath(text).is_absolute()
    win_abs = PureWindowsPath(text).is_absolute()
    if posix_abs or win_abs or ".." in PurePosixPath(text).parts or ".." in PureWindowsPath(text).parts:
        return f"mutants_dir={text!r} escapes the checkout"
    return None


# ---------------------------------------------------------------------------
# Subprocess orchestration (mocked in tests)
# ---------------------------------------------------------------------------


def _run_cmd(
    cmd: list[str],
    *,
    cwd: Path,
    timeout_s: float | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    proc_env = os.environ.copy()
    proc_env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra_env:
        proc_env.update(extra_env)
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
        env=proc_env,
    )


def find_or_create_venv(repo_root: Path) -> tuple[str | None, list[str]]:
    """Return (python path, notes). Prefers an existing .venv-fuzz (atheris PR
    jobs already install repo deps there); otherwise creates .venv-mutation.

    pytest is NOT installed separately: it is a mutmut dependency (verified in
    the mutmut 3.8.1 metadata), so a bare unpinned pytest can never fight the
    repo's own pin.
    """
    notes: list[str] = []
    version = env("MUTMUT_VERSION") or "3.8.1"
    for name in (".venv-fuzz", ".venv-mutation"):
        cand = repo_root / name / "bin" / "python"
        if not cand.is_file():
            continue
        proc = _run_cmd(
            [str(cand), "-m", "pip", "install", "--quiet", f"mutmut=={version}"],
            cwd=repo_root,
            timeout_s=300,
        )
        if proc.returncode != 0:
            notes.append(f"pip install into {name} failed: {(proc.stderr or proc.stdout)[-200:]}")
            continue
        return str(cand), notes
    venv_dir = repo_root / ".venv-mutation"
    proc = _run_cmd([sys.executable, "-m", "venv", str(venv_dir)], cwd=repo_root, timeout_s=120)
    if proc.returncode != 0:
        notes.append(f"venv creation failed: {(proc.stderr or proc.stdout)[-200:]}")
        return None, notes
    venv_python = str(venv_dir / "bin" / "python")
    proc = _run_cmd(
        [venv_python, "-m", "pip", "install", "--quiet", f"mutmut=={version}"],
        cwd=repo_root,
        timeout_s=600,
    )
    if proc.returncode != 0:
        notes.append(f"pip install failed: {(proc.stderr or proc.stdout)[-200:]}")
        return None, notes
    # Best-effort repo deps so the suite can import the package (the nightly
    # path has no .venv-fuzz); failures degrade the report, they do not fail.
    for req in sorted(repo_root.glob("requirements*.txt"))[:3]:
        proc = _run_cmd(
            [venv_python, "-m", "pip", "install", "--quiet", "-r", str(req)],
            cwd=repo_root,
            timeout_s=600,
        )
        if proc.returncode != 0:
            notes.append(f"pip -r {req.name} failed (suite may not import)")
    if (repo_root / "pyproject.toml").is_file() or (repo_root / "setup.py").is_file():
        proc = _run_cmd(
            [venv_python, "-m", "pip", "install", "--quiet", "-e", "."],
            cwd=repo_root,
            timeout_s=600,
        )
        if proc.returncode != 0:
            notes.append("pip install -e . failed (suite may not import)")
    notes.append(f"created {venv_dir.name} with mutmut=={version}")
    return venv_python, notes


def check_mutmut_version(venv_python: str) -> str | None:
    """Return the mutmut version string, or None when it cannot be read.

    click prints ``mutmut, version 3.8.1`` — match anywhere, not anchored.
    """
    proc = _run_cmd([venv_python, "-m", "mutmut", "--version"], cwd=Path("."), timeout_s=30)
    if proc.returncode != 0:
        return None
    m = _MUTMUT_VERSION_RE.search((proc.stdout or "").strip())
    return m.group(1) if m else None


def _terminate_group(proc: subprocess.Popen[str]) -> None:
    """SIGINT the mutmut process group (mutmut has an interrupt path), then
    SIGKILL after a grace period. Guarded so the module imports on Windows."""
    if proc.poll() is not None:
        return
    if os.name != "posix" or not hasattr(os, "killpg"):
        proc.kill()
        return
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        proc.kill()
        return
    try:
        os.killpg(pgid, signal.SIGINT)
    except OSError:
        pass
    try:
        proc.wait(timeout=_SIGNAL_GRACE_S)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def run_mutmut(
    venv_python: str,
    repo_root: Path,
    *,
    wildcards: list[str],
    budget_s: float,
    max_children: int,
) -> dict[str, Any]:
    """Run `python -m mutmut run` under a wall-clock budget.

    mutmut forks worker children; the whole process group is interrupted at
    the budget so no orphaned pytest workers survive the container. mutmut's
    interrupt path keeps the per-file meta consistent for later resume runs;
    a SIGKILL after the grace period is the last resort.
    """
    cmd = [venv_python, "-m", "mutmut", "run", "--max-children", str(max_children)]
    cmd.extend(wildcards)
    proc_env = os.environ.copy()
    proc_env["PYTHONDONTWRITEBYTECODE"] = "1"
    out: dict[str, Any] = {"cmd": cmd, "interrupted_by_budget": False, "rc": None}
    started = time.monotonic()
    popen_kwargs: dict[str, Any] = {"cwd": str(repo_root), "env": proc_env}
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        **popen_kwargs,
    )
    try:
        stdout, _ = proc.communicate(timeout=budget_s)
        out["rc"] = proc.returncode
        out["stdout_tail"] = (stdout or "")[-1500:]
    except subprocess.TimeoutExpired:
        out["interrupted_by_budget"] = True
        _terminate_group(proc)
        try:
            stdout, _ = proc.communicate(timeout=10)
            out["stdout_tail"] = (stdout or "")[-1500:]
        except (subprocess.TimeoutExpired, ValueError):
            out["stdout_tail"] = ""
    out["elapsed_s"] = round(time.monotonic() - started, 1)
    return out


def collect_results(
    venv_python: str, repo_root: Path
) -> tuple[dict[str, int], dict[str, int], list[dict[str, str]], list[str]]:
    """export-cicd-stats -> counters; plain `results` -> survivors.

    ``mutmut results`` (no flags) lists every non-killed status — exactly the
    mutants we care about (survived/timeout/suspicious/no_tests). Killed counts
    come from the stats JSON; click >= 8.4 rejects a bare ``--all`` on this
    command ("Option '--all' requires an argument", observed on the live host).
    """
    notes: list[str] = []
    proc = _run_cmd([venv_python, "-m", "mutmut", "export-cicd-stats"], cwd=repo_root, timeout_s=60)
    stats_path = repo_root / "mutants" / "mutmut-cicd-stats.json"
    counters: dict[str, int] = {}
    if stats_path.is_file():
        counters = parse_cicd_stats(stats_path.read_text(encoding="utf-8", errors="replace"))
    else:
        notes.append("no mutmut-cicd-stats.json — run produced no data")

    statuses: dict[str, int] = {}
    survivors: list[dict[str, str]] = []
    proc = _run_cmd([venv_python, "-m", "mutmut", "results"], cwd=repo_root, timeout_s=60)
    if proc.returncode == 0:
        parsed = status_counts_from_results(proc.stdout or "")
        statuses.update(parsed)
        # Killed mutants are hidden by plain `results`; take the count from stats.
        if counters.get("killed"):
            statuses["killed"] = counters["killed"]
        for key in survivors_from_results_text(proc.stdout or "")[:_SURVIVOR_CAP]:
            entry: dict[str, str] = {"key": key, "path": "", "diff": ""}
            show = _run_cmd([venv_python, "-m", "mutmut", "show", key], cwd=repo_root, timeout_s=60)
            if show.returncode == 0:
                text = (show.stdout or "").strip()
                entry["diff"] = text[:_SURVIVOR_DIFF_CHARS]
                m = re.search(r"^---\s+a/(\S+)", text, re.M)
                if m:
                    entry["path"] = m.group(1)
            survivors.append(entry)
    else:
        notes.append(f"mutmut results failed: {(proc.stderr or proc.stdout)[-200:]}")
    return counters, statuses, survivors, notes


# ---------------------------------------------------------------------------
# LLM mutants execution (US-005)
# ---------------------------------------------------------------------------


def load_llm_mutants(path: Path | None) -> tuple[list[dict[str, Any]], str | None]:
    if path is None:
        return [], None
    if not path.is_file():
        return [], f"llm mutants file missing: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        return [], f"llm mutants JSON invalid: {exc}"
    if isinstance(data, dict):
        data = data.get("mutants") or []
    if not isinstance(data, list):
        return [], "llm mutants JSON must be a list"
    cleaned = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        file_rel = str(entry.get("file") or "").replace("\\", "/")
        if not file_rel or "old" not in entry or "new" not in entry:
            continue
        cleaned.append({"file": file_rel, "old": str(entry.get("old")), "new": str(entry.get("new"))})
    return cleaned, None


def _clear_pycache(paths: set[Path]) -> None:
    """Drop bytecode caches near mutated files so pytest cannot import stale
    .pyc from before the mutation (same-size/same-mtime edits defeat mtime
    invalidation)."""
    for p in paths:
        cache = p.parent / "__pycache__"
        if cache.is_dir():
            shutil.rmtree(cache, ignore_errors=True)


def apply_llm_mutant(repo_root: Path, entry: dict[str, Any]) -> tuple[str | None, bytes | None]:
    """Apply one mutant; return (invalid_reason, original_bytes).

    On success the reason is None and original_bytes holds the pre-mutation
    file content — restore by writing those bytes back (never by reverse-
    replacing, which corrupts the file when `new` already occurs elsewhere).
    On failure the file is left byte-identical to the original.
    """
    target = (repo_root / entry["file"]).resolve()
    try:
        target.relative_to(repo_root.resolve())
    except ValueError:
        return "escapes repo root", None
    if not target.is_file():
        return "file missing", None
    original = target.read_bytes()
    try:
        text = original.decode("utf-8")
    except UnicodeDecodeError:
        return "file is not valid utf-8", None
    old, new = entry.get("old") or "", entry.get("new") or ""
    if not old or old == new:
        return "empty or no-op edit", None
    if text.count(old) != 1:
        return "edit anchor not unique", None
    mutated = text.replace(old, new, 1)
    try:
        ast.parse(mutated)
    except SyntaxError as exc:
        return f"mutant does not parse: {exc.msg}", None
    target.write_bytes(mutated.encode("utf-8"))
    try:
        ast.parse(target.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError) as exc:
        target.write_bytes(original)
        return f"on-disk verification failed: {exc}", None
    return None, original


def run_llm_mutants(
    venv_python: str,
    repo_root: Path,
    mutants: list[dict[str, Any]],
    *,
    per_mutant_timeout_s: float,
    baseline_timeout_s: float,
    max_exec: int,
) -> dict[str, Any]:
    """Execute LLM mutants against the original tree, one at a time.

    The unmutated baseline is capped and its timeout is caught (a suite too
    slow for the remaining budget skips the whole stage — it must never crash
    the caller or be misreported). Mutants beyond ``max_exec`` are reported as
    ``skipped_budget``: they were never run, so they are neither kills nor
    survivors.
    """
    summary: dict[str, Any] = {
        "generated": len(mutants),
        "executed": 0,
        "killed": 0,
        "survived": 0,
        "invalid": 0,
        "skipped_budget": 0,
        "invalid_reasons": [],
        "baseline_failed": False,
    }
    tests_dir = "tests" if (repo_root / "tests").is_dir() else "test"

    try:
        baseline = _run_cmd(
            [venv_python, "-m", "pytest", "-x", "-q", tests_dir],
            cwd=repo_root,
            timeout_s=baseline_timeout_s,
        )
    except subprocess.TimeoutExpired:
        summary["baseline_timeout"] = True
        summary["baseline_tail"] = f"baseline exceeded {baseline_timeout_s:.0f}s — LLM stage skipped"
        return summary
    if baseline.returncode != 0:
        # pytest exit 5 = no tests collected; anything else is a failing suite
        summary["baseline_failed"] = True
        summary["baseline_tail"] = ((baseline.stdout or "") + (baseline.stderr or ""))[-400:]
        return summary

    touched: set[Path] = set()
    for entry in mutants:
        if summary["executed"] >= max_exec:
            summary["skipped_budget"] += 1
            continue
        target = (repo_root / entry["file"]).resolve()
        reason, original = apply_llm_mutant(repo_root, entry)
        if reason:
            summary["invalid"] += 1
            summary["invalid_reasons"].append(f"{entry['file']}: {reason}"[:200])
            continue
        touched.add(target)
        _clear_pycache({target})
        summary["executed"] += 1
        try:
            proc = _run_cmd(
                [venv_python, "-m", "pytest", "-x", "-q", tests_dir],
                cwd=repo_root,
                timeout_s=per_mutant_timeout_s,
            )
            if proc.returncode == 0:
                summary["survived"] += 1
            else:
                summary["killed"] += 1
        except subprocess.TimeoutExpired:
            # A mutant hanging the suite is detected by the timeout oracle.
            summary["killed"] += 1
        finally:
            if original is not None:
                try:
                    target.write_bytes(original)
                    _clear_pycache({target})
                except OSError:
                    pass
    return summary


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def parse_collected_count(text: str) -> int | None:
    """Parse 'N tests collected' / 'no tests collected' from pytest --co output.

    Returns None when the output shows no recognizable count (e.g. an aborted
    run) — callers treat that as "proceed with warning", not as a hard failure,
    because some suites print extra plugin noise around the count.
    """
    if not text:
        return None
    low = text.lower()
    if "no tests collected" in low and low.count("collected") == 1:
        return 0
    m = re.search(r"(\d+)(?:/\d+)?\s+tests?\s+collected", text)
    if m:
        return int(m.group(1))
    m = re.search(r"collected (\d+) item", text)
    if m:
        return int(m.group(1))
    return None


def sanitize_llm_line(text: str, *, max_chars: int = 300) -> str:
    """Neutralize @-handles and cap length for LLM text bound for PR comments."""
    out = re.sub(r"@([A-Za-z0-9-]+)", r"`@\1`", text or "")
    out = " ".join(out.split())
    if len(out) > max_chars:
        out = out[: max_chars - 1].rstrip() + "…"
    return out


def render_mutation_section(report: dict[str, Any], *, max_survivors: int = 5) -> str:
    """Markdown for the PR comment Mutation section. Never raises."""
    status = report.get("status") or "unknown"
    if status == "disabled":
        return ""
    lines = ["## Mutation", ""]
    if status == "no_tests":
        lines.append("Mutation testing skipped: no pytest `tests/` directory in this repo.")
        return "\n".join(lines)
    if status == "no_mutants":
        lines.append("Mutation testing skipped: the PR diff contains no mutable Python modules.")
        return "\n".join(lines)
    if status == "collect_failed":
        lines.append(f"Mutation testing skipped: {report.get('error') or 'pytest could not collect the test suite'}.")
        for note in (report.get("degraded") or [])[:2]:
            lines.append(f"- note: {sanitize_llm_line(note)}")
        return "\n".join(lines)
    if status == "error":
        lines.append(f"Mutation stage failed: {report.get('error') or 'unknown error'}")
        for note in (report.get("degraded") or [])[:3]:
            lines.append(f"- note: {sanitize_llm_line(note)}")
        return "\n".join(lines)
    score = report.get("score")
    counters = report.get("counters") or {}
    if report.get("cached"):
        when = report.get("cached_at_iso") or (
            time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(report["cached_at"])))
            if report.get("cached_at")
            else None
        )
        lines.append(f"_Cached result{f' from {when}' if when else ''} — same commit, no re-run._")
        lines.append("")
    phase = report.get("phase") or "quick"
    label = "Mutation (quick pass)" if phase == "quick" else "Mutation (full baseline)"
    if status == "baseline_failed":
        tail = sanitize_llm_line(str(report.get("baseline_tail") or ""))
        lines.append("Mutation testing skipped: the repo's own test suite fails on the unmutated tree.")
        if tail:
            lines.append("")
            lines.append(f"pytest tail: `{tail}`")
        return "\n".join(lines)
    score_line = f"score {score}%" if score is not None else "score unavailable"
    if report.get("interrupted_by_budget"):
        statuses = report.get("status_counts") or {}
        partial = report.get("partial_score")
        checked = sum(statuses.get(s, 0) for s in _FINAL_STATUSES)
        total = int(counters.get("total") or 0)
        if partial is not None:
            score_line += f" — partial ({checked}/{total} checked, partial score {partial}%)"
        else:
            score_line += f" — partial ({checked}/{total} checked)"
    lines.append(f"**{label} {score_line}** (mutmut {report.get('engine_version') or '?'})")
    if counters:
        compact = ", ".join(f"{k}={v}" for k, v in sorted(counters.items()) if v)
        if compact:
            lines.append("")
            lines.append(f"Counters: {compact}")
    llm = report.get("llm_mutants") or {}
    if llm.get("baseline_failed") or llm.get("baseline_timeout"):
        lines.append("LLM mutants skipped: baseline suite failed or exceeded its slice of the budget.")
    elif llm.get("generated"):
        lines.append(
            f"LLM mutants: {llm.get('killed', 0)} killed / {llm.get('survived', 0)} survived "
            f"/ {llm.get('invalid', 0)} invalid ({llm.get('skipped_budget', 0)} skipped, of {llm.get('generated', 0)})"
        )
    survivors = report.get("survivors") or []
    if not survivors:
        lines.append("")
        lines.append("No surviving mutants recorded.")
    else:
        lines.append("")
        lines.append(f"Surviving mutants ({len(survivors)} shown):")
        for s in survivors[:max_survivors]:
            loc = s.get("path") or s.get("key") or "?"
            lines.append(f"- `{loc}`")
            diff = (s.get("diff") or "").strip()
            if diff:
                snippet = "\n".join(diff.splitlines()[:14])
                lines.append("")
                lines.append("  ```diff")
                for dl in snippet.splitlines():
                    lines.append("  " + dl)
                lines.append("  ```")
    triage = report.get("triage") or []
    if triage:
        lines.append("")
        lines.append("Triage (LLM, fail-open):")
        for t in triage[:max_survivors]:
            label = sanitize_llm_line(str(t.get("label") or "?"), max_chars=40)
            reason = sanitize_llm_line(str(t.get("reason") or ""))
            lines.append(f"- `{t.get('key') or '?'}` — {label}: {reason}")
    for note in (report.get("degraded") or [])[:5]:
        lines.append(f"- note: {sanitize_llm_line(note)}")
    return "\n".join(lines).strip()


def default_report(out_path: Path, **fields: Any) -> dict[str, Any]:
    report = {
        "status": "error",
        "engine_version": env("MUTMUT_VERSION") or "3.8.1",
        "degraded": [],
        "survivors": [],
        "counters": {},
        "triage": [],
    }
    report.update(fields)
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        log(f"could not write {out_path}: {exc}")
    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--artifact-dir", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None, help="mutation.json path")
    parser.add_argument("--phase", choices=("quick", "nightly"), default="quick")
    parser.add_argument("--cache-dir", type=Path, default=None, help="quick-phase per-SHA result cache")
    parser.add_argument("--head-sha", default="", help="commit SHA for the quick cache key")
    parser.add_argument("--base-sha", default="", help="merge-base SHA (cache key component)")
    parser.add_argument("--changed-json", type=Path, default=None, help="JSON list of changed .py files")
    parser.add_argument(
        "--budget-s", type=float, default=float(env("MUTATION_PR_SECONDS") or "120")
    )
    parser.add_argument("--llm-mutants-json", type=Path, default=None)
    parser.add_argument("--timeout-multiplier", type=float, default=2.0)
    parser.add_argument("--full", action="store_true", help="ignore changed-json, run all mutants")
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    artifact_dir = (args.artifact_dir or repo_root / "fuzz-artifacts").resolve()
    out_path = args.out or (artifact_dir / "mutation.json")

    # Quick-phase cache (US-007), keyed by everything the result depends on:
    # head SHA, base SHA, budget, engine version, LLM-mutants flag. Same head
    # with a different base/budget/engine must not serve a stale report.
    cache_file: Path | None = None
    if args.phase == "quick" and args.cache_dir and args.head_sha:
        if not re.fullmatch(r"[0-9a-fA-F]{7,40}", args.head_sha):
            log(f"head-sha {args.head_sha!r} not hex — cache disabled")
        else:
            base_key = (re.fullmatch(r"[0-9a-fA-F]{7,40}", args.base_sha or "") and args.base_sha[:12]) or "nobase"
            llm_key = "llm" if args.llm_mutants_json else "nollm"
            version = (env("MUTMUT_VERSION") or "3.8.1").replace(".", "")
            cache_name = f"{args.head_sha}-{base_key}-{int(args.budget_s)}-v{version}-{llm_key}.json"
            cache_file = args.cache_dir / cache_name
            if cache_file.is_file():
                try:
                    cached = json.loads(cache_file.read_text(encoding="utf-8"))
                    if isinstance(cached, dict) and cached.get("status"):
                        cached["cached"] = True
                        cached_at = cached.get("finished_at")
                        cached["cached_at_iso"] = (
                            time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(cached_at)))
                            if cached_at
                            else None
                        )
                        cached.setdefault("phase", args.phase)
                        default_report(out_path, **cached)
                        log(f"cache hit for {args.head_sha[:10]} — reusing report")
                        return 0
                except (OSError, json.JSONDecodeError) as exc:
                    log(f"cache unreadable, ignoring: {exc}")
                    cache_file = None

    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        tests_dir = repo_root / "test"
    if not tests_dir.is_dir():
        default_report(out_path, status="no_tests", phase=args.phase)
        log("no pytest tests directory — no_tests")
        return 0

    started = time.monotonic()
    degraded: list[str] = []

    changed: list[str] = []
    changed_specified = args.changed_json is not None and not args.full
    if changed_specified:
        # A scoped run must never silently degrade into a full-repo run: a
        # missing/unreadable list is an error, an empty list is no_mutants.
        if not args.changed_json.is_file():
            default_report(out_path, status="error", error=f"changed file list missing: {args.changed_json}")
            log("changed-json missing — error")
            return 0
        try:
            raw = json.loads(args.changed_json.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                changed = [str(x) for x in raw]
            else:
                log("changed-json ignored: not a list")
        except (OSError, json.JSONDecodeError) as exc:
            default_report(out_path, status="error", error=f"changed-json unreadable: {exc}")
            log("changed-json unreadable — error")
            return 0

    wildcards = module_wildcards_from_files(changed)
    path_globs = path_globs_from_files(changed)
    if changed_specified and not wildcards:
        default_report(out_path, status="no_mutants", wildcards=[])
        log("no mutable python modules in changed files — no_mutants")
        return 0

    degraded: list[str] = []
    venv_python, venv_notes = find_or_create_venv(repo_root)
    degraded.extend(venv_notes)
    if not venv_python:
        default_report(out_path, status="error", error="no usable venv for mutmut", degraded=degraded)
        return 0

    # Collection pre-check (US-007), after venv setup so repo test deps are
    # importable: fail fast when the suite cannot even be collected, instead
    # of burning the budget on a mutmut baseline that is guaranteed to abort.
    # Exit codes decide (pytest: 5 = no tests collected, 2/3/4 = interrupted /
    # usage / internal error — collection failures land here); the text count
    # is only for the log line. A pre-check timeout degrades and proceeds —
    # the budget still bounds everything after it.
    precheck_timeout_s = float(env("MUTATION_PRECHECK_TIMEOUT_S") or "90")
    try:
        precheck = _run_cmd(
            [venv_python, "-m", "pytest", "--co", "-q", str(tests_dir)],
            cwd=repo_root,
            timeout_s=precheck_timeout_s,
        )
        pre_rc = precheck.returncode
        collected = parse_collected_count(precheck.stdout or "")
    except subprocess.TimeoutExpired:
        degraded.append(f"pre-check timed out after {precheck_timeout_s:.0f}s — proceeding under budget")
        pre_rc, collected = None, None
    if pre_rc is not None and (pre_rc == 5 or pre_rc in (2, 3, 4)):
        # The exit code is authoritative: 5 = no tests collected, 2/3/4 =
        # interrupted / usage / internal (collection failures land here).
        default_report(
            out_path,
            status="collect_failed",
            phase=args.phase,
            error=f"pytest pre-check failed (exit {pre_rc}: no/zero tests collected)",
            degraded=degraded + [((precheck.stdout or "") + (precheck.stderr or ""))[-400:]]
            if collected is not None
            else degraded,
        )
        log(f"pre-check: exit {pre_rc} — collect_failed")
        return 0
    if pre_rc is None:
        pass  # timeout note already appended
    elif pre_rc not in (0, 1):
        degraded.append(f"pre-check exit {pre_rc} — proceeding under budget")
    elif collected is not None:
        log(f"pre-check: {collected} tests collected")
    else:
        degraded.append("pre-check output unrecognized — proceeding under budget")

    engine_version = check_mutmut_version(venv_python)
    wanted = env("MUTMUT_VERSION") or "3.8.1"
    if engine_version and engine_version != wanted:
        degraded.append(f"mutmut version drift: running {engine_version}, pinned {wanted}")
    if not engine_version:
        degraded.append("could not read mutmut --version")

    max_children = int(env("MUTATION_MAX_CHILDREN") or "2")
    opts: dict[str, Any] = {
        "timeout_multiplier": args.timeout_multiplier,
        "do_not_mutate": _DO_NOT_MUTATE,
    }
    if wildcards:
        opts["only_mutate"] = path_globs
    restore, inject_notes = inject_mutmut_config(repo_root, opts)
    degraded.extend(inject_notes)
    if inject_notes and any("unsafe" in n for n in inject_notes):
        default_report(out_path, status="error", error="unsafe repo mutmut config", degraded=degraded)
        return 0

    log(f"running mutmut (wildcards={wildcards or 'all'}, budget={args.budget_s}s, children={max_children})")
    run_info: dict[str, Any] = {"interrupted_by_budget": False}
    counters: dict[str, int] = {}
    statuses: dict[str, int] = {}
    survivors: list[dict[str, str]] = []
    # Setup (venv, pre-check) is charged against the phase budget too: mutmut
    # gets whatever is left, with a small floor so tiny repos still run.
    mutmut_budget_s = max(args.budget_s - (time.monotonic() - started), 30.0)
    try:
        run_info = run_mutmut(
            venv_python, repo_root, wildcards=wildcards, budget_s=mutmut_budget_s, max_children=max_children
        )
        counters, statuses, survivors, results_notes = collect_results(venv_python, repo_root)
        degraded.extend(results_notes)
    finally:
        if restore is not None:
            try:
                restore()
            except OSError as exc:
                degraded.append(f"config restore failed: {exc}")

    if not counters and not statuses:
        status = "error" if not run_info.get("interrupted_by_budget") else "budget_interrupted"
        default_report(
            out_path,
            status=status,
            phase=args.phase,
            error=None if status == "budget_interrupted" else "mutmut produced no stats",
            counters={},
            score=None,
            interrupted_by_budget=bool(run_info.get("interrupted_by_budget")),
            budget_s=args.budget_s,
            wildcards=wildcards,
            degraded=degraded,
        )
        return 0

    llm_summary: dict[str, Any] = {}
    llm_mutants, llm_note = load_llm_mutants(args.llm_mutants_json)
    if llm_note:
        degraded.append(llm_note)
    remaining_s = args.budget_s - (time.monotonic() - started)
    if llm_mutants and remaining_s < 20:
        degraded.append(f"LLM mutants skipped: {remaining_s:.0f}s of budget left (< 20s)")
    elif llm_mutants:
        cap = float(env("MUTATION_PER_MUTANT_TIMEOUT_S") or "120")
        # Floor the per-mutant timeout (a timeout counts as a kill, so a too-
        # small value would report false kills) and only run as many mutants
        # as the remaining budget can honestly afford; the rest are reported
        # as skipped_budget, never as kills.
        per_mutant = min(max(remaining_s / max(len(llm_mutants), 1), 10.0), cap)
        max_exec = max(int(remaining_s // per_mutant), 1)
        log(
            f"executing up to {max_exec}/{len(llm_mutants)} LLM mutants "
            f"(per-mutant timeout {per_mutant:.0f}s, {remaining_s:.0f}s left)"
        )
        llm_summary = run_llm_mutants(
            venv_python,
            repo_root,
            llm_mutants,
            per_mutant_timeout_s=per_mutant,
            baseline_timeout_s=min(float(env("MUTATION_BASELINE_TIMEOUT_S") or "300"), max(remaining_s, 10.0)),
            max_exec=max_exec,
        )

    report = default_report(
        out_path,
        status="ok",
        phase=args.phase,
        score=compute_score(counters),
        counters=counters,
        status_counts=statuses,
        partial_score=compute_partial_score(statuses),
        survivors=survivors,
        llm_mutants=llm_summary,
        interrupted_by_budget=bool(run_info.get("interrupted_by_budget")),
        budget_s=args.budget_s,
        wildcards=wildcards,
        degraded=degraded,
        finished_at=int(time.time()),
    )
    if cache_file is not None and args.phase == "quick" and not report.get("cached"):
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, cache_file)
            # Pointer for the shell: llm_mutant_triage refreshes this file with
            # the triaged report so cache hits keep their classifications.
            (artifact_dir / "mutation_cache_path.txt").write_text(str(cache_file) + "\n", encoding="utf-8")
        except OSError as exc:
            log(f"cache write failed: {exc}")
    log(f"mutation {report.get('score')}% ({counters.get('killed')} killed, {counters.get('survived')} survived)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
