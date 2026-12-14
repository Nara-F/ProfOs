"""Run a planned AMD Vulkan comparison, including fault injection and isolated replay."""
import argparse
from collections import Counter
import hashlib
from itertools import product
import json
from pathlib import Path

from compare import compare, load_raw
import replay
import run
from score import score
from ubatches import summarize_ubatches

MODES = ("off", "device")
FIELDS = ("seed", "profile", "mode", "schedule")


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def coverage(planned, rows):
    expected = set(planned)
    counts = Counter(tuple(row[k] for k in FIELDS) for row in rows)
    return dict(planned=len(expected), completed=len(expected.intersection(counts)),
                missing=sorted(expected.difference(counts)),
                unexpected=sorted(counts.keys() - expected),
                duplicates=sorted(k for k, n in counts.items() if n > 1))


def completed_mixed(root):
    report = json.loads((root / "benchmark.json").read_text())
    rows, sha = load_raw(root / "collection" / "trials.jsonl")
    if sha != report["source_sha256"]:
        raise ValueError("trial ledger differs from completed benchmark")
    mixed = [r for r in rows if (r["mode"], r["schedule"]) == ("device", "mixed")]
    if not mixed or len(mixed) != report["mixed_episodes"]:
        raise ValueError("mixed denominator differs from completed benchmark")
    return report, mixed


def benchmark(out, seed, repeats, binary, model, *, pad_short=False, short_tokens=8,
              prefill_batch=None, ubatches=False):
    if repeats < 1:
        raise ValueError("need a positive repeat count")
    if not 1 <= short_tokens < 28:
        raise ValueError("short generation must have 1 to 27 tokens")
    if prefill_batch is not None and (pad_short or short_tokens != 8):
        raise ValueError("prefill and generation sweeps are separate workloads")
    planned = list(product(range(seed, seed + repeats), run.PROFILES, MODES, ("solo", "mixed")))
    out.mkdir(parents=True)
    plan = out / "plan.json"
    config = {"pad_short": True} if pad_short else {}
    if short_tokens != 8:
        config["short_tokens"] = short_tokens
    if prefill_batch is not None:
        config["prefill"] = True
    settings = dict(config)
    if prefill_batch:
        settings["batch_size"] = prefill_batch
    if ubatches:
        settings["ubatches"] = True
    write_json(plan, dict(fields=FIELDS, trials=planned, **settings))
    plan_sha = hashlib.sha256(plan.read_bytes()).hexdigest()
    trials = out / "collection" / "trials.jsonl"
    common = dict(binary=binary, model=model, backend="vulkan",
                  batch_size=prefill_batch or 128, ubatches=ubatches)
    try:
        run.run(argparse.Namespace(**common, out=trials.parent, seed=seed,
                                   repeats=repeats, modes=MODES), **config)
    finally:
        # Preserve the shortfall even when the server exits midway through a run.
        rows, digest = load_raw(trials) if trials.exists() else ([], None)
        counts = coverage(planned, rows)
        write_json(out / "coverage.json", counts)
    if counts["missing"] or counts["unexpected"] or counts["duplicates"]:
        raise ValueError(f"trial plan mismatch, see {out / 'coverage.json'}")

    scores, ledger = score(rows)
    if ubatches:
        scores["ubatch_membership"] = summarize_ubatches(rows)
    write_json(out / "scores.json", dict(scores, trials_sha256=digest))
    with (out / "ledger.jsonl").open("w") as stream:
        for row in ledger:
            print(json.dumps(row), file=stream)

    isolated = out / "replay"
    summary = replay.run(argparse.Namespace(**common, out=isolated, trials=trials))
    write_json(isolated / "summary.json", summary)
    result = compare(trials, isolated)
    if ubatches:
        result["ubatch_membership"] = scores["ubatch_membership"]
    if result["source_sha256"] != digest:
        raise ValueError("trial ledger changed after coverage check")
    result.update(**settings, plan_sha256=plan_sha, coverage=counts, seeds=scores["seeds"],
                  profiles=run.PROFILES, modes=MODES, model_sha256=run.MODEL_SHA,
                  mixed_batches=scores["batches"]["device/mixed"],
                  paired_mixed_wall_change_pct=scores["probe_vs_off_elapsed_change_pct"]["device/mixed"])
    write_json(out / "benchmark.json", result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=8401)
    parser.add_argument("--repeats", type=int, default=9)
    parser.add_argument("--short-tokens", type=int, default=8,
                        help="Shorter generation in mirrored pairs, out of 56 total tokens")
    parser.add_argument("--pad-short", action="store_true",
                        help="Equalize token positions by extending the short-generation prompt")
    parser.add_argument("--prefill-batch", type=int, choices=(128, 512),
                        help="Use 493/13 prompt tokens, two outputs each and the selected logical batch cap")
    parser.add_argument("--ubatches", action="store_true",
                        help="Check internal microbatch membership within each device decode")
    parser.add_argument("--binary", type=Path, default=Path("outputs/phase2/build/bin/llama-server"))
    parser.add_argument("--model", type=Path, default=Path("outputs/phase2/model.gguf"))
    args = parser.parse_args()
    benchmark(args.out.resolve(), args.seed, args.repeats, args.binary, args.model,
              pad_short=args.pad_short, short_tokens=args.short_tokens, prefill_batch=args.prefill_batch,
              ubatches=args.ubatches)
