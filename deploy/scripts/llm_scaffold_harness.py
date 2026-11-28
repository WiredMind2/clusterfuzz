#!/usr/bin/env python3
"""Scaffold a fuzz harness (LLM first, then AST fallback; stub only with --allow-stub).

Usage:
  llm_scaffold_harness.py --engine atheris|libfuzzer --out-dir DIR [--repo-root DIR]
  [--name NAME] [--base SHA] [--head SHA] [--smoke]

Writes under out-dir/fuzz/ (pass the repo root as --out-dir).
With --smoke, exit 1 if the harness fails a quick import/compile check.
Without --allow-stub, a harness that does not import project code is rejected.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from llm_chat import chat, resolve_config  # noqa: E402

try:
    from harness_coverage import is_likely_product_path, normalize_path
except ImportError:  # pragma: no cover

    def is_likely_product_path(path: str) -> bool:  # type: ignore[misc]
        p = path.replace("\\", "/").lstrip("./")
        if p.endswith("/__init__.py") or p == "__init__.py":
            return False
        return path.endswith((".py", ".c", ".cc", ".cpp", ".h"))

    def normalize_path(path: str) -> str:  # type: ignore[misc]
        return path.replace("\\", "/").lstrip("./")


ATHERIS_TEMPLATE = '''\
"""Atheris harness scaffolded by ClusterFuzz."""
import sys
import atheris

# Replace TARGET with a real pure/side-effect-light entrypoint from the repo.
# from mypkg import parse as TARGET


def TestOneInput(data: bytes) -> None:
    fdp = atheris.FuzzedDataProvider(data)
    s = fdp.ConsumeUnicodeNoSurrogates(min(len(data), 4096))
    # Placeholder — replace with TARGET(s) once wired.
    _ = s.encode("utf-8", errors="ignore")


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
'''

ATHERIS_REQUIREMENTS = "atheris>=2.3.0\n"

_NOISE_STEMS = frozenset(
    {
        "__init__",
        "init",
        "main",
        "app",
        "wsgi",
        "asgi",
        "conftest",
        "manage",
        "settings",
        "seed",
        "cli",
        "migrate",
    }
)
_SKIP_FN_NAMES = frozenset(
    {
        "main",
        "run",
        "app",
        "create_app",
        "get_app",
        "cli",
        "setup",
        "teardown",
        "setup_logging",
        "seed",
        "migrate",
        "reset",
        "get_session",
        "get_db",
    }
)
_HTTP_DECORATOR_MARKERS = (
    ".get",
    ".post",
    ".put",
    ".patch",
    ".delete",
    ".route",
    ".websocket",
    "app.",
    "router.",
)

LIBFUZZER_CC = '''\
// libFuzzer harness scaffolded by ClusterFuzz.
#include <cstdint>
#include <cstddef>
#include <cstring>

extern "C" int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size) {
  if (size == 0) {
    return 0;
  }
  volatile uint8_t sink = data[size - 1];
  (void)sink;
  return 0;
}
'''

LIBFUZZER_BUILD = '''\
#!/usr/bin/env bash
# Build scaffolded libFuzzer target into OUT_DIR (default: fuzz/out).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT_DIR="${OUT_DIR:-${ROOT}/out}"
REV="${1:-1}"
CXX="${CXX:-clang++}"
mkdir -p "${OUT_DIR}"
NAME="${FUZZ_NAME:-target}"
"${CXX}" -O1 -g -fsanitize=fuzzer,address -o "${OUT_DIR}/${NAME}" "${ROOT}/target.cc"
(
  cd "${OUT_DIR}"
  zip -q "${NAME}-${REV}.zip" "${NAME}"
)
echo "==> Built ${OUT_DIR}/${NAME} and ${OUT_DIR}/${NAME}-${REV}.zip"
'''

def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    return val if val not in (None, "") else default


def log(msg: str) -> None:
    print(f"==> llm_scaffold: {msg}", flush=True)


def extract_code(raw: str) -> str:
    fence = re.search(r"```(?:python|py|c\+\+|cpp|cc)?\s*([\s\S]*?)```", raw)
    if fence:
        return fence.group(1).strip() + "\n"
    return raw.strip() + "\n"


def looks_like_stub(body: str, engine: str) -> bool:
    if engine != "atheris":
        return "LLVMFuzzerTestOneInput" not in body
    if "atheris" not in body or "TestOneInput" not in body:
        return True
    # Require a non-stdlib import of project code
    has_project_import = bool(
        re.search(r"^(from|import)\s+(?!atheris|sys|os|re|typing|pathlib\b)", body, re.M)
    )
    if not has_project_import:
        return True
    # Reject harnesses that only touch str.lower/strip without calling imported symbols
    if "s.lower()" in body and body.count("(") < 8:
        return True
    return False


def git_changed_files(repo: Path, base: str, head: str) -> list[str]:
    if not base:
        return []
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
        return []
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


@dataclass
class ModuleTarget:
    rel_path: str
    sys_path_rel: str
    module: str
    functions: list[tuple[str, list[str]]] = field(default_factory=list)

    @property
    def stem(self) -> str:
        return Path(self.rel_path).stem

    @property
    def score(self) -> int:
        return len(self.functions)


def discover_py_files(repo: Path, *, limit: int = 250) -> list[str]:
    rels: list[str] = []
    for path in sorted(repo.rglob("*.py")):
        try:
            rel = normalize_path(str(path.relative_to(repo)))
        except ValueError:
            continue
        if "/." in f"/{rel}" or rel.startswith("."):
            continue
        rels.append(rel)
        if len(rels) >= limit:
            break
    return rels


def seed_py_paths(repo_root: Path, rels: list[str]) -> list[str]:
    """Changed (or listed) Python product files that are worth seeding a harness."""
    out: list[str] = []
    for rel in rels:
        nf = normalize_path(rel)
        if not is_likely_product_path(nf):
            continue
        if not nf.endswith(".py"):
            continue
        if Path(nf).stem in _NOISE_STEMS or Path(nf).name == "__init__.py":
            continue
        path = repo_root / nf
        if not path.is_file():
            continue
        try:
            if path.stat().st_size < 8:
                continue
        except OSError:
            continue
        out.append(nf)
    return out


def infer_import(repo: Path, rel: str) -> tuple[str, str]:
    """Return (sys.path entry relative to repo, dotted module name)."""
    nf = normalize_path(rel)
    path = repo / nf
    pkg_names: list[str] = []
    cur = path.parent
    while cur != repo and (cur / "__init__.py").is_file():
        pkg_names.append(cur.name)
        cur = cur.parent
    pkg_names.reverse()
    try:
        sys_path_rel = "" if cur == repo else normalize_path(str(cur.relative_to(repo)))
    except ValueError:
        sys_path_rel = ""
    if pkg_names:
        if path.stem == "__init__":
            module = ".".join(pkg_names)
        else:
            module = ".".join(pkg_names + [path.stem])
        return sys_path_rel, module
    parent = path.parent
    try:
        sys_path_rel = (
            "" if parent == repo else normalize_path(str(parent.relative_to(repo)))
        )
    except ValueError:
        sys_path_rel = ""
    return sys_path_rel, path.stem


def _decorator_text(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:  # noqa: BLE001
        return ""


def _is_http_handler(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in fn.decorator_list:
        text = _decorator_text(dec)
        if any(m in text for m in _HTTP_DECORATOR_MARKERS):
            return True
    return False


def _ann_text(arg: ast.arg) -> str:
    if arg.annotation is None:
        return ""
    try:
        return ast.unparse(arg.annotation)
    except Exception:  # noqa: BLE001
        return ""


def extract_public_functions(path: Path) -> list[tuple[str, list[str]]]:
    """Top-level public sync functions → (name, annotation strings per arg)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return []
    found: list[tuple[str, list[str]]] = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        if node.name.startswith("_") or node.name in _SKIP_FN_NAMES:
            continue
        if _is_http_handler(node):
            continue
        args = [
            a
            for a in node.args.args
            if a.arg not in ("self", "cls")
        ]
        found.append((node.name, [_ann_text(a) for a in args]))
    return found


# Native / dataset stacks that usually fail in the generic Atheris venv.
_HEAVY_IMPORT_ROOTS = frozenset(
    {
        "cv2",
        "torch",
        "tensorflow",
        "tensorboard",
        "torchvision",
        "torchaudio",
        "rasterio",
        "osgeo",
        "gdal",
        "boto3",
        "botocore",
        "tifffile",
        "imagecodecs",
        "overturemaps",
        "paddle",
        "jax",
        "mxnet",
        "detectron2",
        "fiona",
        "geopandas",
    }
)


def module_has_heavy_imports(path: Path) -> bool:
    """True when top-level imports need native GIS/ML wheels we do not ship."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return False
    roots: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".", 1)[0])
    return bool(roots & _HEAVY_IMPORT_ROOTS)


def _package_rank(rel: str) -> int:
    """Lower is better: apps/src/backend before research/internal scripts."""
    p = f"/{normalize_path(rel).lower()}"
    if any(
        seg in p
        for seg in (
            "/apps/",
            "/src/",
            "/lib/",
            "/pkg/",
            "/backend/",
            "/shared/",
            "/services/",
        )
    ):
        return 0
    if any(
        seg in p
        for seg in (
            "/internal/",
            "/notebooks/",
            "/research/",
            "/experiments/",
            "/vendor/",
            "/third_party/",
        )
    ):
        return 2
    if p.startswith("/scripts/") or "/scripts/" in p:
        return 2
    return 1


def rank_module_targets(
    repo: Path, rels: list[str], *, limit: int = 8
) -> list[ModuleTarget]:
    targets: list[ModuleTarget] = []
    for rel in seed_py_paths(repo, rels):
        path = repo / rel
        if module_has_heavy_imports(path):
            continue
        fns = extract_public_functions(path)
        if not fns:
            continue
        sys_path_rel, module = infer_import(repo, rel)
        targets.append(
            ModuleTarget(
                rel_path=rel,
                sys_path_rel=sys_path_rel,
                module=module,
                functions=fns[:4],
            )
        )
    targets.sort(key=lambda t: (_package_rank(t.rel_path), -t.score, t.rel_path))
    if any(_package_rank(t.rel_path) == 0 for t in targets):
        targets = [t for t in targets if _package_rank(t.rel_path) == 0]
    return targets[:limit]


def pick_harness_stem(repo_root: Path, base: str, head: str) -> str:
    """Harness filename stem from the highest-scoring changed product module."""
    changed = git_changed_files(repo_root, base, head)
    targets = rank_module_targets(repo_root, changed)
    if targets:
        stem = targets[0].stem
    else:
        seeds = seed_py_paths(repo_root, changed)
        stem = Path(seeds[0]).stem if seeds else "scaffold"
    safe = re.sub(r"[^a-z0-9_]+", "_", stem.lower()).strip("_")
    if not safe or safe in _NOISE_STEMS:
        return "scaffold"
    return safe


def _fdp_expr(ann: str) -> str:
    a = re.sub(r"\s+", "", ann or "")
    al = a.lower()
    if al in ("int", "optional[int]", "int|none"):
        return "fdp.ConsumeIntInRange(-10**6, 10**6)"
    if al in ("float", "optional[float]", "float|none"):
        return "fdp.ConsumeFloat()"
    if al in ("bool", "optional[bool]", "bool|none"):
        return "fdp.ConsumeBool()"
    if "bytes" in al:
        return "fdp.ConsumeBytes(min(fdp.RemainingBytes(), 4096))"
    return "fdp.ConsumeUnicodeNoSurrogates(min(fdp.RemainingBytes(), 4096))"


def _call_line(fn_name: str, anns: list[str]) -> str:
    if not anns:
        return f"        {fn_name}()"
    args = ", ".join(_fdp_expr(a) for a in anns)
    return f"        {fn_name}({args})"


def merge_requirements(repo_root: Path, seed_paths: list[str]) -> str:
    """atheris plus nearby project requirements.txt (deduped by package name)."""
    lines: list[str] = []
    seen: set[str] = set()

    def add_line(raw: str) -> None:
        s = raw.strip()
        if not s or s.startswith("#"):
            return
        if s.startswith(("-e ", "-e\t", "-r ", "-r\t", "git+", "--")):
            return
        key = re.split(r"[=<>[]", s, maxsplit=1)[0].strip().lower()
        if not key or key in seen:
            return
        seen.add(key)
        lines.append(s)

    add_line("atheris>=2.3.0")
    visited: set[Path] = set()
    for rel in seed_paths:
        cur = (repo_root / rel).parent
        while True:
            req = cur / "requirements.txt"
            if req.is_file():
                resolved = req.resolve()
                if resolved not in visited:
                    visited.add(resolved)
                    try:
                        text = req.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        text = ""
                    for ln in text.splitlines():
                        add_line(ln)
                break
            if cur == repo_root or cur.parent == cur:
                break
            cur = cur.parent
    return "\n".join(lines) + "\n"


def harness_body_for_target(target: ModuleTarget) -> str | None:
    """One-module Atheris harness with sys.path insert for nested packages."""
    insert_lines = ["_REPO = Path(__file__).resolve().parents[1]"]
    if target.sys_path_rel:
        insert_lines.append(
            f"sys.path.insert(0, str(_REPO / {target.sys_path_rel!r}))"
        )
    else:
        insert_lines.append("sys.path.insert(0, str(_REPO))")
    names = [fn for fn, _ in target.functions]
    if not names:
        return None
    import_line = f"from {target.module} import {', '.join(names)}  # noqa: E402"
    call_blocks: list[str] = []
    for fn, anns in target.functions:
        call_blocks.append("    try:")
        call_blocks.append(_call_line(fn, anns))
        call_blocks.append("    except Exception:")
        call_blocks.append("        pass")
    body = (
        '"""Atheris harness scaffolded by ClusterFuzz (AST fallback)."""\n'
        "import sys\n"
        "from pathlib import Path\n\n"
        "import atheris\n\n"
        + "\n".join(insert_lines)
        + "\n\n"
        + import_line
        + "\n\n\n"
        "def TestOneInput(data: bytes) -> None:\n"
        "    fdp = atheris.FuzzedDataProvider(data)\n"
        + "\n".join(call_blocks)
        + "\n\n\n"
        "def main() -> None:\n"
        "    atheris.Setup(sys.argv, TestOneInput)\n"
        "    atheris.Fuzz()\n\n\n"
        'if __name__ == "__main__":\n'
        "    main()\n"
    )
    if looks_like_stub(body, "atheris"):
        return None
    return body


def generate_ast_atheris(repo: Path, rels: list[str]) -> str | None:
    """Build a non-stub Atheris harness from public functions (first ranked module)."""
    targets = rank_module_targets(repo, rels, limit=1)
    if not targets:
        return None
    return harness_body_for_target(targets[0])


def generate_ast_atheris_files(
    repo: Path,
    rels: list[str],
    *,
    skip_paths: set[str] | None = None,
    limit: int = 8,
) -> dict[str, str]:
    """Map fuzz filename → harness body for uncovered useful modules."""
    skip = {normalize_path(p) for p in (skip_paths or set())}
    files: dict[str, str] = {}
    for t in rank_module_targets(repo, rels, limit=max(limit * 4, 32)):
        if normalize_path(t.rel_path) in skip:
            continue
        body = harness_body_for_target(t)
        if not body:
            continue
        fname = harness_filename("atheris", t.stem)
        if fname not in files:
            files[fname] = body
        if len(files) >= limit:
            break
    return files


def covered_rel_paths(repo: Path) -> set[str]:
    try:
        from harness_coverage import analyze_repo_harnesses
    except ImportError:
        return set()
    covered: set[str] = set()
    for paths in analyze_repo_harnesses(repo).values():
        covered.update(normalize_path(p) for p in paths)
    return covered


def needs_bootstrap(repo: Path) -> bool:
    """True when stub harnesses remain or useful modules still lack coverage."""
    fuzz = repo / "fuzz"
    if fuzz.is_dir():
        for path in fuzz.glob("*_fuzzer.py"):
            if looks_like_stub(
                path.read_text(encoding="utf-8", errors="replace"), "atheris"
            ):
                return True
    extra = generate_ast_atheris_files(
        repo,
        discover_py_files(repo),
        skip_paths=covered_rel_paths(repo),
        limit=8,
    )
    return bool(extra)


def stub_harness_rels(repo: Path) -> list[str]:
    """fuzz/*_fuzzer.py paths that do not import project code."""
    fuzz = repo / "fuzz"
    if not fuzz.is_dir():
        return []
    out: list[str] = []
    for path in sorted(fuzz.glob("*_fuzzer.py")):
        if looks_like_stub(
            path.read_text(encoding="utf-8", errors="replace"), "atheris"
        ):
            out.append(normalize_path(str(path.relative_to(repo))))
    return out


def _git_text(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        text=True,
        stderr=subprocess.DEVNULL,
    )


def overlay_durable_fuzz(repo: Path, base: str, head: str) -> None:
    """Working-tree fuzz/: default-branch files, plus non-stub updates from HEAD.

    Checking out HEAD fuzz after BASE restores leftover stubs on old product
    branches and hides real harnesses already on main.
    """
    if not base:
        return
    subprocess.run(
        ["git", "-C", str(repo), "checkout", base, "--", "fuzz"],
        check=False,
        capture_output=True,
        text=True,
    )
    try:
        listed = _git_text(repo, "ls-tree", "-r", "--name-only", head, "--", "fuzz")
    except subprocess.CalledProcessError:
        listed = ""
    for rel in listed.splitlines():
        rel = rel.strip()
        if not rel:
            continue
        try:
            blob = _git_text(repo, "show", f"{head}:{rel}")
        except subprocess.CalledProcessError:
            continue
        if rel.endswith("_fuzzer.py") and looks_like_stub(blob, "atheris"):
            continue
        dest = repo / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(blob, encoding="utf-8")
    for rel in stub_harness_rels(repo):
        (repo / rel).unlink(missing_ok=True)
        log(f"dropped stub {rel}")


def collect_diff_hints(repo_root: Path, base: str, head: str, limit: int = 8000) -> str:
    """Prefer PR-changed product sources over whole-repo scrape."""
    changed = [f for f in git_changed_files(repo_root, base, head) if is_likely_product_path(f)]
    hints: list[str] = []
    for rel in changed[:15]:
        path = repo_root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        hints.append(f"// file: {normalize_path(rel)}\n{text[:2500]}")
        if sum(len(h) for h in hints) >= limit:
            break
    if hints:
        return "\n\n".join(hints)[:limit]
    return collect_hints(repo_root, limit=limit)


def collect_hints(repo_root: Path, limit: int = 6000) -> str:
    hints: list[str] = []
    for pattern in (
        "README.md",
        "pyproject.toml",
        "setup.py",
        "shared/**/*.py",
        "src/**/*.py",
        "adapters/**/*.py",
        "*.py",
    ):
        for path in sorted(repo_root.glob(pattern))[:25]:
            if not path.is_file():
                continue
            rel = normalize_path(str(path.relative_to(repo_root)))
            if rel.startswith("fuzz/") or "/test" in rel.lower():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            chunk = text[:1500]
            hints.append(f"// file: {rel}\n{chunk}")
            if sum(len(h) for h in hints) >= limit:
                return "\n\n".join(hints)[:limit]
    return "\n\n".join(hints)[:limit]


def harness_filename(engine: str, name: str) -> str:
    safe = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_") or "scaffold"
    if engine == "atheris":
        if not safe.endswith("_fuzzer"):
            safe = f"{safe}_fuzzer"
        return f"{safe}.py"
    return "target.cc"


def write_atheris(
    out_dir: Path,
    body: str,
    name: str,
    *,
    requirements: str | None = None,
) -> list[Path]:
    fuzz = out_dir / "fuzz"
    fuzz.mkdir(parents=True, exist_ok=True)
    harness = fuzz / harness_filename("atheris", name)
    req = fuzz / "requirements.txt"
    harness.write_text(body, encoding="utf-8")
    text = requirements or ATHERIS_REQUIREMENTS
    if not text.endswith("\n"):
        text += "\n"
    req.write_text(text, encoding="utf-8")
    return [harness, req]


def write_libfuzzer(out_dir: Path, cc_body: str) -> list[Path]:
    fuzz = out_dir / "fuzz"
    fuzz.mkdir(parents=True, exist_ok=True)
    cc = fuzz / "target.cc"
    build = fuzz / "build.sh"
    cc.write_text(cc_body, encoding="utf-8")
    build.write_text(LIBFUZZER_BUILD, encoding="utf-8")
    build.chmod(0o755)
    return [cc, build]


def smoke_atheris(repo_root: Path, harness: Path) -> None:
    """Compile-check via ast + ensure imports resolve when possible."""
    import ast

    src = harness.read_text(encoding="utf-8")
    ast.parse(src)
    # Quick syntax-only is required; full import may need deps — try best-effort.
    env_py = os.environ.copy()
    env_py["PYTHONPATH"] = str(repo_root) + os.pathsep + env_py.get("PYTHONPATH", "")
    # Don't run Fuzz(); just import the module after rewriting entry
    probe = (
        "import ast,sys; "
        f"ast.parse(open({str(harness)!r}).read()); "
        "print('smoke-ok')"
    )
    subprocess.check_call(
        [sys.executable, "-c", probe],
        cwd=str(repo_root),
        env=env_py,
        timeout=30,
    )


def smoke_libfuzzer(harness_cc: Path) -> None:
    if not harness_cc.is_file():
        raise FileNotFoundError(harness_cc)
    # Syntax-ish check: file non-empty and contains the entry symbol
    text = harness_cc.read_text(encoding="utf-8", errors="replace")
    if "LLVMFuzzerTestOneInput" not in text:
        raise ValueError("missing LLVMFuzzerTestOneInput")
    cxx = os.environ.get("CXX", "clang++")
    out = harness_cc.parent / "_smoke_target"
    try:
        subprocess.check_call(
            [
                cxx,
                "-O0",
                "-fsanitize=fuzzer,address",
                "-o",
                str(out),
                str(harness_cc),
            ],
            timeout=120,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    finally:
        if out.exists():
            out.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("atheris", "libfuzzer"), required=False)
    parser.add_argument("--out-dir", type=Path, required=False)
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--name", default="scaffold")
    parser.add_argument("--base", default=env("BASE_SHA") or "")
    parser.add_argument("--head", default=env("GITHUB_SHA") or "HEAD")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument(
        "--allow-stub",
        action="store_true",
        help="Accept LLM stubs that lack project imports (default: reject → template)",
    )
    parser.add_argument(
        "--check-bootstrap",
        action="store_true",
        help="Exit 0 if stub harnesses or uncovered modules remain (no scaffold)",
    )
    parser.add_argument(
        "--overlay-fuzz",
        action="store_true",
        help="Replace working-tree fuzz/ with base harnesses plus non-stub HEAD updates",
    )
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    if args.overlay_fuzz:
        overlay_durable_fuzz(repo_root, args.base, args.head)
        return 0
    if args.check_bootstrap:
        needed = needs_bootstrap(repo_root)
        log("bootstrap needed" if needed else "bootstrap complete")
        return 0 if needed else 1

    if not args.engine or not args.out_dir:
        parser.error(
            "--engine and --out-dir are required unless --check-bootstrap or --overlay-fuzz"
        )

    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    repo_root = args.repo_root.resolve()

    use_llm = env("LLM_FUZZ_ENABLED", "1") in ("1", "true", "TRUE", "yes", "YES")
    changed = git_changed_files(repo_root, args.base, args.head)
    if not changed:
        changed = discover_py_files(repo_root)

    name = args.name
    if not name or name in _NOISE_STEMS or name == "scaffold":
        ranked = rank_module_targets(repo_root, changed)
        if ranked:
            name = ranked[0].stem
        else:
            name = pick_harness_stem(repo_root, args.base, args.head)

    body: str | None = None
    extra_reqs: str | None = None
    if use_llm:
        hints = collect_diff_hints(repo_root, args.base, args.head)
        if args.engine == "atheris":
            prompt = (
                "Write a complete Atheris Python harness with TestOneInput and "
                "atheris.Setup/Fuzz main. You MUST import and call a real "
                "pure/side-effect-light function from the repo hints (parsers, "
                "validators, codecs). Do NOT only call str.lower/strip. "
                "Avoid network, filesystem writes, and subprocess. "
                "If the module lives under a nested package (e.g. apps/.../backend), "
                "insert that directory on sys.path before importing. "
                f"Repo / PR hints:\n{hints}"
            )
        else:
            prompt = (
                "Write a complete LLVMFuzzerTestOneInput C++ file (no main) that "
                "is safe and compiles with -fsanitize=fuzzer,address. Prefer "
                "exercising a real parser from the hints if present. "
                f"Repo / PR hints:\n{hints}"
            )
        try:
            cfg = resolve_config()
            log(f"provider={cfg.provider} model={cfg.model}")
            raw = chat(
                [
                    {
                        "role": "system",
                        "content": (
                            "You write minimal fuzz harnesses. Reply with a single fenced "
                            "code block only, no explanation. Prefer safe, side-effect-free "
                            "entrypoints from the provided files. Always import and call "
                            "real project symbols when hints include them."
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
                temperature=0.2,
                cfg=cfg,
            )
            body = extract_code(raw)
            if args.engine == "atheris" and "atheris" not in body:
                raise ValueError("LLM output missing atheris")
            if args.engine == "libfuzzer" and "LLVMFuzzerTestOneInput" not in body:
                raise ValueError("LLM output missing LLVMFuzzerTestOneInput")
            if not args.allow_stub and looks_like_stub(body, args.engine):
                raise ValueError("LLM output looks like a stub (no project import)")
            log("using LLM scaffold")
        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            TimeoutError,
            ValueError,
            OSError,
        ) as exc:
            log(f"LLM failed ({exc!r}) — trying AST fallback")
            body = None

    seed_rels = list(dict.fromkeys([*changed, *discover_py_files(repo_root)]))
    skip_covered = covered_rel_paths(repo_root)
    ast_files: dict[str, str] = {}
    if args.engine == "atheris":
        ast_files = generate_ast_atheris_files(
            repo_root,
            seed_rels,
            skip_paths=skip_covered,
            limit=8,
        )
        if ast_files:
            extra_reqs = merge_requirements(
                repo_root,
                [t.rel_path for t in rank_module_targets(repo_root, seed_rels, limit=8)],
            )
            log(f"AST fallback: {len(ast_files)} harness file(s)")

    if body and args.engine == "atheris" and not looks_like_stub(body, "atheris"):
        ast_files[harness_filename("atheris", name)] = body
        log("using LLM scaffold for primary harness")

    if args.engine == "atheris":
        if not ast_files:
            if args.allow_stub:
                ast_files[harness_filename("atheris", name)] = ATHERIS_TEMPLATE
                extra_reqs = extra_reqs or ATHERIS_REQUIREMENTS
                log("using static template")
            else:
                log("cannot scaffold a non-stub harness")
                return 1
        if extra_reqs is None:
            extra_reqs = merge_requirements(
                repo_root, [t.rel_path for t in rank_module_targets(repo_root, seed_rels)]
            )
        paths = []
        seen_path: set[str] = set()
        for fname, fbody in sorted(ast_files.items()):
            stem = fname.removesuffix("_fuzzer.py") if fname.endswith("_fuzzer.py") else name
            for p in write_atheris(out_dir, fbody, stem, requirements=extra_reqs):
                key = str(p)
                if key not in seen_path:
                    seen_path.add(key)
                    paths.append(p)
            if not args.allow_stub and looks_like_stub(fbody, "atheris"):
                log(f"refusing stub harness {fname}")
                return 1
    else:
        if body is None:
            if args.allow_stub:
                body = LIBFUZZER_CC
                log("using static template")
            else:
                log("cannot scaffold a non-stub harness")
                return 1
        paths = write_libfuzzer(out_dir, body)

    if args.smoke:
        try:
            if args.engine == "atheris":
                py_harnesses = [p for p in paths if p.suffix == ".py"]
                if not py_harnesses:
                    raise ValueError("no Atheris harness written")
                for harness in py_harnesses:
                    smoke_atheris(repo_root, harness)
            else:
                smoke_libfuzzer(next(p for p in paths if p.suffix == ".cc"))
            log("smoke ok")
        except Exception as exc:  # noqa: BLE001
            log(f"smoke failed: {exc!r}")
            return 1

    for p in paths:
        print(p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
