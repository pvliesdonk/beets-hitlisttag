"""Tests for seeding the song catalog from tags an older tool wrote."""

from __future__ import annotations

import logging
from collections import Counter
from pathlib import Path

import pytest

from beetsplug.hitlisttag.catalog import Catalog, CatalogIndex, live_charts
from beetsplug.hitlisttag.charts import ChartList
from beetsplug.hitlisttag.dataset import Edition, Entry, HitlistData, Song
from beetsplug.hitlisttag.seed import Candidate, Track, scan, tag_positions

log = logging.getLogger("test.seed")

HITLISTS = {"top40": ["year", "week"], "top100": ["year"], "kerst": ["year"]}


def _top100(editions, chart="top100"):
    """editions: year -> [(position, [(id, artist, title)])]"""
    songs: dict[str, Song] = {}
    out = []
    for year, entries in editions.items():
        built = []
        for position, raws in entries:
            for raw in raws:
                songs.setdefault(raw[0], Song(*raw))
            built.append(Entry(position, [songs[raw[0]] for raw in raws], {}))
        out.append(Edition({"year": year}, 100, built))
    return HitlistData(chart, songs, out, Path(chart))


def _scan(datasets, tracks, variants="recording"):
    index = CatalogIndex.from_datasets(datasets, Catalog({}, Path("mem")), log)
    return scan(tracks, live_charts(datasets), index, HITLISTS, variants)


def _track(artist, title, *years, position=1):
    return Track(artist, title, {"top100": {((year,), position) for year in years}})


def _found(result):
    return [(c.options, c.reason) for c in result.candidates]


def _one(raw_artist, raw_title):
    return _top100({1990: [(1, [("1", raw_artist, raw_title)])]})


@pytest.mark.parametrize(
    "artist, title, raw, reason",
    [
        ("P.M. Act", "Tune", ("PM Act", "Tune"), "clear"),
        ("Act feat. Guest", "Tune (radio edit)", ("Act & Guest", "Tune"), "clear"),
        ("P.M. Act", "Tune (radio edit)", ("PM Act", "Tune - Single Version"), "clear"),
        (
            "Act",
            "Tune (Someone remix)",
            ("Act ft. X", "Tune"),
            "names another version",
        ),
        ("Act", "Tune", ("Act", "Tune (Club Mix)"), "names another version"),
        ("Act", "Tune (Live)", ("Act", "Tune (Re-Mix)"), "names another version"),
        ("Act", "Tune", ("Act", "Other Name (Tune)"), "title differs"),
        ("Act", "Tune", ("Act", "Tune (Theme From Film)"), "title differs"),
        ("The Specials", "Tune", ("Special AKA", "Tune"), "artist differs"),
        ("The Act", "Tune", ("The Others", "Tune"), "artist differs"),
        ("Act", "Tune", ("Else", "Nothing Alike"), "title and artist differ"),
    ],
)
def test_reason_from_the_names(artist, title, raw, reason):
    result = _scan([_one(*raw)], [_track(artist, title, 1990)])

    assert _found(result) == [({"top100": ["1"]}, reason)]


A = ("1", "PM Act", "Tune")
B = ("2", "Other Act", "Flip")


@pytest.mark.parametrize(
    "editions, years",
    [
        # two songs share one entry in every edition
        ({1990: [(1, [A, B])], 1991: [(1, [A, B])]}, (1990, 1991)),
        # no single song has every tagged position
        ({1990: [(1, [A])], 1991: [(1, [B])]}, (1990, 1991)),
    ],
)
def test_several_songs_fit(editions, years):
    result = _scan([_top100(editions)], [_track("P.M. Act", "Tune", *years)])

    assert _found(result) == [({"top100": ["1", "2"]}, "several songs fit")]


def test_chartsgen_finds_other_positions():
    data = _top100(
        {
            1990: [(1, [("2", "Act", "Tuneful")])],
            1991: [(2, [("1", "Act", "Tune")])],
        }
    )

    result = _scan([data], [_track("Act", "Tune", 1990)])

    assert _found(result) == [({"top100": ["2"]}, "chartsgen finds other positions")]


def test_some_positions_name_no_song():
    result = _scan([_one("PM Act", "Tune")], [_track("P.M. Act", "Tune", 1990, 1995)])

    assert _found(result) == [({"top100": ["1"]}, "some positions name no song")]
    assert result.no_song == []


@pytest.mark.parametrize("years", [(1990,), (1990, 1995)])
def test_matching_track_is_not_a_candidate(years):
    result = _scan([_one("Act", "Tune")], [_track("Act", "Tune", *years)])

    assert result.candidates == []
    assert (result.tagged, result.matching) == (1, 1)


def test_untagged_track_is_not_counted():
    result = _scan([_one("Act", "Tune")], [Track("P.M. Act", "Tune", {})])

    assert result.candidates == []
    assert (result.tagged, result.matching) == (0, 0)


def _two_charts(top40_artist):
    song = Song("7", top40_artist, "Tune")
    edition = Edition({"year": 1990, "week": 3}, 40, [Entry(5, [song], {})])
    top40 = HitlistData("top40", {"7": song}, [edition], Path("top40"))
    return [_one("P.M. Act", "Tune"), top40]


BOTH = {"top100": {((1990,), 1)}, "top40": {((1990, 3), 5)}}


def test_candidate_lists_matching_charts_too():
    result = _scan(_two_charts("PM Act"), [Track("P.M. Act", "Tune", BOTH)])

    assert _found(result) == [({"top40": ["7"], "top100": ["1"]}, "clear")]


def test_uncertain_chart_makes_the_track_uncertain():
    result = _scan(_two_charts("Else"), [Track("P.M. Act", "Tune", BOTH)])

    assert _found(result) == [({"top40": ["7"], "top100": ["1"]}, "artist differs")]


def test_chart_without_dataset_is_counted():
    tagged = {"kerst": {((1990,), 1)}}

    result = _scan([_one("Act", "Tune")], [Track("Act", "Tune", tagged)])

    assert result.no_dataset == Counter({"kerst": 1})
    assert result.candidates == []
    assert (result.tagged, result.matching) == (1, 0)


def test_chart_naming_no_song_is_reported_and_ignored():
    tagged = {"top100": {((1990,), 1)}, "top40": {((1990, 3), 9)}}

    result = _scan(_two_charts("PM Act"), [Track("P.M. Act", "Tune", tagged)])
    assert result.candidates == []
    assert result.no_song == [("P.M. Act - Tune", "top40")]

    result = _scan(_two_charts("PM Act"), [Track("Pee Em Act", "Tune", tagged)])
    assert _found(result) == [({"top100": ["1"]}, "clear")]


def test_copies_are_one_candidate():
    tracks = [
        _track("P.M. Act", "Tune", 1990),
        _track("p.m. act", "TUNE", 1990),
    ]
    data = [_one("PM Act", "Tune")]

    result = _scan(data, tracks)

    assert result.candidates == [
        Candidate("P.M. Act", "Tune", {"top100": ["1"]}, "clear")
    ]
    assert result.tagged == 2
    assert _scan(data, tracks[::-1]).candidates == result.candidates


def test_an_uncertain_copy_makes_the_candidate_uncertain():
    tracks = [
        _track("P.M. Act", "Tune", 1990),
        _track("P.M. Act", "Tune", 1990, 1995),
    ]

    for order in (tracks, tracks[::-1]):
        result = _scan([_one("PM Act", "Tune")], order)
        assert _found(result) == [({"top100": ["1"]}, "some positions name no song")]


def test_unmatchable_name_is_not_a_candidate():
    result = _scan([_one("Act", "Tune")], [_track("Act", "???", 1990)])

    assert result.candidates == []
    assert result.unmatchable == ["Act - ???"]
    assert result.matching == 0


def test_strict_setting_makes_more_candidates():
    data = [_one("Act", "Tune")]
    tracks = [_track("Act", "Tune (radio edit)", 1990)]

    assert _scan(data, tracks).candidates == []
    assert _found(_scan(data, tracks, "strict")) == [({"top100": ["1"]}, "clear")]


def _charts(name, chart_type, positions):
    return ChartList.from_json_string(
        f'[{{"name": "{name}", "score": 1, "highest": 1, '
        f'"chart_type": {chart_type}, "positions": {positions}}}]'
    )


def test_tag_positions_follow_the_configured_axes():
    charts = _charts("top40", '["year", "week"]', '{"1993": {"10": 33, "11": 30}}')

    assert tag_positions(charts, HITLISTS) == (
        {"top40": {((1993, 10), 33), ((1993, 11), 30)}},
        [],
    )


@pytest.mark.parametrize(
    "chart_type, positions",
    [
        ('["year"]', '{"1993": 62}'),
        ('["year", "week"]', '{"1993": 62}'),
        ('["year", "week"]', '{"1993": {"ten": 62}}'),
        ('["year", "week"]', '{"1993": {"10": [62]}}'),
    ],
)
def test_tag_with_other_axes_names_nothing(chart_type, positions):
    charts = _charts("top40", chart_type, positions)

    assert tag_positions(charts, HITLISTS) == ({}, ["top40"])


def test_tag_positions_skip_unconfigured_charts_and_missing_tags():
    charts = _charts("elsewhere", '["year"]', '{"1993": 62}')

    assert tag_positions(charts, HITLISTS) == ({}, [])
    assert tag_positions(None, HITLISTS) == ({}, [])
