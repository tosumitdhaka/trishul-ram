"""Negative controls for physical and comparable-work oracles; no product mutation."""

import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from case_window import compare_pair, consume, disk, expected, files, stats
from window_probe import canonical


class WindowAdapter(unittest.TestCase):
    def test_wrong_sum_dropped_row_type_and_order_are_rejected(self):
        good = expected(True)
        for actual in (
            expected(False),
            list(reversed(good)),
            good[:-1],
            [dict(good[0], total=21), *good[1:]],
            [dict(good[0], total=22.0), *good[1:]],
        ):
            with self.subTest(actual=actual), self.assertRaises(ValueError):
                consume(actual, good)

    def test_extra_empty_file_or_unexpected_disk_entry_refused(self):
        with TemporaryDirectory() as path:
            w = Path(path)
            (w / "fresh.json").write_bytes(canonical(expected(True)))
            consume(disk(files(w)), expected(True))
            (w / "stray.json").write_bytes(b"[]")
            with self.assertRaises(ValueError):
                disk(files(w))
            (w / "surprise").mkdir()
            with self.assertRaises(ValueError):
                files(w)

    def test_benchmark_parity_strict(self):
        a = dict(
            rows=10000,
            groups=1300,
            seed=42,
            fixture_sha256="f",
            ordered_output_sha256="o",
            state_sha256="a",
            state_bytes=150,
        )
        compare_pair(a, deepcopy(a), False)
        for key in a:
            with self.subTest(key=key), self.assertRaises(ValueError):
                compare_pair(a, {**a, key: "changed"}, False)
        with self.assertRaises(ValueError):
            compare_pair(a, a, True)
        compare_pair(a, {**a, "state_sha256": "b", "state_bytes": 180}, True)

    def test_mad_and_median(self):
        self.assertEqual(stats([3, 1, 2, 8]), dict(median=2.5, MAD=1.0, min=1, max=8))


if __name__ == "__main__":
    unittest.main()
