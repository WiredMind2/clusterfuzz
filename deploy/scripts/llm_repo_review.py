#!/usr/bin/env python3
"""Diff- or tree-scoped code review. Writes fuzz-artifacts/review.json.

Fail-open: a missing model, a bad response, or LLM_FUZZ_ENABLED=0 still
writes status=skipped and exits 0 so fuzz publishing continues.

Env:
  LLM_FUZZ_ENABLED          — 0 skips the model call
  LLM_FUZZ_MAX_PROMPT_CHARS — default 8000
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from llm_chat import chat  # noqa: E402

_SKIP_PARTS = {
    "fuzz",
    "vendor",
    "vendored",
    "third_party",
    "node_modules",
    "dist",
    "build",
    "generated",
    ".git",
}
_DOC_EXT = {".md", ".rst", ".txt", ".adoc"}
_SOURCE_EXT = {
    ".py",
    ".c",
    ".cc",
    ".cpp",
    ".cxx",
    ".h",
    ".hh",
    ".hpp",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".go",
    ".rs",
    ".java",
    ".rb",
    ".php",
    ".cs",
    ".swift",
    ".kt",
}


def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    return val if val not in (None, "") else default


def is_review_candidate(path: str) -> bool:
    """Product source worth reading. Skips fuzz, vendored, generated, docs, and secrets."""
    raw = path.replace("\\", "/").strip()
    if raw.startswith("./"):
        raw = raw[2:]
    if not raw or raw.endswith("/"):
        return False
    parts = [part for part in raw.split("/") if part]
    if any(part in _SKIP_PARTS for part in parts):
        return False
    name = parts[-1]
    lower = name.lower()
    if lower.startswith(".env") or lower.endswith(".pem") or lower in {"id_rsa", "id_ed25519"}:
        return False
    if "generated" in lower or lower.endswith((".min.js", ".lock")):
        return False
    suffix = Path(name).suffix.lower()
    if suffix in _DOC_EXT:
        return False
    return suffix in _SOURCE_EXT


def cap_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 20] + "\n… (truncated) …\n"


def skipped_review(reason: str) -> dict:
    return {"status": "skipped", "reason": reason, "findings": []}


def write_review(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def load_review(path: Path) -> dict:
    """Missing or invalid JSON is a skipped review."""
    if not path.is_file():
        return skipped_review("missing")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return skipped_review("invalid")
    if not isinstance(data, dict):
        return skipped_review("invalid")
    findings = data.get("findings")
    if not isinstance(findings, list):
        findings = []
    status = data.get("status") or "ok"
    if status not in ("ok", "skipped"):
        status = "skipped"
    return {
        "status": status,
        "reason": str(data.get("reason") or ""),
        "findings": [item for item in findings if isinstance(item, dict)],
    }


def parse_model_findings(text: str) -> list[dict]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    data = json.loads(raw)
    items = data.get("findings") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("model JSON has no findings list")
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").replace("\\", "/").lstrip("./")
        summary = " ".join(str(item.get("summary") or "").split())
        if not path or not summary or not is_review_candidate(path):
            continue
        line_out = None
        if item.get("line") not in (None, ""):
            try:
                line_out = int(item["line"])
            except (TypeError, ValueError):
                line_out = None
        out.append(
            {
                "path": path,
                "line": line_out,
                "function": str(item.get("function") or ""),
                "summary": summary,
                "kind": "inferred",
            }
        )
    return out


def collect_tree_files(repo: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(repo.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(repo).as_posix()
        if is_review_candidate(rel):
            found.append(rel)
    return found


def git_diff_text(repo: Path, base: str, head: str) -> str:
    if not base:
        return ""
    result = subprocess.run(
        ["git", "-C", str(repo), "diff", "-U0", f"{base}...{head}"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        result = subprocess.run(
            ["git", "-C", str(repo), "diff", "-U0", base, head],
            check=False,
            capture_output=True,
            text=True,
        )
    if result.returncode != 0:
        return ""
    return result.stdout or ""


def diff_name_only(diff: str) -> list[str]:
    names: list[str] = []
    for line in diff.splitlines():
        if not line.startswith("+++ "):
            continue
        raw = line[4:].strip()
        if raw == "/dev/null":
            continue
        if raw.startswith("b/"):
            raw = raw[2:]
        if raw and raw not in names:
            names.append(raw)
    return names


def read_for_prompt(repo: Path, rel: str, remaining: int) -> str:
    path = repo / rel
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if "PRIVATE KEY" in text or "BEGIN OPENSSH" in text:
        return ""
    body = text[:remaining]
    return f"\n### {rel}\n{body}\n"


def build_prompt(chunks: str) -> str:
    return (
        "Review this code for likely bugs and risky patterns: logic errors, "
        "security issues, and API misuse. Skip style and maintainability. "
        "Every finding is inferred, not a reproduced crash. "
        "Return JSON only: "
        '{"findings":[{"path":"","line":1,"function":"","summary":""}]}. '
        "Omit anything you would not call a likely bug. Do not include secrets.\n"
        f"{chunks}"
    )


def run_review(
    repo: Path,
    artifact_dir: Path,
    *,
    tree: bool,
    base: str,
    head: str,
) -> dict:
    out_path = artifact_dir / "review.json"
    if (env("LLM_FUZZ_ENABLED") or "1") == "0":
        payload = skipped_review("disabled")
        write_review(out_path, payload)
        return payload

    diff = ""
    if tree:
        files = collect_tree_files(repo)
    else:
        diff = git_diff_text(repo, base, head)
        files = [rel for rel in diff_name_only(diff) if is_review_candidate(rel)]
        if not base:
            payload = skipped_review("no diff")
            write_review(out_path, payload)
            return payload

    limit = int(env("LLM_FUZZ_MAX_PROMPT_CHARS") or "8000")
    chunks: list[str] = []
    used = 0
    for rel in files:
        if used >= limit:
            break
        piece = read_for_prompt(repo, rel, limit - used)
        if not piece:
            continue
        chunks.append(piece)
        used += len(piece)
    prompt = cap_text(build_prompt("".join(chunks)), limit + 600)
    try:
        raw = chat(
            [
                {
                    "role": "system",
                    "content": "You report likely bugs as JSON. You do not invent fuzzers.",
                },
                {"role": "user", "content": prompt},
            ],
            json_mode=True,
            temperature=0.1,
        )
        findings = parse_model_findings(raw)
    except Exception as exc:
        payload = skipped_review(type(exc).__name__)
        write_review(out_path, payload)
        return payload

    payload = {"status": "ok", "reason": "", "findings": findings}
    write_review(out_path, payload)
    if not tree:
        (artifact_dir / "review.diff").write_text(diff, encoding="utf-8")
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write review.json for a repo checkout")
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--artifact-dir", required=True)
    parser.add_argument("--tree", action="store_true")
    parser.add_argument("--base", default="")
    parser.add_argument("--head", default="HEAD")
    args = parser.parse_args(argv)
    try:
        run_review(
            Path(args.repo_root),
            Path(args.artifact_dir),
            tree=args.tree,
            base=args.base,
            head=args.head,
        )
    except Exception as exc:
        write_review(Path(args.artifact_dir) / "review.json", skipped_review(type(exc).__name__))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
