"""Melt transform — pivots a dict field into one record per key/value pair (wide → long)."""

from __future__ import annotations

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform


@register_transform("melt")
class MeltTransform(BaseTransform):
    """Pivot a dict-valued field into one record per key/value pair (wide → long format).

    Each output record contains:
      - all fields from the parent record (minus the melted field and any unnested label fields)
      - keys hoisted from each field listed in ``label_fields`` (like unnest, but for multiple fields)
      - a ``metric_name`` column (the key from the melted dict)
      - a ``metric_value`` column (the value from the melted dict)

    This is the standard melt / unpivot operation — useful for producing
    time-series rows from wide SNMP/telemetry records.

    Example::

        input:
          {
            "_metrics": {"ifInOctets": 1000, "ifOutOctets": 2000},
            "_labels":  {"ifIndex": "1", "ifDescr": "lo"},
            "_polled_at": "2026-04-09T10:00:00Z"
          }

        config:
          type: melt
          value_field: _metrics
          label_fields: [_labels]

        output (2 records):
          {"ifIndex": "1", "ifDescr": "lo", "metric_name": "ifInOctets",  "metric_value": 1000,  "_polled_at": "..."}
          {"ifIndex": "1", "ifDescr": "lo", "metric_name": "ifOutOctets", "metric_value": 2000,  "_polled_at": "..."}

    Config keys:
        value_field       (str, required)           Field containing the dict to melt.
        label_fields      (list[str], default [])   Dict fields to unnest as label columns.
                                                    Each must be a dict; its keys are hoisted
                                                    into every output record.
        metric_name_col   (str, default "metric_name")   Column name for the key.
        metric_value_col  (str, default "metric_value")  Column name for the value.
        drop_source       (bool, default True)       Remove value_field and label_fields
                                                     from output records.
        include_only      (list[str], default [])    If set, only melt these keys from
                                                     value_field (others are dropped).
        exclude           (list[str], default [])    Keys from value_field to skip.
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        if not config.get("value_field"):
            raise TransformError("melt: 'value_field' is required")
        self.value_field: str = config["value_field"]
        self.label_fields: list[str] = list(config.get("label_fields") or [])
        self.metric_name_col: str = config.get("metric_name_col", "metric_name")
        self.metric_value_col: str = config.get("metric_value_col", "metric_value")
        self.drop_source: bool = bool(config.get("drop_source", True))
        self.include_only: set[str] = set(config.get("include_only") or [])
        self.exclude: set[str] = set(config.get("exclude") or [])

    def apply(self, records: list[dict]) -> list[dict]:
        value_field = self.value_field
        label_fields = tuple(self.label_fields)
        m_name = self.metric_name_col
        m_val = self.metric_value_col
        drop_source = self.drop_source
        include_only = self.include_only
        exclude = self.exclude

        result: list[dict] = []
        append = result.append

        if not include_only and not exclude:
            for record in records:
                value_dict = record.get(value_field)
                if type(value_dict) is not dict and not isinstance(value_dict, dict):
                    append(record)
                    continue
                base = dict(record)
                if drop_source:
                    base.pop(value_field, None)
                if label_fields:
                    for lf in label_fields:
                        label_dict = base.pop(lf, None) if drop_source else record.get(lf)
                        if type(label_dict) is dict or isinstance(label_dict, dict):
                            base.update(label_dict)
                for key, val in value_dict.items():
                    append({**base, m_name: key, m_val: val})
            return result

        if include_only and not exclude:
            for record in records:
                value_dict = record.get(value_field)
                if type(value_dict) is not dict and not isinstance(value_dict, dict):
                    append(record)
                    continue
                base = dict(record)
                if drop_source:
                    base.pop(value_field, None)
                if label_fields:
                    for lf in label_fields:
                        label_dict = base.pop(lf, None) if drop_source else record.get(lf)
                        if type(label_dict) is dict or isinstance(label_dict, dict):
                            base.update(label_dict)
                for key, val in value_dict.items():
                    if key in include_only:
                        append({**base, m_name: key, m_val: val})
            return result

        if exclude and not include_only:
            for record in records:
                value_dict = record.get(value_field)
                if type(value_dict) is not dict and not isinstance(value_dict, dict):
                    append(record)
                    continue
                base = dict(record)
                if drop_source:
                    base.pop(value_field, None)
                if label_fields:
                    for lf in label_fields:
                        label_dict = base.pop(lf, None) if drop_source else record.get(lf)
                        if type(label_dict) is dict or isinstance(label_dict, dict):
                            base.update(label_dict)
                for key, val in value_dict.items():
                    if key not in exclude:
                        append({**base, m_name: key, m_val: val})
            return result

        # Both include_only and exclude set
        allowed = include_only - exclude
        for record in records:
            value_dict = record.get(value_field)
            if type(value_dict) is not dict and not isinstance(value_dict, dict):
                append(record)
                continue
            base = dict(record)
            if drop_source:
                base.pop(value_field, None)
            if label_fields:
                for lf in label_fields:
                    label_dict = base.pop(lf, None) if drop_source else record.get(lf)
                    if type(label_dict) is dict or isinstance(label_dict, dict):
                        base.update(label_dict)
            for key, val in value_dict.items():
                if key in allowed:
                    append({**base, m_name: key, m_val: val})
        return result
