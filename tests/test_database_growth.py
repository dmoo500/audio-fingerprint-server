"""Published growth diagrams are reproducible from measured, attributed snapshots."""

import json
import re
import runpy
from pathlib import Path
from xml.etree import ElementTree


def test_growth_diagrams_match_measurements() -> None:
    root = Path(__file__).resolve().parents[1]
    render = runpy.run_path(str(root / "scripts" / "render_database_growth.py"))["render"]
    charts = json.loads((root / "docs" / "database-growth.json").read_text())
    assert set(charts) == {"sqlite", "psql"}
    for chart in charts.values():
        assert [point["label"] for point in chart["snapshots"]] == [
            str(index) for index in range(1, len(chart["snapshots"]) + 1)
        ]
        generated = render(chart)
        assert not re.search(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{2}:\d{2}", generated)
        assert (root / "docs" / chart["output"]).read_text() == generated
        svg = ElementTree.fromstring(generated)
        assert svg.find("{http://www.w3.org/2000/svg}title").text == chart["title"]
        assert len(svg.findall(".//{http://www.w3.org/2000/svg}circle")) == (
            3 * len(chart["snapshots"])
        )
        for point in chart["snapshots"]:
            assert point["size_mib"] > 0 and point["landmarks"] > 0
            assert point["references"] > 0 and point["source"]


def test_schema_markers_identify_snapshot_intervals() -> None:
    root = Path(__file__).resolve().parents[1]
    render = runpy.run_path(str(root / "scripts" / "render_database_growth.py"))["render"]
    charts = json.loads((root / "docs" / "database-growth.json").read_text())
    svg = ElementTree.fromstring(render(charts["sqlite"]))
    ns = "{http://www.w3.org/2000/svg}"
    markers = svg.findall(f".//{ns}path[@class='schema-change']")
    snapshots = charts["sqlite"]["snapshots"]
    changes = charts["sqlite"]["schema_changes"]
    circles = svg.findall(f".//{ns}circle")
    assert len(markers) == len(changes)
    for marker, change in zip(markers, changes, strict=True):
        index = next(i for i, point in enumerate(snapshots) if point["label"] == change["after"])
        match = re.fullmatch(r"M([\d.]+) \d+V\d+", marker.attrib["d"])
        assert match is not None
        x = float(match.group(1))
        left, right = (float(circles[i].attrib["cx"]) for i in (index, index + 1))
        assert abs(x - (left + right) / 2) < 0.01
        assert marker.find(f"{ns}title").text == (
            f"{change['label']}: between snapshots "
            f"{snapshots[index]['label']} and {snapshots[index + 1]['label']}"
        )
    assert "not exact times" in svg.find(f"{ns}desc").text
    postgres = ElementTree.fromstring(render(charts["psql"]))
    assert not postgres.findall(f".//{ns}path[@class='schema-change']")
