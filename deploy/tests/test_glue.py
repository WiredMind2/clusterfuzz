#!/usr/bin/env python3
"""Unit tests for deploy/ glue (no upstream / no network)."""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import asan_helpers  # noqa: E402
import llm_repo_review  # noqa: E402
import load_target_config  # noqa: E402
import pr_fuzz_delta  # noqa: E402
import publish_findings  # noqa: E402
import report_fuzz_otel  # noqa: E402


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


github_app_server = _load_module("github_app_server", SCRIPTS / "github_app_server.py")
post_pr_comments = _load_module("post_pr_comments", SCRIPTS / "post_pr_comments.py")


class AsanHelpersTest(unittest.TestCase):
    SAMPLE = """
ERROR: AddressSanitizer: heap-buffer-overflow on address 0x123
    #0 0xdeadbeef in LLVMFuzzerTestOneInput /src/demo_fuzz.cc:16:5
SUMMARY: AddressSanitizer: heap-buffer-overflow /src/demo_fuzz.cc:16 in LLVMFuzzerTestOneInput
"""

    def test_parse_asan(self):
        info = asan_helpers.parse_asan(self.SAMPLE)
        self.assertEqual(info.bug_type, "heap-buffer-overflow")
        self.assertIn("heap-buffer-overflow", info.summary)
        self.assertEqual(info.frame_func, "LLVMFuzzerTestOneInput")
        self.assertEqual(info.frame_file, "/src/demo_fuzz.cc")
        self.assertEqual(info.frame_line, "16")

    def test_demo_boom(self):
        self.assertTrue(asan_helpers.is_demo_boom_crash(b"BOOM"))
        self.assertFalse(asan_helpers.is_demo_boom_crash(b"SAFE"))

    def test_crash_signature_stable(self):
        first = asan_helpers.crash_signature(self.SAMPLE)
        self.assertEqual(first, asan_helpers.crash_signature(self.SAMPLE))
        self.assertEqual(len(first), 12)
        other = self.SAMPLE.replace("/src/demo_fuzz.cc", "/src/other.cc")
        self.assertNotEqual(first, asan_helpers.crash_signature(other))

    def test_unknown_symbols(self):
        md = "## LLM triage\nUse `strncpy` and `MyFakeHelper` and `OtherFake`."
        self.assertTrue(
            asan_helpers.triage_mentions_unknown_symbols(md, {"LLVMFuzzerTestOneInput"})
        )


class PrFuzzDeltaTest(unittest.TestCase):
    def test_fuzzable_paths(self):
        self.assertTrue(pr_fuzz_delta.is_fuzzable("fuzz/is_safe_url_fuzzer.py"))
        self.assertTrue(pr_fuzz_delta.is_fuzzable("deploy/demo/demo_fuzz.cc"))
        self.assertFalse(pr_fuzz_delta.is_fuzzable("README.md"))
        self.assertFalse(pr_fuzz_delta.is_fuzzable("src/main.py"))

    def test_coverage_selects_product_path(self):
        import harness_coverage as hc

        cov = {
            "fuzz/is_safe_url_fuzzer.py": ["shared/security.py", "shared/security/**"],
            "fuzz/parse_pretty_line_fuzzer.py": ["adapters/search/parser.py"],
        }
        sel = hc.select_harnesses_for_files(["shared/security.py"], cov)
        self.assertEqual(sel, ["fuzz/is_safe_url_fuzzer.py"])
        self.assertEqual(
            hc.select_harnesses_for_files(["README.md"], cov),
            [],
        )
        self.assertTrue(hc.is_likely_product_path("src/main.py"))
        self.assertFalse(hc.is_likely_product_path("docs/guide.md"))
        self.assertFalse(hc.is_likely_product_path("app/__init__.py"))
        self.assertFalse(hc.is_likely_product_path("__init__.py"))

    def test_delta_with_covers_json(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "fuzz").mkdir()
            (repo / "fuzz" / "is_safe_url_fuzzer.py").write_text(
                "import atheris\nfrom shared.security import is_safe_url\n"
                "def TestOneInput(data):\n    is_safe_url(data.decode())\n",
                encoding="utf-8",
            )
            (repo / "shared").mkdir()
            (repo / "shared" / "security.py").write_text("def is_safe_url(u): return True\n", encoding="utf-8")
            covers = repo / "covers.json"
            covers.write_text(
                '{"fuzz/is_safe_url_fuzzer.py": ["shared/security.py"]}\n',
                encoding="utf-8",
            )
            selected = repo / "selected.txt"
            # Fake git repo with base..head diff — use changed_files mock
            with mock.patch.object(
                pr_fuzz_delta,
                "changed_files",
                return_value=["shared/security.py"],
            ):
                with mock.patch.dict(os.environ, {"FUZZ_DELTA_FORCE": ""}, clear=False):
                    # Call main via argparse path
                    argv_backup = sys.argv
                    try:
                        sys.argv = [
                            "pr_fuzz_delta.py",
                            "--repo-root",
                            str(repo),
                            "--base",
                            "abc",
                            "--head",
                            "def",
                            "--covers-json",
                            str(covers),
                            "--selected-out",
                            str(selected),
                        ]
                        rc = pr_fuzz_delta.main()
                    finally:
                        sys.argv = argv_backup
            self.assertEqual(rc, 0)
            self.assertIn(
                "fuzz/is_safe_url_fuzzer.py",
                selected.read_text(encoding="utf-8"),
            )

    def test_delta_propose_uncovered_product(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            with mock.patch.object(
                pr_fuzz_delta,
                "changed_files",
                return_value=["src/parser.py"],
            ):
                argv_backup = sys.argv
                try:
                    sys.argv = [
                        "pr_fuzz_delta.py",
                        "--repo-root",
                        str(repo),
                        "--base",
                        "abc",
                        "--head",
                        "def",
                    ]
                    rc = pr_fuzz_delta.main()
                finally:
                    sys.argv = argv_backup
            self.assertEqual(rc, 3)

    def test_delta_propose_keeps_selected_for_mixed(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            covers = repo / "covers.json"
            covers.write_text(
                '{"fuzz/geometry_fuzzer.py": ["apps/inventory/backend/app/services/geometry.py"]}\n',
                encoding="utf-8",
            )
            selected = repo / "selected.txt"
            with mock.patch.object(
                pr_fuzz_delta,
                "changed_files",
                return_value=[
                    "apps/inventory/backend/app/services/geometry.py",
                    "apps/inventory/backend/app/schemas.py",
                ],
            ):
                argv_backup = sys.argv
                try:
                    sys.argv = [
                        "pr_fuzz_delta.py",
                        "--repo-root",
                        str(repo),
                        "--base",
                        "abc",
                        "--head",
                        "def",
                        "--covers-json",
                        str(covers),
                        "--selected-out",
                        str(selected),
                    ]
                    rc = pr_fuzz_delta.main()
                finally:
                    sys.argv = argv_backup
            self.assertEqual(rc, 3)
            self.assertIn("geometry_fuzzer.py", selected.read_text(encoding="utf-8"))


class HarnessCoverageTest(unittest.TestCase):
    def test_ast_imports(self):
        import harness_coverage as hc

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "fuzz").mkdir()
            (repo / "shared").mkdir()
            (repo / "shared" / "security.py").write_text("x=1\n", encoding="utf-8")
            (repo / "fuzz" / "is_safe_url_fuzzer.py").write_text(
                "import atheris\nfrom shared.security import is_safe_url\n"
                "def TestOneInput(data):\n    is_safe_url(data.decode())\n",
                encoding="utf-8",
            )
            mapping = hc.analyze_repo_harnesses(repo)
            self.assertIn("fuzz/is_safe_url_fuzzer.py", mapping)
            self.assertIn("shared/security.py", mapping["fuzz/is_safe_url_fuzzer.py"])

    def test_nested_import_maps_to_real_path(self):
        import harness_coverage as hc

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            geom = repo / "apps" / "inventory" / "backend" / "app" / "services"
            geom.mkdir(parents=True)
            (geom / "geometry.py").write_text("def triangulate():\n    return 1\n", encoding="utf-8")
            (repo / "fuzz").mkdir()
            (repo / "fuzz" / "geometry_fuzzer.py").write_text(
                "import atheris\nfrom app.services.geometry import triangulate\n"
                "def TestOneInput(data):\n    triangulate()\n",
                encoding="utf-8",
            )
            mapping = hc.analyze_repo_harnesses(repo)
            covers = mapping["fuzz/geometry_fuzzer.py"]
            self.assertTrue(
                any(c.endswith("app/services/geometry.py") for c in covers),
                covers,
            )
            sel = hc.select_harnesses_for_files(
                ["apps/inventory/backend/app/services/geometry.py"], mapping
            )
            self.assertEqual(sel, ["fuzz/geometry_fuzzer.py"])

    def test_stub_harness_excluded_from_coverage(self):
        import harness_coverage as hc

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "fuzz").mkdir()
            (repo / "fuzz" / "init_fuzzer.py").write_text(
                "import atheris\ndef TestOneInput(data):\n    _ = data\n",
                encoding="utf-8",
            )
            mapping = hc.analyze_repo_harnesses(repo)
            self.assertNotIn("fuzz/init_fuzzer.py", mapping)


class WebhookSignatureTest(unittest.TestCase):
    def test_verify_ok(self):
        secret = "test-secret"
        body = b'{"action":"opened"}'
        digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        self.assertTrue(
            github_app_server.verify_signature(secret, body, f"sha256={digest}")
        )

    def test_verify_bad(self):
        self.assertFalse(
            github_app_server.verify_signature("x", b"{}", "sha256=deadbeef")
        )
        self.assertFalse(github_app_server.verify_signature("x", b"{}", None))

    def test_deny_list(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "deny.txt"
            path.write_text("# comment\nWiredMind2/Noisy\n\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"GITHUB_APP_DENY_LIST": str(path)}):
                denied = github_app_server.load_deny_set()
            self.assertIn("wiredmind2/noisy", denied)

    def test_ignore_harness_bot_pr(self):
        payload = {
            "action": "opened",
            "repository": {"full_name": "WiredMind2/etic-citeos"},
            "installation": {"id": 1},
            "pull_request": {
                "number": 5,
                "user": {"login": "clusterfuzz[bot]"},
                "head": {
                    "sha": "abc",
                    "ref": "chore/cf-harness-etic-citeos-deadbee",
                },
                "base": {"sha": "def"},
            },
        }
        code, msg = github_app_server.handle_pull_request(payload)
        self.assertEqual(code, 200)
        self.assertIn("harness", msg)

    def _queue_env(self, td, deny=None):
        env = {"GITHUB_APP_QUEUE_DIR": td}
        if deny is not None:
            env["GITHUB_APP_DENY_LIST"] = str(deny)
        return env

    def _install_payload(self, repo: str = "WiredMind2/demo") -> dict:
        owner, name = repo.split("/", 1)
        return {
            "action": "created",
            "installation": {"id": 9, "account": {"login": owner}},
            "repositories": [{"name": name, "full_name": repo}],
        }

    def _pr_payload(self) -> dict:
        return {
            "action": "opened",
            "repository": {"full_name": "WiredMind2/demo"},
            "installation": {"id": 1},
            "pull_request": {
                "number": 3,
                "user": {"login": "william"},
                "head": {"sha": "abc123def456", "ref": "feature"},
                "base": {"sha": "def456abc123"},
            },
        }

    def test_pr_enqueues_kind_pr(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, self._queue_env(td), clear=False):
                code, _msg = github_app_server.handle_pull_request(self._pr_payload())
            jobs = list(Path(td).glob("job-*.json"))
            self.assertEqual(code, 202)
            self.assertEqual(len(jobs), 1)
            job = json.loads(jobs[0].read_text(encoding="utf-8"))
        self.assertEqual(job["kind"], "pr")
        self.assertEqual(job["repository"], "WiredMind2/demo")

    def test_install_enqueues_onboard_once(self):
        payload = self._install_payload()
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, self._queue_env(td), clear=False):
                code, _msg = github_app_server.handle_installation(payload)
                again, again_msg = github_app_server.handle_installation(payload)
            jobs = list(Path(td).glob("job-*.json"))
            self.assertEqual(code, 202)
            self.assertEqual(again, 200)
            self.assertIn("queued 0", again_msg)
            self.assertEqual(len(jobs), 1)
            job = json.loads(jobs[0].read_text(encoding="utf-8"))
        self.assertEqual(job["kind"], "onboard")
        self.assertEqual(job["repository"], "WiredMind2/demo")

    def test_install_skips_deny_blocked_and_reported(self):
        with tempfile.TemporaryDirectory() as td:
            queue = Path(td)
            deny = queue / "deny.txt"
            deny.write_text("WiredMind2/Noisy\n", encoding="utf-8")
            publish_findings.write_blocked_marker(queue, "WiredMind2/Blocked")
            with mock.patch.dict(os.environ, self._queue_env(td, deny), clear=False):
                denied, _ = github_app_server.handle_installation(
                    self._install_payload("WiredMind2/Noisy")
                )
                blocked, _ = github_app_server.handle_installation(
                    self._install_payload("WiredMind2/Blocked")
                )
            chosen = github_app_server.select_onboard_repos(
                [{"full_name": "WiredMind2/Reviewed"}],
                deny=set(),
                blocked=set(),
                pending=set(),
                reported={"wiredmind2/reviewed"},
                opted_out=set(),
            )
            opted = github_app_server.select_onboard_repos(
                [{"full_name": "WiredMind2/Off"}],
                deny=set(),
                blocked=set(),
                pending=set(),
                reported=set(),
                opted_out={"wiredmind2/off"},
            )
        self.assertEqual(denied, 200)
        self.assertEqual(blocked, 200)
        self.assertEqual(list(queue.glob("job-*.json")), [])
        self.assertEqual(chosen, [])
        self.assertEqual(opted, [])
        self.assertTrue(github_app_server.clusterfuzz_config_disables("enabled: false\n"))
        self.assertFalse(github_app_server.clusterfuzz_config_disables("enabled: true\n"))

    def test_backfill_repo_is_stale(self):
        now = datetime.now(timezone.utc)
        fresh = {"full_name": "WiredMind2/demo", "pushed_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
        old = {
            "full_name": "WiredMind2/old",
            "pushed_at": (now - timedelta(days=91)).isoformat(),
        }
        archived = {
            "full_name": "WiredMind2/arch",
            "archived": True,
            "pushed_at": now.isoformat(),
        }
        unknown = {"full_name": "WiredMind2/mystery"}
        self.assertFalse(github_app_server.repo_is_stale(fresh, 90))
        self.assertTrue(github_app_server.repo_is_stale(old, 90))
        self.assertTrue(github_app_server.repo_is_stale(archived, 90))
        self.assertTrue(github_app_server.repo_is_stale(archived, 0))
        self.assertFalse(github_app_server.repo_is_stale(old, 0))
        self.assertTrue(github_app_server.repo_is_stale(unknown, 90))

    def test_onboard_max_age_env(self):
        self.assertEqual(github_app_server.onboard_max_age_days(), 90)
        with mock.patch.dict(os.environ, {"GITHUB_APP_ONBOARD_MAX_AGE_DAYS": "7"}):
            self.assertEqual(github_app_server.onboard_max_age_days(), 7)
        with mock.patch.dict(os.environ, {"GITHUB_APP_ONBOARD_MAX_AGE_DAYS": "0"}):
            self.assertEqual(github_app_server.onboard_max_age_days(), 0)
        with mock.patch.dict(os.environ, {"GITHUB_APP_ONBOARD_MAX_AGE_DAYS": "abc"}):
            self.assertEqual(github_app_server.onboard_max_age_days(), 90)


class FindingsTest(unittest.TestCase):
    def test_filter_inferred_findings(self):
        report = "- `src/app.py:10` `parse` — integer overflow on the size field"
        finding = {
            "path": "src/app.py",
            "line": 10,
            "function": "parse",
            "summary": "integer overflow on the size field",
            "kind": "inferred",
        }
        untouched = publish_findings.filter_inferred_findings(
            [finding],
            report,
            {"src/app.py": {4}},
            have_diff=True,
        )
        touched = publish_findings.filter_inferred_findings(
            [finding],
            report,
            {"src/app.py": {10}},
            have_diff=True,
        )
        no_line = dict(finding)
        no_line["line"] = None
        dropped = publish_findings.filter_inferred_findings(
            [no_line],
            report,
            {"src/app.py": {10}},
            have_diff=True,
        )
        self.assertEqual(untouched, [])
        self.assertEqual(touched, [finding])
        self.assertEqual(dropped, [])

    def test_skipped_review_keeps_crashes(self):
        artifact = Path(tempfile.mkdtemp())
        try:
            (artifact / "review.json").write_text("{", encoding="utf-8")
            review = llm_repo_review.load_review(artifact / "review.json")
            self.assertEqual(review["status"], "skipped")
            base = post_pr_comments.build_review_body(
                crashes=[("crash-0", b"AAAA")],
                log_excerpt="ERROR: AddressSanitizer: heap-buffer-overflow",
                log_text="ERROR: AddressSanitizer: heap-buffer-overflow",
                ui_url="http://127.0.0.1:9300",
                repo="WiredMind2/demo",
                pr_number="3",
            )
            body = publish_findings.augment_review_body(base, review=review)
        finally:
            import shutil

            shutil.rmtree(artifact, ignore_errors=True)
        self.assertEqual(review["status"], "skipped")
        self.assertIn("code review skipped", body.lower())
        self.assertIn("crash-0", body)

    def test_permission_block_and_boom(self):
        with tempfile.TemporaryDirectory() as td:
            queue = Path(td)
            line = publish_findings.record_permission_block(
                queue, "WiredMind2/demo", onboard=True
            )
            self.assertIn("issues: write", line)
            self.assertTrue((queue / "onboard-blocked-wiredmind2__demo").is_file())
            pr_line = publish_findings.record_permission_block(
                queue, "WiredMind2/other", onboard=False
            )
            self.assertIn("issues: write", pr_line)
            self.assertFalse((queue / "onboard-blocked-wiredmind2__other").exists())
        self.assertEqual(
            publish_findings.crashes_worth_filing([("crash-0", b"BOOM")], smoke_demo=False),
            [],
        )
        self.assertEqual(
            publish_findings.crashes_worth_filing([("crash-0", b"AAAA")], smoke_demo=True),
            [],
        )


class OtelTest(unittest.TestCase):
    def test_disabled(self):
        with mock.patch.dict(os.environ, {"OTEL_DISABLED": "1"}, clear=False):
            self.assertEqual(report_fuzz_otel.main(), 0)

    def test_no_endpoint(self):
        env = {k: v for k, v in os.environ.items() if k != "OTEL_EXPORTER_OTLP_ENDPOINT"}
        env["OTEL_DISABLED"] = "0"
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(report_fuzz_otel.main(), 0)


class PostPrCommentsTest(unittest.TestCase):
    def test_build_review_body_no_crash(self):
        body = post_pr_comments.build_review_body(
            crashes=[],
            log_excerpt="Skipped timed fuzz: no fuzzable delta",
            log_text="Skipped timed fuzz: no fuzzable delta",
            ui_url="http://127.0.0.1:9300",
            repo="WiredMind2/demo",
            pr_number="1",
        )
        self.assertIn("ClusterFuzz local", body)
        self.assertIn("no fuzzable delta", body)

    def test_build_review_body_boom(self):
        body = post_pr_comments.build_review_body(
            crashes=[("crash-0", b"BOOM")],
            log_excerpt="",
            log_text="",
            ui_url="http://127.0.0.1:9300",
            repo="WiredMind2/clusterfuzz",
            pr_number="9",
            smoke_demo=True,
        )
        self.assertIn("smoke", body.lower())
        self.assertIn("BOOM", body)

    def test_build_review_body_lists_all_harness_exits(self):
        log = (
            "===== geometry_fuzzer (exit 0) =====\n"
            + ("noise\n" * 400)
            + "===== models_fuzzer (exit 0) =====\n"
            "INFO: done\n"
        )
        body = post_pr_comments.build_review_body(
            crashes=[],
            log_excerpt=log,
            log_text=log,
            ui_url="http://127.0.0.1:9300",
            repo="WiredMind2/etic-citeos",
            pr_number="8",
        )
        self.assertIn("===== geometry_fuzzer (exit 0) =====", body)
        self.assertIn("===== models_fuzzer (exit 0) =====", body)
        # Outcomes stay above the truncated details block
        geo = body.index("===== geometry_fuzzer (exit 0) =====")
        models = body.index("===== models_fuzzer (exit 0) =====")
        details = body.index("<details>")
        self.assertLess(geo, details)
        self.assertLess(models, details)


class LoadTargetConfigTest(unittest.TestCase):
    def test_parse_and_apply(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "animemanager.yaml"
            path.write_text(
                """
id: animemanager
github: WiredMind2/AnimeManager
engine: atheris
fuzz_seconds: 45
harnesses:
  - fuzz/a_fuzzer.py
ui_url: http://127.0.0.1:9300
llm:
  enabled: true
  model: test-model
  background: true
""".lstrip(),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"CLUSTERFUZZ_TARGETS_DIR": td}):
                cfg = load_target_config.find_target(
                    github_repo="WiredMind2/AnimeManager"
                )
            self.assertIsNotNone(cfg)
            assert cfg is not None
            self.assertEqual(cfg["engine"], "atheris")
            self.assertEqual(cfg["fuzz_seconds"], 45)
            self.assertEqual(cfg["harnesses"], ["fuzz/a_fuzzer.py"])
            env = load_target_config.apply_target_to_environ(cfg, {})
            self.assertEqual(env["FUZZ_ENGINE"], "atheris")
            self.assertEqual(env["FUZZ_SECONDS"], "45")
            self.assertEqual(env["LLM_FUZZ_ENABLED"], "1")
            self.assertEqual(env["LLM_FUZZ_MODEL"], "test-model")
            self.assertEqual(env["FUZZ_HARNESSES"], "fuzz/a_fuzzer.py")

    def test_parse_nested_harness_covers(self):
        text = """
id: animemanager
harnesses:
  - path: fuzz/is_safe_url_fuzzer.py
    covers:
      - shared/security.py
      - shared/security/**
llm:
  enabled: false
""".lstrip()
        cfg = load_target_config._parse_simple_yaml(text)
        self.assertEqual(cfg["harnesses"][0]["path"], "fuzz/is_safe_url_fuzzer.py")
        self.assertEqual(
            cfg["harnesses"][0]["covers"],
            ["shared/security.py", "shared/security/**"],
        )
        env = load_target_config.apply_target_to_environ(cfg, {})
        self.assertIn("shared/security.py", env["FUZZ_HARNESS_ENTRIES_JSON"])


class OpenHarnessPrTest(unittest.TestCase):
    def test_reuse_existing(self):
        open_harness_pr = _load_module("open_harness_pr", SCRIPTS / "open_harness_pr.py")
        fake_pr = {"html_url": "https://github.com/o/r/pull/9", "number": 9}
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "t"}):
            with mock.patch.object(
                open_harness_pr, "find_open_harness_pr", return_value=fake_pr
            ):
                with mock.patch.object(open_harness_pr, "post_issue_comment") as comment:
                    rc = open_harness_pr.main(
                        [
                            "--repo",
                            "o/r",
                            "--trigger-pr",
                            "3",
                            "--from-dir",
                            "/tmp/does-not-matter",
                        ]
                    )
        self.assertEqual(rc, 0)
        comment.assert_called_once()


class LlmScaffoldTest(unittest.TestCase):
    def test_looks_like_stub(self):
        import llm_scaffold_harness as sc

        stub = "import atheris\ndef TestOneInput(data):\n  s=data.decode()\n  _=s.lower()\n"
        good = (
            "import atheris\nfrom shared.security import is_safe_url\n"
            "def TestOneInput(data: bytes) -> None:\n"
            "  is_safe_url(data.decode('utf-8','ignore'))\n"
        )
        self.assertTrue(sc.looks_like_stub(stub, "atheris"))
        self.assertFalse(sc.looks_like_stub(good, "atheris"))
        self.assertTrue(sc.looks_like_stub(sc.ATHERIS_TEMPLATE, "atheris"))

    def _nested_geometry_repo(self, repo: Path) -> str:
        pkg = repo / "apps" / "inventory" / "backend" / "app" / "services"
        pkg.mkdir(parents=True)
        (repo / "apps" / "inventory" / "backend" / "app" / "__init__.py").write_text(
            "", encoding="utf-8"
        )
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "geometry.py").write_text(
            "def triangulate(az: float, el: float) -> float:\n    return az + el\n",
            encoding="utf-8",
        )
        (repo / "apps" / "inventory" / "backend" / "requirements.txt").write_text(
            "numpy>=1.0\n", encoding="utf-8"
        )
        return "apps/inventory/backend/app/services/geometry.py"

    def test_pick_name_skips_init(self):
        import llm_scaffold_harness as sc

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            rel = self._nested_geometry_repo(repo)
            files = [
                "apps/inventory/backend/app/__init__.py",
                rel,
            ]
            with mock.patch.object(sc, "git_changed_files", return_value=files):
                self.assertEqual(sc.pick_harness_stem(repo, "base", "head"), "geometry")

    def test_ast_fallback_nested_package(self):
        import llm_scaffold_harness as sc

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            rel = self._nested_geometry_repo(repo)
            body = sc.generate_ast_atheris(
                repo,
                ["apps/inventory/backend/app/__init__.py", rel],
            )
            self.assertIsNotNone(body)
            assert body is not None
            self.assertFalse(sc.looks_like_stub(body, "atheris"))
            self.assertIn("from app.services.geometry import triangulate", body)
            self.assertIn("apps/inventory/backend", body)
            self.assertEqual(
                sc.infer_import(repo, rel),
                ("apps/inventory/backend", "app.services.geometry"),
            )
            reqs = sc.merge_requirements(repo, [rel])
            self.assertIn("atheris", reqs)
            self.assertIn("numpy", reqs)

    def test_scaffold_main_uses_ast_not_stub(self):
        import llm_scaffold_harness as sc

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            rel = self._nested_geometry_repo(repo)
            out = Path(td) / "out"
            with mock.patch.dict(os.environ, {"LLM_FUZZ_ENABLED": "0"}, clear=False):
                with mock.patch.object(sc, "git_changed_files", return_value=[rel]):
                    rc = sc.main(
                        [
                            "--engine",
                            "atheris",
                            "--out-dir",
                            str(out),
                            "--repo-root",
                            str(repo),
                            "--base",
                            "abc",
                            "--head",
                            "def",
                        ]
                    )
            self.assertEqual(rc, 0)
            harnesses = list((out / "fuzz").glob("*_fuzzer.py"))
            self.assertEqual(len(harnesses), 1)
            self.assertEqual(harnesses[0].name, "geometry_fuzzer.py")
            text = harnesses[0].read_text(encoding="utf-8")
            self.assertFalse(sc.looks_like_stub(text, "atheris"))
            req = (out / "fuzz" / "requirements.txt").read_text(encoding="utf-8")
            self.assertIn("numpy", req)

    def test_ast_fallback_no_callables(self):
        import llm_scaffold_harness as sc

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "pkg").mkdir()
            (repo / "pkg" / "empty.py").write_text("# no functions\nX = 1\n", encoding="utf-8")
            self.assertIsNone(sc.generate_ast_atheris(repo, ["pkg/empty.py"]))

    def test_ast_files_one_per_module(self):
        import llm_scaffold_harness as sc

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            svc = repo / "apps" / "inventory" / "backend" / "app" / "services"
            svc.mkdir(parents=True)
            (repo / "apps" / "inventory" / "backend" / "app" / "__init__.py").write_text(
                "", encoding="utf-8"
            )
            (svc / "__init__.py").write_text("", encoding="utf-8")
            (svc / "geometry.py").write_text(
                "def triangulate(az: float) -> float:\n    return az\n", encoding="utf-8"
            )
            (svc / "association.py").write_text(
                "def associate_and_triangulate(x: str) -> None:\n    return None\n",
                encoding="utf-8",
            )
            files = sc.generate_ast_atheris_files(
                repo,
                [
                    "apps/inventory/backend/app/services/geometry.py",
                    "apps/inventory/backend/app/services/association.py",
                ],
            )
            self.assertIn("geometry_fuzzer.py", files)
            self.assertIn("association_fuzzer.py", files)
            self.assertFalse(sc.looks_like_stub(files["geometry_fuzzer.py"], "atheris"))
            self.assertFalse(sc.looks_like_stub(files["association_fuzzer.py"], "atheris"))

    def test_needs_bootstrap_stubs_and_check_cli(self):
        import llm_scaffold_harness as sc

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            rel = self._nested_geometry_repo(repo)
            fuzz = repo / "fuzz"
            fuzz.mkdir()
            (fuzz / "init_fuzzer.py").write_text(sc.ATHERIS_TEMPLATE, encoding="utf-8")
            self.assertTrue(sc.needs_bootstrap(repo))
            self.assertEqual(sc.stub_harness_rels(repo), ["fuzz/init_fuzzer.py"])
            self.assertEqual(
                sc.main(["--check-bootstrap", "--repo-root", str(repo)]), 0
            )
            (fuzz / "init_fuzzer.py").unlink()
            (fuzz / "geometry_fuzzer.py").write_text(
                sc.generate_ast_atheris(repo, [rel]) or "", encoding="utf-8"
            )
            # geometry covered; no other useful modules in this fixture
            self.assertFalse(sc.needs_bootstrap(repo))
            self.assertEqual(
                sc.main(["--check-bootstrap", "--repo-root", str(repo)]), 1
            )

    def test_skip_heavy_imports_and_rank_apps(self):
        import llm_scaffold_harness as sc

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            self._nested_geometry_repo(repo)
            internal = repo / "internal" / "scripts"
            internal.mkdir(parents=True)
            (internal / "jilin1_light_peaks.py").write_text(
                "import tifffile\n\ndef rpc_terms(p: float) -> float:\n    return p\n",
                encoding="utf-8",
            )
            files = sc.generate_ast_atheris_files(
                repo,
                [
                    "internal/scripts/jilin1_light_peaks.py",
                    "apps/inventory/backend/app/services/geometry.py",
                ],
            )
            self.assertIn("geometry_fuzzer.py", files)
            self.assertNotIn("jilin1_light_peaks_fuzzer.py", files)

    def test_prefer_apps_over_internal_scripts(self):
        import llm_scaffold_harness as sc

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            self._nested_geometry_repo(repo)
            scripts = repo / "internal" / "scripts"
            scripts.mkdir(parents=True)
            (scripts / "verify_env.py").write_text(
                "def check_imports() -> int:\n    return 0\n",
                encoding="utf-8",
            )
            files = sc.generate_ast_atheris_files(
                repo,
                [
                    "apps/inventory/backend/app/services/geometry.py",
                    "internal/scripts/verify_env.py",
                ],
            )
            self.assertIn("geometry_fuzzer.py", files)
            self.assertNotIn("verify_env_fuzzer.py", files)

    def test_nearest_requirements_not_repo_root(self):
        import llm_scaffold_harness as sc

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            rel = self._nested_geometry_repo(repo)
            (repo / "requirements.txt").write_text(
                "tifffile>=2024.7.2\n", encoding="utf-8"
            )
            text = sc.merge_requirements(repo, [rel])
            self.assertIn("numpy", text)
            self.assertNotIn("tifffile", text)

    def test_create_tree_delete_entry(self):
        import github_app_auth as auth

        calls: list[dict] = []

        def fake_request(method, url, token, body=None, **kwargs):
            calls.append({"method": method, "url": url, "body": body})
            if url.endswith("/git/blobs"):
                return {"sha": "blob1"}
            if url.endswith("/git/trees"):
                return {"sha": "tree1"}
            return {}

        with mock.patch.object(auth, "github_request", side_effect=fake_request):
            sha = auth.create_tree(
                "WiredMind2/etic-citeos",
                "base-tree",
                [
                    {"path": "fuzz/geometry_fuzzer.py", "content": "x"},
                    {"path": "fuzz/init_fuzzer.py", "delete": True},
                ],
                "tok",
            )
        self.assertEqual(sha, "tree1")
        tree = calls[-1]["body"]["tree"]
        self.assertEqual(tree[0]["sha"], "blob1")
        self.assertIsNone(tree[1]["sha"])
        self.assertEqual(tree[1]["path"], "fuzz/init_fuzzer.py")

    def test_datasets_not_product(self):
        import harness_coverage as hc

        self.assertFalse(hc.is_likely_product_path("datasets/foo.py"))
        self.assertFalse(hc.is_likely_product_path("livrables/x.py"))
        self.assertFalse(hc.is_likely_product_path("notebooks/explore.py"))

    def test_overlay_durable_fuzz_drops_head_stubs(self):
        import llm_scaffold_harness as sc

        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "cf",
            "GIT_AUTHOR_EMAIL": "cf@test",
            "GIT_COMMITTER_NAME": "cf",
            "GIT_COMMITTER_EMAIL": "cf@test",
        }
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.check_call(["git", "init", "-b", "main", str(repo)], env=git_env)
            good = (
                "import atheris\nfrom app.models import utcnow\n"
                "def TestOneInput(data):\n    utcnow()\n"
            )
            fuzz = repo / "fuzz"
            fuzz.mkdir()
            (fuzz / "geometry_fuzzer.py").write_text(good, encoding="utf-8")
            (fuzz / "models_fuzzer.py").write_text(good, encoding="utf-8")
            subprocess.check_call(["git", "-C", str(repo), "add", "fuzz"], env=git_env)
            subprocess.check_call(
                [
                    "git",
                    "-C",
                    str(repo),
                    "-c",
                    "user.name=cf",
                    "-c",
                    "user.email=cf@test",
                    "commit",
                    "-m",
                    "main harnesses",
                ],
                env=git_env,
            )
            subprocess.check_call(
                ["git", "-C", str(repo), "checkout", "-b", "pr"], env=git_env
            )
            (fuzz / "init_fuzzer.py").write_text(sc.ATHERIS_TEMPLATE, encoding="utf-8")
            (fuzz / "models_fuzzer.py").unlink()
            subprocess.check_call(["git", "-C", str(repo), "add", "-A"], env=git_env)
            subprocess.check_call(
                [
                    "git",
                    "-C",
                    str(repo),
                    "-c",
                    "user.name=cf",
                    "-c",
                    "user.email=cf@test",
                    "commit",
                    "-m",
                    "pr stubs",
                ],
                env=git_env,
            )
            sc.overlay_durable_fuzz(repo, "main", "pr")
            names = sorted(p.name for p in fuzz.glob("*_fuzzer.py"))
            self.assertEqual(names, ["geometry_fuzzer.py", "models_fuzzer.py"])
            self.assertFalse(sc.needs_bootstrap(repo))


class MutationScoreHelpersTest(unittest.TestCase):
    """Pure-function coverage for mutation_score.py (mutmut 3.8.1 formats)."""

    def test_compute_score_matches_mutmut_badge_formula(self):
        import mutation_score as ms

        # (killed + timeout) / (total - skipped) * 100  — mutmut badge()
        self.assertEqual(ms.compute_score({"killed": 7, "timeout": 1, "total": 10, "skipped": 2}), 100.0)
        self.assertEqual(ms.compute_score({"killed": 6, "timeout": 0, "total": 10, "skipped": 0}), 60.0)
        self.assertIsNone(ms.compute_score({"killed": 3, "total": 0, "skipped": 0}))
        self.assertIsNone(ms.compute_score({"killed": 3, "total": 5, "skipped": 5}))

    def test_parse_cicd_stats(self):
        import mutation_score as ms

        counters = ms.parse_cicd_stats(
            json.dumps({"killed": 4, "survived": 2, "total": 8, "skipped": 1, "timeout": 1, "bogus": 99})
        )
        self.assertEqual(counters["killed"], 4)
        self.assertEqual(counters["survived"], 2)
        self.assertEqual(counters["timeout"], 1)
        self.assertEqual(counters["no_tests"], 0)  # missing keys default to 0
        self.assertNotIn("bogus", counters)
        self.assertEqual(ms.parse_cicd_stats("not json"), {})
        self.assertEqual(ms.parse_cicd_stats("[]"), {})

    def test_parse_results_text_and_counts(self):
        import mutation_score as ms

        text = (
            "    pkg.mod.func__mutmut_1: survived\n"
            "    pkg.mod.func__mutmut_2: killed\n"
            "    pkg.mod.other__mutmut_3: timeout\n"
            "    pkg.mod.other__mutmut_4: suspicious\n"
            "    not-a-mutant-line\n"
            "    bad key line: survived\n"
        )
        pairs = ms.parse_results_text(text)
        self.assertEqual(
            pairs,
            [
                ("pkg.mod.func__mutmut_1", "survived"),
                ("pkg.mod.func__mutmut_2", "killed"),
                ("pkg.mod.other__mutmut_3", "timeout"),
                ("pkg.mod.other__mutmut_4", "suspicious"),
            ],
        )
        self.assertEqual(ms.survivors_from_results_text(text), ["pkg.mod.func__mutmut_1"])
        counts = ms.status_counts_from_results(text)
        self.assertEqual(counts, {"survived": 1, "killed": 1, "timeout": 1, "suspicious": 1})
        # partial score: (killed + timeout) / final-status mutants
        self.assertEqual(ms.compute_partial_score(counts), 50.0)
        self.assertIsNone(ms.compute_partial_score({}))

    def test_module_wildcards_and_path_globs(self):
        import mutation_score as ms

        files = [
            "shared/security.py",
            "src/tools/parser.py",
            "pkg/__init__.py",
            "README.md",
            "app\\win\\path.py",
        ]
        self.assertEqual(
            ms.module_wildcards_from_files(files),
            ["shared.security*", "tools.parser*", "app.win.path*"],
        )
        self.assertEqual(
            ms.path_globs_from_files(files),
            ["shared/security.py", "src/tools/parser.py", "app/win/path.py"],
        )

    def test_inject_config_creates_and_restores_setup_cfg(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            restore, notes = ms.inject_mutmut_config(
                repo, {"only_mutate": ["a/b.py"], "timeout_multiplier": 2.0}
            )
            self.assertIsNotNone(restore)
            cfg = (repo / "setup.cfg").read_text(encoding="utf-8")
            self.assertIn("[mutmut]", cfg)
            self.assertIn("a/b.py", cfg)
            restore()
            self.assertFalse((repo / "setup.cfg").exists())
            self.assertEqual(notes, [])

    def test_inject_config_appends_setup_cfg_and_restores(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            original = b"[metadata]\nname = demo\n"
            (repo / "setup.cfg").write_bytes(original)
            restore, _notes = ms.inject_mutmut_config(repo, {"only_mutate": ["a.py"]})
            self.assertIsNotNone(restore)
            self.assertIn("[mutmut]", (repo / "setup.cfg").read_text(encoding="utf-8"))
            restore()
            self.assertEqual((repo / "setup.cfg").read_bytes(), original)

    def test_inject_config_respects_existing_sections(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "setup.cfg").write_text("[mutmut]\nonly_mutate = x.py\n", encoding="utf-8")
            restore, notes = ms.inject_mutmut_config(repo, {"only_mutate": ["a.py"]})
            self.assertIsNone(restore)
            self.assertTrue(any("respected" in n for n in notes))

    def test_inject_config_pyproject_append_validated_and_restored(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            original = b"[project]\nname = 'demo'\n\n[tool.black]\nline-length = 100\n"
            (repo / "pyproject.toml").write_bytes(original)
            restore, notes = ms.inject_mutmut_config(repo, {"only_mutate": ["a/b.py"]})
            self.assertIsNotNone(restore)
            text = (repo / "pyproject.toml").read_text(encoding="utf-8")
            self.assertIn("[tool.mutmut]", text)
            self.assertTrue(ms._tomllib_ok(text, expect_only_mutate=True))
            restore()
            self.assertEqual((repo / "pyproject.toml").read_bytes(), original)
            self.assertEqual(notes, [])

    def test_inject_config_pyproject_existing_section_respected_with_safety_check(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "pyproject.toml").write_text(
                "[tool.mutmut]\nonly_mutate = ['a.py']\n", encoding="utf-8"
            )
            restore, notes = ms.inject_mutmut_config(repo, {"only_mutate": ["b.py"]})
            self.assertIsNone(restore)
            self.assertTrue(any("respected" in n for n in notes))
            # safe mutants_dir -> no extra note
            self.assertFalse(any("unsafe" in n for n in notes))
            (repo / "pyproject.toml").write_text(
                "[tool.mutmut]\nmutants_dir = '/etc/evil'\n", encoding="utf-8"
            )
            restore2, notes2 = ms.inject_mutmut_config(repo, {"only_mutate": ["b.py"]})
            self.assertIsNone(restore2)
            self.assertTrue(any("unsafe" in n for n in notes2))

    def test_inject_config_pyproject_wins_over_setup_cfg(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            setup_original = b"[metadata]\nname = demo\n"
            (repo / "setup.cfg").write_bytes(setup_original)
            (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
            restore, _notes = ms.inject_mutmut_config(repo, {"only_mutate": ["a.py"]})
            self.assertIsNotNone(restore)
            # setup.cfg must be untouched; pyproject carries the section
            self.assertEqual((repo / "setup.cfg").read_bytes(), setup_original)
            self.assertIn("[tool.mutmut]", (repo / "pyproject.toml").read_text(encoding="utf-8"))
            restore()

    def test_inject_config_degrades_on_untomlable_pyproject(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            # missing closing bracket -> candidate cannot parse -> degraded, untouched
            bad = b"[project\nname = 'demo'\n"
            (repo / "pyproject.toml").write_bytes(bad)
            restore, notes = ms.inject_mutmut_config(repo, {"only_mutate": ["a.py"]})
            self.assertIsNone(restore)
            self.assertTrue(any("degraded" in n or "validation" in n for n in notes))
            self.assertEqual((repo / "pyproject.toml").read_bytes(), bad)


class MutationLlmMutantsTest(unittest.TestCase):
    def _repo_with_module(self, repo: Path) -> Path:
        pkg = repo / "shared"
        pkg.mkdir(parents=True)
        (pkg / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n\n\ndef cap(v):\n    if v > 10:\n        return 10\n    return v\n",
            encoding="utf-8",
        )
        return pkg / "calc.py"

    def test_apply_and_restore_roundtrip(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            target = self._repo_with_module(repo)
            entry = {"file": "shared/calc.py", "old": "a + b", "new": "a - b"}
            reason, original = ms.apply_llm_mutant(repo, entry)
            self.assertIsNone(reason)
            self.assertIsNotNone(original)
            self.assertIn("a - b", target.read_text(encoding="utf-8"))
            target.write_bytes(original)
            self.assertIn("a + b", target.read_text(encoding="utf-8"))
            self.assertNotIn("a - b", target.read_text(encoding="utf-8"))
            # restore-by-bytes is safe even when `new` already occurs elsewhere
            dup = repo / "shared" / "dup.py"
            dup.write_text("y = a - b\nz = a + b\n", encoding="utf-8")
            entry2 = {"file": "shared/dup.py", "old": "z = a + b", "new": "z = a - b"}
            reason2, original2 = ms.apply_llm_mutant(repo, entry2)
            self.assertIsNone(reason2)
            self.assertEqual(dup.read_text(encoding="utf-8").count("a - b"), 2)
            dup.write_bytes(original2)
            self.assertEqual(dup.read_text(encoding="utf-8"), "y = a - b\nz = a + b\n")

    def test_apply_rejects_invalid_mutants(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            self._repo_with_module(repo)
            cases = [
                {"file": "../outside.py", "old": "x", "new": "y"},
                {"file": "shared/missing.py", "old": "x", "new": "y"},
                {"file": "shared/calc.py", "old": "", "new": "y"},
            ]
            for entry in cases:
                reason, _original = ms.apply_llm_mutant(repo, entry)
                self.assertIsNotNone(reason, entry)
            # non-unique anchor
            dup = repo / "shared" / "dup.py"
            dup.write_text("f()\nf()\n", encoding="utf-8")
            reason, _ = ms.apply_llm_mutant(repo, {"file": "shared/dup.py", "old": "f()", "new": "g()"})
            self.assertIsNotNone(reason)
            self.assertEqual(dup.read_text(encoding="utf-8"), "f()\nf()\n")
            # candidate that breaks syntax
            entry = {"file": "shared/calc.py", "old": "return a + b", "new": "return a + +"}
            reason, _ = ms.apply_llm_mutant(repo, entry)
            self.assertIsNotNone(reason)
            self.assertIn("a + b", (repo / "shared" / "calc.py").read_text(encoding="utf-8"))

    def test_main_no_tests_smoke(self):
        # Regression guard: main() must actually run (argparse import, report
        # write) and report no_tests for a repo without pytest tests.
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            rc = ms.main(["--repo-root", str(repo), "--artifact-dir", str(repo)])
            self.assertEqual(rc, 0)
            report = json.loads((repo / "mutation.json").read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "no_tests")

    def test_find_or_create_venv_installs_repo_deps(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "requirements.txt").write_text("pyyaml\n", encoding="utf-8")
            (repo / "setup.py").write_text("from setuptools import setup\nsetup(name='demo')\n", encoding="utf-8")
            calls: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.dict(os.environ, {"MUTMUT_VERSION": "3.8.1"}):
                with mock.patch.object(ms, "_run_cmd", side_effect=fake_run):
                    venv_python, notes = ms.find_or_create_venv(repo)
            self.assertTrue(venv_python.replace("\\", "/").endswith(".venv-mutation/bin/python"))
            flat = [x for cmd in calls for x in cmd]
            self.assertIn("mutmut==3.8.1", flat)
            self.assertIn("-r", flat)
            self.assertIn("-e", flat)

    def test_run_llm_mutants_counts_and_baseline_gate(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            self._repo_with_module(repo)
            mutants = [
                {"file": "shared/calc.py", "old": "a + b", "new": "a - b"},  # killed (pytest fails)
                {"file": "shared/calc.py", "old": "v > 10", "new": "v >= 10"},  # survives
                {"file": "shared/calc.py", "old": "return v", "new": "ret v"},  # invalid
            ]
            real_run = ms._run_cmd

            def fake_run(cmd, **kwargs):
                # Decide by the on-disk mutated content, exactly like real pytest
                cwd = Path(kwargs.get("cwd") or ".")
                module = cwd / "shared" / "calc.py"
                if kwargs.get("timeout_s") == 30:
                    return subprocess.CompletedProcess(cmd, 0, "", "")  # baseline passes
                try:
                    text = module.read_text(encoding="utf-8")
                except OSError:
                    return subprocess.CompletedProcess(cmd, 1, "", "")
                if "a - b" in text:
                    return subprocess.CompletedProcess(cmd, 1, "", "")  # mutant detected
                return subprocess.CompletedProcess(cmd, 0, "", "")  # mutant survived

            with mock.patch.object(ms, "_run_cmd", side_effect=fake_run):
                summary = ms.run_llm_mutants(
                    "python", repo, mutants, per_mutant_timeout_s=60, baseline_timeout_s=30, max_exec=5
                )
            self.assertEqual(summary["killed"], 1)
            self.assertEqual(summary["survived"], 1)
            self.assertEqual(summary["invalid"], 1)
            self.assertEqual(summary["executed"], 2)
            self.assertFalse(summary["baseline_failed"])
            # timeout counts as killed
            def timeout_run(cmd, **kwargs):
                if kwargs.get("timeout_s") == 60:
                    raise subprocess.TimeoutExpired(cmd, 60)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(ms, "_run_cmd", side_effect=timeout_run):
                summary = ms.run_llm_mutants(
                    "python", repo, mutants[:1], per_mutant_timeout_s=60, baseline_timeout_s=30, max_exec=5
                )
            self.assertEqual(summary["killed"], 1)
            # baseline failure short-circuits
            def failing_baseline(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 1, "", "")

            with mock.patch.object(ms, "_run_cmd", side_effect=failing_baseline):
                summary = ms.run_llm_mutants(
                    "python", repo, mutants, per_mutant_timeout_s=60, baseline_timeout_s=30, max_exec=5
                )
            self.assertTrue(summary["baseline_failed"])
            self.assertEqual(summary["executed"], 0)
            # file restored to original after everything
            self.assertIn("a + b", (repo / "shared" / "calc.py").read_text(encoding="utf-8"))
            # baseline timeout skips the stage without crashing
            def baseline_timeout(cmd, **kwargs):
                if "-x" in cmd:
                    raise subprocess.TimeoutExpired(cmd, 30)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(ms, "_run_cmd", side_effect=baseline_timeout):
                summary = ms.run_llm_mutants(
                    "python", repo, mutants, per_mutant_timeout_s=60, baseline_timeout_s=30, max_exec=5
                )
            self.assertTrue(summary["baseline_timeout"])
            self.assertEqual(summary["executed"], 0)

    def test_run_llm_mutants_respects_max_exec(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "shared").mkdir()
            (repo / "shared" / "calc.py").write_text(
                "def cap(v):\n    if v > 10:\n        return 10\n    return v\n",
                encoding="utf-8",
            )
            mutants = [
                {"file": "shared/calc.py", "old": "v > 10", "new": "v >= 10"},
                {"file": "shared/calc.py", "old": "return 10", "new": "return 11"},
            ]

            def fake_run(cmd, **kwargs):
                # mutant pytest runs pass -> survived (rc 0); baseline passes
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(ms, "_run_cmd", side_effect=fake_run):
                summary = ms.run_llm_mutants(
                    "python", repo, mutants, per_mutant_timeout_s=60, baseline_timeout_s=30, max_exec=1
                )
            self.assertEqual(summary["executed"], 1)
            self.assertEqual(summary["survived"], 1)
            self.assertEqual(summary["skipped_budget"], 1)
            self.assertEqual(summary["killed"], 0)

    def test_render_separates_llm_counts_from_mutmut_score(self):
        import mutation_score as ms

        report = {
            "status": "ok",
            "score": 75.0,
            "engine_version": "3.8.1",
            "counters": {"killed": 3, "survived": 1, "total": 4},
            "llm_mutants": {"generated": 2, "killed": 1, "survived": 1, "invalid": 0},
            "survivors": [{"key": "k1", "path": "a.py", "diff": "--- a/a.py\n+ x"}],
            "triage": [{"key": "k1", "label": "actionable", "reason": "assert missing on cap"}],
            "degraded": [],
        }
        # score must come only from counters, never from llm_mutants
        self.assertEqual(report["score"], ms.compute_score(report["counters"]))
        md = ms.render_mutation_section(report)
        self.assertIn("score 75.0%", md)
        self.assertIn("LLM mutants: 1 killed / 1 survived / 0 invalid (0 skipped, of 2)", md)
        self.assertIn("a.py", md)
        self.assertIn("actionable", md)

    def test_render_statuses_and_sanitization(self):
        import mutation_score as ms

        self.assertIn("no pytest", ms.render_mutation_section({"status": "no_tests"}))
        self.assertIn("no mutable Python modules", ms.render_mutation_section({"status": "no_mutants"}))
        self.assertIn("stage failed", ms.render_mutation_section({"status": "error", "error": "boom"}))
        self.assertEqual(ms.render_mutation_section({"status": "disabled"}), "")
        partial = {
            "status": "ok",
            "score": 40.0,
            "interrupted_by_budget": True,
            "partial_score": 66.7,
            "counters": {"total": 10, "killed": 4},
            "status_counts": {"killed": 4, "survived": 1, "timeout": 1},
        }
        md = ms.render_mutation_section(partial)
        self.assertIn("partial (6/10 checked", md)
        self.assertIn("66.7%", md)
        # @handles neutralized and long reasons capped
        self.assertEqual(ms.sanitize_llm_line("ping @alice now"), "ping `@alice` now")
        long = ms.sanitize_llm_line("x" * 400)
        self.assertLessEqual(len(long), 300)
        self.assertTrue(long.endswith("…"))


class MutationTargetConfigTest(unittest.TestCase):
    def test_mutation_section_exported_to_env(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "demo.yaml"
            path.write_text(
                """
id: demo
github: WiredMind2/demo
engine: atheris
mutation:
  enabled: true
  seconds: 120
  llm_mutants: true
  gate: true
""".lstrip(),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"CLUSTERFUZZ_TARGETS_DIR": td}):
                cfg = load_target_config.find_target(github_repo="WiredMind2/demo")
            self.assertIsNotNone(cfg)
            assert cfg is not None
            env = load_target_config.apply_target_to_environ(cfg, {})
            self.assertEqual(env.get("MUTATION_PR_ENABLED"), "1")
            self.assertEqual(env.get("MUTATION_PR_SECONDS"), "120")
            self.assertEqual(env.get("MUTATION_LLM_MUTANTS"), "1")
            self.assertEqual(env.get("MUTATION_HARNESS_EVIDENCE"), "1")

    def test_mutation_disabled_and_absent(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "demo.yaml"
            path.write_text("id: demo\ngithub: WiredMind2/demo\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"CLUSTERFUZZ_TARGETS_DIR": td}):
                cfg = load_target_config.find_target(github_repo="WiredMind2/demo")
            env = load_target_config.apply_target_to_environ(cfg or {}, {})
            self.assertNotIn("MUTATION_PR_ENABLED", env)
            path.write_text("id: demo\ngithub: WiredMind2/demo\nmutation:\n  enabled: false\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"CLUSTERFUZZ_TARGETS_DIR": td}):
                cfg = load_target_config.find_target(github_repo="WiredMind2/demo")
            env = load_target_config.apply_target_to_environ(cfg or {}, {})
            self.assertEqual(env.get("MUTATION_PR_ENABLED"), "0")


class PublishMutationSectionTest(unittest.TestCase):
    def test_augment_includes_mutation_between_inferred_and_setup(self):
        base = "ClusterFuzz local review"
        body = publish_findings.augment_review_body(
            base,
            review={"status": "ok", "findings": []},
            setup_note="Setup note here.",
            mutation_md="## Mutation\n\n**Mutation score 80.0%**",
        )
        inferred = body.index("## Inferred")
        mutation = body.index("## Mutation")
        setup = body.index("Setup note here.")
        self.assertLess(inferred, mutation)
        self.assertLess(mutation, setup)

    def test_augment_without_mutation_keeps_prior_shape(self):
        body = publish_findings.augment_review_body(
            "b", review={"status": "ok", "findings": []}
        )
        self.assertNotIn("## Mutation", body)


class LlmMutantGenerateTest(unittest.TestCase):
    DIFF = """diff --git a/shared/calc.py b/shared/calc.py
--- a/shared/calc.py
+++ b/shared/calc.py
@@ -1,3 +1,4 @@
 def add(a, b):
+    a = int(a)
     return a + b
"""

    def test_changed_python_from_diff(self):
        import llm_mutant_generate as gen

        changed = gen.changed_python_from_diff(self.DIFF)
        self.assertEqual([p for p, _ in changed], ["shared/calc.py"])
        self.assertEqual(changed[0][1], {2})

    def test_select_expressions_prefers_changed_lines(self):
        import llm_mutant_generate as gen

        src = "def add(a, b):\n    return a + b\n"
        exprs = gen.select_expressions(src, {2}, cap=5)
        self.assertIn("a + b", exprs)

    def test_parse_placeholder_reply(self):
        import llm_mutant_generate as gen

        self.assertEqual(
            gen.parse_placeholder_reply('{"PLACEHOLDER_1": ["a - b"]}', ["PLACEHOLDER_1"]),
            {"PLACEHOLDER_1": ["a - b"]},
        )
        self.assertEqual(gen.parse_placeholder_reply("no json here", ["PLACEHOLDER_1"]), {})
        # fenced JSON
        self.assertEqual(
            gen.parse_placeholder_reply('```json\n{"PLACEHOLDER_1": ["x"]}\n```', ["PLACEHOLDER_1"]),
            {"PLACEHOLDER_1": ["x"]},
        )

    def test_generate_for_file_validates_candidates(self):
        import llm_mutant_generate as gen

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "shared").mkdir()
            (repo / "shared" / "calc.py").write_text(
                "def add(a, b):\n    return a + b\n", encoding="utf-8"
            )
            reply = json.dumps({"PLACEHOLDER_1": ["a - b", "a + +"]})
            with mock.patch.object(gen, "chat", return_value=reply):
                mutants, notes = gen.generate_for_file(
                    repo,
                    "shared/calc.py",
                    {2},
                    provider_label_text="LLM",
                    max_expr=3,
                    max_mutants_per_file=5,
                )
            self.assertEqual(mutants, [{"file": "shared/calc.py", "old": "a + b", "new": "a - b"}])
            self.assertEqual(len(notes), 1)  # the non-parsing candidate is rejected

    def test_main_disabled_or_missing_diff(self):
        import llm_mutant_generate as gen

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "llm_mutants.json"
            with mock.patch.dict(os.environ, {"LLM_MUTANT_GEN_ENABLED": "0"}):
                rc = gen.main(["--repo-root", td, "--out", str(out)])
            self.assertEqual(rc, 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["mutants"], [])
            self.assertFalse(data["enabled"])
            out.unlink()
            rc = gen.main(["--repo-root", td, "--out", str(out)])
            self.assertEqual(rc, 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["mutants"], [])


class LlmMutantTriageTest(unittest.TestCase):
    def test_classify_survivor(self):
        import llm_mutant_triage as tri

        verdict = tri.classify_survivor('{"label": "actionable", "reason": "no assert on cap"}')
        self.assertEqual(verdict, {"label": "actionable", "reason": "no assert on cap"})
        fallback = tri.classify_survivor("I think this is likely-equivalent because both branches return")
        self.assertEqual(fallback["label"], "likely-equivalent")
        self.assertEqual(
            tri.classify_survivor("garbage"), {"label": "unclassified", "reason": "model reply not understood"}
        )

    def test_main_skips_and_fails_open(self):
        import llm_mutant_triage as tri

        with tempfile.TemporaryDirectory() as td:
            artifact = Path(td)
            report = artifact / "mutation.json"
            report.write_text(json.dumps({"status": "ok", "survivors": []}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"ARTIFACT_DIR": str(artifact)}):
                self.assertEqual(tri.main([]), 0)
            self.assertFalse((artifact / "mutation_triage.md").is_file())
            # disabled
            report.write_text(
                json.dumps({"status": "ok", "survivors": [{"key": "k"}]}), encoding="utf-8"
            )
            with mock.patch.dict(
                os.environ, {"ARTIFACT_DIR": str(artifact), "LLM_MUTANT_TRIAGE_ENABLED": "0"}
            ):
                self.assertEqual(tri.main([]), 0)
            self.assertFalse((artifact / "mutation_triage.md").is_file())
            # provider failure -> fail-open, unclassified
            with mock.patch.dict(os.environ, {"ARTIFACT_DIR": str(artifact)}):
                with mock.patch.object(
                    tri,
                    "resolve_config",
                    side_effect=ValueError("no provider"),
                ):
                    self.assertEqual(tri.main([]), 0)
                self.assertIn("No survivors", (artifact / "mutation_triage.md").read_text(encoding="utf-8"))
                data = json.loads(report.read_text(encoding="utf-8"))
                self.assertNotIn("triage", data)

    def test_triage_updates_report(self):
        import llm_mutant_triage as tri

        with tempfile.TemporaryDirectory() as td:
            artifact = Path(td)
            report = artifact / "mutation.json"
            report.write_text(
                json.dumps(
                    {"status": "ok", "survivors": [{"key": "k1", "diff": "- a + b\n+ a - b"}]}
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"ARTIFACT_DIR": str(artifact)}):
                with mock.patch.object(
                    tri, "chat", return_value='{"label": "actionable", "reason": "weak assert"}'
                ):
                    self.assertEqual(tri.main([]), 0)
            data = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(data["triage"][0]["label"], "actionable")
            self.assertIn("actionable", (artifact / "mutation_triage.md").read_text(encoding="utf-8"))


class MutationWorkerTest(unittest.TestCase):
    def _targets_dir(self, td: Path) -> None:
        (Path(td) / "on.yaml").write_text(
            "id: on\ngithub: WiredMind2/On\nmutation:\n  nightly: true\n", encoding="utf-8"
        )
        (Path(td) / "off.yaml").write_text(
            "id: off\ngithub: WiredMind2/Off\nmutation:\n  nightly: false\n", encoding="utf-8"
        )
        (Path(td) / "_example.yaml").write_text("id: x\ngithub: WiredMind2/X\n", encoding="utf-8")

    def test_nightly_repos_filters_by_flag(self):
        import mutation_worker as mw

        with tempfile.TemporaryDirectory() as td:
            self._targets_dir(Path(td))
            with mock.patch.dict(os.environ, {"CLUSTERFUZZ_TARGETS_DIR": td}):
                repos = mw.nightly_repos()
        self.assertEqual([r["repo"] for r in repos], ["WiredMind2/On"])

    def test_enqueue_nightly_dedupes_on_interval_and_pending(self):
        import mutation_worker as mw

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            envs = {
                "MUTATION_QUEUE_DIR": str(root / "queue"),
                "CLUSTERFUZZ_TARGETS_DIR": td,
            }
            self._targets_dir(root)
            with mock.patch.dict(os.environ, envs), mock.patch.object(
                mw, "remote_head_sha", return_value="fedcba0987654321"
            ):
                self.assertEqual(mw.enqueue_nightly(), 1)
                jobs = list((root / "queue").glob("job-*.json"))
                self.assertEqual(len(jobs), 1)
                # inside the interval -> nothing new
                self.assertEqual(mw.enqueue_nightly(), 0)
                # after the interval, but a job is already pending -> nothing
                state = mw.load_schedule_state()
                state["last_full"]["wiredmind2/on"] = 0
                mw.save_schedule_state(state)
                self.assertEqual(mw.enqueue_nightly(), 0)
                self.assertEqual(len(list((root / "queue").glob("job-*.json"))), 1)
                # past the interval with no pending job -> enqueues again
                for job in (root / "queue").glob("job-*.json"):
                    job.unlink()
                self.assertEqual(mw.enqueue_nightly(), 1)
            final_jobs = list((root / "queue").glob("job-*.json"))
            self.assertEqual(len(final_jobs), 1)
            data = json.loads(final_jobs[0].read_text(encoding="utf-8"))
            self.assertEqual(data["kind"], "mutation")
            self.assertEqual(data["repo"], "WiredMind2/On")

    def test_claim_and_finish(self):
        import mutation_worker as mw

        with tempfile.TemporaryDirectory() as td:
            job = Path(td) / "job-1.json"
            job.write_text("{}", encoding="utf-8")
            running = mw.claim_job(job)
            self.assertIsNotNone(running)
            self.assertFalse(job.exists())
            mw.finish_job(running, True)
            self.assertTrue((Path(td) / "job-1.json.done").is_file())
            job2 = Path(td) / "job-2.json"
            job2.write_text("{}", encoding="utf-8")
            running2 = mw.claim_job(job2)
            mw.finish_job(running2, False)
            self.assertTrue((Path(td) / "job-2.json.failed").is_file())

    def test_clone_or_update_paths(self):
        import mutation_worker as mw

        calls: list[list[str]] = []

        def fake_git(args, token="", check=True):
            calls.append(args)
            if args[-1] == "HEAD":
                return subprocess.CompletedProcess(args, 0, "abc123\n", "")
            return subprocess.CompletedProcess(args, 0, "", "")

        with tempfile.TemporaryDirectory() as td:
            checkout = Path(td) / "checkout"
            with mock.patch.object(mw, "_git", side_effect=fake_git):
                sha = mw.clone_or_update("WiredMind2/On", checkout, "", "")
            self.assertEqual(sha, "abc123")
            self.assertIn("clone", calls[0])
            # existing checkout -> fetch/reset/clean, preserving mutants/
            calls.clear()
            (checkout / ".git").mkdir(parents=True, exist_ok=True)
            with mock.patch.object(mw, "_git", side_effect=fake_git):
                mw.clone_or_update("WiredMind2/On", checkout, "", "")
            flat = [x for cmd in calls for x in cmd]
            self.assertIn("fetch", flat)
            self.assertIn("--hard", flat)
            self.assertIn("-e", flat)
            self.assertIn("mutants", flat)

    def test_process_job_writes_results(self):
        import mutation_score
        import mutation_worker as mw

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            checkout = root / "slug" / "checkout"
            (checkout / ".git").mkdir(parents=True)
            job = root / "job-1.json"
            job.write_text(
                json.dumps({"kind": "mutation", "repo": "WiredMind2/On", "target_id": "on", "scope": "full"}),
                encoding="utf-8",
            )
            captured: dict = {}

            def fake_main(argv):
                out = argv[argv.index("--out") + 1]
                Path(out).write_text(
                    json.dumps({"status": "ok", "score": 91.0, "counters": {"killed": 9, "survived": 1}}),
                    encoding="utf-8",
                )
                captured["argv"] = argv
                return 0

            with mock.patch.object(mw, "clone_or_update", return_value="abc123"), mock.patch.object(
                mw, "find_or_create_venv", return_value=("python", [])
            ), mock.patch.object(mutation_score, "main", side_effect=fake_main), mock.patch.dict(
                os.environ,
                {
                    "MUTATION_WORK_DIR": str(root / "work"),
                    "MUTATION_RESULTS_DIR": str(root / "results"),
                },
            ):
                self.assertTrue(mw.process_job(job))
            self.assertIn("--full", captured["argv"])
            latest = json.loads((root / "results" / "on" / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(latest["repo"], "WiredMind2/On")
            self.assertEqual(latest["sha"], "abc123")
            self.assertEqual(latest["score"], 91.0)
            history = (root / "results" / "on" / "history.jsonl").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(history), 1)
            self.assertEqual(json.loads(history[0])["score"], 91.0)


class MutationQuickPhaseTest(unittest.TestCase):
    """US-007: quick phase — pre-check parse, labels, per-SHA cache."""

    def test_parse_collected_count(self):
        import mutation_score as ms

        self.assertEqual(ms.parse_collected_count("1761/1805 tests collected (44 deselected)"), 1761)
        self.assertEqual(ms.parse_collected_count("4 tests collected in 0.01s"), 4)
        self.assertEqual(ms.parse_collected_count("collected 12 items"), 12)
        self.assertEqual(ms.parse_collected_count("no tests collected"), 0)
        self.assertIsNone(ms.parse_collected_count("INTERNALERROR> boom"))

    def test_render_quick_and_cached_labels(self):
        import mutation_score as ms

        base = {
            "status": "ok",
            "score": 75.0,
            "counters": {"killed": 3, "survived": 1, "total": 4},
            "survivors": [],
            "degraded": [],
        }
        quick = ms.render_mutation_section({**base, "phase": "quick"})
        self.assertIn("Mutation (quick pass)", quick)
        self.assertNotIn("full baseline", quick)
        nightly = ms.render_mutation_section({**base, "phase": "nightly"})
        self.assertIn("Mutation (full baseline)", nightly)
        cached = ms.render_mutation_section(
            {**base, "phase": "quick", "cached": True, "cached_at": 1795800000}
        )
        self.assertIn("Cached result from 2026-11-27 17:20 UTC", cached)
        self.assertIn("same commit", cached.lower())

    def test_main_cache_hit_skips_all_work(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            cache_dir = Path(td) / "cache" / "demo"
            cache_dir.mkdir(parents=True)
            sha = "abc123def4567890"
            cache_name = f"{sha}-nobase-120-v381-nollm.json"
            (cache_dir / cache_name).write_text(
                json.dumps({"status": "ok", "score": 80.0, "finished_at": 1795800000}),
                encoding="utf-8",
            )
            out = Path(td) / "mutation.json"
            sentinel = mock.MagicMock(side_effect=AssertionError("venv must not be touched on cache hit"))

            with mock.patch.object(ms, "find_or_create_venv", sentinel):
                rc = ms.main(
                    [
                        "--repo-root",
                        str(repo),
                        "--artifact-dir",
                        str(td),
                        "--phase",
                        "quick",
                        "--cache-dir",
                        str(Path(td) / "cache" / "demo"),
                        "--head-sha",
                        sha,
                    ]
                )
            self.assertEqual(rc, 0)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertTrue(report["cached"])
            self.assertEqual(report["score"], 80.0)
            sentinel.assert_not_called()

    def test_main_no_tests_not_cached(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()  # no tests dir -> no_tests; but cache only written on ok
            cache_dir = Path(td) / "cache" / "demo"
            rc = ms.main(
                [
                    "--repo-root",
                    str(repo),
                    "--artifact-dir",
                    str(td),
                    "--phase",
                    "quick",
                    "--cache-dir",
                    str(cache_dir),
                    "--head-sha",
                    "abc123def4567890",
                ]
            )
            self.assertEqual(rc, 0)
            report = json.loads((Path(td) / "mutation.json").read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "no_tests")
            self.assertEqual(report["phase"], "quick")
            # no_tests is not cached (cache is for completed quick runs only)
            self.assertEqual(list(cache_dir.glob("*.json")), [])

    def test_main_ok_quick_run_writes_cache_and_pointer(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            (repo / "tests").mkdir(parents=True)
            (repo / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
            cache_dir = Path(td) / "cache" / "demo"

            def fake_run(cmd, **kwargs):
                if "--co" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "3 tests collected in 0.01s", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(ms, "_run_cmd", side_effect=fake_run), mock.patch.object(
                ms, "find_or_create_venv", return_value=("python3", [])
            ), mock.patch.object(ms, "check_mutmut_version", return_value="3.8.1"), mock.patch.object(
                ms,
                "run_mutmut",
                return_value={"interrupted_by_budget": False, "rc": 0, "stdout_tail": ""},
            ), mock.patch.object(
                ms,
                "collect_results",
                return_value=(
                    {"killed": 2, "survived": 1, "total": 3},
                    {"killed": 2, "survived": 1},
                    [],
                    [],
                ),
            ):
                rc = ms.main(
                    [
                        "--repo-root",
                        str(repo),
                        "--artifact-dir",
                        str(td),
                        "--phase",
                        "quick",
                        "--cache-dir",
                        str(cache_dir),
                        "--head-sha",
                        "abc123def4567890",
                        "--base-sha",
                        "def456abc1230000",
                    ]
                )
            self.assertEqual(rc, 0)
            report = json.loads((Path(td) / "mutation.json").read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "ok")
            self.assertEqual(report["phase"], "quick")
            cache_files = list(cache_dir.glob("*.json"))
            self.assertEqual(len(cache_files), 1)
            # key includes base sha + budget + engine + llm flag
            name = cache_files[0].name
            self.assertIn("abc123def4567890-def456abc123-120-v381-nollm", name)
            self.assertTrue((Path(td) / "mutation_cache_path.txt").is_file())
            # second run with the same key: cache hit, no venv/mutmut work
            sentinel = mock.MagicMock(side_effect=AssertionError("cache hit must not touch venv"))

            with mock.patch.object(ms, "_run_cmd", sentinel), mock.patch.object(
                ms, "find_or_create_venv", sentinel
            ):
                rc = ms.main(
                    [
                        "--repo-root",
                        str(repo),
                        "--artifact-dir",
                        str(td),
                        "--phase",
                        "quick",
                        "--cache-dir",
                        str(cache_dir),
                        "--head-sha",
                        "abc123def4567890",
                        "--base-sha",
                        "def456abc1230000",
                    ]
                )
            self.assertEqual(rc, 0)
            cached_report = json.loads((Path(td) / "mutation.json").read_text(encoding="utf-8"))
            self.assertTrue(cached_report["cached"])
            self.assertIn("cached_at_iso", cached_report)
            sentinel.assert_not_called()

    def test_main_collect_failed_via_precheck_exit_code(self):
        import mutation_score as ms

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            (repo / "tests").mkdir(parents=True)
            (repo / "tests" / "test_broken.py").write_text("import nonexistent_module_xyz\n", encoding="utf-8")

            def fake_run(cmd, **kwargs):
                if "--version" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "mutmut, version 3.8.1", "")
                if "--co" in cmd:
                    # pytest exit 2: interrupted by collection errors
                    return subprocess.CompletedProcess(cmd, 2, "ERROR collecting tests/test_broken.py", "")
                raise AssertionError(f"unexpected call after failed pre-check: {cmd}")

            with mock.patch.object(ms, "_run_cmd", side_effect=fake_run), mock.patch.object(
                ms, "find_or_create_venv", return_value=("python3", [])
            ):
                rc = ms.main(
                    [
                        "--repo-root",
                        str(repo),
                        "--artifact-dir",
                        str(td),
                        "--phase",
                        "quick",
                    ]
                )
            self.assertEqual(rc, 0)
            report = json.loads((Path(td) / "mutation.json").read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "collect_failed")
            self.assertIn("exit 2", report["error"])

    def test_render_collect_failed(self):
        import mutation_score as ms

        md = ms.render_mutation_section(
            {"status": "collect_failed", "phase": "quick", "error": "pytest pre-check failed (exit 2)", "degraded": ["tail here"]}
        )
        self.assertIn("Mutation testing skipped", md)
        self.assertIn("exit 2", md)


class MutationWorkerSkipTest(unittest.TestCase):
    """US-008/US-009: unchanged-SHA skip and the manual full-run trigger."""

    def _env(self, root: Path) -> dict:
        return {
            "MUTATION_QUEUE_DIR": str(root / "queue"),
            "MUTATION_RESULTS_DIR": str(root / "results"),
            "CLUSTERFUZZ_TARGETS_DIR": str(root / "targets"),
        }

    def _setup(self, root: Path, *, latest: dict | None) -> None:
        tdir = root / "targets"
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "on.yaml").write_text(
            "id: on\ngithub: WiredMind2/On\nmutation:\n  nightly: true\n", encoding="utf-8"
        )
        if latest is not None:
            rdir = root / "results" / "on"
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / "latest.json").write_text(json.dumps(latest), encoding="utf-8")

    def test_unchanged_sha_skips(self):
        import mutation_worker as mw

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._setup(root, latest={"sha": "abc123", "status": "ok"})
            with mock.patch.dict(os.environ, self._env(root)), mock.patch.object(
                mw, "remote_head_sha", return_value="abc123"
            ):
                self.assertEqual(mw.enqueue_nightly(), 0)
            self.assertEqual(list((root / "queue").glob("job-*.json")), [])

    def test_unchanged_sha_with_budget_interrupted_resumes(self):
        import mutation_worker as mw

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._setup(root, latest={"sha": "abc123", "status": "budget_interrupted"})
            with mock.patch.dict(os.environ, self._env(root)), mock.patch.object(
                mw, "remote_head_sha", return_value="abc123"
            ):
                self.assertEqual(mw.enqueue_nightly(), 1)

    def test_changed_sha_enqueues_and_error_status_retries(self):
        import mutation_worker as mw

        # same sha + error status -> RETRY at the normal interval (error can be
        # transient infra: pip/network); only final verdicts skip
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._setup(root, latest={"sha": "abc123", "status": "error"})
            with mock.patch.dict(os.environ, self._env(root)), mock.patch.object(
                mw, "remote_head_sha", return_value="abc123"
            ):
                self.assertEqual(mw.enqueue_nightly(), 1)
        # changed sha -> enqueue regardless
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._setup(root, latest={"sha": "abc123", "status": "error"})
            with mock.patch.dict(os.environ, self._env(root)), mock.patch.object(
                mw, "remote_head_sha", return_value="def456"
            ):
                self.assertEqual(mw.enqueue_nightly(), 1)

    def test_partial_ok_run_resumes_on_unchanged_sha(self):
        import mutation_worker as mw

        # A budget-interrupted run is saved as ok + interrupted_by_budget:
        # it must resume, not be treated as a finished verdict.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._setup(
                root, latest={"sha": "abc123", "status": "ok", "interrupted_by_budget": True}
            )
            with mock.patch.dict(os.environ, self._env(root)), mock.patch.object(
                mw, "remote_head_sha", return_value="abc123"
            ):
                self.assertEqual(mw.enqueue_nightly(), 1)

    def test_finished_verdicts_skip_on_unchanged_sha(self):
        import mutation_worker as mw

        for status in ("ok", "no_tests", "no_mutants", "collect_failed", "baseline_failed"):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                self._setup(root, latest={"sha": "abc123", "status": status})
                with mock.patch.dict(os.environ, self._env(root)), mock.patch.object(
                    mw, "remote_head_sha", return_value="abc123"
                ):
                    self.assertEqual(mw.enqueue_nightly(), 0, status)

    def test_lsremote_backoff_is_silent_within_the_hour(self):
        import mutation_worker as mw

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._setup(root, latest=None)
            envs = self._env(root)
            with mock.patch.dict(os.environ, envs), mock.patch.object(
                mw, "remote_head_sha", return_value=None
            ) as ls:
                self.assertEqual(mw.enqueue_nightly(), 0)
                self.assertEqual(ls.call_count, 1)
                # within the backoff window: no second ls-remote call at all
                self.assertEqual(mw.enqueue_nightly(), 0)
                self.assertEqual(ls.call_count, 1)

    def test_lsremote_failure_skips_cycle(self):
        import mutation_worker as mw

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._setup(root, latest=None)
            with mock.patch.dict(os.environ, self._env(root)), mock.patch.object(
                mw, "remote_head_sha", return_value=None
            ):
                self.assertEqual(mw.enqueue_nightly(), 0)
            self.assertEqual(list((root / "queue").glob("job-*.json")), [])

    def test_no_previous_result_enqueues(self):
        import mutation_worker as mw

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._setup(root, latest=None)
            with mock.patch.dict(os.environ, self._env(root)), mock.patch.object(
                mw, "remote_head_sha", return_value="abc123"
            ):
                self.assertEqual(mw.enqueue_nightly(), 1)

    def test_enqueue_full_cli(self):
        import mutation_worker as mw

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            envs = self._env(root)
            envs["MUTATION_NIGHTLY"] = "0"  # scheduler off; CLI must still work
            with mock.patch.dict(os.environ, envs):
                rc = mw.main(["--enqueue-full", "WiredMind2/On"])
            self.assertEqual(rc, 0)
            jobs = list((root / "queue").glob("job-*-forced.json"))
            self.assertEqual(len(jobs), 1)
            job = json.loads(jobs[0].read_text(encoding="utf-8"))
            self.assertTrue(job["force"])
            self.assertEqual(job["repo"], "WiredMind2/On")
            self.assertEqual(job["scope"], "full")


class MutationSlashCommandTest(unittest.TestCase):
    """US-010: /cf-mutation-full on issues/PRs -> forced mutation job."""

    def _payload(
        self,
        *,
        body="/cf-mutation-full",
        user="william",
        number=7,
        is_pr=True,
        action="created",
        repo="WiredMind2/demo",
        installation_id=5,
    ):
        return {
            "action": action,
            "repository": {"full_name": repo},
            "installation": {"id": installation_id},
            "issue": {"number": number, "pull_request": {"url": "x"} if is_pr else None},
            "comment": {"user": {"login": user}, "body": body},
        }

    def _env(self, td):
        return {
            "MUTATION_QUEUE_DIR": str(Path(td) / "mq"),
            "GITHUB_APP_DENY_LIST": str(Path(td) / "deny.txt"),
        }

    def test_command_enqueues_forced_job_and_acks(self):
        with tempfile.TemporaryDirectory() as td:
            comments: list[tuple] = []
            acked = threading.Event()

            def fake_post(repo, num, body, tok):
                comments.append((repo, num, body))
                acked.set()

            with mock.patch.dict(os.environ, self._env(td)):
                with mock.patch.object(
                    github_app_server, "installation_token", return_value="tok"
                ), mock.patch.object(
                    github_app_server, "commenter_has_write", return_value=True
                ), mock.patch.object(github_app_server, "post_issue_comment", side_effect=fake_post):
                    code, msg = github_app_server.handle_issue_comment(self._payload())
                    # the ack posts from a daemon thread: wait INSIDE the patch
                    self.assertTrue(acked.wait(timeout=5), "ack must arrive (daemon thread)")
            self.assertEqual((code, msg), (202, "queued mutation run"))
            jobs = list((Path(td) / "mq").glob("job-*.json"))
            self.assertEqual(len(jobs), 1)
            job = json.loads(jobs[0].read_text(encoding="utf-8"))
            self.assertTrue(job["force"])
            self.assertEqual(job["scope"], "full")
            self.assertEqual(job["repo"], "WiredMind2/demo")
            self.assertEqual(job["trigger"]["user"], "william")
            self.assertEqual(job["trigger"]["pull"], 7)
            self.assertEqual(len(comments), 1)
            self.assertIn("Queued a deep mutation baseline", comments[0][2])
            # command receipts carry their own marker, never the PR-results one
            self.assertIn("cf-mutation-command", comments[0][2])

    def test_unauthorized_rejected_without_job(self):
        with tempfile.TemporaryDirectory() as td:
            comments: list[tuple] = []
            with mock.patch.dict(os.environ, self._env(td)):
                with mock.patch.object(
                    github_app_server, "installation_token", return_value="tok"
                ), mock.patch.object(
                    github_app_server, "commenter_has_write", return_value=False
                ), mock.patch.object(
                    github_app_server,
                    "post_issue_comment",
                    side_effect=lambda repo, num, body, tok: comments.append(body),
                ):
                    code, msg = github_app_server.handle_issue_comment(self._payload())
            self.assertEqual((code, msg), (200, "rejected permissions"))
            self.assertEqual(list((Path(td) / "mq").glob("job-*.json")), [])
            self.assertEqual(len(comments), 1)
            self.assertIn("write access", comments[0])

    def test_permission_lookup_failure_fails_closed_silently(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, self._env(td)):
                with mock.patch.object(
                    github_app_server, "installation_token", return_value="tok"
                ), mock.patch.object(
                    github_app_server, "commenter_has_write", return_value=None
                ), mock.patch.object(
                    github_app_server,
                    "post_issue_comment",
                    side_effect=AssertionError("lookup failures must not comment"),
                ):
                    code, msg = github_app_server.handle_issue_comment(self._payload())
            self.assertEqual((code, msg), (503, "permission lookup failed"))
            self.assertEqual(list((Path(td) / "mq").glob("job-*.json")), [])

    def test_bot_senders_skipped_before_token(self):
        with tempfile.TemporaryDirectory() as td:
            payload = self._payload(user="some-bot[bot]")
            payload["comment"]["user"]["type"] = "Bot"
            with mock.patch.dict(os.environ, self._env(td)):
                with mock.patch.object(
                    github_app_server,
                    "installation_token",
                    side_effect=AssertionError("bots must not mint tokens"),
                ):
                    code, msg = github_app_server.handle_issue_comment(payload)
            self.assertEqual((code, msg), (200, "ignored bot sender"))
            self.assertEqual(list((Path(td) / "mq").glob("job-*.json")), [])

    def test_non_command_comment_ignored_without_token(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, self._env(td)):
                with mock.patch.object(
                    github_app_server,
                    "installation_token",
                    side_effect=AssertionError("token must not be minted for non-commands"),
                ):
                    code, msg = github_app_server.handle_issue_comment(
                        self._payload(body="looks fine to me", action="edited")
                    )
            self.assertEqual((code, msg), (200, "ignored action=edited"))
            # a plain comment without the command is also a no-op
            with mock.patch.dict(os.environ, self._env(td)):
                code, msg = github_app_server.handle_issue_comment(
                    self._payload(body="looks fine to me")
                )
            self.assertEqual((code, msg), (200, "not a command"))
            self.assertEqual(list((Path(td) / "mq").glob("job-*.json")), [])

    def test_command_not_first_token_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, self._env(td)):
                code, msg = github_app_server.handle_issue_comment(
                    self._payload(body="please run /cf-mutation-full")
                )
            self.assertEqual((code, msg), (200, "not a command"))

    def test_duplicate_forced_pending_queue_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            mq = Path(td) / "mq"
            mq.mkdir(parents=True)
            (mq / "job-1.json").write_text(
                json.dumps(
                    {"kind": "mutation", "repo": "WiredMind2/demo", "force": True}
                ),
                encoding="utf-8",
            )
            comments: list[tuple] = []
            with mock.patch.dict(os.environ, self._env(td)):
                with mock.patch.object(
                    github_app_server, "installation_token", return_value="tok"
                ), mock.patch.object(
                    github_app_server, "commenter_has_write", return_value=True
                ), mock.patch.object(
                    github_app_server,
                    "post_issue_comment",
                    side_effect=lambda repo, num, body, tok: comments.append(body),
                ):
                    code, msg = github_app_server.handle_issue_comment(self._payload())
            self.assertEqual((code, msg), (200, "already queued"))
            self.assertEqual(len(list(mq.glob("job-*.json"))), 1)
            self.assertIn("already queued", comments[0])

    def test_non_forced_pending_job_does_not_suppress(self):
        # A nightly (non-forced) job pending for the repo must not swallow a
        # forced request: the scheduler would skip that nightly job on an
        # unchanged SHA, and the user's forced run would never happen.
        with tempfile.TemporaryDirectory() as td:
            mq = Path(td) / "mq"
            mq.mkdir(parents=True)
            (mq / "job-1.json").write_text(
                json.dumps({"kind": "mutation", "repo": "WiredMind2/demo", "force": False}),
                encoding="utf-8",
            )
            acked = threading.Event()
            with mock.patch.dict(os.environ, self._env(td)):
                with mock.patch.object(
                    github_app_server, "installation_token", return_value="tok"
                ), mock.patch.object(
                    github_app_server, "commenter_has_write", return_value=True
                ), mock.patch.object(
                    github_app_server,
                    "post_issue_comment",
                    side_effect=lambda repo, num, body, tok: acked.set(),
                ):
                    code, msg = github_app_server.handle_issue_comment(self._payload())
                    self.assertTrue(acked.wait(timeout=5))
            self.assertEqual((code, msg), (202, "queued mutation run"))
            self.assertEqual(len(list(mq.glob("job-*.json"))), 2)

    def test_deny_list_repo_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            deny = Path(td) / "deny.txt"
            deny.write_text("WiredMind2/Noisy\n", encoding="utf-8")
            envs = self._env(td)
            envs["GITHUB_APP_DENY_LIST"] = str(deny)
            with mock.patch.dict(os.environ, envs):
                with mock.patch.object(
                    github_app_server,
                    "installation_token",
                    side_effect=AssertionError("deny-listed repo must not mint tokens"),
                ):
                    code, msg = github_app_server.handle_issue_comment(
                        self._payload(repo="WiredMind2/Noisy")
                    )
            self.assertEqual((code, msg), (200, "denied"))

    def test_commenter_has_write_unit(self):
        with mock.patch.object(
            github_app_server,
            "github_request",
            return_value={"permission": "admin"},
        ):
            self.assertTrue(
                github_app_server.commenter_has_write("o/r", "u", "tok")
            )
        with mock.patch.object(
            github_app_server,
            "github_request",
            return_value={"permission": "read"},
        ):
            self.assertFalse(github_app_server.commenter_has_write("o/r", "u", "tok"))
        with mock.patch.object(
            github_app_server,
            "github_request",
            side_effect=RuntimeError("boom"),
        ):
            self.assertIsNone(github_app_server.commenter_has_write("o/r", "u", "tok"))


if __name__ == "__main__":
    unittest.main()
