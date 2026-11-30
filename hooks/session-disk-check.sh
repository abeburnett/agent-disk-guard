#!/usr/bin/env bash
# SessionStart advisory hook: warn early when internal SSD headroom drops below
# the configured threshold or when a configured external SSD is unmounted.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLI="${AGENT_DISK_GUARD_BIN:-$(command -v agent-disk-guard 2>/dev/null || echo "$SCRIPT_DIR/../bin/agent-disk-guard")}"
[ -x "$CLI" ] || exit 0

"$CLI" check 2>&1 || true
exit 0
