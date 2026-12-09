"""Template transform — renders new fields using safe flat key substitution."""

from __future__ import annotations

import re

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform

_TOKEN_RE = re.compile(r"\{([A-Za-z0-9_.-]+)\}")


@register_transform("template")
class TemplateTransform(BaseTransform):
    """Produce new fields by rendering flat-key templates against each record."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        fields = config.get("fields")
        if not fields:
            raise TransformError("template: 'fields' config key is required and must not be empty")
        self.fields: dict[str, str] = dict(fields)
        # Pre-split each template into alternating (literal, key, literal, key, ...)
        # segments so apply() never runs regex substitution per record.
        self._compiled: list[tuple[str, str, tuple[str, ...], tuple[str, ...], str | None]] = []
        for output_field, tmpl in self.fields.items():
            parts = _TOKEN_RE.split(tmpl)
            literals = tuple(parts[0::2])
            keys = tuple(parts[1::2])
            bad_key = next((k for k in keys if "__" in k), None)
            self._compiled.append((output_field, tmpl, literals, keys, bad_key))

    @staticmethod
    def _render(tmpl: str, record: dict) -> str:
        def _replace(match: re.Match[str]) -> str:
            key = match.group(1)
            if "__" in key or key not in record:
                raise KeyError(key)
            return str(record[key])

        return _TOKEN_RE.sub(_replace, tmpl)

    def apply(self, records: list[dict]) -> list[dict]:
        compiled = self._compiled
        result: list[dict] = []
        append = result.append
        for record in records:
            new_record = dict(record)
            for output_field, tmpl, literals, keys, bad_key in compiled:
                if bad_key is not None:
                    raise TransformError(
                        f"template: cannot render '{tmpl}': {KeyError(bad_key)}"
                    )
                try:
                    n_keys = len(keys)
                    if n_keys == 0:
                        rendered = literals[0]
                    elif n_keys == 1:
                        rendered = f"{literals[0]}{record[keys[0]]}{literals[1]}"
                    elif n_keys == 2:
                        rendered = (
                            f"{literals[0]}{record[keys[0]]}"
                            f"{literals[1]}{record[keys[1]]}{literals[2]}"
                        )
                    else:
                        chunks = [literals[0]]
                        for i, k in enumerate(keys):
                            chunks.append(str(record[k]))
                            chunks.append(literals[i + 1])
                        rendered = "".join(chunks)
                    new_record[output_field] = rendered
                except (KeyError, ValueError, TypeError) as exc:
                    raise TransformError(
                        f"template: cannot render '{tmpl}': {exc}"
                    ) from exc
            append(new_record)
        return result
