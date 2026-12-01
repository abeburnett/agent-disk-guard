#!/usr/bin/env python3
"""Cross-platform PreToolUse (Bash) guard: redirect raw `git worktree add` to `git twig new`.

Parses shell command segments respecting quotes, escapes, subshells, and git global
options so quoted documentation never false-positives and chained commands cannot
spoof `--no-checkout` or `--help`.
"""
import json
import os
import shlex
import shutil
import sys

# Git global options that consume the immediately following argument token
GIT_GLOBAL_OPTS_WITH_ARG = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--config-env",
    "--list-cmds",
}

COMMAND_SEPARATORS = {";", "&&", "||", "|", "&", "\n", "(", ")"}


def _split_shell_segments(cmd: str) -> list[list[str]]:
    """Split a shell command string into executable command argument lists while
    respecting single/double quotes and backslash escapes. Also extracts nested
    `$(...)` and backtick subshells recursively."""
    segments: list[list[str]] = []
    cur: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)

    def flush_tok() -> None:
        if buf:
            cur.append("".join(buf))
            buf.clear()

    def flush_seg() -> None:
        flush_tok()
        if cur:
            segments.append(list(cur))
            cur.clear()

    while i < n:
        ch = cmd[i]
        if in_single:
            if ch == "'":
                in_single = False
            else:
                buf.append(ch)
            i += 1
            continue

        if in_double:
            if ch == "\\" and i + 1 < n:
                buf.append(cmd[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
                i += 1
                continue
            # Extract nested $(...) inside double quotes
            if ch == "$" and i + 1 < n and cmd[i + 1] == "(":
                depth = 1
                j = i + 2
                while j < n and depth > 0:
                    if cmd[j] == "(":
                        depth += 1
                    elif cmd[j] == ")":
                        depth -= 1
                    j += 1
                inner = cmd[i + 2 : j - 1] if depth == 0 else cmd[i + 2 :]
                segments.extend(_split_shell_segments(inner))
                buf.append("$(...)")
                i = j
                continue
            buf.append(ch)
            i += 1
            continue

        # Unquoted context
        if ch == "\\" and i + 1 < n:
            buf.append(cmd[i + 1])
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "$" and i + 1 < n and cmd[i + 1] == "(":
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if cmd[j] == "(":
                    depth += 1
                elif cmd[j] == ")":
                    depth -= 1
                j += 1
            inner = cmd[i + 2 : j - 1] if depth == 0 else cmd[i + 2 :]
            segments.extend(_split_shell_segments(inner))
            flush_tok()
            i = j
            continue
        if ch == "`":
            j = cmd.find("`", i + 1)
            if j != -1:
                segments.extend(_split_shell_segments(cmd[i + 1 : j]))
                flush_tok()
                i = j + 1
                continue
        if ch in (" ", "\t", "\r"):
            flush_tok()
            i += 1
            continue
        if ch in (";", "\n", "(", ")"):
            flush_seg()
            i += 1
            continue
        if ch in ("&", "|"):
            flush_seg()
            if i + 1 < n and cmd[i + 1] == ch:
                i += 2
            else:
                i += 1
            continue
        if ch == "#" and not buf:
            # Shell comment to end of line
            nl = cmd.find("\n", i)
            if nl == -1:
                break
            flush_seg()
            i = nl + 1
            continue
        buf.append(ch)
        i += 1

    flush_seg()
    return segments


def _is_raw_git_worktree_add(tokens: list[str]) -> bool:
    """Return True if a single shell command segment invokes `git ... worktree add`
    without `--no-checkout`, `--help`, or `-h` on THAT invocation."""
    idx = 0
    # Skip leading env assignments like FOO=1 and wrappers like `env` / `command`
    while idx < len(tokens):
        t = tokens[idx]
        if "=" in t and not t.startswith("-") and t.split("=", 1)[0].isidentifier():
            idx += 1
            continue
        if t in ("command", "env"):
            idx += 1
            continue
        break
    if idx >= len(tokens):
        return False

    exe = os.path.basename(tokens[idx]).lower()
    if exe not in ("git", "git.exe"):
        return False
    idx += 1

    # Consume git global options before the subcommand
    while idx < len(tokens):
        t = tokens[idx]
        if t in GIT_GLOBAL_OPTS_WITH_ARG:
            idx += 2
            continue
        if t.startswith(("-C", "-c")) and len(t) > 2:
            idx += 1
            continue
        if t.startswith("--") and "=" in t:
            idx += 1
            continue
        if t.startswith("-"):
            idx += 1
            continue
        break

    if idx + 1 >= len(tokens):
        return False
    if tokens[idx] != "worktree" or tokens[idx + 1] != "add":
        return False

    sub_args = tokens[idx + 2 :]
    if any(arg in ("--no-checkout", "--help", "-h") for arg in sub_args):
        return False
    return True


def should_block_command(cmd: str) -> bool:
    if not isinstance(cmd, str) or "worktree" not in cmd:
        return False
    for seg in _split_shell_segments(cmd):
        if _is_raw_git_worktree_add(seg):
            return True
    return False


def main() -> int:
    if not shutil.which("git-twig"):
        return 0
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    if not isinstance(payload, dict):
        return 0
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0
    cmd = tool_input.get("command") or ""
    if not should_block_command(cmd):
        return 0
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "Blocked raw `git worktree add` because `git-twig` is installed. "
                "Use `git twig new -b <branch> <path> [start-point]` (or `git twig new --detach <path> <ref>`) "
                "so your filesystem (APFS / XFS / Btrfs / ReFS Dev Drive) clones unchanged files copy-on-write."
            ),
        }
    }
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
