"""Compare compute-share policies on measured two-tenant episodes and recorded isolated replays."""
import argparse
from collections import Counter, defaultdict
from fractions import Fraction
import hashlib
import json
from pathlib import Path
from statistics import median

from device_evidence import engine_windows
from score import FAULTS, OWNERS, bindings, classify, compute_decision, verdict

ENGINE = "drm-engine-compute"


def contract(row, fault):
    receipt = classify(row, bindings(row["broker"], row["admissions"], fault))
    answer = compute_decision(receipt)
    if answer == "unavailable":
        raise ValueError("missing compute evidence")
    return answer, receipt["engines"][ENGINE]


def compatible(times, threshold=Fraction(3, 5)):
    # The two real tenants jointly exhaust the window. Give every unlabeled or
    # shared nanosecond first to B, then to A to bound A's feasible share.
    total = sum(times.values())
    if not Fraction(1, 2) <= threshold <= 1 or total <= 0 or min(times.values()) < 0:
        raise ValueError("invalid two-tenant threshold or time allocation")
    a, b = times.get("A", 0), times.get("B", 0)
    limit = threshold * total
    answers = set()
    if total - b > limit:
        answers.add("A")
    if total - a > limit:
        answers.add("B")
    if max(a, b) <= limit:
        answers.add("neither")
    return answers


def split_time(row, windows, fault, rule):
    by_ticket = {b["ticket"]: b["tenant"] for b in row["broker"]}
    owners = {b["task_id"]: b["tenant"] for b in row["broker"]}
    if rule == "admission_preferred":
        edges = [(r["task_id"], r["ticket"]) for r in row["admissions"]]
        if fault == "drop":
            edges = edges[1:]  # Missing edge falls back to the authenticated HTTP transaction.
        elif fault == "cross":
            (a, ta), (b, tb) = edges
            edges = [(b, ta), (a, tb)]
        owners.update({task: by_ticket[ticket] for task, ticket in edges})
    amounts = Counter(A=0, B=0, unknown=0)
    for d in row["decodes"]:
        clients = windows[d["decode_id"]]
        if len(clients) != 1 or d["status"] or not d["complete"] or not d["fenced"]:
            raise ValueError("invalid device batch")
        delta = next(iter(clients.values()))[ENGINE]
        for member in d["members"]:
            amounts[owners[member["task_id"]]] += Fraction(delta * member["tokens"], d["n_tokens"])
    return amounts


def elapsed(row):
    events = row["broker"]
    return max(e["end_ns"] for e in events) - min(e["start_ns"] for e in events)


def load_raw(path):
    data = path.read_bytes()
    return [json.loads(line) for line in data.splitlines()], hashlib.sha256(data).hexdigest()


def verify_replay_identity(source, measurement):
    # Collection records jobs by owner, but authenticated broker rows by tenant.
    jobs = source.get("jobs", [])
    if (Counter(j.get("owner") for j in jobs) != Counter(OWNERS)
            or not all(isinstance(j.get("ticket"), str) and j["ticket"] for j in jobs)
            or len({j["ticket"] for j in jobs}) != len(OWNERS)):
        raise ValueError("invalid replay identity: source jobs")

    def broker_pairs(row):
        return Counter((b["tenant"], b["ticket"]) for b in row["broker"])

    issued = Counter((j["owner"], j["ticket"]) for j in jobs)
    expected = Counter((owner, hashlib.sha256(("replay/" + ticket).encode()).hexdigest()[:20])
                       for owner, ticket in issued)
    if broker_pairs(source) != issued or broker_pairs(measurement) != expected:
        raise ValueError("replay identity mismatch")


def request_bodies(row):
    # Tickets include the schedule; pair the useful requests by owner instead.
    jobs = row.get("jobs", [])
    if (Counter(j.get("owner") for j in jobs) != Counter(OWNERS)
            or not all(isinstance(j.get("body"), dict) and j["body"] for j in jobs)):
        raise ValueError("invalid control workload")
    return {j["owner"]: j["body"] for j in jobs}


def compare(trials, replay_dir):
    rows, source_sha = load_raw(trials)
    repeats, replay_sha = load_raw(replay_dir / "replays.jsonl")
    if json.loads((replay_dir / "summary.json").read_text())["source_sha256"] != source_sha:
        raise ValueError("replay source mismatch")
    by_key = {(r["seed"], r["profile"], r["mode"], r["schedule"]): r for r in rows}
    if len(by_key) != len(rows):
        raise ValueError("duplicate episode")
    mixed = [r for r in rows if (r["mode"], r["schedule"]) == ("device", "mixed")]
    scores = defaultdict(Counter)
    ratios = []
    certified = 0
    wall = Counter()
    ambiguous = []
    for r in mixed:
        k = (r["seed"], r["profile"])
        solo = by_key[(*k, "device", "solo")]
        mixed_off = by_key[(*k, "off", "mixed")]
        solo_off = by_key[(*k, "off", "solo")]
        expected = request_bodies(r)
        for control in (solo, mixed_off, solo_off):
            if request_bodies(control) != expected:
                raise ValueError(f"control workload mismatch: {k} {control['mode']}/{control['schedule']}")
        mixed_answer, actual = contract(r, "intact")
        solo_answer, separate = contract(solo, "intact")
        if len(possible_solo := compatible(separate)) != 1 or solo_answer not in possible_solo:
            raise ValueError("missing exclusive reference")
        possible = compatible(actual)
        if mixed_answer == "abstain":
            ambiguous.append(k)
        else:
            certified += 1
        wall["mixed_off"] += elapsed(mixed_off)
        wall["solo_off"] += elapsed(solo_off)
        wall["mixed_device"] += elapsed(r)
        wall["solo_device"] += elapsed(solo)
        ratios.append(sum(actual.values()) / sum(separate.values()))
        windows = engine_windows(r["device"])
        for fault in FAULTS:
            certified_answer, _ = contract(r, fault)
            for rule in ("contract", "admission_preferred", "http_only"):
                answer = certified_answer
                if rule != "contract":
                    point = split_time(r, windows, fault, rule)
                    if sum(point.values()) != sum(actual.values()):
                        raise ValueError("point allocation does not conserve engine time")
                    answer = verdict(point)
                d = scores[rule + "/" + fault]
                if answer == "abstain":
                    d["abstain"] += 1
                else:
                    if answer not in possible:
                        d["impossible"] += 1
                    elif len(possible) == 1:
                        d["certified_agreement"] += 1
                    else:
                        d["compatible_but_unidentified"] += 1
                    d["paired_solo_disagreement"] += answer != solo_answer

    if [(e["seed"], e["profile"]) for e in repeats] != ambiguous:
        raise ValueError("observed replay sequence differs from identified mixed abstentions")
    costs = []
    for e in repeats:
        source = by_key[e["seed"], e["profile"], "device", "mixed"]
        verify_replay_identity(source, e["measurement"])
        observed, totals = contract(e["measurement"], "intact")
        if (observed not in OWNERS + ("neither",) or observed != e["solo_decision"]
                or totals.get("shared") or totals.get("unknown") or elapsed(e["measurement"]) != e["elapsed_ns"]):
            raise ValueError("invalid replay counterfactual")
        costs.append(e["elapsed_ns"])

    def accounting(mixed_count, solo_count, total_ns, extra_ns):
        base = wall["mixed_off"]
        return dict(original_mixed_certified=mixed_count, isolated_answers=solo_count,
                    total_episode_wall_ns=total_ns, added_diagnostic_wall_ns=extra_ns,
                    wall_change_vs_off_mixed_pct=round(100 * (total_ns / base - 1), 3),
                    useful_throughput_change_vs_off_mixed_pct=round(100 * (base / total_ns - 1), 3))

    frontier = {}
    for budget in sorted({0, len(costs), *(n for n in (1, 3, 6) if n < len(costs))}):
        extra = sum(costs[:budget])
        frontier[budget] = accounting(certified, budget, wall["mixed_device"] + extra, extra)
    fields = ("certified_agreement", "impossible", "compatible_but_unidentified", "abstain",
              "paired_solo_disagreement")
    return dict(source_sha256=source_sha, replay_sha256=replay_sha, mixed_episodes=len(mixed),
                threshold="strictly greater than 60% of fenced drm-engine-compute time",
                point_rule="Split each batch by observed token positions. Admission-preferred trusts the admission map, falls back to HTTP for a missing row. HTTP-only ignores admission faults.",
                scoring="Grade against the intact same-run physical feasible set. Solo disagreement is a separate counterfactual comparison among non-abstentions.",
                decisions={key: {f: d[f] for f in fields} for key, d in scores.items()},
                mixed_to_paired_solo_total_compute_ratio=dict(min=round(min(ratios), 4),
                    median=round(median(ratios), 4), max=round(max(ratios), 4)),
                episode_wall_ns=wall, reference_workloads=len(mixed),
                time_scope="Sum broker first-submit to last-response across episodes. The useful workload is the same across policies. Diagnostic replay adds no useful requests. Startup, idle gaps between episodes and offline scoring are excluded.",
                always_isolated=accounting(0, len(mixed), wall["solo_device"], 0),
                replay_budget="First eligible intact ambiguous mixed episodes in recorded order. Caps are episode counts. A replay yields an isolated answer only.",
                on_demand_replay_limit=frontier)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("trials", type=Path)
    p.add_argument("replay_dir", type=Path)
    p.add_argument("--output", required=True, type=Path)
    args = p.parse_args()
    args.output.write_text(json.dumps(compare(args.trials, args.replay_dir), indent=2) + "\n")
