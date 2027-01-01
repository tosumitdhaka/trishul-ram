"""Fresh-process actual Kafka source against synthetic SDK transport only."""

from __future__ import annotations

import hashlib
import importlib.metadata
import inspect
import json
import math
import os
import resource
import socket
import statistics
import struct
import subprocess
import sys
import threading
import time
from collections import deque, namedtuple
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

TOPIC = "frontier-fixture"
Message = namedtuple("Message", "topic partition offset value key")
MAPS = (
    "_read_min", "_observed_offsets", "_tombstone_offsets", "_completed",
    "_completed_ooo", "_pending_commits",
)


def need(value, reason):
    if not value:
        raise ValueError(reason)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def encoded(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def bind(root, expect):
    sys.path.insert(0, str(root))
    import kafka

    import tram
    from tram.connectors.kafka.source import KafkaSource
    from tram.interfaces.base_source import AckDisposition
    from tram.registry.registry import get_source

    source = Path(inspect.getfile(KafkaSource)).resolve()
    need(Path(tram.__file__).resolve() == root / "tram/__init__.py", "wrong tram import")
    need(source == root / "tram/connectors/kafka/source.py", "wrong Kafka source import")
    actual = {
        "commit": git(root, "rev-parse", "HEAD"),
        "tree": git(root, "rev-parse", "HEAD^{tree}"),
        "source_sha256": sha(source.read_bytes()),
        "source_blob": git(root, "hash-object", str(source)),
    }
    need(actual == expect, "actual source provenance drift")
    need(get_source("kafka") is KafkaSource, "not registered production Kafka source")
    sdk = importlib.metadata.version("kafka-python")
    need(
        kafka.TopicPartition.__module__.startswith("kafka.")
        and kafka.OffsetAndMetadata.__module__.startswith("kafka.")
        and kafka.TopicPartition("check", 0).partition == 0
        and kafka.OffsetAndMetadata(2, "", -1).offset == 2,
        "not installed kafka-python SDK structs",
    )
    return kafka, KafkaSource, AckDisposition, sdk


@contextmanager
def offline(kafka, factory):
    def denied(*_a, **_kw):
        raise AssertionError("network forbidden in synthetic Kafka fixture")

    with (
        patch.object(kafka, "KafkaConsumer", new=factory),
        patch.object(socket.socket, "connect", new=denied),
        patch.object(socket.socket, "connect_ex", new=denied),
        patch.object(socket, "getaddrinfo", new=denied),
    ):
        yield


def rss():
    return int(next(x for x in Path("/proc/self/status").read_text().splitlines()
                    if x.startswith("VmRSS:")).split()[1])


def states(src):
    return {
        "read_min_keys": len(src._read_min),
        "observed_entries": sum(map(len, src._observed_offsets.values())),
        "tombstone_entries": sum(map(len, src._tombstone_offsets.values())),
        "frontiers": len(src._completed),
        "ooo": sum(map(len, src._completed_ooo.values())),
        "pending": len(src._pending_commits),
        "deep_bytes": deep_size([getattr(src, k) for k in MAPS]),
    }


def deep_size(objects):
    seen = set()

    def size(value):
        if id(value) in seen:
            return 0
        seen.add(id(value))
        total = sys.getsizeof(value)
        if isinstance(value, dict):
            return total + sum(size(k) + size(v) for k, v in value.items())
        if isinstance(value, (list, tuple, set, deque)):
            return total + sum(size(x) for x in value)
        return total

    return sum(size(o) for o in objects)


def offset(index):
    return 1000 + index + index // 17


def tomb(index, partition, seed):
    return (index + partition + seed) % 5 == 0


def raw(index, partition, seed):
    return struct.pack("!II", seed, index * 4 + partition)


def key(index, partition):
    return f"{partition}:{offset(index)}".encode()


def new_source(cls, managed, auto, topic=TOPIC, group="frontier-paired"):
    return cls({
        "brokers": ["fixture.invalid:9092"],
        "topic": topic,
        "group_id": group,
        "cluster_incarnation": "fixture",
        "enable_auto_commit": auto,
        "_ack_managed": managed,
        "reconnect_delay_seconds": 0,
        "max_reconnect_attempts": 2,
    })


class Transport:
    def __init__(self, src, tps, n, stride, seed, sparse):
        self.src, self.tps, self.n, self.stride, self.seed = src, tps, n, stride, seed
        self.sparse = sparse
        self.index = self.polls = self.empty = self.end = self.pos = self.nonempty = 0
        self.commits = []
        self.positions = dict.fromkeys(tps, 0)
        self.pending_idle = False
        self.first_ns = None
        self.closed = 0
        self._client = type("Client", (), {"cluster": type("Cluster", (), {"cluster_id": "fixture"})()})()

    def subscribe(self, topics, listener):
        need(topics == [TOPIC], "wrong topic config")
        self.listener = listener

    def assignment(self):
        return set(self.tps)

    def end_offsets(self, tps):
        need(set(tps) == set(self.tps), "wrong lag assignment")
        self.end += 1
        return {p: offset(self.n // 4 - 1) + 1 for p in self.tps}

    def position(self, tp):
        self.pos += 1
        return self.positions[tp]

    def commit(self, offsets):
        self.commits.append({str(tp.partition): v.offset for tp, v in offsets.items()})

    def close(self):
        self.closed += 1

    def poll(self, timeout_ms):
        need(timeout_ms == 1000, "unexpected poll timeout")
        self.polls += 1
        if self.index == self.n // 4:
            self.src.stop()
            self.empty += 1
            self.first_ns = None
            return {}
        if self.pending_idle:
            self.pending_idle = False
            self.empty += 1
            self.first_ns = None
            return {}
        a, b = self.index, min(self.index + self.stride, self.n // 4)
        batch = {}
        for p, tp in enumerate(self.tps):
            batch[tp] = [
                Message(TOPIC, p, offset(i), None if tomb(i, p, self.seed) else raw(i, p, self.seed),
                        key(i, p))
                for i in range(a, b)
            ]
            self.positions[tp] = offset(b - 1) + 1
        self.index = b
        self.nonempty += 1
        self.pending_idle = self.sparse and self.nonempty % 5 == 0
        self.first_ns = time.perf_counter_ns()
        return batch


def nearest95(values):
    return sorted(values)[math.ceil(len(values) * 0.95) - 1]


def bench(sdk, KafkaSource, ack, n, mode, density, seed):
    manage, auto = mode.endswith("managed"), mode.startswith("auto")
    stride = 125 if density == "busy" else 5
    s = new_source(KafkaSource, manage, auto)
    tps = [sdk.TopicPartition(TOPIC, p) for p in range(4)]
    c = Transport(s, tps, n, stride, seed, density == "sparse")
    config = []
    h = hashlib.sha256()
    count = 0
    first_yield = []

    def build(**kw):
        config.append({
            "enable_auto_commit": kw["enable_auto_commit"],
            "bootstrap_servers": kw["bootstrap_servers"],
        })
        return c

    rss_before = rss()
    with offline(sdk, build):
        started = time.perf_counter_ns()
        for data, m in s.read():
            if c.first_ns is not None:
                first_yield.append(time.perf_counter_ns() - c.first_ns)
                c.first_ns = None
            need(m["kafka_topic"] == TOPIC and type(data) is bytes, "wrong Kafka meta or input")
            p, o, epoch, end = (
                m["kafka_partition"], m["kafka_offset"], m["kafka_epoch"], m["source_batch_end"],
            )
            unit = s.source_unit_id(m)
            h.update(data + struct.pack("!iiI?", p, o, epoch, end)
                     + m["kafka_key"].encode() + b"|" + unit.encode() + b"\n")
            if manage:
                s.ack(m, ack.DELIVERED)
            count += 1
        s.close()
        elapsed = time.perf_counter_ns() - started
    rss_terminal, rss_peak = rss(), resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    frontier = states(s)
    # Measure actual exported final gauge without putting an oracle read in the timed path.
    gauge = gauge_values("frontier-paired", TOPIC, 4)
    return {
        "n": n, "mode": mode, "density": density, "seed": seed,
        "delivered": count, "ordered_sha256": h.hexdigest(), "polls": c.polls,
        "empty_polls": c.empty, "end_offsets": c.end, "position_calls": c.pos,
        "explicit_commit_count": len(c.commits), "commit_ledger": c.commits,
        "config": config, "frontier": frontier, "empty_dict_bytes": sys.getsizeof({}),
        "protocol": "symmetric-source-consumer-no-transient-map-walk-v3",
        "elapsed_ns": elapsed, "first_yield_ns": first_yield,
        "first_yield_p95_ns": nearest95(first_yield),
        "steady_p95_ns": nearest95(first_yield[1:]),
        "cold_first_yield_ns": first_yield[0],
        "first_yield_p50_ns": statistics.median(first_yield),
        "rss_before_kib": rss_before, "rss_terminal_kib": rss_terminal, "rss_peak_kib": rss_peak,
        "final_lag": gauge,
    }


def map_keys(src):
    # Dict key counts detect even a retained empty nested deque or set.
    return [len(getattr(src, name)) for name in MAPS]


class WitnessTransport(Transport):
    """The observation hook exists only in this untimed transport."""

    def __init__(self, *args):
        super().__init__(*args)
        self.before_poll = []

    def poll(self, timeout_ms):
        self.before_poll.append(map_keys(self.src))
        return super().poll(timeout_ms)


def witness(sdk, KafkaSource, ack, n, mode, density, seed):
    """Record every actual poll and before/after-yield six-map key census, untimed."""
    manage, auto = mode.endswith("managed"), mode.startswith("auto")
    stride = 125 if density == "busy" else 5
    s = new_source(KafkaSource, manage, auto)
    tps = [sdk.TopicPartition(TOPIC, p) for p in range(4)]
    c = WitnessTransport(s, tps, n, stride, seed, density == "sparse")
    config = []
    h = hashlib.sha256()
    count = 0
    before_yield, after_yield = [], []

    def build(**kw):
        config.append({
            "enable_auto_commit": kw["enable_auto_commit"],
            "bootstrap_servers": kw["bootstrap_servers"],
        })
        return c

    with offline(sdk, build):
        for data, m in s.read():
            before_yield.append(map_keys(s))
            need(m["kafka_topic"] == TOPIC and type(data) is bytes, "wrong Kafka meta or input")
            p, o, epoch, end = (
                m["kafka_partition"], m["kafka_offset"], m["kafka_epoch"], m["source_batch_end"],
            )
            unit = s.source_unit_id(m)
            h.update(data + struct.pack("!iiI?", p, o, epoch, end)
                     + m["kafka_key"].encode() + b"|" + unit.encode() + b"\n")
            if manage:
                s.ack(m, ack.DELIVERED)
            after_yield.append(map_keys(s))
            count += 1
        s.close()
    return {
        "n": n, "mode": mode, "density": density, "seed": seed,
        "delivered": count, "ordered_sha256": h.hexdigest(), "polls": c.polls,
        "empty_polls": c.empty, "end_offsets": c.end, "position_calls": c.pos,
        "explicit_commit_count": len(c.commits), "commit_ledger": c.commits,
        "config": config, "frontier": states(s), "empty_dict_bytes": sys.getsizeof({}),
        "protocol": "untimed-map-key-observation-v3",
        "observations": {"before_poll": c.before_poll, "before_yield": before_yield,
                         "after_yield": after_yield, "terminal": map_keys(s)},
        "final_lag": gauge_values("frontier-paired", TOPIC, 4),
    }


def gauge_values(group, topic, count):
    from tram.metrics.registry import KAFKA_LAG

    samples = {
        s.labels["partition"]: s.value
        for fam in KAFKA_LAG.collect()
        for s in fam.samples
        if s.name == "tram_kafka_consumer_lag"
        and s.labels.get("pipeline") == group and s.labels.get("topic") == topic
    }
    need(set(samples) == {str(p) for p in range(count)}, "missing/extra actual labeled gauge")
    return [samples[str(i)] for i in range(count)]


def physical(sdk, KafkaSource, workers, folder, root):
    # The real configured CLI/worker initializes the plugin registry first.
    import tram.connectors  # noqa: F401
    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401
    from tram.connectors.local.sink import LocalSink
    from tram.core.context import RunStatus
    from tram.pipeline.executor import PipelineExecutor
    from tram.pipeline.loader import load_pipeline_from_yaml

    for cls in (LocalSink, PipelineExecutor):
        need(Path(inspect.getfile(cls)).resolve().is_relative_to(root / "tram"), "wrong executor/sink import")
    need(Path(inspect.getfile(load_pipeline_from_yaml)).resolve().is_relative_to(root / "tram"), "wrong loader import")
    need(folder.is_dir() and not list(folder.iterdir()), "unclean physical work dir")
    topic = "frontier-physical"
    tps = [sdk.TopicPartition(topic, p) for p in range(2)]
    config_doc = {
        "pipeline": {
            "name": "frontier-physical", "thread_workers": workers,
            "stream_flush_records": 500, "on_error": "abort", "schedule": {"type": "stream"},
            "source": {"type": "kafka", "brokers": ["fixture.invalid:9092"], "topic": topic,
                       "enable_auto_commit": True},
            "serializer_in": {"type": "json"}, "serializer_out": {"type": "ndjson"},
            "sink": {"type": "local", "path": str(folder),
                     "filename_template": "output.jsonl", "file_mode": "append"},
        }
    }
    stop = threading.Event()
    opts = []
    batches = []
    for start, style in ((0, "mixed"), (10, "tomb"), (20, "live")):
        batches.append({
            tp: [Message(topic, tp.partition, o,
                         None if style == "tomb" or (style == "mixed" and i % 3 == 0)
                         else json.dumps({"id": 100 * tp.partition + o}).encode(), str(o).encode())
                 for i, o in enumerate(range(start, start + 10, 2))]
            for tp in tps
        })
    pending = iter(batches)

    class Fake:
        _client = type("Client", (), {"cluster": type("Cluster", (), {"cluster_id": "fixture"})()})()
        commits = 0
        end_calls = 0
        pos_calls = 0

        def subscribe(self, topics, listener):
            need(topics == [topic], "wrong physical source topic")

        def assignment(self):
            return set(tps)

        def poll(self, timeout_ms):
            need(timeout_ms == 1000, "physical polling")
            try:
                return next(pending)
            except StopIteration:
                stop.set()
                return {}

        def end_offsets(self, parts):
            self.end_calls += 1
            return dict.fromkeys(parts, 100)

        def position(self, tp):
            self.pos_calls += 1
            return 80

        def commit(self, _offsets):
            self.commits += 1

        def close(self):
            pass

    c = Fake()

    def build(**kw):
        opts.append(kw["enable_auto_commit"])
        return c

    config = load_pipeline_from_yaml(json.dumps(config_doc))
    with offline(sdk, build):
        result = PipelineExecutor().stream_run(config, stop)
    need(result.status is RunStatus.SUCCESS, "physical configured executor failed")
    need(sorted(p.name for p in folder.iterdir()) == ["output.jsonl"], "physical output inventory")
    path = folder / "output.jsonl"
    need(path.is_file() and not path.is_symlink(), "physical output alias")
    records = path.read_bytes()
    return {
        "workers": workers, "status": result.status.value,
        "records_in": result.records_in, "records_out": result.records_out,
        "sha256": sha(records), "bytes": len(records), "sdk_auto": opts,
        "explicit_commits": c.commits, "end_offsets": c.end_calls, "position_calls": c.pos_calls,
        "gauge": gauge_values("frontier-physical", topic, 2),
    }


def controls(sdk, KafkaSource, ack):
    """Actual public lag with no/tomb-only data and epoch/commit controls."""
    out = []
    topic = "frontier-lag-check"
    tp = sdk.TopicPartition(topic, 0)
    for auto in (False, True):
        for tombs in (False, True):
            group = f"frontier-lag-{auto}-{tombs}"
            src = new_source(KafkaSource, True, auto, topic, group)

            class Fake:
                i = 0
                end = 0
                pos = 0

                def __init__(self):
                    self.samples = []
                    self.commits = []

                def subscribe(self, topics, listener):
                    need(topics == [topic], "control subscription")

                def assignment(self):
                    return {tp}

                def poll(self, timeout_ms):
                    self.i += 1
                    if self.i > 1:
                        self.samples.append(gauge_values(group, topic, 1)[0])
                    if self.i == 3:
                        return {}
                    if self.i == 5:
                        src.stop()
                        return {}
                    base = {1: 0, 2: 8, 4: 16}[self.i]
                    return {tp: [Message(topic, 0, o, None if tombs else str(o).encode(), None)
                                 for o in range(base, base + 8)]}

                def end_offsets(self, parts):
                    self.end += 1
                    return {tp: {1: 18, 2: 90, 4: 3}[self.i]}

                def position(self, _tp):
                    self.pos += 1
                    return {1: 8, 2: 16, 4: 24}[self.i]

                def commit(self, offsets):
                    self.commits.append(offsets[tp].offset)

                def close(self):
                    pass

            c = Fake()
            seen = []
            with offline(sdk, lambda **kw: c):
                for value, meta in src.read():
                    seen.append(int(value))
                    src.ack(meta, ack.DELIVERED)
                src.close()
            out.append({
                "auto": auto, "all_tombstones": tombs, "ids": seen, "commits": c.commits,
                "gauge": c.samples, "end_offsets": c.end, "position_calls": c.pos,
                "frontier": states(src),
            })
    return out


def lifecycle(sdk, KafkaSource, ack):
    """Real callback/read/ack paths: old generation, observed holes, duplicate and reconnect."""
    topic = "frontier-lifecycle"
    tps = [sdk.TopicPartition(topic, p) for p in range(2)]
    data = [[(100, "a"), (102, None), (105, "b")], [(200, "c"), (203, None), (204, "d")]]
    continuation = [data[0], [(207, "e")]]

    def batch(rows):
        return {
            tps[p]: [Message(topic, p, o, v.encode() if v else None, None) for o, v in rr]
            for p, rr in enumerate(rows) if rr
        }

    receipts = []
    for kind in ("rebalance", "session"):
        for auto in (False, True):
            src = new_source(KafkaSource, True, auto, topic, "frontier-lifecycle")
            store, commits, consumers, seq, old, new = {}, [], [], [], {}, {}

            class Fake:
                def __init__(self, **kw):
                    self.no = len(consumers)
                    self.i = self.closes = 0
                    self.auto = kw["enable_auto_commit"]
                    consumers.append(self)

                def subscribe(self, topics, listener):
                    need(topics == [topic], "lifecycle topic")
                    self.listener = listener

                def assignment(self):
                    return set(tps)

                def end_offsets(self, parts):
                    return dict.fromkeys(parts, 999)

                def position(self, tp):
                    return 500

                def close(self):
                    self.closes += 1

                def commit(self, offsets):
                    d = {str(p.partition): v.offset for p, v in offsets.items()}
                    commits.append([self.no, d])
                    for p, off in d.items():
                        need(off >= store.get(p, 0), "nonmonotonic manual commit")
                        store[p] = off

                def poll(self, timeout_ms):
                    self.i += 1
                    if self.no == 0 and self.i == 1:
                        return batch(data)
                    if self.no == 0 and self.i == 2:
                        return {}
                    if self.no == 0 and self.i == 3:
                        need(store == ({} if auto else {"1": 205}), "first gap committed too early")
                        if kind == "session":
                            raise RuntimeError("intentional synthetic disconnect")
                        self.listener.on_partitions_revoked({tps[0]})
                        self.listener.on_partitions_assigned(set(tps))
                        return batch(continuation)
                    if self.no == 1 and self.i == 1:
                        resumed = [data[0], [*data[1], *continuation[1]]]
                        return batch(continuation if auto else [
                            [(o, v) for o, v in records if o >= store.get(str(p), 0)]
                            for p, records in enumerate(resumed)
                        ])
                    src.stop()
                    return {}

            with offline(sdk, Fake):
                reader = src.read()
                for _ in range(4):
                    value, m = next(reader)
                    old[value.decode()] = m
                    seq.append([value.decode(), m["kafka_partition"], m["kafka_offset"], m["kafka_epoch"]])
                need(list(old) == ["a", "b", "c", "d"], "wrong initial payloads")
                for k in ("b", "b", "d", "c"):
                    src.ack(old[k], ack.DELIVERED)
                need(not commits, "ack thread issued commit")
                need(src._pending_commits == ({} if auto else {(topic, 1): 204}), "initial gap")
                for _ in range(3):
                    value, m = next(reader)
                    new[value.decode()] = m
                    seq.append([value.decode(), m["kafka_partition"], m["kafka_offset"], m["kafka_epoch"]])
                need(list(new) == ["a", "b", "e"], "wrong reassignment payloads")
                need(old["a"]["kafka_epoch"] != new["a"]["kafka_epoch"], "stale owner not fenced")
                before = dict(src._pending_commits)
                src.ack(old["a"], ack.DELIVERED)
                src.ack(old["d"], ack.DELIVERED)
                stale_clean = src._pending_commits == before
                src.ack(new["b"], ack.DELIVERED)
                held_gap = (topic, 0) not in src._pending_commits
                for k in ("a", "e", "e"):
                    src.ack(new[k], ack.DELIVERED)
                need(list(reader) == [], "unexpected tail")
                src.close()
            receipts.append({
                "kind": kind, "auto": auto, "seq": seq, "commits": commits,
                "final": store, "consumer_auto": [c.auto for c in consumers],
                "stale_clean": stale_clean, "held_gap": held_gap,
                "closed": [c.closes for c in consumers],
            })
    return receipts


def main():
    begin_ns = time.monotonic_ns()
    root = Path(sys.argv[1]).resolve()
    expect = json.loads(sys.argv[2])
    side, task, *args = sys.argv[3:]
    sdk, cls, ack, version = bind(root, expect)
    if task in ("bench", "witness"):
        need(side in ("A", "B"), "wrong study side")
        n, mode, density, seed = args
        func = bench if task == "bench" else witness
        ret = func(sdk, cls, ack, int(n), mode, density, int(seed))
    elif task == "physical":
        workers, work = args
        ret = physical(sdk, cls, int(workers), Path(work), root)
    else:
        need(task == "controls" and not args, "unknown probe command")
        ret = {"lag": controls(sdk, cls, ack), "lifecycle": lifecycle(sdk, cls, ack)}
    ret["identity"] = expect
    ret["pid"] = os.getpid()
    ret["kafka_python"] = version
    ret["probe_side"] = side
    ret["probe_begin_ns"] = begin_ns
    ret["probe_finish_ns"] = time.monotonic_ns()
    sys.stdout.buffer.write(encoded(ret) + b"\n")


if __name__ == "__main__":
    main()
