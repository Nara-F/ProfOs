"""Recompute strict two-tenant compute-share decisions from compact episode totals."""
import argparse
from collections import Counter, defaultdict
import csv
from fractions import Fraction
from pathlib import Path

from benchmark import completed_mixed
from compare import ENGINE, compatible, contract, split_time
from device_evidence import engine_windows
from run import PROFILES


def merge_prefill(row, windows):
    """Exclusive ns that become shared if the long prompt's decode span is one bucket."""
    long = max(row["receipts"], key=lambda r: r["prompt"])
    if long["prompt"] <= 128:
        return Counter()
    owner = {b["task_id"]: b["tenant"] for b in row["broker"]}
    remaining = long["prompt"]
    participants = set()
    exclusive = Counter()
    for batch in row["decodes"]:
        members = {m["task_id"]: m["tokens"] for m in batch["members"]}
        if not participants and long["task_id"] not in members:
            continue
        participants.update(members)
        if len(members) == 1:
            client, = windows[batch["decode_id"]].values()
            exclusive[owner[next(iter(members))]] += client[ENGINE]
        remaining -= members.get(long["task_id"], 0)
        if remaining == 0:
            return exclusive if len(participants) > 1 else Counter()
    raise ValueError("no decode boundary at the end of the long prompt")


def extract(root):
    report, mixed = completed_mixed(root)
    for r in mixed:
        _, times = contract(r, "intact")
        if times.get("unknown"):
            raise ValueError("need complete identity")
        a, b = (times.get(k, 0) for k in ("A", "B"))
        total = a + b + times.get("shared", 0)
        windows = engine_windows(r["device"])
        point = split_time(r, windows, "intact", "http_only")
        loss = merge_prefill(r, windows)
        returns = {v["tenant"]: v for v in r["receipts"]}
        gen_a, gen_b = (returns[k]["predicted"] for k in ("A", "B"))
        pos_a, pos_b = (returns[k]["prompt"] + returns[k]["predicted"] - 1 for k in ("A", "B"))
        yield dict(source_sha256=report["source_sha256"], first_seed=report["seeds"][0],
                   repeats=len(report["seeds"]), batch_size=report.get("batch_size", 128),
                   short_tokens=2 if report.get("prefill") else report.get("short_tokens", 8),
                   padded=int(report.get("pad_short", False)), seed=r["seed"], profile=r["profile"],
                   a_ns=a, b_ns=b, shared_ns=times.get("shared", 0),
                   a_gen=gen_a, b_gen=gen_b, a_positions=pos_a, b_positions=pos_b,
                   a_batch_share=str(point["A"] / total),
                   a_merged_ns=loss["A"], b_merged_ns=loss["B"])


def classify(row, q):
    a, b, shared = (int(row[k]) for k in ("a_ns", "b_ns", "shared_ns"))
    possible = compatible(dict(A=a, B=b, shared=shared), q)
    x, y = int(row["a_merged_ns"]), int(row["b_merged_ns"])
    merged = compatible(dict(A=a-x, B=b-y, shared=shared+x+y), q)
    if not possible <= merged:
        raise ValueError("merging decode windows excluded a feasible answer")
    estimates = {"batch": Fraction(row["a_batch_share"])}
    for unit in ("positions", "gen"):
        x, y = int(row["a_" + unit]), int(row["b_" + unit])
        estimates[unit] = Fraction(x, x + y)
    result = {"bounds": "certified" if len(possible) == 1 else "abstain",
              "merged": "certified" if len(merged) == 1 else "abstain"}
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
            counts = reports[source, row["short_tokens"], row["padded"], row["batch_size"], p]
            counts["n"] += 1
            for rule, score in scores.items():
                counts[rule, score] += 1
    if not remaining or any(remaining.values()):
        raise ValueError(f"incomplete mixed table: {remaining}")
    print("Point estimates show certified/impossible/unidentified counts.")
    print("source       short pad cap   %   n  cert merged  positions  generation  batch")
    for (source, short, pad, cap, p), counts in reports.items():
        def triple(rule):
            return "/".join(str(counts[rule, key]) for key in ("certified", "impossible", "unidentified"))
        print(f"{source[:12]} {short:>5} {pad:>3} {cap:>3} {p:3} {counts['n']:3}"
              f" {counts['bounds', 'certified']:5} {counts['merged', 'certified']:6}"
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
