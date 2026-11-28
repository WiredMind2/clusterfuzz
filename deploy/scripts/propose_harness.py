#!/usr/bin/env python3
"""Propose a durable harness: scaffold → smoke → open_harness_pr.

Exit 0 on success (harness PR opened or reused). Exit 1 on failure.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))


def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    return val if val not in (None, "") else default


def log(msg: str) -> None:
    print(f"==> propose_harness: {msg}", flush=True)


def slug_from_repo(repo: str) -> str:
    name = repo.split("/")[-1].lower()
    return re.sub(r"[^a-z0-9-]", "-", name)


def pick_name(repo_root: Path, base: str, head: str) -> str:
    """Derive a harness stem from the best changed product module (not __init__)."""
    try:
        from llm_scaffold_harness import pick_harness_stem
    except ImportError:
        return "scaffold"
    return pick_harness_stem(repo_root, base, head)


def build_mutation_evidence(repo_root: Path, out_dir: Path, base: str, head: str) -> str:
    """Diff-scoped mutation evidence line for the harness PR body.

    Opt-in via MUTATION_HARNESS_EVIDENCE=1 (target YAML mutation.gate). Fail-
    open: any problem yields an honest one-line note instead of a score.
    """
    budget_s = env("MUTATION_EVIDENCE_BUDGET_S") or "240"
    evidence_path = out_dir / "mutation_harness_evidence.json"
    try:
        changed = subprocess.run(
            ["git", "-C", str(repo_root), "diff", "--name-only", f"{base}...{head}" if base else head, "--", "*.py"],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        ).stdout
        files = [line.strip() for line in changed.splitlines() if line.strip()]
        if not files:
            return "Mutation evidence: no changed Python modules in this PR."
        from mutation_score import module_wildcards_from_files

        wildcards = module_wildcards_from_files(files)
        if not wildcards:
            return "Mutation evidence: changed files contain no mutable Python modules."
        changed_json = out_dir / "changed_py_evidence.json"
        changed_json.write_text(json.dumps(files), encoding="utf-8")
        subprocess.run(
            [
                sys.executable,
                str(_SCRIPTS / "mutation_score.py"),
                "--repo-root",
                str(repo_root),
                "--changed-json",
                str(changed_json),
                "--budget-s",
                budget_s,
                "--out",
                str(evidence_path),
            ],
            capture_output=True,
            text=True,
            timeout=float(budget_s) + 420,
            check=False,
        )
        if not evidence_path.is_file():
            return "Mutation evidence unavailable (mutation run produced no report)."
        report = json.loads(evidence_path.read_text(encoding="utf-8"))
        status = report.get("status")
        if status == "no_tests":
            return "Mutation evidence: repo has no pytest `tests/` directory — nothing to score."
        if status != "ok":
            return f"Mutation evidence unavailable (status: {status})."
        counters = report.get("counters") or {}
        partial = ""
        if report.get("interrupted_by_budget"):
            partial = f", partial {report.get('partial_score')}%"
        return (
            f"Mutation evidence for {', '.join(f'`{w}`' for w in wildcards)}: "
            f"score {report.get('score')}%{partial} "
            f"({counters.get('killed', 0)} killed / {counters.get('survived', 0)} survived / "
            f"{counters.get('timeout', 0)} timeout, mutmut {report.get('engine_version')})"
        )
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError) as exc:
        return f"Mutation evidence unavailable ({exc.__class__.__name__})."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("atheris", "libfuzzer"), required=True)
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--open-pr", action="store_true")
    parser.add_argument("--repo", default=env("GITHUB_REPOSITORY") or "")
    parser.add_argument("--token-env", default="GITHUB_TOKEN")
    parser.add_argument("--trigger-pr", default=env("PR_NUMBER") or "")
    parser.add_argument("--base", default=env("BASE_SHA") or "")
    parser.add_argument("--head", default=env("GITHUB_SHA") or "HEAD")
    parser.add_argument("--name", default="")
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    name = args.name or pick_name(repo_root, args.base, args.head)
    log(f"scaffolding engine={args.engine} name={name}")

    from llm_scaffold_harness import looks_like_stub, stub_harness_rels

    stub_deletes = stub_harness_rels(repo_root) if args.engine == "atheris" else []

    cmd = [
        sys.executable,
        str(_SCRIPTS / "llm_scaffold_harness.py"),
        "--engine",
        args.engine,
        "--out-dir",
        str(out_dir),
        "--repo-root",
        str(repo_root),
        "--name",
        name,
        "--base",
        args.base,
        "--head",
        args.head,
        "--smoke",
    ]
    # Templates are stubs — --open-pr requires a non-stub (LLM or AST) harness.
    proc = subprocess.run(cmd, capture_output=True, text=True)
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    scaffold_ok = proc.returncode == 0
    if not scaffold_ok:
        if not args.open_pr:
            log("strict scaffold failed — retry with --allow-stub (local only)")
            proc2 = subprocess.run(cmd + ["--allow-stub"], capture_output=True, text=True)
            sys.stdout.write(proc2.stdout)
            sys.stderr.write(proc2.stderr)
            if proc2.returncode != 0:
                log("smoke failed")
                return 1
            scaffold_ok = True
        elif stub_deletes:
            log("no new non-stub harness; still dropping leftover stubs")
        else:
            log("smoke/quality failed; not opening stub PR")
            return 1

    if args.engine == "atheris" and args.open_pr:
        harnesses = list((out_dir / "fuzz").glob("*_fuzzer.py"))
        real = [
            p
            for p in harnesses
            if not looks_like_stub(
                p.read_text(encoding="utf-8", errors="replace"), "atheris"
            )
        ]
        if not real and not stub_deletes:
            log("refusing stub harness PR")
            return 1
    if not args.open_pr:
        log("wrote harness under out-dir (no --open-pr)")
        return 0

    if not args.repo:
        log("missing --repo")
        return 1

    open_cmd = [
        sys.executable,
        str(_SCRIPTS / "open_harness_pr.py"),
        "--repo",
        args.repo,
        "--token-env",
        args.token_env,
        "--from-dir",
        str(out_dir),
        "--trigger-pr",
        str(args.trigger_pr or ""),
        "--short-sha",
        (args.head or "head")[:7],
        "--title",
        f"chore: add ClusterFuzz harness ({slug_from_repo(args.repo)})",
    ]
    if env("MUTATION_HARNESS_EVIDENCE") == "1" and args.engine == "atheris":
        log("collecting mutation evidence (MUTATION_HARNESS_EVIDENCE=1)")
        evidence = build_mutation_evidence(repo_root, out_dir, args.base, args.head)
        log(f"evidence: {evidence}")
        open_cmd.extend(["--body-extra", "## Mutation evidence\n\n" + evidence])
    if args.open_pr and args.engine == "atheris":
        new_names = {p.name for p in (out_dir / "fuzz").glob("*_fuzzer.py")}
        deletes = [
            rel
            for rel in stub_harness_rels(repo_root)
            if Path(rel).name not in new_names
        ]
        if deletes:
            log(f"dropping stub harnesses: {deletes}")
            open_cmd.extend(["--delete-json", json.dumps(deletes)])
    proc3 = subprocess.run(open_cmd, capture_output=True, text=True)
    sys.stdout.write(proc3.stdout)
    sys.stderr.write(proc3.stderr)
    if proc3.returncode != 0:
        log("open_harness_pr failed")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
