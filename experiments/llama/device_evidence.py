"""Read fenced AMDGPU client counters and optional command submissions per decode."""

import argparse
import hashlib
import json
import re
from pathlib import Path


def engine_windows(rows):
    """A changing client/counter set, a regressing sample or an empty set gives no delta."""
    windows = {}
    begin = None
    high_water = {}
    start_stable = False
    for r in rows:
        if r.get("profos_vk") == 1:
            continue
        if r["profos_device"] != 1:
            raise ValueError("unknown device ledger format")
        decode_id = r["decode_id"]
        clients = r["clients"]
        counters = {(client, engine): ns for client, engines in clients.items()
                    for engine, ns in engines.items()}
        stable = all(ns >= high_water.get(k, 0) for k, ns in counters.items())
        for k, ns in counters.items():
            high_water[k] = max(ns, high_water.get(k, 0))
        if r["phase"] == "begin" and begin is None and decode_id not in windows:
            begin = r
            start_stable = stable
        elif r["phase"] == "end" and begin is not None and begin["decode_id"] == decode_id:
            before = begin["clients"]
            same = clients.keys() == before.keys() and all(
                engines.keys() == before[c].keys() for c, engines in clients.items())
            windows[decode_id] = {}
            if counters and same and stable and start_stable:
                windows[decode_id] = {
                    c: {engine: ns - before[c][engine] for engine, ns in engines.items()}
                    for c, engines in clients.items()
                }
            begin = None
        else:
            raise ValueError(f"overlap, duplicate or mismatched device window: {r}")
    if begin is not None or not windows:
        raise ValueError("incomplete device ledger")
    return windows


def vulkan_windows(rows):
    """Only nonempty vkQueueSubmit calls are instrumented. Preserve out-of-window work."""
    def counters():
        return {"queue_calls": 0, "command_buffers": 0, "dispatches": 0}

    windows = {}
    outside = counters()
    active = None
    for r in rows:
        if r.get("profos_vk") == 1:
            commands = r["command_buffers"]
            dispatches = r["dispatches"]
            if commands < 1 or dispatches < 0:
                raise ValueError(f"invalid successful Vulkan submission: {r}")
            group = outside if active is None else windows[active]
            group["queue_calls"] += 1
            group["command_buffers"] += commands
            group["dispatches"] += dispatches
        elif r.get("profos_device") == 1:
            decode_id = r["decode_id"]
            if r["phase"] == "begin" and active is None and decode_id not in windows:
                active = decode_id
                windows[active] = counters()
            elif r["phase"] == "end" and decode_id == active:
                active = None
            else:
                raise ValueError(f"invalid decode boundary: {r}")
        else:
            raise ValueError("unknown device ledger format")
    if active is not None or not windows:
        raise ValueError("incomplete device ledger")
    return windows, outside


# Follow all server threads in one ordered file: -f -yy -s 160 -X verbose -e trace=write,ioctl
MARKER = re.compile(r'write\(\d+[^,]*, "\{\\"profos_device\\":1,\\"phase\\":\\"(begin|end)\\",\\"decode_id\\":(\d+),')


def command_submissions(lines):
    windows = {}
    pending = {}
    active = None
    outside = 0
    for line in lines:
        marker = MARKER.search(line)
        if marker:
            phase, decode_id = marker[1], int(marker[2])
            if pending:
                raise ValueError("an AMDGPU submission straddles a decode boundary")
            if phase == "begin" and active is None and decode_id not in windows:
                active = decode_id
                windows[active] = 0
            elif phase == "end" and active == decode_id:
                active = None
            else:
                raise ValueError(f"invalid strace decode boundary: {line}")
        is_cs = "DRM_IOCTL_AMDGPU_CS " in line and "/dev/dri/" in line and "ioctl(" in line
        if not is_cs and "<... ioctl resumed>" not in line:
            continue
        tid = line.split()[0]
        if is_cs:
            if tid in pending:
                raise ValueError("nested syscalls on one TID")
            pending[tid] = active
        if tid not in pending or "<unfinished ...>" in line:
            continue
        owner = pending.pop(tid)
        if not re.search(r"= 0\s*$", line):
            raise ValueError(f"failed or undecoded command submission: {line}")
        if owner is None:
            outside += 1
        else:
            windows[owner] += 1
    if pending or active is not None or not windows:
        raise ValueError("incomplete trace or missing device markers (use -s 160)")
    return windows, outside


def compact(trials, windows, vk, counts):
    groups = {k: dict(decodes=0, queue_calls=0, command_buffers=0, dispatches=0, successful_cs=0,
                      cs_equals_queue_calls=0, positive_compute_samples=0, compute_ns=0)
              for k in ("one_tenant", "two_tenants")}
    seen = set()
    for trial in trials:
        broker = {r["ticket"]: (r["tenant"], r["task_id"]) for r in trial["broker"]}
        tasks = {}
        for r in trial["admissions"]:
            tenant, returned_id = broker[r["ticket"]]
            if r["task_id"] != returned_id or returned_id in tasks:
                raise ValueError("admission and returned task disagree")
            tasks[returned_id] = tenant
        for d in trial["decodes"]:
            i = d["decode_id"]
            if i in seen or d["status"] or not d["complete"] or not d["fenced"]:
                raise ValueError("incomplete or duplicate decode")
            seen.add(i)
            tenants = {tasks[m["task_id"]] for m in d["members"]}
            if len(tenants) not in (1, 2):
                raise ValueError("unexpected decode membership")
            group = groups["one_tenant" if len(tenants) == 1 else "two_tenants"]
            group["decodes"] += 1
            for field, value in vk[i].items():
                group[field] += value
            group["successful_cs"] += counts[i]
            group["cs_equals_queue_calls"] += counts[i] == vk[i]["queue_calls"]
            clients = windows[i]
            if len(clients) == 1:
                ns = next(iter(clients.values())).get("drm-engine-compute")
                if ns is not None and ns > 0:
                    group["positive_compute_samples"] += 1
                    group["compute_ns"] += ns
    return dict(groups=groups, unscored_decodes=len(windows.keys() - seen),
                seeds=sorted({t["seed"] for t in trials}), cases=len(trials))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("device_log", type=Path)
    parser.add_argument("--strace", type=Path)
    parser.add_argument("--trials", type=Path, help="write compact per-membership totals, excluding warmup")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with args.device_log.open() as f:
        rows = [json.loads(line) for line in f]
    windows = engine_windows(rows)
    vk, other = vulkan_windows(rows)
    result = {"engine_ns_by_decode": windows, "vulkan_by_decode": vk, "vulkan_outside": other}
    if args.strace:
        with args.strace.open(errors="replace") as f:
            counts, outside = command_submissions(f)
        if counts.keys() != windows.keys():
            raise ValueError("device ledger and syscall trace have different decode IDs")
        result.update(successful_cs_by_decode=counts, successful_cs_outside=outside)
    if args.trials:
        if not args.strace:
            parser.error("--trials requires a syscall trace")
        trials = [json.loads(line) for line in args.trials.read_text().splitlines()]
        result = compact(trials, windows, vk, counts)
        result.update(successful_cs_outside=outside, vulkan_outside=other)
        result["input_sha256"] = {
            k: hashlib.sha256(v.read_bytes()).hexdigest()
            for k, v in (("strace", args.strace), ("device_log", args.device_log), ("trials", args.trials))
        }
    data = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(data)
    else:
        print(data, end="")


if __name__ == "__main__":
    main()
