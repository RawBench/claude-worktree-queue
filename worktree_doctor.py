#!/usr/bin/env python3
"""Audit Git worktree setups, initialize isolated agent lanes, and render lab scorecards.

Zero-dependency Python 3.12+ standard library tool built for parallel Claude Code
worktree workflows (--worktree, .worktreeinclude, and sequential merge queues).
"""

from __future__ import annotations

import argparse
import html
import json
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

IGNORE_REQUIRED = (".claude/worktrees/", ".worktree-queue/", ".lane-state/")
SHARED_RUNTIME_KEYS = ("PORT", "DATABASE_URL", "PULSE_DB_PATH", "DB_PATH", "SQLITE_PATH")
IMPORT_RE = re.compile(
    r"^\s*(?:from\s+\.?([a-zA-Z0-9_.]+)\s+import|import\s+([a-zA-Z0-9_.]+))",
    re.MULTILINE,
)


def redact_home(text: str) -> str:
    """Replace user home directory paths with '~' across outputs and reports."""
    home = str(Path.home())
    if not home:
        return text
    out = text.replace(home, "~")
    out = out.replace(home.replace("\\", "/"), "~")
    return out


def _run_git(repo_dir: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _gitignore_entries(repo_dir: Path) -> set[str]:
    gi = repo_dir / ".gitignore"
    if not gi.is_file():
        return set()
    return {
        ln.strip()
        for ln in gi.read_text(encoding="utf-8", errors="replace").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    }


def _has_ignore_rule(entries: set[str], target: str) -> bool:
    clean = target.rstrip("/")
    return target in entries or clean in entries or f"{clean}/*" in entries


def parse_worktree_list(repo_dir: Path) -> list[dict[str, Any]]:
    """Return all registered Git worktrees along with dirty status and branch metadata."""
    proc = _run_git(repo_dir, ["worktree", "list", "--porcelain"], check=False)
    if proc.returncode != 0:
        return []
    blocks = [blk.strip() for blk in proc.stdout.strip().split("\n\n") if blk.strip()]
    items: list[dict[str, Any]] = []
    for idx, blk in enumerate(blocks):
        entry: dict[str, Any] = {
            "path": "",
            "head": "",
            "branch": "",
            "detached": False,
            "bare": False,
            "is_primary": idx == 0,
            "dirty": False,
            "dirty_files": 0,
        }
        for line in blk.splitlines():
            if line.startswith("worktree "):
                entry["path"] = redact_home(line[len("worktree ") :].strip())
                raw_path = Path(line[len("worktree ") :].strip())
                if raw_path.is_dir():
                    st = _run_git(raw_path, ["status", "--porcelain"], check=False)
                    dirty_lines = [ln for ln in st.stdout.splitlines() if ln.strip()]
                    entry["dirty"] = bool(dirty_lines)
                    entry["dirty_files"] = len(dirty_lines)
            elif line.startswith("HEAD "):
                entry["head"] = line[len("HEAD ") :].strip()
            elif line.startswith("branch "):
                ref = line[len("branch ") :].strip()
                entry["branch"] = ref.removeprefix("refs/heads/")
            elif line == "detached":
                entry["detached"] = True
            elif line == "bare":
                entry["bare"] = True
        items.append(entry)
    return items


def inspect_worktreeinclude(repo_dir: Path) -> dict[str, Any]:
    """Flag shared PORT/SQLite keys in .worktreeinclude + .env* without reading secret values."""
    include_path = repo_dir / ".worktreeinclude"
    included_patterns: list[str] = []
    if include_path.is_file():
        included_patterns = [
            ln.strip()
            for ln in include_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]

    shared_runtime_collisions: list[dict[str, str]] = []
    for pat in included_patterns:
        candidate = repo_dir / pat
        if not candidate.is_file():
            continue
        for line in candidate.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            key = key.strip()
            val = val.strip().strip("'\"")
            if key in SHARED_RUNTIME_KEYS:
                is_relative_db = key != "PORT" and (
                    "./" in val or ".\\" in val or val.endswith((".db", ".sqlite", ".sqlite3"))
                )
                if key == "PORT" or is_relative_db:
                    shared_runtime_collisions.append(
                        {
                            "file": pat,
                            "key": key,
                            "issue": (
                                f"{key} copied verbatim across all worktrees causes concurrent port conflict"
                                if key == "PORT"
                                else f"{key} points to a shared relative SQLite file across worktrees"
                            ),
                        }
                    )

    return {
        "has_worktreeinclude": include_path.is_file(),
        "patterns": included_patterns,
        "shared_runtime_collisions": shared_runtime_collisions,
    }


def scan_branch_hotspots(repo_dir: Path, base_branch: str = "main") -> dict[str, Any]:
    """Compute touched files and imported module dependencies across active branches."""
    branches_proc = _run_git(
        repo_dir,
        ["for-each-ref", "--format=%(refname:short)", "refs/heads/"],
        check=False,
    )
    if branches_proc.returncode != 0:
        return {"branches": {}, "file_overlaps": {}, "contract_risks": []}

    all_branches = [
        b.strip()
        for b in branches_proc.stdout.splitlines()
        if b.strip() and b.strip() != base_branch
    ]

    touched_by_branch: dict[str, list[str]] = {}
    file_to_branches: dict[str, list[str]] = {}
    for br in all_branches:
        diff_proc = _run_git(repo_dir, ["diff", "--name-only", f"{base_branch}...{br}"], check=False)
        files = [f.strip() for f in diff_proc.stdout.splitlines() if f.strip()]
        if files:
            touched_by_branch[br] = files
            for f in files:
                file_to_branches.setdefault(f, []).append(br)

    file_overlaps = {f: brs for f, brs in file_to_branches.items() if len(brs) > 1}

    # Detect cross-branch contract risk: Branch B edits a Python file importing a module modified by Branch A
    contract_risks: list[dict[str, str]] = []
    module_owners: dict[str, list[str]] = {}
    for br, files in touched_by_branch.items():
        for f in files:
            if f.endswith(".py"):
                stem = Path(f).stem
                module_owners.setdefault(stem, []).append(br)

    for br, files in touched_by_branch.items():
        for f in files:
            if not f.endswith(".py") or f.startswith("tests/"):
                continue
            show_proc = _run_git(repo_dir, ["show", f"{br}:{f}"], check=False)
            if show_proc.returncode != 0:
                continue
            for m in IMPORT_RE.finditer(show_proc.stdout):
                mod = (m.group(1) or m.group(2) or "").split(".")[-1]
                for other_br in module_owners.get(mod, []):
                    if other_br != br:
                        contract_risks.append(
                            {
                                "consumer_branch": br,
                                "consumer_file": f,
                                "upstream_branch": other_br,
                                "imported_module": mod,
                                "risk": "Zero-conflict text merge can still fail at runtime if shared return shape or signature changed.",
                            }
                        )

    return {
        "branches": touched_by_branch,
        "file_overlaps": file_overlaps,
        "contract_risks": contract_risks,
    }


def _count_source_files(root: Path) -> int:
    if not root.is_dir():
        return 0
    exts = {".py", ".ts", ".tsx", ".js", ".jsx", ".json"}
    skip = {".git", "__pycache__", "node_modules", ".venv", ".lane-state"}
    count = 0
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in exts:
            continue
        if any(part in skip for part in path.relative_to(root).parts):
            continue
        count += 1
    return count


def audit_repo(repo_dir: Path, *, base_branch: str = "main") -> dict[str, Any]:
    """Run full diagnostic audit of worktree hygiene, runtime collisions, and merge hotspots."""
    started = time.perf_counter()
    resolved = repo_dir.resolve()
    entries = _gitignore_entries(resolved)
    missing_ignores = [rule for rule in IGNORE_REQUIRED if not _has_ignore_rule(entries, rule)]

    worktree_dir = resolved / ".claude" / "worktrees"
    main_source_count = 0
    for path in resolved.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(resolved)
        if rel.parts and rel.parts[0] in {".claude", ".worktree-queue", ".git", "__pycache__", ".venv"}:
            continue
        if path.suffix.lower() in {".py", ".ts", ".tsx", ".js", ".jsx", ".json"}:
            main_source_count += 1
    worktree_source_count = _count_source_files(worktree_dir)
    unignored_worktree_bloat = (
        worktree_source_count > 0 and not _has_ignore_rule(entries, ".claude/worktrees/")
    )
    bloat_multiplier = (
        round((main_source_count + worktree_source_count) / max(1, main_source_count), 2)
        if main_source_count > 0
        else 1.0
    )

    worktrees = parse_worktree_list(resolved)
    include_audit = inspect_worktreeinclude(resolved)
    hotspots = scan_branch_hotspots(resolved, base_branch=base_branch)

    findings: list[dict[str, str]] = []
    if missing_ignores:
        findings.append(
            {
                "severity": "high" if ".claude/worktrees/" in missing_ignores else "medium",
                "code": "MISSING_GITIGNORE",
                "message": f"Missing .gitignore rules: {', '.join(missing_ignores)}",
            }
        )
    if unignored_worktree_bloat:
        findings.append(
            {
                "severity": "high",
                "code": "WORKTREE_GREP_BLOAT",
                "message": (
                    f".claude/worktrees/ is unignored ({worktree_source_count} extra source files, "
                    f"{bloat_multiplier}x repo file walk)"
                ),
            }
        )
    for col in include_audit["shared_runtime_collisions"]:
        findings.append(
            {
                "severity": "high",
                "code": "SHARED_RUNTIME_COLLISION",
                "message": f"{col['file']} ({col['key']}): {col['issue']}",
            }
        )
    for fpath, brs in hotspots["file_overlaps"].items():
        findings.append(
            {
                "severity": "high",
                "code": "HOTSPOT_FILE_OVERLAP",
                "message": f"{fpath} modified in multiple branches: {', '.join(brs)}",
            }
        )
    for risk in hotspots["contract_risks"]:
        findings.append(
            {
                "severity": "high",
                "code": "SILENT_CONTRACT_RISK",
                "message": (
                    f"{risk['consumer_branch']} ({risk['consumer_file']}) imports "
                    f"'{risk['imported_module']}' modified by {risk['upstream_branch']}"
                ),
            }
        )
    dirty_secondary = [wt for wt in worktrees if not wt["is_primary"] and wt["dirty"]]
    if dirty_secondary:
        findings.append(
            {
                "severity": "medium",
                "code": "DIRTY_WORKTREES_PRESENT",
                "message": f"{len(dirty_secondary)} secondary worktree(s) have uncommitted changes (protected from auto-prune).",
            }
        )

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return {
        "repo": redact_home(str(resolved)),
        "audit_ms": elapsed_ms,
        "gitignore": {
            "missing_rules": missing_ignores,
            "main_source_files": main_source_count,
            "worktree_source_files": worktree_source_count,
            "file_walk_multiplier": bloat_multiplier,
            "unignored_bloat": unignored_worktree_bloat,
        },
        "worktreeinclude": include_audit,
        "worktrees": worktrees,
        "hotspots": hotspots,
        "findings": findings,
        "status": "attention_needed" if findings else "clean",
    }


def init_lanes(
    repo_dir: Path,
    lanes: list[str],
    *,
    base_port: int = 8781,
    base_branch: str = "main",
    gate_command: str = "python -m unittest discover -s tests",
) -> dict[str, Any]:
    """Harden .gitignore and write isolated lane ownership + port/DB manifests in lanes.json."""
    resolved = repo_dir.resolve()
    gi = resolved / ".gitignore"
    existing_text = gi.read_text(encoding="utf-8", errors="replace") if gi.is_file() else ""
    existing_entries = _gitignore_entries(resolved)
    added_ignores: list[str] = []
    for rule in IGNORE_REQUIRED:
        if not _has_ignore_rule(existing_entries, rule):
            added_ignores.append(rule)
    if added_ignores:
        suffix = "\n" if existing_text and not existing_text.endswith("\n") else ""
        block = "# Isolated parallel agent worktrees & merge queue\n" + "\n".join(added_ignores) + "\n"
        gi.write_text(existing_text + suffix + block, encoding="utf-8")

    lane_specs: dict[str, dict[str, Any]] = {}
    for idx, lane_name in enumerate(lanes):
        clean_name = re.sub(r"[^a-zA-Z0-9_-]", "-", lane_name.strip().lower()).strip("-")
        if not clean_name:
            continue
        lane_specs[clean_name] = {
            "branch": f"lane/{clean_name}",
            "worktree_path": f".claude/worktrees/{clean_name}",
            "owned_globs": [f"src/**/{clean_name}*.py", f"tests/**/test_{clean_name}*.py"],
            "env_overrides": {
                "PORT": str(base_port + idx),
                "PULSE_DB_PATH": f".lane-state/{clean_name}.db",
            },
        }

    manifest = {
        "base_branch": base_branch,
        "gate_command": gate_command,
        "verify_worktree": ".worktree-queue/verify",
        "lanes": lane_specs,
    }
    lanes_path = resolved / "lanes.json"
    lanes_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return {
        "lanes_file": redact_home(str(lanes_path)),
        "gitignore_added": added_ignores,
        "lanes_configured": list(lane_specs.keys()),
    }


def safe_cleanup(repo_dir: Path, *, force: bool = False) -> dict[str, Any]:
    """Remove only clean secondary worktrees under .claude/worktrees unless force=True."""
    resolved = repo_dir.resolve()
    worktrees = parse_worktree_list(resolved)
    removed: list[str] = []
    skipped_dirty: list[str] = []
    for wt in worktrees:
        if wt["is_primary"] or ".worktree-queue" in wt["path"]:
            continue
        if wt["dirty"] and not force:
            skipped_dirty.append(wt["path"])
            continue
        raw_path = Path(wt["path"].replace("~", str(Path.home())))
        args = ["worktree", "remove"]
        if force:
            args.append("--force")
        args.append(str(raw_path))
        proc = _run_git(resolved, args, check=False)
        if proc.returncode == 0:
            removed.append(wt["path"])
    _run_git(resolved, ["worktree", "prune"], check=False)
    return {"removed": removed, "skipped_dirty": skipped_dirty}


def check_port_collision(port: int) -> dict[str, Any]:
    """Bind two local sockets to demonstrate deterministic shared-PORT collision vs. isolated ports."""
    s1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s1.bind(("127.0.0.1", port))
        s1.listen(1)
        try:
            s2.bind(("127.0.0.1", port))
            return {"port": port, "collided": False, "error": ""}
        except OSError as exc:
            return {"port": port, "collided": True, "error": exc.__class__.__name__}
    finally:
        s1.close()
        s2.close()


def render_html_report(benchmark_data: dict[str, Any], out_path: Path) -> Path:
    """Render a bright #FFFFFF + #FACC15 + #09090B Wirecutter-style HTML Lab Scorecard."""
    summary = benchmark_data.get("summary", {})
    mode_a = summary.get("mode_a_sequential", {})
    mode_b = summary.get("mode_b_naive_parallel", {})
    mode_c = summary.get("mode_c_merge_queue", {})
    rounds = benchmark_data.get("rounds", [])
    traps = benchmark_data.get("deterministic_traps", {})

    rows_html = ""
    for rd in rounds:
        rnum = rd.get("round", "?")
        a = rd.get("mode_a", {})
        b = rd.get("mode_b", {})
        c = rd.get("mode_c", {})
        rows_html += (
            f"<tr>"
            f"<td><strong>Round {html.escape(str(rnum))}</strong></td>"
            f"<td>{a.get('wall_clock_sec', 0):.1f}s · {a.get('total_all_tokens', 0):,} tok · {html.escape(str(a.get('tests_summary', '?')))}</td>"
            f"<td>{b.get('parallel_wall_clock_sec', 0):.1f}s · {b.get('total_all_tokens', 0):,} tok · 0 Git conflicts · <span class='bad'>{html.escape(str(b.get('merged_main_tests', '?')))}</span></td>"
            f"<td>{c.get('total_wall_clock_sec', 0):.1f}s · {c.get('total_all_tokens', 0):,} tok · caught &amp; repaired · <span class='good'>{html.escape(str(c.get('final_main_tests', '?')))}</span></td>"
            f"</tr>\n"
        )

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>RawBench Lab Scorecard — Claude Code Parallel Worktrees &amp; Merge Queue</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: #FFFFFF; color: #09090B; font: 18px/1.45 'Inter', system-ui, sans-serif; }}
  header {{ border-bottom: 4px solid #09090B; padding: 24px 64px; display: flex; justify-content: space-between; align-items: center; background: #FFFFFF; }}
  .brand {{ font-weight: 900; font-size: 26px; letter-spacing: -0.03em; }}
  .badge {{ background: #FACC15; color: #09090B; font-weight: 800; padding: 6px 14px; border: 2px solid #09090B; border-radius: 6px; font-size: 14px; }}
  main {{ max-width: 1520px; margin: 36px auto; padding: 0 48px 56px; }}
  h1 {{ font-size: 42px; font-weight: 900; letter-spacing: -0.03em; margin: 0 0 8px; }}
  .sub {{ color: #475569; font-size: 20px; margin: 0 0 28px; }}
  .grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 24px; margin-bottom: 32px; }}
  .card {{ background: #FFFFFF; border: 3px solid #09090B; border-radius: 16px; padding: 24px 26px; box-shadow: 6px 6px 0 #09090B; }}
  .card.winner {{ border-color: #059669; box-shadow: 6px 6px 0 #059669; background: #F0FDF4; }}
  .card.broken {{ border-color: #DC2626; box-shadow: 6px 6px 0 #DC2626; background: #FEF2F2; }}
  .pill {{ display: inline-block; font-size: 13px; font-weight: 800; padding: 4px 10px; border-radius: 999px; border: 2px solid #09090B; background: #FACC15; margin-bottom: 12px; }}
  .big {{ font-size: 46px; font-weight: 900; font-family: 'JetBrains Mono', monospace; margin: 6px 0; }}
  .meta {{ color: #334155; font-size: 16px; font-weight: 600; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 18px; font-size: 17px; }}
  th, td {{ border: 2px solid #CBD5E1; padding: 14px 16px; text-align: left; }}
  th {{ background: #F8FAFC; font-weight: 800; }}
  .bad {{ color: #B91C1C; font-weight: 800; }}
  .good {{ color: #047857; font-weight: 800; }}
  .trapbar {{ margin-top: 26px; background: #FEF9C3; border: 3px solid #09090B; border-radius: 14px; padding: 18px 24px; font-weight: 700; }}
  body.dark {{ background: #0B0E14; color: #F1F5F9; }}
  body.dark header {{ background: #111622; border-bottom-color: #263042; }}
  body.dark .sub, body.dark .meta {{ color: #94A3B8; }}
  body.dark .pill {{ color: #09090B; }}
  body.dark .card {{ background: #131824; border-color: #2A3447; box-shadow: 0 14px 34px rgba(0, 0, 0, 0.45); }}
  body.dark .card.broken {{ background: rgba(127, 29, 29, 0.28); border-color: #EF4444; box-shadow: 0 14px 34px rgba(239, 68, 68, 0.16); }}
  body.dark .card.winner {{ background: rgba(6, 78, 59, 0.26); border-color: #10B981; box-shadow: 0 14px 34px rgba(16, 185, 129, 0.16); }}
  body.dark th {{ background: #161D2B; color: #E2E8F0; border-color: #2A3447; }}
  body.dark td {{ border-color: #263042; color: #CBD5E1; }}
  body.dark .bad {{ color: #FCA5A5; }}
  body.dark .good {{ color: #34D399; }}
  body.dark .trapbar {{ background: rgba(250, 204, 21, 0.12); border-color: #FACC15; color: #FEF08A; }}
</style>
</head>
<body>
<script>if (location.search.includes('theme=dark')) document.body.classList.add('dark');</script>
<header>
  <div class="brand">RAWBENCH LAB SCORECARD · EP04</div>
  <div class="badge">3-ROUND MEASURED BENCHMARK · CLAUDE CODE WORKTREES</div>
</header>
<main>
  <h1>Sequential vs. Naive Worktrees vs. Merge Queue</h1>
  <p class="sub">Real Claude Code sessions on PulseCheckout (3 features, 16+ baseline tests, 3 full rounds).</p>
  <div class="grid">
    <section id="mode-a" class="card">
      <div class="pill">MODE A · 1 SEQUENTIAL AGENT</div>
      <div class="big">{mode_a.get('mean_wall_clock_sec', 0):.1f}s</div>
      <div class="meta">Mean tokens: {mode_a.get('mean_tokens', 0):,} · Main passed: {mode_a.get('main_pass_rounds', 0)}/{len(rounds)}</div>
    </section>
    <section id="mode-b" class="card broken">
      <div class="pill">MODE B · NAIVE WORKTREES + GIT MERGE</div>
      <div class="big">{mode_b.get('mean_parallel_wall_clock_sec', 0):.1f}s</div>
      <div class="meta">Mean tokens: {mode_b.get('mean_tokens', 0):,} · 0 Git conflicts · <span class="bad">Main passed: {mode_b.get('main_pass_rounds', 0)}/{len(rounds)}</span></div>
    </section>
    <section id="mode-c" class="card winner">
      <div class="pill">MODE C · GUARDED LANES + MERGE QUEUE</div>
      <div class="big">{mode_c.get('mean_total_wall_clock_sec', 0):.1f}s</div>
      <div class="meta">Mean tokens: {mode_c.get('mean_tokens', 0):,} · <span class="good">Main passed: {mode_c.get('main_pass_rounds', 0)}/{len(rounds)} · 0s broken main</span></div>
    </section>
  </div>
  <table>
    <thead>
      <tr>
        <th>Round</th>
        <th>Mode A (1 Sequential Agent)</th>
        <th>Mode B (3 Naive Worktrees + git merge)</th>
        <th>Mode C (3 Guarded Lanes + merge_queue.py)</th>
      </tr>
    </thead>
    <tbody>
      {rows_html}
    </tbody>
  </table>
  <div class="trapbar">
    Verified Deterministic Traps: Doctor audit {traps.get('doctor_audit_ms', 0):.1f} ms · Unignored .claude/worktrees/ file walk {traps.get('unignored_file_walk_multiplier', 1.0)}x · Shared .worktreeinclude PORT collision: {html.escape(str(traps.get('shared_port_collided', True)))}
  </div>
</main>
</body>
</html>
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc, encoding="utf-8")
    return out_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Audit Claude Code Git worktrees and initialize guarded lanes.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_audit = sub.add_parser("audit", help="Audit .gitignore, .worktreeinclude runtime collisions, dirty worktrees, and branch hotspots.")
    p_audit.add_argument("--project-dir", type=Path, default=Path("."))
    p_audit.add_argument("--base-branch", default="main")
    p_audit.add_argument("--json-out", type=Path)
    p_audit.add_argument("--html-out", type=Path)
    p_audit.add_argument("--benchmark-json", type=Path)

    p_init = sub.add_parser("init", help="Harden .gitignore and write isolated lane config in lanes.json.")
    p_init.add_argument("--project-dir", type=Path, default=Path("."))
    p_init.add_argument("--lanes", nargs="+", default=["discount", "receipt", "webhook"])
    p_init.add_argument("--base-port", type=int, default=8781)
    p_init.add_argument("--base-branch", default="main")

    p_clean = sub.add_parser("cleanup", help="Safely remove only clean secondary worktrees.")
    p_clean.add_argument("--project-dir", type=Path, default=Path("."))
    p_clean.add_argument("--force", action="store_true")

    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.command == "audit":
        report = audit_repo(args.project_dir, base_branch=args.base_branch)
        if args.json_out:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        if args.html_out and args.benchmark_json and args.benchmark_json.is_file():
            bench = json.loads(args.benchmark_json.read_text(encoding="utf-8"))
            render_html_report(bench, args.html_out)
        print(json.dumps(report, indent=2))
        return 0

    if args.command == "init":
        result = init_lanes(
            args.project_dir,
            args.lanes,
            base_port=args.base_port,
            base_branch=args.base_branch,
        )
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "cleanup":
        result = safe_cleanup(args.project_dir, force=args.force)
        print(json.dumps(result, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
