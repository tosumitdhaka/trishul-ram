"""Drop transform — removes fields from records."""

from copy import deepcopy

from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_utils import _MISSING, delete_path, get_path


@register_transform("drop")
class DropTransform(BaseTransform):
    """Remove specified fields from each record."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        fields = config.get("fields", [])
        self.fields: list[str] = fields if isinstance(fields, list) else []
        self.conditional_fields: dict[str, list] = fields if isinstance(fields, dict) else {}
        self._needs_deepcopy = any(
            "." in field
            for field in self.fields + list(self.conditional_fields)
        )
        self._fields_tuple = tuple(self.fields)
        self._cond_items = tuple(self.conditional_fields.items())

    def apply(self, records: list[dict]) -> list[dict]:
        if not self._needs_deepcopy:
            fields_tuple = self._fields_tuple
            cond_items = self._cond_items
            result = []
            append = result.append
            for record in records:
                new_record = dict(record)
                for field in fields_tuple:
                    new_record.pop(field, None)
                for field, drop_values in cond_items:
                    value = new_record.get(field, _MISSING)
                    if value is not _MISSING and value in drop_values:
                        del new_record[field]
                append(new_record)
            return result

        result = []
        append = result.append
        for record in records:
            new_record = deepcopy(record)
            for field in self.fields:
                delete_path(new_record, field)
            for field, drop_values in self.conditional_fields.items():
                found, value = get_path(new_record, field)
                if found and value in drop_values:
                    delete_path(new_record, field)
            append(new_record)
        return result
