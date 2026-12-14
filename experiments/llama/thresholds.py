"""Recompute strict two-tenant compute-share decisions from compact episode totals."""
import argparse
from collections import Counter, defaultdict
import csv
from fractions import Fraction
from pathlib import Path

from benchmark import completed_mixed
from compare import compatible, contract, split_time
from device_evidence import engine_windows
from run import PROFILES


def extract(root):
    report, mixed = completed_mixed(root)
    for r in mixed:
        _, times = contract(r, "intact")
        if times.get("unknown"):
            raise ValueError("need complete identity")
        a, b = (times.get(k, 0) for k in ("A", "B"))
        total = a + b + times.get("shared", 0)
        point = split_time(r, engine_windows(r["device"]), "intact", "http_only")
        returns = {v["tenant"]: v for v in r["receipts"]}
        gen_a, gen_b = (returns[k]["predicted"] for k in ("A", "B"))
        pos_a, pos_b = (returns[k]["prompt"] + returns[k]["predicted"] - 1 for k in ("A", "B"))
        yield dict(source_sha256=report["source_sha256"], first_seed=report["seeds"][0],
                   repeats=len(report["seeds"]), short_tokens=report.get("short_tokens", 8),
                   padded=int(report.get("pad_short", False)), seed=r["seed"], profile=r["profile"],
                   a_ns=a, b_ns=b, shared_ns=times.get("shared", 0),
                   a_gen=gen_a, b_gen=gen_b, a_positions=pos_a, b_positions=pos_b,
                   a_batch_share=str(point["A"] / total))


def classify(row, q):
    a, b, shared = (int(row[k]) for k in ("a_ns", "b_ns", "shared_ns"))
    possible = compatible(dict(A=a, B=b, shared=shared), q)
    estimates = {"batch": Fraction(row["a_batch_share"])}
    for unit in ("positions", "gen"):
        x, y = int(row["a_" + unit]), int(row["b_" + unit])
        estimates[unit] = Fraction(x, x + y)
    result = {"bounds": "certified" if len(possible) == 1 else "abstain"}
    for rule, fraction in estimates.items():
        answer, = compatible(dict(A=fraction, B=1 - fraction), q)
        if answer not in possible:
            result[rule] = "impossible"
        else:
            result[rule] = "certified" if len(possible) == 1 else "unidentified"
    return result


def summarize(rows, percent):
    reports = defaultdict(Counter)
    remaining = {}
    for row in rows:
        source = row["source_sha256"]
        if source not in remaining:
            start = int(row["first_seed"])
            remaining[source] = {(seed, p) for seed in range(start, start + int(row["repeats"]))
                                 for p in PROFILES}
        key = int(row["seed"]), row["profile"]
        if key not in remaining[source]:
            raise ValueError(f"duplicate or unexpected mixed episode: {key}")
        remaining[source].remove(key)
        for p in percent:
            scores = classify(row, Fraction(p, 100))
            counts = reports[row["source_sha256"], row["short_tokens"], row["padded"], p]
            counts["n"] += 1
            for rule, score in scores.items():
                counts[rule, score] += 1
    if not remaining or any(remaining.values()):
        raise ValueError(f"incomplete mixed table: {remaining}")
    print("Point estimates show certified/impossible/unidentified counts.")
    print("source       short pad   %   n  cert  positions  generation  batch")
    for (source, short, pad, p), counts in reports.items():
        def triple(rule):
            return "/".join(str(counts[rule, key]) for key in ("certified", "impossible", "unidentified"))
        print(f"{source[:12]} {short:>5} {pad:>3} {p:3} {counts['n']:3} {counts['bounds', 'certified']:5}"
              f" {triple('positions'):>10} {triple('gen'):>11} {triple('batch'):>8}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("table", type=Path)
    parser.add_argument("--extract", nargs="+", type=Path, help="Create a new table from benchmark directories")
    parser.add_argument("--percent", nargs="+", type=int, default=[50, 60, 70, 75, 80, 90])
    args = parser.parse_args()
    if len(set(args.percent)) != len(args.percent) or not all(50 <= p <= 100 for p in args.percent):
        parser.error("use distinct integer percentages from 50 to 100")
    if args.extract:
        data = [r for root in args.extract for r in extract(root)]
        with args.table.open("x", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=data[0], lineterminator="\n")
            writer.writeheader()
            writer.writerows(data)
    with args.table.open(newline="") as stream:
        summarize(csv.DictReader(stream), args.percent)
