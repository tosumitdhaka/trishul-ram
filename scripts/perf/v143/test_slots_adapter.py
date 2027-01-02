"""Negative and positive controls for the SLOTS-ID evidence oracle."""

import random
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from case_slots_id import (
    PAIRS,
    PROFILES,
    check_scale,
    expected_views,
    summarize,
    verify_order,
    worker,
)
from slots_probe import canon, sha


class SlotsControls(unittest.TestCase):
    def sample(self):
        n = 11
        h = 10
        ids = [f"unit-w{i}" for i in range(n)]
        live = [
            dict(index=i, worker=worker(i), run=rid, records=7 * int(i == h), stale=False)
            for i, rid in enumerate(ids)
        ]
        empty = [dict(r, stale=r["index"] != h) for r in live]
        return dict(
            n=n,
            high=h,
            expected_ids=ids,
            mapped_ids=ids.copy(),
            accepted=[[f"http://127.0.0.1:{20000 + i}", rid] for i, rid in enumerate(ids)],
            live=dict(n=n, active=n, records=7, rows=live),
            empty=dict(n=n, active=1, records=7, rows=empty),
            restores=2,
            relaunches=0,
            durable_readonly=True,
            read_calls=[22, 22],
        )

    def test_forged_equal_total_wrong_mapping(self):
        w = self.sample()
        self.assertEqual(check_scale(w, "B")["actual_records"], 7)
        w["mapped_ids"][1] = w["mapped_ids"][10]
        with self.assertRaises(ValueError):
            check_scale(w, "B")

    def test_forged_identity_and_side_effect(self):
        for mutation in ("row", "calls", "relaunch", "dup"):
            w = self.sample()
            if mutation == "row":
                w["empty"]["rows"][10]["worker"] = worker(1)
            elif mutation == "calls":
                w["read_calls"][0] += 1
            elif mutation == "relaunch":
                w["relaunches"] = 1
            else:
                w["accepted"][-1] = w["accepted"][0]
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                check_scale(w, "B")

    def test_different_states_not_timed_gain(self):
        a = expected_views("A")
        b = expected_views("B")
        self.assertEqual(a["both"], b["both"])
        self.assertNotEqual(a["successor"], b["successor"])
        self.assertNotEqual(a["unknown"], b["unknown"])
        self.assertEqual(b["successor"][0][-1], True)

    def pairs(self):
        rng = random.Random(42)
        counts = [rng.randint(1, 99) for _ in range(4)]
        expected = [(i, worker(i), f"slot-42-{i}", counts[i], False) for i in range(4)]
        z = dict(
            ns=[100, 110, 120, 130, 140],
            warm_ns=1,
            rpc_per_get=4,
            total=sum(counts),
            result_sha256=sha(canon(expected)),
        )
        v = dict(value=dict(seed=42, profiles={k: deepcopy(z) for k in PROFILES}))
        return [
            dict(i=i, order="AB" if i % 2 == 0 else "BA", A=deepcopy(v), B=deepcopy(v))
            for i in range(PAIRS)
        ]

    def test_actual_order_covers_and_binds_each_raw_arm(self):
        with tempfile.TemporaryDirectory() as d:
            raw = Path(d)
            rows = []
            orders = ["AB", "BA"] * 4
            for i, order in enumerate(orders):
                for side in order:
                    f = raw / f"timed-42-1-{i}-{side}.json"
                    f.write_bytes(f.name.encode())
                    j = len(rows)
                    rows.append(
                        dict(
                            ordinal=j,
                            block=i,
                            side=side,
                            raw_file=f.name,
                            sha256=sha(f.read_bytes()),
                            start_monotonic_ns=j * 3 + 1,
                            end_monotonic_ns=j * 3 + 2,
                        )
                    )
            self.assertEqual(verify_order(raw, 42, 1, rows), orders)
            for field, val in (
                ("side", "B"),
                ("raw_file", "incorrect"),
                ("sha256", "0" * 64),
                ("start_monotonic_ns", 0),
                ("end_monotonic_ns", 1),
                ("block", 2),
                ("ordinal", 1),
            ):
                bad = deepcopy(rows)
                bad[2][field] = val if field != "side" else "A"
                with self.subTest(field=field), self.assertRaises(ValueError):
                    verify_order(raw, 42, 1, bad)
            with self.assertRaises(ValueError):
                verify_order(raw, 42, 1, rows[:-1])

    def test_matched_work_samples_and_census(self):
        a = self.pairs()
        self.assertEqual(summarize(a, 42)[PROFILES[0]]["paired_B_over_A"], 1)
        for mut in ("count", "seed", "order", "digest", "samples", "rpc", "profile"):
            a = self.pairs()
            z = a[0]["B"]["value"]["profiles"][PROFILES[0]]
            if mut == "count":
                a.pop()
            if mut == "seed":
                a[0]["A"]["value"]["seed"] = 0
            if mut == "order":
                a[0]["order"] = "BA"
            if mut == "digest":
                z["result_sha256"] = "0" * 64
            if mut == "samples":
                z["ns"].pop()
            if mut == "rpc":
                z["rpc_per_get"] = 3
            if mut == "profile":
                a[0]["B"]["value"]["profiles"].pop(PROFILES[-1])
            with self.subTest(mutation=mut), self.assertRaises(ValueError):
                summarize(a, 42)


if __name__ == "__main__":
    unittest.main()
