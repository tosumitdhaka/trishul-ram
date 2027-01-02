"""Compatibility regression tests: existing sort order, not a new null policy."""

from copy import deepcopy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tram.api.routers import health
from tram.core.exceptions import TransformError
from tram.transforms.sort import SortTransform


@pytest.mark.parametrize(
    "options,expected", [({}, "bdceaf"), ({"reverse": True}, "afcebd")], ids=["default-asc", "desc"]
)
def test_null_missing_and_ties(options, expected):
    rows = [
        {"id": "a", "key": 3},
        {"id": "b", "key": None},
        {"id": "c", "key": 1},
        {"id": "d"},
        {"id": "e", "key": 1},
        {"id": "f", "key": 3},
    ]
    before = deepcopy(rows)
    actual = SortTransform({"fields": ["key"], **options}).apply(rows)
    assert [r["id"] for r in actual] == list(expected)
    assert rows == before
    assert actual is not rows
    assert ("key" in actual[expected.index("d")]) is False


@pytest.mark.parametrize(
    "reverse,expected", [(False, "cidhbfage"), (True, "eagbfhdci")], ids=["asc", "desc"]
)
def test_secondary_keys_and_full_key_ties(reverse, expected):
    rows = [
        {"id": "a", "group": "ops", "rank": None},
        {"id": "b", "group": "dev", "rank": 2},
        {"id": "c", "group": None, "rank": 1},
        {"id": "d", "rank": 2},
        {"id": "e", "group": "ops", "rank": 2},
        {"id": "f", "group": "dev", "rank": 2},
        {"id": "g", "group": "ops"},
        {"id": "h", "group": "dev", "rank": 1},
        {"id": "i", "rank": 1},
    ]
    before = deepcopy(rows)
    actual = SortTransform({"fields": ["group", "rank"], "reverse": reverse}).apply(rows)
    assert [r["id"] for r in actual] == list(expected)
    assert rows == before


def test_sort_does_not_mutate_ordinary_records():
    rows = [{"id": "a", "key": 2, "nested": [False, None]}, {"id": "b", "key": None}]
    before = deepcopy(rows)
    result = SortTransform({"fields": ["key"]}).apply(rows)
    assert result == [before[1], before[0]]
    assert rows == before
    assert result is not rows


@pytest.mark.parametrize("reverse", [False, True], ids=["asc", "desc"])
def test_incomparable_non_null_values_still_raise(reverse):
    rows = [{"key": 7}, {"key": "red"}, {"key": None}]
    before = deepcopy(rows)
    with pytest.raises(TransformError, match="^sort: incomparable values"):
        SortTransform({"fields": ["key"], "reverse": reverse}).apply(rows)
    assert rows == before


def test_public_plugin_metadata_matches_existing_order():
    app = FastAPI()
    app.include_router(health.router)
    with TestClient(app) as client:
        resp = client.get("/api/plugins")
    assert resp.status_code == 200
    detail = next(x for x in resp.json()["details"]["transforms"] if x["name"] == "sort")
    text = detail["description"]
    assert "missing field is treated the same as JSON null" in text
    assert (
        "before non-null values in ascending order (the default) and after them in descending order"
        in text
    )
    assert "Fields are compared in the order listed, all in the same direction." in text
    assert "Rows whose full sort keys compare equal retain their input order." in text
    assert "regardless of direction" not in text
    assert detail["required_fields"] == ["fields"]
    assert detail["common_optional_fields"] == ["reverse"]
    assert [(field["name"], field["default"]) for field in detail["fields"]] == [
        ("fields", None),
        ("reverse", False),
    ]
