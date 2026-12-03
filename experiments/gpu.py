"""Shared physical AMDGPU client, matched GL query/barrier controls. Linux, EGL/GL 4.3."""
import argparse
import ctypes as ct
import json
import platform
import random
import re
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

COUNTS = {"A-heavy": (16384, 2048), "B-heavy": (2048, 16384), "balanced": (9216, 9216)}
MODES = {"plain": (0, 0), "query": (1, 0), "barrier": (0, 1), "barrier_query": (1, 1)}
U32P = ct.POINTER(ct.c_uint32)
U64P = ct.POINTER(ct.c_uint64)


def compile_gpu(build):
    source = Path(__file__).with_suffix(".c")
    library = Path(build) / "gpu.so"
    subprocess.run(["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-shared",
                    "-fPIC", str(source), "-o", str(library), "-lEGL", "-lGL"], check=True)
    return library


def load_gpu(library):
    gpu = ct.CDLL(str(library))
    gpu.gpu_init.restype = ct.c_char_p
    gpu.gpu_run.argtypes = [U32P, ct.c_int, ct.c_int, ct.c_int, U64P]
    gpu.gpu_read.argtypes = [U32P, ct.c_int, ct.c_int, U64P]
    info = gpu.gpu_init()
    if not info:
        raise RuntimeError("Cannot initialize surfaceless OpenGL 4.3 with a timer query")
    renderer = info.decode()
    if "radeonsi" not in renderer.lower() or not fdinfo():
        raise RuntimeError(f"Expected Mesa radeonsi with a visible AMDGPU DRM client: {renderer}")
    return gpu, renderer


def fdinfo():
    clients = {}
    for fd in Path("/proc/self/fdinfo").iterdir():
        try:
            data = dict(line.split(":", 1) for line in fd.read_text().splitlines())
        except FileNotFoundError:
            continue
        if data.get("drm-driver", "").strip() != "amdgpu":
            continue
        # The PCI device plus kernel client ID deduplicates duplicated file descriptors.
        key = "/".join(data[k].strip() for k in ("drm-pdev", "drm-client-id"))
        counters = {k: int(v.split()[0]) for k, v in data.items()
                    if k.startswith("drm-engine-") and re.fullmatch(r"\s*\d+ ns", v)}
        clients[key] = counters
    return clients


def measure(gpu, owners, profile, mode, prefix):
    timed, barrier = MODES[mode]
    # This submitter carries the synthetic source label in its in-order query ledger.
    # There is no credential validation at the GL or kernel boundary.
    tickets = [(f"{prefix}/{i}", o, COUNTS[profile][0 if o == "A" else 1]) for i, o in enumerate(owners)]
    n = len(tickets)
    rounds = (ct.c_uint32 * n)(*(job[2] for job in tickets))
    gpu_ns = (ct.c_uint64 * n)()
    cpu_ns = (ct.c_uint64 * n)()
    before = fdinfo()
    start = time.monotonic_ns()
    status = gpu.gpu_run(rounds, n, timed, barrier, cpu_ns)
    wall_ns = time.monotonic_ns() - start
    after = fdinfo()
    if status or gpu.gpu_read(rounds, n, timed, gpu_ns):
        raise RuntimeError("GL execution/query or per-dispatch output check failed")
    if before.keys() != after.keys():
        raise RuntimeError("DRM client set changed during a batch")
    # AMDGPU omits engine keys on some idle clients. Treat an absent field as
    # unavailable, and fail closed on any observed counter regression.
    gfx = "drm-engine-gfx"
    gfx_ns = None
    if len(before) == 1:
        key = next(iter(before))
        if gfx in before[key] and gfx in after[key] and before[key][gfx] <= after[key][gfx]:
            gfx_ns = after[key][gfx] - before[key][gfx]
    records = [dict(request_id=rid, owner=owner, label=owner, rounds=r,
                    submit_cpu_ns=cpu_ns[i] if timed else None,
                    query_elapsed_ns=gpu_ns[i] if timed else None)
               for i, (rid, owner, r) in enumerate(tickets)]
    return dict(mode=mode, tasks=records, wall_ns=wall_ns, drm_before=before,
                drm_after=after, drm_gfx_ns=gfx_ns)


def median(values, places=3):
    return round(statistics.median(values), places) if values else None


def summarize(rows):
    out = {}
    for profile in COUNTS:
        scenarios = [r for r in rows if r["profile"] == profile]
        by_mode = {mode: {r["rep"]: r for r in scenarios if r["mode"] == mode} for mode in MODES}
        packed = {}
        for mode, runs in by_mode.items():
            timed, _ = MODES[mode]
            gfx_ns = [r["drm_gfx_ns"] for r in runs.values() if r["drm_gfx_ns"] is not None]
            ratios = [100 * (r["wall_ns"] / by_mode["plain"][rep]["wall_ns"] - 1)
                      for rep, r in runs.items()]
            entry = dict(wall_us_median=median([r["wall_ns"]/1000 for r in runs.values()]),
                         paired_wall_change_vs_plain_pct_median=median(ratios),
                         paired_wall_change_vs_plain_pct_range=[round(min(ratios), 3),
                                                                round(max(ratios), 3)],
                         gfx_us_median=median([v / 1000 for v in gfx_ns]),
                         gfx_counter_valid_batches=len(gfx_ns))
            if timed:
                valid_shares, gaps = [], []
                zeros = 0
                cpu_shares = []
                for r in runs.values():
                    tasks = r["tasks"]
                    durations = [t["query_elapsed_ns"] for t in tasks]
                    null_durations = durations.count(0)
                    zeros += null_durations
                    cpu_sum = sum(t["submit_cpu_ns"] for t in tasks)
                    if cpu_sum:
                        cpu_shares.append(100 * sum(t["submit_cpu_ns"] for t in tasks
                                                    if t["label"] == "A") / cpu_sum)
                    if null_durations:
                        continue
                    total = sum(durations)
                    valid_shares.append(100 * sum(t["query_elapsed_ns"] for t in tasks
                                                  if t["label"] == "A") / total)
                    if r["drm_gfx_ns"]:
                        gaps.append(100 * (total / r["drm_gfx_ns"] - 1))
                entry.update(zero_queries=zeros, queries=16 * len(runs),
                             positive_only_batches=len(valid_shares),
                             gpu_A_share_pct_median=median(valid_shares),
                             gpu_A_share_pct_range=([round(min(valid_shares), 3),
                                                     round(max(valid_shares), 3)] if valid_shares else None),
                             abs_gap_from_count_split_pp_median=median([abs(v - 50) for v in valid_shares]),
                             submit_cpu_A_share_pct_median=median(cpu_shares),
                             query_sum_vs_gfx_pct_median=median(gaps))
            packed[mode] = entry
        out[profile] = packed
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reps", type=int, default=12)
    parser.add_argument("--seed", type=int, default=617)
    parser.add_argument("--raw", type=Path, default=Path("outputs/gpu.jsonl"))
    parser.add_argument("--summary", type=Path, default=Path("outputs/gpu-summary.json"))
    args = parser.parse_args()
    if args.reps < 1 or args.raw.resolve() == args.summary.resolve():
        parser.error("use positive --reps and distinct output paths")
    rng = random.Random(args.seed)
    with tempfile.TemporaryDirectory() as build:
        gpu, renderer = load_gpu(compile_gpu(build))
        owners = list("AB" * 8)
        for mode in MODES:
            measure(gpu, owners, "A-heavy", mode, f"warmup-{mode}")
        rows = []
        for rep in range(args.reps):
            profiles = list(COUNTS)
            rng.shuffle(profiles)
            for profile in profiles:
                rng.shuffle(owners)
                modes = list(MODES)
                rng.shuffle(modes)
                for mode in modes:
                    row = measure(gpu, owners, profile, mode, f"{rep}/{profile}/{mode}")
                    rows.append(dict(rep=rep, profile=profile, **row))
    metadata = dict(seed=args.seed, reps=args.reps, renderer=renderer, kernel=platform.release(),
                    groups=128, lanes_per_group=64, per_owner_dispatches=8, counts=COUNTS)
    summary = dict(**metadata, profiles=summarize(rows))
    for dest in (args.raw, args.summary):
        dest.parent.mkdir(parents=True, exist_ok=True)
    args.raw.write_text("".join(json.dumps(dict(**metadata, **row)) + "\n" for row in rows))
    args.summary.write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
