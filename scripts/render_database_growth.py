"""Render the SQLite and PostgreSQL growth SVGs from documented snapshot measurements."""

from __future__ import annotations

import json
import math
from html import escape
from pathlib import Path


def split_sqlite(chart: dict) -> list[dict]:
    """Split SQLite snapshots into groups of ten measured points."""
    snapshots = chart["snapshots"]
    measured = [point for point in snapshots if point.get("size_basis") != "estimate"]
    scale_maxima = {
        key: max(point[key] for point in snapshots)
        for key in ("size_mib", "references", "landmarks")
    }
    groups = []
    for offset in range(0, len(measured), 10):
        labels = {point["label"] for point in measured[offset : offset + 10]}
        context_label = None
        if offset:
            previous_label = measured[offset - 1]["label"]
            if any(change["after"] == previous_label for change in chart.get("schema_changes", [])):
                context_label = previous_label
                labels.add(previous_label)
        points = [
            point
            for point in snapshots
            if point["label"] in labels or point.get("estimated_from") in labels
        ]
        included = {point["label"] for point in points}
        first = snapshots.index(points[0])
        initial_schema = chart["initial_schema"]
        changes = {change["after"]: change for change in chart.get("schema_changes", [])}
        for point in snapshots[:first]:
            if point["label"] in changes:
                initial_schema = changes[point["label"]]["label"]
        details = ["Occupied pages"]
        if any(point.get("size_basis") == "estimate" for point in points):
            details.append("E = estimated")
        if any(point.get("size_basis") == "file" for point in points):
            details.append("snapshot 5 is file size")
        details.append("excludes WAL")
        if context_label is not None:
            details.append(f"snapshot {context_label} repeated for pre-migration context")
        group = {
            **chart,
            "title": f"{chart['title']} - snapshots {offset + 1}-{offset + 10}",
            "subtitle": "; ".join(details),
            "output": chart["output"]
            if not offset
            else f"sqlite-db-growth-{offset + 1}-{offset + 10}.svg",
            "initial_schema": initial_schema,
            "snapshots": points,
            "scale_maxima": scale_maxima,
            "schema_changes": [
                change
                for change in chart.get("schema_changes", [])
                if change["after"] in included and change["after"] != points[-1]["label"]
            ],
            "comparisons": [
                item for item in chart.get("comparisons", []) if item["point"] in labels
            ],
            "estimates": [item for item in chart.get("estimates", []) if item["point"] in labels],
        }
        groups.append(group)
    return groups


def render(chart: dict) -> str:
    """Render a labeled multi-scale chart without inferring unmeasured data."""
    snapshots = chart["snapshots"]
    comparisons = chart.get("comparisons", [])
    estimates = chart.get("estimates", [])
    colors = ("#1769aa", "#1b6d38", "#b65c00")
    series = (
        ("size_mib", "MiB", chart["size_label"]),
        ("references", "References", "Stored references"),
        ("landmarks", "Landmarks", "Stored landmarks (M)"),
    )
    below_chart = bool(comparisons or estimates)
    top = 120
    if below_chart:
        bottom = 600
        legend_top = 710
        legend_height = 24 + len(snapshots) * 22
        comparison_height = 42 + len(comparisons) * 42 + 16 + 24 + len(estimates) * 42 + 17
        height = legend_top + max(legend_height, comparison_height) + 35
        graph_right = 1250
        x_span = 860
    else:
        height = max(480, 200 + len(snapshots) * 100)
        bottom = height - 90
        if "scale_maxima" in chart:
            bottom = 600
            height = max(height, bottom + 90)
        graph_right = 850
        x_span = 480
    xs = [340 + index * x_span / max(1, len(snapshots) - 1) for index in range(len(snapshots))]
    description = "; ".join(
        f"{point['label']}: {point['size_mib']:,.2f} MiB, "
        f"{point['references']:,} stored references, {point['landmarks']:,} landmarks."
        for point in snapshots
    )
    description += (
        " Landmark labels are rounded to the nearest ten thousand; exact values are in this "
        "description and the point tooltips."
    )
    changes = chart.get("schema_changes", [])
    if changes:
        description += (
            " Dashed vertical lines mark schema changes between snapshots, not exact times: "
            + "; ".join(f"{change['label']} after snapshot {change['after']}" for change in changes)
            + "."
        )
    if comparisons:
        description += (
            " Separately measured before-and-after comparisons use different scopes and "
            "include offline experiments; do not compare them with one another: "
            + "; ".join(
                f"{item['label']}: {item['before_mib']:,.2f} to {item['after_mib']:,.2f} MiB"
                for item in comparisons
            )
            + "."
        )
    if estimates:
        description += (
            " Estimated savings are illustrative, not measurements: "
            + "; ".join(
                f"{item['label']}: approximately {round(item['saved_mib'], -2):,.0f} MiB"
                for item in estimates
            )
            + "."
        )
    if any(point.get("size_basis") == "estimate" for point in snapshots):
        description += (
            " Hollow dashed markers and dashed lines denote estimated database sizes "
            "for the same references and landmarks, not measured snapshots."
        )
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="1300" height="{height}" '
        f'viewBox="0 0 1300 {height}" role="img" aria-labelledby="title description">',
        f'<title id="title">{escape(chart["title"])}</title>',
        f'<desc id="description">{escape(description)}</desc>',
        f'<rect width="1300" height="{height}" fill="#ffffff"/>',
        '<g font-family="sans-serif" fill="#222222">',
        f'<text x="650" y="32" font-size="23" font-weight="bold" text-anchor="middle">'
        f"{escape(chart['title'])}</text>",
        f'<text x="650" y="58" font-size="14" text-anchor="middle">'
        f"{escape(chart['subtitle'])}</text>",
        '<text x="650" y="82" font-size="13" text-anchor="middle">'
        "Each series has its own vertical scale"
        + ("; shared across SQLite groups" if "scale_maxima" in chart else "")
        + "; snapshots are not a capacity forecast</text>",
    ]
    for fraction in (0, 0.5, 1):
        y = bottom - fraction * (bottom - top)
        lines.append(f'<path d="M300 {y}H{graph_right}" stroke="#dddddd"/>')
    if initial_schema := chart.get("initial_schema"):
        lines.append(
            f'<text x="{xs[0]:.2f}" y="{top - 8}" fill="#555555" font-size="12" '
            f'text-anchor="middle">{escape(initial_schema)}</text>'
        )
    for change in changes:
        index = next(
            i for i, point in enumerate(snapshots[:-1]) if point["label"] == change["after"]
        )
        x = (xs[index] + xs[index + 1]) / 2
        lines.append(
            f'<path class="schema-change" d="M{x:.2f} {top}V{bottom}" '
            f'stroke="#777777" stroke-width="1" stroke-dasharray="4 5">'
            f"<title>{escape(change['label'])}: between snapshots "
            f"{escape(snapshots[index]['label'])} and {escape(snapshots[index + 1]['label'])}"
            "</title></path>"
        )
        lines.append(
            f'<text x="{x:.2f}" y="{top - change.get("label_offset", 8)}" '
            f'fill="#555555" font-size="12" '
            f'text-anchor="middle">{escape(change["label"])}</text>'
        )
    for index, ((key, unit, label), color) in enumerate(zip(series, colors, strict=True)):
        maximum = chart.get("scale_maxima", {}).get(key, max(point[key] for point in snapshots))
        quantum = 10 ** math.floor(math.log10(maximum))
        ceiling = math.ceil(maximum / quantum) * quantum
        if key == "size_mib":
            size_ceiling = ceiling
        axis_x = (55, 145, 245)[index]
        lines.append(
            f'<text x="{axis_x}" y="106" fill="{color}" font-size="13" '
            f'text-anchor="middle">{unit}</text>'
        )
        for fraction in (0, 0.5, 1):
            y = bottom - fraction * (bottom - top)
            value = (
                f"{ceiling * fraction / 1_000_000:,.2f}".rstrip("0").rstrip(".") + "M"
                if key == "landmarks"
                else f"{ceiling * fraction:,.0f}"
            )
            lines.append(
                f'<text x="{axis_x}" y="{y + 4}" fill="{color}" font-size="12" '
                f'text-anchor="middle">{value}</text>'
            )
        points = [
            (x, bottom - point[key] / ceiling * (bottom - top))
            for x, point in zip(xs, snapshots, strict=True)
        ]
        for number in range(1, len(points)):
            (x1, y1), (x2, y2) = points[number - 1], points[number]
            different_basis = key == "size_mib" and any(
                point.get("size_basis") in {"file", "estimate"}
                for point in snapshots[number - 1 : number + 1]
            )
            dash = ' stroke-dasharray="6 4"' if different_basis else ""
            lines.append(
                f'<path d="M{x1:.2f} {y1:.2f}L{x2:.2f} {y2:.2f}" fill="none" '
                f'stroke="{color}" stroke-width="3"{dash}/>'
            )
        for (x, y), point in zip(points, snapshots, strict=True):
            basis = point.get("size_basis") if key == "size_mib" else None
            fill = "#ffffff" if basis in {"file", "estimate"} else color
            dash = ' stroke-dasharray="2 2"' if basis == "estimate" else ""
            point_label = f"{point['label']}: {point[key]:,}"
            if basis == "estimate":
                point_label += " (estimated)"
            lines.append(
                f'<circle cx="{x:.2f}" cy="{y:.2f}" r="5" fill="{fill}" '
                f'stroke="{color}" stroke-width="2"{dash}>'
                f"<title>{escape(point_label)}</title></circle>"
            )
        legend_y = legend_top if below_chart else 120 + index * (50 + len(snapshots) * 22)
        legend_x = (300, 490, 670)[index] if below_chart else 890
        lines.append(
            f'<text x="{legend_x}" y="{legend_y}" fill="{color}" font-size="15" '
            f'font-weight="bold">{escape(label)}</text>'
        )
        for number, point in enumerate(snapshots):
            value = f"{point[key]:,.2f}" if key == "size_mib" else f"{point[key]:,}"
            if key == "landmarks":
                approximate = "~" if point[key] % 10_000 else ""
                value = f"{approximate}{point[key] / 1_000_000:,.2f}".rstrip("0").rstrip(".") + "M"
            if key == "size_mib" and point.get("size_basis") == "file":
                value += " (file)"
            if key == "size_mib" and point.get("size_basis") == "estimate":
                value += " (estimated)"
            lines.append(
                f'<text x="{legend_x}" y="{legend_y + 24 + number * 22}" font-size="14">'
                f"{escape(point['label'])}: {value}</text>"
            )
    if any(point.get("size_basis") == "estimate" for point in snapshots):
        for x, point in zip(xs, snapshots, strict=True):
            if point.get("size_basis") != "estimate":
                continue
            y = bottom - point["size_mib"] / size_ceiling * (bottom - top)
            lines.append(
                f'<path class="estimated-size" d="M{x:.2f} {y - 9:.2f}'
                f'L{x + 9:.2f} {y:.2f}L{x:.2f} {y + 9:.2f}L{x - 9:.2f} {y:.2f}Z" '
                f'fill="none" stroke="{colors[0]}" stroke-width="2" stroke-dasharray="3 2">'
                f"<title>{escape(point['label'])}: estimated size</title></path>"
            )
    y = legend_top if below_chart else 0
    if comparisons:
        lines.append(
            f'<text x="890" y="{y}" font-size="15" font-weight="bold">'
            "Measured before / after</text>"
        )
        lines.append(
            f'<text x="890" y="{y + 18}" font-size="12">'
            "Different scopes; offline tests are not production savings</text>"
        )
        for index, item in enumerate(comparisons):
            entry_y = y + 42 + index * 42
            change = (item["after_mib"] / item["before_mib"] - 1) * 100
            lines.append(
                f'<g class="storage-comparison"><title>{escape(item["source"])}</title>'
                f'<text x="890" y="{entry_y}" font-size="13">'
                f"{escape(item['label'])}</text>"
                f'<text x="890" y="{entry_y + 17}" font-size="13">'
                f"{item['before_mib']:,.2f} to {item['after_mib']:,.2f} MiB "
                f"({change:+.1f}%)</text></g>"
            )
        y += 42 + len(comparisons) * 42 + 16
    if estimates:
        lines.append(
            f'<text x="890" y="{y}" font-size="15" font-weight="bold">'
            "Estimated savings (not measured)</text>"
        )
        for index, item in enumerate(estimates):
            point = next(point for point in snapshots if point["label"] == item["point"])
            percent = item["saved_mib"] / point["size_mib"] * 100
            entry_y = y + 24 + index * 42
            lines.append(
                f'<g class="storage-estimate"><title>{escape(item["source"])}</title>'
                f'<text x="890" y="{entry_y}" font-size="13">'
                f"{escape(item['label'])}</text>"
                f'<text x="890" y="{entry_y + 17}" font-size="13">'
                f"~{round(item['saved_mib'], -2):,.0f} MiB (~{percent:.0f}% of point)</text></g>"
            )
    for x, point in zip(xs, snapshots, strict=True):
        lines.append(
            f'<text x="{x}" y="{bottom + 30}" text-anchor="middle" font-size="13">'
            f"{escape(point['label'])}</text>"
        )
    lines.extend(
        [
            f'<text x="575" y="{bottom + 65 if below_chart else height - 24}" '
            f'font-size="13" text-anchor="middle">'
            + (
                "E/B: estimated size on identical reference and landmark counts"
                if estimates
                else "Measured snapshots; reference counts include unpublished references"
            )
            + "</text>",
            "</g></svg>",
        ]
    )
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    docs = Path(__file__).resolve().parents[1] / "docs"
    charts = json.loads((docs / "database-growth.json").read_text())
    for chart in [*split_sqlite(charts["sqlite"]), charts["psql"]]:
        (docs / chart["output"]).write_text(render(chart))
