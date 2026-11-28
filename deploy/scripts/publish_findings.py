#!/usr/bin/env python3
"""Publish proven crashes as GitHub issues and inferred findings as one report.

Pull requests get one review comment. The install pass gets one issue labeled
in the body as cf-onboard-report. Demo BOOM crashes are not filed.

A 403 (issues: write not accepted) does not fail the job. Pull requests still
get a review that says so. The onboard pass writes a local blocked marker.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from asan_helpers import crash_signature, is_demo_boom_crash, parse_asan  # noqa: E402
from llm_repo_review import load_review  # noqa: E402
from mutation_score import render_mutation_section  # noqa: E402
from post_pr_comments import (  # noqa: E402
    COMMENT_POSTED_MARKER,
    build_review_body,
    collect_crashes,
    extract_asan_excerpt,
)

PERMISSION_LINE = (
    "Crash issues were not filed because issues: write is not accepted on this install."
)
ONBOARD_MARKER = "<!-- cf-onboard-report -->"
CRASH_TITLE_PREFIX = "cf-crash:"
GITHUB_BODY_LIMIT = 65536
_LABEL_CRASH = "cf-crash"
_LABEL_ONBOARD = "cf-onboard-report"


def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    return val if val not in (None, "") else default


def require(name: str) -> str:
    val = env(name)
    if not val:
        print(f"error: missing required env {name}", file=sys.stderr)
        sys.exit(2)
    return val


class GitHubStatusError(Exception):
    def __init__(self, code: int, detail: str) -> None:
        self.code = code
        super().__init__(f"GitHub API {code}: {detail[:300]}")


def blocked_marker_path(queue: Path, repo: str) -> Path:
    safe = repo.lower().replace("/", "__")
    return queue / f"onboard-blocked-{safe}"


def write_blocked_marker(queue: Path, repo: str) -> Path:
    queue.mkdir(parents=True, exist_ok=True)
    path = blocked_marker_path(queue, repo)
    path.write_text("issues: write was not accepted\n", encoding="utf-8")
    return path


def record_permission_block(queue: Path, repo: str, *, onboard: bool) -> str:
    """Return the review line. Onboard also records a local marker."""
    if onboard:
        write_blocked_marker(queue, repo)
    return PERMISSION_LINE


def crashes_worth_filing(
    crashes: list[tuple[str, bytes]],
    *,
    smoke_demo: bool,
) -> list[tuple[str, bytes]]:
    if smoke_demo:
        return []
    return [(name, data) for name, data in crashes if not is_demo_boom_crash(data)]


def normalize_summary(text: str) -> str:
    return " ".join((text or "").lower().split())


def finding_in_report(finding: dict, report: str) -> bool:
    path = str(finding.get("path") or "")
    summary = str(finding.get("summary") or "")
    if not path or not summary:
        return False
    return path in (report or "") and normalize_summary(summary) in normalize_summary(report or "")


def filter_inferred_findings(
    findings: list[dict],
    onboard_report: str,
    touched: dict[str, set[int]],
    *,
    have_diff: bool,
) -> list[dict]:
    """Drop findings already written up when the diff does not touch them.

    A finding with no line is dropped on path and summary alone.
    When no diff was captured, line-cited findings are kept.
    """
    kept: list[dict] = []
    for finding in findings:
        if not finding_in_report(finding, onboard_report):
            kept.append(finding)
            continue
        line = finding.get("line")
        if line in (None, ""):
            continue
        if not have_diff:
            kept.append(finding)
            continue
        try:
            line_no = int(line)
        except (TypeError, ValueError):
            continue
        path = str(finding.get("path") or "")
        if line_no in touched.get(path, set()):
            kept.append(finding)
    return kept


def touched_lines_from_diff(diff: str) -> dict[str, set[int]]:
    """New-file line numbers of added lines, keyed by path."""
    out: dict[str, set[int]] = {}
    path = ""
    new_line = 0
    for line in (diff or "").splitlines():
        if line.startswith("+++ "):
            raw = line[4:].strip()
            if raw.startswith("b/"):
                raw = raw[2:]
            path = "" if raw == "/dev/null" else raw
            if path:
                out.setdefault(path, set())
            continue
        if line.startswith("@@"):
            plus = line.find("+")
            if plus < 0:
                continue
            num = []
            for ch in line[plus + 1 :]:
                if ch.isdigit():
                    num.append(ch)
                else:
                    break
            new_line = int("".join(num) or "0")
            continue
        if not path or line.startswith("\\"):
            continue
        if line.startswith("+"):
            out.setdefault(path, set()).add(new_line)
            new_line += 1
        elif line.startswith("-"):
            continue
        else:
            new_line += 1
    return out


def format_finding(finding: dict) -> str:
    path = finding.get("path") or "?"
    line = finding.get("line")
    loc = f"{path}:{line}" if line not in (None, "") else str(path)
    func = finding.get("function") or ""
    summary = finding.get("summary") or ""
    if func:
        return f"- `{loc}` `{func}` — {summary}"
    return f"- `{loc}` — {summary}"


def render_findings(findings: list[dict], *, limit: int) -> tuple[str, int]:
    lines: list[str] = []
    used = 0
    kept = 0
    for finding in findings:
        line = format_finding(finding)
        if used + len(line) + 1 > limit:
            break
        lines.append(line)
        used += len(line) + 1
        kept += 1
    omitted = max(0, len(findings) - kept)
    if omitted:
        lines.append(f"{omitted} findings omitted.")
    return "\n".join(lines), omitted


def augment_review_body(
    body: str,
    *,
    review: dict,
    permission_note: str = "",
    crash_links: list[str] | None = None,
    setup_note: str = "",
    mutation_md: str = "",
) -> str:
    extra: list[str] = []
    status = (review or {}).get("status") or "ok"
    if status == "skipped":
        extra.append("Code review skipped (model unavailable).")
        extra.append("")
    else:
        findings = [item for item in (review.get("findings") or []) if isinstance(item, dict)]
        rendered, _omitted = render_findings(findings, limit=20000)
        extra.append("## Inferred")
        extra.append("")
        extra.append("These findings are from code review. The fuzzer did not reproduce them.")
        extra.append("")
        extra.append(rendered or "No inferred findings.")
        extra.append("")
    if mutation_md.strip():
        extra.append(mutation_md.strip())
        extra.append("")
    if setup_note.strip():
        extra.append(setup_note.strip())
        extra.append("")
    if crash_links:
        extra.append("Proven crash issues:")
        extra.extend(f"- {link}" for link in crash_links)
        extra.append("")
    if permission_note.strip():
        extra.append(permission_note.strip())
        extra.append("")
    return body.rstrip() + "\n\n" + "\n".join(extra).rstrip() + "\n"


def fit_github_body(text: str, *, limit: int = GITHUB_BODY_LIMIT) -> str:
    if len(text) <= limit:
        return text
    note = "\n\n… (truncated) …\n"
    return text[: limit - len(note)] + note


def github_call(method: str, url: str, token: str, body: dict | None = None) -> Any:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "clusterfuzz-local-publish-findings",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise GitHubStatusError(exc.code, detail) from exc


def api_base() -> str:
    return (env("GITHUB_API_URL") or "https://api.github.com").rstrip("/")


def list_open_issues(repo: str, token: str) -> list[dict]:
    url = f"{api_base()}/repos/{repo}/issues?state=open&per_page=100"
    data = github_call("GET", url, token)
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def ensure_label(repo: str, token: str, name: str, color: str) -> None:
    url = f"{api_base()}/repos/{repo}/labels"
    try:
        github_call("POST", url, token, {"name": name, "color": color})
    except GitHubStatusError as exc:
        # 422: label already exists. 403 and anything else surface to the caller.
        if exc.code != 422:
            raise


def create_issue(repo: str, token: str, title: str, body: str, labels: list[str]) -> dict:
    url = f"{api_base()}/repos/{repo}/issues"
    return github_call(
        "POST",
        url,
        token,
        {"title": title, "body": fit_github_body(body), "labels": labels},
    )


def issue_link(issue: dict, repo: str) -> str:
    url = issue.get("html_url")
    number = issue.get("number")
    if url:
        return str(url)
    if number:
        return f"{repo}#{number}"
    return str(issue.get("title") or "issue")


def file_crash_issues(
    repo: str,
    token: str,
    *,
    crashes: list[tuple[str, bytes]],
    log_text: str,
    smoke_demo: bool,
    pr_number: str,
    ui_url: str,
    existing: list[dict] | None = None,
) -> list[str]:
    worth = crashes_worth_filing(crashes, smoke_demo=smoke_demo)
    if not worth:
        return []
    sig = crash_signature(log_text)
    token_title = f"{CRASH_TITLE_PREFIX}{sig}"
    issues = existing if existing is not None else list_open_issues(repo, token)
    for issue in issues:
        if token_title in str(issue.get("title") or ""):
            return [issue_link(issue, repo)]
    info = parse_asan(log_text)
    names = ", ".join(name for name, _data in worth[:10])
    pr_line = f"Pull request: #{pr_number}" if pr_number else "Found on the default branch."
    ui_line = f"Local ClusterFuzz UI: `{ui_url}`" if ui_url else ""
    body = "\n".join(
        [
            f"## {token_title}",
            "",
            f"**{info.bug_type or 'crash'}** — {info.display_frame()}",
            "",
            f"- SUMMARY: `{info.summary}`" if info.summary else "",
            f"- Repro artifact: `{names}`",
            f"- {pr_line}",
            ui_line,
            "",
            "The fuzzer reproduced this crash.",
        ]
    )
    ensure_label(repo, token, _LABEL_CRASH, "d73a4a")
    created = create_issue(
        repo,
        token,
        f"{token_title} {info.bug_type or 'crash'}",
        body,
        [_LABEL_CRASH],
    )
    return [issue_link(created, repo)]


def onboard_issue_exists(issues: list[dict]) -> dict | None:
    for issue in issues:
        title = str(issue.get("title") or "")
        body = str(issue.get("body") or "")
        labels = issue.get("labels") or []
        label_names = []
        for label in labels:
            if isinstance(label, dict):
                label_names.append(str(label.get("name") or ""))
            else:
                label_names.append(str(label))
        if _LABEL_ONBOARD in label_names or ONBOARD_MARKER in body or title == "ClusterFuzz review":
            return issue
    return None


def build_onboard_body(
    *,
    repo: str,
    sha: str,
    review: dict,
    crash_links: list[str],
    permission_note: str,
    setup_note: str,
) -> str:
    fuzz = "No proven crashes."
    if crash_links:
        fuzz = "Proven crashes:\n" + "\n".join(f"- {link}" for link in crash_links)
    if (review or {}).get("status") == "skipped":
        inferred = "Code review skipped (model unavailable)."
    else:
        findings = [item for item in (review.get("findings") or []) if isinstance(item, dict)]
        rendered, _omitted = render_findings(findings, limit=50000)
        inferred = rendered or "No inferred findings."
    parts = [
        ONBOARD_MARKER,
        "## ClusterFuzz review",
        "",
        f"Onboard pass for `{repo}` @ `{sha[:12] if sha else 'default'}`.",
        "",
        "### Fuzz",
        fuzz,
        "",
        "### Inferred",
        "",
        "These findings are from code review. The fuzzer did not reproduce them.",
        "",
        inferred,
        "",
    ]
    if setup_note.strip():
        parts.extend(["### Setup", setup_note.strip(), ""])
    if permission_note.strip():
        parts.extend([permission_note.strip(), ""])
    return fit_github_body("\n".join(parts))


def post_pr_review(repo: str, pr_number: str, token: str, body: str) -> dict:
    url = f"{api_base()}/repos/{repo}/pulls/{pr_number}/reviews"
    return github_call("POST", url, token, {"body": fit_github_body(body), "event": "COMMENT"})


def _read_setup_note(artifact_dir: Path) -> str:
    path = artifact_dir / "setup_note.txt"
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _mark_comment(artifact_dir: Path) -> None:
    try:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        (artifact_dir / COMMENT_POSTED_MARKER).write_text("1\n", encoding="utf-8")
    except OSError as exc:
        print(f"warning: could not write comment marker: {exc}", file=sys.stderr)


def publish(artifact_dir: Path) -> int:
    token = require("GITHUB_TOKEN")
    repo = require("GITHUB_REPOSITORY")
    onboard = (env("ONBOARD") or "0") == "1"
    pr_number = env("PR_NUMBER") or ""
    sha = env("GITHUB_SHA") or ""
    ui_url = env("CLUSTERFUZZ_UI_URL") or "http://127.0.0.1:9300"
    smoke = (env("SMOKE_DEMO") or "") in ("1", "true", "TRUE", "yes")
    queue = Path(env("GITHUB_APP_QUEUE_DIR") or "/data/github_app_queue")
    dry = env("DRY_RUN") == "1"

    log_path = artifact_dir / "fuzz.log"
    log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    crashes = collect_crashes(artifact_dir, int(env("COMMENT_MAX_CRASHES") or "10"))
    review = load_review(artifact_dir / "review.json")
    setup_note = _read_setup_note(artifact_dir)
    permission_note = ""
    crash_links: list[str] = []

    diff_path = artifact_dir / "review.diff"
    have_diff = diff_path.is_file()
    diff_text = diff_path.read_text(encoding="utf-8", errors="replace") if have_diff else ""
    touched = touched_lines_from_diff(diff_text) if have_diff else {}

    existing: list[dict] = []
    if not dry:
        try:
            existing = list_open_issues(repo, token)
        except GitHubStatusError as exc:
            if exc.code == 403:
                permission_note = record_permission_block(queue, repo, onboard=onboard)
            else:
                print(f"warning: could not list issues: {exc}", file=sys.stderr)

    if not permission_note and not dry:
        try:
            crash_links = file_crash_issues(
                repo,
                token,
                crashes=crashes,
                log_text=log_text,
                smoke_demo=smoke,
                pr_number=pr_number,
                ui_url=ui_url,
                existing=existing,
            )
        except GitHubStatusError as exc:
            if exc.code == 403:
                permission_note = record_permission_block(queue, repo, onboard=onboard)
            else:
                print(f"warning: crash issue failed: {exc}", file=sys.stderr)
    elif dry:
        crash_links = []
        if crashes_worth_filing(crashes, smoke_demo=smoke):
            crash_links = [f"dry-run:{CRASH_TITLE_PREFIX}{crash_signature(log_text)}"]

    if not onboard and review.get("status") != "skipped":
        report_body = ""
        for issue in existing:
            if onboard_issue_exists([issue]):
                report_body = str(issue.get("body") or "")
                break
        findings = [item for item in (review.get("findings") or []) if isinstance(item, dict)]
        review = dict(review)
        review["findings"] = filter_inferred_findings(
            findings,
            report_body,
            touched,
            have_diff=have_diff,
        )

    if onboard:
        if onboard_issue_exists(existing):
            print(f"==> onboard report already open for {repo}")
            _mark_comment(artifact_dir)
            return 0
        body = build_onboard_body(
            repo=repo,
            sha=sha,
            review=review,
            crash_links=crash_links,
            permission_note=permission_note,
            setup_note=setup_note,
        )
        if dry:
            print(body)
            _mark_comment(artifact_dir)
            return 0
        if permission_note:
            print(f"==> onboard issue not filed: {permission_note}")
            return 0
        try:
            ensure_label(repo, token, _LABEL_ONBOARD, "0e8a16")
            create_issue(repo, token, "ClusterFuzz review", body, [_LABEL_ONBOARD])
        except GitHubStatusError as exc:
            if exc.code == 403:
                record_permission_block(queue, repo, onboard=True)
                print(f"==> onboard issue not filed: {PERMISSION_LINE}")
                return 0
            print(f"error: onboard issue failed: {exc}", file=sys.stderr)
            return 1
        _mark_comment(artifact_dir)
        return 0

    if not pr_number:
        print("error: PR_NUMBER required for pull-request publish", file=sys.stderr)
        return 2
    base = build_review_body(
        crashes,
        extract_asan_excerpt(log_text),
        log_text,
        ui_url,
        repo,
        pr_number,
        triage_md=(
            (artifact_dir / "triage.md").read_text(encoding="utf-8", errors="replace")
            if (artifact_dir / "triage.md").is_file()
            else ""
        ),
        title=env("REVIEW_TITLE"),
        smoke_demo=smoke,
    )
    mutation_json = artifact_dir / "mutation.json"
    mutation_md = ""
    if mutation_json.is_file():
        try:
            mutation_report = json.loads(mutation_json.read_text(encoding="utf-8", errors="replace"))
            mutation_md = render_mutation_section(mutation_report)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"warning: mutation report ignored: {exc}", file=sys.stderr)
    body = augment_review_body(
        base,
        review=review,
        permission_note=permission_note,
        crash_links=crash_links,
        setup_note=setup_note,
        mutation_md=mutation_md,
    )
    if dry:
        print(body)
        _mark_comment(artifact_dir)
        return 0
    try:
        post_pr_review(repo, pr_number, token, body)
    except GitHubStatusError as exc:
        print(f"error: review comment failed: {exc}", file=sys.stderr)
        return 1
    _mark_comment(artifact_dir)
    return 0


def main() -> int:
    artifact_dir = Path(env("ARTIFACT_DIR") or "./fuzz-artifacts")
    return publish(artifact_dir)


if __name__ == "__main__":
    raise SystemExit(main())
