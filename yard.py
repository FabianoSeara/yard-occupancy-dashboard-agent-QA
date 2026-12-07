"""Core logic for the yard occupancy report.

Everything here is a plain function that takes data in and returns data out.
That makes it easy to test (see test_yard.py) and easy to reuse later in a
web page or a dashboard.
"""

import csv
from datetime import datetime, timedelta

TIME_FORMAT = "%Y-%m-%d %H:%M"

# How many TEU (20-foot equivalent units) each block can hold.
# A 20 ft container uses 1 TEU, a 40 ft container uses 2 TEU.
# These numbers are invented. Change them to try other scenarios.
BLOCK_CAPACITY_TEU = {"A": 85, "B": 40, "C": 40, "D": 30}

DWELL_LIMIT_DAYS = 7  # containers staying longer than this are flagged
OCCUPANCY_ALERT_PCT = 90  # blocks at or above this percentage are flagged


def parse_time(text):
    """Turn '2026-12-01 09:45' into a datetime. An empty text means 'not yet' -> None."""
    text = text.strip()
    if not text:
        return None
    return datetime.strptime(text, TIME_FORMAT)


def load_containers(path):
    """Read the CSV file and return a list of dictionaries, one per container."""
    containers = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            containers.append(
                {
                    "container_id": row["container_id"],
                    "type": row["type"],
                    "size": int(row["size"]),
                    "gate_in": parse_time(row["gate_in"]),
                    "gate_out": parse_time(row["gate_out"]),
                    "block": row["block"],
                    "bay": row["bay"],
                }
            )
    return containers


def teu(size_ft):
    """A 20 ft container is 1 TEU. A 40 ft container is 2 TEU."""
    return 2 if size_ft == 40 else 1


def in_yard(containers, now):
    """Containers that have entered the gate and not left yet at the moment `now`."""
    result = []
    for c in containers:
        entered = c["gate_in"] is not None and c["gate_in"] <= now
        left = c["gate_out"] is not None and c["gate_out"] <= now
        if entered and not left:
            result.append(c)
    return result


def occupancy_by_block(containers, now, capacities=None):
    """For every block: how many containers, how many TEU, and the percentage full."""
    capacities = capacities or BLOCK_CAPACITY_TEU
    used = {block: 0 for block in capacities}
    count = {block: 0 for block in capacities}
    for c in in_yard(containers, now):
        block = c["block"]
        if block not in used:  # a block we do not know about: still count it
            used[block] = 0
            count[block] = 0
        used[block] += teu(c["size"])
        count[block] += 1

    report = []
    for block in sorted(used):
        capacity = capacities.get(block, 0)
        pct = round(100 * used[block] / capacity, 1) if capacity else None
        report.append(
            {
                "block": block,
                "containers": count[block],
                "teu_used": used[block],
                "capacity_teu": capacity,
                "occupancy_pct": pct,
            }
        )
    return report


def dwell_days(container, now):
    """Days a container has been in the yard (or stayed, if it already left)."""
    end = (
        container["gate_out"]
        if container["gate_out"] and container["gate_out"] <= now
        else now
    )
    return (end - container["gate_in"]) / timedelta(days=1)


def overstayed(containers, now, limit_days=DWELL_LIMIT_DAYS):
    """Containers still in the yard for more than `limit_days`, longest first."""
    late = [c for c in in_yard(containers, now) if dwell_days(c, now) > limit_days]
    return sorted(late, key=lambda c: dwell_days(c, now), reverse=True)


def average_dwell(containers, now):
    """Average days of the containers currently in the yard (0 if the yard is empty)."""
    current = in_yard(containers, now)
    if not current:
        return 0.0
    return sum(dwell_days(c, now) for c in current) / len(current)


def reefer_count(containers, now):
    """How many refrigerated containers are in the yard (they need power plugs)."""
    return sum(1 for c in in_yard(containers, now) if c["type"] == "REEFER")


def alerts(containers, now, capacities=None):
    """A list of plain-text warnings for the report."""
    messages = []
    for row in occupancy_by_block(containers, now, capacities):
        if (
            row["occupancy_pct"] is not None
            and row["occupancy_pct"] >= OCCUPANCY_ALERT_PCT
        ):
            messages.append(f"Block {row['block']} is {row['occupancy_pct']}% full")
    for c in overstayed(containers, now):
        messages.append(
            f"{c['container_id']} has been in block {c['block']} for {dwell_days(c, now):.1f} days"
        )
    return messages
