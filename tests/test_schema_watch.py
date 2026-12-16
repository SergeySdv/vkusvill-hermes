import json
from importlib.resources import files

import pytest
from jsonschema import Draft202012Validator

from vv import schema_watch

SNAPSHOT = json.loads(files("vv").joinpath("schemas.json").read_text())


def test_contracts():
    cart = Draft202012Validator(SNAPSHOT["vkusvill_cart_link_create"])
    for count in (0, 1, 100, 101):
        assert cart.is_valid({"products": [{"id": 1, "q": 1}] * count}) == (1 <= count <= 100)
    for incomplete in ({"id": 1}, {"q": 1}):
        assert not cart.is_valid({"products": [incomplete]})
    recipes = SNAPSHOT["vkusvill_recipes"]
    assert Draft202012Validator(recipes).is_valid({})
    assert all("default" in field for field in recipes["properties"].values())
    search = SNAPSHOT["vkusvill_products_search"]
    assert Draft202012Validator(search).is_valid(
        {"q": "tea", "mode": "custom", "fields": ["available_quantity"]}
    )


def test_report():
    tools = [
        {"name": "a", "inputSchema": {"enum": ["red"], "title": "T"}},
        {"name": "b", "inputSchema": {}},
    ]
    assert schema_watch.compare({"a": {"enum": ["blue"]}, "c": {}}, tools) == {
        "count": 2,
        "added": ["b"],
        "missing": ["c"],
        "blocked": {"a": ["$.enum"]},
    }
    with pytest.raises(ValueError):
        schema_watch.compare({}, tools + tools)


@pytest.mark.parametrize("status", [0, 1, 2])
def test_exit(monkeypatch, status, capsys):
    async def discover():
        if status == 2:
            raise RuntimeError("private")
        return (
            [
                {"name": n, "inputSchema": dict(s, description="private")}
                for n, s in SNAPSHOT.items()
            ]
            if not status
            else []
        )

    monkeypatch.setattr(schema_watch, "discover_public", discover)
    assert schema_watch.main() == status
    assert "private" not in capsys.readouterr().out
