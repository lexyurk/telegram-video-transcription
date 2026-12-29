import json
import os
from unittest.mock import AsyncMock, MagicMock

import matplotlib.pyplot as plt
import pytest

from telegram_bot.services.diagram_service import DiagramService
from telegram_bot.services.python_diagram_generator import _lay_out_tree

VALID = {
    "flowchart": {
        "nodes": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
        "edges": [["a", "b", "calls"]],
    },
    "relationship": {"entities": ["A", "B"], "relationships": [["A", "B", 3, "uses"]]},
    "timeline": {"events": [{"label": "A", "order": 1}, {"label": "B", "order": 2}]},
    "hierarchy": {"Root": {"A": ["x", "y"]}, "Other": ["x"]},
    "chart": {"data": {"A": 1, "B": 2}, "chart_type": "bar"},
}
EMPTY = {
    "flowchart": {"nodes": [], "edges": []},
    "relationship": {"entities": [], "relationships": []},
    "timeline": {"events": []},
    "hierarchy": {},
    "chart": {"data": {}, "chart_type": "bar"},
}


async def _draw(kind, answer):
    model = MagicMock()
    model.generate_text = AsyncMock(side_effect=[kind, answer])
    return await DiagramService(ai_model=model).create_diagram_from_transcript("text")


@pytest.mark.parametrize("kind", VALID)
@pytest.mark.asyncio
async def test_every_diagram_type_is_drawn(kind):
    path = await _draw(kind, f"```json\n{json.dumps(VALID[kind])}\n```")
    try:
        with open(path, "rb") as image:
            assert image.read(8) == b"\x89PNG\r\n\x1a\n"
    finally:
        os.remove(path)
    assert plt.get_fignums() == []


@pytest.mark.parametrize("kind", VALID)
@pytest.mark.asyncio
async def test_no_diagram_is_invented_when_extraction_fails(kind):
    assert await _draw(kind, "Sorry, I cannot do that.") is None
    assert await _draw(kind, json.dumps(EMPTY[kind])) is None
    assert plt.get_fignums() == []


def test_tree_keeps_every_branch_and_repeated_names():
    labels, edges, positions = _lay_out_tree({"A": {"B": ["x", "y"]}, "C": ["x"]})
    assert labels == ["A", "B", "x", "y", "C", "x"]
    assert sorted(edges) == [(0, 1), (1, 2), (1, 3), (4, 5)]
    assert positions == [(0, 0.5), (1, 0.5), (2, 0), (2, 1), (0, 2), (1, 2)]
