# Storage & Worktree Working Agreement (Agent Snippet)

Include or reference this file from `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, or `~/.gemini/GEMINI.md`:

- **Worktrees:** Create worktrees with `git twig new` (APFS copy-on-write), not raw `git worktree add` (except `--no-checkout` sparse checkouts).
- **Build caches & SPM:** Route `DerivedData`, shared `-clonedSourcePackagesDirPath`, and capture/proof outputs through `agent-disk-guard cache-path` rather than scattering per-worktree `build/DerivedData` or random `~/Library/Developer/Xcode/DerivedData` folders. Stop and alert the user if a configured external SSD is unmounted (`exit 2`).
- **Safe cache reclamation:** Never use `rm -rf` to clear disk space. Run `agent-disk-guard reclaim --all` (allowlisted, `lsof` + active-build + mtime guarded) and check headroom with `agent-disk-guard check`.
- **Captures & git hygiene:** Keep screenshot/proof/`.xcresult` outputs under `agent-disk-guard cache-path runs <repo> <lane>` and prune with `agent-disk-guard prune-captures`. Never commit bulk screenshots, logs, or `.xcresult` archives to git.
- **Simulators:** If `simlock` is installed, lease simulators through `simlock` and never run `xcrun simctl` directly or restart `simlockd` while leases are active.
