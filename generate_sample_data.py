"""Create a CSV of FAKE containers so the project never needs real company data.

Run:  python generate_sample_data.py
It writes data/containers.csv. The same seed always gives the same file.
"""
import csv
import random
from datetime import datetime, timedelta

from yard import BLOCK_CAPACITY_TEU, TIME_FORMAT

SEED = 42
HOW_MANY = 110
DAYS_BACK = 12


def fake_container_id(rng):
    # 'DEMU' is an invented prefix, so these never match a real shipping line.
    return "DEMU" + "".join(str(rng.randint(0, 9)) for _ in range(7))


def make_rows(now, rng):
    blocks = list(BLOCK_CAPACITY_TEU)
    # Block A gets more traffic, so the sample data shows a nearly full block.
    block_weights = [6, 2, 2, 1]
    rows = []
    used_ids = set()
    for _ in range(HOW_MANY):
        cid = fake_container_id(rng)
        while cid in used_ids:
            cid = fake_container_id(rng)
        used_ids.add(cid)

        size = rng.choice([20, 40, 40])
        ctype = "REEFER" if rng.random() < 0.2 else "DRY"
        gate_in = now - timedelta(days=rng.uniform(0.2, DAYS_BACK))
        stays_days = rng.uniform(1, 12)
        gate_out = gate_in + timedelta(days=stays_days)
        left = gate_out <= now and rng.random() < 0.5  # some are still waiting
        rows.append(
            {
                "container_id": cid,
                "type": ctype,
                "size": size,
                "gate_in": gate_in.strftime(TIME_FORMAT),
                "gate_out": gate_out.strftime(TIME_FORMAT) if left else "",
                "block": rng.choices(blocks, weights=block_weights)[0],
                "bay": f"{rng.randint(1, 20):02d}",
                "status": "OUT" if left else "IN_YARD",
            }
        )
    return rows


def main():
    rng = random.Random(SEED)
    now = datetime.now().replace(second=0, microsecond=0)
    rows = make_rows(now, rng)
    fields = ["container_id", "type", "size", "gate_in", "gate_out", "block", "bay", "status"]
    with open("data/containers.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {len(rows)} fake containers to data/containers.csv")


if __name__ == "__main__":
    main()
