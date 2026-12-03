"""Compare independent DRM clients running the same batches alone and together."""
import argparse
import ctypes as ct
import json
import multiprocessing as mp
import platform
import random
import tempfile
import time
from pathlib import Path

from gpu import COUNTS, U32P, compile_gpu, fdinfo, load_gpu, median


def gfx():
    clients = fdinfo()
    if len(clients) != 1:
        raise RuntimeError(f"Expected one deduplicated AMDGPU client, found {list(clients)}")
    key, counters = next(iter(clients.items()))
    return key, counters["drm-engine-gfx"]


def worker(library, channel, barrier):
    try:
        gpu, renderer = load_gpu(library)
        gpu.gpu_start_async.argtypes = [U32P, ct.c_int]
        n = 8
        rounds = (ct.c_uint32 * n)(*([2048] * n))
        if gpu.gpu_run(rounds, n, 0, 0, None) or gpu.gpu_read(rounds, n, 0, None):
            raise RuntimeError("Warmup failed")
        client, _ = gfx()
        channel.send((renderer, client))
        while (cmd := channel.recv()) is not None:
            count, together = cmd
            rounds[:] = [count] * n
            _, before = gfx()
            if together:
                barrier.wait()
            start = time.monotonic_ns()
            if gpu.gpu_start_async(rounds, n):
                raise RuntimeError("GPU submission failed")
            flushed = time.monotonic_ns()
            if together:
                barrier.wait()
            pending = gpu.gpu_pending()
            polled = time.monotonic_ns()
            if pending < 0 or gpu.gpu_finish_async():
                raise RuntimeError("GPU completion check failed")
            end = time.monotonic_ns()
            key, after = gfx()
            if key != client or after < before or gpu.gpu_read(rounds, n, 0, None):
                raise RuntimeError("Client accounting or output verification failed")
            channel.send(dict(client=client, rounds=count, start_ns=start, flushed_ns=flushed,
                              polled_ns=polled, pending=bool(pending), end_ns=end,
                              gfx_start_ns=before, gfx_end_ns=after, gfx_ns=after - before))
    except Exception as exc:
        channel.send({"error": repr(exc)})
    finally:
        channel.close()


def receive(channel):
    if not channel.poll(30):
        raise TimeoutError("No response from GPU worker")
    msg = channel.recv()
    if isinstance(msg, dict) and "error" in msg:
        raise RuntimeError(msg["error"])
    return msg


def run(build, reps, seed):
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(2, timeout=10)
    library = compile_gpu(build)
    rng = random.Random(seed)
    rows, channels, processes = [], {}, []
    try:
        for owner in "AB":
            channels[owner], child = ctx.Pipe()
            proc = ctx.Process(target=worker, args=(library, child, barrier))
            proc.start()
            child.close()
            processes.append(proc)
        info = [receive(ch) for ch in channels.values()]
        renderer, client_a = info[0]
        renderer_b, client_b = info[1]
        if (renderer_b != renderer or client_a == client_b or
                client_a.split("/")[0] != client_b.split("/")[0]):
            raise RuntimeError(f"Expected distinct clients on one physical device: {info}")
        for rep in range(reps):
            profiles = list(COUNTS)
            rng.shuffle(profiles)
            for profile in profiles:
                order = list("AB")
                rng.shuffle(order)
                phases = [order, ["together"]]
                rng.shuffle(phases)
                counts = dict(zip("AB", COUNTS[profile]))
                for phase in phases:
                    for label in phase:
                        together = label == "together"
                        owners = "AB" if together else label
                        for o in owners:
                            channels[o].send((counts[o], together))
                        values = {o: receive(channels[o]) for o in owners}
                        rows.append(dict(rep=rep, profile=profile, phase=label, values=values))
    finally:
        for channel in channels.values():
            try:
                channel.send(None)
            except (EOFError, BrokenPipeError):
                pass
            channel.close()
        for proc in processes:
            proc.join(timeout=2)
            if proc.is_alive():
                proc.terminate()
                proc.join()
    return renderer, rows


def summarize(rows):
    out = {}
    for profile in COUNTS:
        trials = [r for r in rows if r["profile"] == profile]
        solo = {(r["rep"], r["phase"]): r["values"][r["phase"]]["gfx_ns"] for r in trials
                if r["phase"] in ("A", "B")}
        pairs = [r for r in trials if r["phase"] == "together"]
        expected = profile[0] if profile != "balanced" else None
        pending = 0
        heavier_correct = 0
        ratios, reference_ratios = [], []
        changes = {"A": [], "B": []}
        for r in pairs:
            a, b = (r["values"][o] for o in "AB")
            if min(a["gfx_ns"], b["gfx_ns"], solo[r["rep"], "A"], solo[r["rep"], "B"]) <= 0:
                raise RuntimeError("No positive client engine-time evidence")
            pending += a["pending"] and b["pending"]
            ratios.append(a["gfx_ns"] / b["gfx_ns"])
            reference_ratios.append(solo[r["rep"], "A"] / solo[r["rep"], "B"])
            if expected:
                heavier_correct += r["values"][expected]["gfx_ns"] > r["values"][
                    "B" if expected == "A" else "A"]["gfx_ns"]
            for o in "AB":
                changes[o].append(100 * (r["values"][o]["gfx_ns"] / solo[r["rep"], o] - 1))
        out[profile] = dict(batches=len(pairs), both_fences_observed_pending=pending,
                            heavy_owner_rank_correct=heavier_correct if expected else None,
                            concurrent_A_over_B_gfx_median=median(ratios),
                            concurrent_A_over_B_gfx_range=[round(min(ratios), 3), round(max(ratios), 3)],
                            solo_A_over_B_gfx_median=median(reference_ratios),
                            concurrent_vs_solo_gfx_pct_median={k: median(v) for k, v in changes.items()})
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--reps", type=int, default=24)
    p.add_argument("--seed", type=int, default=617)
    p.add_argument("--raw", type=Path, default=Path("outputs/gpu-clients.jsonl"))
    p.add_argument("--summary", type=Path, default=Path("outputs/gpu-clients-summary.json"))
    args = p.parse_args()
    if args.reps < 1 or args.raw.resolve() == args.summary.resolve():
        p.error("use positive --reps and distinct output paths")
    with tempfile.TemporaryDirectory() as build:
        renderer, rows = run(build, args.reps, args.seed)
    metadata = dict(renderer=renderer, kernel=platform.release(), reps=args.reps, seed=args.seed,
                    dispatches_per_client=8, counts=COUNTS,
                    clients={o: next(r["values"][o]["client"] for r in rows if o in r["values"])
                             for o in "AB"})
    for dest in (args.raw, args.summary):
        dest.parent.mkdir(parents=True, exist_ok=True)
    args.raw.write_text("".join(json.dumps(dict(**metadata, **r)) + "\n" for r in rows))
    args.summary.write_text(json.dumps(dict(**metadata, profiles=summarize(rows)), indent=2) + "\n")


if __name__ == "__main__":
    main()
