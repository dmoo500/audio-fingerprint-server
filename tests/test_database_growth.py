"""Published growth diagrams are reproducible from measured, attributed snapshots."""

import json
import math
import re
import runpy
from pathlib import Path
from xml.etree import ElementTree


def test_growth_diagrams_match_measurements() -> None:
    root = Path(__file__).resolve().parents[1]
    functions = runpy.run_path(str(root / "scripts" / "render_database_growth.py"))
    render = functions["render"]
    charts = json.loads((root / "docs" / "database-growth.json").read_text())
    assert set(charts) == {"sqlite", "psql"}
    for original in charts.values():
        measured_labels = [
            point["label"]
            for point in original["snapshots"]
            if point.get("size_basis") != "estimate"
        ]
        assert measured_labels == [str(index) for index in range(1, len(measured_labels) + 1)]
    for chart in [*functions["split_sqlite"](charts["sqlite"]), charts["psql"]]:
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


def test_sqlite_groups_keep_estimates_and_schema_context() -> None:
    root = Path(__file__).resolve().parents[1]
    split = runpy.run_path(str(root / "scripts" / "render_database_growth.py"))["split_sqlite"]
    chart = json.loads((root / "docs" / "database-growth.json").read_text())["sqlite"]
    first, second, third = split(chart)
    assert [point["label"] for point in first["snapshots"]][-3:] == ["10B", "10", "10E"]
    assert [point["label"] for point in second["snapshots"]] == [
        "11",
        "12",
        "13",
        "14",
        "15",
        "16",
        "17",
        "18",
        "19",
        "20",
    ]
    assert second["initial_schema"] == "Schema 12"
    assert [item["point"] for item in first["estimates"]] == ["7", "10"]
    assert [item["point"] for item in second["comparisons"]] == ["12", "14", "17", "19"]
    assert [point["label"] for point in third["snapshots"]] == ["20", "21"]
    assert third["snapshots"][0] == second["snapshots"][-1]
    assert third["initial_schema"] == "Schema 17"
    assert third["output"] == "sqlite-db-growth-21-30.svg"
    svg = ElementTree.fromstring(
        runpy.run_path(str(root / "scripts" / "render_database_growth.py"))["render"](third)
    )
    namespace = "{http://www.w3.org/2000/svg}"
    marker = svg.find(f".//{namespace}path[@class='schema-change']")
    assert marker is not None
    assert marker.find(f"{namespace}title").text == "Schema 18: between snapshots 20 and 21"


def test_equal_values_have_equal_heights_across_sqlite_groups() -> None:
    root = Path(__file__).resolve().parents[1]
    functions = runpy.run_path(str(root / "scripts" / "render_database_growth.py"))
    original = json.loads((root / "docs" / "database-growth.json").read_text())["sqlite"]
    point = {
        "size_mib": 100,
        "references": 50,
        "landmarks": 5_000_000,
        "source": "Controlled scale comparison",
    }
    snapshots = [{**point, "label": str(index)} for index in range(1, 12)]
    snapshots[1].update(size_mib=200, references=500, landmarks=50_000_000)
    chart = {
        **original,
        "snapshots": snapshots,
        "schema_changes": [],
        "estimates": [],
        "comparisons": [
            {
                "label": "Controlled comparison",
                "point": "2",
                "before_mib": 210,
                "after_mib": 200,
                "source": "Controlled scale comparison",
            }
        ],
    }
    groups = functions["split_sqlite"](chart)
    namespace = "{http://www.w3.org/2000/svg}"
    circles = [
        ElementTree.fromstring(functions["render"](group)).findall(f".//{namespace}circle")
        for group in groups
    ]
    for series in range(3):
        before = circles[0][series * len(groups[0]["snapshots"])]
        after = circles[1][series * len(groups[1]["snapshots"])]
        assert before.attrib["cy"] == after.attrib["cy"]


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


def test_before_after_comparisons_show_scope_and_measured_values() -> None:
    root = Path(__file__).resolve().parents[1]
    render = runpy.run_path(str(root / "scripts" / "render_database_growth.py"))["render"]
    chart = json.loads((root / "docs" / "database-growth.json").read_text())["sqlite"]
    svg = ElementTree.fromstring(render(chart))
    ns = "{http://www.w3.org/2000/svg}"
    comparisons = svg.findall(f".//{ns}g[@class='storage-comparison']")
    assert len(comparisons) == len(chart["comparisons"])
    for element, item in zip(comparisons, chart["comparisons"], strict=True):
        assert element.find(f"{ns}title").text == item["source"]
        labels = [text.text for text in element.findall(f"{ns}text")]
        assert labels[0] == item["label"]
        assert f"{item['before_mib']:,.2f} to {item['after_mib']:,.2f} MiB" in labels[1]
    production = next(item for item in chart["comparisons"] if item["point"] == "12")
    points = {point["label"]: point for point in chart["snapshots"]}
    before, after = points["11"], points["12"]
    assert (production["before_mib"], production["after_mib"]) == (
        before["size_mib"],
        after["size_mib"],
    )
    assert (before["references"], before["landmarks"]) == (after["references"], after["landmarks"])
    production = next(item for item in chart["comparisons"] if item["point"] == "19")
    before, after = points["18"], points["19"]
    assert (production["before_mib"], production["after_mib"]) == (
        before["size_mib"],
        after["size_mib"],
    )
    assert (before["references"], before["landmarks"]) == (after["references"], after["landmarks"])


def test_estimated_savings_are_separate_and_relative_to_their_snapshot() -> None:
    root = Path(__file__).resolve().parents[1]
    render = runpy.run_path(str(root / "scripts" / "render_database_growth.py"))["render"]
    chart = json.loads((root / "docs" / "database-growth.json").read_text())["sqlite"]
    svg = ElementTree.fromstring(render(chart))
    ns = "{http://www.w3.org/2000/svg}"
    estimates = svg.findall(f".//{ns}g[@class='storage-estimate']")
    assert len(estimates) == len(chart["estimates"])
    for element, item in zip(estimates, chart["estimates"], strict=True):
        point = next(point for point in chart["snapshots"] if point["label"] == item["point"])
        percent = item["saved_mib"] / point["size_mib"] * 100
        assert element.find(f"{ns}title").text == item["source"]
        labels = [text.text for text in element.findall(f"{ns}text")]
        assert labels[0] == item["label"]
        assert f"~{percent:.0f}% of point" in labels[1]


def test_savings_estimates_follow_recorded_sample_inputs() -> None:
    root = Path(__file__).resolve().parents[1]
    chart = json.loads((root / "docs" / "database-growth.json").read_text())["sqlite"]
    estimates = {item["point"]: item["saved_mib"] for item in chart["estimates"]}
    snapshot = next(point for point in chart["snapshots"] if point["label"] == "7")
    landmark_ratio = snapshot["landmarks"] / 236_051_356
    dictionary_ratio = 17_659_127 / 16_885_292
    before = (5_633_048_576 + 5_327_413_248) * landmark_ratio
    after = (3_903_385_600 + 3_426_390_016) * landmark_ratio + (
        337_797_120 + 376_623_104
    ) * dictionary_ratio
    assert math.isclose(estimates["7"], (before - after) / 2**20, abs_tol=0.01)
    sample_rate = (387 - 288.46) / 387
    table_mib = 7_329.53515625 * 7_424 / 7_413
    remaining = table_mib * sample_rate * (7_424 - 870) / 7_424
    assert math.isclose(estimates["10"], remaining, abs_tol=0.01)


def test_estimated_points_keep_measured_counts_and_use_estimated_sizes() -> None:
    root = Path(__file__).resolve().parents[1]
    render = runpy.run_path(str(root / "scripts" / "render_database_growth.py"))["render"]
    chart = json.loads((root / "docs" / "database-growth.json").read_text())["sqlite"]
    points = {point["label"]: point for point in chart["snapshots"]}
    estimates = {item["point"]: item["saved_mib"] for item in chart["estimates"]}
    for label in ("7E", "10B", "10E"):
        point = points[label]
        measured = points[point["estimated_from"]]
        assert point["size_basis"] == "estimate"
        assert (point["references"], point["landmarks"]) == (
            measured["references"],
            measured["landmarks"],
        )
    assert math.isclose(points["7E"]["size_mib"], points["7"]["size_mib"] + estimates["7"])
    assert math.isclose(points["10E"]["size_mib"], points["10"]["size_mib"] - estimates["10"])
    total_saving = 7_329.53515625 * 7_424 / 7_413 * (387 - 288.46) / 387
    already_saved = total_saving * 870 / 7_424
    assert math.isclose(
        points["10B"]["size_mib"], points["10"]["size_mib"] + already_saved, abs_tol=0.01
    )
    svg = ElementTree.fromstring(render(chart))
    ns = "{http://www.w3.org/2000/svg}"
    circles = svg.findall(f".//{ns}circle")
    outlines = svg.findall(f".//{ns}path[@class='estimated-size']")
    assert len(outlines) == 3
    for label in ("7E", "10B", "10E"):
        index = next(i for i, point in enumerate(chart["snapshots"]) if point["label"] == label)
        assert circles[index].get("stroke-dasharray") == "2 2"
        assert "estimated" in circles[index].find(f"{ns}title").text
        assert any(outline.find(f"{ns}title").text.startswith(label) for outline in outlines)


def test_sqlite_values_are_below_the_chart() -> None:
    root = Path(__file__).resolve().parents[1]
    render = runpy.run_path(str(root / "scripts" / "render_database_growth.py"))["render"]
    chart = json.loads((root / "docs" / "database-growth.json").read_text())["sqlite"]
    svg = ElementTree.fromstring(render(chart))
    ns = "{http://www.w3.org/2000/svg}"
    marker = svg.find(f".//{ns}path[@class='schema-change']")
    bottom = int(marker.attrib["d"].split("V")[1])
    headings = {text.text: text for text in svg.findall(f".//{ns}text")}
    for label in (chart["size_label"], "Stored references", "Stored landmarks (M)"):
        assert float(headings[label].attrib["y"]) > bottom


def test_landmark_labels_are_compact_but_exact_counts_remain_accessible() -> None:
    root = Path(__file__).resolve().parents[1]
    render = runpy.run_path(str(root / "scripts" / "render_database_growth.py"))["render"]
    charts = json.loads((root / "docs" / "database-growth.json").read_text())
    ns = "{http://www.w3.org/2000/svg}"
    for chart in charts.values():
        svg = ElementTree.fromstring(render(chart))
        labels = [text.text for text in svg.findall(f".//{ns}text")]
        circles = svg.findall(f".//{ns}circle")
        for index, point in enumerate(chart["snapshots"]):
            approximate = "~" if point["landmarks"] % 10_000 else ""
            value = f"{point['landmarks'] / 1_000_000:,.2f}".rstrip("0").rstrip(".")
            assert f"{point['label']}: {approximate}{value}M" in labels
            assert circles[2 * len(chart["snapshots"]) + index].find(f"{ns}title").text == (
                f"{point['label']}: {point['landmarks']:,}"
            )
