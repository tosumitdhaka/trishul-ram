"""Call the installed console script's app with the exact selected product sources."""

import importlib.metadata as md
import json
import resource
import sys
import time
from pathlib import Path


def require_codec(packer_module):
    if packer_module != "msgpack._cmsgpack":
        raise RuntimeError("native msgpack_ser capability required")


def main():
    root, config, receipt = map(lambda p: Path(p).resolve(), sys.argv[1:])
    sys.path.insert(0, str(root))
    import tram
    from tram.cli.main import app

    if Path(tram.__file__).resolve() != root / "tram/__init__.py":
        raise ValueError("wrong product import")
    import msgpack

    require_codec(msgpack.Packer.__module__)
    start = time.perf_counter_ns()
    cli_result = app(prog_name="tram", args=["run", str(config)], standalone_mode=False)
    # Click returns an explicit Exit code instead of raising when standalone_mode=False.
    # Returning nonzero is not a successful entry point, even if visible output exists.
    if cli_result is not None:
        if type(cli_result) is not int:
            raise RuntimeError("unexpected CLI return value")
        if cli_result != 0:
            raise SystemExit(cli_result)
    elapsed = time.perf_counter_ns() - start
    imports = {
        n: str(Path(m.__file__).resolve().relative_to(root))
        for n, m in list(sys.modules.items())
        if (n == "tram" or n.startswith("tram.")) and getattr(m, "__file__", None)
    }
    with receipt.open("x") as out:
        json.dump(
            {
                "entry": "tram run",
                "ns": elapsed,
                "imports": imports,
                "self_ru_maxrss_KiB": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                "python": sys.version,
                "versions": {
                    n: md.version(n) for n in ("typer", "pydantic", "orjson", "pyyaml", "msgpack")
                },
                "packer_class": msgpack.Packer.__module__,
            },
            out,
            sort_keys=True,
        )


if __name__ == "__main__":
    main()
