#!/usr/bin/env python3
"""Sequential verify-and-land merge queue for parallel Claude Code Git worktrees.

Parallel Coding, Sequential Landing:
1. Each agent works in an isolated Git worktree and branch.
2. Every finished branch enters an isolated detached verification worktree
   (`.worktree-queue/verify`) synced to the latest `main` tip.
3. The queue enforces lane file ownership + runs the full combined test suite
   BEFORE advancing `main`.
4. If integration fails (even with 0 Git text conflicts), `main` stays 100% green,
   the failure is logged, and an optional repair callback fixes it inside `.worktree-queue/verify`.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import shlex
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from worktree_doctor import redact_home


def _run_git(cwd: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _log_event(events_path: Path, event: dict[str, Any]) -> None:
    events_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"utc": datetime.now(UTC).isoformat(), **event}
    with events_path.open("a", encoding="utf-8") as fh:
        fh.write(redact_home(json.dumps(payload, ensure_ascii=False)) + "\n")


def _glob_match(path: str, pattern: str) -> bool:
    """Match POSIX-style glob patterns where `**/` matches zero or more subdirectories."""
    norm_path = path.replace("\\", "/")
    norm_pat = pattern.replace("\\", "/")
    if fnmatch.fnmatch(norm_path, norm_pat):
        return True
    if "/**/" in norm_pat:
        return fnmatch.fnmatch(norm_path, norm_pat.replace("/**/", "/"))
    return False


def verify_ownership(
    repo_dir: Path,
    base_ref: str,
    branch: str,
    allowed_globs: list[str],
) -> tuple[bool, list[str]]:
    """Verify every file changed by `branch` relative to `base_ref` matches `allowed_globs`."""
    if not allowed_globs:
        return True, []
    proc = _run_git(repo_dir, ["diff", "--name-only", f"{base_ref}...{branch}"], check=True)
    changed = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    violations = [
        path for path in changed if not any(_glob_match(path, pat) for pat in allowed_globs)
    ]
    return len(violations) == 0, violations


def ensure_verify_worktree(repo_dir: Path, verify_dir: Path, base_sha: str) -> None:
    """Create or cleanly reset the detached `.worktree-queue/verify` checkout to `base_sha`."""
    if not verify_dir.exists():
        verify_dir.parent.mkdir(parents=True, exist_ok=True)
        _run_git(repo_dir, ["worktree", "add", "--detach", str(verify_dir), base_sha], check=True)
        return
    _run_git(verify_dir, ["merge", "--abort"], check=False)
    _run_git(verify_dir, ["rebase", "--abort"], check=False)
    _run_git(verify_dir, ["checkout", "--detach", "--force", base_sha], check=True)
    _run_git(verify_dir, ["clean", "-fd"], check=True)


def _run_gate(verify_dir: Path, gate_cmd: list[str] | str) -> tuple[bool, str]:
    cmd = shlex.split(gate_cmd) if isinstance(gate_cmd, str) else list(gate_cmd)
    env = os.environ.copy()
    verify_state = verify_dir / ".lane-state"
    verify_state.mkdir(parents=True, exist_ok=True)
    env["PULSE_DB_PATH"] = str(verify_state / "verify.db")
    proc = subprocess.run(
        cmd,
        cwd=verify_dir,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    return proc.returncode == 0, redact_home(output[-2000:])


def _advance_base_branch(repo_dir: Path, base_branch: str, target_sha: str) -> None:
    head_proc = _run_git(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"], check=True)
    current = head_proc.stdout.strip()
    if current == base_branch:
        raw_status = _run_git(repo_dir, ["status", "--porcelain"], check=True).stdout.splitlines()
        dirty = [
            ln
            for ln in raw_status
            if ln.strip() and not ln[3:].strip().startswith((".worktree-queue/", ".lane-state/"))
        ]
        if dirty:
            raise RuntimeError(
                f"Primary checkout on '{base_branch}' has uncommitted edits; refusing to advance."
            )
        _run_git(repo_dir, ["merge", "--ff-only", target_sha], check=True)
    else:
        _run_git(repo_dir, ["branch", "-f", base_branch, target_sha], check=True)


def process_queue(
    repo_dir: Path,
    branches: list[str],
    gate_cmd: list[str] | str,
    *,
    base_branch: str = "main",
    lanes_config: dict[str, Any] | None = None,
    repair_callback: Callable[[Path, str, str], bool] | None = None,
) -> dict[str, Any]:
    """Sequentially rebase/merge each branch in `.worktree-queue/verify`, gate it, and advance `base_branch`."""
    resolved = repo_dir.resolve()
    verify_dir = resolved / ".worktree-queue" / "verify"
    events_path = resolved / ".worktree-queue" / "events.jsonl"
    lane_by_branch: dict[str, list[str]] = {}
    if lanes_config and isinstance(lanes_config.get("lanes"), dict):
        for spec in lanes_config["lanes"].values():
            br = str(spec.get("branch") or "")
            globs = [str(g) for g in spec.get("owned_globs") or []]
            if br and globs:
                lane_by_branch[br] = globs

    results: list[dict[str, Any]] = []
    for branch in branches:
        base_sha = _run_git(resolved, ["rev-parse", base_branch], check=True).stdout.strip()
        _log_event(events_path, {"event": "QUEUED", "branch": branch, "base_sha": base_sha[:8]})

        allowed = lane_by_branch.get(branch, [])
        ok_owner, violations = verify_ownership(resolved, base_sha, branch, allowed)
        if not ok_owner:
            _log_event(
                events_path,
                {
                    "event": "REJECTED",
                    "branch": branch,
                    "reason": "ownership_violation",
                    "violations": violations,
                },
            )
            results.append(
                {
                    "branch": branch,
                    "status": "rejected",
                    "reason": "ownership_violation",
                    "violations": violations,
                    "main_kept_green": True,
                }
            )
            continue

        ensure_verify_worktree(resolved, verify_dir, base_sha)
        merge_proc = _run_git(
            verify_dir,
            ["merge", "--no-ff", "--no-edit", branch],
            check=False,
        )
        if merge_proc.returncode != 0:
            _run_git(verify_dir, ["merge", "--abort"], check=False)
            _log_event(
                events_path,
                {"event": "REJECTED", "branch": branch, "reason": "merge_conflict"},
            )
            results.append(
                {
                    "branch": branch,
                    "status": "rejected",
                    "reason": "merge_conflict",
                    "main_kept_green": True,
                }
            )
            continue

        passed, gate_output = _run_gate(verify_dir, gate_cmd)
        repaired = False
        if not passed:
            _log_event(
                events_path,
                {
                    "event": "REJECTED",
                    "branch": branch,
                    "reason": "gate_failed",
                    "tail": gate_output[-600:],
                },
            )
            if repair_callback is not None and repair_callback(verify_dir, branch, gate_output):
                status_out = _run_git(verify_dir, ["status", "--porcelain"], check=True).stdout.strip()
                if status_out:
                    _run_git(verify_dir, ["add", "-A"], check=True)
                    _run_git(
                        verify_dir,
                        ["commit", "-m", f"fix: resolve integration contract for {branch}"],
                        check=True,
                    )
                passed, gate_output = _run_gate(verify_dir, gate_cmd)
                if passed:
                    repaired = True

        if not passed:
            results.append(
                {
                    "branch": branch,
                    "status": "rejected",
                    "reason": "gate_failed",
                    "main_kept_green": True,
                    "gate_tail": gate_output[-600:],
                }
            )
            continue

        verified_sha = _run_git(verify_dir, ["rev-parse", "HEAD"], check=True).stdout.strip()
        _advance_base_branch(resolved, base_branch, verified_sha)
        ev_name = "MERGED_AFTER_REPAIR" if repaired else "MERGED"
        _log_event(
            events_path,
            {"event": ev_name, "branch": branch, "merged_sha": verified_sha[:8]},
        )
        results.append(
            {
                "branch": branch,
                "status": "merged_after_repair" if repaired else "merged",
                "merged_sha": verified_sha[:8],
                "main_kept_green": True,
            }
        )

    return {
        "base_branch": base_branch,
        "final_base_sha": _run_git(resolved, ["rev-parse", base_branch], check=True).stdout.strip()[:8],
        "results": results,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Sequential verify-and-land merge queue for Git worktrees.")
    parser.add_argument("--project-dir", type=Path, default=Path("."))
    parser.add_argument("--base-branch", default="main")
    parser.add_argument("--gate-cmd", default="python -m unittest discover -s tests")
    parser.add_argument("--branches", nargs="+", required=True)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    lanes_path = args.project_dir.resolve() / "lanes.json"
    lanes_cfg = json.loads(lanes_path.read_text(encoding="utf-8")) if lanes_path.is_file() else None
    summary = process_queue(
        args.project_dir,
        args.branches,
        args.gate_cmd,
        base_branch=args.base_branch,
        lanes_config=lanes_cfg,
    )
    print(json.dumps(summary, indent=2))
    return 0 if all(r["status"].startswith("merged") for r in summary["results"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
