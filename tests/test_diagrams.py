import itertools
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import matplotlib.pyplot as plt
import pytest

from telegram_bot.services.diagram_data_extractor import DiagramDataExtractor
from telegram_bot.services.diagram_service import DiagramService
from telegram_bot.services.python_diagram_generator import (
    PythonDiagramGenerator,
    _lay_out_tree,
)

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


@pytest.mark.parametrize(
    "kind,answer",
    [
        ("flowchart", {"nodes": [], "title": "Overview"}),
        ("relationship", {"entities": "API", "relationships": []}),
        ("timeline", {"events": [], "title": "Overview"}),
        ("hierarchy", {"error": "No hierarchy was discussed"}),
        ("hierarchy", {"error": {"message": "No hierarchy was discussed"}}),
        ("chart", {"data": {"AWS": "1.2 million", "GCP": 800}, "chart_type": "pie"}),
        ("chart", ["Latency", 1]),
    ],
)
@pytest.mark.asyncio
async def test_answers_without_data_are_not_drawn(kind, answer):
    assert await _draw(kind, json.dumps(answer)) is None


@pytest.mark.asyncio
async def test_quoted_numbers_keep_their_values():
    model = MagicMock()
    answer = {"data": {"A": "1,200", "B": "20", "C": "$4.5", "D": "45 %", "E": 7}}
    model.generate_text = AsyncMock(return_value=json.dumps(answer))
    data, _ = await DiagramDataExtractor(model).extract_chart_data("text")
    assert data == {"A": 1200, "B": 20, "C": 4.5, "D": 45, "E": 7}


@pytest.mark.parametrize(
    "kind,answer",
    [
        (
            "flowchart",
            {"nodes": [{"id": 1}, {"id": 2, "label": 2}], "edges": [[1, 2], [1, 9]]},
        ),
        ("relationship", {"entities": [1], "relationships": [[1, "unlisted"]]}),
        ("hierarchy", {"Costs $10 to $20": ["$\\bad{"]}),
    ],
)
@pytest.mark.asyncio
async def test_unusual_labels_are_drawn(kind, answer):
    path = await _draw(kind, json.dumps(answer))
    assert path
    os.remove(path)


@pytest.mark.asyncio
async def test_large_tree_labels_do_not_overlap():
    tree = {
        f"Group {i} with a long descriptive name": [
            f"Item {j} with a very long name that needs two lines" for j in range(6)
        ]
        for i in range(12)
    }
    boxes = []

    def measure(fig):
        fig.tight_layout()
        fig.canvas.draw()
        renderer = fig.canvas.get_renderer()
        boxes.extend(
            text.get_bbox_patch().get_window_extent(renderer)
            for text in fig.axes[0].texts
        )
        return "path"

    generator = PythonDiagramGenerator()
    with patch.object(generator, "_save", measure):
        await generator.create_hierarchy_diagram(tree)
    assert len(boxes) == 12 * 7
    assert not any(a.overlaps(b) for a, b in itertools.combinations(boxes, 2))


@pytest.mark.asyncio
async def test_failed_image_leaves_no_file_or_figure(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    with patch.object(plt, "savefig", side_effect=ValueError):
        assert await _draw("chart", json.dumps(VALID["chart"])) is None
    assert list(tmp_path.iterdir()) == []
    assert plt.get_fignums() == []


def test_tree_keeps_every_branch_and_repeated_names():
    labels, edges, positions = _lay_out_tree({"A": {"B": ["x", "y"]}, "C": ["x"]})
    assert labels == ["A", "B", "x", "y", "C", "x"]
    assert sorted(edges) == [(0, 1), (1, 2), (1, 3), (4, 5)]
    assert positions == [(0, 0.5), (1, 0.5), (2, 0), (2, 1), (0, 2), (1, 2)]
