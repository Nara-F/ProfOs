"""Spend a diagnostic replay only on an identified, physically ambiguous mixed episode."""
import argparse
import concurrent.futures
from collections import Counter
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import tempfile

from run import MODEL_SHA, actor, appended, file_end, listener, server, serve_group, tenant, workload
from score import bindings, classify, compute_decision


def action(episode, fault):
    links = bindings(episode["broker"], episode["admissions"], fault)
    receipt = classify(episode, links)
    if (not receipt["covered"] or len(links) != len(episode["jobs"]) or receipt["positions"]["unknown"]):
        return "missing_identity", "skip"
    decision = compute_decision(receipt)
    if decision == "unavailable":
        return decision, "skip"
    return decision, "replay" if decision == "abstain" else "keep"


def run(args):
    source = args.trials.read_bytes()
    if args.out.exists():
        raise ValueError("choose a new replay directory")
    if hashlib.file_digest(args.model.open("rb"), "sha256").hexdigest() != MODEL_SHA:
        raise ValueError("model does not match main experiment")
    args.out.mkdir(parents=True)
    episodes = [r for r in map(json.loads, source.splitlines())
                if r["mode"] == "device" and r["schedule"] == "mixed"]
    if not episodes:
        raise ValueError("no fenced mixed-service episodes")
    tally = Counter()
    attempts = []
    with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
        sock = stack.enter_context(listener(str(Path(directory) / "peer")))
        clients = {o: stack.enter_context(actor(tenant)) for o in ("A","B")}
        registry = {pid: owner for owner,(pid,_) in clients.items()}
        pool = stack.enter_context(concurrent.futures.ThreadPoolExecutor(max_workers=2))
        base, trace, dev = stack.enter_context(server(args, args.out, "device"))
        admissions = Path(str(trace)+".admit")
        serve_group(base,sock,clients,registry,pool,workload(42,"balanced"))
        raw = stack.enter_context((args.out/"replays.jsonl").open("w"))
        for row in episodes:
            # An admission crossover has insufficient provenance to target a tenant.
            if action(row,"cross") != ("missing_identity","skip"):
                raise ValueError("contradictory identity authorized a replay")
            label, operation = action(row,"intact")
            tally[operation] += 1
            event = dict(seed=row["seed"],profile=row["profile"],source_decision=label, action=operation)
            if operation == "replay":
                trace_start, device_start, admit_start = map(file_end,(trace,dev,admissions))
                b, returned = [], []
                for job in row["jobs"]:
                    replay = dict(job, ticket=hashlib.sha256(("replay/"+job["ticket"]).encode()).hexdigest()[:20])
                    accepted, delivered = serve_group(base,sock,clients,registry,pool,[replay])
                    b.extend(accepted)
                    returned.extend(delivered)
                measurement = dict(mode="device",broker=b,receipts=returned,admissions=appended(admissions,admit_start),
                                   decodes=appended(trace,trace_start),device=appended(dev,device_start))
                solo = classify(measurement,bindings(b,measurement["admissions"],"intact"))
                after = compute_decision(solo)
                if (after not in ("A","B","neither") or solo["batches"]["shared"]
                        or solo["batches"]["unknown"] or solo["unavailable_device_windows"]):
                    raise ValueError("isolated replays failed to produce complete evidence")
                event.update(solo_decision=after, solo_compute_ns=solo["engines"]["drm-engine-compute"],
                             elapsed_ns=max(x["end_ns"] for x in b)-min(x["start_ns"] for x in b))
                print(json.dumps(dict(**event, measurement=measurement)), file=raw)
            attempts.append(event)
    return dict(source_sha256=hashlib.sha256(source).hexdigest(),
                rule="Keep certified >60% compute-engine decision; replay both alone if only sharing prevents it; skip contradictory identity.",
                intact_actions=tally, cross_skipped=len(episodes), runs=attempts)


if __name__ == "__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("trials",type=Path)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--model",type=Path,default=Path("outputs/phase2/model.gguf"))
    p.add_argument("--binary",type=Path,default=Path("outputs/phase2/build/bin/llama-server"))
    args=p.parse_args()
    args.out=args.out.resolve()
    args.backend="vulkan"
    result=run(args)
    (args.out/"summary.json").write_text(json.dumps(result,indent=2)+"\n")
