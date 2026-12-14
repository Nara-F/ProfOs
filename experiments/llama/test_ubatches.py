"""The decoder can interleave slots, but cannot lose, duplicate or reorder their positions."""
from copy import deepcopy
import unittest

from ubatches import check_slices, summarize_ubatches


class MicrobatchTest(unittest.TestCase):
    def setUp(self):
        self.decode = dict(n_tokens=4, status=0, complete=True,
                           members=[dict(slot_id=0, task_id=10, tokens=3),
                                    dict(slot_id=1, task_id=20, tokens=1)],
                           input_positions=[[0, 0], [0, 1], [0, 2], [1, 8]],
                           ubatches=[[[0, 0], [1, 8]], [[0, 1], [0, 2]]])
        broker = [dict(tenant="A", task_id=10, ticket="a", slot=0),
                  dict(tenant="B", task_id=20, ticket="b", slot=1)]
        self.row = dict(mode="device", schedule="mixed", broker=broker,
                        admissions=deepcopy(broker), decodes=[self.decode])

    def test_shared_parent(self):
        result = summarize_ubatches([self.row])
        self.assertEqual(result["shared_decode_shapes"], {"1+1 / 2": 1})
        stats = result["by_schedule"]["mixed"]
        self.assertEqual(stats["reordered_decodes"], 1)
        self.assertEqual(stats["exclusive_microbatches_in_shared"], 1)
        self.assertEqual(stats["exclusive_positions_in_shared"], 2)

    def test_reject_corrupt_positions(self):
        for tail in ([[0, 1]], [[0, 1], [0, 1]], [[0, 2], [0, 1]],
                     [[1, 1], [0, 2]], [[0, 1], [0, 2], [2, 3]], [], [[0, 1]] * 129):
            with self.subTest(tail=tail[:3]), self.assertRaises(ValueError):
                check_slices(dict(self.decode, ubatches=[self.decode["ubatches"][0], tail]))
        del self.decode["ubatches"]
        with self.assertRaisesRegex(ValueError, "microbatch"):
            check_slices(self.decode)

    def test_require_parent_task_link(self):
        self.row["admissions"][0]["task_id"] = 20
        with self.assertRaisesRegex(ValueError, "task bindings"):
            summarize_ubatches([self.row])


if __name__ == "__main__":
    unittest.main()
