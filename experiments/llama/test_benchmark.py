"""Exercise the benchmark's pre-scoring gate without a GPU."""
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import benchmark


class PlanTest(unittest.TestCase):
    def test_complete_in_different_order(self):
        keys = list(product((10,), ("balanced",), ("off", "device"), ("solo", "mixed")))
        rows = [dict(zip(benchmark.FIELDS, k)) for k in reversed(keys)]
        self.assertEqual(benchmark.coverage(keys, rows),
                         dict(planned=4, completed=4, missing=[], unexpected=[], duplicates=[]))

    def test_plan_before_collection(self):
        keys = list(product((10, 11), ("A-long", "B-long", "balanced"),
                            ("off", "device"), ("solo", "mixed")))
        target = (10, "A-long", "device", "mixed")
        extra = (12, *target[1:])
        for case, removed, added in (
            ("missing mixed", [target], []),
            ("missing seed", keys[:12], []),
            ("duplicate", [], [target]),
            ("replacement", [target], [extra]),
            ("interrupted", keys[1:], []),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "result"

                def collect(args, **options):
                    self.assertEqual(options, {"short_tokens": 16})
                    plan = json.loads((root / "plan.json").read_text())
                    self.assertEqual(plan["short_tokens"], 16)
                    self.assertCountEqual(map(tuple, plan["trials"]), keys)
                    args.out.mkdir()
                    observed = [k for k in reversed(keys) if k not in removed] + added
                    with (args.out / "trials.jsonl").open("w") as stream:
                        for k in observed:
                            print(json.dumps(dict(zip(plan["fields"], k))), file=stream)
                    if case == "interrupted":
                        raise RuntimeError("server stopped")

                error = RuntimeError if case == "interrupted" else ValueError
                with patch.object(benchmark.run, "run", collect), patch.object(benchmark, "score") as score:
                    with self.assertRaises(error):
                        benchmark.benchmark(root, 10, 2, None, None, short_tokens=16)
                    score.assert_not_called()
                report = json.loads((root / "coverage.json").read_text())
                self.assertEqual(report["planned"], 24)
                self.assertEqual(report["completed"], 24 - len(removed))
                self.assertCountEqual(map(tuple, report["missing"]), removed)
                self.assertEqual(report["unexpected"], [list(extra)] if extra in added else [])
                self.assertEqual(report["duplicates"], [list(target)] if target in added else [])
                self.assertFalse((root / "benchmark.json").exists())


if __name__ == "__main__":
    unittest.main()
