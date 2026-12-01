# Architecture: Concurrency-Safe macOS Storage Guardrails

Running 5–15 parallel AI coding agents (Claude Code, Codex, Cursor, Gemini) on macOS breaks the classic assumption that a developer can "close everything, wipe DerivedData, and reset simulators." In multi-agent workflows, the Mac is **never completely quiet** — some thread always has a simulator leased, a test running, or a file handle open.

`agent-disk-guard` solves this with **three concurrency-safety tiers** and **two hardware profiles**.

---

## The Three Concurrency-Safety Tiers

### Class A — Live-safe reclamation & archiving (runs anytime)
Operations that inspect live OS state before touching any path:
- **NUL-safe user-wide `lsof` (fail-closed):** Scans all live process working directories (`lsof -n -P -a -d cwd -F0n`) plus open descriptors across all processes owned by the current user (`lsof -n -P -u <uid> -F0n`, with `/proc/<pid>/{cwd,fd}` fallback on Linux). If process inspection is incomplete or unavailable, all deletion targets are held fail-closed.
- **Active build command scan:** Parses `ps -eo pid,args` to hold any cache directory referenced by an active `xcodebuild`, `swiftc`, `cargo`, or test gate invocation.
- **Deep staleness guard (`--min-age-mins`):** Walks nested subdirectories without following symlinks and holds recently modified or unreadable directories (default 15m interactive, 48h janitor, >=1h for headless Chrome profiles, >=24h for Chrome `code_sign_clone`).
- **Strict allowlist, symlink refusal & inode verification:** Only accepts verified rebuildable directory layouts (never regular files, `.git` checkouts, or `SourcePackages`), refuses symlinks at any root/ancestor/leaf, and re-verifies `(st_dev, st_ino)` and open handles immediately before deletion.
- **Atomic no-clobber SHA-256 verification before unlink:** Every log archive (Dual-Drive) or lossless `.jsonl.gz` compression (Single-Drive) stages into a fresh temp file, verifies identical SHA-256 digests, refuses to overwrite differing existing archives, and re-verifies `(st_dev, st_ino, st_size, st_mtime_ns)` plus open handles before removing the original.

### Class B — Isolated copy-on-write worktrees (never mutate active checkouts)
- `hooks/twig-worktree-guard.py` (registered in `hooks/hooks.json` for `PreToolUse`) parses shell command segments cleanly and redirects raw `git worktree add` (when `git-twig` is installed) to `git twig new`, using APFS/XFS/Btrfs/ReFS copy-on-write so unchanged files consume near-zero additional physical blocks.
- `hooks/worktree-cache-cleanup.py` is an opt-in helper to invoke from your own custom `WorktreeRemove` hook **after** confirmed worktree deletion to prune that worktree's centralized `BuildCache/<repo>/<slot>` immediately. (The standalone plugin does not register `WorktreeRemove` directly because Claude Code only invokes `WorktreeRemove` for custom `WorktreeCreate`-managed worktrees.)
- `templates/pre-commit-size-guard.sh` stops multi-megabyte screenshots, `.xcresult` bundles, or evidence directories from ever landing in git history, where every worktree multiplies them.

### Class C — Zero-lease deferred cutover (Simlock)
Switching Simlock's iOS simulator `deviceRoot` (`~/.simlock/devices/ios` → external APFS SSD) requires restarting `simlockd` onto a fresh external device root and reclaiming the old internal device set. Killing `simlockd` while a session holds a lease breaks running UI tests.
- `agent-disk-guard simlock-cutover` queries `~/.simlock/state.db` for active leases (failing closed if `state.db` is missing or unreadable).
- If any lease is active, it exits cleanly with code `10` without disturbing a single process.
- When leases reach `0`, it stops `simlockd`, re-verifies zero leases, moves the old internal root to a temporary staging name, restarts `simlockd`, verifies `simlock config get drivers.ios.deviceRoot` matches the new external root, and removes the staged old internal root only after verification succeeds (restoring it on restart failure).
- The daily janitor automatically retries `simlock-cutover` until the first 0-lease window (or pass `--wait` to cut over the moment current leases end, or `--dry-run` to preview).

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
