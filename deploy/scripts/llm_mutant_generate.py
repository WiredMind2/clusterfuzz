#!/usr/bin/env python3
"""LLM mutant generation over the PR diff (LLMorpheus-style placeholder prompts).

Reads ARTIFACT_DIR/review.diff (written by llm_repo_review.py), extracts changed
Python hunks, and for each affected file asks the configured LLM for bug-like
replacements of selected expressions (rendered as PLACEHOLDER_N tokens).
Every candidate is validated locally before it is written out:

  - the original expression must occur exactly once in the file
  - the mutated module must still ast.parse

Output: ARTIFACT_DIR/llm_mutants.json  {"mutants": [{file, old, new, reason}]}
Fail-open: provider errors, unparseable replies, and validation failures all
degrade to fewer (or zero) mutants; the script always exits 0.

Env:
  LLM_MUTANT_GEN_ENABLED (default 1), LLM_MUTANT_GEN_MAX (default 10),
  LLM_MUTANT_GEN_MAX_FILES (default 3), plus the shared LLM_FUZZ_* provider set.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
import urllib.error
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from llm_chat import chat, provider_label, resolve_config  # noqa: E402

_PLACEHOLDER_PREFIX = "PLACEHOLDER_"
_MAX_FILE_CHARS = 6000


def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    return val if val not in (None, "") else default


def log(msg: str) -> None:
    print(f"==> llm_mutant_generate: {msg}", flush=True)


def changed_python_from_diff(diff_text: str) -> list[tuple[str, set[int]]]:
    """Return (path, added-line-numbers) for changed .py files in a git diff.

    Same parsing contract as publish_findings.touched_lines_from_diff, limited
    to .py paths.
    """
    from publish_findings import touched_lines_from_diff

    touched = touched_lines_from_diff(diff_text or "")
    return [(p, lines) for p, lines in touched.items() if p.endswith(".py")]


def select_expressions(src: str, changed_lines: set[int], cap: int) -> list[str]:
    """Pick mutable expression source segments, preferring changed lines."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    lines = src.splitlines()
    candidates: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Compare, ast.BinOp, ast.BoolOp, ast.UnaryOp, ast.Constant)):
            continue
        if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float, bool)):
            continue
        try:
            segment = ast.get_source_segment(src, node)
        except (TypeError, ValueError):
            continue
        if not segment or len(segment) > 80 or "\n" in segment:
            continue
        if segment.strip() in ("True", "False", "None"):
            continue
        score = 0 if node.lineno in changed_lines else 1
        candidates.append((score, segment))
    candidates.sort(key=lambda item: item[0])
    out: list[str] = []
    seen: set[str] = set()
    for _score, segment in candidates:
        key = segment.strip()
        if key in seen:
            continue
        if src.count(segment) != 1:
            continue
        seen.add(key)
        out.append(segment)
        if len(out) >= cap:
            break
    return out


def render_with_placeholders(src: str, expressions: list[str]) -> tuple[str | None, list[str]]:
    """Replace each expression with PLACEHOLDER_N; None when any is missing."""
    rendered = src
    placeholders: list[str] = []
    for i, expr in enumerate(expressions, 1):
        token = f"{_PLACEHOLDER_PREFIX}{i}"
        if rendered.count(expr) != 1:
            return None, []
        rendered = rendered.replace(expr, token, 1)
        placeholders.append(token)
    return rendered, placeholders


def parse_placeholder_reply(reply: str, placeholders: list[str]) -> dict[str, list[str]]:
    """Extract {placeholder: [alternatives]} from the model's JSON reply."""
    try:
        data = json.loads(reply)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", reply, re.S)
        if not m:
            return {}
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError:
            return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, list[str]] = {}
    for token, alts in data.items():
        if token not in placeholders or not isinstance(alts, list):
            continue
        cleaned = [str(a) for a in alts if isinstance(a, str) and a.strip()]
        if cleaned:
            out[token] = cleaned[:3]
    return out


def generate_for_file(
    repo_root: Path,
    rel_path: str,
    changed_lines: set[int],
    *,
    provider_label_text: str,
    max_expr: int,
    max_mutants_per_file: int,
) -> tuple[list[dict[str, str]], list[str]]:
    """Return (mutants, notes) for one changed Python file."""
    notes: list[str] = []
    target = repo_root / rel_path
    if not target.is_file():
        return [], [f"{rel_path}: file missing in checkout"]
    try:
        src = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [], [f"{rel_path}: unreadable ({exc.__class__.__name__})"]
    if len(src) > _MAX_FILE_CHARS * 2:
        return [], [f"{rel_path}: too large for generation"]

    expressions = select_expressions(src, changed_lines, cap=max_expr)
    if not expressions:
        return [], [f"{rel_path}: no mutable expressions selected"]
    rendered, placeholders = render_with_placeholders(src, expressions)
    if rendered is None:
        return [], [f"{rel_path}: expression anchors drifted"]

    prompt = (
        "You are testing whether this Python file's tests catch bugs. "
        "Each PLACEHOLDER_N token replaced an expression. For each placeholder, "
        "propose up to 2 realistic, subtle, bug-like replacement expressions "
        "(e.g. swap an operator, off-by-one, inverted condition, wrong constant). "
        "Keep the file syntactically valid. Reply with ONLY JSON: "
        '{"PLACEHOLDER_1": ["alt", ...], ...}\n\n' + rendered[:_MAX_FILE_CHARS]
    )
    try:
        reply = chat(
            [
                {
                    "role": "system",
                    "content": (
                        "You generate subtle code mutations for mutation testing. "
                        "Reply with JSON only — placeholder keys mapping to lists "
                        "of replacement expressions. No markdown fences."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
        ).strip()
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, OSError) as exc:
        return [], [f"{rel_path}: {provider_label_text} failed ({exc.__class__.__name__})"]

    alts_by_token = parse_placeholder_reply(reply, placeholders)
    if not alts_by_token:
        return [], [f"{rel_path}: unparseable {provider_label_text} reply"]

    mutants: list[dict[str, str]] = []
    for i, expr in enumerate(expressions, 1):
        token = f"{_PLACEHOLDER_PREFIX}{i}"
        for alt in alts_by_token.get(token, []):
            candidate = {"file": rel_path, "old": expr, "new": alt}
            try:
                ast.parse(src.replace(expr, alt, 1))
            except SyntaxError:
                notes.append(f"{rel_path}: candidate rejected (does not parse)")
                continue
            mutants.append(candidate)
            if len(mutants) >= max_mutants_per_file:
                return mutants, notes
    return mutants, notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--artifact-dir", type=Path, default=None)
    parser.add_argument("--diff", type=Path, default=None, help="review.diff path")
    parser.add_argument("--out", type=Path, default=None, help="llm_mutants.json path")
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    artifact_dir = (args.artifact_dir or repo_root / "fuzz-artifacts").resolve()
    diff_path = args.diff or (artifact_dir / "review.diff")
    out_path = args.out or (artifact_dir / "llm_mutants.json")

    result: dict[str, Any] = {"mutants": [], "notes": [], "enabled": True}

    if env("LLM_MUTANT_GEN_ENABLED", "1") not in ("1", "true", "TRUE", "yes"):
        result["enabled"] = False
        result["notes"].append("generation disabled")
        _write(out_path, result)
        return 0

    max_mutants = int(env("LLM_MUTANT_GEN_MAX") or "10")
    max_files = int(env("LLM_MUTANT_GEN_MAX_FILES") or "3")
    max_expr = int(env("LLM_MUTANT_GEN_MAX_EXPR") or "3")

    diff_text = diff_path.read_text(encoding="utf-8", errors="replace") if diff_path.is_file() else ""
    changed = changed_python_from_diff(diff_text)
    if not changed:
        result["notes"].append("no changed python files in diff")
        _write(out_path, result)
        return 0

    try:
        cfg = resolve_config()
        label = provider_label(cfg)
        log(f"provider={cfg.provider} model={cfg.model}")
    except ValueError as exc:
        result["notes"].append(f"provider unavailable: {exc}")
        _write(out_path, result)
        return 0

    mutants: list[dict[str, str]] = []
    for rel_path, changed_lines in changed[:max_files]:
        if len(mutants) >= max_mutants:
            break
        file_mutants, notes = generate_for_file(
            repo_root,
            rel_path,
            changed_lines,
            provider_label_text=label,
            max_expr=max_expr,
            max_mutants_per_file=max_mutants - len(mutants),
        )
        mutants.extend(file_mutants)
        result["notes"].extend(notes)

    result["mutants"] = mutants[:max_mutants]
    log(f"generated {len(result['mutants'])} validated mutants")
    _write(out_path, result)
    return 0


def _write(out_path: Path, result: dict[str, Any]) -> None:
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        log(f"could not write {out_path}: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
