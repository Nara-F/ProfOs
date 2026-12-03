"""Count AMDGPU command submissions inside marked GL windows; timing is out of scope."""
import argparse
import ctypes as ct
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from gpu import compile_gpu, load_gpu

# Every case executes 8192 shader lanes times the same 147456 total loop rounds.
BASE = [2048, 16384] * 8
CASES = {"batch_16": [BASE], "batch_8": [[sum(BASE) // 8] * 8],
         "batch_1": [[sum(BASE)]], "finish_each": [[r] for r in BASE]}


def child(library, reps):
    gpu, renderer = load_gpu(library)
    rounds = (ct.c_uint32 * len(BASE))(*BASE)
    if gpu.gpu_run(rounds, len(BASE), 0, 0, None) or gpu.gpu_read(rounds, len(BASE), 0, None):
        raise RuntimeError("GPU warmup failed")
    for rep in range(reps):
        for name, batches in CASES.items():
            for idx, batch in enumerate(batches):
                key = f"{rep}/{name}/{idx}"
                rounds = (ct.c_uint32 * len(batch))(*batch)
                os.write(2, f"PROFOS_BEGIN {key}\n".encode())
                status = gpu.gpu_run(rounds, len(batch), 0, 0, None)
                os.write(2, f"PROFOS_END {key}\n".encode())
                if status or gpu.gpu_read(rounds, len(batch), 0, None):
                    raise RuntimeError(f"Dispatch verification failed at {key}")
    print(renderer)


def parse_trace(trace):
    counts, pending = {}, {}
    active = None
    for line in trace.splitlines():
        marker = re.search(r'write\(2[^,]*, "PROFOS_(BEGIN|END) ([\w/]+)\\n"', line)
        if marker:
            kind, window = marker.groups()
            if kind == "BEGIN" and active is None and window not in counts:
                active = window
                counts[window] = 0
            elif kind == "END" and active == window:
                active = None
            else:
                raise RuntimeError(f"Ambiguous trace marker: {line}")
        tid = line.split()[0]
        if active and "DRM_IOCTL_AMDGPU_CS " in line and "/dev/dri/" in line:
            if tid in pending:
                raise RuntimeError(f"Overlapping ioctls from one thread: {line}")
            pending[tid] = active
        elif tid not in pending or "<... ioctl resumed>" not in line:
            continue
        if "<unfinished ...>" in line:
            continue
        if not re.search(r'= 0\s*$', line):
            raise RuntimeError(f"Unsuccessful AMDGPU submission: {line}")
        counts[pending.pop(tid)] += 1
    if active or pending:
        raise RuntimeError("Truncated strace")
    return counts


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--reps", type=int, default=3)
    p.add_argument("--summary", type=Path, default=Path("outputs/gpu-submissions.json"))
    p.add_argument("--child-library", help=argparse.SUPPRESS)
    args = p.parse_args()
    if args.reps < 1:
        p.error("use positive --reps")
    if args.child_library:
        child(args.child_library, args.reps)
        return
    with tempfile.TemporaryDirectory() as d:
        library = compile_gpu(d)
        path = Path(d, "strace.log")
        command = ["strace", "-f", "-yy", "-X", "verbose", "-e", "trace=write,ioctl", "-o", str(path),
                   sys.executable, __file__, "--child-library", str(library), "--reps", str(args.reps)]
        proc = subprocess.run(command, text=True, capture_output=True)
        if proc.returncode:
            raise RuntimeError(proc.stderr)
        counts = parse_trace(path.read_text())
    output = {}
    for name, batches in CASES.items():
        per_rep = [sum(counts[f"{r}/{name}/{i}"] for i in range(len(batches))) for r in range(args.reps)]
        if min(per_rep) == 0:
            raise RuntimeError("No AMDGPU_CS decoded in a whole verified case; inspect strace support")
        output[name] = dict(dispatches=sum(map(len, batches)), finish_windows=len(batches),
                            successful_cs_ioctls_per_rep=per_rep)
    summary = dict(renderer=proc.stdout.strip(), kernel=platform.release(), reps=args.reps,
                   strace=subprocess.check_output(["strace", "-V"], text=True).splitlines()[0],
                   shader_lanes_per_dispatch=8192, sum_rounds=sum(BASE), cases=output)
    args.summary.parent.mkdir(parents=True, exist_ok=True)
    args.summary.write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
