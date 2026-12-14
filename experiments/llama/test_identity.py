"""Hand-checked identity swaps with a forced A decision and two positions per tenant."""
from copy import deepcopy
import unittest

from identity import outcomes, swap_http
from run import workload
from test_compare import episode


class IdentityTest(unittest.TestCase):
    def setUp(self):
        self.row = episode(0, "mixed", (61, 19, 20), 110)
        for r in self.row["receipts"]:
            r["slot"] = r["task_id"]
        self.row["broker"].reverse()  # Results and broker need not be in the same order.

    def test_equal_counts_and_overlapping_http(self):
        before = deepcopy(self.row)
        crossed = swap_http(self.row)
        for key in ("receipts", "broker"):
            for orig, changed in zip(self.row[key], crossed[key]):
                self.assertEqual(changed, dict(orig, task_id=1-orig["task_id"], slot=1-orig["slot"]))
        scores = dict(outcomes(self.row))
        self.assertEqual(self.row, before)
        ok = "certified_agreement"
        self.assertEqual(scores["intact"], dict(dual=ok, http=ok, http_time=ok))
        self.assertEqual(scores["admission_swap"], dict(dual="abstain", http=ok, http_time=ok))
        self.assertEqual(scores["http_swap"],
                         dict(dual="abstain", http="impossible", http_time="impossible"))
        self.assertEqual(set(scores["both_swap"].values()), {"impossible"})

    def test_distinct_transaction_windows(self):
        # B enters exactly when A's exclusive window ends. Assigning A's
        # [0,61] to B violates causality even though their totals agree.
        self.row["broker"][0]["start_ns"] = 61
        scores = dict(outcomes(self.row))
        self.assertEqual(scores["intact"]["http_time"], "certified_agreement")
        self.assertEqual(scores["http_swap"]["http_time"], "time_veto")
        self.assertEqual(scores["both_swap"]["http_time"], "time_veto")

    def test_unequal_totals(self):
        self.row["receipts"][0]["prompt"] += 1
        batch = self.row["decodes"][0]
        batch["members"][0]["tokens"] += 1
        batch["n_tokens"] += 1
        scores = dict(outcomes(self.row))
        self.assertEqual(set(scores["http_swap"].values()), {"count_veto"})
        self.assertEqual(set(scores["both_swap"].values()), {"count_veto"})

    def test_padding_preserves_mirrors(self):
        a, b = (workload(8401, p, "mixed", pad_short=True) for p in ("A-long", "B-long"))
        self.assertEqual([j["body"] for j in a], [j["body"] for j in b])
        self.assertEqual([j["owner"] for j in a], [j["owner"] for j in b][::-1])
        regular = workload(8401, "A-long", "mixed")
        self.assertEqual(a[0], regular[0])
        self.assertNotEqual(a[1]["ticket"], regular[1]["ticket"])
        self.assertEqual(a[1]["body"]["prompt"], regular[1]["body"]["prompt"] + " story" * 40)


if __name__ == "__main__":
    unittest.main()
