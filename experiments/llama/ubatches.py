"""Reconcile graph microbatches with the enclosing decode. No device time is split."""
from collections import Counter, defaultdict

from score import bindings


def check_slices(decode):
    source = decode.get("input_positions", [])
    slices = decode.get("ubatches", [])
    if not slices or any(not 1 <= len(s) <= 128 for s in slices):
        raise ValueError("missing or invalid microbatch (check patched binary and -ub 128)")
    expected = {m["slot_id"]: m["tokens"] for m in decode["members"]}
    if (len(source) != decode["n_tokens"] or len(expected) != len(decode["members"])
            or Counter(slot for slot, pos in source) != expected
            or len(set(map(tuple, source))) != len(source)):
        raise ValueError("decode positions disagree with slot membership")
    observed = [pair for s in slices for pair in s]
    # Scheduling may interleave slots differently. Within each slot, require
    # exactly the input positions, once each and in order.
    for slot in expected:
        if [p for s, p in source if s == slot] != [p for s, p in observed if s == slot]:
            raise ValueError("microbatch position mismatch")
    if len(observed) != len(source):
        raise ValueError("extra microbatch positions")
    return slices, observed != source


def summarize_ubatches(rows):
    totals = defaultdict(Counter)
    patterns = Counter()
    for row in rows:
        if row["mode"] != "device":
            continue
        counts = totals[row["schedule"]]
        counts["episodes"] += 1
        links = bindings(row["broker"], row["admissions"], "intact")
        found = False
        for d in row["decodes"]:
            slices, reordered = check_slices(d)
            if d["status"] or not d["complete"] or any(
                    m["task_id"] not in links or links[m["task_id"]][1] != m["slot_id"]
                    for m in d["members"]):
                raise ValueError("microbatch parent lacks verified task bindings")
            counts["decodes"] += 1
            counts["reordered_decodes"] += reordered
            counts["positions"] += d["n_tokens"]
            counts["microbatches"] += len(slices)
            sizes = [Counter(slot for slot, pos in s) for s in slices]
            counts["shared_microbatches"] += sum(len(c) > 1 for c in sizes)
            if len(d["members"]) > 1:
                counts["shared_decodes"] += 1
                single = [sum(c.values()) for c in sizes if len(c) == 1]
                counts["exclusive_microbatches_in_shared"] += len(single)
                counts["exclusive_positions_in_shared"] += sum(single)
                found |= bool(single)
                # Preserve execution order, normalizing away slot numbering.
                pattern = " / ".join("+".join(map(str, sorted(c.values()))) for c in sizes)
                patterns[pattern] += 1
        counts["episodes_with_exclusive_inside_shared"] += found
    return dict(by_schedule=totals, shared_decode_shapes=patterns,
                scope="Counts only. Slash separates successive microbatches, plus separates slot sizes.")
