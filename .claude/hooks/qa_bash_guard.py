#!/usr/bin/env python3
"""PreToolUse hook for the qa-agent subagent: keep its Bash read-only.

Allowed: `python3 -m qa_agent <subcommand> ...` and read-only git inspection.
Blocked: everything else, any shell chaining/redirection/substitution, and baseline promotion
unless QA_ALLOW_BASELINE=1 is set in the environment. Exit code 2 = block (stderr is shown to Claude).
"""
import json
import os
import re
import shlex
import sys

META = re.compile(r"[;&|<>`$\n\\]")
GIT_OK = {"diff", "log", "show", "status", "blame", "ls-files", "rev-parse", "branch", "describe", "shortlog"}
GIT_BAD_FLAGS = {"-D", "-d", "-m", "-M", "-c", "-C", "--delete", "--move", "--copy", "--set-upstream-to",
                 "--output", "--ext-diff", "--textconv"}  # branch writers, file-writing/exec flags


def block(msg: str) -> None:
    print(f"qa-agent guard: {msg}", file=sys.stderr)
    sys.exit(2)


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        block("unreadable hook input")
    cmd = (payload.get("tool_input") or {}).get("command", "").strip()
    if META.search(cmd):
        block("shell metacharacters (; & | < > ` $ \\) are not allowed; run one plain command at a time")
    try:
        argv = shlex.split(cmd)
    except ValueError:
        block("could not parse command")
    if not argv:
        block("empty command")

    if argv[0] in ("python3", "python") and argv[1:3] == ["-m", "qa_agent"]:
        rest = argv[3:]
        if "--allow-run" in rest:
            block("qa_agent.mcp_server is not for the subagent")
        wants_baseline = (rest and rest[0] == "baseline") or "--promote" in rest
        if wants_baseline and os.environ.get("QA_ALLOW_BASELINE") != "1":
            block("accepting a baseline is a human decision; ask the user, who can set QA_ALLOW_BASELINE=1")
        return
    if argv[0] == "git":
        sub = next((a for a in argv[1:] if not a.startswith("-")), None)
        if sub in GIT_OK and not (set(argv) & GIT_BAD_FLAGS) and not any(a.startswith("--output") for a in argv):
            return
        block(f"git {sub or ''} is not on the read-only allowlist ({', '.join(sorted(GIT_OK))})")
    block("only `python3 -m qa_agent ...` and read-only git commands are allowed; use Read/Grep/Glob for files")


if __name__ == "__main__":
    main()
