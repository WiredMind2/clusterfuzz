#!/usr/bin/env python3
"""Sourcery-style ClusterFuzz GitHub App: webhooks + local fuzz worker.

Endpoints:
  GET  /healthz
  POST /github/webhooks

Env: see deploy/env/github-app.env.example
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

# Allow importing sibling modules when run as a script
_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from github_app_auth import (  # noqa: E402
    api_base,
    app_jwt,
    github_request,
    installation_token,
    post_issue_comment,
)
from load_target_config import apply_target_to_environ, find_target  # noqa: E402

# Stable marker so App job comments are recognizable / dedupable.
COMMENT_MARKER = "<!-- clusterfuzz-app-job -->"
COMMENT_POSTED_MARKER = ".cf_comment_posted"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("cf-github-app")


def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    return val if val not in (None, "") else default


def require(name: str) -> str:
    val = env(name)
    if not val:
        raise RuntimeError(f"missing required env {name}")
    return val


def deploy_dir() -> Path:
    return Path(env("DEPLOY_DIR") or str(_SCRIPTS.parent)).resolve()


def queue_dir() -> Path:
    p = Path(env("GITHUB_APP_QUEUE_DIR") or "/data/github_app_queue")
    p.mkdir(parents=True, exist_ok=True)
    return p


def work_dir() -> Path:
    p = Path(env("GITHUB_APP_WORK_DIR") or "/data/github_app_work")
    p.mkdir(parents=True, exist_ok=True)
    return p


def deny_list_path() -> Path:
    return Path(
        env("GITHUB_APP_DENY_LIST")
        or str(deploy_dir() / "github" / "app" / "deny-repos.txt")
    )


ONBOARD_MARKER = "<!-- cf-onboard-report -->"
_OPT_OUT_LINES = ("enabled: false", "enabled:false", "enabled: 0", "enabled: no")


def clusterfuzz_config_disables(text: str) -> bool:
    """True when .clusterfuzz.yml sets enabled: false."""
    for line in (text or "").splitlines():
        stripped = line.split("#", 1)[0].strip().lower()
        if stripped in _OPT_OUT_LINES:
            return True
    return False


def blocked_marker_name(repo: str) -> str:
    return "onboard-blocked-" + repo.lower().replace("/", "__")


def blocked_repos(queue: Path) -> set[str]:
    out: set[str] = set()
    if not queue.is_dir():
        return out
    prefix = "onboard-blocked-"
    for path in queue.glob("onboard-blocked-*"):
        stem = path.name[len(prefix) :]
        if "__" not in stem:
            continue
        owner, name = stem.split("__", 1)
        out.add(f"{owner}/{name}")
    return out


def pending_onboard_repos(queue: Path) -> set[str]:
    out: set[str] = set()
    if not queue.is_dir():
        return out
    for pattern in ("job-*.json", "job-*.claimed"):
        for path in queue.glob(pattern):
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if (job.get("kind") or "pr") != "onboard":
                continue
            repo = (job.get("repository") or "").strip().lower()
            if repo:
                out.add(repo)
    return out


def onboard_max_age_days() -> int:
    """Backfill skips repos whose last push is older than this many days."""
    try:
        return int(env("GITHUB_APP_ONBOARD_MAX_AGE_DAYS") or "90")
    except ValueError:
        return 90


def repo_is_stale(item: dict[str, Any], max_age_days: int) -> bool:
    """True for archived repos or repos whose last push predates the cutoff.

    Missing/unparseable ``pushed_at`` counts as stale so boot-time scans stay
    conservative instead of digging into repos of unknown age. ``max_age_days``
    of 0 disables the age check; archived repos are always stale.
    """
    if item.get("archived"):
        return True
    if max_age_days <= 0:
        return False
    pushed_at = (item.get("pushed_at") or "").strip()
    try:
        pushed = datetime.fromisoformat(pushed_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - pushed) > timedelta(days=max_age_days)


def select_onboard_repos(
    repos: list[dict[str, Any]],
    *,
    deny: set[str],
    blocked: set[str],
    pending: set[str],
    reported: set[str],
    opted_out: set[str],
) -> list[dict[str, Any]]:
    """Repos that still need the one default-branch pass."""
    chosen: list[dict[str, Any]] = []
    for repo in repos:
        full = (repo.get("full_name") or "").strip()
        key = full.lower()
        if not full:
            continue
        if key in deny or key in blocked or key in pending or key in reported or key in opted_out:
            continue
        chosen.append(repo)
    return chosen


def installation_repos(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Repos named on an installation or installation_repositories webhook."""
    installation = payload.get("installation") or {}
    installation_id = installation.get("id")
    account = ((installation.get("account") or {}).get("login") or "").strip()
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key in ("repositories", "repositories_added"):
        for item in payload.get(key) or []:
            if not isinstance(item, dict):
                continue
            full = (item.get("full_name") or "").strip()
            if not full:
                name = (item.get("name") or "").strip()
                if account and name:
                    full = f"{account}/{name}"
            if not full or full.lower() in seen:
                continue
            seen.add(full.lower())
            found.append(
                {
                    "full_name": full,
                    "default_branch": item.get("default_branch") or "",
                    "installation_id": installation_id,
                }
            )
    return found


def load_deny_set() -> set[str]:
    path = deny_list_path()
    if not path.is_file():
        return set()
    out: set[str] = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.split("#", 1)[0].strip()
        if s:
            out.add(s.lower())
    return out


def verify_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    received = signature_header.removeprefix("sha256=")
    return hmac.compare_digest(expected, received)


def enqueue_job(job: dict[str, Any]) -> Path:
    q = queue_dir()
    job_id = job.get("id") or str(uuid.uuid4())
    job["id"] = job_id
    job["enqueued_at"] = time.time()
    path = q / f"job-{job_id}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(job, indent=2), encoding="utf-8")
    tmp.rename(path)
    log.info(
        "enqueued %s %s for %s#%s",
        job_id,
        job.get("kind") or "pr",
        job.get("repository"),
        job.get("pr_number") or "-",
    )
    return path


def enqueue_onboard_jobs(repos: list[dict[str, Any]]) -> list[Path]:
    """Queue kind=onboard jobs. Caller has already applied skip rules."""
    paths: list[Path] = []
    for repo in repos:
        full = repo["full_name"]
        paths.append(
            enqueue_job(
                {
                    "kind": "onboard",
                    "repository": full,
                    "installation_id": repo.get("installation_id"),
                    "default_branch": repo.get("default_branch") or "",
                    "pr_number": "",
                    "sha": "",
                    "base_sha": "",
                    "action": "onboard",
                }
            )
        )
    return paths


def claim_next_job() -> Path | None:
    q = queue_dir()
    jobs = sorted(q.glob("job-*.json"), key=lambda p: p.stat().st_mtime)
    for path in jobs:
        claimed = path.with_suffix(".claimed")
        try:
            path.rename(claimed)
            return claimed
        except FileNotFoundError:
            continue
        except OSError:
            continue
    return None


def git_auth_extraheader(token: str) -> str:
    """GitHub git smart-HTTP accepts Basic x-access-token, not Bearer."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return f"AUTHORIZATION: basic {basic}"


def redact_secrets(text: str, *secrets: str) -> str:
    out = text or ""
    for secret in secrets:
        if secret:
            out = out.replace(secret, "REDACTED")
    out = re.sub(r"ghs_[A-Za-z0-9_]+", "REDACTED", out)
    out = re.sub(
        r"https://x-access-token:[^@\s]+@",
        "https://x-access-token:REDACTED@",
        out,
    )
    return out


def run_git(args: list[str], *, token: str, env: dict[str, str], check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run git with captured output; never raise with token-bearing argv."""
    result = subprocess.run(
        args,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    if check and result.returncode != 0:
        stderr = redact_secrets((result.stderr or "").strip(), token)
        stdout = redact_secrets((result.stdout or "").strip(), token)
        detail = stderr or stdout or "(no output)"
        raise RuntimeError(f"git exited {result.returncode}: {detail[:500]}")
    return result


def clone_pr_head(repo: str, sha: str, dest: Path, token: str, base_sha: str = "") -> None:
    """Shallow-clone PR head without embedding the token in the remote URL."""
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    url = f"https://github.com/{repo}.git"
    # Prefer http.extraheader (Basic x-access-token) over embedding the token in
    # the remote URL so it does not land in `git remote -v` or process lists.
    header = git_auth_extraheader(token)
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    run_git(
        [
            "git",
            "-c",
            f"http.https://github.com/.extraheader={header}",
            "clone",
            "--depth",
            "50",
            url,
            str(dest),
        ],
        token=token,
        env=env,
    )
    git_c = ["git", "-C", str(dest), "-c", f"http.https://github.com/.extraheader={header}"]
    run_git(
        [*git_c, "fetch", "--depth", "50", "origin", sha],
        token=token,
        env=env,
    )
    if base_sha:
        run_git(
            [*git_c, "fetch", "--depth", "50", "origin", base_sha],
            token=token,
            env=env,
            check=False,
        )
    run_git(
        ["git", "-C", str(dest), "checkout", "--force", sha],
        token=token,
        env=env,
    )
    # Reuse durable harnesses from the default branch; drop leftover stubs
    # that still exist on the product branch.
    if base_sha:
        overlay = deploy_dir() / "scripts" / "llm_scaffold_harness.py"
        subprocess.run(
            [
                sys.executable,
                str(overlay),
                "--overlay-fuzz",
                "--repo-root",
                str(dest),
                "--base",
                base_sha,
                "--head",
                sha,
            ],
            check=False,
            capture_output=True,
            text=True,
        )


def clone_default_branch(repo: str, dest: Path, token: str, branch: str = "") -> str:
    """Shallow-clone the default branch. Returns the checked-out SHA."""
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    url = f"https://github.com/{repo}.git"
    header = git_auth_extraheader(token)
    git_env = os.environ.copy()
    git_env["GIT_TERMINAL_PROMPT"] = "0"
    clone_cmd = [
        "git",
        "-c",
        f"http.https://github.com/.extraheader={header}",
        "clone",
        "--depth",
        "1",
    ]
    if branch:
        clone_cmd.extend(["--branch", branch])
    clone_cmd.extend([url, str(dest)])
    run_git(clone_cmd, token=token, env=git_env)
    result = run_git(
        ["git", "-C", str(dest), "rev-parse", "HEAD"],
        token=token,
        env=git_env,
    )
    return (result.stdout or "").strip()


def sanitize_error_message(exc: BaseException, *secrets: str) -> str:
    msg = redact_secrets(f"{type(exc).__name__}: {exc}", *secrets)
    # Keep a single short line for the PR comment.
    return " ".join(msg.split())[:400]


def job_log_path(artifact_dir: Path) -> Path:
    return artifact_dir / "job.log"


def job_log_tail(path: Path, *, lines: int = 40, secrets: tuple[str, ...] = ()) -> str:
    """Return a sanitized tail of job.log for logs / PR comments."""
    if not path.is_file():
        return "(no job.log)"
    text = path.read_text(encoding="utf-8", errors="replace")
    tail_lines = text.splitlines()[-lines:]
    tail = "\n".join(tail_lines).strip() or "(empty job.log)"
    return redact_secrets(tail, *secrets)


def run_fuzz_script(
    script: Path,
    *,
    env_vars: dict[str, str],
    cwd: Path,
    artifact_dir: Path,
) -> int:
    """Run run_pr_fuzz_job.sh, teeing stdout+stderr to artifact_dir/job.log and console."""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    log_path = job_log_path(artifact_dir)
    with log_path.open("w", encoding="utf-8", errors="replace") as log_f:
        proc = subprocess.Popen(
            ["bash", str(script)],
            env=env_vars,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            log_f.write(line)
            log_f.flush()
            sys.stdout.write(line)
            sys.stdout.flush()
        return proc.wait()


def comment_posted_marker(artifact_dir: Path) -> Path:
    return artifact_dir / COMMENT_POSTED_MARKER


def post_job_status_comment(
    repo: str,
    pr_number: str,
    token: str,
    title: str,
    detail: str,
) -> bool:
    """Post a fail-open status comment. Returns True if the API call succeeded."""
    body = "\n".join(
        [
            COMMENT_MARKER,
            f"## {title}",
            "",
            detail.strip(),
            "",
            "_Posted by ClusterFuzz local glue (GitHub App — not upstream ClusterFuzz)._",
            "",
        ]
    )
    try:
        post_issue_comment(repo, pr_number, body, token)
        log.info("posted status comment on %s#%s: %s", repo, pr_number, title)
        return True
    except Exception as exc:
        log.error(
            "failed to post status comment on %s#%s: %s",
            repo,
            pr_number,
            sanitize_error_message(exc, token),
        )
        return False


def _status_comment(
    *,
    onboard: bool,
    repo: str,
    pr_number: str,
    token: str | None,
    title: str,
    detail: str,
) -> None:
    if onboard or not token or not pr_number:
        return
    post_job_status_comment(repo, pr_number, token, title, detail)


def run_job(job_path: Path) -> None:
    job = json.loads(job_path.read_text(encoding="utf-8"))
    kind = job.get("kind") or "pr"
    onboard = kind == "onboard"
    repo = job["repository"]
    pr_number = str(job.get("pr_number") or "")
    sha = job.get("sha") or ""
    base_sha = job.get("base_sha") or ""
    installation_id = job.get("installation_id")
    default_branch = job.get("default_branch") or ""
    job_id = job.get("id", job_path.stem)

    deny = load_deny_set()
    if repo.lower() in deny:
        log.info("deny-list skip %s", repo)
        job_path.unlink(missing_ok=True)
        return

    if not onboard and (not sha or not pr_number or not installation_id):
        log.error("job %s missing sha/pr/installation", job_id)
        job_path.unlink(missing_ok=True)
        return
    if onboard and not installation_id:
        log.error("job %s missing installation", job_id)
        job_path.unlink(missing_ok=True)
        return

    log.info("start job %s %s %s#%s @ %s", job_id, kind, repo, pr_number or "-", (sha or "")[:12])
    token: str | None = None
    dest = work_dir() / job_id
    artifact_dir = dest / "fuzz-artifacts"
    try:
        try:
            token = installation_token(installation_id)
        except Exception as exc:
            log.error(
                "job %s token mint failed: %s — retrying once for comment-only",
                job_id,
                sanitize_error_message(exc),
            )
            try:
                token = installation_token(installation_id)
            except Exception as exc2:
                log.error(
                    "job %s cannot comment without install token: %s",
                    job_id,
                    sanitize_error_message(exc2),
                )
                return

        try:
            if onboard:
                sha = clone_default_branch(repo, dest, token, default_branch)
            else:
                clone_pr_head(repo, sha, dest, token, base_sha=base_sha)
        except Exception as exc:
            log.error(
                "job %s checkout failed: %s",
                job_id,
                sanitize_error_message(exc, token),
            )
            _status_comment(
                onboard=onboard,
                repo=repo,
                pr_number=pr_number,
                token=token,
                title="ClusterFuzz local — error (checkout)",
                detail=(
                    f"Failed to check out `{repo}` @ `{(sha or '')[:12]}`.\n\n"
                    f"`{sanitize_error_message(exc, token)}`"
                ),
            )
            return

        env_vars = os.environ.copy()
        env_vars.update(
            {
                "REPO_ROOT": str(dest),
                "DEPLOY_DIR": str(deploy_dir()),
                "GITHUB_TOKEN": token,
                "GITHUB_REPOSITORY": repo,
                "PR_NUMBER": pr_number,
                "GITHUB_SHA": sha,
                "BASE_SHA": base_sha,
                "ARTIFACT_DIR": str(artifact_dir),
                "TARGET_ID": repo.split("/")[-1].lower(),
                "COMMENT_SOURCE": "github-app",
                "ONBOARD": "1" if onboard else "0",
            }
        )
        cfg = find_target(target_id=env_vars["TARGET_ID"], github_repo=repo)
        if cfg:
            log.info(
                "loaded target config %s (engine=%s)",
                cfg.get("_path"),
                cfg.get("engine"),
            )
            env_vars = apply_target_to_environ(cfg, env_vars)
        else:
            log.info("no target YAML for %s — auto defaults", repo)
        script = deploy_dir() / "scripts" / "run_pr_fuzz_job.sh"
        result_code = run_fuzz_script(
            script,
            env_vars=env_vars,
            cwd=dest,
            artifact_dir=artifact_dir,
        )
        if result_code != 0:
            tail = job_log_tail(
                job_log_path(artifact_dir),
                lines=40,
                secrets=(token,),
            )
            log.error(
                "job %s failed with exit %s\n--- job.log tail ---\n%s\n--- end ---",
                job_id,
                result_code,
                tail,
            )
            if not comment_posted_marker(artifact_dir).is_file():
                _status_comment(
                    onboard=onboard,
                    repo=repo,
                    pr_number=pr_number,
                    token=token,
                    title="ClusterFuzz local — error (fuzz job)",
                    detail=(
                        f"PR fuzz job exited with code `{result_code}` "
                        f"for `{repo}` @ `{sha[:12]}`.\n\n"
                        f"<details><summary>job.log (last lines)</summary>\n\n"
                        f"```\n{tail}\n```\n\n</details>"
                    ),
                )
        else:
            log.info("job %s finished ok", job_id)
            if not comment_posted_marker(artifact_dir).is_file():
                # Script claimed success but never posted — still guarantee a comment.
                _status_comment(
                    onboard=onboard,
                    repo=repo,
                    pr_number=pr_number,
                    token=token,
                    title="ClusterFuzz local — completed (no review body)",
                    detail=(
                        f"Job finished for `{repo}` @ `{sha[:12]}`, but no PR "
                        "review comment was recorded by the fuzz script."
                    ),
                )
    except Exception as exc:
        log.error(
            "job %s crashed: %s",
            job_id,
            sanitize_error_message(exc, token or ""),
        )
        _status_comment(
            onboard=onboard,
            repo=repo,
            pr_number=pr_number,
            token=token,
            title="ClusterFuzz local — error",
            detail=f"`{sanitize_error_message(exc, token or '')}`",
        )
    finally:
        keep = env("GITHUB_APP_KEEP_WORK") == "1"
        if not keep and dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        done = job_path.with_suffix(".done")
        try:
            job_path.rename(done)
            # Retain a few done markers; prune old
            _prune_done()
        except OSError:
            job_path.unlink(missing_ok=True)


def _prune_done(keep: int = 50) -> None:
    q = queue_dir()
    done = sorted(q.glob("job-*.done"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in done[keep:]:
        path.unlink(missing_ok=True)


class WorkerPool:
    def __init__(self, max_workers: int) -> None:
        self.max_workers = max(1, max_workers)
        self._active = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def start(self) -> None:
        t = threading.Thread(target=self._loop, name="cf-github-app-dispatcher", daemon=True)
        t.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                can = self._active < self.max_workers
            if not can:
                time.sleep(1)
                continue
            claimed = claim_next_job()
            if not claimed:
                time.sleep(1)
                continue
            with self._lock:
                self._active += 1

            def _run(path: Path = claimed) -> None:
                try:
                    run_job(path)
                finally:
                    with self._lock:
                        self._active -= 1

            threading.Thread(target=_run, name=f"fuzz-{claimed.stem}", daemon=True).start()


MUTATION_COMMAND = "/cf-mutation-full"
# Distinct from COMMENT_MARKER: command receipts must never be confused with
# PR fuzz-result comments (post_issue_comment creates, never edits — this
# marker only keeps the two comment families identifiable).
MUTATION_COMMAND_MARKER = "<!-- cf-mutation-command -->"
_MUTATION_ENQUEUE_LOCK = threading.Lock()


def mutation_queue_dir() -> Path:
    """Queue consumed by mutation_worker.py (separate from the fuzz queue)."""
    p = Path(env("MUTATION_QUEUE_DIR") or "/data/mutation_queue")
    p.mkdir(parents=True, exist_ok=True)
    return p


def pending_forced_mutation_repos(mq: Path) -> set[str]:
    """Repos with a FORCED mutation job already pending (US-010 dedupe).

    Non-forced (nightly) jobs must not suppress a forced request: the
    scheduler would skip an unchanged-SHA nightly job, and then the user's
    forced run would never happen. Malformed queue files are skipped.
    """
    out: set[str] = set()
    for path in mq.glob("job-*.json"):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(job, dict) or job.get("force") is not True:
            continue
        repo = str(job.get("repo") or "").strip().lower()
        if repo:
            out.add(repo)
    return out


def commenter_has_write(repo: str, username: str, token: str) -> bool | None:
    """Collaborator permission check (write / maintain / admin pass).

    None means the lookup itself failed — callers treat that as fail-closed so
    a flaky API can never authorize a CPU-heavy run for an unknown user.
    """
    from urllib.parse import quote

    url = f"{api_base()}/repos/{repo}/collaborators/{quote(username)}/permission"
    try:
        data = github_request("GET", url, token)
    except Exception as exc:
        log.error(
            "permission lookup %s@%s failed: %s",
            username,
            repo,
            sanitize_error_message(exc),
        )
        return None
    permission = str((data or {}).get("permission") or "")
    return permission in ("admin", "maintain", "write")


def handle_issue_comment(payload: dict[str, Any]) -> tuple[int, str]:
    """`/cf-mutation-full` on an installed repo's PR or issue (US-010).

    Enqueues a forced full-scope job for the mutation worker. Authorization is
    the collaborator-permission API (write+), fail-closed on lookup errors.
    Bot senders are skipped before any token is minted; permission-rejections
    reply once (deterministic), lookup failures stay silent in the log only.
    The acknowledgement is posted from a daemon thread so webhook latency
    stays inside GitHub's 10s delivery window.
    """
    if payload.get("action") != "created":
        return 200, f"ignored action={payload.get('action')}"
    issue = payload.get("issue") or {}
    comment = payload.get("comment") or {}
    repo = (payload.get("repository") or {}).get("full_name")
    user_obj = comment.get("user") or {}
    username = str(user_obj.get("login") or "")
    body = str(comment.get("body") or "")
    number = issue.get("number")
    installation_id = (payload.get("installation") or {}).get("id")
    if not repo or not username or number is None or not installation_id:
        return 400, "missing repo/user/number/installation"

    first_line = body.lstrip().splitlines()[0].strip() if body.strip() else ""
    if first_line.split()[:1] != [MUTATION_COMMAND]:
        return 200, "not a command"
    # Bots (including our own replies triggering echo events) never mutate.
    if str(user_obj.get("type") or "").lower() == "bot":
        return 200, "ignored bot sender"
    if repo.lower() in load_deny_set():
        return 200, "denied"

    is_pr = bool(issue.get("pull_request"))
    surface = "pull request" if is_pr else "issue"
    try:
        token = installation_token(installation_id)
    except Exception as exc:
        log.error(
            "mutation command token failed for %s#%s: %s",
            repo,
            number,
            sanitize_error_message(exc),
        )
        return 502, "token failed"

    def _reply(text: str) -> None:
        try:
            post_issue_comment(repo, number, f"{MUTATION_COMMAND_MARKER}\n{text}", token)
        except Exception as exc:
            log.error(
                "mutation command reply on %s#%s failed: %s",
                repo,
                number,
                sanitize_error_message(exc, token),
            )

    allowed = commenter_has_write(repo, username, token)
    if allowed is False:
        # Deterministic rejection: one receipt, the commenter knows why.
        _reply(
            f"`{MUTATION_COMMAND}` rejected: @{username} needs write access on `{repo}` "
            "to trigger deep runs."
        )
        return 200, "rejected permissions"
    if allowed is None:
        # Transient lookup failure — stay silent in the thread, log only.
        return 503, "permission lookup failed"

    with _MUTATION_ENQUEUE_LOCK:
        mq = mutation_queue_dir()
        if repo.lower() in pending_forced_mutation_repos(mq):
            _reply(
                f"A forced deep mutation run for `{repo}` is already queued — ignoring the "
                f"duplicate `{MUTATION_COMMAND}` from @{username}."
            )
            return 200, "already queued"
        job = {
            "kind": "mutation",
            "scope": "full",
            "force": True,
            "repo": repo,
            "target_id": re.sub(r"[^a-z0-9-]", "-", repo.split("/")[-1].lower()),
            "trigger": {
                "type": "slash-command",
                "user": username,
                "pull" if is_pr else "issue": int(number),
            },
        }
        dest = mq / f"job-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}-{job['target_id']}-slash.json"
        tmp = dest.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(job, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, dest)
    log.info(
        "mutation slash command by %s on %s#%s (%s) -> %s",
        username,
        repo,
        number,
        surface,
        dest.name,
    )
    ack_text = (
        f"Queued a deep mutation baseline for `{repo}` (default branch). The nightly worker "
        f"runs forced jobs one-at-a-time with its configured budget; results land in "
        f"`data/mutation_results/` on the farm host. Triggered by @{username}."
    )
    threading.Thread(
        target=_reply,
        args=(ack_text,),
        daemon=True,
    ).start()
    return 202, "queued mutation run"


def handle_pull_request(payload: dict[str, Any]) -> tuple[int, str]:
    action = payload.get("action")
    if action not in ("opened", "synchronize", "reopened"):
        return 200, f"ignored action={action}"

    pr = payload.get("pull_request") or {}
    repo_obj = payload.get("repository") or {}
    installation = payload.get("installation") or {}
    repo = repo_obj.get("full_name")
    if not repo:
        return 400, "missing repository"
    if repo.lower() in load_deny_set():
        log.info("deny-list drop webhook for %s", repo)
        return 200, "denied"

    # Draft PRs: still fuzz (Sourcery-like); no special skip
    # Do not enqueue jobs for our own harness PRs — the triggering product PR
    # already copies those files and runs timed fuzz. A second job on the
    # short-lived chore/cf-harness-* PR produced error comments (e.g. #5).
    user = ((pr.get("user") or {}).get("login") or "").lower()
    head_ref = ((pr.get("head") or {}).get("ref") or "")
    if head_ref.startswith("chore/cf-harness-") or user in {
        "clusterfuzz[bot]",
        "clusterfuzz",
    }:
        log.info("ignore harness-bot PR %s ref=%s", repo, head_ref)
        return 200, "ignored harness PR"
    sha = (pr.get("head") or {}).get("sha")
    number = pr.get("number")
    installation_id = installation.get("id")
    if not sha or not number or not installation_id:
        return 400, "missing sha/number/installation"

    enqueue_job(
        {
            "kind": "pr",
            "repository": repo,
            "pr_number": number,
            "sha": sha,
            "base_sha": (pr.get("base") or {}).get("sha") or "",
            "installation_id": installation_id,
            "action": action,
        }
    )
    return 202, "queued"


def handle_installation(payload: dict[str, Any]) -> tuple[int, str]:
    """Queue one onboard job per newly installed repo. Local skips only.

    The startup backfill also skips repos that already have a report or an
    opt-out file. Publish dedups a second cf-onboard-report issue.
    """
    action = payload.get("action")
    if action not in ("created", "added"):
        return 200, f"ignored action={action}"
    repos = installation_repos(payload)
    if not repos:
        return 200, "no repositories"
    queue = queue_dir()
    chosen = select_onboard_repos(
        repos,
        deny=load_deny_set(),
        blocked=blocked_repos(queue),
        pending=pending_onboard_repos(queue),
        reported=set(),
        opted_out=set(),
    )
    if not chosen:
        return 200, "queued 0"
    enqueue_onboard_jobs(chosen)
    return 202, f"queued {len(chosen)}"


class Handler(BaseHTTPRequestHandler):
    server_version = "ClusterFuzzGitHubApp/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("%s - " + fmt, self.address_string(), *args)

    def _send(self, code: int, body: str, content_type: str = "text/plain") -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/healthz", "/health", "/"):
            q = queue_dir()
            pending = len(list(q.glob("job-*.json")))
            claimed = len(list(q.glob("job-*.claimed")))
            oldest_age = 0.0
            for p in list(q.glob("job-*.json")) + list(q.glob("job-*.claimed")):
                try:
                    age = time.time() - p.stat().st_mtime
                    oldest_age = max(oldest_age, age)
                except OSError:
                    pass
            body = (
                f"ok queue_pending={pending} queue_claimed={claimed} "
                f"oldest_job_age_s={int(oldest_age)}\n"
            )
            self._send(200, body)
            return
        self._send(404, "not found\n")

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path != "/github/webhooks":
            self._send(404, "not found\n")
            return
        length = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(length) if length else b""
        try:
            secret = require("GITHUB_APP_WEBHOOK_SECRET")
        except RuntimeError as exc:
            log.error("%s", exc)
            self._send(500, "server misconfigured\n")
            return
        sig = self.headers.get("X-Hub-Signature-256")
        if not verify_signature(secret, body, sig):
            self._send(401, "invalid signature\n")
            return
        event = self.headers.get("X-GitHub-Event", "")
        if event == "ping":
            self._send(200, "pong\n")
            return
        try:
            payload = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError:
            self._send(400, "bad json\n")
            return
        try:
            if event == "pull_request":
                code, msg = handle_pull_request(payload)
            elif event == "issue_comment":
                code, msg = handle_issue_comment(payload)
            elif event in ("installation", "installation_repositories"):
                code, msg = handle_installation(payload)
            else:
                self._send(200, f"ignored event={event}\n")
                return
        except Exception:
            log.exception("webhook handler failed")
            self._send(500, "handler error\n")
            return
        self._send(code, msg + "\n")


def _decode_github_content(payload: dict[str, Any]) -> str:
    raw = str(payload.get("content") or "")
    if payload.get("encoding") == "base64":
        return base64.b64decode(raw).decode("utf-8", errors="replace")
    return raw


def repo_opted_out(repo: str, token: str) -> bool | None:
    """True if .clusterfuzz.yml disables the repo, False if not, None if lookup failed."""
    api = api_base()
    for name in (".clusterfuzz.yml", ".clusterfuzz.yaml"):
        url = f"{api}/repos/{repo}/contents/{name}"
        try:
            data = github_request("GET", url, token)
        except FileNotFoundError:
            continue
        except Exception as exc:
            log.error("opt-out lookup %s failed: %s", repo, sanitize_error_message(exc))
            return None
        if isinstance(data, dict):
            return clusterfuzz_config_disables(_decode_github_content(data))
        return False
    return False


def repo_has_onboard_report(repo: str, token: str) -> bool | None:
    """True if an open cf-onboard-report issue exists. None if the lookup failed."""
    api = api_base()
    url = f"{api}/repos/{repo}/issues?state=open&labels=cf-onboard-report&per_page=5"
    try:
        data = github_request("GET", url, token)
    except FileNotFoundError:
        return False
    except Exception as exc:
        log.error("onboard-report lookup %s failed: %s", repo, sanitize_error_message(exc))
        return None
    if not isinstance(data, list):
        return None
    return len(data) > 0


def _installation_repo_pages(token: str) -> list[dict[str, Any]]:
    api = api_base()
    found: list[dict[str, Any]] = []
    for page_num in range(1, 11):
        page = github_request(
            "GET",
            f"{api}/installation/repositories?per_page=100&page={page_num}",
            token,
        )
        raw = page.get("repositories") if isinstance(page, dict) else None
        if not isinstance(raw, list) or not raw:
            break
        found.extend(item for item in raw if isinstance(item, dict))
        if len(raw) < 100:
            break
    return found


def run_backfill() -> int:
    """Enqueue onboard jobs for installed repos that have not been reviewed yet."""
    api = api_base()
    try:
        jwt_token = app_jwt()
        installations = github_request("GET", f"{api}/app/installations", jwt_token)
    except Exception as exc:
        log.error("backfill installations failed: %s", sanitize_error_message(exc))
        return 0
    if isinstance(installations, dict):
        installations = installations.get("installations") or []
    if not isinstance(installations, list):
        return 0

    queue = queue_dir()
    deny = load_deny_set()
    blocked = blocked_repos(queue)
    pending = pending_onboard_repos(queue)
    max_age = onboard_max_age_days()
    queued = 0
    skipped_stale = 0
    for inst in installations:
        if not isinstance(inst, dict) or not inst.get("id"):
            continue
        iid = inst["id"]
        try:
            token = installation_token(iid)
            raw_repos = _installation_repo_pages(token)
        except Exception as exc:
            log.error("backfill installation %s failed: %s", iid, sanitize_error_message(exc))
            continue
        normalized: list[dict[str, Any]] = []
        reported: set[str] = set()
        opted: set[str] = set()
        for item in raw_repos:
            full = (item.get("full_name") or "").strip()
            if not full:
                continue
            if repo_is_stale(item, max_age):
                skipped_stale += 1
                continue
            normalized.append(
                {
                    "full_name": full,
                    "default_branch": item.get("default_branch") or "",
                    "installation_id": iid,
                }
            )
            key = full.lower()
            has_report = repo_has_onboard_report(full, token)
            if has_report is None:
                opted.add(key)
                continue
            if has_report:
                reported.add(key)
                continue
            disabled = repo_opted_out(full, token)
            if disabled is None or disabled:
                opted.add(key)
        chosen = select_onboard_repos(
            normalized,
            deny=deny,
            blocked=blocked,
            pending=pending,
            reported=reported,
            opted_out=opted,
        )
        enqueue_onboard_jobs(chosen)
        for repo in chosen:
            pending.add(repo["full_name"].lower())
        queued += len(chosen)
    log.info(
        "backfill queued %s onboard job(s) (skipped %s stale/archived, max_age=%sd)",
        queued,
        skipped_stale,
        max_age,
    )
    return queued


def start_backfill() -> None:
    if env("GITHUB_APP_SKIP_BACKFILL") == "1":
        log.info("onboard backfill skipped")
        return

    def _run() -> None:
        try:
            run_backfill()
        except Exception:
            log.exception("onboard backfill failed")

    threading.Thread(target=_run, name="cf-onboard-backfill", daemon=True).start()


def main() -> int:
    bind = env("GITHUB_APP_BIND") or "127.0.0.1"
    port = int(env("GITHUB_APP_PORT") or "9310")
    # Validate critical env early
    require("GITHUB_APP_ID")
    require("GITHUB_APP_WEBHOOK_SECRET")
    require("GITHUB_APP_PRIVATE_KEY_PATH")
    if not Path(require("GITHUB_APP_PRIVATE_KEY_PATH")).is_file():
        log.error("private key not found at %s", env("GITHUB_APP_PRIVATE_KEY_PATH"))
        return 2

    max_workers = int(env("GITHUB_APP_MAX_WORKERS") or "1")
    pool = WorkerPool(max_workers)
    pool.start()
    start_backfill()

    httpd = ThreadingHTTPServer((bind, port), Handler)
    log.info(
        "listening on http://%s:%s/github/webhooks (public: https://fuzzing.tetrazero.com/github/webhooks)",
        bind,
        port,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("shutting down")
    finally:
        pool.stop()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
