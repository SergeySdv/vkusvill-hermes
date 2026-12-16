import copy
import json
from importlib.resources import files

import pytest

from vv.errors import VVError
from vv.mcp_provider import require_schema


def test_cart_snapshot_matches_reviewed_100_item_limit():
    snapshot = json.loads(files("vv").joinpath("schemas.json").read_text())[
        "vkusvill_cart_link_create"
    ]
    assert snapshot["properties"]["products"]["maxItems"] == 100
    advertised = copy.deepcopy(snapshot)
    advertised["properties"]["products"]["description"] = "Массив объектов товаров"
    require_schema(advertised, snapshot)
    advertised["properties"]["products"]["maxItems"] = 101
    with pytest.raises(VVError):
        require_schema(advertised, snapshot)
