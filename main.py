"""Print a yard occupancy report in the terminal.

Run:  python main.py
Or:   python main.py data/containers.csv
"""
import sys
from datetime import datetime

import yard

MAX_ALERTS_SHOWN = 6


def bar(pct, width=20):
    """A tiny text bar: 50% -> [##########----------]"""
    filled = int(round(width * min(pct, 100) / 100))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "data/containers.csv"
    now = datetime.now()
    containers = yard.load_containers(path)

    print(f"YARD OCCUPANCY REPORT  ({now:%Y-%m-%d %H:%M})")
    print("=" * 60)
    print(f"{'Block':<6}{'Containers':>11}{'TEU':>8}{'Capacity':>10}{'Full':>8}  Bar")
    for row in yard.occupancy_by_block(containers, now):
        pct = row["occupancy_pct"]
        pct_text = f"{pct}%" if pct is not None else "n/a"
        print(
            f"{row['block']:<6}{row['containers']:>11}{row['teu_used']:>8}"
            f"{row['capacity_teu']:>10}{pct_text:>8}  {bar(pct or 0)}"
        )

    print()
    print(f"Containers in yard : {len(yard.in_yard(containers, now))}")
    print(f"Reefers in yard    : {yard.reefer_count(containers, now)}")
    print(f"Average dwell time : {yard.average_dwell(containers, now):.1f} days")

    print()
    messages = yard.alerts(containers, now)
    if messages:
        print(f"ALERTS ({len(messages)})")
        for m in messages[:MAX_ALERTS_SHOWN]:
            print(f"  ! {m}")
        if len(messages) > MAX_ALERTS_SHOWN:
            print(f"  ... and {len(messages) - MAX_ALERTS_SHOWN} more")
    else:
        print("No alerts.")


if __name__ == "__main__":
    main()
