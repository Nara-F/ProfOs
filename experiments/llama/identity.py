"""Hold compute bounds fixed and vary the identity evidence on a completed benchmark."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import median

from compare import ENGINE, compatible, load_raw
from score import bindings, classify, compute_decision

FAULTS = ("intact", "admission_swap", "http_swap", "both_swap")


def swap_http(row):
    # Both copies originate in the same HTTP result. Move the task/slot pair
    # together, retaining ticket, tenant, token counts and transaction times.
    left, right = row["broker"]
    opposite = {left["ticket"]: right, right["ticket"]: left}

    def crossed(record):
        other = opposite[record["ticket"]]
        return dict(record, task_id=other["task_id"], slot=other["slot"])

    return dict(row, broker=list(map(crossed, row["broker"])),
                receipts=list(map(crossed, row["receipts"])))


def outside_ns(row):
    # This local Linux server and the broker share the same monotonic clock.
    by_task = {b["task_id"]: b for b in row["broker"]}
    excess = 0
    for batch in row["decodes"]:
        for member in batch["members"]:
            request = by_task[member["task_id"]]
            excess = max(excess, request["start_ns"] - batch["start_ns"],
                         batch["end_ns"] - request["end_ns"])
    return excess


def outcomes(row):
    links = bindings(row["broker"], row["admissions"], "intact")
    original = classify(row, links)
    if (len(links) != 2 or original["positions"]["unknown"]
            or compute_decision(original) == "unavailable"):
        raise ValueError("need complete intact identity and compute evidence")
    possible = compatible(original["engines"][ENGINE])

    def grade(receipt):
        answer = compute_decision(receipt)
        if answer == "unavailable":
            # Only task tags change here. An intact source already passed device checks.
            return "count_veto"
        if answer == "abstain":
            return "abstain"
        if answer not in possible:
            return "impossible"
        return "certified_agreement" if len(possible) == 1 else "compatible_but_unidentified"

    for fault in FAULTS:
        observed = swap_http(row) if fault in ("http_swap", "both_swap") else row
        admission = "cross" if fault in ("admission_swap", "both_swap") else "intact"
        checked = bindings(observed["broker"], observed["admissions"], admission)
        http = {b["task_id"]: (b["tenant"], b["slot"]) for b in observed["broker"]}
        single = grade(classify(observed, http))
        timed = "time_veto" if single != "count_veto" and outside_ns(observed) else single
        yield fault, dict(dual=grade(classify(observed, checked)), http=single, http_time=timed)


def evaluate(root):
    report = json.loads((root / "benchmark.json").read_text())
    rows, sha = load_raw(root / "collection" / "trials.jsonl")
    if sha != report["source_sha256"]:
        raise ValueError("trial ledger differs from completed benchmark")
    mixed = [r for r in rows if (r["mode"], r["schedule"]) == ("device", "mixed")]
    if not mixed or len(mixed) != report["mixed_episodes"]:
        raise ValueError("mixed denominator differs from completed benchmark")
    counts = defaultdict(Counter)
    equal = shared = 0
    excess = []
    for row in mixed:
        equal += len({r["prompt"] + r["predicted"] for r in row["receipts"]}) == 1
        shared += any(len(d["members"]) > 1 for d in row["decodes"])
        for fault, answers in outcomes(row):
            if fault == "intact" and answers["dual"] == "certified_agreement":
                excess.append(outside_ns(swap_http(row)))
            for rule, outcome in answers.items():
                counts[f"{fault}/{rule}"][outcome] += 1
    timing = dict(n=len(excess))
    if excess:
        timing.update(min=min(excess), median=median(excess), max=max(excess))
    return dict(source_sha256=sha, plan_sha256=report["plan_sha256"], seeds=report["seeds"],
                pad_short=report.get("pad_short", False), mixed_episodes=len(mixed),
                equal_positions=equal, actual_mixed=shared, outcomes=counts,
                swapped_http_excess_ns_on_intact_certified=timing)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="+", type=Path, help="Directories produced by benchmark.py")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    results = [evaluate(root) for root in args.runs]
    args.output.write_text(json.dumps(results, indent=2) + "\n")
