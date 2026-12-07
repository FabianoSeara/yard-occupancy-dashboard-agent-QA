"""Tiny JUnit-XML reader. JUnit is the lingua franca: pytest, jest-junit, go (gotestsum),
Maven/Gradle, RSpec, PHPUnit, dotnet and most CI systems can emit it."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

_RANK = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}


class JunitError(Exception):
    pass


def _guess_file(repo: Path | None, classname: str, explicit: str | None) -> str | None:
    if explicit:
        return explicit
    if not repo or not classname:
        return None
    parts = classname.split(".")
    while parts:
        cand = "/".join(parts) + ".py"
        if (repo / cand).is_file():
            return cand
        parts.pop()
    return None


def parse(path: str | Path, repo: Path | None = None) -> dict[str, dict]:
    p = Path(path)
    try:
        data = p.read_bytes()
    except OSError as exc:
        raise JunitError(f"cannot read JUnit file {p}: {exc}") from exc
    if b"<!ENTITY" in data or b"<!DOCTYPE" in data:
        raise JunitError("refusing JUnit file with DTD/entities")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise JunitError(f"invalid JUnit XML in {p}: {exc}") from exc

    results: dict[str, dict] = {}
    for tc in root.iter("testcase"):
        name = tc.get("name") or "?"
        classname = tc.get("classname") or ""
        tid = f"{classname}::{name}" if classname else name
        status, message = "passed", ""
        for child in tc:
            if child.tag in ("failure", "error", "skipped"):
                status = {"failure": "failed", "error": "error", "skipped": "skipped"}[child.tag]
                message = ((child.get("message") or "") + "\n" + (child.text or "")).strip()[:1000]
                break
        try:
            duration = float(tc.get("time") or 0)
        except ValueError:
            duration = 0.0
        entry = {
            "status": status,
            "message": message,
            "duration": duration,
            "file": _guess_file(repo, classname, tc.get("file")),
        }
        old = results.get(tid)
        if old is None or _RANK[status] > _RANK[old["status"]]:
            results[tid] = entry
    return results
