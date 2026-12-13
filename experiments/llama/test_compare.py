"""CPU-only synthetic ledgers for the real two-tenant comparison path."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from compare import ENGINE, compare, contract
from run import workload


def episode(seed, schedule, deltas, wall):
    # Same two token positions per task whether batched or isolated.
    row = dict(seed=seed, profile="fixture", schedule=schedule, mode="device",
               broker=[], admissions=[], receipts=[], decodes=[], device=[])
    row["jobs"] = workload(seed, "fixture", schedule)
    for task, job in enumerate(row["jobs"]):
        job["body"]["n_predict"] = 2
        job["prompt_positions"] = 1
        tenant = job["owner"]
        edge = dict(task_id=task, ticket=job["ticket"])
        row["broker"].append(dict(**edge, tenant=tenant, slot=task, start_ns=0, end_ns=wall))
        row["admissions"].append(edge)
        row["receipts"].append(dict(**edge, tenant=tenant, prompt=1, predicted=2))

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
    def run_fixture(self, prefix="replay/", swap=False, duplicate=False, wrong_source=False, mutate=None):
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
                                 jobs=deepcopy(row["jobs"][::-1]),
                                 broker=[dict(b, end_ns=100) for b in row["broker"]]))
        replay = dict(seed=3, profile="fixture", solo_decision="B", elapsed_ns=160,
                      measurement=episode(3, "solo", (20, 80), 160))
        measurement = replay["measurement"]
        for key in ("jobs", "seed", "profile", "schedule"):
            del measurement[key]  # replay.py stores these outside the measurement or not at all.
        jobs = rows[-4]["jobs"]  # Last mixed device episode.
        if wrong_source:
            jobs[0]["ticket"] = "another-source"  # Replay matches jobs but not original broker.
        for ledger in ("broker", "admissions", "receipts"):
            for i, entry in enumerate(measurement[ledger]):
                ticket = jobs[1-i if swap else i]["ticket"]
                entry["ticket"] = hashlib.sha256((prefix + ticket).encode()).hexdigest()[:20]
        measurement["broker"].reverse()
        if duplicate:
            measurement["broker"].append(measurement["broker"][0])
        if mutate:
            mutate(rows)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trials = root / "trials.jsonl"
            trials.write_text("".join(json.dumps(r) + "\n" for r in rows))
            digest = hashlib.sha256(trials.read_bytes()).hexdigest()
            (root / "summary.json").write_text(json.dumps(dict(source_sha256=digest)))
            (root / "replays.jsonl").write_text(json.dumps(replay) + "\n")
            return compare(trials, root)

    def test_control_workloads(self):
        for index in range(4):  # device/mixed, off/mixed, device/solo, off/solo
            for field, value in (("prompt", "unrelated"), ("n_predict", 3)):
                with self.subTest(index=index, field=field), self.assertRaisesRegex(
                        ValueError, "control workload"):
                    self.run_fixture(mutate=lambda rows: rows[index]["jobs"][0]["body"].update(
                        {field: value}))

    def test_replay_identity(self):
        for kwargs in (dict(prefix="other/"), dict(swap=True), dict(duplicate=True),
                       dict(wrong_source=True)):
            with self.subTest(**kwargs), self.assertRaisesRegex(ValueError, "replay identity"):
                self.run_fixture(**kwargs)

    def test_policies_and_replay(self):
        result = self.run_fixture()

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
