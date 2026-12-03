"""Linux CPU attribution experiment. Each JSONL record contains one paired trial."""

import argparse
from contextlib import contextmanager, nullcontext
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import platform
import random
import resource
import sys
import time


OWNERS = ("A", "B")
TOPOLOGIES = ("dedicated", "shared")
MIXES = ("A_heavy", "B_heavy", "balanced")
LOSSES = ("none", "half")
MODES = ("validated", "token", "bare")


def manifest(seed, tasks, unit, topology, mix, loss):
    """Mirror identity at fixed work positions. Shared lanes see identical work."""
    rng = random.Random(seed)
    slots = [(side, i) for side in (0, 1) for i in range(tasks)]
    rng.shuffle(slots)
    ids = rng.sample(range(2**40), len(slots))
    missing = set(rng.sample(ids, tasks)) if loss == "half" else set()
    jobs = []
    for job_id, (side, index) in zip(ids, slots):
        owner = OWNERS[1 - side if mix == "B_heavy" else side]
        weight = 4 if mix == "balanced" else (7, 1)[side]
        worker = OWNERS.index(owner) if topology == "dedicated" else index % 2
        jobs.append(dict(id=job_id, worker=worker, owner=owner, iterations=unit * weight,
                         token=None if job_id in missing else owner))
    return jobs


def cpu_usage_ns():
    usage = resource.getrusage(resource.RUSAGE_THREAD)
    return round(1e9 * (usage.ru_utime + usage.ru_stime))


def task(iterations):
    return hashlib.pbkdf2_hmac("sha256", b"capsule task", b"fixed work", iterations)


def worker(channel):
    # One thread per worker. Warm OpenSSL and both clocks outside every window.
    task(1000)
    cpu_usage_ns()
    time.thread_time_ns()
    channel.send(os.getpid())
    while True:
        start_cpu = time.process_time_ns()
        message = channel.recv()
        if message is None:
            return
        mode, jobs = message
        attributed = {"A": 0, "B": 0, None: 0}
        oracle = []
        digest = hashlib.sha256()
        if mode == "bare":
            for job_id, iterations in jobs:
                digest.update(task(iterations))
        else:
            for job_id, iterations, token in jobs:
                if mode == "validated":
                    reference_start = cpu_usage_ns()
                start = time.thread_time_ns()
                value = task(iterations)
                elapsed = time.thread_time_ns() - start
                if mode == "validated":
                    oracle.append((job_id, cpu_usage_ns() - reference_start))
                attributed[token] += elapsed
                digest.update(value)
        used = time.process_time_ns() - start_cpu
        channel.send(dict(cpu=used, ledger=attributed, reference=oracle,
                          result_sha256=digest.hexdigest()))


@contextmanager
def worker_pair():
    # Spawn keeps oracle data in the submitting process and closes unrelated FDs.
    ctx = multiprocessing.get_context("spawn")
    children = []
    channels = []
    try:
        for _ in range(2):
            parent, child = ctx.Pipe()
            proc = ctx.Process(target=worker, args=(child,))
            proc.start()
            child.close()
            children.append(proc)
            channels.append(parent)
        pids = [channel.recv() for channel in channels]
        yield channels, pids
        for channel in channels:
            channel.send(None)
    finally:
        if sys.exc_info()[0] is not None:
            for proc in children:
                if proc.is_alive():
                    proc.terminate()
        for channel in channels:
            channel.close()
        for proc in children:
            proc.join()


def measure(channels, lanes, mode):
    """Time concurrent submission through receipt; startup and manifest are outside."""
    if mode == "bare":
        payloads = [[(job["id"], job["iterations"]) for job in lane] for lane in lanes]
    else:
        payloads = [[(job["id"], job["iterations"], job["token"]) for job in lane]
                    for lane in lanes]
    start = time.perf_counter_ns()
    for channel, payload in zip(channels, payloads):
        channel.send((mode, payload))
    results = [channel.recv() for channel in channels]
    return time.perf_counter_ns() - start, results


def run_trial(channels, pids, seed, tasks, unit, topology, mix, loss, mode_order):
    jobs = manifest(seed, tasks, unit, topology, mix, loss)
    lanes = [[job for job in jobs if job["worker"] == i] for i in range(2)]
    timings = {}
    measurements = {}
    for mode in mode_order:
        timings[mode], measurements[mode] = measure(channels, lanes, mode)
    workers = []
    for index, (lane, observed) in enumerate(zip(lanes, measurements["validated"])):
        digests = {measurements[mode][index]["result_sha256"] for mode in MODES}
        if len(digests) != 1:
            raise ValueError("paired executions produced different work results")
        reference = observed["reference"]
        if [job["id"] for job in lane] != [job_id for job_id, _ in reference]:
            raise ValueError("reference IDs do not match submitted jobs")
        counts = {owner: sum(job["owner"] == owner for job in lane) for owner in OWNERS}
        oracle = {owner: 0 for owner in OWNERS}
        for job, (_, usage_ns) in zip(lane, reference):
            oracle[job["owner"]] += usage_ns
        # PID-level baseline receives tenant counts but no per-task cost or trace.
        used = observed["cpu"]
        a_share = used * counts["A"] // len(lane)
        attributed = {owner: observed["ledger"][owner] for owner in OWNERS}
        unknown = observed["ledger"][None]
        uncovered = used - sum(attributed.values()) - unknown
        if uncovered < 0:
            raise ValueError("measured task windows exceed enclosing worker CPU")
        workers.append(dict(worker=index, pid=pids[index], counts=counts, oracle_ns=oracle,
                            baseline_ns={"A": a_share, "B": used - a_share},
                            attributed_ns=attributed, worker_cpu_ns=used, unknown_ns=unknown,
                            uncovered_ns=uncovered, oracle_task_ns=[v for _, v in reference],
                            result_sha256=observed["result_sha256"]))
    totals = {field: {owner: sum(w[field][owner] for w in workers) for owner in OWNERS}
              for field in ("oracle_ns", "baseline_ns", "attributed_ns")}
    totals.update({field: sum(w[field] for w in workers)
                   for field in ("worker_cpu_ns", "unknown_ns", "uncovered_ns")})
    digest = hashlib.sha256(json.dumps(jobs, sort_keys=True, separators=(",", ":")).encode())
    return dict(seed=seed, tasks=tasks, unit=unit, topology=topology, mix=mix, loss=loss,
                mode_order=mode_order, manifest=jobs, manifest_sha256=digest.hexdigest(),
                workers=workers, wall_ns=timings["validated"], bare_wall_ns=timings["bare"],
                token_wall_ns=timings["token"],
                bare_worker_cpu_ns=sum(r["cpu"] for r in measurements["bare"]),
                token_worker_cpu_ns=sum(r["cpu"] for r in measurements["token"]), **totals)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=4701, help="first trial seed")
    parser.add_argument("--repeats", type=int, default=7, help="consecutive trial seeds")
    parser.add_argument("--tasks", type=int, default=8, help="tasks per tenant (even)")
    parser.add_argument("--unit", type=int, default=4000, help="iterations per unit of work")
    parser.add_argument("--output", type=Path, help="JSONL path (default stdout)")
    args = parser.parse_args()
    if args.repeats < 1 or args.tasks < 2 or args.tasks % 2 or not 1 <= args.unit <= (2**31 - 1) // 7:
        parser.error("repeats >= 1, even tasks >= 2 and 1 <= unit <= 306783378 required")
    if sys.platform != "linux":
        parser.error("Linux RUSAGE_THREAD required")
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
    stream = args.output.open("w", encoding="utf-8") if args.output else nullcontext(sys.stdout)
    env = dict(kernel=platform.release(), python=platform.python_version(),
               cpu_affinity=sorted(os.sched_getaffinity(0)))
    with stream as output, worker_pair() as (channels, pids):
        for seed in range(args.seed, args.seed + args.repeats):
            rng = random.Random(f"case order {seed}")
            cases = [(topology, mix, loss) for topology in TOPOLOGIES for mix in MIXES
                     for loss in LOSSES]
            rng.shuffle(cases)
            for topology, mix, loss in cases:
                order = list(MODES)
                rng.shuffle(order)
                row = run_trial(channels, pids, seed, args.tasks, args.unit, topology, mix, loss, order)
                print(json.dumps(dict(env=env, **row), separators=(",", ":")), file=output,
                      flush=True)


if __name__ == "__main__":
    main()
