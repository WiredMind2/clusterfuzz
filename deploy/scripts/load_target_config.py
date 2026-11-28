#!/usr/bin/env python3
"""Load deploy/targets/<id>.yaml for App / Actions PR fuzz jobs.

Minimal YAML subset (no PyYAML required): key: value and simple lists.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any


def _deploy_dir() -> Path:
    env = os.environ.get("DEPLOY_DIR")
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parent.parent


def targets_dir() -> Path:
    override = os.environ.get("CLUSTERFUZZ_TARGETS_DIR")
    if override:
        return Path(override).resolve()
    return _deploy_dir() / "targets"


def slug_from_repo(repo: str) -> str:
    name = repo.split("/")[-1].lower()
    return re.sub(r"[^a-z0-9-]", "-", name)


def _parse_scalar(rest: str) -> Any:
    if rest.lower() in ("true", "yes"):
        return True
    if rest.lower() in ("false", "no"):
        return False
    if re.fullmatch(r"-?\d+", rest):
        return int(rest)
    return rest.strip("'\"")


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse targets/*.yaml subset: scalars, maps, lists, list-of-maps with nested lists.

    Supports::

        harnesses:
          - path: fuzz/a_fuzzer.py
            covers:
              - shared/security.py
          - fuzz/b_fuzzer.py
    """
    root: dict[str, Any] = {}

    # Active dict-key that is a list (e.g. harnesses), and its indent.
    list_key: str | None = None
    list_key_indent = -1
    list_parent: dict[str, Any] | None = None

    # Current mapping element inside that list (from "- path: ...").
    item: dict[str, Any] | None = None
    item_indent = -1

    # Nested list key inside the current item (e.g. covers).
    nested_list_key: str | None = None
    nested_list_indent = -1

    # Stack of (indent, dict) for nested maps like llm:
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]

    def ensure_list(parent: dict[str, Any], key: str) -> list[Any]:
        cur = parent.get(key)
        if not isinstance(cur, list):
            parent[key] = []
        return parent[key]  # type: ignore[return-value]

    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()

        if line.startswith("- "):
            body = line[2:].strip()

            # Nested scalar list under item key (covers:)
            if (
                item is not None
                and nested_list_key is not None
                and indent > item_indent
            ):
                ensure_list(item, nested_list_key).append(body.strip("'\""))
                continue

            # New element of the active top-level list
            if list_key is None or list_parent is None or indent <= list_key_indent:
                continue

            nested_list_key = None
            if ":" in body:
                k, _, rest = body.partition(":")
                k = k.strip()
                rest = rest.strip()
                new_item: dict[str, Any] = {}
                if rest == "":
                    new_item[k] = []
                    nested_list_key = k
                    nested_list_indent = indent
                else:
                    new_item[k] = _parse_scalar(rest)
                ensure_list(list_parent, list_key).append(new_item)
                item = new_item
                item_indent = indent
            else:
                ensure_list(list_parent, list_key).append(body.strip("'\""))
                item = None
                item_indent = -1
            continue

        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        key = key.strip()
        rest = rest.strip()

        # Field on current list-item mapping
        if item is not None and indent > item_indent:
            if rest == "":
                item[key] = []
                nested_list_key = key
                nested_list_indent = indent
            else:
                item[key] = _parse_scalar(rest)
                if nested_list_key and indent <= nested_list_indent:
                    nested_list_key = None
            continue

        # Pop nested maps when indent goes back
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]

        # Leaving the list context
        if list_key is not None and indent <= list_key_indent:
            list_key = None
            list_parent = None
            item = None

        if rest == "":
            # Could be nested map (llm:) or a list key (harnesses:)
            # Peek: we don't know yet; start as empty dict, convert on first "- ".
            parent[key] = {}
            stack.append((indent, parent[key]))
            list_key = key
            list_key_indent = indent
            list_parent = parent
            item = None
            nested_list_key = None
            continue

        list_key = None
        list_parent = None
        item = None
        nested_list_key = None
        parent[key] = _parse_scalar(rest)

    return root


def load_target_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8", errors="replace")
    return _parse_simple_yaml(text)


def find_target(
    *,
    target_id: str | None = None,
    github_repo: str | None = None,
) -> dict[str, Any] | None:
    """Return the first matching target config, or None."""
    tdir = targets_dir()
    if not tdir.is_dir():
        return None

    paths = sorted(p for p in tdir.glob("*.yaml") if not p.name.startswith("_"))

    # Prefer exact filename match first
    if target_id:
        slug = target_id.lower()
        exact = tdir / f"{slug}.yaml"
        if exact.is_file():
            paths = [exact] + [p for p in paths if p != exact]

    for path in paths:
        cfg = load_target_file(path)
        if not cfg:
            continue
        cfg_id = str(cfg.get("id", "")).lower()
        if target_id and (cfg_id == target_id.lower() or path.stem.lower() == target_id.lower()):
            cfg["_path"] = str(path)
            return cfg
        if github_repo and str(cfg.get("github", "")).lower() == github_repo.lower():
            cfg["_path"] = str(path)
            return cfg
    return None


def apply_target_to_environ(cfg: dict[str, Any], environ: dict[str, str] | None = None) -> dict[str, str]:
    """Merge target YAML into env dict (does not overwrite existing non-empty env)."""
    env = environ if environ is not None else os.environ.copy()

    def set_if_empty(key: str, value: Any) -> None:
        if value is None or value == "":
            return
        cur = env.get(key)
        if cur not in (None, ""):
            return
        env[key] = str(value)

    engine = cfg.get("engine")
    if engine:
        set_if_empty("FUZZ_ENGINE", engine)
    set_if_empty("FUZZ_SECONDS", cfg.get("fuzz_seconds"))
    set_if_empty("CLUSTERFUZZ_UI_URL", cfg.get("ui_url"))
    set_if_empty("TARGET_ID", cfg.get("id"))

    llm = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
    if llm.get("enabled") is True:
        set_if_empty("LLM_FUZZ_ENABLED", "1")
    elif llm.get("enabled") is False:
        set_if_empty("LLM_FUZZ_ENABLED", "0")
    set_if_empty("LLM_FUZZ_MODEL", llm.get("model"))
    set_if_empty("LLM_FUZZ_BASE_URL", llm.get("base_url"))
    set_if_empty("LLM_FUZZ_PROVIDER", llm.get("provider"))
    if llm.get("background") is True:
        set_if_empty("LLM_FUZZ_BG_ENABLED", "1")
    set_if_empty("LLM_FUZZ_BG_SECONDS", llm.get("bg_seconds"))

    # Opt-in mutation testing (PR-time diff-scoped runs; nightly is read
    # directly from the YAML by mutation_worker).
    mutation = cfg.get("mutation") if isinstance(cfg.get("mutation"), dict) else {}
    if mutation.get("enabled") is True:
        set_if_empty("MUTATION_PR_ENABLED", "1")
    elif mutation.get("enabled") is False:
        set_if_empty("MUTATION_PR_ENABLED", "0")
    set_if_empty("MUTATION_PR_SECONDS", mutation.get("seconds"))
    if mutation.get("llm_mutants") is True:
        set_if_empty("MUTATION_LLM_MUTANTS", "1")
    if mutation.get("gate") is True:
        set_if_empty("MUTATION_HARNESS_EVIDENCE", "1")

    harnesses = cfg.get("harnesses")
    if isinstance(harnesses, list) and harnesses:
        # Import locally to avoid circular imports at module load for tests.
        from harness_coverage import parse_harness_entries

        entries = parse_harness_entries(harnesses)
        paths = [e["path"] for e in entries if e.get("path")]
        if paths:
            set_if_empty("FUZZ_HARNESSES", ",".join(paths))
        # Full structured entries for coverage map (YAML covers).
        import json

        set_if_empty("FUZZ_HARNESS_ENTRIES_JSON", json.dumps(entries))

    return env


def main() -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-id", default=os.environ.get("TARGET_ID") or "")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY") or "")
    parser.add_argument("--export-env", action="store_true", help="Print KEY=value lines")
    parser.add_argument("--json", action="store_true", help="Print JSON config")
    args = parser.parse_args()

    cfg = find_target(target_id=args.target_id or None, github_repo=args.repo or None)
    if not cfg:
        # targets/*.yaml is optional: never pollute --export-env stdout (bash KEY=value).
        tid = args.target_id or "(none)"
        repo = args.repo or "(none)"
        print(
            f"no target config for TARGET_ID={tid} repo={repo} — using defaults",
            file=sys.stderr,
            flush=True,
        )
        return 0
    if args.json:
        print(json.dumps(cfg, indent=2))
        return 0
    env = apply_target_to_environ(cfg, {})
    if args.export_env:
        for k, v in sorted(env.items()):
            # shell-safe single-line values
            print(f"{k}={v}")
    else:
        print(f"loaded {cfg.get('_path')} id={cfg.get('id')} engine={cfg.get('engine')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
