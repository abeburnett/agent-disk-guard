#!/usr/bin/env bash
# Drop-in git pre-commit hook: prevent accidental commits of multi-MB captures,
# .xcresult bundles, or bulk evidence folders that multiply across every worktree.
#
# Install:
#   cp templates/pre-commit-size-guard.sh .git/hooks/pre-commit && chmod +x .git/hooks/pre-commit
# Override limits:
#   MAX_FILE_KB=5120 MAX_TOTAL_STAGED_KB=25600 git commit ...
set -euo pipefail

MAX_FILE_KB="${MAX_FILE_KB:-5120}"          # 5 MiB single file limit
MAX_TOTAL_STAGED_KB="${MAX_TOTAL_STAGED_KB:-25600}"  # 25 MiB single commit limit

total_bytes=0
failed=0

while IFS= read -r -d '' path; do
  # Block Xcode result bundles and DerivedData outright
  if [[ "$path" == *.xcresult/* || "$path" == */DerivedData/* || "$path" == DerivedData/* ]]; then
    echo "pre-commit-size-guard: REFUSED build/result artifact: $path" >&2
    failed=1
    continue
  fi
  bytes="$(git cat-file -s ":$path" 2>/dev/null || echo 0)"
  kb=$(( (bytes + 1023) / 1024 ))
  total_bytes=$(( total_bytes + bytes ))
  if (( kb > MAX_FILE_KB )); then
    echo "pre-commit-size-guard: REFUSED $path (${kb} KiB > ${MAX_FILE_KB} KiB limit). Store captures via \`agent-disk-guard cache-path runs\` instead." >&2
    failed=1
  fi
done < <(git diff --cached --name-only --diff-filter=AM -z)

total_kb=$(( (total_bytes + 1023) / 1024 ))
if (( total_kb > MAX_TOTAL_STAGED_KB )); then
  echo "pre-commit-size-guard: REFUSED commit total ${total_kb} KiB > ${MAX_TOTAL_STAGED_KB} KiB limit. Offload bulk media/evidence outside git." >&2
  failed=1
fi

exit "$failed"
