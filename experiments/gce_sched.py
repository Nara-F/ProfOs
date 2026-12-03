"""Run the scheduler reference once on an ephemeral GCE VM and verify deletion."""

import argparse
import base64
import datetime as dt
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
import uuid


ZONE = "us-central1-a"
IMAGE = "debian-12-bookworm-v20261117"
VM_USD_H = 0.008376428
DISK_USD_H = 10 * 0.000054795


def cloud(project, *args, zone=None):
    cmd = ["gcloud", "compute", *args, "--project", project, "--quiet", "--format=json"]
    if zone:
        cmd.extend(["--zone", zone])
    output = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=180).stdout
    return json.loads(output) if output.strip() else None


def startup(source):
    payload = base64.b64encode(gzip.compress(source)).decode("ascii")
    return f"""#!/bin/bash
set -eu
d=$(mktemp -d)
cd "$d"
echo '{payload}' | base64 -d | gzip -d > sched_reference.py
if ! mountpoint -q /sys/kernel/tracing; then mount -t tracefs tracefs /sys/kernel/tracing || true; fi
status=0
timeout 90s python3 sched_reference.py --seed 731 --repeats 3 >result 2>errors || status=$?
python3 - "$status" <<'SERIAL' >/dev/ttyS0
import base64, gzip, json, pathlib, sys
result = pathlib.Path('result').read_text()
error = pathlib.Path('errors').read_text()
data = json.dumps(dict(status=int(sys.argv[1]), stdout=result, stderr=error[-4000:])).encode()
print('PROFOS_SCHED_RESULT ' + base64.b64encode(gzip.compress(data)).decode(), flush=True)
SERIAL
"""


def collect(project, name):
    for _ in range(45):
        try:
            serial = cloud(project, "instances", "get-serial-port-output", name,
                           "--port=1", zone=ZONE)
        except subprocess.CalledProcessError as exc:
            # The serial console may be unavailable during boot.
            if "not ready" not in exc.stderr.lower():
                raise
        else:
            for line in serial["contents"].splitlines():
                if "PROFOS_SCHED_RESULT " in line:
                    blob = line.split("PROFOS_SCHED_RESULT ", 1)[1].strip()
                    return json.loads(gzip.decompress(base64.b64decode(blob, validate=True)))
        time.sleep(4)
    raise TimeoutError("No experiment result from guest serial port")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project", required=True)
    p.add_argument("--output", type=Path, default=Path("outputs/gce.json"))
    args = p.parse_args()
    project = args.project
    name = "profos-sched-" + uuid.uuid4().hex[:14]
    source = Path(__file__).with_name("sched_reference.py").read_bytes()
    labels = {"experiment": "profos-sched", "run": name}
    report = dict(name=name, zone=ZONE, image=IMAGE, machine="e2-micro", disk="10 GiB pd-standard",
                  probe_sha256=hashlib.sha256(source).hexdigest(), max_run_minutes=10,
                  usd_per_hour=dict(vm=VM_USD_H, disk=DISK_USD_H),
                  ten_minute_list_estimate_usd=round((VM_USD_H + DISK_USD_H) / 6, 6))
    args.output.parent.mkdir(parents=True, exist_ok=True)

    def save():
        args.output.write_text(json.dumps(report, indent=2) + "\n")

    print(f"{name} {ZONE} max 10 min, list estimate USD {report['ten_minute_list_estimate_usd']}", flush=True)
    start = time.monotonic()
    save()
    try:
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "startup.sh"
            script.write_text(startup(source))
            cloud(project, "instances", "create", name, "--machine-type=e2-micro",
                  "--subnet=default", "--no-address", "--no-scopes", "--no-service-account",
                  "--image-project=debian-cloud", f"--image={IMAGE}", "--boot-disk-size=10GB",
                  "--boot-disk-type=pd-standard", "--boot-disk-auto-delete",
                  "--provisioning-model=STANDARD", "--max-run-duration=10m",
                  "--instance-termination-action=DELETE", "--no-restart-on-failure",
                  f"--labels=experiment=profos-sched,run={name}",
                  f"--metadata-from-file=startup-script={script}", zone=ZONE)
        instance = cloud(project, "instances", "describe", name, zone=ZONE)
        report.update(created=instance["creationTimestamp"], instance_id=instance["id"],
                      boot_disk_auto_delete=instance["disks"][0]["autoDelete"],
                      termination_action=instance["scheduling"].get("instanceTerminationAction"))
        save()
        guest = collect(project, name)
        if guest["status"] != 0:
            report["guest_error"] = guest["stderr"]
            raise RuntimeError(f"Guest probe failed: {guest['stderr']}")
        report["measurement"] = json.loads(guest["stdout"])
    finally:
        # Only operate on this run's labelled VM. Verify the boot disk by name separately.
        listed = cloud(project, "instances", "list", f"--filter=name={name}")
        if listed:
            actual = listed[0].get("labels", {})
            if any(actual.get(k) != v for k, v in labels.items()):
                raise RuntimeError("VM label mismatch during cleanup")
            cloud(project, "instances", "delete", name, zone=ZONE)
        report["remaining_vms"] = len(cloud(project, "instances", "list", f"--filter=name={name}"))
        report["remaining_disks"] = len(cloud(project, "disks", "list", f"--filter=name={name}"))
        report["cleanup_checked_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
        report["outer_elapsed_s"] = round(time.monotonic() - start, 2)
        report["outer_elapsed_list_estimate_usd"] = round(
            max(60, report["outer_elapsed_s"]) / 3600 * (VM_USD_H + DISK_USD_H), 6
        ) if "created" in report else None
        save()
        if report["remaining_vms"] or report["remaining_disks"]:
            raise RuntimeError(f"Resources remain. Inspect {name} in {ZONE}")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.stderr.strip()) from error
