"""Tests for yard.py. Run with:  python -m pytest -q

Each test builds a tiny yard by hand, so you can see exactly why the answer is what it is.
"""

from datetime import datetime

import yard

NOW = datetime(2026, 12, 10, 12, 0)


def container(
    cid, size=20, ctype="DRY", gate_in="2026-12-08 12:00", gate_out="", block="A"
):
    return {
        "container_id": cid,
        "type": ctype,
        "size": size,
        "gate_in": yard.parse_time(gate_in),
        "gate_out": yard.parse_time(gate_out),
        "block": block,
        "bay": "01",
    }


def test_teu_counts_40ft_as_two():
    assert yard.teu(20) == 1
    assert yard.teu(40) == 2


def test_parse_time_empty_means_none():
    assert yard.parse_time("") is None
    assert yard.parse_time("2026-12-01 09:45") == datetime(2026, 12, 1, 9, 45)


def test_container_that_left_is_not_in_yard():
    gone = container("A1", gate_out="2026-12-09 10:00")
    here = container("A2")
    assert yard.in_yard([gone, here], NOW) == [here]


def test_container_not_yet_arrived_is_not_in_yard():
    future = container("A3", gate_in="2026-12-11 08:00")
    assert yard.in_yard([future], NOW) == []


def test_occupancy_percentage():
    # 3 TEU used in a 60 TEU block = 5%
    boxes = [container("A1", size=40), container("A2", size=20)]
    rows = yard.occupancy_by_block(boxes, NOW, capacities={"A": 60})
    assert rows == [
        {
            "block": "A",
            "containers": 2,
            "teu_used": 3,
            "capacity_teu": 60,
            "occupancy_pct": 5.0,
        }
    ]


def test_empty_blocks_are_still_listed():
    rows = yard.occupancy_by_block([], NOW, capacities={"A": 10, "B": 10})
    assert [r["block"] for r in rows] == ["A", "B"]
    assert all(r["teu_used"] == 0 for r in rows)


def test_dwell_days_for_container_still_in_yard():
    c = container("A1", gate_in="2026-12-08 12:00")
    assert yard.dwell_days(c, NOW) == 2.0


def test_overstayed_lists_longest_first():
    old = container("OLD", gate_in="2026-11-25 12:00")  # 15 days
    older = container("OLDER", gate_in="2026-11-20 12:00")  # 20 days
    fresh = container("NEW", gate_in="2026-12-09 12:00")  # 1 day
    late = yard.overstayed([old, fresh, older], NOW)
    assert [c["container_id"] for c in late] == ["OLDER", "OLD"]


def test_reefer_count_ignores_containers_that_left():
    boxes = [
        container("R1", ctype="REEFER"),
        container("R2", ctype="REEFER", gate_out="2026-12-09 12:00"),
        container("D1"),
    ]
    assert yard.reefer_count(boxes, NOW) == 1


def test_alert_when_block_is_nearly_full():
    # 5 x 40 ft = 10 TEU in a 10 TEU block = 100% full -> alert
    boxes = [container(f"F{i}", size=40) for i in range(5)]
    msgs = yard.alerts(boxes, NOW, capacities={"A": 10})
    assert "Block A is 100.0% full" in msgs


def test_no_occupancy_alert_when_block_has_room():
    boxes = [container("F1", size=20)]
    msgs = yard.alerts(boxes, NOW, capacities={"A": 60})
    assert not any("full" in m for m in msgs)


def test_alert_for_overstayed_container():
    old = container("OLD1", gate_in="2026-11-25 12:00")
    msgs = yard.alerts([old], NOW, capacities={"A": 60})
    assert any(m.startswith("OLD1 has been in block A") for m in msgs)


def test_average_dwell_of_empty_yard_is_zero():
    assert yard.average_dwell([], NOW) == 0.0
