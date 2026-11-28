#!/usr/bin/env python3
"""Build harness → product-path coverage maps for PR delta gating.

Sources (merged, YAML wins on conflict for the same harness):
  1. Optional target YAML harness entries with covers: globs
  2. AST import analysis of fuzz/*_fuzzer.py under the repo

Fail-open: parse errors yield an empty map for that harness.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

# Stdlib / tooling modules we never treat as product coverage.
_SKIP_MODULES = frozenset(
    {
        "atheris",
        "sys",
        "os",
        "re",
        "json",
        "typing",
        "pathlib",
        "collections",
        "functools",
        "itertools",
        "unittest",
        "pytest",
        "setuptools",
        "pip",
        "builtins",
        "__future__",
    }
)

_PRODUCT_RE = re.compile(
    r"(^|/)"
    r"("
    r".+\.py$"
    r"|.+\.(c|cc|cpp|cxx|h|hpp)$"
    r")",
    re.IGNORECASE,
)

_NOISE_RE = re.compile(
    r"(^|/)"
    r"("
    r"tests?/"
    r"|docs?/"
    r"|fuzz/"
    r"|demo/"
    r"|deploy/"
    r"|notebooks?/"
    r"|datasets/"
    r"|livrables/"
    r"|migrations/"
    r"|alembic/"
    r"|\.github/"
    r"|node_modules/"
    r"|__pycache__/"
    r"|venv/"
    r"|\.venv"
    r"|README"
    r"|CHANGELOG"
    r"|LICENSE"
    r"|.*\.(md|rst|txt|yml|yaml|toml|json|lock)$"
    r")",
    re.IGNORECASE,
)


def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    return val if val not in (None, "") else default


def normalize_path(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def is_likely_product_path(path: str) -> bool:
    """True for source files that might deserve a harness when uncovered."""
    p = normalize_path(path)
    if _NOISE_RE.search(p):
        return False
    # Package inits are not useful fuzz seeds (and produced init_fuzzer.py).
    if p.endswith("/__init__.py") or p == "__init__.py":
        return False
    return bool(_PRODUCT_RE.search(p))


def path_matches_glob(path: str, pattern: str) -> bool:
    """Minimal glob: ** and * segments (no brace expansion)."""
    import fnmatch

    p = normalize_path(path)
    pat = normalize_path(pattern)
    if fnmatch.fnmatch(p, pat):
        return True
    # Also allow prefix/** style against directories
    if pat.endswith("/**"):
        prefix = pat[:-3].rstrip("/")
        if p == prefix or p.startswith(prefix + "/"):
            return True
    return False


def parse_harness_entries(raw: Any) -> list[dict[str, Any]]:
    """Normalize target YAML harnesses to [{path, covers}]."""
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if isinstance(item, str):
            # Plain string, or "path: foo" leftover from naive parsers
            s = item.strip()
            if s.startswith("path:"):
                s = s[5:].strip().strip("'\"")
            if s:
                out.append({"path": normalize_path(s), "covers": []})
            continue
        if isinstance(item, dict):
            path = item.get("path") or item.get("harness")
            if not path:
                continue
            covers = item.get("covers") or []
            if isinstance(covers, str):
                covers = [c.strip() for c in covers.split(",") if c.strip()]
            elif not isinstance(covers, list):
                covers = []
            out.append(
                {
                    "path": normalize_path(str(path)),
                    "covers": [normalize_path(str(c)) for c in covers if str(c).strip()],
                }
            )
    return out


def _module_to_paths(repo: Path, module: str) -> list[str]:
    """Map import module name to existing repo-relative file paths.

    Nested packages (e.g. apps/inventory/backend/app/services/geometry.py
    imported as app.services.geometry) are found by suffix, not only at
    the repo root.
    """
    if not module or module.split(".")[0] in _SKIP_MODULES:
        return []
    parts = module.split(".")
    rel_py = Path(*parts).with_suffix(".py").as_posix()
    rel_init = (Path(*parts) / "__init__.py").as_posix()
    found: list[str] = []
    seen: set[str] = set()

    def _add(rel: str) -> None:
        rel = normalize_path(rel)
        if rel not in seen:
            seen.add(rel)
            found.append(rel)

    # Exact root-relative hits
    for cand in (
        repo.joinpath(*parts).with_suffix(".py"),
        repo.joinpath(*parts) / "__init__.py",
    ):
        try:
            if cand.is_file():
                _add(str(cand.relative_to(repo)))
        except ValueError:
            continue

    # Nested: any path ending with app/services/geometry.py
    try:
        for match in repo.rglob(Path(*parts).with_suffix(".py").name):
            if not match.is_file():
                continue
            try:
                rel = normalize_path(str(match.relative_to(repo)))
            except ValueError:
                continue
            if rel == rel_py or rel.endswith("/" + rel_py):
                _add(rel)
            if len(found) >= 8:
                break
    except OSError:
        pass

    if not found:
        _add(rel_py)
        if len(parts) > 1:
            _add(rel_init)
    return found


_STUB_IMPORT_RE = re.compile(
    r"^(from|import)\s+(?!atheris|sys|os|re|typing|pathlib\b)",
    re.M,
)


def harness_file_is_stub(path: Path) -> bool:
    """True when an Atheris harness does not import project code."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    if "atheris" not in text or "TestOneInput" not in text:
        return True
    return not bool(_STUB_IMPORT_RE.search(text))


def imports_from_harness(harness_path: Path) -> list[str]:
    """Return imported module names from an Atheris harness (top-level)."""
    try:
        src = harness_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=str(harness_path))
    except (OSError, SyntaxError):
        return []

    mods: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                mods.append(node.module)
        # atheris.instrument_imports() context managers may wrap imports;
        # walk one level into With bodies.
        elif isinstance(node, ast.With):
            for child in node.body:
                if isinstance(child, ast.Import):
                    for alias in child.names:
                        mods.append(alias.name)
                elif isinstance(child, ast.ImportFrom) and child.module:
                    mods.append(child.module)
    return mods


def analyze_repo_harnesses(repo: Path) -> dict[str, list[str]]:
    """AST-based coverage: harness path → product path list."""
    fuzz = repo / "fuzz"
    mapping: dict[str, list[str]] = {}
    if not fuzz.is_dir():
        return mapping
    for harness in sorted(fuzz.rglob("*_fuzzer.py")):
        try:
            rel = normalize_path(str(harness.relative_to(repo)))
        except ValueError:
            continue
        if harness_file_is_stub(harness):
            continue
        covers: list[str] = []
        for mod in imports_from_harness(harness):
            covers.extend(_module_to_paths(repo, mod))
        # de-dupe preserving order
        seen: set[str] = set()
        uniq: list[str] = []
        for c in covers:
            if c not in seen:
                seen.add(c)
                uniq.append(c)
        mapping[rel] = uniq
    return mapping


def merge_maps(
    yaml_entries: list[dict[str, Any]],
    ast_map: dict[str, list[str]],
) -> dict[str, list[str]]:
    """YAML covers override/extend AST for the same harness path."""
    out: dict[str, list[str]] = {k: list(v) for k, v in ast_map.items()}
    for entry in yaml_entries:
        path = entry["path"]
        covers = list(entry.get("covers") or [])
        if path not in out:
            out[path] = covers
        elif covers:
            # YAML covers take precedence (replace), still keep AST if YAML empty
            out[path] = covers
        # else keep AST
    return out


def build_coverage_map(
    repo: Path,
    *,
    yaml_harnesses: Any = None,
) -> dict[str, list[str]]:
    entries = parse_harness_entries(yaml_harnesses)
    ast_map = analyze_repo_harnesses(repo)
    return merge_maps(entries, ast_map)


def select_harnesses_for_files(
    changed: list[str],
    coverage: dict[str, list[str]],
) -> list[str]:
    """Return harness paths whose covers (or the harness file itself) match the diff."""
    selected: list[str] = []
    for harness, covers in sorted(coverage.items()):
        hit = False
        for f in changed:
            nf = normalize_path(f)
            if nf == harness or nf.startswith("fuzz/"):
                # Changing any fuzz/ file selects that harness if it's the file,
                # or all harnesses if build.sh / shared fuzz assets — handled by caller RE.
                if nf == harness or path_matches_glob(nf, harness):
                    hit = True
                    break
            for pat in covers:
                if path_matches_glob(nf, pat):
                    hit = True
                    break
            if hit:
                break
        if hit:
            selected.append(harness)
    return selected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument(
        "--covers-json",
        type=Path,
        default=None,
        help="Optional JSON file with {harness: [covers...]} to merge/override",
    )
    parser.add_argument(
        "--yaml-harnesses-json",
        default=env("FUZZ_HARNESS_ENTRIES_JSON") or "",
        help="JSON list of {path, covers} from target YAML",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Write coverage map JSON here (also printed)",
    )
    args = parser.parse_args(argv)

    repo = args.repo_root.resolve()
    yaml_harnesses: Any = None
    if args.yaml_harnesses_json:
        try:
            yaml_harnesses = json.loads(args.yaml_harnesses_json)
        except json.JSONDecodeError as exc:
            print(f"error: bad --yaml-harnesses-json: {exc}", file=sys.stderr)
            return 1

    mapping = build_coverage_map(repo, yaml_harnesses=yaml_harnesses)

    if args.covers_json and args.covers_json.is_file():
        try:
            extra = json.loads(args.covers_json.read_text(encoding="utf-8"))
            if isinstance(extra, dict):
                for k, v in extra.items():
                    if isinstance(v, list):
                        mapping[normalize_path(str(k))] = [
                            normalize_path(str(x)) for x in v
                        ]
        except (OSError, json.JSONDecodeError) as exc:
            print(f"warning: covers-json ignored: {exc}", file=sys.stderr)

    text = json.dumps(mapping, indent=2, sort_keys=True)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
