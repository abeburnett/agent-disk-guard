# agent-disk-guard

**Stop parallel AI coding agents from filling your SSD — without closing a single running session.**

If you run parallel Claude Code, Codex, Cursor, or Gemini sessions (especially with Xcode, iOS Simulators, Playwright, or multi-worktree repos), your internal SSD will quietly march to 99% full — even if you plugged in an external SSD and told your agents to use it.

Prompting agents to "watch disk space" fails silently. `agent-disk-guard` replaces prompt wishes with **mechanical guardrails**: a fast read-only forensic audit, an `lsof`/process-guarded allowlisted cache reclaimer, copy-on-write worktree enforcement (`git-twig` on APFS, XFS, Btrfs, and Windows Dev Drive ReFS), centralized build caches with shared SPM checkouts, bounded capture retention, and a low-priority daily janitor (`launchd` / `systemd` / Task Scheduler).

Works out of the box on **Single-Drive laptops** (internal SSD only) and scales automatically to **Dual-Drive setups** (external SSD / Windows Dev Drive with fail-fast mount guards).

## Platform Support

| Platform | Status | CoW Worktrees (`git-twig`) | Daily Janitor | Live Safety & External Drives |
| --- | --- | --- | --- | --- |
| **macOS** | **Tested** | APFS (`clonefile`) | `launchd` LaunchAgent | PID-filtered `lsof` + `ps`, `/Volumes/*` auto-detect, optional `simlock` |
| **Linux** | **Implemented (untested — PRs welcome)** | XFS (`reflink=1`) / Btrfs | `systemd --user` timer | `lsof` or `/proc` fallback + `ps`, `/media` & `/mnt` auto-detect |
| **Windows** | **Implemented (untested — PRs welcome)** | Windows 11 ReFS / Dev Drive | Task Scheduler (`schtasks`) | PowerShell process scan + OS locks + mtime, `D:`–`Z:` drive auto-detect |

> Linux and Windows support is cleanly implemented in [`platform_os.py`](lib/agent_disk_guard/platform_os.py) with cross-platform Python Claude Code hooks, but has only been live-tested on macOS so far. Issues and PRs from Linux/Windows users are very welcome!

---

## The 5 Agent-Era Disk Multipliers

In real-world multi-agent macOS development, disk exhaustion rarely comes from one obvious folder — it comes from five compounding multipliers:

| Multiplier | What silently piles up | How `agent-disk-guard` fixes it |
| --- | --- | --- |
| **1. Per-worktree build caches** | Every worktree compiles its own 2–5 GiB `DerivedData` + re-clones Swift packages, or spawns hundreds of random-hash folders in `~/Library/Developer/Xcode/DerivedData`. | Centralizes per-checkout `BuildCache` slots + shares one `-clonedSourcePackagesDirPath` per repo via `cache-path`; includes `hooks/worktree-cache-cleanup.py` for custom `WorktreeRemove` pipelines plus 48h janitor pruning. |
| **2. Non-CoW git worktrees** | Raw `git worktree add` duplicates working trees across every agent thread. | Claude Code `PreToolUse` hook redirects raw `git worktree add` to [`git-twig`](https://github.com/leostera/git-twig) APFS copy-on-write (`clonefile`). |
| **3. Orphaned headless browsers & `/tmp` scratchpads** | Playwright/headless Chrome leaves thousands of `~/Library/Application Support/Google/Chrome-headless/scoped_dir*` folders (we found **3,194 dirs / 8.9 GiB** on one Mac), Chrome `code_sign_clone` dirs, and Claude `/private/tmp/claude-<uid>` build scratchpads. | Allowlisted `reclaim` sweeps all verified rebuildable caches with live `lsof` + active-build + mtime guards while keeping `rm -rf` denied. |
| **4. Unbounded captures & `.xcresult` runs** | Visual-proof screenshots, surveys, and `.xcresult` bundles accumulate forever — or get committed to git and multiplied by every worktree. | `prune-captures` enforces `--keep-last N`, `--max-age-days D`, and `--max-gb G`; `templates/pre-commit-size-guard.sh` blocks multi-MB commits. |
| **5. Simulators & >30-day agent transcripts** | Idle iOS simulators + `testmanagerd/Attachments` + Codex visualizations + Claude/Codex transcripts grow into tens of gigabytes. | Optional zero-lease deferred `simlock` cutover + idle TTLs, plus SHA-256 verified archiving (Dual-Drive) or opt-in lossless `.jsonl.gz` compression (Single-Drive). |

---

## 5-Second Read-Only Audit (Safe to Run Right Now)

Zero dependencies beyond macOS Python 3. Reads sizes only — modifies nothing:

```bash
git clone https://github.com/abeburnett/agent-disk-guard.git
./agent-disk-guard/bin/agent-disk-guard audit
```

Preview what can be safely reclaimed *while your agents are still running*:

```bash
./agent-disk-guard/bin/agent-disk-guard reclaim --dry-run --all
./agent-disk-guard/bin/agent-disk-guard reclaim --all
```

---

## Single-Drive vs. Dual-Drive Mode

`agent-disk-guard setup` automatically detects whether you have a writable external SSD under `/Volumes/` and configures the right profile (switch anytime):

| Capability | Single-Drive Mode (internal SSD only) | Dual-Drive Mode (external APFS SSD) |
| --- | --- | --- |
| **BuildCache & shared SPM** | `~/Library/Caches/agent-disk-guard/BuildCache` + shared `SourcePackages/<repo>` + 48h janitor TTL | `<EXT>/BuildCache` + shared `SourcePackages/<repo>` + **fail-fast exit `2`** if unplugged |
| **Captures & `.xcresult`** | Bounded locally (`--keep-last 3 --max-age-days 14 --max-gb 10`) | Stored under `<EXT>/Runs` with the same retention bounds (or SHA-256 archive before prune) |
| **iOS Simulators (`simlock`)** | Tight idle shutdown (10m) & delete TTL (48h) | Owner-initiated zero-lease cutover (`simlock-cutover [--delete-old-root]`) moves `deviceRoot` to `<EXT>/Simlock/devices/ios` and preserves the staged old root unless `--delete-old-root` is passed |
| **>30d Agent logs** | Never deleted silently; opt-in lossless `.jsonl.gz` compression (`archive-logs --compress`) | Moved to `<EXT>/AgentArchives/` with SHA-256 verification (Claude `memory/` preserved) |

---

## Quickstart

### 1. Install CLI & configure your Mac

```bash
ln -sf "$PWD/agent-disk-guard/bin/agent-disk-guard" ~/.local/bin/agent-disk-guard

# Auto-detect external SSD (or pass --single-drive / --external-drive /Volumes/MySSD)
agent-disk-guard setup --install-janitor

# Verify everything is wired cleanly
agent-disk-guard doctor
```

### 2. Wire into Claude Code, Codex, Cursor, or Gemini

- **Claude Code Plugin (includes Skill + `PreToolUse` Bash guard + `SessionStart` disk headroom check):**
  Install from this repo directory or via your Claude Code plugin config pointing at `.claude-plugin/plugin.json`. If you also use a custom `WorktreeCreate`/`WorktreeRemove` hook, call `hooks/worktree-cache-cleanup.py` after confirmed worktree deletion to prune the matching `BuildCache` slot immediately.
- **Universal Agent Skill (Codex, Gemini, Cursor, Claude Code, SkillCanary):**
  Install `skills/agent-disk-guard` (vettable with `canary add` / `canary check`).
- **Cross-agent policy snippet:**
  Copy or reference [`templates/AGENT-STORAGE-GUIDE.md`](templates/AGENT-STORAGE-GUIDE.md) from `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, and `~/.gemini/GEMINI.md`.

### 3. Wire your project build & capture scripts (3 lines of shell)

```bash
DERIVED="$(agent-disk-guard cache-path derived MyApp "$PWD")"
SPM="$(agent-disk-guard cache-path spm MyApp)"
xcodebuild build-for-testing -scheme MyApp -derivedDataPath "$DERIVED" -clonedSourcePackagesDirPath "$SPM"
```

Store visual captures / `.xcresult` runs under:

```bash
RUN_DIR="$(agent-disk-guard cache-path runs MyApp "ui-lane/$(date +%Y%m%d-%H%M%S)")"
```

And add the drop-in pre-commit guard to prevent multi-GB capture folders from entering git history:

```bash
cp templates/pre-commit-size-guard.sh /path/to/repo/.git/hooks/pre-commit
chmod +x /path/to/repo/.git/hooks/pre-commit
```

---

## Companion Open-Source Tools (Optional, Auto-Detected)

`agent-disk-guard` works standalone with stock macOS tools, and unlocks extra superpowers when paired with:

- **[`git-twig`](https://github.com/leostera/git-twig)** by Leandro Ostera — verified copy-on-write git worktrees across macOS APFS, Linux XFS/Btrfs, and Windows 11 Dev Drive ReFS (`brew install leostera/git-twig/git-twig`, `scoop`, or `npm i -g git-twig`).
- **`simlock`** (optional, macOS/iOS developers) — isolated simulator lease pools with automatic idle shutdown/delete TTLs and zero-lease deferred cutover onto external SSDs.
- **[SkillCanary](https://github.com/abeburnett/canary)** — pre-context security gate for AI skills (quarantines packages, scans raw UTF-8 + invisible Unicode + hidden HTML comments + runs an isolated zero-tool AI review with a native macOS live progress HUD and cross-platform support). `skills/agent-disk-guard` passes `canary check` with `LIKELY_SAFE` (`score 0`).

---

## Commands Reference

| Command | What it does |
| --- | --- |
| `agent-disk-guard audit [--json]` | Read-only forensic scan across all 6 agent-era disk multipliers |
| `agent-disk-guard reclaim [--dry-run] --all` | Live-safe allowlisted cache reclamation (`lsof` + active-build + mtime guarded) |
| `agent-disk-guard cache-path <derived\|spm\|runs> <repo> [dir]` | Resolve centralized BuildCache / shared SPM / Runs paths (fail-fast if external SSD unmounted) |
| `agent-disk-guard prune-captures [--dry-run]` | Enforce `--keep-last`, `--max-age-days`, and `--max-gb` bounds on captures & `.xcresult` runs |
| `agent-disk-guard archive-logs [--compress] [--dry-run]` | SHA-256 archive >30d agent logs to external SSD (Dual-Drive) or lossless gzip (Single-Drive) |
| `agent-disk-guard check [--require-external]` | Preflight disk headroom & mount guard for build scripts and `SessionStart` hooks |
| `agent-disk-guard simlock-cutover [--configure] [--wait] [--delete-old-root]` | Owner-initiated zero-lease cutover of Simlock's iOS device root onto an external SSD (preserves staged old root unless `--delete-old-root` is passed) |
| `agent-disk-guard janitor [--dry-run]` | Daily LaunchAgent routine (`reclaim --janitor`, `prune-captures`, `archive-logs`, `git worktree prune`) |
| `agent-disk-guard setup [--single-drive \| --external-drive DIR] [--install-janitor]` | Detect hardware profile, write config, and optionally install the daily 04:15 LaunchAgent |
| `agent-disk-guard doctor` | Display mode, volume headroom, companion tools, and LaunchAgent status |

---

## Why We Built This

This toolkit came out of a real 1 TB MacBook Pro repeatedly hitting **99% full (13.6 GiB free)** while running multiple concurrent Claude Code, Codex, Xcode, and Playwright workflows. Earlier piecemeal cleanups recovered a few gigabytes here and there, only for disk space to refill within days because active sessions could not all be paused at once and prompt-only instructions did not change default build paths or worktree commands.

Co-designed and built by **Abe Burnett** and **Gemini (Google DeepMind / Antigravity)**, the full architecture recovered **188.8 GiB in one live pass (13.6 → 202.4 GiB free) without killing a single active agent session**, then locked the gains in with hooks, fail-fast external-drive guards, capture retention caps, and a daily LaunchAgent. See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the full concurrency-safety design.

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [`LICENSE`](LICENSE).
