"""Score closed two-request episodes. One successful decode appears in exactly one time bucket."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import statistics

from device_evidence import engine_windows, vulkan_windows
from run import MODEL_SHA

OWNERS = ("A", "B")
FAULTS = ("intact", "drop", "cross")
BUCKETS = ("A", "B", "shared", "unknown")


def verdict(positions):
    total = sum(positions.values())
    if total <= 0:
        return "abstain"
    for owner in OWNERS:
        if 5 * positions[owner] > 3 * total:
            return owner
    if all(5 * (positions[o] + positions["unknown"]) <= 3 * total for o in OWNERS):
        return "neither"
    return "abstain"


def compute_decision(receipt):
    """A shared batch's entire device delta can go to either member."""
    times = receipt["engines"].get("drm-engine-compute", {})
    if (not receipt["covered"] or receipt["failed"] or receipt["unavailable_device_windows"]
            or not sum(times.values())):
        return "unavailable"
    positions = Counter({"A": times.get("A", 0), "B": times.get("B", 0),
                         "unknown": times.get("shared", 0) + times.get("unknown", 0)})
    return verdict(positions)


def bindings(broker, admission, fault):
    # Accepted UID/PID-derived owner is in the broker's connection ledger. Verify
    # the request->task edge by comparing its HTTP return with the pre-queue log.
    observed = [dict(row) for row in admission]
    if fault == "drop" and observed:
        observed.pop(0)
    elif fault == "cross" and len(observed) == 2:
        observed[0]["task_id"], observed[1]["task_id"] = observed[1]["task_id"], observed[0]["task_id"]
    edges = {}
    ticket_freq = Counter(r["ticket"] for r in observed)
    id_freq = Counter(r["task_id"] for r in observed)
    for b in broker:
        tid, ticket = b["task_id"], b["ticket"]
        if (b["tenant"] in OWNERS and ticket_freq[ticket] == id_freq[tid] == 1
                and sum(x["task_id"] == tid for x in broker) == 1
                and sum(x["ticket"] == ticket for x in broker) == 1
                and any(x["ticket"] == ticket and x["task_id"] == tid for x in observed)):
            edges[tid] = (b["tenant"], b["slot"])
    return edges


def classify(row, edges):
    ids = set()
    positions = Counter({"A": 0, "B": 0, "unknown": 0})
    bins = Counter(dict.fromkeys(BUCKETS, 0))
    time_ns = bins.copy()
    device_ns = defaultdict(Counter)
    per_task = Counter()
    incomplete = failed = unmatched_device = 0
    submissions = Counter()
    windows, vk = {}, {}
    if row["mode"] == "device":
        windows = engine_windows(row["device"])
        vk, _ = vulkan_windows(row["device"])
    prev_end = -1
    for batch in row["decodes"]:
        did, start, end = batch["decode_id"], batch["start_ns"], batch["end_ns"]
        if did in ids or start < prev_end or not start <= batch["returned_ns"] <= end:
            raise ValueError("invalid or overlapping decode window")
        ids.add(did)
        prev_end = end
        key = "unknown"
        if batch["status"]:
            failed += 1
        elif not batch["complete"]:
            incomplete += 1
            positions["unknown"] += batch["n_tokens"]
        else:
            members = batch["members"]
            if (not members or any(t["tokens"] <= 0 for t in members)
                    or sum(t["tokens"] for t in members) != batch["n_tokens"]
                    or len({t["task_id"] for t in members}) != len(members)):
                raise ValueError("malformed successful decode receipt")
            owners = set()
            for m in members:
                tid, count = m["task_id"], m["tokens"]
                owner, slot = edges.get(tid, ("unknown", None))
                if slot != m["slot_id"]:
                    owner = "unknown"
                owners.add(owner)
                positions[owner] += count
                per_task[tid] += count
            if "unknown" not in owners:
                key = next(iter(owners)) if len(owners) == 1 else "shared"
        bins[key] += 1
        time_ns[key] += end - start
        if row["mode"] == "device":
            if not batch["fenced"]:
                raise ValueError("device counter not bracketed by synchronization")
            clients = windows.get(did, {})
            counters = next(iter(clients.values())) if len(clients) == 1 else {}
            if "drm-engine-compute" not in counters:
                unmatched_device += 1
            for engine, delta in counters.items():
                device_ns[engine][key] += delta
            submits = vk.get(did)
            if submits:
                for metric, value in submits.items():
                    submissions[key, metric] += value
    if not ids or (row["mode"] == "device" and (set(windows) != ids or set(vk) != ids)):
        raise ValueError("missing decode records or mismatched device IDs")
    # The independent HTTP counters can veto incomplete evidence. They cannot
    # supply an owner to the ledger or replace its measured token counts.
    complete = not incomplete and per_task == {
        r["task_id"]: r["prompt"] + r["predicted"] - 1 for r in row["receipts"]}
    return dict(positions=positions, batches=bins, host_ns=time_ns, failed=failed, incomplete=incomplete,
                covered=complete, decision=verdict(positions) if complete else "abstain",
                unavailable_device_windows=unmatched_device, engines=device_ns,
                submissions={b: {m: submissions[b, m] for m in ("queue_calls","command_buffers","dispatches")}
                             for b in BUCKETS} if vk else {})


def score(rows):
    bins = defaultdict(Counter)
    decisions = defaultdict(Counter)
    engines = defaultdict(Counter)
    dispatch = defaultdict(Counter)
    host = defaultdict(Counter)
    timings = {}
    md = {}
    token_baseline = Counter()
    hardware_decisions = defaultdict(Counter)
    ledger = []
    for r in rows:
        seed, mode, profile, schedule = (r[k] for k in ("seed", "mode", "profile", "schedule"))
        key = (seed, profile, schedule)
        timing_key = (*key, mode)
        if timing_key in timings:
            raise ValueError("duplicate trial")
        # Timed service period includes queueing and inference, from the first
        # HTTP submit to the last response for the same two requests.
        timings[timing_key] = max(x["end_ns"] for x in r["broker"]) - min(x["start_ns"] for x in r["broker"])
        if len(r["jobs"]) != 2 or len(r["receipts"]) != 2 or len(r["broker"]) != 2:
            raise ValueError("incomplete two-peer episode")
        fingerprint = [(job["body"], job["prompt_positions"]) for job in r["jobs"]]
        mirror_key = (seed, profile == "balanced")
        if md.setdefault(mirror_key, fingerprint) != fingerprint:
            raise ValueError("mirrors, probe modes or solo controls received different bodies")
        by_peer = {ret["tenant"]: ret for ret in r["receipts"]}
        ref = Counter(dict.fromkeys(("A","B","unknown"),0))
        for job in r["jobs"]:
            ret = by_peer[job["owner"]]
            if (ret["ticket"] != job["ticket"] or ret["prompt"] != job["prompt_positions"]
                    or ret["evaluated"] != job["prompt_positions"]
                    or ret["predicted"] != job["body"]["n_predict"] or ret["truncated"]):
                raise ValueError("issued text/tokenizer and actual completion do not reconcile")
            ref[job["owner"]] += job["prompt_positions"] + job["body"]["n_predict"] - 1
        http_counts = Counter({r["tenant"]: r["prompt"] + r["predicted"] - 1 for r in by_peer.values()})
        token_baseline["authenticated_http_correct"] += int(verdict(http_counts) == verdict(ref))
        token_baseline["equal_request_split_correct"] += int(verdict(ref) == "neither")
        if mode == "off":
            if r["decodes"] or r["device"] or r["admissions"]:
                raise ValueError("instrumentation emitted receipts in bare control")
            continue
        for fault in FAULTS:
            edges = bindings(r["broker"], r["admissions"], fault)
            e = classify(r, edges)
            if not e["covered"] or e["failed"]:
                raise ValueError("formal controlled run lacks fully reconciled successful decodes")
            d = decisions[mode, schedule, fault]
            d["episodes"] += 1
            for ret in r["receipts"]:
                tid = ret["task_id"]
                if tid not in edges:
                    d["unknown_requests"] += 1
                elif edges[tid] == (ret["tenant"], ret["slot"]):
                    d["correct_requests"] += 1
                else:
                    d["wrong_requests"] += 1
            for o in OWNERS:
                if not e["positions"][o] <= ref[o] <= e["positions"][o]+e["positions"]["unknown"]:
                    raise ValueError("true token count outside receipt bounds")
            action = e["decision"]
            d["abstain" if action == "abstain" else "correct" if action == verdict(ref) else "wrong"] += 1
            if mode == "device":
                hardware_decisions[schedule,fault][compute_decision(e)] += 1
            if fault == "intact":
                if e["positions"] != ref:
                    raise ValueError("complete links disagree with launcher token oracle")
                bins[mode,schedule].update(e["batches"])
                host[mode,schedule].update(e["host_ns"])
                for engine,v in e["engines"].items():
                    engines[schedule,engine].update(v)
                for b,v in e["submissions"].items():
                    dispatch[schedule,b].update(v)
                bins[mode,schedule]["unavailable_device_windows"] += e["unavailable_device_windows"]
                bins[mode,schedule]["failed_attempts"] += e["failed"]
                bins[mode,schedule]["incomplete_successes"] += e["incomplete"]
                bins[mode,schedule]["episodes_with_shared"] += int(e["batches"]["shared"] > 0)
            ledger.append(dict(seed=seed, mode=mode, profile=profile, schedule=schedule, fault=fault,
                               reference=dict(ref), **e))
    def distribution(values):
        q=statistics.quantiles(values,n=10,method="inclusive") if len(values)>1 else values*9
        return dict(n=len(values),median=round(statistics.median(values),3),
                    p10=round(q[0],3),p90=round(q[8],3))
    seeds=sorted(set(k[0] for k in timings))
    modes=sorted(set(k[3] for k in timings))
    for seed in seeds:
        for profile in ("A-long","B-long","balanced"):
            for schedule in ("solo","mixed"):
                if any((seed,profile,schedule,m) not in timings for m in modes):
                    raise ValueError("missing experimental condition")
    overhead={}
    speed={}
    for mode in modes:
        for schedule in ("mixed","solo"):
            observations=[(k,v) for k,v in timings.items() if k[3]==mode and k[2]==schedule]
            if mode!="off" and "off" in modes:
                overhead[f"{mode}/{schedule}"]=distribution(
                    [100*(v/timings[(*k[:3],"off")]-1) for k,v in observations])
            if schedule=="mixed":
                speed[mode]=distribution([timings[(k[0],k[1],"solo",mode)]/v for k,v in observations])
    def packed(items):
        return {"/".join(k):dict(v) for k,v in sorted(items.items())}
    return dict(seeds=seeds, modes=modes, episodes=len(timings), model_sha256=MODEL_SHA,
                threshold="strictly more than 60% of successfully decoded token positions",
                decision=packed(decisions), token_baselines=dict(token_baseline),
                compute_engine_decisions=packed(hardware_decisions),
                batches=packed(bins), host_ns=packed(host),
                per_engine_ns=packed(engines), vulkan=packed(dispatch),
                probe_vs_off_elapsed_change_pct=overhead, mixed_vs_solo_throughput_ratio=speed),ledger


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("trials", type=Path)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--ledger", type=Path)
    args = p.parse_args()
    data = args.trials.read_bytes()
    report, ledger = score([json.loads(line) for line in data.splitlines()])
    report["trials_sha256"] = hashlib.sha256(data).hexdigest()
    if args.ledger:
        args.ledger.write_text("".join(json.dumps(r)+"\n" for r in ledger))
    args.output.write_text(json.dumps(report,indent=2)+"\n")
