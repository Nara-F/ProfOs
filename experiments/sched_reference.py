"""Linux guest scheduler accounting for a dedicated, single-threaded shared worker."""
import argparse
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import platform
import random
import re
import statistics
import time
import uuid


EVENT = re.compile(r"\[(\d+)\]\s+.*?(\d+)\.(\d+):\s+sched_switch:\s+(.*)$")
ROLES = ("A", "B")


def schedule(seed, tasks, heavy, loss):
    rng = random.Random(seed)
    sides = [side for side in (0, 1) for _ in range(tasks)]
    rng.shuffle(sides)
    ids = rng.sample(range(2**40), len(sides))
    missing = set(rng.sample(ids, tasks)) if loss == "half" else set()
    result = []
    for side, rid in zip(sides, ids):
        owner = heavy if side == 0 else ("B" if heavy == "A" else "A")
        result.append((rid, 18000 if side == 0 else 3000, owner, None if rid in missing else owner))
    return result


def worker(pipe):
    pipe.send(os.getpid())
    jobs = pipe.recv()
    # Establish a complete switch-in before any measured request.
    time.sleep(.01)
    rows = []
    for rid, rounds, label in jobs:
        start = time.monotonic_ns()
        cpu_start = time.thread_time_ns()
        hashlib.pbkdf2_hmac("sha256", b"request", b"work", rounds)
        time.sleep(.001)  # ensures wall time contains an independently observable off-CPU interval
        hashlib.pbkdf2_hmac("sha256", b"request", b"work", rounds)
        cpu = time.thread_time_ns() - cpu_start
        rows.append((rid, label, start, time.monotonic_ns(), cpu))
    pipe.send(rows)
    pipe.recv()  # remain alive until the controller stops tracing


def segments(trace, pid, first, last):
    spans = []
    active = None
    # The trace can begin while the worker is running. An initial orphan switch-out
    # only anchors the state before measurement. Reject any intersecting open end.
    seen = False
    latest = -1
    resolution_ns = 1
    for line in trace.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        match = EVENT.search(line)
        if not match:
            raise ValueError(f"unexpected scheduler trace record: {line[:200]}")
        cpu, sec, frac, detail = match.groups()
        if len(frac) > 9:
            raise ValueError("unsupported trace timestamp")
        ts = int(sec) * 10**9 + int(frac.ljust(9, "0"))
        resolution_ns = max(resolution_ns, 10 ** (9 - len(frac)))
        if ts < latest:
            raise ValueError("unordered scheduler timestamps")
        latest = ts
        prev = re.search(r"\bprev_pid=(\d+)\b", detail)
        nxt = re.search(r"\bnext_pid=(\d+)\b", detail)
        if not prev or not nxt:
            raise ValueError(f"unrecognized sched_switch fields: {detail[:200]}")
        outgoing, incoming = int(prev[1]) == pid, int(nxt[1]) == pid
        if outgoing == incoming:
            raise ValueError("switch does not identify one transition for the filtered worker")
        if outgoing:
            if active is None:
                if seen or ts >= first:
                    raise ValueError("unmatched switch-out in measurement window")
            else:
                start, source = active
                if source != int(cpu):
                    raise ValueError("switch-out CPU differs from switch-in CPU")
                spans.append((start, ts, source))
            active = None
        else:
            if active is not None:
                raise ValueError("missing worker switch-out")
            active = (ts, int(cpu))
        seen = True
    if active is not None and active[0] <= last:
        raise ValueError("unterminated switch-in in measurement window")
    if not spans or spans[0][0] > first or spans[-1][1] < last:
        raise ValueError("trace fails to bracket the complete worker workload")
    return spans, resolution_ns


def intersect(spans, start, end):
    # Clip switches crossing either task edge; a migration starts a new segment.
    return sum(max(0, min(end, b) - max(start, a)) for a, b, _ in spans)


def lost_events(instance):
    counts = {}
    files = list((instance / "per_cpu").glob("cpu*/stats"))
    if not files:
        raise ValueError("per-CPU ring buffer stats unavailable")
    for path in files:
        fields = dict(line.split(":", 1) for line in path.read_text().splitlines() if ":" in line)
        for key in ("overrun", "commit overrun", "dropped events"):
            value = int(fields[key].strip())
            counts[key] = value + counts.get(key, 0)
    if any(counts.values()):
        raise ValueError(f"trace buffer lost records: {counts}")
    return counts


def capture(pid, pipe, wire):
    roots = (Path("/sys/kernel/tracing"), Path("/sys/kernel/debug/tracing"))
    base = next((p for p in roots if (p / "instances").is_dir()), None)
    if base is None:
        raise RuntimeError("mounted tracefs with instances required")
    instance = base / "instances" / f"profos-{uuid.uuid4().hex}"
    instance.mkdir()
    def write(path, value):
        (instance / path).write_text(str(value))
    event = "events/sched/sched_switch"
    try:
        write("tracing_on", 0)
        write("current_tracer", "nop")
        write("events/enable", 0)
        write("buffer_size_kb", 256)
        write("trace_clock", "mono")
        if "[mono]" not in (instance / "trace_clock").read_text():
            raise RuntimeError("trace clock does not match CLOCK_MONOTONIC")
        write("options/context-info", 1)
        write(f"{event}/filter", f"prev_pid == {pid} || next_pid == {pid}")
        write(f"{event}/enable", 1)
        write("trace", "\n")
        write("tracing_on", 1)
        pipe.send(wire)
        if not pipe.poll(90):
            raise RuntimeError("timed out waiting for shared worker")
        rows = pipe.recv()
        # Wait for the final switch-out of the worker blocked on pipe.recv().
        time.sleep(.03)
        write("tracing_on", 0)
        lost = lost_events(instance)
        trace = (instance / "trace").read_text()
    finally:
        try:
            write("tracing_on", 0)
        finally:
            instance.rmdir()
    return rows, trace, lost


def run(args):
    manifests = []
    for seed in range(args.seed, args.seed + args.repeats):
        for heavy in ROLES:
            for loss in ("none", "half"):
                manifests.append((seed, heavy, loss, schedule(seed, args.tasks, heavy, loss)))
    wire = [(rid, rounds, label) for _, _, _, jobs in manifests for rid, rounds, _, label in jobs]
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=worker, args=(child,))
    proc.start()
    child.close()
    try:
        pid = parent.recv()
        if pid != proc.pid:
            raise ValueError("unexpected worker identity")
        rows, trace, lost = capture(pid, parent, wire)
        parent.send(None)
    finally:
        if proc.is_alive() and not parent.closed:
            parent.close()
        proc.join(1)
        if proc.is_alive():
            proc.terminate()
            proc.join()
    if len(rows) != len(wire):
        raise ValueError("incomplete worker response")
    spans, quantization = segments(trace, pid, rows[0][2], rows[-1][3])
    summaries, all_errors = [], []
    cursor = 0
    for seed, heavy, loss, jobs in manifests:
        clocks = {"thread": {k: 0 for k in ("A", "B", "unknown")},
                  "scheduler": {k: 0 for k in ("A", "B", "unknown")}}
        truth = {"A": 0, "B": 0}
        task_errors = []
        for rid, _, owner, label in jobs:
            observed_id, observed_label, start, end, usage = rows[cursor]
            if (rid, label) != (observed_id, observed_label):
                raise ValueError("submitted and completed jobs disagree")
            if cursor and rows[cursor - 1][3] >= start:
                raise ValueError("overlapping or unordered task windows")
            cursor += 1
            sched = intersect(spans, start, end)
            if not 0 < sched < end - start or usage <= 0:
                raise ValueError("task lacks a measurable on-CPU or forced off-CPU window")
            clocks["thread"][observed_label or "unknown"] += usage
            clocks["scheduler"][observed_label or "unknown"] += sched
            truth[owner] += sched
            task_errors.append(abs(usage - sched))
        all_errors.extend(task_errors)
        sched_total = sum(truth.values())
        summaries.append(dict(seed=seed, heavy=heavy, loss=loss, attributed_ns=clocks,
                              oracle_sched_ns=truth,
                              heavy_reference_pct=round(100 * truth[heavy] / sched_total, 3),
                              max_abs_task_delta_ns=max(task_errors)))
    return dict(kernel=platform.release(), clock="CLOCK_MONOTONIC", trace_clock="mono",
                worker_count=1, tasks_per_owner=args.tasks, requests=len(rows),
                switches_in_complete_pairs=len(spans) * 2, migrations=sum(
                    a[2] != b[2] for a, b in zip(spans, spans[1:])),
                trace_timestamp_quantum_ns=quantization, lost=lost,
                median_abs_task_delta_ns=statistics.median(all_errors),
                max_abs_task_delta_ns=max(all_errors), batches=summaries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=731)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--tasks", type=int, default=8, help="requests per logical tenant")
    args = parser.parse_args()
    if min(args.repeats, args.tasks) < 1:
        parser.error("positive repeats and task counts required")
    print(json.dumps(run(args), separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
