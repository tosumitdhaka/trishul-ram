"""Guard config-load speedups against the original Python safe-loader contract."""

from itertools import product
from pathlib import Path

import pytest
import yaml

from tram.core.exceptions import ConfigError
from tram.pipeline import loader

ROOT = Path(__file__).resolve().parents[2]
MINIMAL = """name: test-loader
source:
  type: local
  path: ${TRAM_PIPE_P12_INPUT}
serializer_in:
  type: json
serializer_out:
  type: json
sink:
  type: local
  path: ./out
"""


def _outcome(f, text):
    try:
        return "ok", f(text)
    except Exception as exc:
        return type(exc), str(exc)


def test_shipped_parsed_trees_match():
    files = sorted((ROOT / "pipelines").glob("*.yaml"))
    assert files
    for f in files:
        raw = f.read_text(encoding="utf-8")
        assert loader._load_yaml(raw) == yaml.safe_load(raw), f.name


@pytest.mark.parametrize(
    "text",
    [
        "a: yes\nb: 0017\nc: null\nd: no\ne: 1.5\nf: 2025-02-11\n",
        "a: first\na: second\nseq:\n  - type: alpha\n  - type: beta\n",
        "a: \"🌱 नमस्ते\"\nb: '010'\nc: 1e4\n",
        "a: &anc {x: 1}\nb:\n  <<: *anc\n",
        "plain: |\n  blocks\n  are supported\n",
        'a: [1, true, "1", {q: x}]\n',
        'a: "a\\nb"\n',
        "a:\tunsuitable\n",
        "a: x\ty\n",
        "a: [1,\n",
        "a:\n  b: 1\n c: 2\n",
        "a: !!not-a-registered-type value\n",
        "a: !!python/name:builtins.len\n",
        "a: x\x00y\n",
        "a: b\r\nc: d\r\n",
        "",
    ],
)
def test_parser_contract(text):
    assert _outcome(loader._load_yaml, text) == _outcome(yaml.safe_load, text)


def test_simple_document_uses_fast_path(monkeypatch):
    calls = []
    real = yaml.load
    native = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    monkeypatch.setattr(loader, "_C_SAFE_LOADER", native)

    def counted(stream, Loader):
        calls.append(Loader)
        return real(stream, Loader=Loader)

    monkeypatch.setattr(yaml, "load", counted)
    assert loader._load_yaml("name: okay\nenabled: true\n") == {"name": "okay", "enabled": True}
    assert calls == [native]


def test_no_extension_or_customized_python_resolver(monkeypatch):
    monkeypatch.setattr(loader, "_C_SAFE_LOADER", None)
    assert loader._load_yaml("enabled: true") == {"enabled": True}
    monkeypatch.setattr(loader, "_C_SAFE_LOADER", getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    monkeypatch.setattr(yaml.SafeLoader, "yaml_implicit_resolvers", {})
    assert loader._load_yaml("enabled: true") == {"enabled": "true"}


def test_advanced_or_ambiguous_syntax_keeps_python_parser(monkeypatch):
    calls = []
    real = yaml.safe_load

    def counted(text):
        calls.append(text)
        return real(text)

    monkeypatch.setattr(yaml, "safe_load", counted)
    assert loader._load_yaml("a: [1, 2]") == {"a": [1, 2]}
    with pytest.raises(yaml.YAMLError):
        loader._load_yaml("a: x\ty")
    assert len(calls) == 2


def test_c_error_reparsed_for_identical_diagnostics(tmp_path):
    raw = "a:\n  b: 1\n x: 2\n"
    path = tmp_path / "bad.yaml"
    path.write_text(raw)
    with pytest.raises(yaml.YAMLError) as original:
        yaml.safe_load(raw)
    with pytest.raises(ConfigError) as observed:
        loader.load_pipeline(path)
    assert str(observed.value) == f"YAML parse error in {path}: {original.value}"


def test_env_policy_is_fresh_and_only_expands_leaves(tmp_path, monkeypatch):
    path = tmp_path / "pipeline.yaml"
    path.write_text(MINIMAL)
    for value in ("/tmp/first", "evil: true\ninjected: 1"):
        monkeypatch.setenv("TRAM_PIPE_P12_INPUT", value)
        cfg, raw = loader.load_pipeline(path)
        assert raw == MINIMAL and cfg.source.path == value
    monkeypatch.delenv("TRAM_ENV_ALLOWLIST", raising=False)
    monkeypatch.setenv("TRAM_INTERNAL_TOKEN", "scope-p12-test-only")
    with pytest.raises(ConfigError, match="not allowed") as blocked:
        loader.load_pipeline_from_yaml(
            MINIMAL.replace("TRAM_PIPE_P12_INPUT", "TRAM_INTERNAL_TOKEN")
        )
    assert "scope-p12-test-only" not in str(blocked.value)
    monkeypatch.setenv("TRAM_PIPE_P12_NAME", "redact this test value")
    with pytest.raises(ConfigError) as invalid:
        loader.load_pipeline_from_yaml(MINIMAL.replace("test-loader", "${TRAM_PIPE_P12_NAME}"))
    assert "redact this test value" not in str(invalid.value)
    assert "***redacted***" in str(invalid.value)


def test_odd_indentation_keeps_python_results_and_error_marks():
    for first, second, third in product((0, 1, 2, 3), repeat=3):
        raw = (
            "top:\n"
            + " " * first
            + "- key: one\n"
            + " " * second
            + "more:\n"
            + " " * third
            + "- key: two\n"
        )
        assert _outcome(loader._load_yaml, raw) == _outcome(yaml.safe_load, raw)


def test_non_str_legacy_py_yaml_input_not_routed_to_c():
    assert loader._load_yaml(b"name: test\n") == yaml.safe_load(b"name: test\n")
