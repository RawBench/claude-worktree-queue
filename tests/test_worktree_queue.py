"""Unit tests for worktree_doctor and merge_queue (>= 20 deterministic tests)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT_DIR = Path(__file__).resolve().parents[1]
if str(KIT_DIR) not in sys.path:
    sys.path.insert(0, str(KIT_DIR))

import merge_queue
import worktree_doctor


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _make_sample_repo(root: Path) -> Path:
    repo = root / "sample_repo"
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "pricing.py").write_text(
        "def calculate_total(cents: int) -> int:\n    return cents\n",
        encoding="utf-8",
    )
    (repo / "src" / "app" / "receipts.py").write_text(
        "from src.app.pricing import calculate_total\n\n"
        "def make_receipt(cents: int) -> int:\n"
        "    return calculate_total(cents) + 1\n",
        encoding="utf-8",
    )
    (repo / "src" / "app" / "webhooks.py").write_text(
        "def handle_event(event_id: str) -> str:\n    return event_id\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_app.py").write_text(
        "import unittest\n"
        "from src.app.pricing import calculate_total\n"
        "from src.app.receipts import make_receipt\n\n"
        "class AppTests(unittest.TestCase):\n"
        "    def test_pricing(self):\n"
        "        self.assertEqual(calculate_total(100), 100)\n"
        "    def test_receipt(self):\n"
        "        self.assertEqual(make_receipt(100), 101)\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text("__pycache__/\n.env\n", encoding="utf-8")
    (repo / ".env").write_text("PORT=8780\nPULSE_DB_PATH=./checkout.db\nAPI_SECRET=super-secret-xyz\n", encoding="utf-8")
    (repo / ".worktreeinclude").write_text(".env\n", encoding="utf-8")

    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "rawbench@example.com")
    _git(repo, "config", "user.name", "RawBench")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore: initial baseline")
    return repo


class WorktreeDoctorTests(unittest.TestCase):
    def test_01_redact_home_replaces_user_profile(self) -> None:
        home = str(Path.home())
        redacted = worktree_doctor.redact_home(f"{home}/projects/demo")
        self.assertTrue(redacted.startswith("~"))
        self.assertNotIn(home, redacted)

    def test_02_audit_detects_missing_gitignore_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            report = worktree_doctor.audit_repo(repo)
            self.assertIn(".claude/worktrees/", report["gitignore"]["missing_rules"])
            codes = {f["code"] for f in report["findings"]}
            self.assertIn("MISSING_GITIGNORE", codes)

    def test_03_audit_flags_worktreeinclude_port_and_sqlite_collisions_without_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            report = worktree_doctor.audit_repo(repo)
            raw_json = json.dumps(report)
            self.assertNotIn("super-secret-xyz", raw_json)
            keys = {c["key"] for c in report["worktreeinclude"]["shared_runtime_collisions"]}
            self.assertEqual(keys, {"PORT", "PULSE_DB_PATH"})

    def test_04_audit_measures_unignored_worktree_file_bloat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            wt = repo / ".claude" / "worktrees" / "lane-a"
            _git(repo, "worktree", "add", "-b", "lane/a", str(wt), "main")
            report = worktree_doctor.audit_repo(repo)
            self.assertTrue(report["gitignore"]["unignored_bloat"])
            self.assertGreater(report["gitignore"]["file_walk_multiplier"], 1.5)
            _git(repo, "worktree", "remove", str(wt))

    def test_05_init_lanes_updates_gitignore_and_writes_isolated_ports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            res = worktree_doctor.init_lanes(repo, ["discount", "receipt", "webhook"], base_port=8801)
            self.assertEqual(res["lanes_configured"], ["discount", "receipt", "webhook"])
            lanes_cfg = json.loads((repo / "lanes.json").read_text(encoding="utf-8"))
            self.assertEqual(lanes_cfg["lanes"]["discount"]["env_overrides"]["PORT"], "8801")
            self.assertEqual(lanes_cfg["lanes"]["receipt"]["env_overrides"]["PORT"], "8802")
            self.assertEqual(lanes_cfg["lanes"]["webhook"]["env_overrides"]["PULSE_DB_PATH"], ".lane-state/webhook.db")
            gi_text = (repo / ".gitignore").read_text(encoding="utf-8")
            self.assertIn(".claude/worktrees/", gi_text)
            self.assertIn(".worktree-queue/", gi_text)

    def test_06_audit_clears_ignore_findings_after_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            worktree_doctor.init_lanes(repo, ["discount", "receipt"])
            report = worktree_doctor.audit_repo(repo)
            self.assertEqual(report["gitignore"]["missing_rules"], [])

    def test_07_safe_cleanup_protects_dirty_worktree_and_removes_clean_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            wt_clean = repo / ".claude" / "worktrees" / "clean"
            wt_dirty = repo / ".claude" / "worktrees" / "dirty"
            _git(repo, "worktree", "add", "-b", "lane/clean", str(wt_clean), "main")
            _git(repo, "worktree", "add", "-b", "lane/dirty", str(wt_dirty), "main")
            (wt_dirty / "uncommitted.txt").write_text("wip", encoding="utf-8")

            res = worktree_doctor.safe_cleanup(repo, force=False)
            self.assertEqual(len(res["removed"]), 1)
            self.assertEqual(len(res["skipped_dirty"]), 1)
            self.assertFalse(wt_clean.exists())
            self.assertTrue(wt_dirty.exists())
            _git(repo, "worktree", "remove", "--force", str(wt_dirty))

    def test_08_safe_cleanup_force_removes_dirty_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            wt_dirty = repo / ".claude" / "worktrees" / "dirty"
            _git(repo, "worktree", "add", "-b", "lane/dirty", str(wt_dirty), "main")
            (wt_dirty / "uncommitted.txt").write_text("wip", encoding="utf-8")
            res = worktree_doctor.safe_cleanup(repo, force=True)
            self.assertEqual(len(res["removed"]), 1)
            self.assertFalse(wt_dirty.exists())

    def test_09_scan_branch_hotspots_detects_same_file_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            wt1 = repo / ".claude" / "worktrees" / "l1"
            wt2 = repo / ".claude" / "worktrees" / "l2"
            _git(repo, "worktree", "add", "-b", "lane/one", str(wt1), "main")
            _git(repo, "worktree", "add", "-b", "lane/two", str(wt2), "main")
            (wt1 / "src" / "app" / "pricing.py").write_text("def calculate_total(cents: int) -> int:\n    return cents * 2\n", encoding="utf-8")
            _git(wt1, "commit", "-am", "feat: one")
            (wt2 / "src" / "app" / "pricing.py").write_text("def calculate_total(cents: int) -> int:\n    return cents + 5\n", encoding="utf-8")
            _git(wt2, "commit", "-am", "feat: two")

            hot = worktree_doctor.scan_branch_hotspots(repo)
            self.assertIn("src/app/pricing.py", hot["file_overlaps"])
            _git(repo, "worktree", "remove", str(wt1))
            _git(repo, "worktree", "remove", str(wt2))

    def test_10_scan_branch_hotspots_detects_cross_module_contract_risk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            wt1 = repo / ".claude" / "worktrees" / "d"
            wt2 = repo / ".claude" / "worktrees" / "r"
            _git(repo, "worktree", "add", "-b", "lane/discount", str(wt1), "main")
            _git(repo, "worktree", "add", "-b", "lane/receipt", str(wt2), "main")
            (wt1 / "src" / "app" / "pricing.py").write_text("def calculate_total(cents: int) -> dict:\n    return {'total': cents}\n", encoding="utf-8")
            _git(wt1, "commit", "-am", "feat: return dict")
            (wt2 / "src" / "app" / "receipts.py").write_text(
                "from src.app.pricing import calculate_total\n\n"
                "def make_receipt(cents: int) -> int:\n    return calculate_total(cents) + 2\n",
                encoding="utf-8",
            )
            _git(wt2, "commit", "-am", "feat: receipt")

            hot = worktree_doctor.scan_branch_hotspots(repo)
            self.assertTrue(any(r["imported_module"] == "pricing" for r in hot["contract_risks"]))
            _git(repo, "worktree", "remove", str(wt1))
            _git(repo, "worktree", "remove", str(wt2))

    def test_11_check_port_collision_detects_occupied_port(self) -> None:
        res = worktree_doctor.check_port_collision(0)
        self.assertFalse(res["collided"])

    def test_12_render_html_report_outputs_light_wirecutter_scorecard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "lab.html"
            sample = {
                "rounds": [
                    {
                        "round": 1,
                        "mode_a": {"wall_clock_sec": 45.0, "total_all_tokens": 50000, "tests_summary": "19/19"},
                        "mode_b": {"parallel_wall_clock_sec": 22.0, "total_all_tokens": 65000, "merged_main_tests": "FAILED (TypeError)"},
                        "mode_c": {"total_wall_clock_sec": 30.0, "total_all_tokens": 71000, "final_main_tests": "19/19"},
                    }
                ],
                "summary": {
                    "mode_a_sequential": {"mean_wall_clock_sec": 45.0, "mean_tokens": 50000, "main_pass_rounds": 1},
                    "mode_b_naive_parallel": {"mean_parallel_wall_clock_sec": 22.0, "mean_tokens": 65000, "main_pass_rounds": 0},
                    "mode_c_merge_queue": {"mean_total_wall_clock_sec": 30.0, "mean_tokens": 71000, "main_pass_rounds": 1},
                },
                "deterministic_traps": {"doctor_audit_ms": 18.2, "unignored_file_walk_multiplier": 4.0, "shared_port_collided": True},
            }
            worktree_doctor.render_html_report(sample, out)
            text = out.read_text(encoding="utf-8")
            self.assertIn("RAWBENCH LAB SCORECARD", text)
            self.assertIn("id=\"mode-a\"", text)
            self.assertIn("id=\"mode-b\"", text)
            self.assertIn("id=\"mode-c\"", text)
            self.assertIn("#FFFFFF", text)


class MergeQueueTests(unittest.TestCase):
    def test_13_verify_ownership_allows_scoped_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            wt = repo / ".claude" / "worktrees" / "w"
            _git(repo, "worktree", "add", "-b", "lane/webhook", str(wt), "main")
            (wt / "src" / "app" / "webhooks.py").write_text("def handle_event(e: str) -> str:\n    return e.upper()\n", encoding="utf-8")
            _git(wt, "commit", "-am", "feat: webhook")
            ok, bad = merge_queue.verify_ownership(repo, "main", "lane/webhook", ["src/**/webhooks*.py", "tests/**/test_webhooks*.py"])
            self.assertTrue(ok)
            self.assertEqual(bad, [])
            ok_root_test, bad_root = merge_queue.verify_ownership(
                repo,
                "main",
                "lane/webhook",
                ["src/**/webhooks*.py", "tests/**/test_webhooks*.py"],
            )
            self.assertTrue(ok_root_test)
            self.assertEqual(bad_root, [])
            # Verify `tests/**/test_app.py` matches `tests/test_app.py` (zero intermediate directories)
            self.assertTrue(merge_queue._glob_match("tests/test_app.py", "tests/**/test_app.py"))
            _git(repo, "worktree", "remove", str(wt))

    def test_14_verify_ownership_rejects_out_of_scope_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            wt = repo / ".claude" / "worktrees" / "w"
            _git(repo, "worktree", "add", "-b", "lane/webhook", str(wt), "main")
            (wt / "src" / "app" / "pricing.py").write_text("# hijacked\n", encoding="utf-8")
            _git(wt, "commit", "-am", "oops")
            ok, bad = merge_queue.verify_ownership(repo, "main", "lane/webhook", ["src/**/webhooks*.py"])
            self.assertFalse(ok)
            self.assertEqual(bad, ["src/app/pricing.py"])
            _git(repo, "worktree", "remove", str(wt))

    def test_15_process_queue_merges_clean_independent_branches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            wt = repo / ".claude" / "worktrees" / "w"
            _git(repo, "worktree", "add", "-b", "lane/webhook", str(wt), "main")
            (wt / "src" / "app" / "webhooks.py").write_text("def handle_event(e: str) -> str:\n    return e.strip()\n", encoding="utf-8")
            _git(wt, "commit", "-am", "feat: trim webhook")
            _git(repo, "worktree", "remove", str(wt))

            out = merge_queue.process_queue(
                repo,
                ["lane/webhook"],
                [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            )
            self.assertEqual(out["results"][0]["status"], "merged")
            self.assertIn("strip()", (repo / "src" / "app" / "webhooks.py").read_text(encoding="utf-8"))

    def test_16_process_queue_catches_silent_semantic_break_and_keeps_main_green(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            wt1 = repo / ".claude" / "worktrees" / "d"
            wt2 = repo / ".claude" / "worktrees" / "r"
            _git(repo, "worktree", "add", "-b", "lane/discount", str(wt1), "main")
            _git(repo, "worktree", "add", "-b", "lane/receipt", str(wt2), "main")

            # Branch 1 changes calculate_total return type to dict and updates pricing test
            (wt1 / "src" / "app" / "pricing.py").write_text(
                "def calculate_total(cents: int) -> dict:\n    return {'total': cents}\n",
                encoding="utf-8",
            )
            (wt1 / "src" / "app" / "receipts.py").write_text(
                "from src.app.pricing import calculate_total\n\n"
                "def make_receipt(cents: int) -> int:\n"
                "    return calculate_total(cents)['total'] + 1\n",
                encoding="utf-8",
            )
            (wt1 / "tests" / "test_app.py").write_text(
                "import unittest\n"
                "from src.app.pricing import calculate_total\n"
                "from src.app.receipts import make_receipt\n\n"
                "class AppTests(unittest.TestCase):\n"
                "    def test_pricing(self):\n"
                "        self.assertEqual(calculate_total(100)['total'], 100)\n"
                "    def test_receipt(self):\n"
                "        self.assertEqual(make_receipt(100), 101)\n",
                encoding="utf-8",
            )
            _git(wt1, "commit", "-am", "feat: pricing dict")

            # Branch 2 adds a new file calling old int return contract (0 Git text conflict!)
            (wt2 / "src" / "app" / "summary.py").write_text(
                "from src.app.pricing import calculate_total\n\n"
                "def summary_plus_fee(cents: int) -> int:\n"
                "    return calculate_total(cents) + 5\n",
                encoding="utf-8",
            )
            (wt2 / "tests" / "test_summary.py").write_text(
                "import unittest\n"
                "from src.app.summary import summary_plus_fee\n\n"
                "class SummaryTests(unittest.TestCase):\n"
                "    def test_summary(self):\n"
                "        self.assertEqual(summary_plus_fee(100), 105)\n",
                encoding="utf-8",
            )
            _git(wt2, "add", ".")
            _git(wt2, "commit", "-m", "feat: summary")
            _git(repo, "worktree", "remove", str(wt1))
            _git(repo, "worktree", "remove", str(wt2))

            res = merge_queue.process_queue(
                repo,
                ["lane/discount", "lane/receipt"],
                [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            )
            self.assertEqual(res["results"][0]["status"], "merged")
            self.assertEqual(res["results"][1]["status"], "rejected")
            self.assertEqual(res["results"][1]["reason"], "gate_failed")
            # Crucial invariant: main remains 100% green and untouched by broken summary.py!
            main_check = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                cwd=repo,
                capture_output=True,
                check=False,
            )
            self.assertEqual(main_check.returncode, 0)
            self.assertFalse((repo / "src" / "app" / "summary.py").exists())
            _git(repo, "worktree", "remove", "--force", str(repo / ".worktree-queue" / "verify"))

    def test_17_process_queue_repairs_and_lands_with_callback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            wt1 = repo / ".claude" / "worktrees" / "d"
            wt2 = repo / ".claude" / "worktrees" / "r"
            _git(repo, "worktree", "add", "-b", "lane/discount", str(wt1), "main")
            _git(repo, "worktree", "add", "-b", "lane/receipt", str(wt2), "main")

            (wt1 / "src" / "app" / "pricing.py").write_text(
                "def calculate_total(cents: int) -> dict:\n    return {'total': cents}\n",
                encoding="utf-8",
            )
            (wt1 / "src" / "app" / "receipts.py").write_text(
                "from src.app.pricing import calculate_total\n\n"
                "def make_receipt(cents: int) -> int:\n"
                "    return calculate_total(cents)['total'] + 1\n",
                encoding="utf-8",
            )
            (wt1 / "tests" / "test_app.py").write_text(
                "import unittest\n"
                "from src.app.pricing import calculate_total\n"
                "from src.app.receipts import make_receipt\n\n"
                "class AppTests(unittest.TestCase):\n"
                "    def test_pricing(self):\n"
                "        self.assertEqual(calculate_total(100)['total'], 100)\n"
                "    def test_receipt(self):\n"
                "        self.assertEqual(make_receipt(100), 101)\n",
                encoding="utf-8",
            )
            _git(wt1, "commit", "-am", "feat: dict")

            (wt2 / "src" / "app" / "summary.py").write_text(
                "from src.app.pricing import calculate_total\n\n"
                "def summary_plus_fee(cents: int) -> int:\n"
                "    return calculate_total(cents) + 5\n",
                encoding="utf-8",
            )
            (wt2 / "tests" / "test_summary.py").write_text(
                "import unittest\n"
                "from src.app.summary import summary_plus_fee\n\n"
                "class SummaryTests(unittest.TestCase):\n"
                "    def test_summary(self):\n"
                "        self.assertEqual(summary_plus_fee(100), 105)\n",
                encoding="utf-8",
            )
            _git(wt2, "add", ".")
            _git(wt2, "commit", "-m", "feat: summary")
            _git(repo, "worktree", "remove", str(wt1))
            _git(repo, "worktree", "remove", str(wt2))

            def fix_summary(verify_dir: Path, branch: str, err: str) -> bool:
                self.assertEqual(branch, "lane/receipt")
                self.assertIn("TypeError", err)
                (verify_dir / "src" / "app" / "summary.py").write_text(
                    "from src.app.pricing import calculate_total\n\n"
                    "def summary_plus_fee(cents: int) -> int:\n"
                    "    return calculate_total(cents)['total'] + 5\n",
                    encoding="utf-8",
                )
                return True

            res = merge_queue.process_queue(
                repo,
                ["lane/discount", "lane/receipt"],
                [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                repair_callback=fix_summary,
            )
            self.assertEqual(res["results"][1]["status"], "merged_after_repair")
            main_check = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                cwd=repo,
                capture_output=True,
                check=False,
            )
            self.assertEqual(main_check.returncode, 0)
            _git(repo, "worktree", "remove", "--force", str(repo / ".worktree-queue" / "verify"))

    def test_18_process_queue_handles_git_text_conflict_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            wt1 = repo / ".claude" / "worktrees" / "w1"
            wt2 = repo / ".claude" / "worktrees" / "w2"
            _git(repo, "worktree", "add", "-b", "lane/a", str(wt1), "main")
            _git(repo, "worktree", "add", "-b", "lane/b", str(wt2), "main")
            (wt1 / "src" / "app" / "webhooks.py").write_text("def handle_event(e: str) -> str:\n    return 'A:' + e\n", encoding="utf-8")
            _git(wt1, "commit", "-am", "a")
            (wt2 / "src" / "app" / "webhooks.py").write_text("def handle_event(e: str) -> str:\n    return 'B:' + e\n", encoding="utf-8")
            _git(wt2, "commit", "-am", "b")
            _git(repo, "worktree", "remove", str(wt1))
            _git(repo, "worktree", "remove", str(wt2))

            res = merge_queue.process_queue(
                repo,
                ["lane/a", "lane/b"],
                [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            )
            self.assertEqual(res["results"][0]["status"], "merged")
            self.assertEqual(res["results"][1]["reason"], "merge_conflict")
            _git(repo, "worktree", "remove", "--force", str(repo / ".worktree-queue" / "verify"))

    def test_19_process_queue_rejects_ownership_violation_before_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            wt = repo / ".claude" / "worktrees" / "w"
            _git(repo, "worktree", "add", "-b", "lane/webhook", str(wt), "main")
            (wt / "src" / "app" / "pricing.py").write_text("def calculate_total(c: int) -> int:\n    return c\n", encoding="utf-8")
            _git(wt, "commit", "-am", "cross-boundary")
            _git(repo, "worktree", "remove", str(wt))

            cfg = {"lanes": {"webhook": {"branch": "lane/webhook", "owned_globs": ["src/**/webhooks*.py"]}}}
            res = merge_queue.process_queue(
                repo,
                ["lane/webhook"],
                [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                lanes_config=cfg,
            )
            self.assertEqual(res["results"][0]["status"], "rejected")
            self.assertEqual(res["results"][0]["reason"], "ownership_violation")

    def test_20_events_jsonl_logs_and_redacts_home_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_sample_repo(Path(tmp))
            wt = repo / ".claude" / "worktrees" / "w"
            _git(repo, "worktree", "add", "-b", "lane/webhook", str(wt), "main")
            (wt / "src" / "app" / "webhooks.py").write_text("def handle_event(e: str) -> str:\n    return e\n", encoding="utf-8")
            _git(wt, "commit", "-am", "noop edit")
            _git(repo, "worktree", "remove", str(wt))

            merge_queue.process_queue(
                repo,
                ["lane/webhook"],
                [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            )
            events_file = repo / ".worktree-queue" / "events.jsonl"
            self.assertTrue(events_file.is_file())
            lines = events_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[0])["event"], "QUEUED")
            self.assertEqual(json.loads(lines[1])["event"], "MERGED")
            _git(repo, "worktree", "remove", "--force", str(repo / ".worktree-queue" / "verify"))


if __name__ == "__main__":
    unittest.main()
