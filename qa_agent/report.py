"""Human-readable (and PR-comment-friendly) rendering of a run report."""
from __future__ import annotations

ICON = {"pass": "PASS", "fail": "FAIL", "blocked": "BLOCKED"}


def _line(e: dict, failures: dict, width: int = 110) -> str:
    f = failures.get(e["id"], {})
    tag = f" [{f['class']}]" if f.get("class") else ""
    msg = (f.get("message") or e.get("reason") or "").strip().splitlines()
    first = msg[0][:width] if msg else ""
    extra = f" - {first}" if first else ""
    return f"  - {e['id']}{tag}{extra}"


def render(rep: dict, limit: int = 15) -> str:
    c = rep["counts"]
    out = [
        f"QA verdict: {ICON[rep['verdict']]}   run {rep['run_id']}   "
        f"{(rep['git'].get('sha') or 'no-git')[:8]} on {rep['git'].get('branch') or '-'}",
        f"Tests: {c['total']} total, {c['passed']} passed, {c['failed']} failed, {c['error']} errors, "
        f"{c['skipped']} skipped. Baseline: "
        + (f"{rep['baseline']['run_id']} ({rep['baseline']['time']})" if rep.get("baseline") else "none"),
        "",
        "Why:",
        *[f"  * {r}" for r in rep["reasons"]],
    ]
    d, fl = rep["diff"], rep["failures"]
    sections = [
        ("NEW (failing now, not in baseline)", "new"),
        ("WORSE", "worse"),
        ("STILL OPEN (failing in baseline too)", "still_open"),
        ("FIXED since baseline", "fixed"),
        ("QUARANTINED (flaky, not gating until expiry)", "quarantined"),
        ("ENVIRONMENT (not a code verdict)", "environment"),
        ("REMOVED", "removed"),
    ]
    for title, key in sections:
        items = d.get(key, [])
        if not items:
            continue
        out += ["", f"{title}: {len(items)}"]
        for e in items[:limit]:
            line = _line(e, fl)
            if key == "worse":
                line += f"  <- {e['reason']}"
            if key == "quarantined":
                line += f"  (until {e['expires']})"
            out.append(line)
        if len(items) > limit:
            out.append(f"  ... and {len(items) - limit} more (use --format json)")
    need = [i for i, f in fl.items() if f.get("needs_judgment")]
    if need:
        out += ["", "Needs a human/agent judgment (possible stale expectation):"]
        out += [f"  - {i}" for i in need[:limit]]
    if rep.get("warnings"):
        out += ["", "Warnings:"] + [f"  ! {w}" for w in rep["warnings"][:limit]]
    if rep.get("test_output_tail"):
        out += ["", "Test output tail:", rep["test_output_tail"]]
    out += ["", f"history head: {rep['history_head'][:16]}  (log it in CI to anchor the audit trail)"]
    return "\n".join(out)
