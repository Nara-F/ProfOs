"""Run the short cloud control; paid resource creation requires an explicit project."""
import argparse
import base64
import datetime as dt
import gzip
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
import uuid

HERE = Path(__file__).resolve().parent
RATES = {"cuda": {"vm": 0.38, "t4": 0.35, "disk": 60 * .000136986, "ipv4": .005},
         "cpu": {"vm": .26804568, "disk": 20 * .000136986, "ipv4": .005}}
MACHINE = {"cuda": "n1-standard-8", "cpu": "e2-standard-8"}
IMAGES = {"cuda": ("deeplearning-platform-release", "common-cu129-ubuntu-2204-nvidia-580-v20261125"),
          "cpu": ("debian-cloud", "debian-12-bookworm-v20261117")}


def gce(project, *args, zone=None):
    cmd = ["gcloud", "compute", *args, "--project", project, "--format=json", "--quiet"]
    if zone:
        cmd.extend(["--zone", zone])
    proc = subprocess.run(cmd, text=True, capture_output=True, timeout=240)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip())
    return json.loads(proc.stdout) if proc.stdout.strip() else None


def bundle():
    data = io.BytesIO()
    files = ["server.patch", "profos-decode.hpp", "profos-device.hpp", "cloud_probe.py"]
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for file in files:
            tar.add(HERE / file, arcname=file)
    return base64.b64encode(data.getvalue()).decode(), {
        p: hashlib.sha256((HERE / p).read_bytes()).hexdigest() for p in files}


def run(args):
    name = "profos-llama-" + uuid.uuid4().hex[:12]
    backend, project, zone = args.backend, args.project, args.zone
    zone_flags = {"zone": zone}
    folder = args.output
    folder.mkdir(exist_ok=True, parents=True)
    receipt = folder / f"{name}.json"
    label = "phase2-llama"
    image_project, image = IMAGES[backend]
    report = dict(name=name, backend=backend, zone=zone, image=image, machine=MACHINE[backend],
                  max_run_minutes=40, hourly_usd=RATES[backend], experiment_label=label)

    def save():
        receipt.write_text(json.dumps(report, indent=2) + "\n")

    start = time.monotonic()
    save()
    try:
        extra = ["--accelerator=type=nvidia-tesla-t4,count=1", "--maintenance-policy=TERMINATE"] if backend == "cuda" else []
        gce(project, "instances", "create", name, "--machine-type=" + MACHINE[backend],
            f"--image-project={image_project}", f"--image={image}", "--boot-disk-type=pd-balanced",
            "--boot-disk-size=" + ("60GB" if backend == "cuda" else "20GB"),
            "--max-run-duration=40m", "--instance-termination-action=DELETE",
            "--boot-disk-auto-delete", "--no-restart-on-failure", "--subnet=default", "--no-address",
            "--no-service-account", "--no-scopes", f"--labels=experiment={label},run={name}",
            f"--metadata=block-project-ssh-keys=true,profos-backend={backend}",
            f"--metadata-from-file=startup-script={HERE / 'cloud_guest.sh'}", *extra, **zone_flags)
        vm = gce(project, "instances", "describe", name, **zone_flags)
        report.update(created=vm["creationTimestamp"], termination_action=vm["scheduling"]["instanceTerminationAction"],
                      disk_auto_delete=vm["disks"][0]["autoDelete"])
        save()
        cursor = 0
        stages = []
        chunks = {}
        carry = ""
        while time.monotonic()-start < 37*60:
            try:
                serial = gce(project, "instances", "get-serial-port-output", name,
                             f"--start={cursor}", "--port=1", **zone_flags)
            except RuntimeError as err:
                if "not ready" not in str(err).lower():
                    raise
                time.sleep(4)
                continue
            if int(serial["start"]) != cursor:
                raise RuntimeError("serial output window lost")
            cursor = int(serial["next"])
            text = carry + serial.get("contents", "")
            lines = text.split("\n")
            carry = lines.pop()
            for line in lines:
                line = line.rstrip("\r")
                if line.startswith("PROFOS_STAGE "):
                    stage = line[13:]
                    stages.append(stage)
                    print(name, stage, flush=True)
                    if stage.startswith("ERROR"):
                        # Need the build output appended immediately after the failure marker.
                        time.sleep(1)
                        recent = gce(project, "instances", "get-serial-port-output", name, "--port=1", **zone_flags)
                        lines_tail = recent.get("contents", "").split("PROFOS_STAGE ERROR")[-1]
                        raise RuntimeError("guest: " + lines_tail[:4500])
                    if stage == "NET_READY":
                        gce(project, "instances", "add-access-config", name, **zone_flags)
                        print("Egress enabled after guest blocked inbound connections", flush=True)
                    if stage == "AWAIT_PAYLOAD":
                        job, report["source_sha256"] = bundle()
                        with tempfile.TemporaryDirectory() as tmp:
                            path = Path(tmp)/"job"
                            path.write_text(job)
                            from cloud_probe import harness_payload
                            harness = Path(tmp) / "harness"
                            harness.write_text(harness_payload())
                            gce(project, "instances", "add-metadata", name,
                                f"--metadata-from-file=profos-job={path},profos-harness={harness}", **zone_flags)
                elif line.startswith("PROFOS_CHUNK "):
                    _, idx, fragment = line.split()
                    if int(idx) in chunks:
                        raise RuntimeError("duplicate serial chunk")
                    chunks[int(idx)] = fragment
                elif line.startswith("PROFOS_FINISHED "):
                    _, count, digest = line.split()
                    data = gzip.decompress(base64.b64decode("".join(chunks[i] for i in range(int(count))), validate=True))
                    if hashlib.sha256(data).hexdigest() != digest:
                        raise RuntimeError("serial payload digest mismatch")
                    (folder / f"{name}-raw.json").write_bytes(data)
                    from cloud_probe import summarize
                    report.update(raw_sha256=digest, measurement=summarize(json.loads(data)), stages=stages)
                    return
            time.sleep(4)
        raise TimeoutError("no result before TTL")
    except BaseException as exc:
        report["error"] = str(exc)[:4500]
        raise
    finally:
        vms = gce(project, "instances", "list", f"--filter=name={name}")
        if vms:
            if len(vms) != 1 or vms[0].get("labels", {}).get("run") != name:
                raise RuntimeError("unexpected cleanup target")
            gce(project, "instances", "delete", name, **zone_flags)
        report["remaining_vms"] = len(gce(project, "instances", "list", f"--filter=name={name}"))
        report["remaining_disks"] = len(gce(project, "disks", "list", f"--filter=name={name}"))
        report["cleanup_checked_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
        report["outer_elapsed_s"] = round(time.monotonic()-start, 2)
        report["outer_list_estimate_usd"] = round(max(60, report["outer_elapsed_s"])*sum(RATES[backend].values())/3600, 6) if "created" in report else None
        save()
        print(receipt, report["remaining_vms"], report["remaining_disks"], flush=True)
        if report["remaining_vms"] or report["remaining_disks"]:
            raise RuntimeError("resources remain")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--zone", default="us-central1-a", choices=[f"us-central1-{c}" for c in "abcf"])
    parser.add_argument("--backend", choices=MACHINE, required=True)
    parser.add_argument("--output", type=Path, default=Path("outputs/phase2/cloud"))
    run(parser.parse_args())
