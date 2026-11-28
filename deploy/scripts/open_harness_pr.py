#!/usr/bin/env python3
"""Open (or reuse) a durable harness PR on a target repo as the GitHub App.

Env / args:
  --repo OWNER/REPO
  --token / GITHUB_TOKEN
  --base-branch (default: repo default)
  --files-json '{"fuzz/x_fuzzer.py": "...", ...}'  OR  --from-dir DIR
  --title / --body
  --trigger-pr N — optional issue comment on the triggering PR with the URL
  --branch-prefix chore/cf-harness- (idempotent: reuse any open PR with this prefix)
  HARNESS_PR_AUTO_MERGE — default 1: merge after create/reuse; set 0 to leave open

Exit 0 on success (prints pr_url=...). Exit 1 on error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from github_app_auth import (  # noqa: E402
    commit_files_branch,
    create_pull_request,
    find_open_harness_pr,
    get_repo,
    merge_pull_request,
    post_issue_comment,
)


def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    return val if val not in (None, "") else default


def log(msg: str) -> None:
    print(f"==> open_harness_pr: {msg}", flush=True)


def auto_merge_enabled() -> bool:
    return (env("HARNESS_PR_AUTO_MERGE", "1") or "1") != "0"


def slug_from_repo(repo: str) -> str:
    name = repo.split("/")[-1].lower()
    return re.sub(r"[^a-z0-9-]", "-", name)


def collect_files_from_dir(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        # Only commit harness-related paths
        if not (
            rel.startswith("fuzz/")
            or rel.endswith("_fuzzer.py")
            or rel.endswith(("_fuzzer.c", "_fuzzer.cc", "_fuzzer.cpp"))
        ):
            continue
        files[rel] = path.read_text(encoding="utf-8", errors="replace")
    return files


def try_auto_merge(
    repo: str,
    number: int | str,
    token: str,
    *,
    title: str | None = None,
) -> bool:
    """Merge the harness PR. Returns True on success; fail-open on error."""
    if not auto_merge_enabled():
        print("merged=0")
        return False
    try:
        result = merge_pull_request(
            repo,
            number,
            token,
            merge_method="merge",
            commit_title=title,
        )
        if result.get("merged"):
            log(f"merged PR #{number}")
            print("merged=1")
            return True
        log(f"merge not completed for PR #{number}: {result}")
        print("merged=0")
        return False
    except RuntimeError as exc:
        log(f"auto-merge failed (leaving open): {exc}")
        print("merged=0")
        return False


def trigger_comment_body(*, url: str, reused: bool, merged: bool) -> str:
    if merged:
        action = "reused and merged" if reused else "opened and merged"
        return (
            f"ClusterFuzz {action} a harness PR "
            f"(timed fuzz continues on this job): {url}"
        )
    if reused:
        if auto_merge_enabled():
            return (
                "ClusterFuzz already has an open harness PR "
                f"(auto-merge failed, left open; timed fuzz continues on this job): {url}"
            )
        return (
            f"ClusterFuzz already has an open harness PR "
            f"(timed fuzz continues on this job): {url}"
        )
    if auto_merge_enabled():
        return (
            "ClusterFuzz opened a harness PR "
            f"(auto-merge failed, left open; timed fuzz continues on this job): {url}"
        )
    return (
        "ClusterFuzz opened a harness PR for review "
        f"(timed fuzz continues on this job with the proposed files): {url}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=env("GITHUB_REPOSITORY") or "")
    parser.add_argument("--token-env", default="GITHUB_TOKEN")
    parser.add_argument("--base-branch", default="")
    parser.add_argument("--branch-prefix", default="chore/cf-harness-")
    parser.add_argument("--files-json", default="")
    parser.add_argument("--from-dir", type=Path, default=None)
    parser.add_argument("--title", default="")
    parser.add_argument("--body", default="")
    parser.add_argument(
        "--body-extra",
        default="",
        help="Appended to the PR body (e.g. mutation evidence) for new PRs",
    )
    parser.add_argument("--trigger-pr", default=env("PR_NUMBER") or "")
    parser.add_argument("--short-sha", default=(env("GITHUB_SHA") or "head")[:7])
    parser.add_argument(
        "--delete-json",
        default="",
        help='JSON list of paths to delete (stub harnesses), e.g. ["fuzz/init_fuzzer.py"]',
    )
    args = parser.parse_args(argv)

    if not args.repo:
        print("error: --repo required", file=sys.stderr)
        return 1
    token = env(args.token_env) or env("GITHUB_TOKEN")
    if not token:
        print(f"error: missing token env {args.token_env}", file=sys.stderr)
        return 1

    files: dict[str, str] = {}
    if args.files_json:
        raw = json.loads(args.files_json)
        if not isinstance(raw, dict):
            print("error: --files-json must be an object", file=sys.stderr)
            return 1
        files = {str(k): str(v) for k, v in raw.items()}
    elif args.from_dir:
        files = collect_files_from_dir(args.from_dir.resolve())
    deletes: list[str] = []
    if args.delete_json:
        raw_del = json.loads(args.delete_json)
        if isinstance(raw_del, list):
            deletes = [str(x) for x in raw_del if str(x).strip()]
    deletes = [d for d in deletes if d not in files]

    existing = find_open_harness_pr(
        args.repo, token, branch_prefix=args.branch_prefix
    )
    if existing:
        url = existing.get("html_url") or ""
        number = existing.get("number")
        head_ref = ((existing.get("head") or {}).get("ref") or "").strip()
        base = (
            ((existing.get("base") or {}).get("ref") or "").strip()
            or args.base_branch
            or "main"
        )
        log(f"reusing open harness PR {url}")
        if (files or deletes) and head_ref:
            title = args.title or existing.get("title") or "chore: add ClusterFuzz harness"
            log(
                f"updating {head_ref}: {len(files)} file(s), deleting {len(deletes)}"
            )
            commit_files_branch(
                args.repo,
                branch=head_ref,
                base_branch=base,
                files=files,
                message=title,
                token=token,
                deletes=deletes,
            )
        elif not files and not deletes:
            log("open harness PR exists; nothing new to commit")
        print(f"pr_url={url}")
        print(f"pr_number={number}")
        print("reused=1")
        merged = False
        if number is not None:
            merged = try_auto_merge(
                args.repo,
                number,
                token,
                title=existing.get("title") or None,
            )
        else:
            print("merged=0")
        if args.trigger_pr:
            try:
                post_issue_comment(
                    args.repo,
                    args.trigger_pr,
                    trigger_comment_body(url=url, reused=True, merged=merged),
                    token,
                )
            except RuntimeError as exc:
                log(f"trigger comment failed: {exc}")
        return 0

    if not files and not deletes:
        print("error: no harness files to commit", file=sys.stderr)
        return 1

    repo_info = get_repo(args.repo, token)
    base = args.base_branch or repo_info.get("default_branch") or "main"
    slug = slug_from_repo(args.repo)
    branch = f"{args.branch_prefix}{slug}-{args.short_sha}"

    title = args.title or f"chore: add ClusterFuzz harness ({slug})"
    if auto_merge_enabled():
        body = args.body or (
            "Automated harness proposal from the ClusterFuzz GitHub App.\n\n"
            "This PR is auto-merged when `HARNESS_PR_AUTO_MERGE=1` (default). "
            "Timed PR fuzz runs once a harness is on the default branch "
            "(and on this harness PR itself if left open).\n"
        )
    else:
        body = args.body or (
            "Automated harness proposal from the ClusterFuzz GitHub App.\n\n"
            "Please review the entrypoint and side effects before merging. "
            "Timed PR fuzz will run once a harness is on the default branch "
            "(and on this harness PR itself).\n"
        )
    if args.body_extra.strip():
        body = body.rstrip() + "\n\n" + args.body_extra.strip() + "\n"

    log(f"committing {len(files)} file(s), deleting {len(deletes)} to {branch} (base={base})")
    commit_files_branch(
        args.repo,
        branch=branch,
        base_branch=base,
        files=files,
        message=title,
        token=token,
        deletes=deletes,
    )
    pr = create_pull_request(
        args.repo,
        title=title,
        body=body,
        head=branch,
        base=base,
        token=token,
    )
    url = pr.get("html_url") or ""
    number = pr.get("number")
    log(f"opened {url}")
    print(f"pr_url={url}")
    print(f"pr_number={number}")
    print("reused=0")

    merged = False
    if number is not None:
        merged = try_auto_merge(args.repo, number, token, title=title)
    else:
        print("merged=0")

    if args.trigger_pr and url:
        try:
            post_issue_comment(
                args.repo,
                args.trigger_pr,
                trigger_comment_body(url=url, reused=False, merged=merged),
                token,
            )
        except RuntimeError as exc:
            log(f"trigger comment failed: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
