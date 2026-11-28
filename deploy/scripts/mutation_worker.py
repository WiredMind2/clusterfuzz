#!/usr/bin/env python3
"""Nightly mutation baseline worker (queue consumer + scheduler).

Polls MUTATION_QUEUE_DIR for job-*.json (claimed by rename, finished as
.done/.failed — same pattern as llm_fuzz_worker.py). When idle, the nightly
scheduler enqueues one full mutation run per target repo whose
deploy/targets/<id>.yaml sets mutation.nightly: true, at most once per
MUTATION_NIGHTLY_HOURS (default 24).

Persistent state per repo lives on the mounted data volume:
  MUTATION_WORK_DIR/<slug>/checkout   — the repo checkout (updated with
      fetch + reset --hard + clean, so mutants/ and .venv-mutation survive)
  MUTATION_WORK_DIR/<slug>/mutants    — mutmut's incremental cache
  MUTATION_RESULTS_DIR/<slug>/latest.json + history.jsonl

Jobs never post to GitHub; scores are consumed by dashboards / gating.

Env:
  MUTATION_QUEUE_DIR       — default /data/mutation_queue
  MUTATION_WORK_DIR        — default /data/mutation_work
  MUTATION_RESULTS_DIR     — default /data/mutation_results
  MUTATION_NIGHTLY         — 1 (default) enables the scheduler
  MUTATION_NIGHTLY_HOURS   — interval (default 24)
  MUTATION_NIGHTLY_BUDGET_S — wall-clock budget per baseline run (default 3600)
  MUTATION_POLL_S          — poll interval (default 15)
  MUTATION_MAX_CHILDREN    — mutmut worker cap (default 2)
  GITHUB_TOKEN             — optional; needed only for private target repos
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from load_target_config import targets_dir, load_target_file  # noqa: E402
from mutation_score import find_or_create_venv  # noqa: E402


def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    return val if val not in (None, "") else default


def log(msg: str) -> None:
    print(f"==> mutation_worker: {msg}", flush=True)


def queue_dir() -> Path:
    return Path(env("MUTATION_QUEUE_DIR") or "/data/mutation_queue")


def work_dir() -> Path:
    return Path(env("MUTATION_WORK_DIR") or "/data/mutation_work")


def results_dir() -> Path:
    return Path(env("MUTATION_RESULTS_DIR") or "/data/mutation_results")


def slug_from_repo(repo: str) -> str:
    return repo.split("/")[-1].lower()


def claim_job(path: Path) -> Path | None:
    running = path.with_suffix(path.suffix + ".running")
    try:
        path.rename(running)
        return running
    except OSError:
        return None


def finish_job(running: Path, ok: bool) -> None:
    dest_suffix = ".done" if ok else ".failed"
    dest = running.with_name(running.name.replace(".json.running", f".json{dest_suffix}"))
    try:
        running.rename(dest)
    except OSError:
        try:
            running.unlink()
        except OSError:
            pass


def heartbeat() -> None:
    """Touch a heartbeat file each loop (compose healthcheck reads the mtime)."""
    try:
        queue_dir().mkdir(parents=True, exist_ok=True)
        (queue_dir() / "worker-heartbeat").write_text(str(int(time.time())) + "\n", encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Targets / schedule
# ---------------------------------------------------------------------------


def nightly_repos() -> list[dict[str, Any]]:
    """Target configs with mutation.nightly: true."""
    out: list[dict[str, Any]] = []
    tdir = targets_dir()
    if not tdir.is_dir():
        return out
    for path in sorted(tdir.glob("*.yaml")):
        if path.name.startswith("_"):
            continue
        cfg = load_target_file(path) or {}
        mutation = cfg.get("mutation") if isinstance(cfg.get("mutation"), dict) else {}
        if mutation.get("nightly") is not True:
            continue
        repo = str(cfg.get("github") or "")
        if not repo:
            continue
        out.append(
            {
                "repo": repo,
                "target_id": str(cfg.get("id") or path.stem),
                "path": path,
            }
        )
    return out


def schedule_state_path() -> Path:
    return queue_dir() / "nightly-state.json"


def load_schedule_state() -> dict[str, Any]:
    try:
        data = json.loads(schedule_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_schedule_state(state: dict[str, Any]) -> None:
    queue_dir().mkdir(parents=True, exist_ok=True)
    tmp = schedule_state_path().with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, schedule_state_path())


def pending_repos(qdir: Path) -> set[str]:
    repos: set[str] = set()
    for job in qdir.glob("job-*.json"):
        try:
            data = json.loads(job.read_text(encoding="utf-8"))
            repos.add(str(data.get("repo") or "").lower())
        except (OSError, json.JSONDecodeError):
            continue
    return repos


def remote_head_sha(repo: str, token: str) -> str | None:
    """Cheap remote HEAD lookup (no clone). None on any failure."""
    url = f"https://github.com/{repo}.git"
    cmd = ["git", "ls-remote", url, "HEAD"]
    if token:
        try:
            from github_app_auth import git_auth_extraheader

            cmd = ["git", "-c", f"http.https://github.com/.extraheader={git_auth_extraheader(token)}", *cmd]
        except Exception:  # noqa: BLE001 — auth helper optional for public repos
            pass
    git_env = os.environ.copy()
    git_env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=git_env, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or not (result.stdout or "").strip():
        return None
    return (result.stdout or "").split()[0] or None


def last_baseline(slug: str) -> dict[str, Any]:
    """Read the repo's last result summary ({} when none)."""
    path = results_dir() / slug / "latest.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def enqueue_nightly(force: bool = False) -> int:
    """Enqueue due baseline jobs; returns the number enqueued.

    Unchanged repos are skipped (US-008), with two nuances:
      - A partial run (``interrupted_by_budget``, whatever its status) is
        resumed on an unchanged SHA — mutmut continues where it stopped.
      - ``error`` is retried at the normal interval (it can be transient
        infra), unlike final verdicts (ok / no_tests / no_mutants /
        collect_failed / baseline_failed), which would only reproduce
        themselves on unchanged code.
    ``git ls-remote`` failures back off for an hour instead of retrying every
    poll, and a skip sets ``last_check`` (re-check hourly for new commits)
    rather than ``last_full`` (which gates the whole interval).
    """
    if (env("MUTATION_NIGHTLY") or "1") != "1":
        return 0
    qdir = queue_dir()
    qdir.mkdir(parents=True, exist_ok=True)
    interval_h = float(env("MUTATION_NIGHTLY_HOURS") or "24")
    recheck_s = float(env("MUTATION_RECHECK_S") or "3600")
    state = load_schedule_state()
    last: dict[str, Any] = state.get("last_full") if isinstance(state.get("last_full"), dict) else {}
    last_check: dict[str, Any] = state.get("last_check") if isinstance(state.get("last_check"), dict) else {}
    lsremote_fail: dict[str, Any] = (
        state.get("last_lsremote_fail") if isinstance(state.get("last_lsremote_fail"), dict) else {}
    )
    busy = pending_repos(qdir)
    now = time.time()
    token = env("GITHUB_TOKEN") or ""
    enqueued = 0
    for entry in nightly_repos():
        repo = entry["repo"]
        if repo.lower() in busy:
            continue
        key = repo.lower()
        due_interval = (now - float(last.get(key) or 0)) >= interval_h * 3600
        due_recheck = (now - float(last_check.get(key) or 0)) >= recheck_s
        if not force and not (due_interval or due_recheck):
            continue
        slug = slug_from_repo(repo)
        prev = last_baseline(slug)
        # Back off BEFORE calling ls-remote: the point is to not repeat a
        # (potentially 30s-hanging) failing call every poll.
        if (now - float(lsremote_fail.get(key) or 0)) < 3600:
            continue  # silent backoff — already logged within this hour
        head = remote_head_sha(repo, token)
        if head is None:
            log(f"skip {repo}: ls-remote failed this cycle (backing off 1h)")
            state.setdefault("last_lsremote_fail", {})[key] = now
            save_schedule_state(state)
            continue
        if head == str(prev.get("sha") or ""):
            prev_status = str(prev.get("status") or "")
            reached_verdict = prev_status in (
                "ok",
                "no_tests",
                "no_mutants",
                "collect_failed",
                "baseline_failed",
            ) and not prev.get("interrupted_by_budget")
            if reached_verdict:
                log(f"skip {repo}: unchanged sha {head[:10]}, last status={prev_status or 'none'}")
                state.setdefault("last_check", {})[key] = now
                save_schedule_state(state)
                continue
            log(f"{repo}: sha unchanged (last status={prev_status or 'none'}) — resuming")
        job = {
            "kind": "mutation",
            "scope": "full",
            "repo": repo,
            "target_id": entry["target_id"],
            "sha": head,
            "enqueued_at": now,
        }
        dest = qdir / f"job-{int(now * 1000)}-{entry['target_id']}.json"
        tmp = dest.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(job, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, dest)
        state.setdefault("last_full", {})[key] = now
        state.setdefault("last_check", {})[key] = now
        save_schedule_state(state)
        last = state.get("last_full") or {}
        enqueued += 1
        log(f"enqueued nightly baseline for {repo} @ {head[:10]}")
    return enqueued


# ---------------------------------------------------------------------------
# Git
# ---------------------------------------------------------------------------


def _git(args: list[str], *, token: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = ["git"]
    if token:
        from github_app_auth import git_auth_extraheader

        cmd.extend(["-c", f"http.https://github.com/.extraheader={git_auth_extraheader(token)}"])
    cmd.extend(args)
    git_env = os.environ.copy()
    git_env["GIT_TERMINAL_PROMPT"] = "0"
    result = subprocess.run(cmd, capture_output=True, text=True, env=git_env, check=False)
    if check and result.returncode != 0:
        detail = ((result.stderr or "") + (result.stdout or "")).strip()
        raise RuntimeError(f"git exited {result.returncode}: {detail[-300:]}")
    return result


def clone_or_update(repo: str, checkout: Path, branch: str, token: str) -> str:
    """First clone is shallow; later updates fetch + reset --hard + clean so
    the per-repo mutants/ cache and .venv-mutation survive (git only rewrites
    files that actually changed). Returns the checked-out SHA."""
    url = f"https://github.com/{repo}.git"
    if not (checkout / ".git").is_dir():
        checkout.parent.mkdir(parents=True, exist_ok=True)
        if checkout.exists():
            shutil.rmtree(checkout, ignore_errors=True)
        # _git() prepends "git" itself
        cmd = ["clone", "--depth", "1"]
        if branch:
            cmd.extend(["--branch", branch])
        cmd.extend([url, str(checkout)])
        _git(cmd, token=token)
    else:
        _git(["-C", str(checkout), "fetch", "--depth", "1", "origin", branch or "HEAD"], token=token)
        ref = f"origin/{branch}" if branch else "FETCH_HEAD"
        _git(["-C", str(checkout), "reset", "--hard", ref], token=token)
        _git(
            ["-C", str(checkout), "clean", "-fdx", "-e", "mutants", "-e", ".venv-mutation", "-e", "fuzz-artifacts"],
            token=token,
        )
    sha = _git(["-C", str(checkout), "rev-parse", "HEAD"], token=token)
    return (sha.stdout or "").strip()


# ---------------------------------------------------------------------------
# Job processing
# ---------------------------------------------------------------------------


def process_job(job_path: Path) -> bool:
    import mutation_score

    job = json.loads(job_path.read_text(encoding="utf-8"))
    repo = str(job.get("repo") or "")
    if not repo:
        log("job missing repo — drop")
        return True
    slug = slug_from_repo(repo)
    branch = str(job.get("branch") or "")
    token = env("GITHUB_TOKEN") or ""
    checkout = work_dir() / slug / "checkout"
    artifact_dir = work_dir() / slug / "artifacts"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    budget_s = float(env("MUTATION_NIGHTLY_BUDGET_S") or "3600")

    log(f"[{repo}] updating checkout")
    try:
        sha = clone_or_update(repo, checkout, branch, token)
    except RuntimeError as exc:
        log(f"[{repo}] checkout failed: {exc}")
        return False

    venv_python, venv_notes = find_or_create_venv(checkout)
    if not venv_python:
        log(f"[{repo}] no usable venv: {venv_notes}")
        return False

    out_path = artifact_dir / "mutation.json"
    argv = [
        "--repo-root",
        str(checkout),
        "--artifact-dir",
        str(artifact_dir),
        "--phase",
        "nightly",
        "--full",
        "--budget-s",
        str(budget_s),
        "--out",
        str(out_path),
    ]
    rc = mutation_score.main(argv)
    if rc != 0:
        log(f"[{repo}] mutation_score failed rc={rc}")
        return False
    if not out_path.is_file():
        log(f"[{repo}] no mutation.json written")
        return False

    try:
        report = json.loads(out_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log(f"[{repo}] unreadable report: {exc}")
        return False
    report["repo"] = repo
    report["branch"] = branch
    report["sha"] = sha
    report["target_id"] = str(job.get("target_id") or slug)
    report["finished_at"] = int(time.time())
    report.setdefault("degraded", []).extend(venv_notes)

    rdir = results_dir() / slug
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "latest.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with (rdir / "history.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "repo": repo,
                    "sha": sha,
                    "score": report.get("score"),
                    "partial_score": report.get("partial_score"),
                    "status": report.get("status"),
                    "killed": (report.get("counters") or {}).get("killed", 0),
                    "survived": (report.get("counters") or {}).get("survived", 0),
                    "interrupted_by_budget": report.get("interrupted_by_budget", False),
                    "finished_at": report["finished_at"],
                }
            )
            + "\n"
        )
    log(f"[{repo}] baseline done: score={report.get('score')} status={report.get('status')}")
    return True


def enqueue_full(repo: str) -> Path:
    """Write a forced full-scope job (US-009): bypasses the unchanged-SHA skip
    because forced jobs are enqueued directly, never by the scheduler."""
    qdir = queue_dir()
    qdir.mkdir(parents=True, exist_ok=True)
    target_id = slug_from_repo(repo)
    for entry in nightly_repos():
        if entry["repo"].lower() == repo.lower():
            target_id = str(entry["target_id"])
            break
    now = time.time()
    job = {
        "kind": "mutation",
        "scope": "full",
        "force": True,
        "repo": repo,
        "target_id": target_id,
        "enqueued_at": now,
    }
    dest = qdir / f"job-{int(now * 1000)}-{target_id}-forced.json"
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(job, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, dest)
    return dest


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--enqueue-full",
        metavar="OWNER/REPO",
        default=None,
        help="write a forced full-scope job for this repo and exit (docker exec)",
    )
    args = parser.parse_args(argv)
    if args.enqueue_full:
        dest = enqueue_full(args.enqueue_full)
        print(f"enqueued forced full run: {dest}")
        return 0

    qdir = queue_dir()
    qdir.mkdir(parents=True, exist_ok=True)
    poll = float(env("MUTATION_POLL_S") or "15")
    log(f"polling {qdir} every {poll}s (nightly interval {env('MUTATION_NIGHTLY_HOURS') or '24'}h)")
    # Heartbeat from a daemon thread: a long budgeted job must not let the
    # compose healthcheck (mtime window) flag the worker unhealthy.
    stop = threading.Event()
    threading.Thread(target=_heartbeat_loop, args=(stop, poll), daemon=True).start()
    try:
        while True:
            jobs = sorted(qdir.glob("job-*.json"))
            jobs = [j for j in jobs if j.name.endswith(".json") and ".running" not in j.name]
            if not jobs:
                try:
                    enqueue_nightly()
                except Exception as exc:  # noqa: BLE001 — scheduler must not kill the worker
                    log(f"nightly scheduler error: {exc!r}")
                time.sleep(poll)
                continue
            claimed = claim_job(jobs[0])
            if not claimed:
                time.sleep(1)
                continue
            log(f"claimed {claimed.name}")
            try:
                ok = process_job(claimed)
            except Exception as exc:  # noqa: BLE001 — worker must not die
                log(f"job error: {exc!r}")
                ok = False
            finish_job(claimed, ok)
            time.sleep(2)
    finally:
        stop.set()


def _heartbeat_loop(stop: threading.Event, poll: float) -> None:
    while not stop.wait(min(poll, 30.0)):
        heartbeat()


if __name__ == "__main__":
    raise SystemExit(main())
