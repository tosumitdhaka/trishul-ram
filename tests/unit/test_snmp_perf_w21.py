"""Wave 2 PR 2.1 — performance-unlock unit tests for trishul-smi 0.6.0 & trishul-snmp 0.7.2."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tram.api.routers.mibs import router as mibs_router
from tram.connectors.snmp.mib_utils import _TsmiBundleView, get_mib_view
from tram.connectors.snmp.sink import SNMPTrapSink
from tram.connectors.snmp.source import SNMPPollSource, SNMPTrapSource
from tram.core.mib_compiler import compile_mibs, compile_mibs_async
from tram.models.pipeline import SnmpPollSourceConfig


def _free_udp_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class _ResponderThread:
    """In-process trishul_snmp V2cResponder for live UDP pool/walk tests."""

    def __init__(self, objects: dict[str, object]) -> None:
        self._objects = objects
        self.port = _free_udp_port()
        self._stop: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        from trishul_snmp import V2cResponder

        async def _serve() -> None:
            self._loop = asyncio.get_running_loop()
            self._stop = asyncio.Event()
            async with V2cResponder(
                host="127.0.0.1",
                port=self.port,
                communities=["public"],
                objects=list(self._objects.items()),
            ) as responder:
                serve_task = asyncio.create_task(responder.serve_forever())
                self._ready.set()
                try:
                    await self._stop.wait()
                finally:
                    serve_task.cancel()

        asyncio.run(_serve())

    def __enter__(self) -> _ResponderThread:
        self._thread.start()
        assert self._ready.wait(timeout=5.0), "V2cResponder did not start"
        return self

    def __exit__(self, *args) -> None:
        if self._loop is not None and self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(timeout=5.0)


class TestGetBulkWalkDefaults:
    def test_pipeline_model_defaults_and_bounds(self):
        cfg = SnmpPollSourceConfig(type="snmp_poll", host="127.0.0.1", oids=["1.3.6.1.2.1.1"])
        assert cfg.use_bulk is True
        assert cfg.max_repetitions == 25

        custom = SnmpPollSourceConfig(
            type="snmp_poll",
            host="127.0.0.1",
            oids=["1.3.6.1.2.1.1"],
            use_bulk=False,
            max_repetitions=50,
        )
        assert custom.use_bulk is False
        assert custom.max_repetitions == 50

        with pytest.raises(ValidationError):
            SnmpPollSourceConfig(
                type="snmp_poll", host="127.0.0.1", oids=["1.3.6.1"], max_repetitions=0
            )
        with pytest.raises(ValidationError):
            SnmpPollSourceConfig(
                type="snmp_poll", host="127.0.0.1", oids=["1.3.6.1"], max_repetitions=101
            )

    def test_v2c_walk_defaults_to_bulk_with_max_repetitions(self, monkeypatch):
        monkeypatch.setenv("TRAM_SNMP_STACK", "trishul")
        src = SNMPPollSource({"host": "127.0.0.1", "oids": ["1.3.6.1.2.1.2"], "operation": "walk"})
        calls: list[tuple[str, bool, int]] = []

        class _FakeMgr:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def walk(self, base_oid: str, *, bulk: bool = False, max_repetitions: int = 10):
                calls.append((base_oid, bulk, max_repetitions))
                return ()

        with patch.object(src, "_build_tsnmp_manager", return_value=_FakeMgr()):
            asyncio.run(src._do_walk_tsnmp())

        assert calls == [("1.3.6.1.2.1.2", True, 25)]

    def test_v1_and_opt_out_use_getnext(self, monkeypatch):
        monkeypatch.setenv("TRAM_SNMP_STACK", "trishul")
        calls: list[tuple[bool, int]] = []

        class _FakeMgr:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def walk(self, base_oid: str, *, bulk: bool = False, max_repetitions: int = 10):
                calls.append((bulk, max_repetitions))
                return ()

        v1_src = SNMPPollSource({
            "host": "127.0.0.1", "version": "1", "oids": ["1.3.6.1.2.1.2"], "operation": "walk"
        })
        with patch.object(v1_src, "_build_tsnmp_manager", return_value=_FakeMgr()):
            asyncio.run(v1_src._do_walk_tsnmp())

        opt_out_src = SNMPPollSource({
            "host": "127.0.0.1", "use_bulk": False, "max_repetitions": 12,
            "oids": ["1.3.6.1.2.1.2"], "operation": "walk",
        })
        with patch.object(opt_out_src, "_build_tsnmp_manager", return_value=_FakeMgr()):
            asyncio.run(opt_out_src._do_walk_tsnmp())

        assert calls == [(False, 25), (False, 12)]


class TestFleetPoolAndZeroDoubleJson:
    def test_multi_target_uses_shared_snmp_client_pool(self, monkeypatch):
        monkeypatch.setenv("TRAM_SNMP_STACK", "trishul")
        from trishul_snmp import OctetStringValue, SnmpClientPool

        with _ResponderThread({"1.3.6.1.2.1.1.1.0": OctetStringValue(b"router-a")}) as r1:
            src = SNMPPollSource({
                "targets": ["127.0.0.1"],
                "port": r1.port,
                "oids": ["1.3.6.1.2.1.1.1.0"],
                "resolve_oids": False,
            })

            seen_pools: list[SnmpClientPool] = []
            orig_get = SnmpClientPool.get

            async def spy_get(self_pool, *args, **kwargs):
                seen_pools.append(self_pool)
                return await orig_get(self_pool, *args, **kwargs)

            with patch.object(SnmpClientPool, "get", spy_get):
                outputs = list(src.read())

            assert len(seen_pools) == 1
            assert len(outputs) == 1
            payload, _ = outputs[0]
            record = json.loads(payload)
            assert record["1.3.6.1.2.1.1.1.0"] == "router-a"
            assert record["_source_host"] == "127.0.0.1"

    def test_read_targets_skips_json_loads_round_trip(self, monkeypatch):
        monkeypatch.setenv("TRAM_SNMP_STACK", "trishul")
        src = SNMPPollSource({
            "targets": ["192.0.2.1", "192.0.2.2"],
            "oids": ["1.3.6.1.2.1.1.1.0"],
            "resolve_oids": False,
        })

        async def fake_get(self_child, hlapi, typed=False):
            return {"1.3.6.1.2.1.1.1.0": f"host-{self_child.host}"}

        monkeypatch.setattr(SNMPPollSource, "_do_get", fake_get)
        with patch("json.loads", side_effect=AssertionError("json.loads should not be called")):
            outputs = list(src.read())

        assert len(outputs) == 2
        assert {meta["source_host"] for _, meta in outputs} == {"192.0.2.1", "192.0.2.2"}


class TestTrapSinkBatchingAndTrapSourceMibCache:
    def test_trap_sink_batches_multiple_records_in_single_asyncio_run(self, monkeypatch):
        monkeypatch.setenv("TRAM_SNMP_STACK", "trishul")
        from trishul_snmp import V2cNotificationListener

        port = _free_udp_port()
        received: list[dict] = []
        ready = threading.Event()
        stop_flag = threading.Event()

        def _listen() -> None:
            async def _run() -> None:
                async with V2cNotificationListener(
                    host="127.0.0.1", port=port, communities=["public"]
                ) as listener:
                    ready.set()
                    while len(received) < 3 and not stop_flag.is_set():
                        try:
                            ev = await asyncio.wait_for(listener.receive(), timeout=2.0)
                            received.append(ev.to_dict())
                        except TimeoutError:
                            break

            asyncio.run(_run())

        t = threading.Thread(target=_listen, daemon=True)
        t.start()
        assert ready.wait(timeout=5.0)

        sink = SNMPTrapSink({
            "host": "127.0.0.1",
            "port": port,
            "trap_oid": "1.3.6.1.4.1.99999",
            "version": "2c",
        })
        batch = [
            {"1.3.6.1.4.1.99999.1.0": "alarm-1"},
            {"1.3.6.1.4.1.99999.1.0": "alarm-2"},
            {"1.3.6.1.4.1.99999.1.0": "alarm-3"},
        ]
        orig_run_on_loop = sink._run_on_loop
        loop_calls = 0

        def _spy_run_on_loop(coro):
            nonlocal loop_calls
            loop_calls += 1
            return orig_run_on_loop(coro)

        try:
            with patch.object(sink, "_run_on_loop", side_effect=_spy_run_on_loop):
                sink.write(json.dumps(batch).encode("utf-8"), {})
        finally:
            sink.close()

        t.join(timeout=5.0)
        stop_flag.set()

        assert loop_calls == 1
        assert len(received) == 3

    def test_trap_source_caches_mib_view_across_traps(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TRAM_SNMP_STACK", "trishul")
        src_dir = tmp_path / "src"
        out_dir = tmp_path / "compiled"
        src_dir.mkdir()
        (src_dir / "TEST-MIB.mib").write_text(
            "TEST-MIB DEFINITIONS ::= BEGIN\n"
            "IMPORTS OBJECT-TYPE, enterprises FROM SNMPv2-SMI;\n"
            "testRoot OBJECT IDENTIFIER ::= { enterprises 99999 }\n"
            "testObj OBJECT-TYPE\n"
            "    SYNTAX OCTET STRING\n"
            "    MAX-ACCESS read-only\n"
            "    STATUS current\n"
            '    DESCRIPTION "Test"\n'
            "    ::= { testRoot 1 }\n"
            "END\n"
        )
        repo_smi = Path(__file__).resolve().parents[2] / "mibs" / "sources" / "SNMPv2-SMI"
        if repo_smi.is_file():
            (src_dir / "SNMPv2-SMI").write_text(repo_smi.read_text())
        compile_mibs(["TEST-MIB"], str(out_dir), source_dirs=[str(src_dir)], stack="trishul")
        src = SNMPTrapSource({
            "host": "127.0.0.1",
            "mib_dirs": [str(out_dir)],
            "mib_modules": ["TEST-MIB"],
            "resolve_oids": True,
        })
        with patch("tram.connectors.snmp.mib_utils.get_mib_view", wraps=get_mib_view) as spy_view:
            r1 = src._resolve_trap_bindings({"1.3.6.1.4.1.99999.1.0": "a"})
            r2 = src._resolve_trap_bindings({"1.3.6.1.4.1.99999.1.0": "b"})

        assert spy_view.call_count == 1
        assert r1 == {"testObj.0": "a"}
        assert r2 == {"testObj.0": "b"}


class TestLazyBundleAndO1EnumLookup:
    def test_lazy_bundle_and_reverse_enum_map(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TRAM_SNMP_STACK", "trishul")
        from trishul_snmp import load_bundle

        src_dir = tmp_path / "src"
        out_dir = tmp_path / "compiled"
        src_dir.mkdir()
        (src_dir / "ENUM-MIB.mib").write_text(
            "ENUM-MIB DEFINITIONS ::= BEGIN\n"
            "IMPORTS OBJECT-TYPE, enterprises FROM SNMPv2-SMI;\n"
            "enumRoot OBJECT IDENTIFIER ::= { enterprises 99994 }\n"
            "ifOperStatus OBJECT-TYPE\n"
            "    SYNTAX INTEGER { up(1), down(2), testing(3) }\n"
            "    MAX-ACCESS read-only\n"
            "    STATUS current\n"
            '    DESCRIPTION "Oper status"\n'
            "    ::= { enumRoot 1 }\n"
            "END\n"
        )
        repo_smi = Path(__file__).resolve().parents[2] / "mibs" / "sources" / "SNMPv2-SMI"
        if repo_smi.is_file():
            (src_dir / "SNMPv2-SMI").write_text(repo_smi.read_text())
        compile_mibs(["ENUM-MIB"], str(out_dir), source_dirs=[str(src_dir)], stack="trishul")

        with patch("trishul_snmp.load_bundle", wraps=load_bundle) as spy_load:
            view = get_mib_view([str(out_dir)], ["ENUM-MIB"])

        assert isinstance(view, _TsmiBundleView)
        assert spy_load.call_args.kwargs.get("lazy") is True
        assert view.reverse_enum_map("ENUM-MIB", "ifOperStatus") == {1: "up", 2: "down", 3: "testing"}
        assert SNMPPollSource._mib_enum_name(view, "ENUM-MIB", "ifOperStatus", "2") == "down"

    def test_mib_enum_name_falls_back_to_tc_for_older_bundles(self):
        fake_tc = MagicMock()
        fake_tc.constraints = {"kind": "enum", "data": [["ethernetCsmacd", 6]]}
        fake_node = MagicMock()
        fake_node.enums = {}
        fake_node.syntax = "IANAifType"

        fake_view = MagicMock(spec=["lookup", "resolve_node", "resolve_type", "reverse_enum_map"])
        fake_view.reverse_enum_map.return_value = {}
        fake_view.resolve_node.return_value = fake_node
        fake_view.resolve_type.return_value = fake_tc

        assert SNMPPollSource._mib_enum_name(fake_view, "IF-MIB", "ifType", "6") == "ethernetCsmacd"


class TestCompilerCachePermissiveAndAsyncUpload:
    def test_disk_cache_hits_on_second_compile(self, tmp_path):
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        (src_dir / "CACHE-MIB.mib").write_text(
            "CACHE-MIB DEFINITIONS ::= BEGIN\n"
            "cacheObj OBJECT IDENTIFIER ::= { 1 3 6 1 4 1 99991 }\n"
            "END\n"
        )
        out_dir = tmp_path / "out"

        first = compile_mibs(["CACHE-MIB"], str(out_dir), source_dirs=[str(src_dir)], stack="trishul")
        assert first.results["CACHE-MIB"] == "compiled"
        assert (out_dir / ".tsmi-cache").is_dir()

        second = compile_mibs(["CACHE-MIB"], str(out_dir), source_dirs=[str(src_dir)], stack="trishul")
        assert second.results["CACHE-MIB"] == "cached"
        assert second.compiled == ["CACHE-MIB"]

    def test_permissive_mode_rescues_uppercase_enum_label(self, tmp_path):
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        # Non-strict vendor MIB: uppercase-initial enum label "Up(1)"
        (src_dir / "VENDOR-STRICT-MIB.mib").write_text(
            "VENDOR-STRICT-MIB DEFINITIONS ::= BEGIN\n"
            "IMPORTS\n"
            "    OBJECT-TYPE, Integer32, enterprises FROM SNMPv2-SMI;\n"
            "vendorRoot OBJECT IDENTIFIER ::= { enterprises 99992 }\n"
            "vendorStatus OBJECT-TYPE\n"
            "    SYNTAX INTEGER { Up(1), Down(2) }\n"
            "    MAX-ACCESS read-only\n"
            "    STATUS current\n"
            '    DESCRIPTION "Status"\n'
            "    ::= { vendorRoot 1 }\n"
            "END\n"
        )
        repo_smi = Path(__file__).resolve().parents[2] / "mibs" / "sources" / "SNMPv2-SMI"
        if repo_smi.is_file():
            (src_dir / "SNMPv2-SMI").write_text(repo_smi.read_text())

        out_strict = tmp_path / "out-strict"
        strict_res = compile_mibs(
            ["VENDOR-STRICT-MIB"], str(out_strict), source_dirs=[str(src_dir)],
            stack="trishul", permissive=False,
        )
        assert strict_res.results["VENDOR-STRICT-MIB"] == "failed"

        out_perm = tmp_path / "out-perm"
        perm_res = compile_mibs(
            ["VENDOR-STRICT-MIB"], str(out_perm), source_dirs=[str(src_dir)],
            stack="trishul", permissive=True,
        )
        assert perm_res.results["VENDOR-STRICT-MIB"] == "compiled"
        assert (out_perm / "VENDOR-STRICT-MIB.json").is_file()

    def test_compile_mibs_async_runs_without_threadpool_and_router_passes_permissive(self, tmp_path):
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        (src_dir / "ASYNC-MIB.mib").write_text(
            "ASYNC-MIB DEFINITIONS ::= BEGIN\n"
            "asyncObj OBJECT IDENTIFIER ::= { 1 3 6 1 4 1 99993 }\n"
            "END\n"
        )
        out_dir = tmp_path / "out"

        async def _run():
            with patch("tram.core.mib_compiler.ThreadPoolExecutor", side_effect=AssertionError("no executor")):
                return await compile_mibs_async(
                    ["ASYNC-MIB"], str(out_dir), source_dirs=[str(src_dir)], stack="trishul"
                )

        res = asyncio.run(_run())
        assert res.results["ASYNC-MIB"] == "compiled"

        app = FastAPI()
        app.include_router(mibs_router)
        client = TestClient(app)

        with patch(
            "tram.api.routers.mibs.compile_mibs_async",
            new_callable=AsyncMock,
        ) as mock_async, patch(
            "tram.api.routers.mibs.compile_mibs",
        ) as mock_sync:
            from tram.core.mib_compiler import MibCompileResult

            mock_async.return_value = MibCompileResult(
                results={"TEST-MIB": "compiled"}, compiled=["TEST-MIB"], builtin_names=set()
            )
            mock_sync.return_value = MibCompileResult(
                results={"IF-MIB": "compiled"}, compiled=["IF-MIB"], builtin_names=set()
            )
            with patch.dict(os.environ, {"TRAM_MIB_DIR": str(tmp_path / "api-out")}):
                r_up = client.post(
                    "/api/mibs/upload?permissive=true",
                    files={"file": ("TEST-MIB.mib", b"TEST-MIB DEFINITIONS ::= BEGIN END", "text/plain")},
                )
                r_dl = client.post(
                    "/api/mibs/download?permissive=true",
                    json={"names": ["IF-MIB"]},
                )

        assert r_up.status_code == 200
        assert r_up.json()["permissive"] is True
        assert mock_async.call_args.kwargs["permissive"] is True

        assert r_dl.status_code == 200
        assert r_dl.json()["permissive"] is True
        assert mock_sync.call_args.kwargs["permissive"] is True
