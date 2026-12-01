---
name: "agent-disk-guard"
description: "Keep macOS SSD storage healthy while running parallel AI coding agents. Use when checking disk space, creating git worktrees, configuring Xcode or capture build paths, pruning stale caches/captures safely during live sessions, or setting up Single-Drive vs external-SSD storage guardrails."
---

# Agent Disk Guard

Prevent parallel coding agents (Claude Code, Codex, Cursor, Gemini) from exhausting macOS disk space without disrupting active sessions.

## Core Rules

1. **Audit before cleaning.** Start with a read-only scan:
   ```bash
   agent-disk-guard audit
   ```
   This reports sizes across Xcode `DerivedData`, agent `/tmp` scratchpads, orphaned `Chrome-headless` profiles, simulators, agent transcripts, and local captures without deleting anything.

2. **Never use `rm -rf` for cache cleanup.** Reclaim rebuildable caches strictly through:
   ```bash
   agent-disk-guard reclaim --dry-run --all
   agent-disk-guard reclaim --all
   ```
   `reclaim` is restricted to a verified rebuildable allowlist, refuses symlinks, skips any path held open in `lsof` or referenced by a running build, and enforces a minimum modification-age guard so live sessions are never disrupted.

3. **Use copy-on-write worktrees when `git-twig` is installed.**
   ```bash
   git twig new -b feat/my-change .claude/worktrees/my-change main
   ```
   Avoid raw `git worktree add` (except explicit `--no-checkout` sparse checkouts). On macOS APFS, `git-twig` clones unchanged files copy-on-write with negligible additional disk usage.

4. **Centralize build caches and share SPM checkouts.**
   Resolve `DerivedData`, shared Swift Package Manager checkouts (`-clonedSourcePackagesDirPath`), and capture output directories via:
   ```bash
   DERIVED="$(agent-disk-guard cache-path derived MyApp "$PWD")"
   SPM="$(agent-disk-guard cache-path spm MyApp)"
   RUNS="$(agent-disk-guard cache-path runs MyApp captures)"
   ```
   - In **Dual-Drive Mode** (external APFS SSD configured), `cache-path` routes heavy caches to the external SSD and exits `2` if the drive is unmounted so builds never silently spill onto the internal SSD.
   - In **Single-Drive Mode** (internal SSD only), `cache-path` centralizes caches under `~/Library/Caches/agent-disk-guard/` so every worktree shares one SPM checkout and the daily janitor prunes stale slots automatically.

5. **Bound captures and `.xcresult` bundles.**
   Keep tiny manifests in git; keep rendered screenshots, diffs, and `.xcresult` bundles under `Runs/<repo>/<lane>/` and enforce retention caps:
   ```bash
   agent-disk-guard prune-captures --dry-run
   agent-disk-guard prune-captures --keep-last 3 --max-age-days 14 --max-gb 10
   ```
   Never commit multi-gigabyte screenshot or evidence folders to git, where every new worktree multiplies them.

6. **Respect live simulator leases.**
   If `simlock` is installed, check headroom and never restart `simlockd` while leases are active. Run `agent-disk-guard simlock-cutover` explicitly when ready (it defers cleanly with exit `10` if leases > 0, restarts `simlockd` if a post-stop check aborts, and preserves the staged old root unless `--delete-old-root` is passed).

7. **Archive or compress old logs safely.**
   - **Dual-Drive Mode:** `agent-disk-guard archive-logs` moves closed >30-day Claude/Codex transcripts and visualizations (excluding Claude `memory/` folders) to the external SSD with SHA-256 verification before unlinking originals.
   - **Single-Drive Mode:** Never silently delete transcripts; pass `agent-disk-guard archive-logs --compress` to losslessly gzip closed >30-day `.jsonl` logs in place after round-trip SHA-256 verification.

## Quick Diagnostics & User-Approved Setup

```bash
agent-disk-guard audit
agent-disk-guard doctor
agent-disk-guard check
```

Run `agent-disk-guard setup` (or `--install-janitor` for an optional daily `launchd` cleanup schedule) **only when the user explicitly asks to configure it**. Never install hooks or scheduled jobs without explicit user approval.
