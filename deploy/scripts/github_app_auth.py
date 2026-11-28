#!/usr/bin/env python3
"""GitHub App JWT and installation access tokens."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

try:
    import jwt  # PyJWT
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "error: PyJWT required — pip install 'PyJWT[crypto]'"
    ) from exc


def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    return val if val not in (None, "") else default


def require(name: str) -> str:
    val = env(name)
    if not val:
        raise RuntimeError(f"missing required env {name}")
    return val


def load_private_key() -> str:
    path = require("GITHUB_APP_PRIVATE_KEY_PATH")
    pem = Path(path).read_text(encoding="utf-8")
    if "BEGIN" not in pem:
        raise RuntimeError(f"invalid private key at {path}")
    return pem


def app_jwt(app_id: str | None = None, private_key: str | None = None) -> str:
    app_id = app_id or require("GITHUB_APP_ID")
    private_key = private_key or load_private_key()
    now = int(time.time())
    payload = {
        "iat": now - 60,
        "exp": now + 9 * 60,
        "iss": app_id,
    }
    return jwt.encode(payload, private_key, algorithm="RS256")


def github_request(
    method: str,
    url: str,
    token: str,
    *,
    token_type: str = "Bearer",
    body: dict[str, Any] | None = None,
    accept: str = "application/vnd.github+json",
) -> Any:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Accept": accept,
            "Authorization": f"{token_type} {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "clusterfuzz-local-github-app",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        # GET missing ref → caller may create
        if exc.code == 404 and method == "GET":
            raise FileNotFoundError(f"GitHub API 404 {url}\n{detail}") from exc
        raise RuntimeError(f"GitHub API {method} {url} failed: {exc.code}\n{detail}") from exc


def installation_token(
    installation_id: int | str,
    *,
    api: str | None = None,
) -> str:
    """Mint a short-lived installation access token."""
    api = (api or env("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
    token = app_jwt()
    url = f"{api}/app/installations/{installation_id}/access_tokens"
    # GitHub Apps authenticate JWT as "Bearer"
    result = github_request("POST", url, token, body={})
    access = result.get("token")
    if not access:
        raise RuntimeError(f"no token in installation response: {result}")
    return str(access)


def post_issue_comment(
    repo: str,
    issue_number: int | str,
    body: str,
    token: str,
    *,
    api: str | None = None,
) -> dict[str, Any]:
    api = (api or env("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
    url = f"{api}/repos/{repo}/issues/{issue_number}/comments"
    return github_request("POST", url, token, body={"body": body})


def api_base(api: str | None = None) -> str:
    return (api or env("GITHUB_API_URL") or "https://api.github.com").rstrip("/")


def get_repo(repo: str, token: str, *, api: str | None = None) -> dict[str, Any]:
    return github_request("GET", f"{api_base(api)}/repos/{repo}", token)


def get_ref(
    repo: str,
    ref: str,
    token: str,
    *,
    api: str | None = None,
) -> dict[str, Any]:
    """ref like 'heads/main' or 'heads/chore/cf-harness-x'."""
    ref = ref.lstrip("/")
    if not ref.startswith("heads/") and not ref.startswith("tags/"):
        ref = f"heads/{ref}"
    return github_request("GET", f"{api_base(api)}/repos/{repo}/git/ref/{ref}", token)


def create_ref(
    repo: str,
    ref: str,
    sha: str,
    token: str,
    *,
    api: str | None = None,
) -> dict[str, Any]:
    if not ref.startswith("refs/"):
        ref = f"refs/heads/{ref.removeprefix('heads/')}"
    return github_request(
        "POST",
        f"{api_base(api)}/repos/{repo}/git/refs",
        token,
        body={"ref": ref, "sha": sha},
    )


def update_ref(
    repo: str,
    ref: str,
    sha: str,
    token: str,
    *,
    force: bool = True,
    api: str | None = None,
) -> dict[str, Any]:
    ref = ref.lstrip("/")
    if ref.startswith("refs/heads/"):
        ref = ref[len("refs/") :]
    if not ref.startswith("heads/"):
        ref = f"heads/{ref}"
    return github_request(
        "PATCH",
        f"{api_base(api)}/repos/{repo}/git/refs/{ref}",
        token,
        body={"sha": sha, "force": force},
    )


def create_blob(
    repo: str,
    content: str,
    token: str,
    *,
    encoding: str = "utf-8",
    api: str | None = None,
) -> str:
    result = github_request(
        "POST",
        f"{api_base(api)}/repos/{repo}/git/blobs",
        token,
        body={"content": content, "encoding": encoding},
    )
    sha = result.get("sha")
    if not sha:
        raise RuntimeError(f"no blob sha: {result}")
    return str(sha)


def create_tree(
    repo: str,
    base_tree: str,
    entries: list[dict[str, Any]],
    token: str,
    *,
    api: str | None = None,
) -> str:
    """entries: [{path, content}] — creates blobs then a tree."""
    tree = []
    for ent in entries:
        if ent.get("delete") or ent.get("content") is None:
            tree.append(
                {
                    "path": ent["path"],
                    "mode": ent.get("mode", "100644"),
                    "type": "blob",
                    "sha": None,
                }
            )
            continue
        blob_sha = create_blob(repo, ent["content"], token, api=api)
        tree.append(
            {
                "path": ent["path"],
                "mode": ent.get("mode", "100644"),
                "type": "blob",
                "sha": blob_sha,
            }
        )
    result = github_request(
        "POST",
        f"{api_base(api)}/repos/{repo}/git/trees",
        token,
        body={"base_tree": base_tree, "tree": tree},
    )
    sha = result.get("sha")
    if not sha:
        raise RuntimeError(f"no tree sha: {result}")
    return str(sha)


def create_commit(
    repo: str,
    message: str,
    tree_sha: str,
    parent_sha: str,
    token: str,
    *,
    api: str | None = None,
) -> str:
    result = github_request(
        "POST",
        f"{api_base(api)}/repos/{repo}/git/commits",
        token,
        body={"message": message, "tree": tree_sha, "parents": [parent_sha]},
    )
    sha = result.get("sha")
    if not sha:
        raise RuntimeError(f"no commit sha: {result}")
    return str(sha)


def create_pull_request(
    repo: str,
    *,
    title: str,
    body: str,
    head: str,
    base: str,
    token: str,
    draft: bool = False,
    api: str | None = None,
) -> dict[str, Any]:
    return github_request(
        "POST",
        f"{api_base(api)}/repos/{repo}/pulls",
        token,
        body={
            "title": title,
            "body": body,
            "head": head,
            "base": base,
            "draft": draft,
        },
    )


def merge_pull_request(
    repo: str,
    number: int | str,
    token: str,
    *,
    merge_method: str = "merge",
    commit_title: str | None = None,
    commit_message: str | None = None,
    sha: str | None = None,
    api: str | None = None,
) -> dict[str, Any]:
    """Merge a pull request via PUT /repos/{repo}/pulls/{number}/merge."""
    body: dict[str, Any] = {"merge_method": merge_method}
    if commit_title:
        body["commit_title"] = commit_title
    if commit_message:
        body["commit_message"] = commit_message
    if sha:
        body["sha"] = sha
    return github_request(
        "PUT",
        f"{api_base(api)}/repos/{repo}/pulls/{number}/merge",
        token,
        body=body,
    )


def list_open_pulls(
    repo: str,
    token: str,
    *,
    head: str | None = None,
    api: str | None = None,
) -> list[dict[str, Any]]:
    url = f"{api_base(api)}/repos/{repo}/pulls?state=open&per_page=50"
    if head:
        # head must be owner:branch for the pulls filter
        owner = repo.split("/")[0]
        branch = head.split(":")[-1]
        url += f"&head={owner}:{branch}"
    result = github_request("GET", url, token)
    return result if isinstance(result, list) else []


def find_open_harness_pr(
    repo: str,
    token: str,
    *,
    branch_prefix: str = "chore/cf-harness-",
    api: str | None = None,
) -> dict[str, Any] | None:
    """Return an open PR whose head branch starts with branch_prefix."""
    pulls = list_open_pulls(repo, token, api=api)
    for pr in pulls:
        head = (pr.get("head") or {}).get("ref") or ""
        if head.startswith(branch_prefix):
            return pr
    return None


def commit_files_branch(
    repo: str,
    *,
    branch: str,
    base_branch: str,
    files: dict[str, str],
    message: str,
    token: str,
    api: str | None = None,
    deletes: list[str] | None = None,
) -> str:
    """Create/update branch with file contents (path → text). Returns commit sha."""
    base_ref = get_ref(repo, f"heads/{base_branch}", token, api=api)
    base_sha = base_ref["object"]["sha"]
    commit_obj = github_request(
        "GET",
        f"{api_base(api)}/repos/{repo}/git/commits/{base_sha}",
        token,
    )
    base_tree = commit_obj["tree"]["sha"]
    entries: list[dict[str, Any]] = [
        {"path": p, "content": c} for p, c in sorted(files.items())
    ]
    for rel in deletes or []:
        entries.append({"path": rel, "delete": True})
    if not entries:
        raise RuntimeError("no files or deletes to commit")
    tree_sha = create_tree(repo, base_tree, entries, token, api=api)
    commit_sha = create_commit(repo, message, tree_sha, base_sha, token, api=api)

    # Create or force-update branch
    try:
        create_ref(repo, branch, commit_sha, token, api=api)
    except RuntimeError:
        update_ref(repo, branch, commit_sha, token, force=True, api=api)
    return commit_sha
