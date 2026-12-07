"""Run (or ingest) tests, classify failures, diff against the baseline, decide the verdict.

Read-only with respect to the project: the only thing written is ``.qa/``. The test command
itself is the project's own and is checked for side effects on the git working tree.
"""
from __future__ import annotations

import hashlib
import os
import re
import shlex
import subprocess
import time
from collections import Counter
from datetime import timedelta
from pathlib import Path
from typing import Any

from . import state
from .junit import JunitError, parse
from .state import Store, iso, parse_iso

FAIL = ("failed", "error")
EXIT = {"pass": 0, "fail": 1, "blocked": 2}
CLASSES = ("real", "flaky", "stale_expectation", "environment")

BUILTIN_ENV_PATTERNS = [
    r"command not found", r"ECONNREFUSED", r"ECONNRESET", r"ETIMEDOUT", r"ENOTFOUND", r"EAI_AGAIN",
    r"Connection refused", r"Connection reset by peer", r"Name or service not known",
    r"Temporary failure in name resolution", r"No space left on device", r"ENOSPC",
    r"Too many open files", r"Read timed out", r"Max retries exceeded",
    r"503 Service Unavailable", r"Cannot connect to the Docker daemon",
]
_PY_MODULE = re.compile(r"No module named '([\w.]+)'")
_JS_MODULE = re.compile(r"Cannot find module '([^']+)'")
ASSERT_RE = re.compile(r"AssertionError|\bassert\b|[Ee]xpected|!=|toBe|toEqual|not equal")
TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__|specs?)/|(^|/)test_[^/]*\.py$|_test\.(py|go|rb)$|\.(test|spec)\.[cm]?[jt]sx?$"
)
DOC_RE = re.compile(r"\.(md|rst|txt)$")


class ConfigError(Exception):
    pass


# --------------------------------------------------------------------------- git helpers
def _git(repo: Path, *args: str) -> str | None:
    try:
        p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def git_info(repo: Path) -> dict:
    sha = _git(repo, "rev-parse", "HEAD")
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return {"sha": sha.strip() if sha else None, "branch": branch.strip() if branch else None}


def tree_snapshot(repo: Path) -> dict[str, tuple[int, int]] | None:
    """{path: (size, mtime_ns)} of everything git considers changed/untracked (ignores .qa/)."""
    out = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if out is None:
        return None
    snap: dict[str, tuple[int, int]] = {}
    parts = out.split("\0")
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        xy, path = entry[:2], entry[3:]
        if xy[0] in "RC":
            i += 1  # skip the "original path" token
        if path.startswith(state.STATE_DIR + "/"):
            continue
        try:
            st = (repo / path).stat()
            snap[path] = (st.st_size, st.st_mtime_ns)
        except OSError:
            snap[path] = (-1, -1)  # deleted
    return snap


def changed_files_since(repo: Path, sha: str | None) -> set[str]:
    if not sha:
        return set()
    out = _git(repo, "diff", "--name-only", sha)
    return {line for line in (out or "").splitlines() if line}


# --------------------------------------------------------------------------- classification
def signature(message: str) -> str:
    m = re.sub(r"0x[0-9a-fA-F]+", "0x", message or "")
    m = re.sub(r"(?:[A-Za-z]:)?(?:[\\/][\w.\-@+]+)+", "<path>", m)
    m = re.sub(r"\d+", "N", m)
    return hashlib.sha1(m.strip()[:300].encode()).hexdigest()[:12]


def _first_party(repo: Path, top: str) -> bool:
    return any((repo / p).exists() for p in (top, top + ".py", f"src/{top}", f"src/{top}.py"))


def looks_environmental(repo: Path, message: str, extra: list[str]) -> str | None:
    """Return a short reason if the failure message points at the environment, not the code."""
    m = _PY_MODULE.search(message)
    if m and not _first_party(repo, m.group(1).split(".")[0]):
        return f"missing third-party module '{m.group(1)}' (dependency not installed?)"
    m = _JS_MODULE.search(message)
    if m and not m.group(1).startswith((".", "/", "@/", "~")):
        return f"cannot resolve package '{m.group(1)}' (dependency not installed?)"
    for pat in BUILTIN_ENV_PATTERNS + list(extra):
        if re.search(pat, message):
            return f"message matches environment pattern /{pat}/"
    return None


def _flips(history: list[dict], test_id: str, window: int) -> int:
    runs = [r for r in history if r.get("type") == "run" and r.get("counts", {}).get("total", 0) > 0][-window:]
    seq = [test_id in r.get("failed", {}) for r in runs] + [True]  # the current run is failing
    return sum(1 for a, b in zip(seq, seq[1:]) if a != b)


def classify(repo: Path, cfg: dict, results: dict[str, dict], store: Store, rerun_passed: set[str],
             changed: set[str], now) -> tuple[dict[str, dict], dict[str, dict]]:
    """Return ({test_id: classification}, quarantine_updates)."""
    failing = {i: r for i, r in results.items() if r["status"] in FAIL}
    judgments = store.judgments()
    all_q = store.quarantine()
    history = store.history()
    sigs = {i: signature(r["message"]) for i, r in failing.items()}

    error_sigs = Counter(sigs[i] for i, r in failing.items() if r["status"] == "error")
    systemic = {s for s, c in error_sigs.items() if c >= cfg["systemic_min"] and c >= 0.5 * len(failing)}
    non_test_changed = any(not TEST_PATH_RE.search(f) and not DOC_RE.search(f) for f in changed)

    out: dict[str, dict] = {}
    q_updates: dict[str, dict] = {}
    for tid, res in failing.items():
        sig = sigs[tid]
        c: dict[str, Any] = {
            "class": "real", "reason": "", "status": res["status"], "signature": sig,
            "message": res["message"][:400], "file": res.get("file"), "duration": res["duration"],
            "quarantined": False, "quarantine_expires": None, "suspect_stale": False,
            "needs_judgment": False, "gating": True, "evidence": [],
        }
        j = judgments.get(tid)
        q = all_q.get(tid)
        q_active = bool(q and parse_iso(q["expires"]) > now)
        flaky_reason = None

        if j and j.get("signature") == sig and j["class"] != "flaky":
            c["class"], c["reason"] = j["class"], f"judged {j['class']}: {j['reason']}"
        elif j and j.get("signature") == sig and j["class"] == "flaky":
            flaky_reason = f"judged flaky: {j['reason']}"
        elif q_active:
            flaky_reason = "already quarantined"
        elif tid in rerun_passed:
            flaky_reason = "failed, then passed on rerun in the same run"
        else:
            env = looks_environmental(repo, res["message"], cfg["env_patterns"])
            if env:
                c["class"], c["reason"] = "environment", env
            elif sig in systemic:
                c["class"] = "environment"
                c["reason"] = f"{error_sigs[sig]} setup/collection errors share one signature (systemic)"
            elif _flips(history, tid, cfg["flaky_window"]) >= cfg["flaky_flips"]:
                flaky_reason = f"flipped pass/fail >= {cfg['flaky_flips']} times in the last {cfg['flaky_window']} runs"
            else:
                c["reason"] = "deterministic failure"
                if res["status"] == "failed" and ASSERT_RE.search(res["message"]) and non_test_changed \
                        and not (res.get("file") and res["file"] in changed):
                    c["suspect_stale"] = c["needs_judgment"] = True
                    c["evidence"].append("assertion failure; production code changed since baseline but the test file did not")
                    c["reason"] += " (maybe a stale expectation: read the diff and `judge` it)"

        if flaky_reason:
            c["class"], c["reason"] = "flaky", flaky_reason
            count = q.get("count", 0) if q else 0
            if q_active:
                c["quarantined"], c["quarantine_expires"] = True, q["expires"]
            elif count < cfg["max_quarantines"]:
                expires = iso(now + timedelta(days=cfg["quarantine_days"]))
                q_updates[tid] = {"since": iso(now), "expires": expires, "reason": flaky_reason,
                                  "signature": sig, "count": count + 1}
                c["quarantined"], c["quarantine_expires"] = True, expires
            else:
                c["reason"] += f"; quarantine budget used up ({count}x), fix or delete this test"

        if c["class"] == "environment" or c["quarantined"]:
            c["gating"] = False
        out[tid] = c
    return out, q_updates


# --------------------------------------------------------------------------- diff
def _entry(tid: str, **kw: Any) -> dict:
    return {"id": tid, **kw}


def diff_against_baseline(cfg: dict, results: dict[str, dict], cls: dict[str, dict], baseline: dict | None) -> dict:
    base_fail = (baseline or {}).get("failing", {})
    base_tests = (baseline or {}).get("tests", {})
    d: dict[str, list] = {k: [] for k in
                          ("new", "still_open", "fixed", "worse", "quarantined", "environment", "removed")}
    for tid, c in cls.items():
        if c["quarantined"]:
            d["quarantined"].append(_entry(tid, expires=c["quarantine_expires"], reason=c["reason"]))
        elif c["class"] == "environment":
            d["environment"].append(_entry(tid, reason=c["reason"]))
        else:
            b = base_fail.get(tid)
            if not b:
                d["new"].append(_entry(tid, **{"class": c["class"]}))
            elif b["status"] == "failed" and c["status"] == "error":
                d["worse"].append(_entry(tid, reason="failure escalated to an error", gating=True,
                                         **{"class": c["class"]}))
            else:
                d["still_open"].append(_entry(tid, **{"class": c["class"],
                                                      "changed": b.get("sig") != c["signature"]}))
    for tid, b in base_fail.items():
        cur = results.get(tid)
        if cur is None:
            d["removed"].append(_entry(tid, reason="was failing in baseline, no longer present"))
        elif cur["status"] == "passed":
            d["fixed"].append(_entry(tid))
        elif cur["status"] == "skipped":
            d["worse"].append(_entry(tid, reason="failing test is now skipped (hidden, not fixed)", gating=False))
    for tid, (bstatus, bdur) in base_tests.items():
        cur = results.get(tid)
        if not cur or bstatus != "passed":
            continue
        if cur["status"] == "skipped":
            d["worse"].append(_entry(tid, reason="was passing, now skipped", gating=False))
        elif cur["status"] == "passed" and bdur > 0 \
                and cur["duration"] >= cfg["slow_factor"] * bdur \
                and cur["duration"] - bdur >= cfg["slow_min_seconds"]:
            d["worse"].append(_entry(tid, reason=f"slower: {bdur:.2f}s -> {cur['duration']:.2f}s", gating=False))
    return d


# --------------------------------------------------------------------------- verdict
def decide(diff: dict, problem: str | None, counts: dict, strict: bool) -> tuple[str, list[str]]:
    fail, blocked = [], []
    for e in diff["new"]:
        fail.append(f"new {e['class']} failure: {e['id']}")
    for e in diff["worse"]:
        if e.get("gating"):
            fail.append(f"worse: {e['id']} ({e['reason']})")
    if strict:
        for e in diff["still_open"]:
            fail.append(f"still open (strict mode): {e['id']}")
    if problem:
        blocked.append(problem)
    elif counts["total"] == 0:
        blocked.append("no tests were collected, so nothing can be judged")
    for e in diff["environment"]:
        blocked.append(f"environment issue: {e['id']} ({e['reason']})")
    if fail:
        return "fail", fail + [f"(also blocked) {b}" for b in blocked]
    if blocked:
        return "blocked", blocked
    return "pass", ["no new or worse gating failures versus the baseline"]


# --------------------------------------------------------------------------- running tests
def _run_suite(repo: Path, cfg: dict, junit_path: Path) -> dict:
    if not cfg.get("test_command"):
        raise ConfigError("no test_command configured: run `qa_agent init` or edit .qa/config.json, "
                          "or pass --junit FILE to judge an existing JUnit report")
    quoted = shlex.quote(str(junit_path))
    argv = shlex.split(cfg["test_command"].replace("{junit}", quoted))
    env = {**os.environ, **{k: str(v).replace("{junit}", str(junit_path)) for k, v in cfg["env"].items()}}
    junit_path.parent.mkdir(parents=True, exist_ok=True)
    if junit_path.exists():
        junit_path.unlink()
    t0 = time.time()
    try:
        p = subprocess.run(argv, cwd=repo, env=env, capture_output=True, text=True, timeout=cfg["timeout_seconds"])
        return {"exit_code": p.returncode, "seconds": round(time.time() - t0, 2),
                "tail": (p.stdout + p.stderr)[-1500:], "problem": None}
    except subprocess.TimeoutExpired:
        return {"exit_code": None, "seconds": cfg["timeout_seconds"], "tail": "",
                "problem": f"test command timed out after {cfg['timeout_seconds']}s"}
    except OSError as exc:
        return {"exit_code": None, "seconds": 0, "tail": "",
                "problem": f"test command could not start: {exc} (environment issue)"}


def _mutations(before: dict | None, after: dict | None) -> list[str]:
    if before is None or after is None:
        return []
    return sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))


# --------------------------------------------------------------------------- main entry point
def execute(repo: str | os.PathLike, junit: str | None = None, strict: bool = False, promote: bool = False,
            reruns: int | None = None, actor: str = "cli") -> dict:
    store = Store(repo)
    repo = store.repo
    cfg = store.config()
    now = state.utcnow()
    problem: str | None = None
    meta: dict[str, Any] = {}
    results: dict[str, dict] = {}
    rerun_passed: set[str] = set()
    n_reruns = cfg["reruns"] if reruns is None else reruns
    before = None if junit else tree_snapshot(repo)

    if junit:
        source = "ingest"
        try:
            results = parse(junit, repo)
        except JunitError as exc:
            problem = str(exc)
    else:
        source = "run"
        jpath = Path(cfg["junit_path"]) if cfg.get("junit_path") else store.dir / "tmp" / "junit.xml"
        jpath = jpath if jpath.is_absolute() else repo / jpath
        meta = _run_suite(repo, cfg, jpath)
        problem = meta["problem"]
        if not problem:
            try:
                results = parse(jpath, repo)
            except JunitError as exc:
                problem = f"{exc} (test command exit code {meta['exit_code']}; output tail: {meta['tail'][-300:]!r})"
        failing_ids = {i for i, r in results.items() if r["status"] in FAIL}
        if not problem and failing_ids and 0 < len(failing_ids) <= cfg["max_rerun_failures"]:
            for k in range(max(0, n_reruns)):
                rj = store.dir / "tmp" / f"junit-rerun{k}.xml"
                m2 = _run_suite(repo, cfg, rj) if not cfg.get("junit_path") else _run_suite(repo, cfg, jpath)
                try:
                    again = parse(rj if not cfg.get("junit_path") else jpath, repo)
                except JunitError:
                    break
                rerun_passed |= {i for i in failing_ids if again.get(i, {}).get("status") == "passed"}
                if rerun_passed >= failing_ids or m2["problem"]:
                    break
    mutated = _mutations(before, tree_snapshot(repo) if not junit else None)

    baseline = store.read("baseline.json")
    base_sha = baseline.get("git_sha") if baseline else None
    changed = changed_files_since(repo, base_sha)
    cls, q_updates = classify(repo, cfg, results, store, rerun_passed, changed, now)
    if q_updates:
        q = store.quarantine()
        q.update(q_updates)
        store.write("quarantine.json", q)
    diff = diff_against_baseline(cfg, results, cls, baseline)

    counts = {"total": len(results)}
    for s in ("passed", "failed", "error", "skipped"):
        counts[s] = sum(1 for r in results.values() if r["status"] == s)
    verdict, reasons = decide(diff, problem, counts, strict)

    warnings: list[str] = []
    if baseline is None:
        warnings.append("no baseline yet: every gating failure counts as new. Triage, then run `qa_agent baseline`.")
    if mutated:
        warnings.append(f"the test run modified {len(mutated)} file(s) in the working tree: {', '.join(mutated[:8])}")
    if source == "run" and meta.get("exit_code") not in (0, None) and counts["failed"] + counts["error"] == 0 and not problem:
        warnings.append(f"test command exited {meta['exit_code']} but JUnit shows no failures (collection/setup problem?)")
    for e in diff["worse"]:
        if not e.get("gating"):
            warnings.append(f"{e['id']}: {e['reason']}")
    for c_id, c in cls.items():
        if c["class"] == "flaky" and not c["quarantined"]:
            warnings.append(f"{c_id}: {c['reason']}")

    git = git_info(repo)
    run_id = now.strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(2).hex()
    failures = {i: c for i, c in cls.items()}
    record = {
        "type": "run", "run_id": run_id, "time": iso(now), "source": source,
        "git": git, "command": cfg.get("test_command") if source == "run" else f"ingest:{junit}",
        "counts": counts, "verdict": verdict, "reasons": reasons, "strict": strict,
        "baseline_run_id": baseline.get("run_id") if baseline else None,
        "failed": {i: {"status": c["status"], "sig": c["signature"], "class": c["class"],
                       "quarantined": c["quarantined"]} for i, c in failures.items()},
        "diff": {k: [e["id"] for e in v] for k, v in diff.items()},
        "problem": problem, "reruns": n_reruns if source == "run" else 0,
    }
    appended = store.append(record)

    report = {
        "run_id": run_id, "time": iso(now), "source": source, "git": git, "verdict": verdict,
        "exit_code": EXIT[verdict], "reasons": reasons, "warnings": warnings, "counts": counts,
        "baseline": {"run_id": baseline["run_id"], "time": baseline["time"]} if baseline else None,
        "diff": diff, "failures": failures, "tree_mutations": mutated, "problem": problem,
        "history_head": appended["hash"],
        "test_output_tail": meta.get("tail", "") if verdict == "blocked" else "",
    }
    store.write("latest.json", {**report, "tests": {i: [r["status"], r["duration"]] for i, r in results.items()}})

    if promote:
        if verdict == "pass":
            promote_baseline(store, actor=actor, reason="auto-promoted after passing run")
            report["baseline_promoted"] = True
        else:
            report["baseline_promoted"] = False
            report["warnings"].append("--promote ignored: verdict was not pass")
    return report


# --------------------------------------------------------------------------- memory-changing actions
def promote_baseline(store: Store, actor: str = "cli", reason: str = "manual") -> dict:
    latest = store.read("latest.json")
    if not latest or latest.get("counts", {}).get("total", 0) == 0:
        raise ConfigError("no usable latest run to promote: run `qa_agent run` first")
    failing = {i: {"status": c["status"], "sig": c["signature"], "class": c["class"]}
               for i, c in latest["failures"].items() if c["gating"]}
    base = {"run_id": latest["run_id"], "time": latest["time"], "git_sha": latest["git"]["sha"],
            "failing": failing, "tests": latest["tests"]}
    store.write("baseline.json", base)
    store.append({"type": "event", "event": "baseline", "time": iso(state.utcnow()), "by": actor,
                  "run_id": latest["run_id"], "reason": reason, "failing": len(failing)})
    return base


def quarantine_add(store: Store, test_id: str, days: int, reason: str, actor: str = "cli") -> dict:
    now = state.utcnow()
    q = store.quarantine()
    old = q.get(test_id, {})
    entry = {"since": iso(now), "expires": iso(now + timedelta(days=days)), "reason": reason,
             "signature": old.get("signature"), "count": old.get("count", 0) + 1}
    q[test_id] = entry
    store.write("quarantine.json", q)
    store.append({"type": "event", "event": "quarantine_add", "time": iso(now), "by": actor,
                  "test": test_id, "expires": entry["expires"], "reason": reason})
    return entry


def quarantine_release(store: Store, test_id: str, actor: str = "cli") -> bool:
    q = store.quarantine()
    if test_id not in q:
        return False
    q[test_id]["expires"] = iso(state.utcnow() - timedelta(seconds=1))
    store.write("quarantine.json", q)
    store.append({"type": "event", "event": "quarantine_release", "time": iso(state.utcnow()),
                  "by": actor, "test": test_id})
    return True


def judge(store: Store, test_id: str, klass: str, reason: str, actor: str = "cli") -> dict:
    if klass not in CLASSES:
        raise ConfigError(f"class must be one of {', '.join(CLASSES)}")
    if not reason.strip():
        raise ConfigError("a reason is required (it goes into the audit trail)")
    latest = store.read("latest.json") or {}
    c = latest.get("failures", {}).get(test_id)
    if not c:
        raise ConfigError(f"{test_id} is not a failing test in the latest run")
    j = {"class": klass, "signature": c["signature"], "reason": reason.strip(), "at": iso(state.utcnow()), "by": actor}
    js = store.judgments()
    js[test_id] = j
    store.write("judgments.json", js)
    store.append({"type": "event", "event": "judge", "time": j["at"], "by": actor, "test": test_id,
                  "class": klass, "reason": reason.strip()})
    if klass == "flaky":
        quarantine_add(store, test_id, store.config()["quarantine_days"], f"judged flaky: {reason.strip()}", actor)
    return j
