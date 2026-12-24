"""Pure core of CHARTS tag generation.

`build_chart` turns one chart's placements for one song into the `Chart`
object the tag schema stores; `merge_charts` applies replace-per-chart
semantics against a track's existing tag. Both are side-effect free.
`RunReport` accumulates one run's outcome buckets.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .charts import Chart, ChartList
from .lookup import Placement
from .scoring import compute


def one_per_edition(
    axes: list[str], placements: list[Placement]
) -> tuple[list[Placement], bool]:
    """Keep the best placement of each edition, sorted by the axes' values.

    A mistaken merge can give one song two positions in one edition. The tag
    holds one, so the lowest is kept. The flag reports whether any edition held
    two different positions; the same position twice counts once and is not
    flagged.
    """
    best: dict[tuple[int, ...], Placement] = {}
    clash = False
    for p in placements:
        key = tuple(p.axes[axis] for axis in axes)
        held = best.get(key)
        if held is None:
            best[key] = p
            continue
        if held.position != p.position:
            clash = True
        if p.position < held.position:
            best[key] = p
    return [best[key] for key in sorted(best)], clash


def build_chart(name: str, axes: list[str], placements: list[Placement]) -> Chart:
    """Build the tag's chart object for one song's placements in one chart.

    `axes` is non-empty; the `hitlists` config validation guarantees it for
    every configured chart. `positions` nests by the chart's configured axis
    order with string keys (matching what JSON round-tripping produces) and
    integer leaf positions. The caller passes at most one placement per
    edition, through `one_per_edition`: the reader does not guarantee it once
    songs are merged, so nesting can collide if the caller skips it.
    """
    result = compute(name, placements)
    positions: dict = {}
    for p in placements:
        node = positions
        for axis in axes[:-1]:
            node = node.setdefault(str(p.axes[axis]), {})
        node[str(p.axes[axes[-1]])] = p.position
    chart = Chart(name)
    chart.chart_type = list(axes)
    chart.positions = positions
    chart.score = result.score
    chart.highest = result.highest
    return chart


def merge_charts(existing: ChartList, generated: list[Chart]) -> ChartList:
    """Merge generated charts into a track's existing chart list.

    Replace-per-chart: a generated chart replaces its namesake wholesale.
    `existing` is a `ChartList`, which never holds two charts with the same
    name (enforced at parse); `generated` may still carry duplicates from a
    buggy caller, and the append step collapses them to the last. Every other
    existing chart survives unchanged -- both charts the dataset does not know
    and charts where this song simply had no match. Charts new to the tag are
    appended in the given order.
    """
    by_name = {chart.name: chart for chart in generated}
    merged = ChartList(by_name.pop(chart.name, chart) for chart in existing)
    merged.extend(
        by_name.pop(chart.name) for chart in generated if chart.name in by_name
    )
    return merged


@dataclass
class RunReport:
    """Outcome buckets of one chartsgen run, and their printable form."""

    total: int = 0
    generated: int = 0
    unchanged: int = 0
    unmatched: list[str] = field(default_factory=list)
    ambiguous: list[tuple[str, list[str]]] = field(default_factory=list)
    unnormalizable: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    unwritable: list[str] = field(default_factory=list)
    unparseable_tags: list[str] = field(default_factory=list)
    shortened: int = 0
    relink: list[tuple[str, list[str]]] = field(default_factory=list)
    conflicts: list[tuple[str, str]] = field(default_factory=list)
    clashes: list[tuple[str, list[str]]] = field(default_factory=list)

    def lines(self) -> list[str]:
        out = [f"Generated charts for {self.generated} of {self.total} tracks."]
        if self.unchanged:
            out.append(f"Already up to date, not rewritten: {self.unchanged}.")
        if self.shortened:
            out.append(f"Matched without a version suffix: {self.shortened}.")

        def bucket(header: str, entries: list[str]) -> None:
            if entries:
                out.append(header)
                out.extend(f"  {entry}" for entry in entries)

        bucket("Unmatched tracks:", self.unmatched)
        bucket(
            "Ambiguous tracks (no data generated for the listed charts):",
            [f"{track} [{', '.join(charts)}]" for track, charts in self.ambiguous],
        )
        bucket(
            "Tracks whose catalog song has a link to re-link; the listed charts "
            "were left alone (see beet chartscatalog check):",
            [f"{track} [{', '.join(charts)}]" for track, charts in self.relink],
        )
        bucket(
            "Tracks whose title and shortened title are different catalog songs "
            "(beet chartscatalog merge joins them):",
            [f"{track} [{detail}]" for track, detail in self.conflicts],
        )
        bucket(
            "Tracks with two positions in one edition (the better one was kept):",
            [f"{track} [{', '.join(charts)}]" for track, charts in self.clashes],
        )
        bucket(
            "Tracks whose artist/title normalize to nothing:",
            self.unnormalizable,
        )
        bucket("Unreadable files:", self.unreadable)
        bucket("Files that could not be written:", self.unwritable)
        bucket("Existing CHARTS tags that did not parse:", self.unparseable_tags)
        return out
