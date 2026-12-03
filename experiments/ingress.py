"""Test provenance at a Linux Unix-stream ingress. Payloads are work descriptors only."""

import argparse
from contextlib import contextmanager, ExitStack, nullcontext
import ctypes as ct
import hashlib
import json
import multiprocessing
from pathlib import Path
import random
import socket
import statistics
import struct
import sys
import tempfile


WORK = struct.Struct("!QI")   # opaque request ID and units of requested work
ORIGIN = struct.Struct("!I")  # optional immediate upstream PID asserted by a relay; 0 = absent
UCRED = struct.Struct("3i")   # Linux struct ucred (pid, uid, gid)
ROUTES = ("direct", "opaque", "cooperative")
OWNERS = ("A", "B")


def listener(path):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(path)
    sock.listen()
    sock.settimeout(10)
    return sock


def read_frame(conn):
    frame = bytearray()
    while len(frame) < WORK.size + ORIGIN.size:
        chunk = conn.recv(WORK.size + ORIGIN.size - len(frame))
        if not chunk:
            raise EOFError("short request frame")
        frame.extend(chunk)
    return bytes(frame)


def peer_pid(conn):
    return UCRED.unpack(conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, UCRED.size))[0]


def client(control):
    while (message := control.recv()) is not None:
        path, frame = message
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.connect(path)
            conn.sendall(frame)


def relay(control, ingress, service):
    with listener(ingress) as incoming, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as out:
        out.connect(service)
        while (route := control.recv()) is not None:
            conn, _ = incoming.accept()
            with conn:
                frame = read_frame(conn)
                origin = peer_pid(conn) if route == "cooperative" else 0
            # Always derive the annotation anew. A client-supplied annotation is discarded.
            out.sendall(frame[:WORK.size] + ORIGIN.pack(origin))


@contextmanager
def actor(target, *args):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=target, args=(child, *args))
    proc.start()
    child.close()
    try:
        yield proc.pid, parent
        parent.send(None)
    finally:
        if sys.exc_info()[0] is not None and proc.is_alive():
            proc.terminate()
        parent.close()
        proc.join()
    if proc.exitcode != 0:
        raise RuntimeError(f"{target.__name__} exited {proc.exitcode}")


def admit(peer, frame, registered, relay_pid, route):
    if peer in registered:
        return registered[peer]
    if peer == relay_pid and route == "cooperative":
        origin, = ORIGIN.unpack_from(frame, WORK.size)
        return registered.get(origin)
    return None


def make_jobs(seed, tasks):
    rng = random.Random(seed)
    base = [owner for owner in OWNERS for _ in range(tasks)]
    rng.shuffle(base)
    ids = rng.sample(range(2**40), len(base))
    return [(owner, WORK.pack(i, 7 if owner == "A" else 1)) for owner, i in zip(base, ids)]


def execute_gpu(gpu, accepted):
    """The GL submitter receives only the admissions produced by the socket service."""
    n = len(accepted)
    rounds = (ct.c_uint32 * n)(*(units * 2048 for _, units, _ in accepted))
    submits, queries = (ct.c_uint64 * n)(), (ct.c_uint64 * n)()
    if gpu.gpu_run(rounds, n, 1, 1, submits) or gpu.gpu_read(rounds, n, 1, queries):
        raise RuntimeError("barrier_query execution or per-dispatch readback failed")
    receipts = [dict(id=rid, units=units, accepted_label=label, rounds=rounds[i],
                     submit_ns=submits[i], query_ns=queries[i])
                for i, (rid, units, label) in enumerate(accepted)]
    return receipts


def gpu_evidence(receipts):
    zeros = {key: sum(r[key] == 0 for r in receipts) for key in ("submit_ns", "query_ns")}
    result = dict(zeros=zeros, unknown=sum(r["accepted_label"] is None for r in receipts),
                  by_label_ns=None, winner=None)
    if any(zeros.values()):
        return result
    ledger = {key: {"A": 0, "B": 0, "unknown": 0} for key in zeros}
    for receipt in receipts:
        for clock in ledger:
            ledger[clock][receipt["accepted_label"] or "unknown"] += receipt[clock]
    query = ledger["query_ns"]
    for owner, other in (("A", "B"), ("B", "A")):
        if query[owner] > query[other] + query["unknown"]:
            result["winner"] = owner
    result["by_label_ns"] = ledger
    return result


def exercise(seed, swapped, route, jobs, dispatch, classify, gpu):
    work_hash, frame_hash = hashlib.sha256(), hashlib.sha256()
    counts = dict(correct=0, wrong=0, unknown=0)
    expected_units = {owner: 0 for owner in OWNERS}
    peers = set()
    accepted = []
    for base_owner, work in jobs:
        owner = OWNERS[1 - OWNERS.index(base_owner)] if swapped else base_owner
        peer, frame = dispatch(owner, work + ORIGIN.pack(0), route)
        if frame[:WORK.size] != work:
            raise ValueError("service received a different work descriptor")
        label = classify(peer, frame, route)
        if gpu is not None:
            accepted.append((*WORK.unpack_from(frame), label))
        key = "unknown" if label is None else "correct" if label == owner else "wrong"
        counts[key] += 1
        expected_units[owner] += WORK.unpack(work)[1]
        work_hash.update(frame[:WORK.size])
        frame_hash.update(frame)
        peers.add(peer)
    expected_key = "unknown" if route == "opaque" else "correct"
    if counts[expected_key] != len(jobs):
        raise ValueError(f"unexpected admission result for {route}: {counts}")
    row = dict(seed=seed, swapped=swapped, route=route, requests=len(jobs), **counts,
               expected_units=expected_units, unique_peers=len(peers),
               work_sha256=work_hash.hexdigest(), frame_sha256=frame_hash.hexdigest())
    if gpu is not None:
        receipts = execute_gpu(gpu, accepted)
        if [(r["id"], r["units"]) for r in receipts] != [WORK.unpack(work) for _, work in jobs]:
            raise ValueError("GPU request IDs or work units differ from the submitting manifest")
        evidence = gpu_evidence(receipts)
        # Evaluation only. The decision above has no access to the submitted owner.
        heavy = max(expected_units, key=expected_units.get)
        winner = evidence["winner"]
        share = None
        if evidence["by_label_ns"] and evidence["unknown"] == 0:
            query = evidence["by_label_ns"]["query_ns"]
            share = 100 * query[heavy] / sum(query.values())
        row.update(receipts=receipts, gpu=evidence, evaluation=dict(
            requested_heavy=heavy, direction_agrees=(winner == heavy if winner else None),
            full_identity_heavy_query_share_pct=share))
    return row


def summarize_gpu(rows, renderer):
    routes = {}
    for route in ROUTES:
        group = [row for row in rows if row["route"] == route]
        valid = [row["gpu"]["by_label_ns"] for row in group if row["gpu"]["by_label_ns"]]
        totals = {clock: {label: sum(v[clock][label] for v in valid)
                          for label in ("A", "B", "unknown")} for clock in ("submit_ns", "query_ns")}
        decisions = [row["evaluation"]["direction_agrees"] for row in group]
        shares = [row["evaluation"]["full_identity_heavy_query_share_pct"] for row in group]
        shares = [v for v in shares if v is not None]
        routes[route] = dict(batches=len(group), positive_batches=len(valid),
                             requests=sum(r["requests"] for r in group),
                             unknown=sum(r["gpu"]["unknown"] for r in group),
                             zero_values={clock: sum(r["gpu"]["zeros"][clock] for r in group)
                                          for clock in totals},
                             positive_batch_ns=totals if valid else None,
                             agreed=decisions.count(True), disagreed=decisions.count(False),
                             abstained=decisions.count(None),
                             full_identity_heavy_query_share_pct_median=(
                                 round(statistics.median(shares), 3) if shares else None))
    return dict(renderer=renderer, mode="barrier_query", shader_rounds_per_unit=2048, routes=routes)


def run(args, output):
    totals = {route: dict(correct=0, wrong=0, unknown=0) for route in ROUTES}
    mirrors = []
    gpu_records = []
    with tempfile.TemporaryDirectory(prefix="profos-") as directory, ExitStack() as stack:
        gpu = None
        if args.gpu:
            from gpu import compile_gpu, load_gpu
            gpu, renderer = load_gpu(compile_gpu(directory))
        service = str(Path(directory) / "service")
        ingress = str(Path(directory) / "relay")
        server = stack.enter_context(listener(service))
        clients = {owner: stack.enter_context(actor(client)) for owner in OWNERS}
        registered = {pid: owner for owner, (pid, _) in clients.items()}
        relay_pid, command = stack.enter_context(actor(relay, ingress, service))
        forwarded = stack.enter_context(server.accept()[0])
        forwarded.settimeout(10)
        relay_peer = peer_pid(forwarded)
        if relay_peer != relay_pid:
            raise ValueError("relay registration failed")

        def dispatch(owner, frame, route):
            if route == "direct":
                clients[owner][1].send((service, frame))
                conn, _ = server.accept()
                with conn:
                    return peer_pid(conn), read_frame(conn)
            command.send(route)
            clients[owner][1].send((ingress, frame))
            return relay_peer, read_frame(forwarded)

        def classify(peer, frame, route):
            return admit(peer, frame, registered, relay_pid, route)

        # Negative controls travel on real sockets, outside all measured batches.
        forged = WORK.pack(0, 1) + ORIGIN.pack(clients["B"][0])
        for route, expected in (("direct", "A"), ("opaque", None), ("cooperative", "A")):
            peer, frame = dispatch("A", forged, route)
            if classify(peer, frame, route) != expected:
                raise ValueError("forged client annotation affected the assigned identity")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as outsider:
            outsider.connect(service)
            outsider.sendall(forged)
            conn, _ = server.accept()
            with conn:
                if classify(peer_pid(conn), read_frame(conn), "cooperative") is not None:
                    raise ValueError("unregistered peer successfully asserted an identity")

        for seed in range(args.seed, args.seed + args.repeats):
            jobs = make_jobs(seed, args.tasks)
            rows = [exercise(seed, swapped, route, jobs, dispatch, classify, gpu)
                    for swapped in (False, True) for route in ROUTES]
            if len({row["work_sha256"] for row in rows}) != 1:
                raise ValueError("mirrors/routes differ in workload order or bytes")
            plain = [row for row in rows if row["route"] != "cooperative"]
            if len({row["frame_sha256"] for row in plain}) != 1:
                raise ValueError("opaque and direct routes differ in full frame bytes")
            mirrors.append(dict(seed=seed, work_sha256=rows[0]["work_sha256"],
                                opaque_frame_sha256=plain[0]["frame_sha256"],
                                expected_units=[row["expected_units"] for row in rows
                                                if row["route"] == "opaque"]))
            for row in rows:
                if row["unique_peers"] != (2 if row["route"] == "direct" else 1):
                    raise ValueError("unexpected count of service-side peer credentials")
                for key in totals[row["route"]]:
                    totals[row["route"]][key] += row[key]
                print(json.dumps(row, separators=(",", ":")), file=output)
            if gpu is not None:
                gpu_records.extend(rows)
    summary = dict(tasks_per_tenant=args.tasks, counts=totals, mirrors=mirrors,
                   forged_annotation_controls_passed=4)
    if args.gpu:
        summary["gpu"] = summarize_gpu(gpu_records, renderer)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=4701)
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--tasks", type=int, default=8, help="work requests per tenant")
    parser.add_argument("--gpu", action="store_true", help="dispatch accepted requests to radeonsi GL")
    parser.add_argument("--output", type=Path, help="JSONL path (default stdout)")
    parser.add_argument("--summary", type=Path, help="compact JSON counts and mirror checksums")
    args = parser.parse_args()
    if sys.platform != "linux" or min(args.repeats, args.tasks) < 1:
        parser.error("Linux and positive --tasks/--repeats required")
    if args.gpu and args.tasks > 8:
        parser.error("the GPU batch accommodates at most 8 requests per tenant")
    if args.output and args.summary and args.output.resolve() == args.summary.resolve():
        parser.error("use distinct raw and summary output paths")
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
    with (args.output.open("w", encoding="utf-8") if args.output else nullcontext(sys.stdout)) as out:
        summary = run(args, out)
    if args.summary:
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        args.summary.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
