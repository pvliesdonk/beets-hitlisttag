"""What the CHARTS tags of a tagged library say about the song catalog.

An older tool tagged each track with its chart positions, so the positions
name the chart songs the track stands for, even where the spellings differ
too much for the lookup to match. A track whose tag holds a position that
``chartsgen`` would not write is a candidate for a catalog song. It is clear
when position and name both point at one raw song, and otherwise uncertain
for a stated reason.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping, Set
from dataclasses import dataclass

from .catalog import CatalogIndex, LiveChart
from .charts import ChartList
from .dataset import _id_sort_key
from .generate import one_per_edition
from .lookup import match_key, normalize
from .variants import (
    _DIFFERENT,
    _DIFFERENT_PAIRS,
    resolve,
    same_recording,
    shorter_titles,
    split_suffix,
)

# (axis values in the chart's configured order, position)
Position = tuple[tuple[int, ...], int]

_CLEAR = "clear"
_JOINING = frozenset("feat ft featuring and with vs x en the de".split())


@dataclass(frozen=True)
class Track:
    artist: str
    title: str
    tagged: dict[str, set[Position]]  # empty for an untagged track


@dataclass
class Candidate:
    artist: str
    title: str
    options: dict[str, list[str]]  # chart -> raw ids, for every chart naming one
    reason: str


@dataclass
class Scan:
    candidates: list[Candidate]
    tagged: int  # tracks with a tag
    matching: int  # tracks that already get every tagged position
    no_dataset: Counter[str]  # chart -> tagged tracks
    no_song: list[tuple[str, str]]  # (track, chart) naming no song at all
    unmatchable: list[str]  # tracks whose names normalize to nothing


def tag_positions(
    charts: ChartList | None, hitlists: dict[str, list[str]]
) -> tuple[dict[str, set[Position]], list[str]]:
    """A tag's positions per configured chart, and the configured charts whose
    tag can't be read against the chart's axes. A chart without positions
    counts as no tag."""
    tagged: dict[str, set[Position]] = {}
    unreadable: list[str] = []
    for chart in charts or []:
        axes = hitlists.get(chart.name)
        if axes is None:
            continue
        if chart.chart_type != axes:
            unreadable.append(chart.name)
            continue
        try:
            rows = list(chart)
        except (OverflowError, TypeError, ValueError):
            unreadable.append(chart.name)
            continue
        if any(len(row) != len(axes) + 1 for row in rows):
            unreadable.append(chart.name)
        elif rows:
            tagged[chart.name] = {(row[:-1], row[-1]) for row in rows}
    return tagged, unreadable


def scan(
    tracks: list[Track],
    live: Mapping[str, LiveChart],
    index: CatalogIndex,
    hitlists: dict[str, list[str]],
    variants: str,
) -> Scan:
    """Find the tracks whose tag holds more than ``chartsgen`` would write.

    Copies of a track are one candidate, uncertain if any copy is. The result
    does not depend on the order of ``tracks``.
    """
    cited = {
        chart: _cited(data, hitlists[chart])
        for chart, data in live.items()
        if chart in hitlists
    }
    result = Scan([], 0, 0, Counter(), [], [])
    found: dict[tuple, Candidate] = {}
    for track in sorted(tracks, key=_order):
        if not track.tagged:
            continue
        result.tagged += 1
        name = f"{track.artist} - {track.title}"
        # chart -> the raw songs at each tagged position that names any
        named: dict[str, dict[Position, set[str]]] = {}
        for chart in hitlists:
            positions = track.tagged.get(chart)
            if not positions:
                continue
            if chart not in cited:
                result.no_dataset[chart] += 1
                continue
            at = {p: cited[chart][p] for p in sorted(positions) if p in cited[chart]}
            if at:
                named[chart] = at
            else:
                result.no_song.append((name, chart))
        resolution = resolve(index, track.artist, track.title, variants)
        if resolution.unnormalizable:
            result.unmatchable.append(name)
            continue
        if not named:
            continue
        written = {
            chart: _written(resolution.placements.get(chart, []), hitlists[chart])
            for chart in named
        }
        if all(at.keys() <= written[chart] for chart, at in named.items()):
            result.matching += 1
            continue
        # Shortened titles that still name the track's own recording.
        recording = set(shorter_titles(track.title, "recording"))
        options: dict[str, list[str]] = {}
        reason = _CLEAR
        for chart, at in named.items():
            songs = set.intersection(*at.values()) or set.union(*at.values())
            options[chart] = sorted(songs, key=_id_sort_key)
            if reason == _CLEAR:
                reason = _reason(
                    track,
                    live[chart],
                    options[chart],
                    partly=len(at) < len(track.tagged[chart]),
                    written=written[chart],
                    tagged=at.keys(),
                    loose=resolution.shortened.get(chart, track.title)
                    not in recording | {track.title},
                )
        key = (
            match_key(track.artist),
            match_key(track.title),
            tuple(sorted((chart, tuple(ids)) for chart, ids in options.items())),
        )
        held = found.get(key)
        if held is None:
            found[key] = Candidate(track.artist, track.title, options, reason)
        elif held.reason == _CLEAR:
            held.reason = reason
    result.candidates = list(found.values())
    return result


def _order(track: Track) -> tuple:
    tagged = sorted((chart, sorted(at)) for chart, at in track.tagged.items())
    return (track.artist, track.title, tagged)


def _cited(data: LiveChart, axes: list[str]) -> dict[Position, set[str]]:
    """The raw songs a chart cites, by position."""
    out: dict[Position, set[str]] = {}
    for song, placements in data.placements.items():
        for values, position in placements:
            key = (tuple(values[axis] for axis in axes), position)
            out.setdefault(key, set()).add(song)
    return out


def _written(placements: list, axes: list[str]) -> set[Position]:
    """The positions ``chartsgen`` would put in the tag."""
    kept, _ = one_per_edition(axes, placements)
    return {(tuple(p.axes[axis] for axis in axes), p.position) for p in kept}


def _reason(
    track: Track,
    data: LiveChart,
    songs: list[str],
    *,
    partly: bool,
    written: set[Position],
    tagged: Set[Position],
    loose: bool,
) -> str:
    """Why one chart's songs are uncertain for ``track``, or that they are clear."""
    if partly:
        return "some positions name no song"
    if len(songs) != 1:
        return "several songs fit"
    if tagged <= written:
        # The match itself settles the name, unless it took dropping the version.
        if not loose:
            return _CLEAR
    elif written:
        return "chartsgen finds other positions"
    raw = data.songs[songs[0]]
    titles_agree, other_version = _compare_titles(track.title, raw.title)
    if other_version:
        return "names another version"
    artists_agree = _artists_agree(track.artist, raw.artist)
    if titles_agree:
        return _CLEAR if artists_agree else "artist differs"
    return "title differs" if artists_agree else "title and artist differ"


def _compare_titles(one: str, two: str) -> tuple[bool, bool]:
    """Whether two titles agree once same-recording suffixes are dropped, and
    if not, whether they differ by naming another version."""
    if _bare(one) & _bare(two):
        return True, False
    # The nearest equal pair says what had to go for the titles to meet.
    pairs = [
        (len(gone) + len(other_gone), gone + other_gone)
        for key, gone in _dropped(one)
        for other_key, other_gone in _dropped(two)
        if key == other_key
    ]
    if not pairs:
        return False, False
    return False, any(map(_names_version, min(pairs)[1]))


def _squash(title: str) -> str:
    return match_key(title).replace(" ", "")


def _bare(title: str) -> set[str]:
    return {_squash(t) for t in (title, *shorter_titles(title, "recording"))}


def _dropped(title: str) -> Iterator[tuple[str, list[str]]]:
    """The title and each shorter one, with the suffixes dropped to get there."""
    gone: list[str] = []
    yield _squash(title), []
    while (split := split_suffix(title)) is not None:
        title, suffix = split
        gone = [*gone, suffix]
        yield _squash(title), gone


def _names_version(suffix: str) -> bool:
    """Whether a suffix says this is a different version, not just more title."""
    if same_recording(suffix):
        return False
    words = normalize(suffix).split()
    padded = f" {' '.join(words)} "
    return bool(set(words) & (_DIFFERENT | {"mix"})) or any(
        f" {pair} " in padded for pair in _DIFFERENT_PAIRS
    )


def _artists_agree(one: str, two: str) -> bool:
    first, second = match_key(one), match_key(two)
    if first.replace(" ", "") == second.replace(" ", ""):
        return True
    return bool(set(first.split()) & set(second.split()) - _JOINING)
