"""On-disk memory: config, baseline, quarantine, judgments and a hash-chained run history.

Everything lives under ``<repo>/.qa/``. This is the ONLY place the tool writes.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

STATE_DIR = ".qa"
GENESIS = "0" * 64

DEFAULT_CONFIG: dict[str, Any] = {
    "test_command": None,          # e.g. "python3 -m pytest -q --junitxml={junit}"
    "junit_path": None,            # only if your command writes JUnit somewhere fixed
    "env": {},                     # extra env vars for the test command ({junit} is substituted)
    "timeout_seconds": 900,
    "reruns": 1,                   # re-run the suite this many times when tests fail (flaky probe)
    "max_rerun_failures": 25,      # skip reruns when more tests than this fail (likely systemic)
    "quarantine_days": 7,          # how long a flaky test is quarantined
    "max_quarantines": 2,          # after this many quarantines a still-flaky test gates again
    "flaky_flips": 2,              # pass<->fail transitions in the window that imply flakiness
    "flaky_window": 10,            # number of recent runs examined for flips
    "systemic_min": 5,             # >= N identical *errors* (setup/collection) => environment issue
    "slow_factor": 3.0,            # "worse" if a passing test became this many times slower...
    "slow_min_seconds": 1.0,       # ...and at least this many seconds slower
    "env_patterns": [],            # extra regexes that mark a failure as environmental
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _digest(record: dict) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    blob = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode()).hexdigest()


class Store:
    def __init__(self, repo: str | os.PathLike) -> None:
        self.repo = Path(repo).resolve()
        self.dir = self.repo / STATE_DIR

    # ---- generic json files -------------------------------------------------
    def _path(self, name: str) -> Path:
        return self.dir / name

    def read(self, name: str, default: Any = None) -> Any:
        p = self._path(name)
        if not p.exists():
            return default
        try:
            return json.loads(p.read_text())
        except (OSError, json.JSONDecodeError):
            return default

    def write(self, name: str, data: Any) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, self._path(name))
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def config(self) -> dict[str, Any]:
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(self.read("config.json", {}) or {})
        return cfg

    # ---- quarantine ---------------------------------------------------------
    def quarantine(self) -> dict[str, dict]:
        return self.read("quarantine.json", {}) or {}

    def active_quarantine(self, now: datetime | None = None) -> dict[str, dict]:
        now = now or utcnow()
        return {k: v for k, v in self.quarantine().items() if parse_iso(v["expires"]) > now}

    # ---- judgments ----------------------------------------------------------
    def judgments(self) -> dict[str, dict]:
        return self.read("judgments.json", {}) or {}

    # ---- history (append-only, hash chained) --------------------------------
    @property
    def history_path(self) -> Path:
        return self._path("history.jsonl")

    def history(self, limit: int | None = None) -> list[dict]:
        if not self.history_path.exists():
            return []
        out = []
        for line in self.history_path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                out.append({"type": "corrupt", "raw": line[:200]})
        return out[-limit:] if limit else out

    def head(self) -> str:
        recs = self.history()
        return recs[-1].get("hash", GENESIS) if recs else GENESIS

    def append(self, record: dict) -> dict:
        self.dir.mkdir(parents=True, exist_ok=True)
        rec = dict(record)
        rec["prev_hash"] = self.head()
        rec["hash"] = _digest(rec)
        line = json.dumps(rec, sort_keys=True, separators=(",", ":"))
        with open(self.history_path, "a") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return rec

    def audit(self) -> dict:
        problems: list[str] = []
        prev = GENESIS
        recs = self.history()
        for n, rec in enumerate(recs, 1):
            if rec.get("type") == "corrupt":
                problems.append(f"line {n}: not valid JSON")
                continue
            if rec.get("prev_hash") != prev:
                problems.append(f"line {n}: prev_hash does not match previous record (record removed or reordered?)")
            if rec.get("hash") != _digest(rec):
                problems.append(f"line {n}: hash mismatch (record was edited)")
            prev = rec.get("hash", prev)
        return {"ok": not problems, "records": len(recs), "head": prev, "problems": problems}
