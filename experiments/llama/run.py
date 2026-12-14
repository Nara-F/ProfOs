"""Replay two real Unix peers through one local llama-server; preserve inputs and receipts."""

import argparse
import concurrent.futures
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ingress import actor, listener, peer_pid

MODEL_SHA = "2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d"
MODES = ("off", "membership", "device")
PROFILES = ("A-long", "B-long", "balanced")


def packet(value):
    return (json.dumps(value, separators=(",", ":")) + "\n").encode()


def tenant(commands):
    while (order := commands.recv()) is not None:
        path, data = order
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(90)
            s.connect(path)
            s.sendall(packet(data))
            with s.makefile("rb") as stream:
                # Return on a separate launcher pipe, outside the billing ledger.
                commands.send(json.loads(stream.readline()))


def submit(base, reg, connection, gate):
    with connection, connection.makefile("rb") as stream:
        issued = json.loads(stream.readline())
        owner = reg[peer_pid(connection)]
        if gate:
            gate.wait(timeout=15)
        req = urllib.request.Request(base + "/completion",
                                     data=packet(dict(issued["body"], profos_ticket=issued["ticket"])),
                                     headers={"Content-Type": "application/json"})
        start = time.monotonic_ns()
        with urllib.request.urlopen(req, timeout=75) as r:
            result = json.load(r)
        end = time.monotonic_ns()
        receipt = dict(ticket=issued["ticket"], task_id=result.get("profos_task_id"),
                       slot=result["id_slot"], prompt=result["timings"]["prompt_n"],
                       predicted=result["tokens_predicted"], evaluated=result["tokens_evaluated"],
                       truncated=result["truncated"],
                       output_sha256=hashlib.sha256(result["content"].encode()).hexdigest())
        connection.sendall(packet(receipt))
    return dict(tenant=owner, ticket=receipt["ticket"], task_id=receipt["task_id"],
                slot=receipt["slot"], start_ns=start, end_ns=end)


def serve_group(base, listener_sock, clients, origin, pool, requests):
    gate = threading.Barrier(len(requests)) if len(requests) > 1 else None
    for job in requests:
        clients[job["owner"]][1].send((listener_sock.getsockname(),
                                       {"ticket": job["ticket"], "body": job["body"]}))
    futures = []
    for _ in requests:
        conn, _ = listener_sock.accept()
        conn.settimeout(90)
        futures.append(pool.submit(submit, base, origin, conn, gate))
    broker = [f.result() for f in futures]
    returns = []
    for job in requests:
        owner = job["owner"]
        ctl = clients[owner][1]
        if not ctl.poll(10):
            raise TimeoutError("missing launcher-side return")
        r = ctl.recv()
        if r["ticket"] != job["ticket"] or r["predicted"] != job["body"]["n_predict"] or r["truncated"]:
            raise ValueError(f"completion disagrees with issued workload: {r}")
        returns.append(dict(tenant=owner, **r))
    return broker, returns


def workload(seed, profile, schedule="warmup", *, pad_short=False, short_tokens=8, prefill=False):
    # Each mirror assigns the exact same two bodies to opposite peers. Tickets are opaque.
    rng = random.Random(seed)
    topics = ["a river", "a bicycle", "a forest", "a compass", "a city", "a bridge"]
    topics = rng.sample(topics, 2)
    owners = ("B", "A") if profile == "B-long" else ("A", "B")
    counts = (28, 28) if profile == "balanced" else (56 - short_tokens, short_tokens)
    if prefill:
        counts = (2, 2)
    jobs = []
    for owner, topic, count in zip(owners, topics, counts):
        body = dict(prompt=f"Write a short story about {topic}. Begin the story now.",
                    n_predict=count, temperature=0, seed=seed, cache_prompt=False,
                    stream=False, ignore_eos=True)
        tag = f"{seed}/{profile}/{schedule}/{len(jobs)}".encode()
        if prefill:
            tag += b"/prefill"
            if profile != "balanced" and not jobs:
                body["prompt"] += " story" * 480
        elif short_tokens != 8 and profile != "balanced":
            tag += f"/short-{short_tokens}".encode()
        if pad_short and count == short_tokens:
            # Offset fewer generated tokens. Verify with the server tokenizer below.
            body["prompt"] += " story" * (counts[0] - counts[1])
            tag += b"/pad-short"
        jobs.append(dict(ticket=hashlib.sha256(tag).hexdigest()[:20], owner=owner, body=body))
    return jobs


def file_end(path):
    return path.stat().st_size if path.exists() else 0


def appended(path, offset):
    if not path.exists():
        return []
    with path.open("rb") as stream:
        stream.seek(offset)
        return [json.loads(line) for line in stream]


@contextmanager
def server(args, folder, mode):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    trace, device = (folder / f for f in ("decode.jsonl", "device.jsonl"))
    env = os.environ.copy()
    for key in ("PROFOS_TRACE", "PROFOS_DEVICE", "PROFOS_DEVICE_LOG", "PROFOS_UBATCH"):
        env.pop(key, None)
    if mode != "off":
        env["PROFOS_TRACE"] = str(trace)
    if mode == "device":
        env.update(PROFOS_DEVICE="1", PROFOS_DEVICE_LOG=str(device))
        if getattr(args, "ubatches", False):
            env["PROFOS_UBATCH"] = "1"
    cmd = [str(args.binary), "-m", str(args.model), "--host", "127.0.0.1", "--port", str(port),
           "-np", "2", "-c", "1024", "-b", str(getattr(args, "batch_size", 128)),
           "-ub", "128", "-t", "2", "-tb", "2",
           "-ngl", "0" if args.backend == "cpu" else "99", "--cont-batching"]
    with (folder / "server.log").open("wb") as log:
        proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 90
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(base + "/health", timeout=2) as health:
                        if json.load(health).get("status") == "ok":
                            break
                except (OSError, ValueError):
                    pass
                time.sleep(.1)
            else:
                raise RuntimeError(f"llama-server unavailable, see {folder / 'server.log'}")
            yield base, trace, device
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def run(args, *, pad_short=False, short_tokens=8, prefill=False):
    if args.out.exists():
        raise ValueError(f"run directory already exists: {args.out}")
    with args.model.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != MODEL_SHA:
            raise ValueError("unexpected GGUF model")
    args.out.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as sockets, ExitStack() as stack:
        listener_sock = stack.enter_context(listener(str(Path(sockets) / "admission")))
        clients = {owner: stack.enter_context(actor(tenant)) for owner in ("A", "B")}
        origin = {pid: owner for owner, (pid, _) in clients.items()}
        pool = stack.enter_context(concurrent.futures.ThreadPoolExecutor(max_workers=2))
        out = stack.enter_context((args.out / "trials.jsonl").open("w"))
        for index in range(args.repeats):
            seed = args.seed + index
            rng = random.Random(seed)
            cases = [(p, schedule) for p in PROFILES for schedule in ("solo", "mixed")]
            rng.shuffle(cases)
            # Latin rotation across seeds; each paired block runs in a fresh process.
            order = args.modes[index % len(args.modes):] + args.modes[:index % len(args.modes)]
            for mode in order:
                name = f"{seed}-{mode}"
                folder = args.out / name
                folder.mkdir()
                with server(args, folder, mode) as (base, trace, device):
                    serve_group(base, listener_sock, clients, origin, pool, workload(41, "balanced"))
                    admission = Path(str(trace) + ".admit")
                    for profile, schedule in cases:
                        jobs = workload(seed, profile, schedule, pad_short=pad_short,
                                        short_tokens=short_tokens, prefill=prefill)
                        # Independent of the scheduler patch: tokenize the issued text and
                        # record the predicted number of non-cached decode positions.
                        for job in jobs:
                            body = packet(dict(content=job["body"]["prompt"], add_special=True))
                            req = urllib.request.Request(base + "/tokenize", data=body,
                                                         headers={"Content-Type": "application/json"})
                            with urllib.request.urlopen(req, timeout=5) as result:
                                job["prompt_positions"] = len(json.load(result)["tokens"])
                        if pad_short and len({j["prompt_positions"] + j["body"]["n_predict"]
                                              for j in jobs}) != 1:
                            raise ValueError("padded requests differ in total token positions")
                        if prefill:
                            expected = [13, 13] if profile == "balanced" else [493, 13]
                            if [j["prompt_positions"] for j in jobs] != expected:
                                raise ValueError("unexpected prefill lengths")
                        trace_start, device_start, admit_start = map(file_end, (trace, device, admission))
                        groups = [jobs] if schedule == "mixed" else [[j] for j in jobs]
                        broker, receipts = [], []
                        for group in groups:
                            bindings, returned = serve_group(base, listener_sock, clients, origin, pool, group)
                            broker.extend(bindings)
                            receipts.extend(returned)
                        row = dict(seed=seed, mode=mode, backend=args.backend, profile=profile,
                                   schedule=schedule, jobs=jobs, broker=broker, receipts=receipts,
                                   admissions=appended(admission, admit_start),
                                   decodes=appended(trace, trace_start), device=appended(device, device_start))
                        print(json.dumps(row, separators=(",", ":")), file=out, flush=True)
                print(f"{name} finished", flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--binary", type=Path, default=Path("outputs/phase2/build/bin/llama-server"))
    p.add_argument("--model", type=Path, default=Path("outputs/phase2/model.gguf"))
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--seed", type=int, default=8301)
    p.add_argument("--repeats", type=int, default=6)
    p.add_argument("--backend", choices=("cpu", "vulkan", "cuda"), default="vulkan")
    p.add_argument("--modes", nargs="+", choices=MODES, default=list(MODES))
    args = p.parse_args()
    if args.repeats < 1 or len(set(args.modes)) != len(args.modes):
        p.error("need a positive repeat count and distinct modes")
    if "device" in args.modes and args.backend != "vulkan":
        p.error("device diagnostics in this study target AMD Vulkan")
    args.out = args.out.resolve()
    run(args)
