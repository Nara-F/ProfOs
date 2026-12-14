"""Check strict share boundaries independently of the service and raw traces."""
import csv
from fractions import Fraction
from pathlib import Path
import unittest

from compare import compatible
from thresholds import classify, summarize

TABLE = Path(__file__).resolve().parents[1] / "results" / "llama-thresholds.csv"


class ThresholdTest(unittest.TestCase):
    def test_allocations(self):
        # Every endpoint and threshold is an integer on this 100-unit grid.
        for a in range(0, 101, 10):
            for b in range(0, 101-a, 10):
                times = dict(A=a, B=b, shared=100-a-b)
                for p in range(50, 101):
                    expected = {"A" if x > p else "B" if 100-x > p else "neither"
                                for x in range(a, 101-b)}
                    self.assertEqual(compatible(times, Fraction(p, 100)), expected)
                self.assertEqual(compatible(times), compatible(times, Fraction(3, 5)))

    def test_exact_threshold(self):
        row = dict(a_ns=76, b_ns=0, shared_ns=24, a_gen=48, b_gen=8,
                   a_positions=60, b_positions=20, a_batch_share="22/25")
        self.assertEqual(classify(row, Fraction(3, 4)), dict(
            bounds="certified", gen="certified", positions="impossible", batch="certified"))
        self.assertEqual(classify(row, Fraction(76, 100))["bounds"], "abstain")

    def test_published_table(self):
        with TABLE.open(newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 81)
        self.assertEqual(len({r["source_sha256"] for r in rows}), 3)
        for r in rows:
            a, b, shared = (int(r[k]) for k in ("a_ns", "b_ns", "shared_ns"))
            point = Fraction(r["a_batch_share"]) * (a+b+shared)
            self.assertLessEqual(a, point)
            self.assertLessEqual(point, a+shared)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            summarize(rows[1:], [60])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            summarize(rows + rows[:1], [60])


if __name__ == "__main__":
    unittest.main()
