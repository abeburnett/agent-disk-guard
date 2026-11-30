# Architecture: Concurrency-Safe macOS Storage Guardrails

Running 5–15 parallel AI coding agents (Claude Code, Codex, Cursor, Gemini) on macOS breaks the classic assumption that a developer can "close everything, wipe DerivedData, and reset simulators." In multi-agent workflows, the Mac is **never completely quiet** — some thread always has a simulator leased, a test running, or a file handle open.

`agent-disk-guard` solves this with **three concurrency-safety tiers** and **two hardware profiles**.

---

## The Three Concurrency-Safety Tiers

### Class A — Live-safe reclamation & archiving (runs anytime)
Operations that inspect live OS state before touching any path:
- **Fast PID-filtered `lsof`:** Scans all live process working directories (`lsof -n -P -a -d cwd -Fn`) plus open file descriptors for agent, compiler, simulator, and browser processes in batches of 50 PIDs. Avoids full-OS `lsof`, which frequently stalls on macOS resolving network sockets.
- **Active build command scan:** Parses `ps -eo pid,args` to hold any cache directory referenced by an active `xcodebuild`, `swiftc`, `cargo`, or test gate invocation.
- **Staleness guard (`--min-age-mins`):** Holds recently modified directories (default 15m interactive, 48h janitor, >=1h for headless Chrome profiles, >=24h for Chrome `code_sign_clone`) so no tool is ever raced between steps.
- **Strict allowlist & symlink refusal:** Never runs arbitrary deletion and never follows symlinks; users can keep `Bash(rm -rf *)` denied in Claude Code while giving agents a safe, narrow reclaim command.
- **SHA-256 verification before unlink:** Every log archive (Dual-Drive) or lossless `.jsonl.gz` compression (Single-Drive) verifies identical SHA-256 digests before removing the original.

### Class B — Isolated copy-on-write worktrees (never mutate active checkouts)
- `hooks/twig-worktree-guard.sh` intercepts raw `git worktree add` (when `git-twig` is installed) and redirects agents to `git twig new`, using APFS `clonefile` so unchanged files consume near-zero additional physical blocks.
- `hooks/worktree-cache-cleanup.sh` hooks Claude Code's `WorktreeRemove` event to prune that worktree's centralized `BuildCache/<repo>/<slot>` immediately when the worktree exits.
- `templates/pre-commit-size-guard.sh` stops multi-megabyte screenshots, `.xcresult` bundles, or evidence directories from ever landing in git history, where every worktree multiplies them.

### Class C — Zero-lease deferred cutover (Simlock)
Moving a live iOS simulator device root (`~/.simlock/devices/ios` → external APFS SSD) requires restarting `simlockd`. Killing `simlockd` while a session holds a lease breaks running UI tests.
- `agent-disk-guard simlock-cutover` queries `~/.simlock/state.db` for active leases (`released_at IS NULL AND expires_at > datetime('now')`).
- If any lease is active, it exits cleanly with code `10` without disturbing a single process.
- The daily `launchd` janitor automatically retries `simlock-cutover` until the first 0-lease window, completing the migration hands-free (or pass `--wait` to cut over the moment current leases end).

---

## Single-Drive Mode vs. Dual-Drive Mode

| Subsystem | Single-Drive Mode (internal SSD only) | Dual-Drive Mode (external APFS SSD) |
| --- | --- | --- |
| **Config root** | `~/.config/agent-disk-guard/config.json` | `~/.config/agent-disk-guard/config.json` |
| **Worktrees** | `git-twig` APFS CoW in place | `git-twig` on internal SSD; optional batch worktrees on external |
| **BuildCache & SPM** | `~/Library/Caches/agent-disk-guard/BuildCache` + shared `SourcePackages/<repo>` + 48h janitor TTL | `<EXT>/BuildCache` + shared `SourcePackages/<repo>` + **fail-fast exit 2 mount guard** |
| **Captures & `.xcresult`** | `~/Library/Caches/agent-disk-guard/Runs` bounded by `--keep-last 3 --max-age-days 14 --max-gb 10` | `<EXT>/Runs` bounded by the same retention policy (optional SHA-256 archive before prune) |
| **Simulators (`simlock`)** | Tight idle shutdown (10m) & delete TTL (48h) | Entire `drivers.ios.deviceRoot` moved to `<EXT>/Simlock/devices/ios` |
| **Agent transcripts (>30d)** | Never deleted silently; opt-in lossless `.jsonl.gz` compression with round-trip SHA-256 check | Moved to `<EXT>/AgentArchives/` with SHA-256 verification (Claude `memory/` always preserved) |
