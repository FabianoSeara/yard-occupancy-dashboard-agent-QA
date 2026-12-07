"""Minimal MCP server (stdio, newline-delimited JSON-RPC, stdlib only).

Lets other agents ask the QA judge for facts and the final verdict. The tools are read-only;
``qa_run`` (which executes the project's test command) exists only with ``--allow-run``.
The repository is fixed at startup (``--repo`` / ``QA_REPO`` / cwd): callers can't point it elsewhere.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading

from . import __version__, engine
from .state import Store, parse_iso, utcnow

SERVER_INFO = {"name": "qa-agent", "version": __version__}
DEFAULT_PROTOCOL = "2025-06-18"
_lock = threading.Lock()


def _schema(props: dict | None = None) -> dict:
    return {"type": "object", "properties": props or {}, "additionalProperties": False}


def tool_defs(allow_run: bool) -> list[dict]:
    ro = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}
    tools = [
        {"name": "qa_verdict", "annotations": ro, "inputSchema": _schema(),
         "description": "Final CI-gate verdict of the latest QA run: pass | fail | blocked, with reasons, "
                        "exit code, and whether the verdict is stale for the current git HEAD."},
        {"name": "qa_status", "annotations": ro, "inputSchema": _schema(),
         "description": "Full facts of the latest run: counts, diff vs baseline (new / still_open / fixed / worse / "
                        "quarantined / environment) and per-failure classification (real, flaky, "
                        "stale_expectation, environment) with evidence."},
        {"name": "qa_history", "annotations": ro,
         "inputSchema": _schema({"limit": {"type": "integer", "minimum": 1, "maximum": 100}}),
         "description": "Recent run and event records from the hash-chained audit history."},
        {"name": "qa_quarantine", "annotations": ro, "inputSchema": _schema(),
         "description": "Quarantined (flaky) tests with expiry. Active entries are excluded from gating."},
        {"name": "qa_audit", "annotations": ro, "inputSchema": _schema(),
         "description": "Verify the integrity of the run history hash chain."},
    ]
    if allow_run:
        tools.append({
            "name": "qa_run",
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
            "inputSchema": _schema({"strict": {"type": "boolean"}}),
            "description": "Execute the project's configured test command, classify, diff against the baseline "
                           "and return the verdict. Runs project code; may take a while.",
        })
    return tools


def _latest(store: Store) -> dict | None:
    latest = store.read("latest.json")
    if latest:
        latest.pop("tests", None)
    return latest


def call_tool(store: Store, name: str, args: dict, allow_run: bool) -> dict:
    if name == "qa_verdict":
        latest = _latest(store)
        if not latest:
            return {"verdict": "blocked", "exit_code": 2, "reasons": ["no QA run recorded yet"], "stale": True}
        head = engine.git_info(store.repo)["sha"]
        age = int((utcnow() - parse_iso(latest["time"])).total_seconds())
        stale = bool(head and latest["git"].get("sha") and head != latest["git"]["sha"])
        return {"verdict": latest["verdict"], "exit_code": latest["exit_code"], "reasons": latest["reasons"],
                "run_id": latest["run_id"], "time": latest["time"], "age_seconds": age,
                "run_sha": latest["git"].get("sha"), "head_sha": head, "stale": stale,
                "history_head": latest["history_head"]}
    if name == "qa_status":
        return _latest(store) or {"error": "no QA run recorded yet"}
    if name == "qa_history":
        return {"records": store.history(int(args.get("limit", 10)))}
    if name == "qa_quarantine":
        active = store.active_quarantine()
        return {"entries": [{"test": t, "active": t in active, **v} for t, v in sorted(store.quarantine().items())]}
    if name == "qa_audit":
        return store.audit()
    if name == "qa_run" and allow_run:
        rep = engine.execute(store.repo, strict=bool(args.get("strict")), actor="mcp")
        rep.pop("test_output_tail", None)
        return rep
    raise KeyError(name)


def handle(msg: dict, store: Store, allow_run: bool) -> dict | None:
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:  # notification (e.g. notifications/initialized): never answer
        return None
    def ok(result): return {"jsonrpc": "2.0", "id": mid, "result": result}
    def err(code, text): return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if method == "initialize":
        version = (msg.get("params") or {}).get("protocolVersion") or DEFAULT_PROTOCOL
        return ok({"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": SERVER_INFO,
                   "instructions": "Ask for qa_verdict to gate a merge; qa_status for the facts behind it."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": tool_defs(allow_run)})
    if method == "tools/call":
        params = msg.get("params") or {}
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in {t["name"] for t in tool_defs(allow_run)}:
            return err(-32602, f"unknown tool: {name}")
        try:
            with _lock:
                data = call_tool(store, name, args, allow_run)
            return ok({"content": [{"type": "text", "text": json.dumps(data, indent=2, sort_keys=True)}],
                       "isError": False})
        except Exception as exc:  # tool errors are reported in-band so the agent can see them
            return ok({"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], "isError": True})
    return err(-32601, f"method not found: {method}")  # also how we answer a `server/discover` probe


def serve(store: Store, allow_run: bool) -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            resp = handle(msg, store, allow_run) if isinstance(msg, dict) else None
        if resp is not None:
            sys.stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
            sys.stdout.flush()


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="qa_agent.mcp_server")
    p.add_argument("--repo", default=os.environ.get("QA_REPO", "."))
    p.add_argument("--allow-run", action="store_true", help="expose qa_run (executes the test command)")
    a = p.parse_args(argv)
    print(f"qa-agent MCP server on {a.repo} (run {'enabled' if a.allow_run else 'disabled'})", file=sys.stderr)
    serve(Store(a.repo), a.allow_run)


if __name__ == "__main__":
    main()
