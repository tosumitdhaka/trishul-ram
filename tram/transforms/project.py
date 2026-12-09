"""Project transform — build final output rows from selected source paths."""

from __future__ import annotations

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_utils import _MISSING, get_path_tokens


@register_transform("project")
class ProjectTransform(BaseTransform):
    """Project records to a declared output schema."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.fields: dict[str, str | dict] = dict(config.get("fields", {}))
        if not self.fields:
            raise TransformError("project: 'fields' config key is required and must not be empty")

        # Pre-compile projection plan: fast flat-only path when every rule is a
        # simple top-level string mapping (the dominant pipeline shape).
        flat_pairs: list[tuple[str, str]] = []
        all_flat_str = True
        compiled_rules = []
        for output_field, rule in self.fields.items():
            if isinstance(rule, str):
                if "." not in rule:
                    flat_pairs.append((output_field, rule))
                    compiled_rules.append((output_field, True, (rule,), False, None, False))
                else:
                    all_flat_str = False
                    compiled_rules.append(
                        (output_field, False, (tuple(rule.split(".")),), False, None, False)
                    )
            else:
                all_flat_str = False
                has_default = "default" in rule
                default = rule.get("default")
                required = bool(rule.get("required", False))
                src = rule.get("source")
                if src is not None:
                    raw_sources = [src]
                else:
                    raw_sources = list(rule.get("source_any", []))
                sources = tuple(
                    s if "." not in s else tuple(s.split(".")) for s in raw_sources
                )
                compiled_rules.append(
                    (output_field, False, sources, has_default, default, required)
                )

        self._flat_pairs: tuple[tuple[str, str], ...] | None = (
            tuple(flat_pairs) if all_flat_str else None
        )
        self._compiled_rules = tuple(compiled_rules)

    def apply(self, records: list[dict]) -> list[dict]:
        flat_pairs = self._flat_pairs
        if flat_pairs is not None:
            return [{out: record.get(src) for out, src in flat_pairs} for record in records]

        compiled_rules = self._compiled_rules
        result: list[dict] = []
        append = result.append
        for record in records:
            new_record: dict = {}
            for output_field, is_flat_str, sources, has_default, default, required in compiled_rules:
                if is_flat_str:
                    new_record[output_field] = record.get(sources[0])
                    continue
                resolved = _MISSING
                for src in sources:
                    if isinstance(src, str):
                        val = record.get(src, _MISSING)
                        if val is not _MISSING:
                            resolved = val
                            break
                    else:
                        found, val = get_path_tokens(record, src)
                        if found:
                            resolved = val
                            break
                if resolved is not _MISSING:
                    new_record[output_field] = resolved
                elif has_default:
                    new_record[output_field] = default
                elif required:
                    raise TransformError(
                        f"project: required field '{output_field}' could not be resolved"
                    )
                else:
                    new_record[output_field] = None
            append(new_record)
        return result
