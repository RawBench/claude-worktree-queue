# claude-worktree-queue (MIT)

Zero-dependency Python 3.12+ companion toolkit for running parallel Claude Code agents with Git worktrees (`claude --worktree`, `--bg`, `.worktreeinclude`) **without** silent integration breaks, port/SQLite collisions, or unignored `.claude/worktrees/` repo bloat.

## Why native `--worktree` + `.worktreeinclude` is not enough

Claude Code ships `--worktree` (`-w`) and `.worktreeinclude`, which isolate files on disk and copy `.env` into each checkout. Three production failures still happen when you run parallel agents:

1. **Green + Green = Red `main` (Silent semantic merge crash):** Two branches pass their isolated tests and merge with **zero Git text conflicts**, yet break `main` because one branch refactored a shared return shape or signature while the other called the old contract.
2. **`.worktreeinclude` shared-runtime collision:** Copying `.env` verbatim gives every worktree the same `PORT` and relative `SQLite` database path, causing concurrent test servers to fight over one port and one database file.
3. **Unignored `.claude/worktrees/` bloat & unsafe cleanup:** Leaving `.claude/worktrees/` out of `.gitignore` multiplies workspace files across search tools, while blind `worktree remove --force` destroys uncommitted edits.

## 60-second quickstart

```bash
git clone https://github.com/RawBench/claude-worktree-queue.git
python -m unittest discover -s tests -v
```

Audit any Git repo in under a second:

```bash
python worktree_doctor.py audit --project-dir /path/to/your-repo
```

Harden `.gitignore` and generate isolated lane ports + SQLite paths in `lanes.json`:

```bash
python worktree_doctor.py init --project-dir /path/to/your-repo --lanes discount receipt webhook
```

Land parallel branches through the detached `.worktree-queue/verify` gate:

```bash
python merge_queue.py --project-dir /path/to/your-repo --branches lane/discount lane/receipt lane/webhook
```

## License

MIT — see [LICENSE](LICENSE).
