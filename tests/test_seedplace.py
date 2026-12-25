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
from beetsplug.hitlisttag.seedfile import Entry, update
from beetsplug.hitlisttag.seedplace import propose as _propose
from beetsplug.hitlisttag.variants import resolve

log = logging.getLogger("test.seedplace")

HITLISTS = {"top40": ["year"], "top100": ["year"]}
EMPTY = Catalog({}, Path("mem"))
JOINS = "joins separate songs"
LOSES = "another track would lose history"
REFUSED = "an answer rules this out"
ALPHA, BETA = ("Alpha", "One"), ("Beta", "Two")
TUNE, EDIT = ("P.M. Act", "Tune"), ("P.M. Act", "Tune (radio edit)")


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


def propose(catalog, datasets, entries, tracks, variants, log, **kwargs):
    """The real thing, checked for what holds of every proposal."""
    result = _propose(catalog, datasets, entries, tracks, variants, log, **kwargs)
    for placement in result.placed:
        links = result.catalog.songs[placement.song.removeprefix("@")].links
        assert {*placement.raws} <= {(link.chart, link.song) for link in links}
        after = _positions(datasets, result.catalog, placement, variants)
        for chart, tagged in _tagged(datasets, placement.raws).items():
            assert tagged <= after[chart], placement
    for one in [*result.placed, *result.waiting]:
        assert (one.artist, one.title) == (one.entry.artist, one.entry.title)
        assert any(one.entry is entry for entry in entries)
    _no_tag_lost(catalog, datasets, entries, tracks, variants, result)
    return result


def _no_tag_lost(catalog, datasets, entries, tracks, variants, result):
    """``chartsgen`` replaces a chart where it finds something, and leaves it
    alone where it finds nothing."""
    placed = {id(p.entry) for p in result.placed} | {id(e) for e in entries if e.placed}
    for track in tracks:
        before = _positions(datasets, catalog, track, variants)
        after = _positions(datasets, result.catalog, track, variants)
        answered = [
            e for e in entries if e.answer is not None and _name(e) == _name(track)
        ]
        charts = live_charts(datasets)
        own = any(
            id(e) in placed and _chose(e, chart, raw) and at in track.tagged[chart]
            for e in answered
            for chart in e.charts.keys() & track.tagged.keys()
            for raw, _ in e.charts[chart]
            for axes, n in charts[chart].placements.get(raw, [])
            for at in [((axes["year"],), n)]
        )
        for chart, tagged in track.tagged.items():
            dropped = tagged - after.get(chart, tagged)
            if not dropped & before.get(chart, tagged):
                continue
            songs = charts[chart]
            settled = {}
            for at in tagged:
                cited = {
                    f"{songs.songs[raw].artist} - {songs.songs[raw].title}"
                    for raw, places in songs.placements.items()
                    if at in {((axes["year"],), n) for axes, n in places}
                }
                if cited:
                    settled[at] = any(
                        label in cited
                        and (id(e) in placed or not _chose(e, chart, raw))
                        for e in answered
                        for raw, label in e.charts.get(chart, [])
                    )
            whole = all(settled.values()) if settled else own
            for at in dropped & before.get(chart, tagged):
                assert settled.get(at, whole), (track, chart, at)


def _name(one):
    return Alias(one.artist, one.title).key()


def _chose(entry, chart, raw):
    if isinstance(entry.answer, list):
        return (chart, raw) in entry.answer
    return entry.answer


def _tagged(datasets, raws):
    out = {}
    for chart, raw in raws:
        placements = live_charts(datasets)[chart].placements[raw]
        at = {((axes["year"],), position) for axes, position in placements}
        out.setdefault(chart, set()).update(at)
    return out


def _facts(results):
    """Placements or waiting entries without the entry they are about, or the
    track that would lose."""
    return [
        tuple(v for k, v in vars(one).items() if k not in ("entry", "loser"))
        for one in results
    ]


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
    assert _facts(result.placed) == [
        ("P.M. Act", "Tune (radio edit)", "@1", raws, False)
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

    assert _facts(result.waiting) == [("P.M. Act", "Tune", JOINS, [])]
    assert result.catalog is catalog


# Two songs share the tag's positions.
MEDLEY = [_chart("top40", ("1", "PM Act", "Tune"), ("2", "PM Act", "Flip"))]


def test_list_answer_may_link_two_raw_songs_of_one_chart():
    track = _track("P.M. Act", "Tune / Flip", top40="1 2")
    refs = [("top40", "1"), ("top40", "2")]

    result = _seed(MEDLEY, [track], answers={("P.M. Act", "Tune / Flip"): refs})

    assert _songs(result) == {"1": ([("P.M. Act", "Tune / Flip")], refs)}
    assert _facts(result.placed) == [("P.M. Act", "Tune / Flip", "@1", refs, True)]


def test_list_answer_links_only_the_songs_it_names_under_todays_ids():
    track = _track("P.M. Act", "Tune / Flip", top40="1 2")
    answers = {("P.M. Act", "Tune / Flip"): [("top40", "2")]}
    entries = _entries(MEDLEY, [track], answers=answers)
    reminted = [_chart("top40", ("1", "PM Act", "Flip"), ("2", "PM Act", "Tune"))]

    result = propose(EMPTY, reminted, entries, [track], "recording", log)

    assert [p.raws for p in result.placed] == [[("top40", "1")]]
    assert result.catalog.songs["1"].links[0].title == "Flip"


@pytest.mark.parametrize("edition", [None, False])
def test_yes_wins_over_the_rule_and_no_stops_it(edition):
    """The answer waits only while the other edition's own tag is open."""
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
    answers = {TUNE: True, ("Q.R. Act", "Song"): False, EDIT: edition}

    result = _seed(datasets, tracks, answers=answers)

    if edition is None:
        assert result.placed == []
        assert _waiting(result) == {TUNE: LOSES, EDIT: LOSES}
        return
    assert _songs(result) == {"1": ([TUNE], [("top40", "1")])}
    assert [p.by_answer for p in result.placed] == [True]
    assert result.waiting == []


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

    assert _facts(result.waiting) == [("P.M. Act", "Tune", JOINS, ["@1", "@2"])]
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
    assert _facts(result.waiting) == [(*edit, LOSES, [])]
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

    assert _facts(result.waiting) == [("P.M. Act", "Tune", reason, [])]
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
    assert _facts(unmarked.placed) == _facts(first.placed)
    assert unmarked.catalog is first.catalog
    # A mark the catalog doesn't bear out says nothing.
    assert _facts(fresh.placed) == _facts(first.placed)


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
    """``propose`` above checks it for every other library of this file."""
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


SAME_NAME = [_chart("top40", ("1", "PM Act", "Tune"), ("2", "PM Act", "Tune"))]
TWO_NAMES = [_chart("top40", ("1", "Aa", "Xx"), ("2", "Bb", "Yy"))]


@pytest.mark.parametrize(
    "datasets, names, linked, reason",
    [
        # equally named raw songs answered for two tracks
        (SAME_NAME, (ALPHA, BETA), [], JOINS),
        # two editions that share the shorter title: either alone would give
        # the other its song
        (TWO_NAMES, (TUNE, EDIT), [], LOSES),
        # and where each has its own catalog song
        (SAME_NAME, (ALPHA, BETA), ["1", "2"], JOINS),
        (TWO_NAMES, (TUNE, EDIT), ["1", "2"], LOSES),
    ],
)
def test_answers_do_not_join_songs_together(datasets, names, linked, reason):
    catalog = _catalog(datasets, *((sid, [], [("top40", sid)]) for sid in linked))
    tracks = [_track(*name, top40=n) for n, name in enumerate(names, 1)]

    result = _seed(datasets, tracks, catalog, answers=dict.fromkeys(names, True))

    assert _facts(result.waiting) == [(*name, reason, []) for name in names]
    assert result.catalog is catalog


@pytest.mark.parametrize("name", [BETA, ("PM Act", "Tune")])
def test_yes_does_not_join_a_second_raw_song_to_a_catalog_song(name):
    """Song 2 is spelled like the linked song 1, or the track is."""
    datasets = (
        SAME_NAME
        if name == BETA
        else [_chart("top40", ("1", "PM Act", "Tune"), ("2", "Else", "Nothing"))]
    )
    catalog = _catalog(datasets, ("1", [], [("top40", "1")]))

    result = _seed(datasets, [_track(*name, top40=2)], catalog, answers={name: True})

    assert _facts(result.waiting) == [(*name, JOINS, [])]


@pytest.mark.parametrize("linked", [[], ["1"], ["1", "2"]])
def test_an_answer_listing_both_songs_joins_them_for_other_answers(linked):
    links = [("top40", sid) for sid in linked]
    catalog = _catalog(TWO_NAMES, ("1", [], links)) if links else EMPTY
    entries = _entries(TWO_NAMES, [_track(*ALPHA, top40="1 2"), _track(*BETA, top40=2)])
    both = [("top40", "1"), ("top40", "2")]
    entries = [
        replace(e, answer=both if e.artist == "Alpha" else True) for e in entries
    ]

    result = propose(catalog, TWO_NAMES, entries, [], "recording", log)

    assert _placed(result) == [ALPHA, BETA]
    assert _songs(result)["1"][1] == both


def test_a_blocked_answer_does_not_vouch_for_a_join():
    datasets = [
        _chart("top40", ("1", "Aa", "Xx"), ("2", "Aa", "Xx")),
        _chart("top100", ("3", "Cc", "Zz"), ("4", "Dd", "Ww")),
    ]
    catalog = _catalog(
        datasets, ("1", [], [("top100", "3")]), ("2", [], [("top100", "4")])
    )
    both = [("top40", "1"), ("top40", "2")]
    listing = _track("List", "All", top40="1 2", top100="3 4")
    tracks = [_track(*ALPHA, top40=1), _track(*BETA, top40=2), listing]
    answers = {
        ALPHA: True,
        BETA: True,
        ("List", "All"): [*both, ("top100", "3"), ("top100", "4")],
    }

    result = _seed(datasets, tracks, catalog, answers=answers)

    assert [(w.reason, w.merge) for w in result.waiting] == [
        (JOINS, []),
        (JOINS, []),
        (JOINS, ["@1", "@2"]),
    ]


def test_a_blocked_answer_does_not_block_its_neighbours():
    datasets = [
        _chart("top40", ("7", "PM Act", "Tune")),
        _chart("top100", ("3", "PM Act", "Other")),
    ]
    catalog = _catalog(
        datasets, ("1", [], [("top40", "7")]), ("2", [], [("top100", "3")])
    )
    tracks = [_track(*ALPHA, top40=7), _track(*BETA, top40=7, top100=3)]

    result = _seed(datasets, tracks, catalog, answers={ALPHA: True, BETA: True})

    assert _placed(result) == [ALPHA]
    assert _facts(result.waiting) == [(*BETA, JOINS, ["@1", "@2"])]


def test_only_the_answers_that_meet_wait():
    """Gamma shares a song with Alpha, but not one that is in dispute."""
    datasets = [*SAME_NAME, _chart("top100", ("3", "Cc", "Zz"))]
    gamma = ("Gamma", "Three")
    tracks = [
        _track(*ALPHA, top40=1, top100=3),
        _track(*BETA, top40=2),
        _track(*gamma, top100=3),
    ]

    result = _seed(datasets, tracks, answers=dict.fromkeys([ALPHA, BETA, gamma], True))

    assert _placed(result) == [gamma]
    assert _waiting(result) == {ALPHA: JOINS, BETA: JOINS}


ONE = [_chart("top40", ("1", "PM Act", "Tune"), ("5", "QR Act", "Song"))]


@pytest.mark.parametrize("answer", [None, True])
def test_no_for_the_shorter_title_leaves_the_alias_its_suffix(answer):
    tracks = [_track(*TUNE, top40=1), _track(*EDIT, top40=1)]

    result = _seed(ONE, tracks, answers={TUNE: False, EDIT: answer})

    assert _songs(result) == {"1": ([EDIT], [("top40", "1")])}
    assert _positions(ONE, result.catalog, tracks[0]) == {}


def test_no_for_an_edition_is_not_undone_by_the_shorter_title():
    """The edition would fall back to the shorter title's alias. Another
    spelling of the song costs nothing, so it is placed."""
    other = ("PM Act & X", "Tune")
    tracks = [
        _track(*EDIT, top40=1),
        _track(*TUNE, top40=1),
        _track(*other, top40=1),
    ]

    result = _seed(ONE, tracks, answers={EDIT: False})

    assert _waiting(result) == {TUNE: REFUSED}
    assert _placed(result) == [other]
    assert _positions(ONE, result.catalog, tracks[0]) == {}


@pytest.mark.parametrize("tracked", [True, False])
def test_no_is_not_undone_by_a_raw_songs_name(tracked):
    """Also where the refused track is no longer in the library."""
    datasets = [
        _chart("top40", ("1", "PM Act", "Tune")),
        _chart("top100", ("3", "P M Act", "Tune"), ("5", "QR Act", "Song")),
    ]
    no = _track("PM Act", "Tune", top100=3)
    song = _track("Q.R. Act", "Song", top100=5)
    tracks = [no, _track(*TUNE, top40=1, top100=3), song]
    entries = _entries(datasets, tracks, answers={("PM Act", "Tune"): False})

    result = propose(
        EMPTY, datasets, entries, tracks if tracked else tracks[1:], "recording", log
    )

    assert _waiting(result) == {TUNE: REFUSED}
    assert _placed(result) == [("Q.R. Act", "Song")]


def test_list_answer_does_not_get_the_song_it_left_out():
    """Another answer puts it in the same catalog song; that one is placed."""
    datasets = [
        _chart("top40", ("1", "PM Act", "Tune")),
        _chart("top100", ("3", "PM Act", "Flop")),
    ]
    tracks = [
        _track(*ALPHA, top40=1, top100=3),
        _track(*BETA, top40=1, top100=3),
    ]

    result = _seed(datasets, tracks, answers={ALPHA: [("top40", "1")], BETA: True})

    assert _placed(result) == [BETA]
    assert _waiting(result) == {ALPHA: REFUSED}


@pytest.mark.parametrize("split", [False, True])
def test_an_answer_whose_song_brings_a_refused_one_waits(split):
    """The refused raw song has the chosen one's name, so the fallback finds
    it. The refusal is a list that leaves it out, or a ``no`` of its own."""
    datasets = [
        _chart("top40", ("1", "PM Act", "Tune")),
        _chart("top100", ("3", "PM Act", "Tune")),
    ]
    track = _track(*ALPHA, top40=1, top100=3)
    if split:
        entries = [
            *_entries(datasets, [_track(*ALPHA, top40=1)], answers={ALPHA: True}),
            *_entries(datasets, [_track(*ALPHA, top100=3)], answers={ALPHA: False}),
        ]
    else:
        entries = _entries(datasets, [track], answers={ALPHA: [("top40", "1")]})
    entries += _entries(datasets, [_track(*BETA, top40=1)], answers={BETA: True})

    result = propose(EMPTY, datasets, entries, [track], "recording", log)

    assert _placed(result) == [BETA]
    assert _waiting(result) == {ALPHA: REFUSED}


def test_a_song_another_answer_chose_is_not_refused():
    datasets = [
        _chart("top40", ("1", "PM Act", "Tune")),
        _chart("top100", ("3", "PM Act", "Flop")),
    ]
    both, one = _track(*ALPHA, top40=1, top100=3), _track(*ALPHA, top100=3)
    entries = [
        *_entries(datasets, [both], answers={ALPHA: [("top40", "1")]}),
        *_entries(datasets, [one], answers={ALPHA: True}),
    ]

    result = propose(EMPTY, datasets, entries, [both], "recording", log)

    assert _placed(result) == [ALPHA, ALPHA]


def test_a_refused_song_the_track_has_today_blocks_nothing():
    track, other = _track("PM Act", "Tune", top40=1), ("PM Act & X", "Tune")
    (entry,) = _entries(ONE, [_track(*other, top40=1)])
    no = replace(entry, artist="PM Act", answer=False)

    result = propose(EMPTY, ONE, [no, entry], [track], "recording", log)

    assert _placed(result) == [other]


def test_refused_song_no_longer_ambiguous_is_not_gained():
    """Song 9's name fits two raw songs, so it finds neither, until one of them
    is linked elsewhere."""
    datasets = [
        _chart(
            "top40",
            ("1", "Shown", "Name 9"),
            ("2", "Shown", "Name 9"),
            ("5", "QR Act", "Song"),
        ),
        _chart("top100", ("5", "Else", "Nothing")),
    ]
    catalog = _catalog(datasets, ("9", [("Own", "Spelling")], [("top100", "5")]))
    clear = ("Shown feat. X", "Name 9")
    tracks = [
        _track("Own", "Spelling", top40=1, top100=5),
        _track(*clear, top40=2),
        _track("Q.R. Act", "Song", top40=5),
    ]

    result = _seed(datasets, tracks, catalog, answers={("Own", "Spelling"): False})

    assert _waiting(result) == {clear: REFUSED}
    assert _placed(result) == [("Q.R. Act", "Song")]


def _shared(*raws, **years):
    """top40 with several songs in an entry; y1990={position: "id id"}"""
    songs = {raw[0]: Song(*raw) for raw in raws}
    editions = [
        Edition(
            {"year": int(year[1:])},
            100,
            [
                ChartEntry(at, [songs[sid] for sid in ids.split()], {})
                for at, ids in entries.items()
            ],
        )
        for year, entries in years.items()
    ]
    return [HitlistData("top40", songs, editions, Path())]


@pytest.mark.parametrize("by_rule", [False, True])
def test_no_track_changes_song_at_the_same_position(by_rule):
    """Songs 1 and 2 share an entry, so the untagged track would keep its
    position while it goes from one song to the other."""
    if by_rule:
        edit = ("P.M. Act", "Tune (single mix)")
        datasets = _shared(
            ("1", "P.M. Act", "Tune"),
            ("2", "PM Act", "Tune (album version)"),
            ("3", *edit),
            ("4", *edit),
            y1990={5: "1 2", 8: "3", 9: "4"},
            y1991={7: "2"},
        )
    else:
        edit = EDIT
        datasets = _shared(
            ("1", "P.M. Act", "Tune"),
            ("2", "P.M. Act", "Flip"),
            y1990={5: "1 2"},
            y1991={7: "2"},
        )
    track = Track(*edit, {"top40": {((1990,), 5), ((1991,), 7)}})
    answers = {} if by_rule else {edit: True}

    result = _seed(datasets, [track, _track(*TUNE)], answers=answers)

    assert _waiting(result) == {edit: LOSES}
    assert result.catalog is EMPTY


def test_a_marked_entry_that_no_longer_helps_its_track_is_placed_again():
    """Placed under the shorter title, which ``strict`` never tries."""
    track = _track(*EDIT, top40=1)
    (entry,) = _entries(ONE, [track])
    first = propose(EMPTY, ONE, [entry], [track], "recording", log)
    marked = replace(entry, placed="@1")

    same = propose(first.catalog, ONE, [marked], [track], "recording", log)
    strict = propose(first.catalog, ONE, [marked], [track], "strict", log)

    assert (same.placed, same.waiting) == ([], [])
    assert _placed(strict) == [EDIT]
    assert _positions(ONE, strict.catalog, track, "strict") == track.tagged


def test_a_given_bind_report_is_used(monkeypatch):
    """Binding again would log each dangling link a second time."""
    track = _track(*TUNE, top40=1)
    entries = _entries(ONE, [track])
    report = bind_links(EMPTY, ONE, log)
    monkeypatch.setattr("beetsplug.hitlisttag.seedplace.bind_links", None)

    result = propose(EMPTY, ONE, entries, [track], "recording", log, report=report)

    assert _placed(result) == [TUNE]


BOTH = [("top40", "1"), ("top40", "2")]


@pytest.mark.parametrize("answer", [None, True])
def test_only_an_answer_extends_a_song_that_links_two_of_a_chart(answer):
    datasets = [_chart("top40", ("1", "PM Act", "Tune"), ("2", "Else", "Nothing"))]
    catalog = _catalog(datasets, ("1", [], BOTH))

    result = _seed(datasets, [_track(*TUNE, top40=1)], catalog, answers={TUNE: answer})

    assert _placed(result) == ([TUNE] if answer else [])
    assert _waiting(result) == ({} if answer else {TUNE: JOINS})


def test_the_answer_on_the_linked_song_does_not_wait_for_the_other():
    """They share song 3; it is Beta that would bring song 2 to song 1."""
    datasets = [*TWO_NAMES, _chart("top100", ("3", "Cc", "Zz"))]
    catalog = _catalog(datasets, ("1", [], [("top40", "1")]))
    tracks = [_track(*ALPHA, top40=1, top100=3), _track(*BETA, top40=2, top100=3)]

    result = _seed(datasets, tracks, catalog, answers={ALPHA: True, BETA: True})

    assert _placed(result) == [ALPHA]
    assert _waiting(result) == {BETA: JOINS}


def test_contradicting_answers_still_refuse():
    """Nothing says the ``yes`` is the right one."""
    entries = _entries(ONE, [_track(*TUNE, top40=1), _track(*EDIT, top40=1)])
    clear, asked = sorted(entries, key=lambda e: e.title == "Tune")

    result = propose(
        EMPTY,
        ONE,
        [clear, replace(asked, answer=True), replace(asked, answer=False)],
        [],
        "recording",
        log,
    )

    assert _songs(result) == {"1": ([EDIT], [("top40", "1")])}


def test_a_refused_song_stays_refused_when_another_is_gone():
    entries = _entries(ONE, [_track(*TUNE, top40=1), _track(*EDIT, top40=1)])
    clear, asked = sorted(entries, key=lambda e: e.title == "Tune")
    shown = [("99", "Long - Gone"), *asked.charts["top40"]]
    no = replace(asked, answer=False, charts={"top40": shown})

    result = propose(EMPTY, ONE, [clear, no], [], "recording", log)

    assert _songs(result) == {"1": ([EDIT], [("top40", "1")])}


def test_no_track_loses_a_position_to_a_better_one():
    """Joined, the two songs have two positions in one edition; the tag holds
    the better one."""
    datasets = [_chart("top40", ("1", "Aa", "Xx"), ("2", "Bb", "Yy"))]
    tracks = [_track(*ALPHA, top40="1 2"), _track("Bb", "Yy")]

    result = _seed(datasets, tracks, answers={ALPHA: BOTH})

    assert _waiting(result) == {ALPHA: LOSES}


def test_a_song_named_like_the_costly_one_is_not_blamed():
    """Song 9 is displayed as a raw song that another placement links."""
    datasets = [
        _chart("top40", ("3", "PM Act", "Tune"), ("4", "P.M. Act", "Tune")),
        _chart("top100", ("5", "PM Act", "Tune"), ("1", "Shown", "Name 9")),
    ]
    catalog = _catalog(datasets, ("9", [], [("top100", "5")]))
    other = ("Shown feat. X", "Name 9")
    tracks = [
        _track(*TUNE, top100=5),
        _track("PM Act", "Tune", top100=5),
        _track(*other, top100=1),
    ]

    result = _seed(datasets, tracks, catalog)

    assert _waiting(result) == {TUNE: LOSES}
    assert _placed(result) == [other]


def test_loss_of_a_name_only_a_broken_link_records_is_blamed():
    """Song 9 finds raw song 1 by the name of a link that lost its own."""
    old = [
        _chart("top40", ("1", "Shown", "Thing"), ("3", "QR Act", "Song")),
        _chart("top100", ("8", "Shown", "Thing")),
    ]
    catalog = _catalog(old, ("9", [("Own", "Spelling")], [("top100", "8")]))
    datasets = [old[0], _chart("top100", ("5", "Else", "Nothing"))]
    tracks = [
        _track("Own", "Spelling"),
        _track("Shown feat. X", "Thing", top40=1),
        _track("Q.R. Act", "Song", top40=3),
    ]

    result = _seed(datasets, tracks, catalog)

    assert _waiting(result) == {("Shown feat. X", "Thing"): LOSES}
    assert _placed(result) == [("Q.R. Act", "Song")]


@pytest.mark.parametrize("order", [1, -1])
def test_a_costly_answer_does_not_hold_up_a_harmless_one(order):
    """Both are about song 2, but only one takes a name from song 1."""
    costly = ("PM Act", "Tune")
    tracks = [
        _track(*costly, top40=2),
        _track("PM Act", "Tune (radio edit)"),
        _track(*ALPHA, top40=2),
    ][::order]

    result = _seed(OWN, tracks, answers={costly: True, ALPHA: True})

    assert _placed(result) == [ALPHA]
    assert _waiting(result) == {costly: LOSES}


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("linked", [[], ["1", "2"]])
def test_a_meeting_of_answers_does_not_hold_up_a_bystander(linked, order):
    """Gamma and Beta would bring songs 1 and 2 together; Alpha only shares
    song 1 with Gamma."""
    datasets = [*TWO_NAMES, _chart("top100", ("3", "Cc", "Zz"))]
    catalog = _catalog(datasets, *((sid, [], [("top40", sid)]) for sid in linked))
    gamma = ("Gamma", "Three")
    tracks = [
        _track(*ALPHA, top40=1),
        _track(*gamma, top40=1, top100=3),
        _track(*BETA, top40=2, top100=3),
    ][::order]
    entries = _entries(
        datasets, tracks, catalog, answers=dict.fromkeys([ALPHA, BETA, gamma], True)
    )

    result = propose(catalog, datasets, entries[::order], tracks, "recording", log)

    assert _placed(result) == [ALPHA]
    assert _waiting(result) == {BETA: JOINS, gamma: JOINS}


@pytest.mark.parametrize("order", [1, -1])
def test_answers_that_only_together_cost_a_track_both_wait(order):
    """Each is fine alone. Together they give one catalog song two names that
    fit different raw songs, which costs a third track its place."""
    datasets = [
        _chart("top40", ("1", "Cc", "Zz")),
        _chart("top100", ("3", *ALPHA), ("4", *BETA)),
    ]
    tracks = [_track(*ALPHA, top40=1), _track(*BETA, top40=1)][::order]
    gamma = _track("Gamma", "Three", top40=1)
    tracks.append(gamma)
    answers = dict.fromkeys([ALPHA, BETA, ("Gamma", "Three")], True)
    entries = _entries(datasets, tracks, answers=answers)

    result = propose(EMPTY, datasets, entries[::order], tracks, "recording", log)

    assert _placed(result) == [("Gamma", "Three")]
    assert _waiting(result) == {ALPHA: LOSES, BETA: LOSES}


# An answer that costs the untagged edition its song, and so takes the answers
# on song 3 with it.
COSTLY = ("PM Act", "Tune")
COSTING = _chart("top100", ("3", "Cc", "Zz"), ("4", *COSTLY), ("5", "Dd", "Ww"))
COST = [_track(*COSTLY, top100=3), _track("PM Act", "Tune (radio edit)")]


def test_answers_held_up_for_different_reasons_are_told_apart():
    datasets = [*TWO_NAMES, COSTING]
    gamma, harmless = ("Gamma", "Three"), ("Harmless", "Four")
    tracks = [
        *COST,
        _track(*harmless, top100=3),
        _track(*ALPHA, top40=1),
        _track(*gamma, top40=1, top100=5),
        _track(*BETA, top40=2, top100=5),
    ]
    names = [COSTLY, harmless, ALPHA, BETA, gamma]

    result = _seed(datasets, tracks, answers=dict.fromkeys(names, True))

    assert _placed(result) == [ALPHA, harmless]
    assert _waiting(result) == {BETA: JOINS, gamma: JOINS, COSTLY: LOSES}


def test_answers_that_only_three_together_conflict():
    """Two by two they fit: Alpha meets the third only through Beta."""
    datasets = [*TWO_NAMES, COSTING]
    edition = ("Beta", "Two (radio edit)")
    tracks = [
        *COST,
        _track(*ALPHA, top40=1, top100=3),
        _track(*BETA, top100=3),
        _track(*edition, top40=2),
    ]
    names = [COSTLY, ALPHA, BETA, edition]
    entries = _entries(datasets, tracks, answers=dict.fromkeys(names, True))

    # The edition's track is gone: its tag would make two of them conflict.
    result = propose(EMPTY, datasets, entries, tracks[:-1], "recording", log)

    assert _placed(result) == [BETA]
    assert _waiting(result) == {ALPHA: JOINS, edition: JOINS, COSTLY: LOSES}


def test_the_answer_that_is_ruled_out_does_not_hold_up_the_other():
    """Beta brings the song that Alpha's list left out, which is Alpha's
    conflict alone."""
    datasets = [*TWO_NAMES, COSTING]
    tracks = [
        *COST,
        _track(*ALPHA, top40=1, top100=3),
        _track(*BETA, top40=1, top100=3),
    ]
    answers = {COSTLY: True, ALPHA: [("top40", "1")], BETA: True}

    result = _seed(datasets, tracks, answers=answers)

    assert _placed(result) == [BETA]
    assert _waiting(result) == {ALPHA: REFUSED, COSTLY: LOSES}


@pytest.mark.parametrize(
    "first, second, apart",
    [
        (("Alpha", "One"), ("Beta", "Two"), ("Gamma", "Three")),
        (("Alpha", "One"), ("Gamma", "Three"), ("Beta", "Two")),
        (("Beta", "Two"), ("Gamma", "Three"), ("Alpha", "One")),
    ],
)
def test_answers_that_meet_only_in_a_track_all_wait(first, second, apart):
    """The untagged track gets one song by its full title and the other by the
    shorter one. In two catalog songs, it would keep only the first."""
    datasets = [
        _chart("top40", ("3", "PM Act", "Tune (radio edit)")),
        _chart("top100", ("2", "PM Act", "Tune")),
    ]
    tracks = [
        _track("PM Act", "Tune (radio edit)"),
        _track(*first, top100=2),
        _track(*second, top100=2),
        _track(*apart, top40=3),
    ]
    names = [first, second, apart]

    result = _seed(datasets, tracks, answers=dict.fromkeys(names, True))

    assert result.placed == []
    assert _waiting(result) == dict.fromkeys(names, LOSES)


@pytest.mark.parametrize("linked", [[], ["1", "2"]])
def test_a_waiting_answer_shows_what_is_wrong_with_it_alone(linked):
    """Beside Beta it joins songs, but without Beta it still costs a track."""
    datasets = [*TWO_NAMES, COSTING]
    catalog = _catalog(datasets, *((sid, [], [("top40", sid)]) for sid in linked))
    tracks = [
        _track(*COSTLY, top40=1, top100=3),
        COST[1],
        _track(*BETA, top40=2, top100=3),
    ]
    names = [COSTLY, BETA]

    result = _seed(datasets, tracks, catalog, answers=dict.fromkeys(names, True))

    assert _placed(result) == [BETA]
    assert _facts(result.waiting) == [(*COSTLY, LOSES, [])]


@pytest.mark.parametrize(
    "aliases, renamed, named, untagged",
    [
        # it finds the raw song by the name song 9 is shown by
        ([], None, ("Shown", "Name 9"), ("Else", "Nothing")),
        # by the name a link was made with
        ([], ("Aa", "Xx"), ("Aa", "Old"), ("Else", "Nothing")),
        # by its own shorter title, and song 9 by an alias or a linked name
        ([EDIT], None, TUNE, EDIT),
        ([], EDIT, TUNE, EDIT),
    ],
)
def test_a_track_between_two_answers_holds_up_only_one(
    aliases, renamed, named, untagged
):
    """Alpha takes a raw song from the track, which finds song 9 first. That is
    no reason for Beta, on song 9, to wait."""
    datasets = [
        _chart("top40", ("3", "Else", "Nothing")),
        _chart("top100", ("2", *named)),
    ]
    old = _chart("top2000", ("1", "Aa", "Old"))
    now = _chart("top2000", ("1", *(renamed or ("Aa", "Old"))))
    for chart in (old, now):  # still the same raw song by its source id
        chart.editions[0].entries[0].source_ids["title"] = "7"
    links = [("top40", "3"), *([("top2000", "1")] if renamed else [])]
    catalog = _catalog([*datasets, old], ("9", aliases, links))
    tracks = [_track(*untagged), _track(*ALPHA, top100=2), _track(*BETA, top40=3)]

    result = _seed(
        [*datasets, now], tracks, catalog, answers=dict.fromkeys([ALPHA, BETA], True)
    )

    assert _placed(result) == [BETA]
    assert _waiting(result) == {ALPHA: LOSES}


def test_an_answer_is_ruled_out_whatever_is_tried_beside_it():
    """The refused edition gets song 5 by its shorter title, unless its full
    one has a song of its own. Gamma's would be that, but Gamma waits."""
    datasets = [
        _chart(
            "top40",
            ("1", "Aa", "Xx"),
            ("2", "Bb", "Yy"),
            ("3", *EDIT),
            ("4", "Cc", "Zz"),
        ),
        _chart("top100", ("5", "Dd", "Ww"), ("7", "Ee", "Vv")),
    ]
    gamma, delta = ("Gamma", "Three"), ("Delta", "Four")
    tracks = [
        _track(*TUNE, top40=1, top100=5),
        _track(*ALPHA, top40=2, top100=5),
        _track(*gamma, top40=3, top100=7),
        _track(*delta, top40=4, top100=7),
    ]
    answers = dict.fromkeys([TUNE, ALPHA, gamma, delta], True)
    refused = _entries(datasets, [_track(*EDIT, top100=5)], answers={EDIT: False})
    entries = refused + _entries(datasets, tracks, answers=answers)

    result = propose(EMPTY, datasets, entries, tracks, "recording", log)

    assert _placed(result) == [ALPHA]
    assert _waiting(result)[TUNE] == REFUSED
    assert _waiting(result)[gamma] == _waiting(result)[delta] == JOINS


OTHER = ("Else", "Nothing")
TAGGED = [_chart("top40", ("1", "PM Act", "Tune"), ("2", *OTHER), ("3", "Cc", "Zz"))]


@pytest.mark.parametrize("answer", [None, True])
@pytest.mark.parametrize("title", ["Tune", "Tune (single mix)"])
def test_a_placement_does_not_let_chartsgen_replace_another_tag(title, answer):
    """``chartsgen`` finds nothing for the other track, so it keeps its tag;
    the alias would make it find song 1."""
    edit, other = ("P.M. Act", "Tune (radio edit)"), ("P.M. Act", title)
    tracks = [_track(*edit, top40=1), _track(*other, top40=2)]

    result = _seed(TAGGED, tracks, answers={edit: answer})

    assert result.placed == []
    assert _waiting(result)[edit] == LOSES
    (loser,) = [w.loser for w in result.waiting if w.reason == LOSES]
    assert loser == f"P.M. Act - {title}"


@pytest.mark.parametrize("refusal", [False, [("top100", "5")]])
def test_a_refused_tag_is_no_loss(refusal):
    """A ``no``, or a list that leaves the song out."""
    datasets = [*TAGGED, _chart("top100", ("5", "Dd", "Ww"))]
    tracks = [
        _track(*EDIT, top40=1),
        _track(*TUNE, top40=2, **({"top100": 5} if refusal else {})),
    ]

    result = _seed(datasets, tracks, answers={TUNE: refusal})

    assert _placed(result) == ([TUNE, EDIT] if refusal else [EDIT])
    assert _positions(datasets, result.catalog, tracks[1])["top40"] == {((1990,), 1)}


def test_part_of_a_tag_refused_leaves_the_rest_a_loss():
    entries = _entries(TAGGED, [_track(*TUNE, top40=2)], answers={TUNE: False})
    tracks = [_track(*EDIT, top40=1), _track(*TUNE, top40="2 3")]
    entries = update(
        entries,
        scan(
            tracks,
            live_charts(TAGGED),
            CatalogIndex.from_datasets(TAGGED, EMPTY, log),
            HITLISTS,
            "recording",
        ).candidates,
        EMPTY,
        live_charts(TAGGED),
    )

    result = propose(EMPTY, TAGGED, entries, tracks, "recording", log)

    assert _waiting(result)[EDIT] == LOSES


def test_an_answer_speaks_only_for_the_copy_it_is_about():
    """Copies of a track with different tags each have an entry; the open one
    counts as another track."""
    tracks = [_track(*TUNE, top40=1), _track(*TUNE, top40=2)]
    first, second = _entries(TAGGED, tracks)

    yes = replace(first, answer=True)
    alone = propose(EMPTY, TAGGED, [yes, second], tracks, "recording", log)
    no = replace(second, answer=False)
    both = propose(EMPTY, TAGGED, [yes, no], tracks, "recording", log)

    assert _facts(alone.waiting)[0] == (*TUNE, LOSES, [])
    assert alone.placed == []
    assert _placed(both) == [TUNE]


def test_an_answer_may_cost_its_own_track_a_position_without_a_song():
    track = _track(*TUNE, top40="1 99")
    other = _track(*EDIT, top40="99")

    result = _seed(TAGGED, [track], answers={TUNE: True})
    waiting = _seed(TAGGED, [track, other], answers={TUNE: True})

    assert _placed(result) == [TUNE]
    assert _waiting(waiting) == {TUNE: LOSES}


@pytest.mark.parametrize("answer", [None, True])
def test_only_an_answer_costs_a_track_its_chart_without_songs(answer):
    """No entry can ask about top100, whose tagged position names no song, and
    the placement makes ``chartsgen`` find another one there."""
    datasets = [ONE[0], _chart("top100", ("5", "PM Act", "Tune"))]
    copy = _track(*TUNE, top100=99)

    def waiting(*tracks):
        return _waiting(_seed(datasets, [*tracks], answers={TUNE: answer}))

    assert waiting(_track(*TUNE, top40=1, top100=99)) == (
        {} if answer else {TUNE: LOSES}
    )
    assert waiting(_track(*TUNE, top40=1), copy) == {TUNE: LOSES}


def test_an_answer_may_cost_its_own_track_the_worse_of_two_positions():
    """Both songs chart in one edition, and a tag holds one position of it."""
    result = _seed(MEDLEY, [_track(*ALPHA, top40="1 2")], answers={ALPHA: BOTH})

    assert _placed(result) == [ALPHA]


def test_a_tag_chartsgen_replaces_already_is_no_loss():
    datasets = [_chart("top40", ("1", "PM Act", "Tune"), ("2", *OTHER))]
    tracks = [_track("PM Act", "Tune", top40=2), _track(*TUNE, top40=1)]

    result = _seed(datasets, tracks)

    assert _placed(result) == [TUNE]
    assert _waiting(result) == {("PM Act", "Tune"): "chartsgen finds other positions"}


def test_a_tag_is_compared_by_the_charts_own_axes():
    """The axes of an edition are in the configured order, not sorted."""
    songs = {"1": Song("1", "PM Act", "Tune")}
    editions = [
        Edition({"year": 1990, "week": week}, 40, [ChartEntry(5, [songs["1"]], {})])
        for week in (1, 2)
    ]
    datasets = [HitlistData("top40", songs, editions, Path())]
    raws = {"top40": [("1", "PM Act - Tune")]}
    entries = [Entry("P.M. Act", "Tune", raws, "clear")]
    tag = {"top40": {((1990, 1), 5), ((1990, 2), 5)}}

    result = _propose(EMPTY, datasets, entries, [Track(*TUNE, tag)], "recording", log)

    assert _placed(result) == [TUNE]


@pytest.mark.parametrize("order", [1, -1])
def test_answers_on_a_song_no_name_ties_to_the_costly_one(order):
    """Alpha takes a raw song from the track on song 9; Beta and Delta are on
    song 9 by a raw song whose name matches nothing."""
    datasets = [
        _chart("top40", ("3", "!!!", "Nothing")),
        _chart("top100", ("2", "Shown", "Name 9")),
    ]
    own = ("Own", "Spelling")
    catalog = _catalog(datasets, ("9", [own], [("top40", "3")]))
    delta = ("Delta", "Four")
    names = [ALPHA, *(BETA, delta)[::order]]
    tracks = [
        _track(*own),
        _track(*ALPHA, top100=2),
        *(_track(*name, top40=3) for name in names[1:]),
    ]

    result = _seed(datasets, tracks, catalog, answers=dict.fromkeys(names, True))

    assert _placed(result) == [BETA, delta]
    assert _waiting(result) == {ALPHA: LOSES}
