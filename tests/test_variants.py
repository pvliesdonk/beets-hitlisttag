"""Tests for version suffixes and the resolution over them (variants.py)."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from beetsplug.hitlisttag.catalog import (
    Alias,
    Catalog,
    CatalogIndex,
    CatalogSong,
    Link,
)
from beetsplug.hitlisttag.dataset import Edition, Entry, HitlistData, Song
from beetsplug.hitlisttag.lookup import Placement
from beetsplug.hitlisttag.variants import (
    Conflict,
    resolve,
    same_recording,
    shorter_titles,
    split_suffix,
)

log = logging.getLogger("test.variants")


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Levels (radio edit)", ("Levels", "radio edit")),
        ("Listen to Me [mono]", ("Listen to Me", "mono")),
        ("Ego - Radio Edit", ("Ego", "Radio Edit")),
        ("Ego – Radio Edit", ("Ego", "Radio Edit")),
        ("Song (Bumaye) (radio edit)", ("Song (Bumaye)", "radio edit")),
        ("Song ()", ("Song", "")),
        ("Song []", ("Song", "")),
        ("Song — Edit", ("Song", "Edit")),
    ],
)
def test_split_suffix(title, expected):
    assert split_suffix(title) == expected


@pytest.mark.parametrize(
    "title",
    [
        "Levels",
        "(live)",
        "??? (live)",
        "Song (live",
        "Song live)",
        "Song (a (b))",
        "Twenty-One",
        "(Sittin' On) The Dock of the Bay",
        "",
        "Song (a - b (c))",
        "Song (x - Edit (mono))",
    ],
)
def test_no_suffix(title):
    assert split_suffix(title) is None


@pytest.mark.parametrize(
    "suffix",
    [
        "radio edit",
        "Radio Edit",
        "single version",
        "album version",
        "mono single version",
        "original mix",
        "radio mix",
        "Remastered 1997",
        "2009 Remaster",
        "remastered version",
        "2015 Paisley Park remaster",
        "studio versie",
        "edit",
        '7" version',
        "7″ edit",
        "single A side",
        "LP version",
        "digitally remastered",
        "2012 Remaster",
        "albumversie",
        "singleversie",
        "radioversie",
        "studioversie",
    ],
)
def test_same_recording(suffix):
    assert same_recording(suffix)


@pytest.mark.parametrize(
    "suffix",
    [
        "remix edit",
        "stereo remix",
        "1996 Version",
        "extended version",
        "Tino mix",
        "video edit",
        "UK edition",
        "Come Fighting",
        "Re-Recorded / Remastered",
        "Remixed & Remastered",
        "Re-mix",
        "club version remaster",
        "12″ version, remastered",
        "live",
        "karaoke",
        "version",
        "mix",
        "A side",
        "",
        '12" remaster',
        "12″ remaster",
        "club remaster",
        "club remastered 2001",
        "live albumversie",
        "2011 Re-Recording Remastered",
        "rerecording remaster",
        "remake, remastered",
        "12inch remaster",
        "12in remaster",
        "clubmix remaster",
        "Japanese version remaster",
        "new version remastered",
        "Tiësto mix remastered",
    ],
)
def test_different_version(suffix):
    assert not same_recording(suffix)


def test_shorter_titles():
    t = "Song (Bumaye) (radio edit)"
    assert list(shorter_titles(t, "strict")) == []
    assert list(shorter_titles(t, "recording")) == ["Song (Bumaye)"]
    assert list(shorter_titles(t, "loose")) == ["Song (Bumaye)", "Song"]
    assert list(shorter_titles("Song (radio edit) (live)", "recording")) == []


def test_shorter_titles_empty_brackets():
    assert list(shorter_titles("Song ()", "recording")) == []


def test_shorter_titles_nested_dash():
    assert list(shorter_titles("Song (x - Edit (mono))", "loose")) == []


def _data(chart, songs, editions):
    return HitlistData(
        chart=chart,
        songs={s.id: s for s in songs},
        editions=editions,
        source=Path(chart),
    )


def _week(year, week, *entries):
    """entries: (position, [songs], source_ids)"""
    return Edition(
        {"year": year, "week": week},
        40,
        [Entry(p, songs, ids) for p, songs, ids in entries],
    )


def _chart(chart, *titles):
    """One edition of ``chart`` listing Avicii's ``titles`` in order; a title's
    position is also its raw song id."""
    songs = [Song(str(n), "Avicii", title) for n, title in enumerate(titles, 1)]
    entries = [(int(song.id), [song], {}) for song in songs]
    if chart == "top40":
        edition = _week(2011, 44, *entries)
    else:
        size = 100 if chart == "top100" else 2000
        edition = Edition({"year": 2011}, size, [Entry(p, s) for p, s, _ in entries])
    return _data(chart, songs, [edition])


def _at(chart, position):
    if chart == "top40":
        return [Placement({"year": 2011, "week": 44}, position, 40)]
    size = 100 if chart == "top100" else 2000
    return [Placement({"year": 2011}, position, size)]


def _link(chart, song, title):
    return Link(chart, song, "Avicii", title)


def _song(sid, title, *links, alias=None):
    aliases = [Alias("Avicii", alias)] if alias else []
    return CatalogSong(sid, "Avicii", title, aliases, list(links))


def _resolve(datasets, *songs, title="Levels (radio edit)", variants="recording"):
    catalog = Catalog({song.id: song for song in songs}, Path("mem"))
    index = CatalogIndex.from_datasets(datasets, catalog, log)
    return resolve(index, "Avicii", title, variants)


def _split_names():
    """The radio edit in one chart, the plain title in another."""
    return [_chart("top100", "Levels (radio edit)"), _chart("top40", "Levels")]


def _implicit_pair():
    """Two catalog songs linking raw songs both named "Levels"."""
    return (
        [_chart("top40", "Levels"), _chart("top100", "Levels")],
        _song("1", "Levels", _link("top40", "1", "Levels")),
        _song("2", "Levels", _link("top100", "1", "Levels")),
    )


class TestResolve:
    def test_exact_wins(self):
        result = _resolve([_chart("top40", "Levels", "Levels (radio edit)")])
        assert result.placements == {"top40": _at("top40", 2)}
        assert result.shortened == {}

    def test_suffix_fills_undecided_charts(self):
        result = _resolve(_split_names())
        assert result.placements == {
            "top100": _at("top100", 1),
            "top40": _at("top40", 1),
        }
        assert result.shortened == {"top40": "Levels"}

    def test_a_merge_does_not_lose_the_filled_chart(self):
        song = _song(
            "1",
            "Levels (radio edit)",
            _link("top100", "1", "Levels (radio edit)"),
        )
        result = _resolve(_split_names(), song)
        assert result.placements == {
            "top100": _at("top100", 1),
            "top40": _at("top40", 1),
        }
        assert result.shortened == {"top40": "Levels"}

    def test_nearest_title_wins(self):
        result = _resolve(
            [_chart("top40", "Song", "Song (Bumaye)")],
            title="Song (Bumaye) (radio edit)",
            variants="loose",
        )
        assert result.placements == {"top40": _at("top40", 2)}
        assert result.shortened == {"top40": "Song (Bumaye)"}

    def test_alias_wins(self):
        song = _song(
            "1",
            "Other",
            _link("top40", "2", "Other"),
            alias="Levels (radio edit)",
        )
        result = _resolve([_chart("top40", "Levels", "Other")], song)
        assert result.placements == {"top40": _at("top40", 2)}
        assert result.shortened == {}

    def test_different_catalog_song_is_a_conflict(self):
        result = _resolve(
            _split_names(),
            _song(
                "1", "Levels (radio edit)", _link("top100", "1", "Levels (radio edit)")
            ),
            _song("2", "Levels", _link("top40", "1", "Levels")),
        )
        assert result.placements == {"top100": _at("top100", 1)}
        assert result.conflict == Conflict("1", "2", ["top40"])
        assert result.shortened == {}

    def test_no_conflict_when_nothing_is_lost(self):
        result = _resolve(
            [
                _chart("top100", "Levels (radio edit)"),
                _chart("top40", "Levels", "Other"),
            ],
            _song(
                "1",
                "Levels (radio edit)",
                _link("top100", "1", "Levels (radio edit)"),
                _link("top40", "2", "Other"),
            ),
            _song("2", "Levels", _link("top40", "1", "Levels")),
        )
        assert result.placements == {
            "top100": _at("top100", 1),
            "top40": _at("top40", 2),
        }
        assert result.conflict is None

    def test_conflict_lists_a_chart_the_other_song_holds_back(self):
        # The other song's top40 is partly dangling, so it gives nothing, but
        # the history under "Levels" must still show up somewhere.
        result = _resolve(
            _split_names(),
            _song(
                "1", "Levels (radio edit)", _link("top100", "1", "Levels (radio edit)")
            ),
            _song(
                "2",
                "Levels",
                _link("top40", "1", "Levels"),
                _link("top40", "99", "Gone"),
            ),
        )
        assert result.placements == {"top100": _at("top100", 1)}
        assert result.conflict == Conflict("1", "2", ["top40"])

    def test_conflict_lists_a_chart_the_other_song_finds_entirely_dangling(self):
        result = _resolve(
            _split_names(),
            _song(
                "1", "Levels (radio edit)", _link("top100", "1", "Levels (radio edit)")
            ),
            _song("2", "Levels", _link("top40", "99", "Gone"), alias="Levels"),
        )
        assert result.placements == {"top100": _at("top100", 1)}
        assert result.conflict == Conflict("1", "2", ["top40"])

    def test_conflict_lists_a_chart_the_other_song_finds_only_ambiguous(self):
        full, mono = "Song (mono) (radio edit)", "Song (mono)"
        result = _resolve(
            [_chart("top100", full, mono), _chart("top40", mono, "Song [mono]")],
            _song("1", full, _link("top100", "1", full)),
            _song("2", mono, _link("top100", "2", mono), alias=mono),
            title=full,
        )
        assert result.placements == {"top100": _at("top100", 1)}
        assert result.conflict == Conflict("1", "2", ["top40"])

    def test_conflict_lists_a_chart_ambiguous_under_a_title_past_the_stop(self):
        full, mono = "Song (mono) (radio edit)", "Song (mono)"
        result = _resolve(
            [_chart("top100", full, mono), _chart("top40", "Song", "Song!")],
            _song("1", full, _link("top100", "1", full)),
            _song("2", mono, _link("top100", "2", mono)),
            title=full,
        )
        assert result.placements == {"top100": _at("top100", 1)}
        assert result.conflict == Conflict("1", "2", ["top40"])

    def test_shorter_title_can_find_the_catalog_song(self):
        song = _song(
            "1",
            "Levels",
            _link("top40", "1", "Levels"),
            _link("top2000", "1", "Levels!"),
        )
        result = _resolve(
            [_chart("top40", "Levels"), _chart("top2000", "Levels!")], song
        )
        assert result.placements == {
            "top40": _at("top40", 1),
            "top2000": _at("top2000", 1),
        }

    def test_first_shorter_title_with_a_catalog_song_takes_the_role(self):
        result = _resolve(
            [_chart("top100", "Song (Bumaye)"), _chart("top40", "Song")],
            _song("1", "Song (Bumaye)", _link("top100", "1", "Song (Bumaye)")),
            _song("2", "Song", _link("top40", "1", "Song")),
            title="Song (Bumaye) (radio edit)",
            variants="loose",
        )
        assert result.placements == {"top100": _at("top100", 1)}
        assert result.conflict == Conflict("1", "2", ["top40"])

    def test_another_catalog_song_stops_the_search(self):
        # Song 2's own title loses nothing, but the still shorter one isn't
        # filled either, and that is reported.
        result = _resolve(
            [
                _chart("top100", "Song (Bumaye) (radio edit)"),
                _chart("top2000", "Song (Bumaye)"),
                _chart("top40", "Song"),
            ],
            _song(
                "1",
                "Song (Bumaye) (radio edit)",
                _link("top100", "1", "Song (Bumaye) (radio edit)"),
                _link("top2000", "99", "Gone"),
            ),
            _song("2", "Song (Bumaye)", _link("top2000", "1", "Song (Bumaye)")),
            title="Song (Bumaye) (radio edit)",
            variants="loose",
        )
        assert result.placements == {"top100": _at("top100", 1)}
        assert result.conflict == Conflict("1", "2", ["top40"])

    @pytest.mark.parametrize(
        ("chart", "lost"),
        [("top100", ["top40"]), ("top2000", ["top2000", "top40"])],
    )
    def test_conflict_names_every_chart_the_stop_gives_up(self, chart, lost):
        full, mono = "Song (mono) (radio edit)", "Song (mono)"
        if chart == "top100":
            datasets, mono_id = [_chart("top100", full, mono)], "2"
        else:
            datasets, mono_id = [_chart("top100", full), _chart(chart, mono)], "1"
        result = _resolve(
            [*datasets, _chart("top40", "Song")],
            _song("1", full, _link("top100", "1", full)),
            _song("2", mono, _link(chart, mono_id, mono)),
            title=full,
        )
        assert result.placements == {"top100": _at("top100", 1)}
        assert result.conflict == Conflict("1", "2", lost)

    def test_conflict_lists_a_chart_a_nearer_title_holds_back(self):
        # Song 2 holds top40 back as dangling; left off, the history under the
        # plain "Song" would be lost without appearing anywhere.
        full, mono = "Song (mono) (radio edit)", "Song (mono)"
        result = _resolve(
            [_chart("top100", full), _chart("top2000", mono), _chart("top40", "Song")],
            _song("1", full, _link("top100", "1", full)),
            _song(
                "2",
                mono,
                _link("top2000", "1", mono),
                _link("top40", "99", "Gone"),
            ),
            title=full,
        )
        assert result.conflict == Conflict("1", "2", ["top2000", "top40"])

    @pytest.mark.parametrize("held", ["dangling", "ambiguous"])
    def test_conflict_lists_a_chart_the_other_song_cannot_give(self, held):
        full, mono = "Song (mono) (radio edit)", "Song (mono)"
        if held == "dangling":
            top40 = _chart("top40", "Song")
            links = [_link("top40", "99", "Gone")]
        else:
            top40 = _chart("top40", mono, "Song [mono]", "Song")
            links = [_link("top100", "2", mono)]
        result = _resolve(
            [_chart("top100", full, mono), top40],
            _song("1", full, _link("top100", "1", full)),
            _song("2", mono, *links, alias=mono),
            title=full,
        )
        assert result.placements == {"top100": _at("top100", 1)}
        assert result.conflict == Conflict("1", "2", ["top40"])

    def test_claimed_raw_song_never_fills(self):
        # "Levels" belongs to both songs, so to neither: ambiguous, not gone.
        result = _resolve(*_implicit_pair())
        assert result.ambiguous_charts == {"top40", "top100"}
        assert result.placements == {}
        assert not result.is_miss
        assert result.suggestion is None

    def test_claimed_raw_song_is_still_suggested(self):
        result = _resolve(*_implicit_pair(), title="Levels (live)")
        assert result.is_miss
        assert result.suggestion == "Levels"

    def test_claimed_and_unclaimed_match_is_ambiguous(self):
        datasets, *songs = _implicit_pair()
        datasets[0] = _chart("top40", "Levels", "Levels!")
        result = _resolve(datasets, *songs)
        assert result.ambiguous_charts == {"top40", "top100"}
        assert result.placements == {}

    def test_ambiguous_chart_is_decided(self):
        data = _chart("top40", "Levels (radio edit)", "Levels [Radio Edit]", "Levels")
        result = _resolve([data])
        assert result.ambiguous_charts == {"top40"}
        assert result.placements == {}
        assert not result.is_miss

    def test_ambiguous_shorter_title(self):
        data = [_chart("top40", "Levels", "Levels!")]
        filled = _resolve(data)
        assert filled.ambiguous_charts == {"top40"}
        assert filled.placements == {}
        assert not filled.is_miss
        live = _resolve(data, title="Levels (live)")
        assert live.is_miss
        assert live.suggestion == "Levels"

    def test_a_dangling_shorter_title_leaves_a_filled_chart_alone(self):
        song = _song("1", "Levels", _link("top40", "99", "Gone"), alias="Levels")
        result = _resolve([_chart("top40", "Levels (radio edit)")], song)
        assert result.placements == {"top40": _at("top40", 1)}
        assert result.unbound_charts == set()

    def test_an_ambiguous_shorter_title_leaves_a_filled_chart_alone(self):
        data = _chart("top40", "Levels (radio edit)", "Levels", "Levels!")
        result = _resolve([data])
        assert result.placements == {"top40": _at("top40", 1)}
        assert result.ambiguous_charts == set()

    def test_dangling_chart_is_decided(self):
        song = _song(
            "1",
            "Levels",
            _link("top40", "99", "Gone"),
            alias="Levels (radio edit)",
        )
        result = _resolve([_chart("top40", "Levels")], song)
        assert result.unbound_charts == {"top40"}
        assert result.placements == {}

    def test_partly_dangling_chart_gives_nothing(self):
        song = _song(
            "1",
            "Levels",
            _link("top40", "1", "Other"),
            _link("top40", "99", "Gone"),
            _link("top100", "1", "Another"),
            alias="Levels (radio edit)",
        )
        result = _resolve(
            [_chart("top40", "Other", "Levels"), _chart("top100", "Another")], song
        )
        assert result.placements == {"top100": _at("top100", 1)}
        assert result.unbound_charts == {"top40"}

    def test_only_dangling_is_not_a_miss(self):
        song = _song(
            "1",
            "Levels",
            _link("top40", "99", "Gone"),
            alias="Levels (radio edit)",
        )
        result = _resolve([_chart("top40", "Other")], song)
        assert result.unbound_charts == {"top40"}
        assert not result.is_miss
        assert result.suggestion is None

    @pytest.mark.parametrize(
        ("variants", "title", "matches"),
        [
            ("strict", "Levels (radio edit)", False),
            ("strict", "Levels (live)", False),
            ("recording", "Levels (radio edit)", True),
            ("recording", "Levels (live)", False),
            ("loose", "Levels (radio edit)", True),
            ("loose", "Levels (live)", True),
        ],
    )
    def test_settings(self, variants, title, matches):
        result = _resolve([_chart("top40", "Levels")], title=title, variants=variants)
        assert result.placements == ({"top40": _at("top40", 1)} if matches else {})
        assert result.is_miss is not matches
        assert result.suggestion == (None if matches else "Levels")

    def test_unnormalizable(self):
        index = CatalogIndex.from_datasets([], Catalog({}, Path("mem")), log)
        result = resolve(index, "!!!", "???", "recording")
        assert result.unnormalizable
        assert not result.is_miss
