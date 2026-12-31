"""Regression at the empty-input-queue boundary, using a real sink and executor."""

import pytest

from scripts.perf.candidate.case_c03 import _blocked_writer, run


@pytest.mark.parametrize("stop_raises", [False, True])
def test_cooperative_reader_woken_on_writer_abort(tmp_path, stop_raises):
    (tmp_path / "in").mkdir()
    result = _blocked_writer(tmp_path, stop_raises=stop_raises)
    obs = result["observables"]
    assert obs["stop_calls"] == 1
    assert not obs["watchdog"]
    assert obs["status"] == "failed" and obs["original_sink_error"]
    assert obs["output"] == {"part0.ndjson": '{"id":0}\n'}
    assert obs["acked"] == [["part0.ndjson", "delivered"]]
    assert obs["finalized"] == [["part0.ndjson", True]]
    assert obs["helpers_alive"] == []
    assert result["oracle_ok"], result


@pytest.mark.parametrize("profile", ["ordinary", "large"])
def test_regular_pipelined_writes_keep_all_bytes_and_receipts(tmp_path, profile):
    result = run("c03-writer-abort", profile, 42, tmp_path)
    assert result["oracle_ok"], result
