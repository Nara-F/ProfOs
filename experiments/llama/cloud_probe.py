"""Run the same ingress/decision protocol in the guest and package its raw trials."""
import argparse
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib import request

HERE = Path(__file__).resolve().parent
HARNESS = {"run.py": HERE / "run.py", "score.py": HERE / "score.py",
           "device_evidence.py": HERE / "device_evidence.py", "ingress.py": HERE.parent / "ingress.py"}


def harness_payload():
    files = {name: path.read_text() for name, path in HARNESS.items()}
    return base64.b64encode(gzip.compress(json.dumps(files).encode())).decode()


def summarize(raw):
    from score import score
    if len(raw["trials"]) != 36:
        raise ValueError("incomplete cloud trial set")
    report, _ = score(raw["trials"])
    if not report["batches"]["membership/mixed"].get("shared", 0):
        raise ValueError("no shared decode in cloud replication")
    return dict(env=raw["env"], harness_sha256=raw["harness_sha256"], **report)


def collect(args):
    location = "http://metadata.google.internal/computeMetadata/v1/instance/attributes/profos-harness"
    req = request.Request(location, headers={"Metadata-Flavor": "Google"})
    with request.urlopen(req, timeout=8) as rsp:
        files = json.loads(gzip.decompress(base64.b64decode(rsp.read(), validate=True)))
    if files.keys() != HARNESS.keys():
        raise ValueError("unexpected harness package")
    folder = Path("harness")
    folder.mkdir()
    for name, text in files.items():
        (folder/name).write_text(text)
    env = dict(kernel=os.uname().release, hardware=Path("hardware.txt").read_text().strip(), backend=args.backend)
    out = Path("formal")
    subprocess.run([sys.executable, str(folder/"run.py"), "--binary", str(args.binary.resolve()),
                    "--model", str(args.model.resolve()), "--backend", args.backend,
                    "--seed", "9301", "--repeats", "3", "--modes", "off", "membership",
                    "--out", str(out)], check=True)
    placements = [line for log in out.glob("*/server.log") for line in log.read_text().splitlines()
                  if "offloaded" in line and "layers" in line]
    if args.backend == "cuda" and not placements:
        raise ValueError("missing NVIDIA offload evidence in server logs")
    env["layer_offload"] = sorted(set(placements))
    return dict(env=env, harness_sha256={k:hashlib.sha256(v.encode()).hexdigest() for k,v in files.items()},
                trials=[json.loads(line) for line in (out/"trials.jsonl").read_text().splitlines()])


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--binary", type=Path, required=True)
    p.add_argument("--model", type=Path, required=True)
    p.add_argument("--backend", choices=("cpu","cuda"), required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    args.out.write_text(json.dumps(collect(args), separators=(",",":")))
