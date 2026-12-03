"""Collect a Mesa SQTT/RGP capture around 16 barrier-free dispatches; inspect its container."""
import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path


def read_capture(path):
    # Mesa src/amd/common/ac_rgp.c (legacy RGP 1.6 file and chunk headers).
    blob = path.read_bytes()
    magic, major, minor, _, offset = struct.unpack_from("<4sIIII", blob)
    if (magic, major, minor) != (b"B00P", 1, 6):
        raise ValueError("Unrecognized RGP container version")
    chunks, payloads = [], []
    while offset < len(blob):
        chunk, _, _, size = struct.unpack_from("<IHHI", blob, offset)
        chunk_type = chunk & 255
        if size < 16 or offset + size > len(blob):
            raise ValueError("Invalid chunk bounds")
        chunks.append(chunk_type)
        if chunk_type == 2:
            start, length = struct.unpack_from("<II", blob, offset + 16)
            if length == 0 or (start, length) != (offset + 24, size - 24):
                raise ValueError("Invalid SQTT_DATA chunk")
            payloads.append((start, length))
        offset += size
    if not payloads or chunks.count(1) != len(payloads):
        raise ValueError("Missing SQTT description or payload")
    return blob, chunks, payloads


def inspect(path):
    blob, chunks, payloads = read_capture(path)
    return dict(container_bytes=len(blob), sha256=hashlib.sha256(blob).hexdigest(),
                chunk_type_ids=chunks, sqtt_payload_bytes=[size for _, size in payloads], queue_event_timings_chunk=5 in chunks)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--capture", type=Path, default=Path("outputs/shared.rgp"))
    p.add_argument("--summary", type=Path, default=Path("outputs/gpu-sqtt-summary.json"))
    args = p.parse_args()
    if args.capture.resolve() == args.summary.resolve():
        p.error("provide distinct capture and summary paths")
    here = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix="profos-sqtt-") as temp:
        # A unique executable basename avoids collisions in Mesa's /tmp capture naming.
        program = Path(temp, Path(temp).name)
        subprocess.run(["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                        str(here / "gpu.c"), str(here / "gpu_sqtt.c"), "-o", str(program),
                        "-lEGL", "-lGL", "-lX11"], check=True)
        trigger = Path(temp, "trigger")
        env = dict(os.environ, AMD_DEBUG="sqtt", AMD_THREAD_TRACE_TRIGGER=str(trigger),
                   AMD_THREAD_TRACE_SPM="0", vblank_mode="0")
        run = subprocess.run([program, trigger], capture_output=True, text=True, env=env, timeout=20)
        match = re.search(r"RGP capture saved to '([^']+)'", run.stderr)
        if run.returncode or not match:
            raise RuntimeError(f"SQTT capture failed ({run.returncode}): {run.stderr.strip()}")
        path = Path(match.group(1))
        result = dict(renderer=run.stdout.strip(), kernel=platform.release(), dispatches=16,
                      light_rounds=2048, heavy_rounds=16384, query=False, inter_dispatch_barrier=False,
                      **inspect(path))
        args.capture.parent.mkdir(parents=True, exist_ok=True)
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(path, args.capture)
        args.summary.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
