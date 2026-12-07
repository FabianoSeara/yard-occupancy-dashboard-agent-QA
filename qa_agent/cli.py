"""Command line interface.  Exit codes: 0 pass, 1 fail, 2 blocked, 64 usage error."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import engine, report
from .state import Store

# Windows usually has `python`, not `python3`.
PYTHON = "python" if os.name == "nt" else "python3"
PYTEST_CMD = PYTHON + " -m pytest -q -p no:cacheprovider --junitxml={junit}"


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # keep exit code 2 reserved for "blocked"
        self.print_usage(sys.stderr)
        self.exit(64, f"{self.prog}: error: {message}\n")


def _detect(repo: Path) -> dict:
    cfg: dict = {}
    pkg = repo / "package.json"
    pyproject = repo / "pyproject.toml"
    if pkg.exists() and "jest-junit" in pkg.read_text():
        cfg = {"test_command": "npx jest --ci --reporters=default --reporters=jest-junit",
               "env": {"JEST_JUNIT_OUTPUT_FILE": "{junit}"}}
    elif (repo / "pytest.ini").exists() or (repo / "conftest.py").exists() or (repo / "tests").is_dir() \
            or any(repo.glob("test_*.py")) or any(repo.glob("*_test.py")) \
            or (pyproject.exists() and "[tool.pytest" in pyproject.read_text()):
        cfg = {"test_command": PYTEST_CMD}
    return cfg


def _out(data, fmt: str, text: str | None = None) -> None:
    print(json.dumps(data, indent=2, sort_keys=True) if fmt == "json" or text is None else text)


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="qa_agent", description="Read-only QA judge with memory of previous runs.")
    p.add_argument("--repo", default=os.environ.get("QA_REPO", "."), help="repository root (default: .)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="create .qa/config.json and detect the test command")
    s.add_argument("--test-command")

    s = sub.add_parser("run", help="run tests (or ingest JUnit), compare with baseline, print verdict")
    s.add_argument("--junit", help="judge an existing JUnit XML instead of running tests")
    s.add_argument("--strict", action="store_true", help="also fail on still-open failures")
    s.add_argument("--promote", action="store_true", help="make this run the baseline if the verdict is pass")
    s.add_argument("--reruns", type=int, help="override the flaky-probe rerun count")
    s.add_argument("--format", choices=("text", "json"), default="text")

    s = sub.add_parser("recheck", help="re-judge the last JUnit file without re-running tests (after `judge`)")
    s.add_argument("--strict", action="store_true")
    s.add_argument("--format", choices=("text", "json"), default="text")

    s = sub.add_parser("status", help="show the latest report from memory")
    s.add_argument("--format", choices=("text", "json"), default="text")

    sub.add_parser("verdict", help="print the latest verdict; exit code is the gate")
    sub.add_parser("baseline", help="accept the latest run as the new baseline (human decision)")

    s = sub.add_parser("quarantine", help="list / add / release quarantined tests")
    qs = s.add_subparsers(dest="qcmd", required=True)
    qs.add_parser("list")
    a = qs.add_parser("add")
    a.add_argument("test_id")
    a.add_argument("--days", type=int)
    a.add_argument("--reason", required=True)
    r = qs.add_parser("release")
    r.add_argument("test_id")

    s = sub.add_parser("judge", help="record a classification for a failing test (needs a reason)")
    s.add_argument("test_id")
    s.add_argument("--as", dest="klass", required=True, choices=engine.CLASSES)
    s.add_argument("--reason", required=True)

    s = sub.add_parser("history", help="show recent runs and events")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--format", choices=("text", "json"), default="text")

    sub.add_parser("audit", help="verify the hash chain of .qa/history.jsonl")
    return p


def _show_report(rep: dict, fmt: str) -> int:
    _out(rep, fmt, report.render(rep))
    return rep["exit_code"]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo = Path(args.repo).resolve()
    store = Store(repo)
    actor = os.environ.get("QA_ACTOR", "cli")
    try:
        if args.cmd == "init":
            store.dir.mkdir(exist_ok=True)
            cfg_path = store.dir / "config.json"
            if cfg_path.exists():
                print(f"{cfg_path} already exists; leaving it alone.")
            else:
                cfg = {"test_command": args.test_command} if args.test_command else _detect(repo)
                store.write("config.json", cfg or {"test_command": None})
                print(f"wrote {cfg_path}: {json.dumps(cfg or {'test_command': None})}")
                if not cfg.get("test_command"):
                    print("Could not detect a test runner. Set test_command (it must write JUnit XML to {junit}).")
            gi = store.dir / ".gitignore"
            if not gi.exists():
                gi.write_text("latest.json\ntmp/\n")
            print("Next: `python3 -m qa_agent run`, triage, then `python3 -m qa_agent baseline`.")
            return 0

        if args.cmd in ("run", "recheck"):
            junit = getattr(args, "junit", None)
            if args.cmd == "recheck":
                cfg = store.config()
                p = Path(cfg["junit_path"]) if cfg.get("junit_path") else store.dir / "tmp" / "junit.xml"
                junit = str(p if p.is_absolute() else repo / p)
            rep = engine.execute(repo, junit=junit, strict=args.strict, promote=getattr(args, "promote", False),
                                 reruns=getattr(args, "reruns", None), actor=actor)
            return _show_report(rep, args.format)

        if args.cmd == "status":
            latest = store.read("latest.json")
            if not latest:
                print("no run recorded yet", file=sys.stderr)
                return 64
            latest.pop("tests", None)
            return _show_report(latest, args.format)

        if args.cmd == "verdict":
            latest = store.read("latest.json")
            if not latest:
                print("blocked: no run recorded yet")
                return 2
            print(f"{latest['verdict']}: " + "; ".join(latest["reasons"][:3]))
            return latest["exit_code"]

        if args.cmd == "baseline":
            b = engine.promote_baseline(store, actor=actor)
            print(f"baseline set from run {b['run_id']}: {len(b['failing'])} known gating failure(s), "
                  f"{len(b['tests'])} tests")
            return 0

        if args.cmd == "quarantine":
            if args.qcmd == "list":
                q = store.quarantine()
                active = store.active_quarantine()
                for tid, v in sorted(q.items()):
                    state = "ACTIVE " if tid in active else "expired"
                    print(f"{state} {tid}  until {v['expires']}  x{v.get('count', 1)}  {v.get('reason', '')}")
                if not q:
                    print("quarantine is empty")
                return 0
            if args.qcmd == "add":
                e = engine.quarantine_add(store, args.test_id, args.days or store.config()["quarantine_days"],
                                          args.reason, actor)
                print(f"quarantined {args.test_id} until {e['expires']}")
                return 0
            ok = engine.quarantine_release(store, args.test_id, actor)
            print("released" if ok else "not quarantined")
            return 0 if ok else 64

        if args.cmd == "judge":
            j = engine.judge(store, args.test_id, args.klass, args.reason, actor)
            print(f"recorded: {args.test_id} is {j['class']}. Run `qa_agent recheck` to refresh the verdict.")
            return 0

        if args.cmd == "history":
            recs = store.history(args.limit)
            if args.format == "json":
                print(json.dumps(recs, indent=2))
                return 0
            for r in recs:
                if r.get("type") == "run":
                    c = r["counts"]
                    print(f"{r['time']}  run    {r['verdict']:<7} {r['run_id']}  "
                          f"{c['failed'] + c['error']} failing / {c['total']}  new={len(r['diff']['new'])} "
                          f"open={len(r['diff']['still_open'])} fixed={len(r['diff']['fixed'])} "
                          f"worse={len(r['diff']['worse'])} quarantined={len(r['diff']['quarantined'])}")
                else:
                    print(f"{r.get('time', '?')}  event  {r.get('event', r.get('type'))}  "
                          f"{r.get('test', r.get('run_id', ''))}  {r.get('reason', '')}")
            return 0

        if args.cmd == "audit":
            a = store.audit()
            print(json.dumps(a, indent=2))
            return 0 if a["ok"] else 1

    except (engine.ConfigError, OSError) as exc:
        print(f"qa_agent: {exc}", file=sys.stderr)
        return 64
    return 64


if __name__ == "__main__":
    sys.exit(main())
