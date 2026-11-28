#!/usr/bin/env python3
"""LLM triage of surviving mutants (fail-open), grounded in the mutant diff.

Reads ARTIFACT_DIR/mutation.json (written by mutation_score.py), classifies up
to LLM_MUTANT_TRIAGE_MAX surviving mutants as actionable / likely-equivalent /
dead-code, writes the classification back into mutation.json's ``triage`` field
and a readable ARTIFACT_DIR/mutation_triage.md.

Fail-open contract identical to llm_crash_triage.py: provider failures, missing
keys, or ungrounded replies leave survivors unclassified and never fail the job.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from llm_chat import chat, provider_label, resolve_config  # noqa: E402
from mutation_score import sanitize_llm_line  # noqa: E402

_VALID_LABELS = ("actionable", "likely-equivalent", "dead-code")


def env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    return val if val not in (None, "") else default


def log(msg: str) -> None:
    print(f"==> llm_mutant_triage: {msg}", flush=True)


def load_mutation_report(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_mutation_report(path: Path, report: dict) -> None:
    try:
        path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        log(f"could not update {path}: {exc}")


def classify_survivor(reply: str) -> dict[str, str]:
    """Parse one classification reply; unparseable -> unclassified marker."""
    text = (reply or "").strip()
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            label = str(data.get("label") or "").strip().lower()
            reason = " ".join(str(data.get("reason") or "").split())
            if label in _VALID_LABELS and reason:
                return {"label": label, "reason": reason}
    except json.JSONDecodeError:
        pass
    for label in _VALID_LABELS:
        if label in text.lower():
            reason = " ".join(text.lower().split(label)[-1].split())[:200]
            return {"label": label, "reason": reason or "(no reason given)"}
    return {"label": "unclassified", "reason": "model reply not understood"}


def render_triage_md(triage: list[dict[str, str]], *, provider: str) -> str:
    lines = [f"## Mutant triage ({provider})", ""]
    if not triage:
        lines.append("No survivors to triage.")
        return "\n".join(lines) + "\n"
    for entry in triage:
        key = entry.get("key") or "?"
        label = sanitize_llm_line(str(entry.get("label") or "?"), max_chars=40)
        reason = sanitize_llm_line(str(entry.get("reason") or ""))
        lines.append(f"- `{key}` — **{label}**: {reason}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    artifact_dir = (args.artifact_dir or Path(env("ARTIFACT_DIR") or "./fuzz-artifacts")).resolve()
    report_path = artifact_dir / "mutation.json"
    md_path = artifact_dir / "mutation_triage.md"

    if env("SMOKE_DEMO") in ("1", "true", "TRUE", "yes") or env("SKIP_LLM_TRIAGE") in ("1", "true", "TRUE", "yes"):
        log("smoke/skip — leaving survivors unclassified")
        return 0
    if env("LLM_MUTANT_TRIAGE_ENABLED", "1") not in ("1", "true", "TRUE", "yes"):
        log("disabled — skipping")
        return 0

    report = load_mutation_report(report_path)
    survivors = report.get("survivors") or []
    if not survivors:
        log("no survivors — nothing to triage")
        return 0

    max_n = int(env("LLM_MUTANT_TRIAGE_MAX") or "5")
    triage: list[dict[str, str]] = []
    provider = "LLM"
    try:
        cfg = resolve_config()
        provider = provider_label(cfg)
        log(f"provider={cfg.provider} model={cfg.model}")
    except ValueError as exc:
        log(f"provider unavailable ({exc}) — survivors stay unclassified")
        md_path.write_text(
            render_triage_md([], provider=provider), encoding="utf-8"
        )
        return 0

    for s in survivors[:max_n]:
        key = s.get("key") or "?"
        diff = (s.get("diff") or "")[:1500]
        prompt = (
            "Classify this surviving mutation-testing mutant. The code below is "
            "the mutant diff (tests passed WITH the bug applied). Answer with "
            'ONLY JSON: {"label": "actionable|likely-equivalent|dead-code", '
            '"reason": "<one short sentence>"}\n\n' + (diff or "(diff unavailable)")
        )
        try:
            reply = chat(
                [
                    {
                        "role": "system",
                        "content": (
                            "You triage surviving mutants. label is actionable "
                            "(tests should be strengthened), likely-equivalent "
                            "(behavior-preserving), or dead-code. Reply with JSON only."
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
                temperature=0.1,
            ).strip()
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, OSError) as exc:
            log(f"{provider} failed on {key} ({exc.__class__.__name__}) — stop triage")
            break
        verdict = classify_survivor(reply)
        if verdict["label"] == "unclassified":
            log(f"ungrounded reply for {key} — marked unclassified")
        triage.append({"key": key, **verdict})

    if not triage:
        log("no survivors classified (provider failures) — fail-open")
        md_path.write_text(render_triage_md([], provider=provider), encoding="utf-8")
        return 0

    report["triage"] = triage
    save_mutation_report(report_path, report)
    md_path.write_text(render_triage_md(triage, provider=provider), encoding="utf-8")
    log(f"triaged {len(triage)} survivor(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
