"""Drop transform — removes fields from records."""

from copy import deepcopy

from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_utils import _MISSING, delete_path, get_path


def _slow_membership_sample(rows, field, allowed):
    # If sampled strings are missing or all hit the first few list entries,
    # scanning/indexing the batch costs more than the existing list lookup.
    # Consult only plain dicts/strings so preflight cannot call custom code.
    # Treat a generous short prefix as inexpensive; the measured first-12
    # workload otherwise spends more on whole-batch preflight than lookup.
    prefix = allowed[:32]
    if not all(type(item) is str for item in prefix):
        return False
    slow = 0
    # Probe eight points including both endpoints (rather than a power-of-two
    # stride that can repeatedly hit a periodic sparse field). Require at
    # least half the probes to incur expensive membership before preflight.
    # One late hit/miss does not justify scanning the whole batch.
    for i in range(8):
        row = rows[i * (len(rows) - 1) // 7]
        if type(row) is not dict or len(row) > 16 or not all(type(k) is str for k in row):
            return False
        value = row.get(field, _MISSING)
        if type(value) is str and value not in prefix:
            slow += 1
    return slow >= 4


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
            # Keep short lists, small batches, and fused stages on the original
            # path. Build a bounded set for this call only: the public config's
            # list may change between batches, including same-length edits.
            if (
                type(records) is list
                and len(records) >= 128
                and not fields_tuple
                and len(cond_items) == 1
            ):
                field, allowed = cond_items[0]
                if (
                    type(field) is str
                    and type(allowed) is list
                    and 64 <= len(allowed) <= 8192
                    and len(allowed) <= len(records) * 4
                    and _slow_membership_sample(records, field, allowed)
                    and all(type(item) is str for item in allowed)
                    # Do not call custom comparison/hash/mapping code during
                    # preflight. A custom comparison could even mutate allowed.
                    and all(
                        type(row) is dict
                        and len(row) <= 16
                        and all(type(key) is str for key in row)
                        and type(row.get(field, "")) is str
                        for row in records
                    )
                ):
                    index = frozenset(allowed)
                    indexed = []
                    for record in records:
                        row = record.copy()
                        if row.get(field, _MISSING) in index:
                            del row[field]
                        indexed.append(row)
                    return indexed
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
