#!/usr/bin/env python3
"""Decide whether a PR diff touches fuzzable sources.

Exit codes:
  0 — fuzzable delta (or FORCE / no base → fuzz); prints selected: harnesses
  2 — no fuzzable delta (caller should skip timed fuzz)
  3 — uncovered product delta (caller should propose a harness PR)
  1 — usage / error

Env / args:
  --repo-root DIR (default .)
  --base SHA
  --head SHA (default HEAD)
  --covers-json PATH — harness→covers map from harness_coverage.py
  --selected-out PATH — write selected harness paths (one per line)
  FUZZ_DELTA_FORCE=1 — always fuzzable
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

from harness_coverage import (  # noqa: E402
    is_likely_product_path,
    normalize_path,
    path_matches_glob,
    select_harnesses_for_files,
)

FUZZABLE_RE = re.compile(
    r"(^|/)"
    r"("
    r"fuzz/"
    r"|deploy/demo/"
    r"|demo/"
    r"|.*_fuzzer\.py$"
    r"|.*_fuzzer\.(c|cc|cpp)$"
    r"|fuzz/build\.sh$"
    r")",
    re.IGNORECASE,
)


def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    return val if val not in (None, "") else default


def changed_files(repo: Path, base: str, head: str) -> list[str]:
    # Merge-base aware when possible
    try:
        mb = subprocess.check_output(
            ["git", "-C", str(repo), "merge-base", base, head],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except subprocess.CalledProcessError:
        mb = base
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo), "diff", "--name-only", f"{mb}...{head}"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        out = subprocess.check_output(
            ["git", "-C", str(repo), "diff", "--name-only", base, head],
            text=True,
        )
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def is_fuzzable(path: str) -> bool:
    p = normalize_path(path)
    return bool(FUZZABLE_RE.search(p))


def load_coverage(path: Path | None) -> dict[str, list[str]]:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, list[str]] = {}
    for k, v in data.items():
        if isinstance(v, list):
            out[normalize_path(str(k))] = [normalize_path(str(x)) for x in v]
    return out


def path_covered_by_map(path: str, coverage: dict[str, list[str]]) -> list[str]:
    """Harnesses whose covers match this product path."""
    nf = normalize_path(path)
    hits: list[str] = []
    for harness, covers in coverage.items():
        for pat in covers:
            if path_matches_glob(nf, pat):
                hits.append(harness)
                break
    return hits


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--base", default=env("BASE_SHA") or "")
    parser.add_argument("--head", default=env("GITHUB_SHA") or "HEAD")
    parser.add_argument(
        "--covers-json",
        type=Path,
        default=Path(env("FUZZ_COVERS_JSON") or "") if env("FUZZ_COVERS_JSON") else None,
    )
    parser.add_argument(
        "--selected-out",
        type=Path,
        default=Path(env("FUZZ_SELECTED_OUT") or "") if env("FUZZ_SELECTED_OUT") else None,
    )
    args = parser.parse_args()

    if env("FUZZ_DELTA_FORCE") in ("1", "true", "TRUE", "yes"):
        print("fuzzable: force")
        return 0

    if not args.base:
        print("fuzzable: no-base (full run)")
        return 0

    repo = args.repo_root.resolve()
    try:
        files = changed_files(repo, args.base, args.head)
    except subprocess.CalledProcessError as exc:
        print(f"error: git diff failed: {exc}", file=sys.stderr)
        return 1

    coverage = load_coverage(args.covers_json)

    # Direct harness/demo path hits
    direct_hits = [f for f in files if is_fuzzable(f)]
    selected = select_harnesses_for_files(files, coverage) if coverage else []

    # If fuzz/ paths changed but selection empty, select all known harnesses
    # (or leave empty → job discovers all).
    if direct_hits and not selected and coverage:
        # Changing shared fuzz assets (requirements, build) → all harnesses
        if any(
            normalize_path(f) in ("fuzz/requirements.txt", "fuzz/build.sh")
            or normalize_path(f).endswith("/requirements.txt")
            for f in direct_hits
        ):
            selected = sorted(coverage.keys())
        else:
            selected = [
                normalize_path(f)
                for f in direct_hits
                if f.endswith("_fuzzer.py") or f.endswith(("_fuzzer.c", "_fuzzer.cc", "_fuzzer.cpp"))
            ]
            # Also include coverage keys that match
            for f in direct_hits:
                nf = normalize_path(f)
                if nf in coverage and nf not in selected:
                    selected.append(nf)

    def _write_selected() -> None:
        if not args.selected_out:
            return
        args.selected_out.parent.mkdir(parents=True, exist_ok=True)
        args.selected_out.write_text(
            "\n".join(selected) + ("\n" if selected else ""),
            encoding="utf-8",
        )

    product = [f for f in files if is_likely_product_path(f)]
    uncovered = [f for f in product if not path_covered_by_map(f, coverage)]

    # New useful modules: propose extra harnesses. Keep any already-selected
    # harnesses so the job can fuzz those even if proposal fails.
    if uncovered:
        print("propose: uncovered product delta")
        for f in uncovered[:40]:
            print(f"  {f}")
        if selected:
            print("selected:")
            for h in selected:
                print(f"  {h}")
        _write_selected()
        return 3

    if direct_hits or selected:
        print("fuzzable:")
        for f in (direct_hits or files)[:30]:
            if is_fuzzable(f) or path_covered_by_map(f, coverage):
                print(f"  {f}")
        if selected:
            print("selected:")
            for h in selected:
                print(f"  {h}")
        _write_selected()
        return 0

    print("skip: no fuzzable delta")
    for f in files[:40]:
        print(f"  {f}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
