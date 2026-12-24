"""Tests for placing seeded songs in the catalog."""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

import pytest

from beetsplug.hitlisttag.catalog import (
    Alias,
    Catalog,
    CatalogIndex,
    CatalogSong,
    bind_links,
    dump_catalog,
    live_charts,
    read_catalog,
    write_catalog_file,
)
from beetsplug.hitlisttag.dataset import Edition, HitlistData, Song
from beetsplug.hitlisttag.dataset import Entry as ChartEntry
from beetsplug.hitlisttag.seed import Track, scan
from beetsplug.hitlisttag.seedfile import update
from beetsplug.hitlisttag.seedplace import Placement, Waiting, propose
from beetsplug.hitlisttag.variants import resolve

log = logging.getLogger("test.seedplace")

HITLISTS = {"top40": ["year"], "top100": ["year"]}
EMPTY = Catalog({}, Path("mem"))
JOINS = "joins separate songs"
LOSES = "another track would lose history"


def _chart(chart, *raws):
    """Each (id, artist, title) charts once: number ``id`` in 1990."""
    songs = {raw[0]: Song(*raw) for raw in raws}
    entries = [ChartEntry(int(sid), [song], {}) for sid, song in songs.items()]
    return HitlistData(chart, songs, [Edition({"year": 1990}, 100, entries)], Path())


def _track(artist, title, **ids):
    """A track tagged with the positions of the given raw songs."""
    tagged = {
        chart: {((1990,), int(n)) for n in str(sid).split()}
        for chart, sid in ids.items()
    }
    return Track(artist, title, tagged)


def _catalog(datasets, *songs):
    """(id, [aliases as (artist, title)], [(chart, raw id)])"""
    live = live_charts(datasets)
    built = {
        sid: CatalogSong(
            sid,
            "Shown",
            f"Name {sid}",
            tuple(Alias(*alias) for alias in aliases),
            tuple(live[chart].link(raw) for chart, raw in links),
        )
        for sid, aliases, links in songs
    }
    return Catalog(built, Path("mem"))


def _positions(datasets, catalog, track, variants="recording"):
    index = CatalogIndex.from_datasets(datasets, catalog, log)
    found = resolve(index, track.artist, track.title, variants).placements
    return {
        chart: {((p.axes["year"],), p.position) for p in placements}
        for chart, placements in found.items()
    }


def _entries(datasets, tracks, catalog=EMPTY, variants="recording", answers=None):
    """The review file's entries; answers: (artist, title) -> answer"""
    bind_links(catalog, datasets, log)
    live = live_charts(datasets)
    index = CatalogIndex.from_datasets(datasets, catalog, log)
    found = scan(tracks, live, index, HITLISTS, variants).candidates
    return [
        replace(entry, answer=(answers or {}).get((entry.artist, entry.title)))
        for entry in update([], found, catalog, live)
    ]


def _seed(datasets, tracks, catalog=EMPTY, variants="recording", answers=None):
    entries = _entries(datasets, tracks, catalog, variants, answers)
    return propose(catalog, datasets, entries, tracks, variants, log)


def _songs(proposal):
    """id -> ([aliases], [links])"""
    return {
        sid: (
            [(a.artist, a.title) for a in song.aliases],
            [(ln.chart, ln.song) for ln in song.links],
        )
        for sid, song in proposal.catalog.songs.items()
    }


def _placed(proposal):
    return [(p.artist, p.title) for p in proposal.placed]


def _waiting(proposal):
    return {(w.artist, w.title): w.reason for w in proposal.waiting}


@pytest.mark.parametrize(
    "variants, alias", [("recording", "Tune"), ("strict", "Tune (radio edit)")]
)
def test_clear_candidate_becomes_a_song(variants, alias):
    datasets = [
        _chart("top40", ("7", "PM Act", "Tune")),
        _chart("top100", ("3", "PM Act", "Tune")),
    ]
    track = _track("P.M. Act", "Tune (radio edit)", top40=7, top100=3)

    result = _seed(datasets, [track], variants=variants)

    raws = [("top40", "7"), ("top100", "3")]
    assert _songs(result) == {"1": ([("P.M. Act", alias)], raws)}
    song = result.catalog.songs["1"]
    assert (song.artist, song.title) == ("PM Act", "Tune")
    assert result.placed == [
        Placement("P.M. Act", "Tune (radio edit)", "@1", raws, False)
    ]
    assert result.waiting == []
    assert result.catalog.next_id == 2
    assert EMPTY.songs == {}


def test_proposal_resolves_the_same_once_written(tmp_path):
    datasets = [_chart("top40", ("7", "PM Act", "Tune"))]
    track = _track("P.M. Act", "Tune", top40=7)
    result = _seed(datasets, [track])

    path = tmp_path / "catalog.json"
    write_catalog_file(result.catalog, path, log)
    reread = read_catalog(path, log)

    assert _positions(datasets, reread, track) == track.tagged
    assert dump_catalog(reread) == dump_catalog(result.catalog)


SPELLINGS = [_track("P.M. Act", "Tune", top40=7), _track("PM Act & X", "Tune", top40=7)]


def test_candidates_sharing_a_song_share_one_catalog_song():
    result = _seed([_chart("top40", ("7", "PM Act", "Tune"))], SPELLINGS)

    aliases = [("P.M. Act", "Tune"), ("PM Act & X", "Tune")]
    assert _songs(result) == {"1": (aliases, [("top40", "7")])}
    assert [p.song for p in result.placed] == ["@1", "@1"]


def test_extends_the_catalog_song_that_links_it():
    datasets = [
        _chart("top40", ("7", "PM Act", "Tune")),
        _chart("top100", ("3", "PM Act", "Tune")),
    ]
    catalog = _catalog(datasets, ("4", [("Old", "Alias")], [("top40", "7")]))
    track = _track("P.M. Act", "Tune", top40=7, top100=3)

    result = _seed(datasets, [track], catalog)

    assert _songs(result) == {
        "4": (
            [("Old", "Alias"), ("P.M. Act", "Tune")],
            [("top40", "7"), ("top100", "3")],
        )
    }
    song = result.catalog.songs["4"]
    assert (song.artist, song.title) == ("Shown", "Name 4")
    assert result.catalog.next_id == catalog.next_id
    assert len(catalog.songs["4"].links) == 1


@pytest.mark.parametrize("order", [1, -1])
def test_two_raw_songs_of_one_chart_are_not_joined(order):
    datasets = [
        _chart("top40", ("1", "PM Act", "Tune"), ("2", "QR Act", "Tune")),
        _chart("top100", ("5", "QR Act", "Tune")),
    ]
    tracks = [
        _track("P.M. Act", "Tune", top40=1),
        _track("Q.R. Act", "Tune", top40=2),
        _track("P.M. and Q.R. Act", "Tune", top40=1, top100=5),
        _track("Q.R. Act feat. Y", "Tune", top40=2, top100=5),
        _track("PM Act", "Tune", top40=1),  # matches already
    ][::order]

    result = _seed(datasets, tracks)

    assert result.placed == []
    assert _waiting(result) == {
        (t.artist, t.title): JOINS for t in tracks if t.artist != "PM Act"
    }
    assert result.catalog is EMPTY


def test_library_order_does_not_matter():
    raws = [(str(n), f"P{n}Q Act", "Tune") for n in range(1, 6)]
    datasets = [_chart("top40", *raws)]
    tracks = [_track(f"P.{n}.Q. Act", "Tune", top40=n) for n in range(1, 6)]
    entries = _entries(datasets, tracks)

    one = propose(EMPTY, datasets, entries, tracks, "recording", log)
    other = propose(EMPTY, datasets, entries[::-1], tracks[::-1], "recording", log)

    assert len(one.placed) == 5
    assert one.placed == other.placed
    assert dump_catalog(one.catalog) == dump_catalog(other.catalog)


def test_same_name_different_songs_are_not_placed():
    datasets = [_chart("top40", ("1", "PM Act", "Tune"), ("2", "P M A Act", "Tune"))]
    tracks = [_track("P.M. Act", "Tune", top40=1), _track("P.M. Act", "Tune", top40=2)]

    result = _seed(datasets, tracks)

    assert result.placed == []
    assert [w.reason for w in result.waiting] == [JOINS, JOINS]


def test_clear_candidate_between_two_catalog_songs_waits():
    datasets = [
        _chart("top40", ("7", "PM Act", "Tune")),
        _chart("top100", ("3", "PM Act", "Tune")),
    ]
    catalog = _catalog(
        datasets, ("1", [], [("top40", "7")]), ("2", [], [("top100", "3")])
    )

    result = _seed(datasets, [_track("P.M. Act", "Tune", top40=7, top100=3)], catalog)

    assert result.waiting == [Waiting("P.M. Act", "Tune", JOINS, [])]
    assert result.catalog is catalog


# Two songs share the tag's positions.
MEDLEY = [_chart("top40", ("1", "PM Act", "Tune"), ("2", "PM Act", "Flip"))]


def test_list_answer_may_link_two_raw_songs_of_one_chart():
    track = _track("P.M. Act", "Tune / Flip", top40="1 2")
    refs = [("top40", "1"), ("top40", "2")]

    result = _seed(MEDLEY, [track], answers={("P.M. Act", "Tune / Flip"): refs})

    assert _songs(result) == {"1": ([("P.M. Act", "Tune / Flip")], refs)}
    assert result.placed == [Placement("P.M. Act", "Tune / Flip", "@1", refs, True)]


def test_list_answer_links_only_the_songs_it_names_under_todays_ids():
    track = _track("P.M. Act", "Tune / Flip", top40="1 2")
    answers = {("P.M. Act", "Tune / Flip"): [("top40", "2")]}
    entries = _entries(MEDLEY, [track], answers=answers)
    reminted = [_chart("top40", ("1", "PM Act", "Flip"), ("2", "PM Act", "Tune"))]

    result = propose(EMPTY, reminted, entries, [track], "recording", log)

    assert [p.raws for p in result.placed] == [[("top40", "1")]]
    assert result.catalog.songs["1"].links[0].title == "Flip"


def test_yes_wins_over_the_rule_and_no_stops_it():
    datasets = [
        _chart(
            "top40",
            ("1", "Else", "Nothing"),
            ("2", "PM Act", "Tune"),
            ("3", "QR Act", "Song"),
        )
    ]
    tracks = [
        _track("P.M. Act", "Tune", top40=1),
        _track("P.M. Act", "Tune (radio edit)", top40=2),
        _track("Q.R. Act", "Song", top40=3),
    ]
    answers = {("P.M. Act", "Tune"): True, ("Q.R. Act", "Song"): False}

    result = _seed(datasets, tracks, answers=answers)

    assert _songs(result) == {"1": ([("P.M. Act", "Tune")], [("top40", "1")])}
    assert [p.by_answer for p in result.placed] == [True]
    assert _waiting(result) == {("P.M. Act", "Tune (radio edit)"): JOINS}


def test_yes_touching_two_catalog_songs_waits():
    datasets = [
        _chart("top40", ("7", "PM Act", "Tune"), ("8", "QR Act", "Song")),
        _chart("top100", ("3", "PM Act", "Tune")),
    ]
    catalog = _catalog(
        datasets, ("2", [], [("top40", "7")]), ("1", [], [("top100", "3")])
    )
    tracks = [
        _track("P.M. Act", "Tune", top40=7, top100=3),
        _track("Q.R. Act", "Song", top40=8),
    ]

    result = _seed(datasets, tracks, catalog, answers={("P.M. Act", "Tune"): True})

    assert result.waiting == [Waiting("P.M. Act", "Tune", JOINS, ["@1", "@2"])]
    assert _placed(result) == [("Q.R. Act", "Song")]
    assert list(result.catalog.songs) == ["2", "1", "3"]


def test_only_the_catalog_songs_an_entry_touches_count():
    """Two catalog songs may link raw songs of one name; that doesn't stop a
    placement on one of them by another name."""
    datasets = [
        _chart("top40", ("7", "PM Act", "Tune"), ("8", "QR Act", "Song")),
        _chart("top100", ("3", "PM Act", "Tune")),
    ]
    catalog = _catalog(
        datasets,
        ("1", [], [("top40", "7"), ("top40", "8")]),
        ("2", [], [("top100", "3")]),
    )

    result = _seed(
        datasets,
        [_track("Q.R. Act", "Song (demo)", top40=8)],
        catalog,
        answers={("Q.R. Act", "Song (demo)"): True},
    )

    assert [p.song for p in result.placed] == ["@1"]


@pytest.mark.parametrize("answer", [None, True])
def test_untagged_track_keeps_its_history(answer):
    """The alias, without its suffix, would take over raw song 2's name."""
    edit = ("P.M. Act", "Tune (single mix)")
    datasets = [
        _chart(
            "top40",
            ("1", "PM Act", "Tune - Single Mix"),
            ("2", "P M Act", "Tune"),
            ("3", "P M Act", "Tune (Single Mix)"),
            ("4", "P M Act", "Tune (Single Mix)"),
        )
    ]
    tracks = [_track(*edit, top40=1), _track("P.M. Act", "Tune")]
    before = _positions(datasets, EMPTY, tracks[1])

    result = _seed(datasets, tracks, answers={edit: answer})

    assert before == {"top40": {((1990,), 2)}}
    assert result.placed == []
    assert result.waiting == [Waiting(*edit, LOSES, [])]
    assert result.catalog is EMPTY


def test_a_loss_withdraws_only_its_own_song():
    datasets = [
        _chart("top40", ("1", "PM Act", "Tune"), ("5", "QR Act", "Song")),
        _chart("top100", ("1", "PM Act", "Tune"), ("2", "P M Act", "Tune")),
    ]
    tracks = [
        _track("P.M. Act", "Tune", top40=1),
        _track("PM Act", "Tune"),
        _track("Q.R. Act", "Song", top40=5),
    ]

    result = _seed(datasets, tracks)

    assert _waiting(result) == {("P.M. Act", "Tune"): LOSES}
    assert _songs(result) == {"1": ([("Q.R. Act", "Song")], [("top40", "5")])}


def test_fallback_turned_ambiguous_is_withdrawn():
    datasets = [
        _chart("top40", ("7", "PM Act", "Tune")),
        _chart("top100", ("1", "PM Act", "Tune"), ("2", "P.M. Act", "Tune")),
    ]
    matching = _track("PM Act", "Tune", top40=7, top100=1)

    result = _seed(datasets, [_track("P.M. Act", "Tune", top40=7), matching])

    assert result.placed == []
    assert _waiting(result) == {("P.M. Act", "Tune"): LOSES}


def test_a_rule_placement_does_not_cost_an_answer_its_place():
    """Both land on one song; only the rule's extra name makes it ambiguous."""
    datasets = [
        _chart("top40", ("7", "PM Act", "Tune")),
        _chart("top100", ("1", "PM Act", "Tune"), ("2", "P.M. Act", "Tune")),
    ]
    tracks = [
        _track("P.M. Act", "Tune", top40=7),
        _track("PM Act", "Tune"),
        _track("Else", "Nothing", top40=7),
    ]

    result = _seed(datasets, tracks, answers={("Else", "Nothing"): True})

    assert _placed(result) == [("Else", "Nothing")]
    assert _waiting(result) == {("P.M. Act", "Tune"): LOSES}


OWN = [_chart("top40", ("1", "PM Act", "Tune"), ("2", "Else", "Nothing"))]


def test_answered_track_may_change_its_own_song():
    track = _track("PM Act", "Tune", top40=2)

    result = _seed(OWN, [track], answers={("PM Act", "Tune"): True})

    assert _placed(result) == [("PM Act", "Tune")]
    assert _positions(OWN, result.catalog, track) == track.tagged


def test_answer_may_not_cost_another_edition_its_history():
    tracks = [_track("PM Act", "Tune", top40=2), _track("PM Act", "Tune (radio edit)")]

    result = _seed(OWN, tracks, answers={("PM Act", "Tune"): True})

    assert _waiting(result) == {("PM Act", "Tune"): LOSES}


def test_answered_track_keeps_its_other_charts():
    """The answer is about one chart, so it says nothing about another."""
    datasets = [
        *OWN,
        _chart("top100", ("1", "PM Act", "Tune"), ("2", "Else", "Nothing")),
    ]

    result = _seed(
        datasets,
        [_track("PM Act", "Tune", top40=2)],
        answers={("PM Act", "Tune"): True},
    )

    assert _waiting(result) == {("PM Act", "Tune"): LOSES}


def test_full_title_that_names_another_raw_song_gets_an_alias_too():
    """Resolution tries the full title first, so the short alias alone would
    leave the track with the song the answer rejected."""
    datasets = [
        _chart("top40", ("1", "PM Act", "Tune (radio edit)"), ("2", "Else", "Nothing"))
    ]
    track = _track("PM Act", "Tune (radio edit)", top40=2)

    result = _seed(datasets, [track], answers={("PM Act", "Tune (radio edit)"): True})

    assert _songs(result)["1"][0] == [
        ("PM Act", "Tune"),
        ("PM Act", "Tune (radio edit)"),
    ]
    assert _positions(datasets, result.catalog, track) == track.tagged


def test_full_title_of_another_catalog_song_counts_as_touching_it():
    """Else the two titles would belong to different songs: a conflict that
    gives the track nothing."""
    datasets = [
        _chart("top40", ("1", "PM Act", "Tune")),
        _chart("top100", ("2", "Else", "Nothing")),
    ]
    edit = ("P.M. Act", "Tune (radio edit)")
    catalog = _catalog(datasets, ("1", [edit], [("top100", "2")]))
    track = _track(*edit, top40=1)

    result = _seed(datasets, [track], catalog)

    assert [p.song for p in result.placed] == ["@1"]
    assert _positions(datasets, result.catalog, track)["top40"] == track.tagged["top40"]


def test_songs_that_cannot_be_found_today_wait():
    datasets = [_chart("top40", ("7", "PM Act", "Tune"), ("8", "QR Act", "Song"))]
    tracks = [
        _track("P.M. Act", "Tune", top40=7),
        _track("Q.R. Act", "Song", top40=8),
    ]
    entries = _entries(datasets, tracks, answers={("Q.R. Act", "Song"): False})
    today = [_chart("top40", ("9", "Someone", "New"))]

    result = propose(EMPTY, today, entries, tracks, "recording", log)

    assert result.placed == []
    assert _waiting(result) == {
        ("P.M. Act", "Tune"): "a song it shows can't be found today"
    }


@pytest.mark.parametrize("other", [False, [("top40", "2")]])
def test_different_answers_for_the_same_songs_wait(other):
    track = _track("P.M. Act", "Tune / Flip", top40="1 2")
    (entry,) = _entries(MEDLEY, [track])
    entries = [
        replace(entry, answer=[("top40", "1")]),
        replace(entry, title="Tune - Flip", answer=other),
    ]

    result = propose(EMPTY, MEDLEY, entries, [track], "recording", log)

    assert result.placed == []
    assert [w.reason for w in result.waiting] == ["it has two different answers"] * 2


def test_the_same_answer_twice_is_no_conflict():
    track = _track("P.M. Act", "Tune", top40=1)
    (entry,) = _entries(MEDLEY, [track])
    entries = [
        replace(entry, answer=True),
        replace(entry, title="TUNE", answer=[("top40", "1")]),
    ]

    result = propose(EMPTY, MEDLEY, entries, [track], "recording", log)

    assert [p.song for p in result.placed] == ["@1", "@1"]


@pytest.mark.parametrize("reason", ["title differs", "answered no before"])
def test_unanswered_entries_that_are_not_clear_wait_with_their_reason(reason):
    track = _track("P.M. Act", "Tune", top40=1)
    (entry,) = _entries(MEDLEY, [track])

    result = propose(
        EMPTY, MEDLEY, [replace(entry, reason=reason)], [track], "recording", log
    )

    assert result.waiting == [Waiting("P.M. Act", "Tune", reason, [])]
    assert result.catalog is EMPTY


def test_a_second_run_changes_nothing():
    datasets = [_chart("top40", ("7", "PM Act", "Tune"))]
    tracks = SPELLINGS
    entries = [replace(e, answer=True) for e in _entries(datasets, tracks)]
    first = propose(EMPTY, datasets, entries, tracks, "recording", log)
    marked = [replace(e, placed="@1") for e in entries]

    again = propose(first.catalog, datasets, marked, tracks, "recording", log)
    unmarked = propose(first.catalog, datasets, entries, tracks, "recording", log)
    fresh = propose(EMPTY, datasets, marked, tracks, "recording", log)

    assert (again.placed, again.waiting) == ([], [])
    assert again.catalog is first.catalog
    # Placed, though the file was never marked: reported, so it can be.
    assert unmarked.placed == first.placed
    assert unmarked.catalog is first.catalog
    # A mark the catalog doesn't bear out says nothing.
    assert fresh.placed == first.placed


def test_strict_track_known_by_a_shorter_title_still_gets_an_alias():
    """The song's raw name covers the track's shorter title, which ``strict``
    never tries."""
    datasets = [_chart("top40", ("7", "PM Act", "Tune"))]
    catalog = _catalog(datasets, ("1", [], [("top40", "7")]))
    track = _track("PM Act", "Tune (radio edit)", top40=7)

    result = _seed(datasets, [track], catalog, "strict")

    assert _positions(datasets, result.catalog, track, "strict") == track.tagged


def test_a_broken_link_holding_the_raw_id_waits():
    """The id was given to another song, so the catalog song's link to it is
    dangling: it is not this song's, and no other may link the id."""
    before = [_chart("top40", ("7", "Gone", "Away"), ("8", "QR Act", "Song"))]
    catalog = _catalog(before, ("1", [], [("top40", "7")]))
    datasets = [_chart("top40", ("7", "PM Act", "Tune"), ("8", "QR Act", "Song"))]
    tracks = [
        _track("P.M. Act", "Tune", top40=7),
        _track("Q.R. Act", "Song", top40=8),
    ]

    result = _seed(datasets, tracks, catalog)

    assert _waiting(result) == {
        ("P.M. Act", "Tune"): "a catalog link needs re-linking first"
    }
    assert _placed(result) == [("Q.R. Act", "Song")]


def test_a_broken_link_in_the_same_chart_waits():
    """Resolution holds a chart back while any of its links dangles."""
    before = [
        _chart("top40", ("7", "Gone", "Away")),
        _chart("top100", ("3", "PM Act", "Tune")),
    ]
    catalog = _catalog(before, ("1", [], [("top40", "7"), ("top100", "3")]))
    datasets = [_chart("top40", ("8", "PM Act", "Tune")), before[1]]

    result = _seed(datasets, [_track("P.M. Act", "Tune", top40=8, top100=3)], catalog)

    assert _waiting(result) == {
        ("P.M. Act", "Tune"): "a catalog link needs re-linking first"
    }


def test_a_name_that_matches_nothing_waits():
    track = _track("P.M. Act", "Tune", top40=1)
    (entry,) = _entries(MEDLEY, [track], answers={("P.M. Act", "Tune"): True})

    result = propose(
        EMPTY, MEDLEY, [replace(entry, title="???")], [track], "recording", log
    )

    assert _waiting(result) == {("P.M. Act", "???"): "its name matches nothing"}


def test_placed_tracks_get_at_least_the_tag():
    raws = [
        ("1", "PM Act", "Tune"),
        ("2", "QR Act", "Song"),
        ("3", "ST Act", "One"),
        ("4", "ST Act", "Two"),
        ("5", "Else", "Nothing"),
        ("6", "UV Act", "Mine"),
    ]
    datasets = [_chart("top40", *raws), _chart("top100", *raws[:2])]
    catalog = _catalog(datasets, ("4", [], [("top100", "2")]))
    tracks = [
        _track("P.M. Act", "Tune (radio edit)", top40=1, top100=1),
        _track("PM Act & X", "Tune", top40=1),
        _track("Q.R. Act", "Song", top40=2, top100=2),
        _track("S.T. Act", "One / Two", top40="3 4"),
        _track("UV Act", "Mine", top40=5),
        _track("QR Act", "Song"),
    ]
    answers = {
        ("S.T. Act", "One / Two"): [("top40", "3"), ("top40", "4")],
        ("UV Act", "Mine"): True,
    }

    result = _seed(datasets, tracks, catalog, answers=answers)

    assert sorted(_placed(result)) == sorted((t.artist, t.title) for t in tracks[:5])
    for track in tracks[:5]:
        after = _positions(datasets, result.catalog, track)
        for chart, tagged in track.tagged.items():
            assert tagged <= after[chart], track


def test_candidates_of_equally_named_raw_songs_share_one_catalog_song():
    """Two catalog songs linking raw songs of one name would leave that name
    to neither."""
    datasets = [
        _chart("top40", ("7", "PM Act", "Tune")),
        _chart("top100", ("3", "PM Act", "Tune")),
    ]
    tracks = [
        _track("P.M. Act", "Tune", top40=7),
        _track("PM Act & X", "Tune", top100=3),
    ]

    result = _seed(datasets, tracks)

    assert [p.song for p in result.placed] == ["@1", "@1"]


def test_an_answer_the_catalog_already_carries_out_is_placed():
    """Even where placing it now would touch two catalog songs."""
    datasets = [
        _chart("top40", ("7", "PM Act", "Tune")),
        _chart("top100", ("3", "PM Act", "Tune")),
    ]
    track = _track("P.M. Act", "Tune", top40=7)
    entries = _entries(datasets, [track], answers={("P.M. Act", "Tune"): True})
    catalog = _catalog(
        datasets,
        ("1", [("P.M. Act", "Tune")], [("top40", "7")]),
        ("2", [], [("top100", "3")]),
    )

    result = propose(catalog, datasets, entries, [track], "recording", log)

    assert [p.song for p in result.placed] == ["@1"]
    assert result.catalog is catalog


def test_loss_through_a_shorter_title_withdraws_only_its_own_song():
    datasets = [
        _chart(
            "top40",
            ("1", "PM Act", "Tune"),
            ("2", "Else", "Nothing"),
            ("3", "QR Act", "Song"),
        )
    ]
    tracks = [
        _track("PM Act", "Tune", top40=2),
        _track("PM Act", "Tune (radio edit)"),
        _track("Q.R. Act", "Song", top40=3),
    ]
    answers = {("PM Act", "Tune"): True, ("Q.R. Act", "Song"): True}

    result = _seed(datasets, tracks, answers=answers)

    assert _waiting(result) == {("PM Act", "Tune"): LOSES}
    assert _placed(result) == [("Q.R. Act", "Song")]


def test_loss_of_another_catalog_song_withdraws_the_one_that_took_the_link():
    """Song 9 finds raw song 1 by its own name until something links it."""
    datasets = [
        _chart("top40", ("1", "Shown", "Name 9"), ("3", "QR Act", "Song")),
        _chart("top100", ("5", "Else", "Nothing")),
    ]
    catalog = _catalog(datasets, ("9", [("Own", "Spelling")], [("top100", "5")]))
    tracks = [
        _track("Shown feat. X", "Name 9", top40=1),
        _track("Own", "Spelling", top100=5),
        _track("Q.R. Act", "Song", top40=3),
    ]

    result = _seed(datasets, tracks, catalog)

    assert _waiting(result) == {("Shown feat. X", "Name 9"): LOSES}
    assert _placed(result) == [("Q.R. Act", "Song")]
