"""Six monthly customer files for the history demo: the real IBM file, then five SYNTHETIC months.

The public file is one undated snapshot, so months 2 to 6 are generated from it with a fixed number
of random (seeded) changes a month. They show that history is kept correctly and say nothing about
how real customers behave. Claims must say "synthetic months derived from the IBM file".

    python -m src.evidence.monthly_data --out C:/Users/<you>/churn-spark-months
"""
import argparse
import csv
import random
from pathlib import Path

from src.config.settings import RAW_CSV, SNAPSHOT_MONTH

SEED = 20261225
CONTRACTS = ["Month-to-month", "One year", "Two year"]
CONTRACT_CHANGES, LEAVERS, RETURNERS, NEW_CUSTOMERS = 70, 40, 10, 50  # per synthetic month


def month_names(first=SNAPSHOT_MONTH, count=6):
    year, month = map(int, first.split("-"))
    return [f"{year + (month - 1 + i) // 12}-{(month - 1 + i) % 12 + 1:02d}" for i in range(count)]


def _one_month_later(row):
    total = float(row["TotalCharges"].strip() or 0) + float(row["MonthlyCharges"])
    return {**row, "tenure": str(int(row["tenure"]) + 1), "TotalCharges": f"{total:.2f}"}


def generate_months(real, count=6, seed=SEED, changes=CONTRACT_CHANGES, leavers=LEAVERS,
                    returners=RETURNERS, new=NEW_CUSTOMERS):
    """[rows of month 1 (the real file), rows of month 2, ...]; each row is a dict like the CSV."""
    rng = random.Random(seed)
    months, away, made = [list(real)], {}, 0
    for _ in range(count - 1):
        rows = {r["customerID"]: _one_month_later(r) for r in months[-1]}
        back = rng.sample(sorted(away), min(returners, len(away)))
        gone = rng.sample(sorted(rows), leavers)
        moved = rng.sample(sorted(set(rows) - set(gone)), changes)
        for customer in moved:
            rows[customer]["Contract"] = rng.choice([c for c in CONTRACTS if c != rows[customer]["Contract"]])
        for customer in gone:
            away[customer] = rows.pop(customer)
        for customer in back:
            rows[customer] = away.pop(customer)
        for _ in range(new):
            made += 1
            row = dict(rng.choice(real), customerID=f"SYN{made:08d}", tenure="1")
            rows[row["customerID"]] = {**row, "TotalCharges": row["MonthlyCharges"]}
        months.append(list(rows.values()))
    return months


def write_months(out_dir, source=RAW_CSV, count=6, first=SNAPSHOT_MONTH):
    with open(source, newline="", encoding="utf-8-sig") as f:
        real = list(csv.DictReader(f))
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    files = {}
    for month, rows in zip(month_names(first, count), generate_months(real, count)):
        files[month] = out_dir / f"{month}.csv"
        with open(files[month], "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(real[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    return files


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True)
    parser.add_argument("--first", default=SNAPSHOT_MONTH, help="yyyy-mm given to the real file")
    args = parser.parse_args()
    for name, path in write_months(args.out, first=args.first).items():
        print(name, path)
