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
        self.fields: dict[str, str] = fields

    @staticmethod
    def _render(tmpl: str, record: dict) -> str:
        def _replace(match: re.Match[str]) -> str:
            key = match.group(1)
            if "__" in key or key not in record:
                raise KeyError(key)
            return str(record[key])

        return _TOKEN_RE.sub(_replace, tmpl)

    def apply(self, records: list[dict]) -> list[dict]:
        result = []
        for record in records:
            new_record = dict(record)
            for output_field, tmpl in self.fields.items():
                try:
                    new_record[output_field] = self._render(tmpl, record)
                except (KeyError, ValueError, TypeError) as exc:
                    raise TransformError(
                        f"template: cannot render '{tmpl}': {exc}"
                    ) from exc
            result.append(new_record)
        return result
