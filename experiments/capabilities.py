"""Probe local Linux accounting interfaces without enabling tracing or moving tasks.

Run with python3 experiments/capabilities.py. Output is one JSON document.
"""

import ctypes
import errno
import json
import os
import platform
import struct
import time
from pathlib import Path


def failure(exc):
    return {"error": errno.errorcode.get(exc.errno, str(exc.errno))}


def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError as exc:
        return failure(exc)


def perf_self(event_type, config):
    # Linux perf_event_attr v0, enabled, counting user mode on the calling thread.
    # Skip unknown syscall ABIs rather than issuing a syscall with a guessed number.
    nr = {"x86_64": 298, "aarch64": 241}.get(platform.machine())
    if nr is None or struct.calcsize("P") != 8:
        return {"error": "untested syscall ABI"}
    attr = ctypes.create_string_buffer(64)
    struct.pack_into("=IIQ", attr, 0, event_type, 64, config)
    struct.pack_into("=Q", attr, 40, (1 << 5) | (1 << 6))  # exclude kernel, hypervisor
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    fd = libc.syscall(nr, ctypes.byref(attr), 0, -1, -1, 8)  # PERF_FLAG_FD_CLOEXEC
    if fd == -1:
        return {"error": errno.errorcode[ctypes.get_errno()]}
    try:
        return {"counter": struct.unpack("=Q", os.read(fd, 8))[0]}
    except OSError as exc:
        return failure(exc)
    finally:
        os.close(fd)


def tracefs():
    root = Path("/sys/kernel/tracing")
    events = ("sched/sched_switch", "gpu_scheduler/drm_sched_job_run",
              "gpu_scheduler/drm_sched_job_done", "amdgpu/amdgpu_sched_run_job")
    files = ("tracing_on", "set_event", "set_event_pid", "trace", "trace_pipe", "instances")
    return {
        "global_tracing_on": read(root / "tracing_on"),
        "global_access": {name: {"read": os.access(root / name, os.R_OK),
                                 "write": os.access(root / name, os.W_OK)} for name in files},
        "tracepoints": {event: {"id": read(root / "events" / event / "id"),
                                "enable_writable": os.access(root / "events" / event / "enable", os.W_OK)}
                        for event in events},
    }


def cgroup_v2():
    for line in Path("/proc/self/cgroup").read_text().splitlines():
        if line.startswith("0::"):
            rel = line[3:].lstrip("/")
            # A cgroup namespace may present a path outside the visible mount.
            if ".." in Path(rel).parts:
                return {"error": "cgroup outside visible hierarchy"}
            group = Path("/sys/fs/cgroup") / rel
            return {
                "group": str(group),
                "directory_writable": os.access(group, os.W_OK | os.X_OK),
                "procs_writable": os.access(group / "cgroup.procs", os.W_OK),
                "controllers": read(group / "cgroup.controllers"),
                "subtree_control": read(group / "cgroup.subtree_control"),
                "subtree_control_writable": os.access(group / "cgroup.subtree_control", os.W_OK),
                "cpu_stat": read(group / "cpu.stat"),
            }
    return {"error": "no unified cgroup entry"}


def device(path):
    # Open a fresh client read-only. Some DRM drivers expose engine fields only
    # after work has run. This snapshot measures interface access, not activity.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError as exc:
        return failure(exc)
    try:
        info = read(f"/proc/self/fdinfo/{fd}")
        if not isinstance(info, str):
            return {"opened": True, "fdinfo": info}
        fields = dict(line.split(":", 1) for line in info.splitlines() if ":" in line)
        return {
            "opened": True,
            "drm_fields": {k: v.strip() for k, v in fields.items() if k.startswith(
                ("drm-driver", "drm-client-id", "drm-pdev", "drm-engine-", "drm-cycles-", "drm-total-cycles-"))},
        }
    finally:
        os.close(fd)


def main():
    render = sorted(Path("/dev/dri").glob("renderD*"))
    paths = [*render, Path("/dev/kfd"), *sorted(Path("/dev/accel").glob("accel*"))]
    report = {
        "kernel": platform.release(),
        "machine": platform.machine(),
        "euid": os.geteuid(),
        "perf_event_paranoid": read("/proc/sys/kernel/perf_event_paranoid"),
        "perf_self_userspace": {"task_clock": perf_self(1, 1), "cpu_cycles": perf_self(0, 0)},
        "thread_cpu_clock_ns": time.thread_time_ns(),
        "thread_schedstat": read("/proc/thread-self/schedstat"),
        "tracefs": tracefs(),
        "cgroup_v2": cgroup_v2(),
        "fresh_device_rdonly": {str(p): device(p) for p in paths},
        "gpu_busy_percent": {p.name: read(Path("/sys/class/drm") / p.name / "device/gpu_busy_percent")
                             for p in render},
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
