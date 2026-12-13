"""CPU-only synthetic ledgers for the real two-tenant comparison path."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from compare import ENGINE, compare, contract


def episode(seed, schedule, deltas, wall):
    # Same two token positions per task whether batched or isolated.
    row = dict(seed=seed, profile="fixture", schedule=schedule, mode="device",
               broker=[], admissions=[], receipts=[], decodes=[], device=[])
    for task, tenant in enumerate("AB"):
        edge = dict(task_id=task, ticket=tenant)
        row["broker"].append(dict(**edge, tenant=tenant, slot=task, start_ns=0, end_ns=wall))
        row["admissions"].append(edge)
        row["receipts"].append(dict(task_id=task, prompt=1, predicted=2))

    groups = [(0,), (1,), (0, 1)] if schedule == "mixed" else [(0,), (1,)]
    tokens = 1 if schedule == "mixed" else 2
    clock = 0
    for did, tasks in enumerate(groups):
        members = [dict(task_id=t, slot_id=t, tokens=tokens) for t in tasks]
        end = clock + deltas[did]
        row["decodes"].append(dict(decode_id=did, members=members, n_tokens=len(tasks) * tokens,
                                   start_ns=clock, returned_ns=end, end_ns=end, status=0,
                                   complete=True, fenced=True))
        for phase, ns in (("begin", clock), ("end", end)):
            row["device"].append(dict(profos_device=1, decode_id=did, phase=phase,
                                      clients={"gpu": {ENGINE: ns}}))
        clock = end
    return row


class ComparisonTest(unittest.TestCase):
    def test_policies_and_replay(self):
        # A feasible %: [61,81], [19,39], [40,60], [55,75].
        # Only the last is ambiguous; its isolated B answer is impossible in that mix.
        cases = [((61, 19, 20), (80, 20)), ((19, 61, 20), (20, 80)),
                 ((40, 40, 20), (50, 50)), ((55, 25, 20), (20, 80))]
        rows = []
        for seed, (mixed, solo) in enumerate(cases):
            for schedule, times in (("mixed", mixed), ("solo", solo)):
                row = episode(seed, schedule, times, 110 if schedule == "mixed" else 150)
                rows.append(row)
                rows.append(dict(seed=seed, profile="fixture", schedule=schedule, mode="off",
                                 broker=[dict(b, end_ns=100) for b in row["broker"]]))
        replay = dict(seed=3, profile="fixture", solo_decision="B", elapsed_ns=160,
                      measurement=episode(3, "solo", (20, 80), 160))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trials = root / "trials.jsonl"
            trials.write_text("".join(json.dumps(r) + "\n" for r in rows))
            digest = hashlib.sha256(trials.read_bytes()).hexdigest()
            (root / "summary.json").write_text(json.dumps(dict(source_sha256=digest)))
            (root / "replays.jsonl").write_text(json.dumps(replay) + "\n")
            result = compare(trials, root)

        fields = ("certified_agreement", "impossible", "compatible_but_unidentified",
                  "abstain", "paired_solo_disagreement")
        expected = {
            "contract/intact": (3, 0, 0, 1, 0),
            "contract/drop": (1, 0, 0, 3, 0),
            "contract/cross": (0, 0, 0, 4, 0),
            "admission_preferred/cross": (1, 3, 0, 0, 2),
        }
        for rule in ("admission_preferred", "http_only"):
            for fault in ("intact", "drop", "cross"):
                expected.setdefault(rule + "/" + fault, (3, 0, 1, 0, 1))
        self.assertEqual(result["decisions"], {k: dict(zip(fields, v)) for k, v in expected.items()})
        for cap, total, change in ((0, 440, 10), (1, 600, 50)):
            budget = result["on_demand_replay_limit"][cap]
            self.assertEqual(budget["original_mixed_certified"], 3)
            self.assertEqual(budget["isolated_answers"], cap)
            self.assertEqual(budget["total_episode_wall_ns"], total)
            self.assertEqual(budget["wall_change_vs_off_mixed_pct"], change)

    def test_lost_counter_is_not_zero(self):
        row = episode(0, "mixed", (61, 19, 20), 110)
        row["device"][-1]["clients"] = {}
        with self.assertRaisesRegex(ValueError, "missing compute evidence"):
            contract(row, "intact")


if __name__ == "__main__":
    unittest.main()
