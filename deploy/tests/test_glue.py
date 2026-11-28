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


if __name__ == "__main__":
    unittest.main()
