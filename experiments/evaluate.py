"""Turn CPU trial ledgers into accounting bounds, then score against the submitter's reference."""

import argparse
from collections import defaultdict
from contextlib import nullcontext
import hashlib
import itertools
import json
from pathlib import Path
from statistics import median, quantiles

from cpu import LOSSES, MIXES, OWNERS, TOPOLOGIES


def classify(bounds, total):
    """Which tenant used strictly more than 3/5 of this worker CPU window?"""
    for owner, (lower, _) in bounds.items():
        if 5 * lower > 3 * total:
            return owner
    if all(5 * upper <= 3 * total for _, upper in bounds.values()):
        return "neither"
    return "unknown"


def evidence(workers, topology):
    # No task manifest, per-task reference, job sizes or owner counts are required.
    if topology not in TOPOLOGIES or len(workers) != len(OWNERS):
        raise ValueError("expected two worker ledgers and a known topology")
    known = dict.fromkeys(OWNERS, 0)
    anonymous = overhead = total = 0
    for index, w in enumerate(workers):
        intervals = w["attributed_ns"]
        lost, gap, used = w["unknown_ns"], w["uncovered_ns"], w["worker_cpu_ns"]
        if set(intervals) != set(OWNERS) or w["worker"] != index:
            raise ValueError("invalid worker ledger")
        if min(*intervals.values(), lost, gap) < 0 or sum(intervals.values()) + lost + gap != used:
            raise ValueError("worker CPU does not reconcile")
        total += used
        overhead += gap
        for owner in OWNERS:
            known[owner] += intervals[owner]
        if topology == "dedicated":
            # The harness statically reserves worker i for OWNERS[i].
            if intervals[OWNERS[1 - index]]:
                raise ValueError("foreign token on dedicated worker")
            known[OWNERS[index]] += lost
        else:
            anonymous += lost
    bounds = {o: [ns, ns + anonymous + overhead] for o, ns in known.items()}
    if total <= 0:
        raise ValueError("invalid CPU window")
    return dict(resource="worker_process_cpu", unit="ns", total=total, known=known,
                anonymous_task=anonymous, outside_task=overhead, bounds=bounds,
                decision=classify(bounds, total))


def point(values, total):
    return classify({k: [v, v] for k, v in values.items()}, total)


def pctiles(values):
    cut = quantiles(values, n=10, method="inclusive") if len(values) > 1 else values * 9
    return dict(p10=round(cut[0], 4), median=round(median(values), 4), p90=round(cut[-1], 4))


def score(rows, receipts):
    groups = defaultdict(list)
    by_seed = defaultdict(list)
    cases = set()
    env = rows[0]["env"]
    tasks, unit = rows[0]["tasks"], rows[0]["unit"]
    for r in rows:
        seed, topo, mix, loss = (r[k] for k in ("seed", "topology", "mix", "loss"))
        key = (seed, topo, mix, loss)
        if (key in cases or r["env"] != env or r["tasks"] != tasks or r["unit"] != unit):
            raise ValueError("duplicate case or mismatched run configuration")
        cases.add(key)
        e = evidence(r["workers"], topo)
        if receipts:
            print(json.dumps(dict(seed=seed, topology=topo, mix=mix, loss=loss,
                                  manifest_sha256=r["manifest_sha256"], **e)), file=receipts)
        t = e["total"]
        ref = r["oracle_ns"]
        baseline = r["baseline_ns"]
        truth = point(ref, t)
        tag_only = {o: [v, v + r["unknown_ns"] + e["outside_task"]]
                    for o, v in r["attributed_ns"].items()}
        a_oracle = 100 * ref["A"] / t
        tag_position = 100 * r["attributed_ns"]["A"] / t
        groups[topo, mix, loss].append(dict(
            a_oracle=a_oracle, pid_err=abs(100 * baseline["A"] / t - a_oracle),
            tag_lower_err=abs(tag_position - a_oracle),
            width=100 * (e["anonymous_task"] + e["outside_task"]) / t,
            reference_inside=all(lo <= ref[o] <= hi for o, (lo, hi) in e["bounds"].items()),
            correct=e["decision"] == truth, wrong=e["decision"] not in (truth, "unknown"),
            abstained=e["decision"] == "unknown", pid_correct=point(baseline, t) == truth,
            tag_only_abstained=classify(tag_only, t) == "unknown"))
        by_seed[seed].append({m: 100 * (r[f"token_{m}_ns"] / r[f"bare_{m}_ns"] - 1)
                              for m in ("wall", "worker_cpu")})
    if cases != set(itertools.product(by_seed, TOPOLOGIES, MIXES, LOSSES)):
        raise ValueError("incomplete or unknown trial conditions")
    conditions = []
    for (topo, mix, loss), g in sorted(groups.items()):
        conditions.append(dict(topology=topo, mix=mix, loss=loss, n=len(g),
            median_A_reference_pct=round(median(v["a_oracle"] for v in g), 4),
            median_A_pid_count_abs_error_pp=round(median(v["pid_err"] for v in g), 4),
            median_A_token_abs_error_pp=round(median(v["tag_lower_err"] for v in g), 4)
                                        if loss == "none" else None,
            median_interval_width_pp=round(median(v["width"] for v in g), 4),
            **{k: sum(v[k] for v in g) for k in ("reference_inside", "correct", "wrong",
                                                  "abstained", "pid_correct", "tag_only_abstained")}))
    return dict(env=env, tasks_per_tenant=tasks, pbkdf2_unit=unit, seeds=sorted(by_seed),
                n=len(rows), decision="tenant share > 60% of both workers' total CPU",
                conditions=conditions,
                paired_change_pct={m: {
                    "across_seed_medians": pctiles([median(v[m] for v in group)
                                                    for group in by_seed.values()]),
                    "across_all_pairs": pctiles([v[m] for group in by_seed.values() for v in group])
                } for m in ("wall", "worker_cpu")})


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("raw", type=Path)
    ap.add_argument("--evidence", type=Path, help="write one machine-readable receipt per trial")
    args = ap.parse_args()
    data = args.raw.read_bytes()
    rows = [json.loads(line) for line in data.splitlines()]
    if not rows:
        ap.error("empty trial file")
    if args.evidence and args.evidence.resolve() == args.raw.resolve():
        ap.error("use distinct files for trials and evidence")
    if args.evidence:
        args.evidence.parent.mkdir(parents=True, exist_ok=True)
    with (args.evidence.open("w", encoding="utf-8") if args.evidence else nullcontext()) as receipts:
        report = score(rows, receipts)
    print(json.dumps(dict(raw_sha256=hashlib.sha256(data).hexdigest(), **report), indent=2))


if __name__ == "__main__":
    main()
