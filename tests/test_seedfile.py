"""Tests for the review file of seeding the song catalog."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from beetsplug.hitlisttag.catalog import (
    Alias,
    Catalog,
    CatalogSong,
    Link,
    live_charts,
)
from beetsplug.hitlisttag.dataset import Edition, HitlistData, Song
from beetsplug.hitlisttag.dataset import Entry as ChartEntry
from beetsplug.hitlisttag.seed import Candidate
from beetsplug.hitlisttag.seedfile import (
    Entry,
    SeedFileError,
    placed_song,
    placed_songs,
    read_entries,
    rebind,
    update,
    write_entries,
)

EMPTY = Catalog({}, Path("mem"))
SHOWN = "Åse Vink featuring Mo Drie - Wasstraat"


def _live(**charts):
    """chart=[(id, artist, title), ...], each song in the chart once."""
    datasets = []
    for chart, raws in charts.items():
        songs = {raw[0]: Song(*raw) for raw in raws}
        entries = [
            ChartEntry(n, [song], {}) for n, song in enumerate(songs.values(), 1)
        ]
        edition = Edition({"year": 1990}, 100, entries)
        datasets.append(HitlistData(chart, songs, [edition], Path(chart)))
    return live_charts(datasets)


def _entry(
    charts=None, reason="title differs", answer=None, note=None, placed=None, **name
):
    return Entry(
        name.get("artist", "P.M. Act"),
        name.get("title", "Tune"),
        charts or {"top40": [("7", "PM Act - Tune")]},
        reason,
        answer,
        note,
        placed,
    )


def _catalog(*songs):
    """(id, [aliases as (artist, title)], [(chart, raw id)])"""
    built = {
        sid: CatalogSong(
            sid,
            "Shown",
            "Name",
            tuple(Alias(*alias) for alias in aliases),
            tuple(Link(chart, raw, "x", "y") for chart, raw in links),
        )
        for sid, aliases, links in songs
    }
    return Catalog(built, Path("mem"))


def _candidate(options, reason="title differs", artist="P.M. Act", title="Tune"):
    return Candidate(artist, title, options, reason)


TOP40 = [("7", "PM Act", "Tune"), ("8", "PM Act", "Flip")]


def test_round_trip(tmp_path):
    path = tmp_path / "seed.yaml"
    entry = Entry(
        "Åse Vink feat. Mo Drie",
        "Wasstraat (Film mix)",
        {"top40": [("7412", SHOWN)], "top100": [("3310", SHOWN)]},
        "names another version",
        None,
        None,
        None,
    )
    others = [
        _entry(answer=True, title="1999", note="yes"),
        _entry(answer=False, title="No", note="two\nlines: here", placed="@12"),
        _entry(answer=[("top40", "7")], title="Long " * 60 + "end"),
    ]

    write_entries(path, [entry, *others])

    text = path.read_text(encoding="utf-8")
    assert sorted(read_entries(path), key=repr) == sorted([entry, *others], key=repr)
    assert "  answer:\n" in text and "  note:\n" in text
    assert "answer: yes\n" in text and "answer: no\n" in text
    assert "true" not in text and "false" not in text
    assert f"7412 {SHOWN}" in text  # unescaped and on one line
    assert "Long " * 60 + "end" in text
    assert "answer: ['top40:7']" in text


def test_same_content_is_not_written_again(tmp_path):
    path = tmp_path / "seed.yaml"
    write_entries(path, [_entry()])
    before = path.stat()

    write_entries(path, read_entries(path))

    assert path.stat().st_ino == before.st_ino
    assert path.stat().st_mtime_ns == before.st_mtime_ns
    assert list(tmp_path.iterdir()) == [path]


def test_absent_file_is_empty(tmp_path):
    assert read_entries(tmp_path / "seed.yaml") == []


BASE = """\
- artist: P.M. Act
  title: {title}
  charts:
    top40: ["7 PM Act - Tune"]
  reason: title differs
  answer: {answer}
"""


@pytest.mark.parametrize(
    "written, read", [("Yes", True), ('"no"', False), ("", None), ("true", True)]
)
def test_hand_edits(tmp_path, written, read):
    path = tmp_path / "seed.yaml"
    path.write_text(BASE.format(title="1999", answer=written), encoding="utf-8")

    (entry,) = read_entries(path)

    assert (entry.title, entry.answer, entry.note) == ("1999", read, None)


@pytest.mark.parametrize(
    "text, names",
    [
        (BASE.format(title="Tune", answer="maybe"), "P.M. Act - Tune"),
        (BASE.format(title="Tune", answer="[]"), "P.M. Act - Tune"),
        (BASE.format(title="Tune", answer="[top40]"), "P.M. Act - Tune"),
        (BASE.format(title="Tune", answer="") + "  anwser: yes\n", "P.M. Act - Tune"),
        (BASE.format(title="Tune", answer="") + "  answer: yes\n", "twice"),
        (BASE.format(title="", answer=""), "entry 1"),
        (
            BASE.format(title="Tune", answer="").replace("7 PM Act - Tune", "7"),
            "P.M. Act - Tune",
        ),
        ("artist: P.M. Act\n", "list"),
        ("- just text\n", "entry 1"),
        ("- [unclosed\n", "seed.yaml"),
    ],
)
def test_malformed_file(tmp_path, text, names):
    path = tmp_path / "seed.yaml"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(SeedFileError, match=names):
        read_entries(path)


def test_a_list_answer_may_be_written_unquoted(tmp_path):
    path = tmp_path / "seed.yaml"
    path.write_text(BASE.format(title="Tune", answer="[top40:7]"), encoding="utf-8")

    (entry,) = read_entries(path)

    assert entry.answer == [("top40", "7")]


TWO = {"top40": [("7", "PM Act - Tune"), ("8", "PM Act - Flip")]}


def test_yes_needs_a_list_where_several_songs_fit(tmp_path):
    path = tmp_path / "seed.yaml"
    two = BASE.replace('Tune"]', 'Tune", "8 PM Act - Flip"]')

    path.write_text(two.format(title="Tune", answer="yes"), "utf-8")
    with pytest.raises(SeedFileError, match=r"P\.M\. Act - Tune.*list"):
        read_entries(path)

    path.write_text(two.format(title="Tune", answer="[top40:9]"), "utf-8")
    with pytest.raises(SeedFileError, match=r"P\.M\. Act - Tune.*top40:9"):
        read_entries(path)


def test_uncertain_and_unanswered_first():
    placed = _entry(title="A", placed="@1", reason="clear")
    answered = _entry(title="B", answer=False)
    clear = [_candidate({"top40": ["7"]}, "clear", title=title) for title in ("D", "C")]
    uncertain = _candidate({"top40": ["7"]}, title="E")
    catalog = _catalog(("1", [("P.M. Act", "A")], [("top40", "7")]))

    entries = update(
        [placed, answered], [*clear, uncertain], catalog, _live(top40=TOP40)
    )

    assert [e.title for e in entries] == ["E", "C", "D", "B", "A"]


def test_written_order_does_not_depend_on_the_given_one(tmp_path):
    entries = [_entry(title="B", placed="@1"), _entry(title="A")]

    write_entries(tmp_path / "seed.yaml", entries)

    assert [e.title for e in read_entries(tmp_path / "seed.yaml")] == ["A", "B"]


def test_unanswered_entry_is_regenerated_or_dropped():
    old = [_entry(), _entry(title="Gone")]
    candidate = _candidate({"top40": ["7"]}, "artist differs")

    (entry,) = update(old, [candidate], EMPTY, _live(top40=TOP40))

    assert entry == _entry(reason="artist differs")


def test_a_note_on_an_open_entry_is_kept():
    live = _live(top40=TOP40)
    old = [_entry(note="still in doubt")]

    (entry,) = update(old, [_candidate({"top40": ["7"]})], EMPTY, live)

    assert entry.note == "still in doubt"


def test_answered_and_placed_entries_stay_without_a_candidate():
    catalog = _catalog(("1", [("P.M. Act", "B")], [("top40", "7")]))
    old = [_entry(title="A", answer=False), _entry(title="B", placed="@1")]

    assert update(old, [], catalog, _live(top40=TOP40)) == old


def test_covered_candidate_gives_no_entry():
    old = [_entry(answer=False)]
    candidate = _candidate({"top40": ["7"]}, artist="p.m. act", title="TUNE")

    assert update(old, [candidate], EMPTY, _live(top40=TOP40)) == old


def test_placed_mark_follows_the_catalog():
    live = _live(top40=TOP40)
    old = [_entry(reason="clear", placed="@1")]
    candidate = _candidate({"top40": ["7"]}, "clear")
    held = _catalog(("1", [("P.M. Act", "Tune")], [("top40", "7")]))
    merged = _catalog(("4", [("P.M. Act", "Tune")], [("top40", "7")]))
    unnamed = _catalog(("1", [], [("top40", "7")]))

    assert update(old, [], held, live) == old
    assert update(old, [], merged, live) == [replace(old[0], placed="@4")]
    for reverted in (EMPTY, unnamed):
        assert update(old, [candidate], reverted, live) == [_entry(reason="clear")]


def test_placed_song_needs_the_name_and_every_listed_song():
    live = _live(top40=TOP40)
    one = _catalog(("1", [("P.M. Act", "Tune")], [("top40", "7")]))
    other = _catalog(
        ("1", [], [("top40", "7")]),
        ("2", [("P.M. Act", "Tune")], [("top40", "8")]),
    )

    assert placed_song(_entry(), one, live) == "@1"
    assert placed_song(_entry(), other, live) is None
    assert placed_song(_entry(TWO), one, live) is None
    assert placed_song(_entry(TWO, answer=[("top40", "7")]), one, live) == "@1"
    # the alias drops a same-recording suffix; a raw name resolves by itself
    assert placed_song(_entry(title="Tune (radio edit)"), one, live) == "@1"
    linked = _catalog(("1", [], [("top40", "7")]))
    assert placed_song(_entry(artist="PM Act"), linked, live) == "@1"


def test_placed_songs_answers_for_every_entry():
    live = _live(top40=TOP40)
    catalog = _catalog(("1", [("P.M. Act", "Tune")], [("top40", "7")]))

    assert placed_songs([_entry(), _entry(TWO)], catalog, live) == ["@1", None]


def test_answer_survives_new_ids():
    live = _live(top40=[("7", "Other", "Song"), ("70", "PM Act", "Tune")])
    old = [_entry(answer=True)]

    assert rebind(old[0], live) == {"top40": ["70"]}
    assert update(old, [_candidate({"top40": ["70"]})], EMPTY, live) == old


@pytest.mark.parametrize(
    "raws",
    [
        [],
        [("70", "PM Act", "Tune"), ("71", "PM Act", "Tune!")],
    ],
)
def test_rebind_does_not_guess(raws):
    assert rebind(_entry(), _live(top40=raws)) is None


def test_rebind_reads_an_artist_holding_the_separator():
    live = _live(top40=[("70", "Act - Duo", "Tune")])

    assert rebind(_entry({"top40": [("7", "Act - Duo - Tune")]}), live) == {
        "top40": ["70"]
    }


def test_changed_name_reopens():
    live = _live(top40=[("7", "PM Act", "Tune Again")])
    old = [_entry(answer=True, note="checked")]

    entries = update(old, [_candidate({"top40": ["7"]})], EMPTY, live)

    new, kept = entries
    assert kept == old[0]
    assert new.answer is None
    assert new.charts == {"top40": [("7", "PM Act - Tune Again")]}
    assert new.note == "earlier answer: yes for top40 7 PM Act - Tune; checked"
    assert update(entries, [_candidate({"top40": ["7"]})], EMPTY, live) == entries


def test_reopened_entry_asks_every_song_again():
    live = _live(top40=[("7", "PM Act", "Tune")], top100=[("3", "PM Act", "Renamed")])
    charts = {"top40": [("7", "PM Act - Tune")], "top100": [("3", "PM Act - Tune")]}
    old = [_entry(charts, answer=False)]

    new, _ = update(old, [_candidate({"top40": ["7"], "top100": ["3"]})], EMPTY, live)

    assert set(new.charts) == {"top40", "top100"}


def test_later_chart_gets_its_own_entry():
    live = _live(top40=TOP40, top100=[("3", "PM Act", "Tune")])
    old = [_entry(answer=True)]
    candidate = _candidate({"top40": ["7"], "top100": ["3"]})

    new, kept = update(old, [candidate], EMPTY, live)

    assert kept == old[0]
    assert new.charts == {"top100": [("3", "PM Act - Tune")]}
    assert new.note is None


def test_chart_without_dataset_keeps_the_answer():
    live = _live(top100=[("3", "PM Act", "Tune")])
    charts = {"top40": [("7", "PM Act - Tune")], "top100": [("3", "PM Act - Tune")]}
    old = [_entry(charts, answer=True)]

    assert update(old, [_candidate({"top100": ["3"]})], EMPTY, live) == old


def test_placed_mark_survives_a_chart_without_dataset():
    catalog = _catalog(("1", [("P.M. Act", "Tune")], [("top40", "7")]))
    old = [_entry(reason="clear", placed="@1")]
    live = _live(top100=TOP40)

    assert update(old, [], catalog, live) == old
    assert rebind(old[0], live) is None
    assert update(old, [], EMPTY, live) == []


def test_candidates_left_showing_the_same_songs_give_one_entry():
    live = _live(top40=TOP40, top100=[("3", "PM Act", "Tune")])
    old = [_entry(answer=True)]
    candidates = [
        _candidate({"top100": ["3"]}, "clear"),
        _candidate({"top40": ["7"], "top100": ["3"]}, "artist differs"),
    ]

    for order in (candidates, candidates[::-1]):
        new, kept = update(old, order, EMPTY, live)
        assert kept == old[0]
        assert new == _entry({"top100": [("3", "PM Act - Tune")]}, "artist differs")


def test_same_named_songs_of_two_candidates_are_listed_together():
    live = _live(top40=[("7", "PM Act", "Tune"), ("8", "PM Act", "Tune!")])
    candidates = [_candidate({"top40": [raw]}, "clear") for raw in ("7", "8")]

    (entry,) = update([], candidates, EMPTY, live)

    assert entry.charts == {"top40": [("7", "PM Act - Tune"), ("8", "PM Act - Tune!")]}
    assert entry.reason == "several songs fit"


NOTED = BASE.format(title="Tune", answer="")


@pytest.mark.parametrize(
    "text, line",
    [
        (NOTED + "  note: peaked at #3 in 1999\n", 7),
        (BASE.format(title="Tune", answer="yes # only if live"), 6),
        (NOTED + "  note: | # really\n    text\n", 7),
        (NOTED + "  note: |\n    text\n # after the block\n", 9),
        ("# my list\n" + NOTED, 1),
        (NOTED.replace("title: Tune", "title: Song #1"), 2),
    ],
)
def test_a_comment_is_refused(tmp_path, text, line):
    path = tmp_path / "seed.yaml"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(SeedFileError, match=rf"line {line}\b.*quotes"):
        read_entries(path)


@pytest.mark.parametrize(
    "written, note",
    [
        ('"peaked at #3"', "peaked at #3"),
        ("'Åse # 1'", "Åse # 1"),
        (
            "|\n    peaked at #3\n    # still the note",
            "peaked at #3\n# still the note\n",
        ),
        ("number#3", "number#3"),
    ],
)
def test_a_hash_inside_a_value_is_read(tmp_path, written, note):
    path = tmp_path / "seed.yaml"
    path.write_text(NOTED + f"  note: {written}\n", encoding="utf-8")

    (entry,) = read_entries(path)

    assert entry.note == note


def test_a_hash_the_writer_wrote_is_read_back(tmp_path):
    path = tmp_path / "seed.yaml"
    entry = _entry(title="Song #1", note="# 1\nand #2 " + "x " * 80)

    write_entries(path, [entry])

    assert read_entries(path) == [entry]


def _twice(live, old, candidate, catalog=EMPTY):
    """The new entries, which a second run must leave as they are."""
    entries = update(old, [candidate], catalog, live)
    assert update(entries, [candidate], catalog, live) == entries
    return entries


def test_a_note_follows_an_added_chart():
    live = _live(top40=TOP40, top100=[("3", "PM Act", "Tune")])
    old = [_entry(note="in doubt"), _entry(title="Flip", note="other track")]

    other, entry = _twice(live, old, _candidate({"top40": ["7"], "top100": ["3"]}))

    assert (other.note, entry.note) == ("other track", "in doubt")


def test_a_note_follows_a_respelled_song():
    live = _live(top40=[("7", "PM Act", "Tune Again")])
    old = [_entry(note="in doubt")]

    (entry,) = _twice(live, old, _candidate({"top40": ["7"]}))

    assert entry.note == "in doubt"


def test_a_noted_entry_outlasts_its_candidate():
    live = _live(top40=TOP40)
    noted = _entry(reason="clear", note="looked up")
    other = _entry(title="Other")

    (kept,) = update([noted, other], [], EMPTY, live)

    assert kept is noted
    assert kept == _entry(reason="clear", note="looked up")
    # Back again, it is one entry.
    back = update([kept], [_candidate({"top40": ["7"]})], EMPTY, live)
    assert back == [_entry(note="looked up")]


def test_a_noted_entry_whose_note_moved_on_does_not_stay():
    live = _live(top40=TOP40, top100=[("3", "PM Act", "Tune")])
    noted = _entry(note="looked up")
    (entry,) = update(
        [noted], [_candidate({"top40": ["7"], "top100": ["3"]})], EMPTY, live
    )
    assert entry.note == "looked up" and len(entry.charts) == 2


def test_a_note_no_new_entry_takes_stays():
    """The candidate's songs are all answered for, or are others altogether."""
    live = _live(top40=TOP40, top100=[("3", "Else", "Where")])
    answered, noted = _entry(answer=False), _entry(note="looked up")
    entries = update([answered, noted], [_candidate({"top40": ["7"]})], EMPTY, live)
    assert sorted(entries, key=repr) == sorted([answered, noted], key=repr)

    entries = update([noted], [_candidate({"top100": ["3"]})], EMPTY, live)
    assert [e.note for e in entries if e.charts == noted.charts] == ["looked up"]
    assert len(entries) == 2


def test_notes_are_joined_without_repeats():
    live = _live(top40=TOP40, top100=[("3", "PM Act", "Tune")])
    old = [
        _entry(note="one"),
        _entry({"top100": [("3", "PM Act - Tune")]}, note="two"),
        _entry({"top100": [("3", "PM Act - Old")]}, note="one"),
    ]

    (entry,) = _twice(live, old, _candidate({"top40": ["7"], "top100": ["3"]}))

    assert entry.note == "one / two"


@pytest.mark.parametrize("answer", [None, True])
def test_respelled_song_keeps_a_placement_that_holds(answer):
    live = _live(top40=[("7", "PM Act", "Tune Again")])
    catalog = _catalog(("1", [("P.M. Act", "Tune")], [("top40", "7")]))
    old = [_entry(answer=answer, note="checked", placed="@1", reason="clear")]

    assert update(old, [], catalog, live) == old
    assert rebind(old[0], live) is None
    # not placed yet: the answer needs the song it was given for
    assert placed_song(replace(old[0], placed=None), catalog, live) is None


def test_respelled_song_after_a_no_is_not_clear():
    live = _live(top40=[("7", "PM Act", "Tune Again")])
    old = [_entry(answer=False)]

    new, kept = _twice(live, old, _candidate({"top40": ["7"]}, "clear"))

    assert (new.reason, kept) == ("answered no before", old[0])


def test_new_chart_after_a_no_is_not_clear():
    live = _live(top40=TOP40, top100=[("3", "PM Act", "Tune")])
    old = [_entry(answer=False)]
    candidate = _candidate({"top40": ["7"], "top100": ["3"]}, "clear")

    new, _ = _twice(live, old, candidate)

    assert new.charts == {"top100": [("3", "PM Act - Tune")]}
    assert new.reason == "answered no before"


def test_answered_no_before_outlasts_the_no():
    live = _live(top40=TOP40)
    old = [_entry(reason="answered no before")]

    (entry,) = _twice(live, old, _candidate({"top40": ["7"]}, "clear"))
    (other,) = _twice(live, old, _candidate({"top40": ["7"]}, "artist differs"))

    assert entry.reason == "answered no before"
    assert other.reason == "artist differs"


def test_list_answer_does_not_move_to_the_other_song():
    live = _live(top40=[("7", "PM Act", "Tune")])
    charts = {"top40": [("7", "PM Act - Tune"), ("8", "PM Act - Tune!")]}
    old = [_entry(charts, answer=[("top40", "8")])]

    assert rebind(old[0], live) is None
    new, kept = _twice(live, old, _candidate({"top40": ["7"]}))
    assert new.charts == {"top40": [("7", "PM Act - Tune")]}
    assert kept == old[0]


def test_one_entry_answered_two_ways(tmp_path):
    path = tmp_path / "seed.yaml"
    second = BASE.format(title="TUNE", answer="no").replace("Act - Tune", "Act - tune")
    path.write_text(BASE.format(title="Tune", answer="yes") + second, "utf-8")

    with pytest.raises(SeedFileError, match=r"entry 2 \(P\.M\. Act - TUNE\)"):
        read_entries(path)


@pytest.mark.parametrize("second", ["yes", ""])
def test_one_entry_twice_without_a_conflict(tmp_path, second):
    path = tmp_path / "seed.yaml"
    text = BASE.format(title="Tune", answer="yes")
    path.write_text(text + BASE.format(title="Tune", answer=second), "utf-8")

    assert len(read_entries(path)) == 2


def test_answers_for_re_minted_ids_are_not_a_conflict(tmp_path):
    path = tmp_path / "seed.yaml"
    old = BASE.format(title="Tune", answer="yes")
    path.write_text(old + old.replace('"7 ', '"70 ').replace("yes", "no"), "utf-8")

    assert len(read_entries(path)) == 2


@pytest.mark.parametrize(
    "bad",
    [
        _entry({"top40": [("7 a", "PM Act - Tune")]}),
        _entry({"top40": [("7", "A - B"), ("8", "C - D")]}, answer=True),
    ],
)
def test_entries_that_would_read_back_differently_are_not_written(tmp_path, bad):
    path = tmp_path / "seed.yaml"
    write_entries(path, [_entry()])
    before = path.read_bytes()

    with pytest.raises(SeedFileError, match=r"seed.yaml.*P\.M\. Act - Tune"):
        write_entries(path, [_entry(title="Another"), bad])

    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


def test_placed_entry_covers_its_respelled_song():
    live = _live(
        top40=[("7", "PM Act", "Tune Again")], top100=[("3", "PM Act", "Tune")]
    )
    catalog = _catalog(("1", [("P.M. Act", "Tune")], [("top40", "7")]))
    old = [_entry(placed="@1", reason="clear")]
    candidate = _candidate({"top40": ["7"], "top100": ["3"]}, "clear")

    new, kept = _twice(live, old, candidate, catalog)

    assert kept == old[0]
    assert new.charts == {"top100": [("3", "PM Act - Tune")]}


def test_a_quoted_hash_after_accented_names_is_read(tmp_path):
    path = tmp_path / "seed.yaml"
    entries = [_entry(title="Åéîõüçñøæ 🎵 ÀÉ"), _entry(title="Song #1", note="#2")]

    write_entries(path, entries)

    assert sorted(read_entries(path), key=repr) == sorted(entries, key=repr)
