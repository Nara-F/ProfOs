"""Two jobs ready at once, one admission slot. Use the previous pair to choose who goes first."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import random
import statistics
import tempfile
import time

from device_evidence import engine_windows
from replay import action
from run import (
    MODEL_SHA,
    actor,
    appended,
    file_end,
    listener,
    serve_group,
    server,
    tenant,
    workload,
)
from score import bindings, classify, compute_decision


def point(row, fault):
    owners = {r["ticket"]: r["tenant"] for r in row["broker"]}
    admissions = row["admissions"]
    tids = [a["task_id"] for a in admissions]
    if fault == "cross":
        tids.reverse()
    owner_by_task = {tid: owners[a["ticket"]] for tid, a in zip(tids, admissions)}
    estimates = Counter()
    windows = engine_windows(row["device"])
    for b in row["decodes"]:
        (counters,) = windows[b["decode_id"]].values()
        delta = counters["drm-engine-compute"]
        if not b["complete"] or b["status"]:
            raise ValueError("point policy requires complete decodes")
        for m in b["members"]:
            estimates[owner_by_task[m["task_id"]]] += (
                delta * m["tokens"] / b["n_tokens"]
            )
    return next(
        (o for o in "AB" if estimates[o] > 0.6 * sum(estimates.values())), "neither"
    )


def execute(queue, fifo_or_first, jobs, tag):
    base, sock, clients, registry, pool = queue
    broker, returns = [], []
    for j in sorted(jobs, key=lambda j: j["owner"] != fifo_or_first):
        ticket = hashlib.sha256((tag + j["ticket"]).encode()).hexdigest()[:20]
        sent, got = serve_group(
            base, sock, clients, registry, pool, [dict(j, ticket=ticket)]
        )
        broker.extend(sent)
        returns.extend(got)
    return broker, returns


def run(args):
    src = args.trials.read_bytes()
    selected = [
        r
        for r in map(json.loads, src.splitlines())
        if r["mode"] == "device" and r["schedule"] == "mixed"
    ]
    seeds = sorted({r["seed"] for r in selected})[:4]
    if len(seeds) < 4:
        raise ValueError("need four feedback seeds")
    cases = [
        (r, fault)
        for r in selected
        if r["seed"] in seeds
        for fault in ("intact", "cross")
    ]
    rng = random.Random(614)
    rng.shuffle(cases)
    args.out.mkdir(parents=True, exist_ok=False)
    with args.model.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != MODEL_SHA:
            raise ValueError("unexpected model")
    replayed = set()
    records = []
    with ExitStack() as ctx:
        tmp = ctx.enter_context(tempfile.TemporaryDirectory())
        sock = ctx.enter_context(listener(str(Path(tmp) / "peer")))
        clients = {o: ctx.enter_context(actor(tenant)) for o in "AB"}
        reg = {pid: o for o, (pid, _) in clients.items()}
        pool = ctx.enter_context(ThreadPoolExecutor(max_workers=2))
        queues, paths = {}, {}
        for mode in ("off", "device"):
            folder = args.out / mode
            folder.mkdir()
            base, tr, dev = ctx.enter_context(server(args, folder, mode))
            queues[mode] = (base, sock, clients, reg, pool)
            paths[mode] = (tr, dev, Path(str(tr) + ".admit"))
            execute(queues[mode], "A", workload(18, "balanced"), "warm")
        out = ctx.enter_context((args.out / "actions.jsonl").open("w"))
        for r, fault in cases:
            seed, profile = r["seed"], r["profile"]
            jobs = workload(seed + 20, profile, "future")
            fifo = "AB"[(seed - seeds[0]) % 2]
            policies = ["point", "contract"]
            rng.shuffle(policies)
            for policy in policies:
                start = time.monotonic_ns()
                probe_ns, isolated = 0, None
                if policy == "point":
                    heavy = point(r, fault)
                else:
                    heavy, recommendation = action(r, fault)
                    if recommendation == "replay" and seed not in replayed:
                        replayed.add(seed)
                        tr, dev, ad = paths["device"]
                        offsets = list(map(file_end, (tr, dev, ad)))
                        before = time.monotonic_ns()
                        b, ret = execute(
                            queues["device"], fifo, r["jobs"], f"probe/{seed}/{profile}"
                        )
                        isolated = dict(
                            mode="device",
                            receipts=ret,
                            decodes=appended(tr, offsets[0]),
                            device=appended(dev, offsets[1]),
                        )
                        heavy = compute_decision(
                            classify(
                                isolated,
                                bindings(b, appended(ad, offsets[2]), "intact"),
                            )
                        )
                        probe_ns = time.monotonic_ns() - before
                        if heavy not in ("A", "B", "neither"):
                            raise ValueError(
                                "isolated replay did not resolve standalone comparison"
                            )
                first = {"A": "B", "B": "A"}.get(heavy, fifo)
                dispatch = time.monotonic_ns()
                b, ret = execute(
                    queues["off"], first, jobs, f"act/{policy}/{fault}/{seed}"
                )
                service = {x["tenant"]: x["end_ns"] - x["start_ns"] for x in b}
                flow = {x["tenant"]: x["end_ns"] - start for x in b}
                other = "A" if first == "B" else "B"
                clear = max(service.values()) > 1.5 * min(service.values())
                rec = dict(
                    seed=seed,
                    next_seed=seed + 20,
                    profile=profile,
                    fault=fault,
                    policy=policy,
                    decision=heavy,
                    first=first,
                    fifo=fifo,
                    replay_ns=probe_ns,
                    control_ns=dispatch - start,
                    service_ns=service,
                    flow_ns=flow,
                    order_regret_ns=max(0, service[first] - service[other]),
                    clear_service_gap=clear,
                    wrong_short_first=clear and service[first] > service[other],
                    violation_count=sum(ns > 150_000_000 for ns in flow.values()),
                    known_cap_wrong=clear
                    and next(
                        j["owner"]
                        for j in sorted(jobs, key=lambda j: j["body"]["n_predict"])
                    )
                    != min(service, key=service.get),
                    http_returns=ret,
                )
                records.append(rec)
                print(json.dumps(rec), file=out, flush=True)
    summary = {}
    for fault in ("intact", "cross"):
        for policy in ("point", "contract"):
            rows = [r for r in records if (r["fault"], r["policy"]) == (fault, policy)]
            summary[f"{fault}/{policy}"] = dict(
                pairs=len(rows),
                distinguishable=sum(r["clear_service_gap"] for r in rows),
                wrong_first=sum(r["wrong_short_first"] for r in rows),
                known_cap_wrong=sum(r["known_cap_wrong"] for r in rows),
                diagnostic_replays=sum(r["replay_ns"] > 0 for r in rows),
                diagnostic_ms=round(sum(r["replay_ns"] for r in rows) / 1e6, 2),
                mean_flow_ms=round(
                    statistics.mean(t for r in rows for t in r["flow_ns"].values())
                    / 1e6,
                    3,
                ),
                mean_order_regret_ms=round(
                    statistics.mean(r["order_regret_ns"] for r in rows) / 1e6, 3
                ),
                miss_150ms=sum(r["violation_count"] for r in rows),
                control_over_service_pct=round(
                    100
                    * sum(r["control_ns"] for r in rows)
                    / sum(sum(r["service_ns"].values()) for r in rows),
                    3,
                ),
            )
    return dict(
        seeds=seeds,
        policy_order_seed=614,
        deadline_ms=150,
        definition="Both jobs ready before feedback processing; elapsed includes synchronous isolated replay. Regret is excess sum of flow times versus shortest measured service first at fixed service costs, excluding probe cost; actual mean flow includes it.",
        accounting="Prior mixed device capture is common to both policies and excluded. Control overhead includes policy parsing and additional probes.",
        workload="Future prompt seed = feedback seed + 20, same owner output caps. One paired replay credit per feedback seed. Alternate FIFO by seed.",
        trials_sha256=hashlib.sha256(src).hexdigest(),
        actions_sha256=hashlib.sha256(
            (args.out / "actions.jsonl").read_bytes()
        ).hexdigest(),
        metrics=summary,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("trials", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--summary", type=Path, required=True)
    p.add_argument("--model", type=Path, default=Path("outputs/phase2/model.gguf"))
    p.add_argument(
        "--binary", type=Path, default=Path("outputs/phase2/build/bin/llama-server")
    )
    args = p.parse_args()
    args.backend = "vulkan"
    args.out = args.out.resolve()
    args.summary.write_text(json.dumps(run(args), indent=2) + "\n")
