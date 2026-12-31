"""Measure real file → validated config loads, not row processing or service throughput."""

import hashlib
import json
import os
import time

CASES = [
    {
        "id": "p12-loader",
        "profiles": ["first-load", "small", "typical", "large", "advanced", "invalid"],
        "expected_baseline_failure": False,
    }
]


def run(case, profile, seed, workdir):
    import yaml

    if not getattr(yaml, "__with_libyaml__", False):
        raise RuntimeError("P12 native-parser measurement requires a libyaml-enabled wheel")

    num, runs = {
        "first-load": (3, 1),
        "small": (0, 32),
        "typical": (12, 8),
        "large": (100, 3),
        "advanced": (12, 8),
        "invalid": (1, 24),
    }[profile]
    env_value = f"./input-{seed}"
    raw = (
        f"name: synth-{seed}\nsource:\n  type: local\n  path: ${{TRAM_PIPE_P12_INPUT}}\n"
        "serializer_in:\n  type: json\nserializer_out:\n  type: json\n"
        "sink:\n  type: local\n  path: ./out\n"
    )
    if num:
        raw += "transforms:\n" + "".join(
            f"  - type: rename\n    fields:\n      field{i}: dest{i}\n" for i in range(num)
        )
    if profile == "advanced":
        raw = raw.replace("serializer_in:\n  type: json", "serializer_in: {type: json}")
    if profile == "invalid":
        raw += "problem: x\ty\n"
    p = workdir / "pipeline.yaml"
    p.write_text(raw, encoding="utf-8")
    os.environ["TRAM_PIPE_P12_INPUT"] = env_value
    # "first-load" includes importing the pipeline loader in this fresh runner;
    # Python and the harness itself have already started. Other profiles do not.
    start = time.perf_counter()
    from tram.core.exceptions import ConfigError
    from tram.pipeline.loader import load_pipeline

    if profile != "first-load":
        start = time.perf_counter()
    outputs = []
    for _ in range(runs):
        try:
            config, original = load_pipeline(p)
        except ConfigError as exc:
            outputs.append(("error", str(exc).replace(str(p), "<pipeline.yaml>")))
        else:
            outputs.append(("ok", config, original))
    elapsed = time.perf_counter() - start

    # Independent pure-parser reference. Do not include file paths from a
    # runner's temporary directory or timing counters in semantic observables.
    from tram.models.pipeline import PipelineConfig

    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        want = ("error", f"YAML parse error in <pipeline.yaml>: {exc}")
    else:
        parsed["source"]["path"] = env_value
        want = ("ok", PipelineConfig.model_validate(parsed), raw)
    ok = all(o == want for o in outputs)
    actual = outputs[-1]
    if actual[0] == "ok":
        payload = [actual[0], actual[1].model_dump(mode="json"), actual[2]]
    else:
        payload = list(actual)
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return {
        "elapsed_seconds": elapsed,
        "oracle_ok": ok,
        "observables": {"outcome": actual[0], "calls": len(outputs), "digest": digest},
        "failure_witness": None if ok else {"reason": "model, raw file or parse error mismatch"},
        "metrics": {"transforms": num, "config_bytes": len(raw.encode()), "calls": runs},
    }
