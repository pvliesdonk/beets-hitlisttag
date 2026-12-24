"""Tests for the song catalog (beetsplug.hitlisttag.catalog)."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
from pathlib import Path

import pytest

from beetsplug.hitlisttag.acquire import merge_acquired
from beetsplug.hitlisttag.catalog import (
    Alias,
    BindReport,
    Catalog,
    CatalogError,
    CatalogIndex,
    CatalogSong,
    CheckResult,
    ImplicitPair,
    Link,
    LinkState,
    bind_links,
    catalog_path,
    check_catalog,
    dump_catalog,
    live_charts,
    read_catalog,
    stray_catalog_files,
    write_catalog_file,
)
from beetsplug.hitlisttag.dataset import (
    Edition,
    Entry,
    HitlistData,
    Song,
    read_dataset,
    write_dataset_file,
)
from beetsplug.hitlisttag.ingest import AcquiredEdition, EditionRef, RawEntry, RawSong
from beetsplug.hitlisttag.lookup import Placement

log = logging.getLogger("test.catalog")

SAMPLE = {
    "catalog": 1,
    "songs": {
        "1": {
            "artist": "Simon & Garfunkel",
            "title": "The Sound of Silence",
            "aliases": [
                {"artist": "Simon and Garfunkel", "title": "The Sounds of Silence"}
            ],
            "links": [
                {
                    "chart": "top40",
                    "song": "412",
                    "artist": "Simon & Garfunkel",
                    "title": "The Sounds Of Silence",
                    "source_ids": {"top40.nl/title": "9981"},
                },
                {
                    "chart": "top2000",
                    "song": "77",
                    "artist": "Simon & Garfunkel",
                    "title": "The Sound of Silence",
                },
            ],
        }
    },
}


def _write(tmp_path: Path, payload) -> Path:
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class TestModel:
    def test_alias_and_link_keys_use_match_key(self):
        assert Alias("The Bangles", "Eternal Flame").key() == (
            "bangles",
            "eternal flame",
        )
        link = Link("top40", "1", "Simon & Garfunkel", "Cecilia")
        assert link.key() == ("simon and garfunkel", "cecilia")

    def test_link_needs_chart_and_song(self):
        with pytest.raises(ValueError, match="non-empty 'chart' and 'song'"):
            Link("", "1", "A", "T")
        with pytest.raises(ValueError, match="non-empty 'chart' and 'song'"):
            Link("top40", " ", "A", "T")

    def test_song_needs_a_link(self):
        with pytest.raises(ValueError, match="at least one link"):
            CatalogSong("1", "A", "T")

    def test_song_rejects_the_same_raw_song_twice(self):
        link = Link("top40", "5", "A", "T")
        with pytest.raises(ValueError, match="links top40 '5' twice"):
            CatalogSong("1", "A", "T", links=[link, Link("top40", "5", "A", "T")])

    def test_catalog_rejects_one_alias_key_under_two_songs(self):
        a = CatalogSong(
            "1", "A", "T", [Alias("Bangles", "X")], [Link("c", "1", "A", "T")]
        )
        b = CatalogSong(
            "2", "B", "U", [Alias("The Bangles", "X")], [Link("c", "2", "B", "U")]
        )
        with pytest.raises(ValueError, match="belongs to songs '1' and '2'"):
            Catalog({"1": a, "2": b}, Path("mem"))

    def test_alias_owner(self):
        a = CatalogSong(
            "1", "A", "T", [Alias("Bangles", "X")], [Link("c", "1", "A", "T")]
        )
        catalog = Catalog({"1": a}, Path("mem"))
        assert catalog.alias_owner(("bangles", "x")) == "1"
        assert catalog.alias_owner(("bangles", "y")) is None

    def test_a_raw_song_belongs_to_one_catalog_song(self):
        # #162 decision 8: a split is acquisition's (#183), so two catalog
        # songs never share a raw song.
        a = CatalogSong("1", "A", "T", links=[Link("c", "9", "A / B", "T")])
        b = CatalogSong("2", "B", "T", links=[Link("c", "9", "A / B", "T")])
        with pytest.raises(ValueError, match="c '9' is linked by songs '1' and '2'"):
            Catalog({"1": a, "2": b}, Path("mem"))

    def test_link_owner(self):
        a = CatalogSong("1", "A", "T", links=[Link("c", "9", "A", "T")])
        catalog = Catalog({"1": a}, Path("mem"))
        assert catalog.link_owner("c", "9") == "1"
        assert catalog.link_owner("c", "8") is None

    def test_an_alias_that_normalizes_to_nothing_claims_no_key(self):
        a = CatalogSong("1", "A", "T", [Alias("Nena", "?")], [Link("c", "1", "A", "T")])
        b = CatalogSong(
            "2", "B", "U", [Alias("Nena", "...")], [Link("c", "2", "B", "U")]
        )
        catalog = Catalog({"1": a, "2": b}, Path("mem"))  # no ValueError
        assert catalog.alias_owner(("nena", "")) is None


class TestCopyOnChange:
    """#174: a catalog can't be edited in place; a change builds a new one
    through the constructor, so its invariants and alias index always hold."""

    def _song(self, sid, artist, title, alias=None):
        aliases = [Alias(*alias)] if alias else []
        return CatalogSong(sid, artist, title, aliases, [Link("c", sid, artist, title)])

    def _catalog(self):
        return Catalog(
            {"1": self._song("1", "Bangles", "Eternal Flame", ("Bangles", "EF"))},
            Path("mem"),
        )

    def test_the_catalog_and_its_aliases_cannot_be_reassigned(self):
        # Either would leave alias_owner answering from the old index.
        catalog = self._catalog()
        with pytest.raises(dataclasses.FrozenInstanceError):
            catalog.songs = {}  # type: ignore[misc]
        with pytest.raises(dataclasses.FrozenInstanceError):
            catalog.songs["1"].aliases[0].artist = "x"  # type: ignore[misc]
        assert catalog.alias_owner(("bangles", "ef")) == "1"

    def test_songs_cannot_be_assigned_into(self):
        catalog = self._catalog()
        with pytest.raises(TypeError):
            catalog.songs["2"] = self._song("2", "A", "T")  # type: ignore[index]

    def test_a_songs_aliases_and_links_cannot_be_edited(self):
        song = self._catalog().songs["1"]
        assert isinstance(song.aliases, tuple) and isinstance(song.links, tuple)
        with pytest.raises(AttributeError):
            song.aliases.append(Alias("A", "T"))  # type: ignore[attr-defined]
        with pytest.raises(dataclasses.FrozenInstanceError):
            song.aliases = ()  # type: ignore[misc]

    def test_the_constructor_does_not_share_the_callers_dict(self):
        songs = {"1": self._song("1", "Bangles", "Eternal Flame", ("Bangles", "EF"))}
        catalog = Catalog(songs, Path("mem"))
        songs["2"] = self._song("2", "Nena", "99 Luftballons", ("Nena", "99"))
        assert set(catalog.songs) == {"1"}
        assert catalog.alias_owner(("nena", "99")) is None

    def test_with_song_replaces_a_song_with_the_same_id(self):
        catalog = self._catalog()
        changed = catalog.with_song(
            self._song("1", "Bangles", "Eternal Flame", ("The Bangles", "Flame"))
        )
        assert changed.alias_owner(("bangles", "flame")) == "1"
        assert changed.alias_owner(("bangles", "ef")) is None
        assert catalog.alias_owner(("bangles", "ef")) == "1"

    def test_new_song_takes_next_id_and_leaves_the_original_alone(self):
        catalog = self._catalog()
        assert catalog.next_id == 2
        link = Link("c", "2", "Nena", "99")
        bigger, sid = catalog.new_song("Nena", "99", [Alias("Nena", "99")], [link])
        assert sid == "2" and bigger.next_id == 3
        assert set(bigger.songs) == {"1", "2"}
        assert bigger.alias_owner(("nena", "99")) == "2"
        assert set(catalog.songs) == {"1"} and catalog.next_id == 2
        assert bigger.source == catalog.source

    def test_with_song_refuses_an_id_not_in_the_catalog(self):
        with pytest.raises(ValueError, match="no song '2'.*new_song"):
            self._catalog().with_song(self._song("2", "Nena", "99"))

    def test_new_song_refuses_a_conflicting_alias(self):
        catalog = self._catalog()
        link = Link("c", "2", "Other", "Song")
        with pytest.raises(ValueError, match="belongs to songs '1' and '2'"):
            catalog.new_song("Other", "Song", [Alias("Bangles", "EF")], [link])
        assert set(catalog.songs) == {"1"}

    def test_without_song_drops_it_and_its_aliases(self):
        catalog = Catalog(
            {
                "1": self._song("1", "Bangles", "Eternal Flame", ("Bangles", "EF")),
                "2": self._song("2", "Nena", "99", ("Nena", "99")),
            },
            Path("mem"),
        )
        smaller = catalog.without_song("1")
        assert set(smaller.songs) == {"2"}
        assert smaller.alias_owner(("bangles", "ef")) is None
        assert catalog.alias_owner(("bangles", "ef")) == "1"

    def test_a_dropped_id_never_comes_back(self):
        catalog, sid = self._catalog().new_song(
            "Nena", "99", (), [Link("c", "x", "N", "9")]
        )
        dropped = catalog.without_song(sid)
        assert dropped.next_id == 3
        _, again = dropped.new_song("Nena", "99", (), [Link("c", "x", "N", "9")])
        assert again == "3"

    def test_with_song_keeps_next_id(self):
        catalog, sid = self._catalog().new_song(
            "Nena", "99", (), [Link("c", "x", "N", "9")]
        )
        dropped = catalog.without_song(sid)
        replaced = dropped.with_song(self._song("1", "Bangles", "Eternal Flame"))
        assert replaced.next_id == 3

    def test_next_id_defaults_above_the_highest_numeric_id(self):
        songs = {"7": self._song("7", "A", "T"), "x": self._song("x", "B", "U")}
        assert Catalog(songs, Path("mem")).next_id == 8
        assert Catalog({}, Path("mem")).next_id == 1

    @pytest.mark.parametrize("bad", [7, 0, -1, True, 2.5, "9"])
    def test_next_id_must_be_a_whole_number_above_every_id(self, bad):
        with pytest.raises(ValueError, match="next_id"):
            Catalog({"7": self._song("7", "A", "T")}, Path("mem"), bad)

    def test_without_an_unknown_song_raises(self):
        with pytest.raises(ValueError, match="no song '9'"):
            self._catalog().without_song("9")

    def test_a_key_must_hold_the_song_with_that_id(self):
        with pytest.raises(ValueError, match="key '1' holds song '2'"):
            Catalog({"1": self._song("2", "A", "T")}, Path("mem"))


class TestRead:
    def test_missing_file_is_an_empty_catalog(self, tmp_path):
        catalog = read_catalog(tmp_path / "catalog.json", log)
        assert catalog.songs == {}
        assert catalog.source == tmp_path / "catalog.json"

    def test_catalog_path(self, tmp_path):
        assert catalog_path(tmp_path) == tmp_path / "catalog.json"
        assert catalog_path(str(tmp_path)) == tmp_path / "catalog.json"

    def test_reads_sample(self, tmp_path):
        catalog = read_catalog(_write(tmp_path, SAMPLE), log)
        song = catalog.songs["1"]
        assert (song.artist, song.title) == (
            "Simon & Garfunkel",
            "The Sound of Silence",
        )
        assert song.aliases == (Alias("Simon and Garfunkel", "The Sounds of Silence"),)
        assert song.links[0] == Link(
            "top40",
            "412",
            "Simon & Garfunkel",
            "The Sounds Of Silence",
            {"top40.nl/title": "9981"},
        )
        assert song.links[1].source_ids == {}

    def test_dataset_file_at_the_reserved_path_is_refused(self, tmp_path):
        path = _write(tmp_path, {"chart": "catalog", "songs": {}, "editions": []})
        with pytest.raises(CatalogError, match="is a dataset file.*reserved"):
            read_catalog(path, log)

    @pytest.mark.parametrize(
        ("payload", "message"),
        [
            ([], "top-level value must be an object"),
            ({"catalog": 2, "songs": {}}, "'catalog' must be 1"),
            ({"catalog": True, "songs": {}}, "'catalog' must be 1"),
            ({"catalog": 1}, "'songs' must be an object"),
            ({"catalog": 1, "songs": {}, "notes": 1}, "top level has unknown field"),
            ({"catalog": 1, "songs": {"1": []}}, "song '1' must be an object"),
            (
                {"catalog": 1, "songs": {"1": {"artist": "A", "links": []}}},
                "song '1' must have string 'artist' and 'title'",
            ),
            (
                {
                    "catalog": 1,
                    "songs": {"1": {"artist": "A", "title": "T", "links": [], "x": 1}},
                },
                "song '1' has unknown field",
            ),
            (
                {
                    "catalog": 1,
                    "songs": {"1": {"artist": "A", "title": "T", "links": []}},
                },
                "song '1' must have at least one link",
            ),
            (
                {
                    "catalog": 1,
                    "songs": {
                        "1": {
                            "artist": "A",
                            "title": "T",
                            "aliases": [{"artist": "A"}],
                            "links": [
                                {"chart": "c", "song": "1", "artist": "A", "title": "T"}
                            ],
                        }
                    },
                },
                "song '1' alias 0 must have string 'artist' and 'title'",
            ),
            (
                {
                    "catalog": 1,
                    "songs": {
                        "1": {
                            "artist": "A",
                            "title": "T",
                            "links": [{"chart": "c", "song": "1", "artist": "A"}],
                        }
                    },
                },
                (
                    "song '1' link 0 must have string 'chart', 'song', 'artist' "
                    "and 'title'"
                ),
            ),
            (
                {
                    "catalog": 1,
                    "songs": {
                        "1": {
                            "artist": "A",
                            "title": "T",
                            "links": [
                                {
                                    "chart": "c",
                                    "song": "1",
                                    "artist": "A",
                                    "title": "T",
                                    "source_ids": {"k": 1},
                                }
                            ],
                        }
                    },
                },
                "song '1' link 0 'source_ids' must map non-empty strings",
            ),
        ],
    )
    def test_malformed_content_names_the_file(self, tmp_path, payload, message):
        path = _write(tmp_path, payload)
        with pytest.raises(CatalogError, match=message) as info:
            read_catalog(path, log)
        assert str(path) in str(info.value)

    def test_alias_conflict_names_both_songs(self, tmp_path):
        payload = {
            "catalog": 1,
            "songs": {
                "1": {
                    "artist": "A",
                    "title": "T",
                    "aliases": [{"artist": "Bangles", "title": "X"}],
                    "links": [{"chart": "c", "song": "1", "artist": "A", "title": "T"}],
                },
                "2": {
                    "artist": "B",
                    "title": "U",
                    "aliases": [{"artist": "The Bangles", "title": "X"}],
                    "links": [{"chart": "c", "song": "2", "artist": "B", "title": "U"}],
                },
            },
        }
        with pytest.raises(CatalogError, match="belongs to songs '1' and '2'"):
            read_catalog(_write(tmp_path, payload), log)

    def test_unreadable_file_names_the_file(self, tmp_path):
        path = tmp_path / "catalog.json"
        path.write_bytes(b"\xff\xfe")
        with pytest.raises(CatalogError, match="cannot read catalog file"):
            read_catalog(path, log)

    def test_next_id_is_read(self, tmp_path):
        path = _write(tmp_path, {**SAMPLE, "next_id": 13})
        assert read_catalog(path, log).next_id == 13

    def test_missing_next_id_defaults(self, tmp_path):
        assert read_catalog(_write(tmp_path, SAMPLE), log).next_id == 2

    @pytest.mark.parametrize("bad", [1, 0, True, "5", 1.5, None])
    def test_bad_next_id_names_the_file(self, tmp_path, bad):
        path = _write(tmp_path, {**SAMPLE, "next_id": bad})
        with pytest.raises(CatalogError, match=r"catalog\.json.*next_id"):
            read_catalog(path, log)


class TestWrite:
    def _catalog(self, tmp_path) -> Catalog:
        song = CatalogSong(
            "2",
            "Nena",
            "99 Luftballons",
            [Alias("Nena", "99 Red Balloons")],
            [Link("top40", "7", "Nena", "99 Luftballons", {"top40.nl/title": "900"})],
        )
        other = CatalogSong("10", "A", "T", links=[Link("top2000", "3", "A", "T")])
        return Catalog({"10": other, "2": song}, tmp_path / "catalog.json")

    def test_dump_orders_songs_by_id_and_omits_empty_source_ids(self, tmp_path):
        text = dump_catalog(self._catalog(tmp_path))
        payload = json.loads(text)
        assert list(payload["songs"]) == ["2", "10"]
        assert payload["catalog"] == 1
        assert "source_ids" not in payload["songs"]["10"]["links"][0]
        assert payload["songs"]["2"]["links"][0]["source_ids"] == {
            "top40.nl/title": "900"
        }
        assert text.endswith("\n")
        assert "Luftballons" in text  # ensure_ascii=False keeps text readable

    def test_write_round_trips_through_the_reader(self, tmp_path):
        catalog = self._catalog(tmp_path)
        write_catalog_file(catalog, catalog.source, log)
        again = read_catalog(catalog.source, log)
        assert again.songs == catalog.songs
        assert not list(tmp_path.glob("*.tmp"))

    def test_write_refuses_a_dataset_file_at_the_reserved_path(self, tmp_path):
        path = tmp_path / "catalog.json"
        before = json.dumps({"chart": "catalog", "songs": {}, "editions": []})
        path.write_text(before, encoding="utf-8")
        with pytest.raises(CatalogError, match="reserved"):
            write_catalog_file(self._catalog(tmp_path), path, log)
        assert path.read_text(encoding="utf-8") == before

    def test_failed_write_leaves_the_file_untouched(self, tmp_path, monkeypatch):
        catalog = self._catalog(tmp_path)
        write_catalog_file(catalog, catalog.source, log)
        before = catalog.source.read_bytes()

        def boom(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(os, "replace", boom)
        with pytest.raises(
            CatalogError, match="cannot write .*catalog.json: disk full"
        ):
            write_catalog_file(catalog, catalog.source, log)
        assert catalog.source.read_bytes() == before
        assert not list(tmp_path.glob("*.tmp"))

    def test_an_unwritable_directory_is_a_catalog_error(self, tmp_path, monkeypatch):
        catalog = self._catalog(tmp_path)

        def boom(*args, **kwargs):
            raise PermissionError("denied")

        monkeypatch.setattr("tempfile.mkstemp", boom)
        with pytest.raises(CatalogError, match="cannot write .*denied"):
            write_catalog_file(catalog, catalog.source, log)
        assert not catalog.source.exists()

    def test_write_refuses_a_malformed_existing_catalog(self, tmp_path):
        path = tmp_path / "catalog.json"
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(CatalogError, match="catalog.json"):
            write_catalog_file(self._catalog(tmp_path), path, log)
        assert path.read_text(encoding="utf-8") == "{not json"

    def test_next_id_is_written_and_round_trips(self, tmp_path):
        path = _write(tmp_path, {**SAMPLE, "next_id": 13})
        catalog = read_catalog(path, log)
        assert json.loads(dump_catalog(catalog))["next_id"] == 13
        write_catalog_file(catalog, path, log)
        assert read_catalog(path, log).next_id == 13

    def test_a_file_without_next_id_gets_one_on_write(self, tmp_path):
        path = _write(tmp_path, SAMPLE)
        write_catalog_file(read_catalog(path, log), path, log)
        assert json.loads(path.read_text(encoding="utf-8"))["next_id"] == 2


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


class TestBind:
    def _catalog(self, *links: Link) -> Catalog:
        song = CatalogSong("1", "Scorpions", "Hello Josephine", links=list(links))
        return Catalog({"1": song}, Path("mem"))

    def test_bound_when_the_raw_id_is_cited(self):
        raw = Song("5", "The Scorpions ((GBR))", "Hello Josephine")
        data = _data(
            "top40", [raw], [_week(1965, 1, (1, [raw], {"top40.nl/title": "75"}))]
        )
        link = Link("top40", "5", "The Scorpions ((GBR))", "Hello Josephine")
        report = bind_links(self._catalog(link), [data], log)
        assert [s.state for s in report.all()] == ["bound"]
        assert not report.changed

    def test_cited_id_holding_another_song_is_rebound_not_kept(self):
        # From scratch, ids are re-minted in fetch order: the link's id now
        # cites a different song. Bound needs the recorded song, not just the
        # id, so this re-binds by source ids instead of keeping Nena.
        nena = Song("5", "Nena", "99 Luftballons")
        scorpions = Song("9", "Scorpions ((GBR))", "Hello Josephine")
        data = _data(
            "top40",
            [nena, scorpions],
            [
                _week(
                    1965,
                    1,
                    (1, [nena], {"top40.nl/title": "900"}),
                    (2, [scorpions], {"top40.nl/title": "75"}),
                )
            ],
        )
        link = Link(
            "top40",
            "5",
            "The Scorpions ((GBR))",
            "Hello Josephine",
            {"top40.nl/title": "75"},
        )
        report = bind_links(self._catalog(link), [data], log)
        (state,) = report.all()
        assert (state.state, state.previous, link.song) == ("rebound", "5", "9")

    def test_cited_id_with_another_name_and_no_ids_is_not_bound(self):
        other = Song("5", "Nena", "99 Luftballons (1983)")
        data = _data(
            "top2000", [other], [Edition({"year": 2023}, 2000, [Entry(1, [other])])]
        )
        link = Link("top2000", "5", "Nena", "99 Luftballons")
        report = bind_links(self._catalog(link), [data], log)
        assert [s.state for s in report.all()] == ["dangling"]

    def test_bound_when_the_name_changed_but_ids_agree(self):
        live = Song("5", "Scorpions ((GBR))", "Hello Josephine")
        data = _data(
            "top40", [live], [_week(1965, 1, (1, [live], {"top40.nl/title": "75"}))]
        )
        link = Link(
            "top40",
            "5",
            "The Scorpions ((GBR))",
            "Hello Josephine",
            {"top40.nl/title": "75"},
        )
        report = bind_links(self._catalog(link), [data], log)
        assert [s.state for s in report.all()] == ["bound"]

    def test_orphaned_id_is_not_bound(self):
        # The id exists in the songs table but no edition cites it any more.
        old = Song("5", "The Scorpions ((GBR))", "Hello Josephine")
        new = Song("9", "Scorpions ((GBR))", "Hello Josephine")
        data = _data("top40", [old, new], [_week(1965, 1, (1, [new], {}))])
        link = Link("top40", "5", "Old Name", "Gone")
        report = bind_links(self._catalog(link), [data], log)
        assert [s.state for s in report.all()] == ["dangling"]

    def test_rebound_by_source_ids(self, caplog):
        new = Song("9", "Scorpions ((GBR))", "Hello Josephine")
        data = _data(
            "top40", [new], [_week(1965, 1, (1, [new], {"top40.nl/title": "75"}))]
        )
        link = Link(
            "top40",
            "5",
            "The Scorpions ((GBR))",
            "Hello Josephine",
            {"top40.nl/title": "75"},
        )
        with caplog.at_level(logging.INFO):
            report = bind_links(self._catalog(link), [data], log)
        (state,) = report.all()
        assert (state.state, state.previous) == ("rebound", "5")
        assert link.song == "9"
        assert (link.artist, link.title) == ("Scorpions ((GBR))", "Hello Josephine")
        assert link.source_ids == {"top40.nl/title": "75"}
        assert report.changed
        assert "re-bound" in caplog.text

    def test_rebound_by_name_when_no_ids_recorded(self):
        new = Song("9", "The Scorpions", "Hello Josephine")
        data = _data(
            "top2000", [new], [Edition({"year": 2023}, 2000, [Entry(1, [new])])]
        )
        link = Link("top2000", "5", "Scorpions", "Hello Josephine")
        report = bind_links(self._catalog(link), [data], log)
        assert [s.state for s in report.all()] == ["rebound"]
        assert link.song == "9"

    def test_rebound_by_name_when_ids_match_nothing(self):
        new = Song("9", "Scorpions", "Hello Josephine")
        data = _data(
            "top40", [new], [_week(1965, 1, (1, [new], {"top40.nl/title": "1"}))]
        )
        link = Link(
            "top40", "5", "Scorpions", "Hello Josephine", {"top40.nl/title": "75"}
        )
        report = bind_links(self._catalog(link), [data], log)
        assert [s.state for s in report.all()] == ["rebound"]

    def test_two_candidates_by_ids_is_dangling(self):
        # Review focus 2: the site's id groups a versions bundle.
        a = Song("1", "Orkest Gudrun Jankis / Stig Rauno", "Let Kiss / Letkis")
        b = Song("2", "Orkest Gudrun Jankis", "Let Kiss")
        data = _data(
            "top40",
            [a, b],
            [
                _week(1965, 1, (1, [a], {"top40.nl/title": "4493"})),
                _week(1965, 2, (1, [b], {"top40.nl/title": "4493"})),
            ],
        )
        link = Link("top40", "7", "Stig Rauno", "Letkis", {"top40.nl/title": "4493"})
        report = bind_links(self._catalog(link), [data], log)
        assert [s.state for s in report.all()] == ["dangling"]
        assert link.song == "7"  # untouched

    def test_two_candidates_by_name_is_dangling(self):
        a = Song("1", "Bangles", "Eternal Flame")
        b = Song("2", "The Bangles", "Eternal Flame")
        data = _data(
            "top40",
            [a, b],
            [_week(1989, 1, (1, [a], {})), _week(1989, 2, (1, [b], {}))],
        )
        link = Link("top40", "7", "The Bangles", "Eternal Flame")
        report = bind_links(self._catalog(link), [data], log)
        assert [s.state for s in report.all()] == ["dangling"]

    def test_rebind_never_lands_on_an_id_the_song_already_links(self, tmp_path, caplog):
        # Song links Top 2000 raw songs 10 and 11, both named Hello Josephine;
        # only 11 is live. Re-binding 10 by name would give the song a second
        # link to 11, which the file format forbids: leave 10 dangling.
        live = Song("11", "The Scorpions", "Hello Josephine")
        data = _data(
            "top2000", [live], [Edition({"year": 2023}, 2000, [Entry(1, [live])])]
        )
        ten = Link("top2000", "10", "Scorpions", "Hello Josephine")
        eleven = Link("top2000", "11", "The Scorpions", "Hello Josephine")
        catalog = self._catalog(ten, eleven)
        with caplog.at_level(logging.INFO):
            report = bind_links(catalog, [data], log)
        assert [s.state for s in report.states["1"]] == ["dangling", "bound"]
        assert (ten.song, eleven.song) == ("10", "11")  # untouched, none dropped
        assert "already linked by this song" in caplog.text
        assert not report.changed
        index = CatalogIndex.from_datasets([data], catalog, log)
        assert check_catalog(index, catalog).problems == 1
        target = tmp_path / "catalog.json"
        write_catalog_file(catalog, target, log)  # no "links ... twice" error
        assert len(read_catalog(target, log).songs["1"].links) == 2

    def test_rebind_sees_ids_re_bound_earlier_in_the_same_pass(self):
        # Link 10 re-binds to 11 by name; link 12 would also land on 11, but
        # the song now links it, so 12 stays dangling.
        live = Song("11", "Scorpions", "Hello Josephine")
        data = _data(
            "top2000", [live], [Edition({"year": 2023}, 2000, [Entry(1, [live])])]
        )
        ten = Link("top2000", "10", "Scorpions", "Hello Josephine")
        twelve = Link("top2000", "12", "The Scorpions", "Hello Josephine")
        report = bind_links(self._catalog(ten, twelve), [data], log)
        assert [s.state for s in report.states["1"]] == ["rebound", "dangling"]
        assert (ten.song, twelve.song) == ("11", "12")

    def _cover_bundle(self):
        # top40.nl's title id bundles covers sharing a position: two raw songs
        # carry title id 4493.
        nini = Song("1", "Nini Rosso", "Il Silenzio")
        dalida = Song("2", "Dalida", "Il Silenzio")
        return _data(
            "top40",
            [nini, dalida],
            [
                _week(1965, 1, (1, [nini], {"top40.nl/title": "4493"})),
                _week(1965, 2, (1, [dalida], {"top40.nl/title": "4493"})),
            ],
        )

    def test_a_shared_title_id_is_not_bound_when_the_name_differs(self):
        # The link recorded Nini Rosso, but its id now cites Dalida: the ids
        # agree, the name does not, so it re-binds to the Nini Rosso song.
        link = Link(
            "top40", "2", "Nini Rosso", "Il Silenzio", {"top40.nl/title": "4493"}
        )
        report = bind_links(self._catalog(link), [self._cover_bundle()], log)
        (state,) = report.all()
        assert (state.state, state.previous, link.song) == ("rebound", "2", "1")
        assert link.artist == "Nini Rosso"

    def test_a_shared_title_id_is_bound_when_the_name_agrees(self):
        nini = Link(
            "top40", "1", "Nini Rosso", "Il Silenzio", {"top40.nl/title": "4493"}
        )
        dalida = Link("top40", "2", "Dalida", "Il Silenzio", {"top40.nl/title": "4493"})
        catalog = Catalog(
            {
                "1": CatalogSong("1", "Nini Rosso", "Il Silenzio", links=[nini]),
                "2": CatalogSong("2", "Dalida", "Il Silenzio", links=[dalida]),
            },
            Path("mem"),
        )
        report = bind_links(catalog, [self._cover_bundle()], log)
        assert [s.state for s in report.all()] == ["bound", "bound"]

    def test_a_shared_title_id_with_two_name_matches_is_dangling(self):
        a = Song("1", "Nini Rosso", "Il Silenzio")
        b = Song("2", "The Nini Rosso", "Il Silenzio")
        data = _data(
            "top40",
            [a, b],
            [
                _week(1965, 1, (1, [a], {"top40.nl/title": "4493"})),
                _week(1965, 2, (1, [b], {"top40.nl/title": "4493"})),
            ],
        )
        link = Link(
            "top40", "7", "Nini Rosso", "Il Silenzio", {"top40.nl/title": "4493"}
        )
        report = bind_links(self._catalog(link), [data], log)
        assert [s.state for s in report.all()] == ["dangling"]
        assert link.song == "7"

    def test_a_shared_title_id_with_no_name_match_is_dangling(self):
        link = Link("top40", "7", "Il Divo", "Il Silenzio", {"top40.nl/title": "4493"})
        report = bind_links(self._catalog(link), [self._cover_bundle()], log)
        assert [s.state for s in report.all()] == ["dangling"]

    def test_chart_not_in_datasets_is_dangling(self):
        # Review focus 3: the user removed the chart from hitlists.
        link = Link("kerst", "7", "Wham!", "Last Christmas")
        report = bind_links(self._catalog(link), [], log)
        assert [s.state for s in report.all()] == ["dangling"]

    def test_differing_ids_across_entries_record_none(self):
        # A raw song whose entries disagree on every id key has no usable
        # ids, so a recorded id matches nothing and the name step decides.
        new = Song("9", "Scorpions", "Hello Josephine")
        data = _data(
            "top40",
            [new],
            [
                _week(1965, 1, (1, [new], {"top40.nl/title": "75"})),
                _week(1965, 2, (1, [new], {"top40.nl/title": "76"})),
            ],
        )
        link = Link(
            "top40", "5", "Scorpions", "Hello Josephine", {"top40.nl/title": "75"}
        )
        report = bind_links(self._catalog(link), [data], log)
        (state,) = report.all()
        assert state.state == "rebound"
        assert link.source_ids == {}

    def test_ids_agreeing_on_one_key_keep_that_key(self):
        # Entries differing only on the subtitle id still agree on the title
        # id, which is what a link records and what binds it.
        raw = Song("75", "The Scorpions ((GBR))", "Hello Josephine")
        data = _data(
            "top40",
            [raw],
            [
                _week(
                    1965,
                    1,
                    (
                        1,
                        [raw],
                        {"top40.nl/title": "3065", "top40.nl/subtitle": "38149"},
                    ),
                ),
                _week(
                    1965,
                    2,
                    (
                        1,
                        [raw],
                        {"top40.nl/title": "3065", "top40.nl/subtitle": "38150"},
                    ),
                ),
            ],
        )
        bound = Link(
            "top40",
            "75",
            "The Scorpions ((GBR))",
            "Hello Josephine",
            {"top40.nl/title": "3065"},
        )
        report = bind_links(self._catalog(bound), [data], log)
        (state,) = report.all()
        assert state.state == "bound"
        assert bound.source_ids == {"top40.nl/title": "3065"}
        stale = Link(
            "top40",
            "5",
            "The Scorpions ((GBR))",
            "Hello Josephine",
            {"top40.nl/title": "3065"},
        )
        report = bind_links(self._catalog(stale), [data], log)
        (state,) = report.all()
        assert state.state == "rebound"
        assert stale.song == "75"
        assert stale.source_ids == {"top40.nl/title": "3065"}

    def test_report_groups_states_by_song(self):
        raw = Song("5", "A", "T")
        data = _data("top40", [raw], [_week(1965, 1, (1, [raw], {}))])
        song = CatalogSong(
            "1",
            "A",
            "T",
            links=[Link("top40", "5", "A", "T"), Link("top40", "6", "A", "U")],
        )
        report = bind_links(Catalog({"1": song}, Path("mem")), [data], log)
        assert [s.state for s in report.states["1"]] == ["bound", "dangling"]
        assert len(report.with_state("dangling")) == 1
        assert isinstance(report, BindReport)
        assert isinstance(report.states["1"][0], LinkState)

    def test_a_shared_key_binds_when_another_key_changed(self):
        # #175: entries now disagree on the subtitle, so the live raw song
        # agrees only on the title id; that shared key still identifies it.
        # The name changed too, and a second raw song shares the title-id key
        # with another value, so only the id comparison can bind it.
        raw = Song("5", "Scorpions", "Hello Josephine (Remastered)")
        other = Song("6", "Scorpions", "Other Song")
        data = _data(
            "top40",
            [raw, other],
            [
                _week(
                    1965,
                    1,
                    (1, [raw], {"top40.nl/title": "75", "top40.nl/subtitle": "A"}),
                    (2, [other], {"top40.nl/title": "76", "top40.nl/subtitle": "A"}),
                ),
                _week(
                    1965,
                    2,
                    (1, [raw], {"top40.nl/title": "75", "top40.nl/subtitle": "B"}),
                ),
            ],
        )
        link = Link(
            "top40",
            "5",
            "The Scorpions ((GBR))",
            "Hello Josephine",
            {"top40.nl/title": "75", "top40.nl/subtitle": "A"},
        )
        report = bind_links(self._catalog(link), [data], log)
        assert [s.state for s in report.all()] == ["bound"]

    def test_no_shared_key_lets_the_name_decide(self):
        raw = Song("5", "Scorpions", "Hello Josephine")
        data = _data("top40", [raw], [_week(1965, 1, (1, [raw], {}))])
        link = Link(
            "top40", "5", "Scorpions", "Hello Josephine", {"top40.nl/title": "75"}
        )
        report = bind_links(self._catalog(link), [data], log)
        assert [s.state for s in report.all()] == ["bound"]

    def test_a_live_song_without_ids_never_matches_by_ids(self):
        # Nothing to disagree with is not agreement: no re-bind onto song 7.
        raw = Song("7", "Someone Else", "Another Tune")
        data = _data("top40", [raw], [_week(1965, 1, (1, [raw], {}))])
        link = Link(
            "top40", "5", "Scorpions", "Hello Josephine", {"top40.nl/title": "75"}
        )
        report = bind_links(self._catalog(link), [data], log)
        assert [s.state for s in report.all()] == ["dangling"]

    def test_a_rebind_onto_another_songs_raw_song_is_dangling(self, caplog):
        # #173: song 1's link lost its id; its only candidate is the raw song
        # song 2 links. That would be a split nobody decided.
        raw = Song("5", "Scorpions", "Hello Josephine")
        data = _data(
            "top40", [raw], [_week(1965, 1, (1, [raw], {"top40.nl/title": "75"}))]
        )
        one = CatalogSong(
            "1",
            "Scorpions",
            "Hello Josephine",
            links=[
                Link(
                    "top40",
                    "9",
                    "Scorpions",
                    "Hello Josephine",
                    {"top40.nl/title": "75"},
                )
            ],
        )
        two = CatalogSong(
            "2",
            "Scorpions",
            "Hello Josephine (live)",
            links=[
                Link(
                    "top40",
                    "5",
                    "Scorpions",
                    "Hello Josephine",
                    {"top40.nl/title": "75"},
                )
            ],
        )
        with caplog.at_level(logging.INFO):
            report = bind_links(Catalog({"1": one, "2": two}, Path("mem")), [data], log)
        [state] = report.states["1"]
        assert (state.state, state.held_by, state.candidate) == ("dangling", "2", "5")
        assert one.links[0].song == "9"
        assert "is linked by song 2" in caplog.text

    def test_link_helper_records_the_live_name_and_agreed_ids(self):
        raw = Song("5", "Scorpions", "Hello Josephine")
        data = _data(
            "top40",
            [raw],
            [
                _week(
                    1965,
                    1,
                    (1, [raw], {"top40.nl/title": "75", "top40.nl/subtitle": "A"}),
                ),
                _week(
                    1965,
                    2,
                    (1, [raw], {"top40.nl/title": "75", "top40.nl/subtitle": "B"}),
                ),
            ],
        )
        assert live_charts([data])["top40"].link("5") == Link(
            "top40", "5", "Scorpions", "Hello Josephine", {"top40.nl/title": "75"}
        )

    def _two(self, one_links, two_links, order=("1", "2")):
        songs = {
            "1": CatalogSong("1", "A", "Song One", links=one_links),
            "2": CatalogSong("2", "B", "Song Two", links=two_links),
        }
        return Catalog({sid: songs[sid] for sid in order}, Path("mem"))

    def test_two_songs_converging_on_one_raw_song(self):
        # Both stale links' only candidate is raw 5: the first re-binds, the
        # second dangles naming it (never two songs on one raw song).
        raw = Song("5", "A", "Song One")
        data = _data(
            "top40", [raw], [_week(1965, 1, (1, [raw], {"top40.nl/title": "75"}))]
        )
        ids = {"top40.nl/title": "75"}
        catalog = self._two(
            [Link("top40", "9", "A", "Song One", dict(ids))],
            [Link("top40", "8", "A", "Song One", dict(ids))],
        )
        report = bind_links(catalog, [data], log)
        assert [s.state for s in report.states["1"]] == ["rebound"]
        [two] = report.states["2"]
        assert (two.state, two.held_by, two.candidate) == ("dangling", "1", "5")
        write_catalog_file(catalog, Path(self._tmp) / "catalog.json", log)

    @pytest.fixture(autouse=True)
    def _tmpdir(self, tmp_path):
        self._tmp = tmp_path

    @pytest.mark.parametrize("order", [("1", "2"), ("2", "1")])
    def test_a_chain_of_moves_settles_in_one_pass(self, order):
        # Song 1 needs raw 4, which song 2's stale link records but is
        # leaving for raw 6. Catalog order must not matter.
        a = Song("4", "A", "Song One")
        b = Song("6", "B", "Song Two")
        data = _data(
            "top40",
            [a, b],
            [
                _week(
                    1965,
                    1,
                    (1, [a], {"top40.nl/title": "75"}),
                    (2, [b], {"top40.nl/title": "76"}),
                )
            ],
        )
        catalog = self._two(
            [Link("top40", "3", "A", "Song One", {"top40.nl/title": "75"})],
            [Link("top40", "4", "B", "Song Two", {"top40.nl/title": "76"})],
            order,
        )
        report = bind_links(catalog, [data], log)
        assert [s.state for s in report.all()] == ["rebound", "rebound"]
        assert (catalog.songs["1"].links[0].song, catalog.songs["2"].links[0].song) == (
            "4",
            "6",
        )

    def test_a_refused_move_holds_its_id_against_later_moves(self):
        # Song 1's move to X is refused (song 3 holds X), so its link stays
        # at 4; song 2's move to 4 must then be refused too, or two songs
        # would record raw 4 and the catalog could not be written.
        x = Song("1", "C", "Song Three")
        four = Song("4", "B", "Song Two")
        data = _data(
            "top40",
            [x, four],
            [
                _week(
                    1965,
                    1,
                    (1, [x], {"top40.nl/title": "75"}),
                    (2, [four], {"top40.nl/title": "76"}),
                )
            ],
        )
        songs = {
            "1": CatalogSong(
                "1",
                "A",
                "Song One",
                links=[Link("top40", "4", "A", "Song One", {"top40.nl/title": "75"})],
            ),
            "2": CatalogSong(
                "2",
                "B",
                "Song Two",
                links=[Link("top40", "9", "B", "Song Two", {"top40.nl/title": "76"})],
            ),
            "3": CatalogSong(
                "3",
                "C",
                "Song Three",
                links=[Link("top40", "1", "C", "Song Three", {"top40.nl/title": "75"})],
            ),
        }
        catalog = Catalog(songs, Path("mem"))
        report = bind_links(catalog, [data], log)
        held = {sid: (s.state, s.held_by) for sid, [s] in report.states.items()}
        assert held == {
            "1": ("dangling", "3"),
            "2": ("dangling", "1"),
            "3": ("bound", None),
        }
        write_catalog_file(catalog, Path(self._tmp) / "catalog.json", log)

    def test_no_shared_key_is_not_agreement(self):
        # The live song carries only a subtitle id, the link only a title
        # id: they share no key, so the ids say nothing and the name decides.
        raw = Song("7", "Someone Else", "Another Tune")
        data = _data(
            "top40", [raw], [_week(1965, 1, (1, [raw], {"top40.nl/subtitle": "A"}))]
        )
        link = Link(
            "top40", "5", "Scorpions", "Hello Josephine", {"top40.nl/title": "75"}
        )
        report = bind_links(self._catalog(link), [data], log)
        assert [s.state for s in report.all()] == ["dangling"]


class TestResolve:
    def _datasets(self):
        s40 = Song("1", "The Scorpions ((GBR))", "Hello Josephine")
        n40 = Song("2", "Nena", "99 Luftballons")
        split = Song("3", "The Beatles", "Strawberry Fields Forever ; Penny Lane")
        top40 = _data(
            "top40",
            [s40, n40, split],
            [
                _week(1965, 1, (1, [s40], {"top40.nl/title": "75"}), (2, [n40], {})),
                _week(1967, 9, (3, [split], {})),
            ],
        )
        s2000 = Song("1", "Scorpions", "Hello Josephine")
        n2000 = Song("2", "Nena", "99 Luftballons")
        top2000 = _data(
            "top2000",
            [s2000, n2000],
            [Edition({"year": 2023}, 2000, [Entry(10, [s2000]), Entry(20, [n2000])])],
        )
        return [top40, top2000]

    def _index(self, catalog):
        return CatalogIndex.from_datasets(self._datasets(), catalog, log)

    def test_explicit_alias_gives_the_union_across_charts(self):
        song = CatalogSong(
            "1",
            "Scorpions",
            "Hello Josephine",
            [Alias("Scorpions (UK)", "Hello Josephine")],
            [
                Link("top40", "1", "The Scorpions ((GBR))", "Hello Josephine"),
                Link("top2000", "1", "Scorpions", "Hello Josephine"),
            ],
        )
        index = self._index(Catalog({"1": song}, Path("mem")))
        result = index.lookup("Scorpions (UK)", "Hello Josephine")
        assert result.placements == {
            "top40": [Placement({"year": 1965, "week": 1}, 1, 40)],
            "top2000": [Placement({"year": 2023}, 10, 2000)],
        }
        assert result.unbound_charts == set()
        assert result.normalized == ("scorpions uk", "hello josephine")

    def test_implicit_alias_from_a_singly_linked_raw_name(self):
        song = CatalogSong(
            "1",
            "Scorpions",
            "Hello Josephine",
            links=[
                Link("top40", "1", "The Scorpions ((GBR))", "Hello Josephine"),
                Link("top2000", "1", "Scorpions", "Hello Josephine"),
            ],
        )
        index = self._index(Catalog({"1": song}, Path("mem")))
        # Spelled like the Top 2000's raw name; gets the Top 40 history too.
        result = index.lookup("Scorpions", "Hello Josephine")
        assert set(result.placements) == {"top40", "top2000"}

    def test_explicit_alias_wins_over_implicit(self):
        a = CatalogSong(
            "1",
            "Nena",
            "99 Luftballons",
            links=[Link("top40", "2", "Nena", "99 Luftballons")],
        )
        b = CatalogSong(
            "2",
            "Nena",
            "99 Red Balloons",
            [Alias("Nena", "99 Luftballons")],
            [Link("top2000", "2", "Nena", "99 Luftballons")],
        )
        index = self._index(Catalog({"1": a, "2": b}, Path("mem")))
        assert set(index.lookup("Nena", "99 Luftballons").placements) == {"top2000"}

    def test_implicit_pair_cancels_to_raw_lookup_and_is_reported(self):
        a = CatalogSong(
            "1",
            "Nena",
            "99 Luftballons",
            links=[Link("top40", "2", "Nena", "99 Luftballons")],
        )
        b = CatalogSong(
            "2",
            "Nena",
            "99 Luftballons",
            links=[Link("top2000", "2", "Nena", "99 Luftballons")],
        )
        index = self._index(Catalog({"1": a, "2": b}, Path("mem")))
        result = index.lookup("Nena", "99 Luftballons")
        assert set(result.placements) == {"top40", "top2000"}  # raw lookup, as today
        assert index.implicit_pairs == [
            ImplicitPair(
                ("nena", "99 luftballons"),
                [("top2000", "2"), ("top40", "2")],  # lexical: "top2" < "top4"
                ["1", "2"],
                "Nena",
                "99 Luftballons",
            )
        ]

    def test_implicit_pairs_do_not_depend_on_catalog_order(self):
        n40 = Song("2", "The Nena", "99 Luftballons")
        a40 = Song("5", "The Abba", "Waterloo")
        top40 = _data(
            "top40",
            [n40, a40],
            [_week(1984, 1, (1, [n40], {}), (2, [a40], {}))],
        )
        n2000 = Song("2", "Nena", "99 Luftballons")
        a2000 = Song("5", "Abba", "Waterloo")
        top2000 = _data(
            "top2000",
            [n2000, a2000],
            [Edition({"year": 2023}, 2000, [Entry(1, [n2000]), Entry(2, [a2000])])],
        )
        songs = {
            "1": CatalogSong(
                "1",
                "Nena",
                "99 Luftballons",
                links=[Link("top40", "2", "The Nena", "99 Luftballons")],
            ),
            "2": CatalogSong(
                "2",
                "Nena",
                "99 Luftballons",
                links=[Link("top2000", "2", "Nena", "99 Luftballons")],
            ),
            "3": CatalogSong(
                "3",
                "Abba",
                "Waterloo",
                links=[Link("top40", "5", "The Abba", "Waterloo")],
            ),
            "4": CatalogSong(
                "4",
                "Abba",
                "Waterloo",
                links=[Link("top2000", "5", "Abba", "Waterloo")],
            ),
        }
        index = CatalogIndex.from_datasets(
            [top40, top2000], Catalog(songs, Path("mem")), log
        )
        # Sorted by key (not catalog order); the name comes from the first
        # sorted raw (top2000 before top40), not the first-linked one.
        assert index.implicit_pairs == [
            ImplicitPair(
                ("abba", "waterloo"),
                [("top2000", "5"), ("top40", "5")],
                ["3", "4"],
                "Abba",
                "Waterloo",
            ),
            ImplicitPair(
                ("nena", "99 luftballons"),
                [("top2000", "2"), ("top40", "2")],
                ["1", "2"],
                "Nena",
                "99 Luftballons",
            ),
        ]

    def test_falls_back_to_raw_lookup(self):
        index = self._index(Catalog({}, Path("mem")))
        result = index.lookup("Nena", "99 Luftballons")
        assert set(result.placements) == {"top40", "top2000"}
        assert index.lookup("Nobody", "Nothing").is_miss

    def test_unbound_charts_name_dangling_links(self):
        song = CatalogSong(
            "1",
            "Nena",
            "99 Luftballons",
            [Alias("Nena", "99 Red Balloons")],
            [
                Link("top40", "2", "Nena", "99 Luftballons"),
                Link("top2000", "77", "Nena", "99 Luftballons (1983)"),
            ],
        )
        index = self._index(Catalog({"1": song}, Path("mem")))
        result = index.lookup("Nena", "99 Red Balloons")
        assert set(result.placements) == {"top40"}
        assert result.unbound_charts == {"top2000"}

    def test_song_with_only_dangling_links(self):
        # Review focus 5.
        song = CatalogSong(
            "1",
            "Nena",
            "Irgendwie",
            [Alias("Nena", "Irgendwie")],
            [Link("top40", "99", "Nena", "Irgendwie")],
        )
        index = self._index(Catalog({"1": song}, Path("mem")))
        result = index.lookup("Nena", "Irgendwie")
        assert result.placements == {}
        assert result.unbound_charts == {"top40"}

    def test_alias_that_normalizes_to_nothing_never_matches(self):
        # Review focus 4.
        song = CatalogSong(
            "1",
            "Nena",
            "?",
            [Alias("Nena", "?")],
            [Link("top40", "2", "Nena", "99 Luftballons")],
        )
        index = self._index(Catalog({"1": song}, Path("mem")))
        assert index.lookup("Nena", "?").unnormalizable

    def test_bind_report_is_exposed(self):
        index = self._index(Catalog({}, Path("mem")))
        assert index.bind_report.all() == []

    def test_lookup_names_the_catalog_song(self):
        song = CatalogSong(
            "1",
            "Nena",
            "99 Luftballons",
            [Alias("Nena", "99 Red Balloons")],
            [Link("top40", "2", "Nena", "99 Luftballons")],
        )
        index = self._index(Catalog({"1": song}, Path("mem")))
        assert index.lookup("Nena", "99 Red Balloons").catalog_song == "1"  # alias
        assert index.lookup("Nena", "99 Luftballons").catalog_song == "1"  # implicit
        assert index.lookup("Scorpions", "Hello Josephine").catalog_song is None
        assert index.lookup("Nobody", "Nothing").catalog_song is None

    def test_unclaimed_leaves_linked_raw_songs_ambiguous(self):
        songs = {
            "1": CatalogSong(
                "1",
                "Nena",
                "99 Luftballons",
                links=[Link("top40", "2", "Nena", "99 Luftballons")],
            ),
            "2": CatalogSong(
                "2",
                "Nena",
                "99 Luftballons",
                links=[Link("top2000", "2", "Nena", "99 Luftballons")],
            ),
        }
        index = self._index(Catalog(songs, Path("mem")))
        plain = index.lookup("Nena", "99 Luftballons")
        assert set(plain.placements) == {"top40", "top2000"}
        unclaimed = index.lookup("Nena", "99 Luftballons", unclaimed=True)
        assert unclaimed.placements == {}
        assert unclaimed.ambiguous_charts == {"top40", "top2000"}


class TestFallback:
    """#179: links decide the charts they name; every other chart resolves by
    name, over every name the song knows, skipping raw songs another catalog
    song links."""

    SG = ("Simon & Garfunkel", "The Sound of Silence")

    def _top40(self):
        # Two spellings with one match key: the plain lookup calls them
        # ambiguous until they are merged.
        a = Song("1", "Simon & Garfunkel", "The Sound of Silence")
        b = Song("2", "Simon and Garfunkel", "The Sound Of Silence")
        return _data(
            "top40",
            [a, b],
            [_week(1966, 1, (3, [a], {})), _week(1966, 2, (5, [b], {}))],
        )

    def _top2000(self, *songs):
        songs = songs or (Song("7", *self.SG),)
        return _data(
            "top2000",
            list(songs),
            [
                Edition(
                    {"year": 2023},
                    2000,
                    [Entry(40 + i, [s]) for i, s in enumerate(songs)],
                )
            ],
        )

    def _merged(self, *extra_links, aliases=()):
        song = CatalogSong(
            "1",
            *self.SG,
            list(aliases),
            [
                Link("top40", "1", "Simon & Garfunkel", "The Sound of Silence"),
                Link("top40", "2", "Simon and Garfunkel", "The Sound Of Silence"),
                *extra_links,
            ],
        )
        return Catalog({"1": song}, Path("mem"))

    def test_merging_spellings_keeps_the_other_charts_history(self):
        # The #172 scenario.
        datasets = [self._top40(), self._top2000()]
        before = CatalogIndex.from_datasets(datasets, Catalog({}, Path("mem")), log)
        assert before.lookup(*self.SG).ambiguous_charts == {"top40"}

        index = CatalogIndex.from_datasets(datasets, self._merged(), log)
        result = index.lookup(*self.SG)
        assert result.placements == {
            "top40": [
                Placement({"year": 1966, "week": 1}, 3, 40),
                Placement({"year": 1966, "week": 2}, 5, 40),
            ],
            "top2000": [Placement({"year": 2023}, 40, 2000)],
        }
        assert result.ambiguous_charts == set()
        assert result.unbound_charts == set()

    def test_a_chart_that_appears_later_is_picked_up(self):
        catalog = self._merged()
        early = CatalogIndex.from_datasets([self._top40()], catalog, log)
        assert set(early.lookup(*self.SG).placements) == {"top40"}
        later = CatalogIndex.from_datasets(
            [self._top40(), self._top2000()], self._merged(), log
        )
        assert set(later.lookup(*self.SG).placements) == {"top40", "top2000"}

    def test_every_name_the_song_knows_is_tried(self):
        # The track spells it "Sounds"; only the display name reaches the
        # Top 2000's "Sound".
        sounds = Song("3", "Simon and Garfunkel", "The Sounds of Silence")
        top40 = _data("top40", [sounds], [_week(1966, 1, (3, [sounds], {}))])
        song = CatalogSong(
            "1",
            *self.SG,
            links=[Link("top40", "3", "Simon and Garfunkel", "The Sounds of Silence")],
        )
        index = CatalogIndex.from_datasets(
            [top40, self._top2000()], Catalog({"1": song}, Path("mem")), log
        )
        assert CatalogIndex.from_datasets(
            [top40, self._top2000()], Catalog({}, Path("mem")), log
        ).lookup("Simon and Garfunkel", "The Sounds of Silence").placements == {
            "top40": [Placement({"year": 1966, "week": 1}, 3, 40)]
        }
        result = index.lookup("Simon and Garfunkel", "The Sounds of Silence")
        assert result.placements["top2000"] == [Placement({"year": 2023}, 40, 2000)]

    def test_a_raw_song_another_catalog_song_links_is_skipped(self):
        # The explicit alias reaches song 1; the cover's raw name alone would
        # cancel with song 1's as an implicit pair.
        catalog = self._merged(aliases=[Alias(*self.SG)])
        cover = CatalogSong(
            "2",
            "Simon & Garfunkel",
            "The Sound of Silence (cover)",
            links=[Link("top2000", "7", *self.SG)],
        )
        catalog = Catalog({**catalog.songs, "2": cover}, Path("mem"))
        index = CatalogIndex.from_datasets(
            [self._top40(), self._top2000()], catalog, log
        )
        result = index.lookup(*self.SG)
        assert set(result.placements) == {"top40"}
        assert result.ambiguous_charts == set()

    def test_two_names_matching_two_raw_songs_is_ambiguous(self):
        top2000 = self._top2000(
            Song("7", *self.SG), Song("9", "Paul Simon", "The Sound of Silence")
        )
        catalog = self._merged(aliases=[Alias("Paul Simon", "The Sound of Silence")])
        index = CatalogIndex.from_datasets([self._top40(), top2000], catalog, log)
        result = index.lookup(*self.SG)
        assert set(result.placements) == {"top40"}
        assert result.ambiguous_charts == {"top2000"}

    def test_a_chart_with_only_a_dangling_link_gets_no_fallback(self):
        gone = Link("top2000", "77", "Simon & Garfunkel", "The Sound of Silence (live)")
        index = CatalogIndex.from_datasets(
            [self._top40(), self._top2000()], self._merged(gone), log
        )
        result = index.lookup(*self.SG)
        assert set(result.placements) == {"top40"}
        assert result.unbound_charts == {"top2000"}

    def _linked_by_ids(self, live_title, top2000_song):
        """A song reached by its alias, linking Top 40 raw song 3 by title id;
        the link recorded "Sounds of Silence", the live raw song may differ."""
        live = Song("3", "Simon and Garfunkel", live_title)
        top40 = _data(
            "top40", [live], [_week(1966, 1, (3, [live], {"top40.nl/title": "9"}))]
        )
        song = CatalogSong(
            "1",
            "Simon & Garfunkel",
            "The Sound of Silence (1965)",
            [Alias("Simon & Garfunkel", "The Sound of Silence (1965)")],
            [
                Link(
                    "top40",
                    "3",
                    "Simon and Garfunkel",
                    "Sounds of Silence",
                    {"top40.nl/title": "9"},
                )
            ],
        )
        catalog = Catalog({"1": song}, Path("mem"))
        datasets = [top40, self._top2000(top2000_song)]
        return CatalogIndex.from_datasets(datasets, catalog, log)

    def test_a_links_recorded_name_reaches_an_unlinked_chart(self):
        index = self._linked_by_ids(
            "Sounds Of Silence (Mono)",
            Song("8", "Simon and Garfunkel", "Sounds of Silence"),
        )
        result = index.lookup("Simon & Garfunkel", "The Sound of Silence (1965)")
        assert result.placements["top2000"] == [Placement({"year": 2023}, 40, 2000)]

    def test_a_links_live_name_reaches_an_unlinked_chart(self):
        index = self._linked_by_ids(
            "Sounds Of Silence (Mono)",
            Song("8", "Simon and Garfunkel", "Sounds Of Silence (Mono)"),
        )
        result = index.lookup("Simon & Garfunkel", "The Sound of Silence (1965)")
        assert result.placements["top2000"] == [Placement({"year": 2023}, 40, 2000)]

    def test_a_dangling_links_live_name_is_not_tried(self):
        # From scratch, Top 40 id 5 now holds another song: the link dangles,
        # and that song's name must not pull its Top 2000 history in.
        other = Song("5", "B", "U")
        top40 = _data("top40", [other], [_week(1990, 1, (1, [other], {}))])
        song = CatalogSong(
            "1", "A", "T", [Alias("A", "T")], [Link("top40", "5", "A", "T")]
        )
        index = CatalogIndex.from_datasets(
            [top40, self._top2000(Song("8", "B", "U"))],
            Catalog({"1": song}, Path("mem")),
            log,
        )
        result = index.lookup("A", "T")
        assert "top2000" not in result.placements
        assert result.ambiguous_charts == set()
        assert result.unbound_charts == {"top40"}

    def test_check_lists_ambiguous_fallbacks_without_counting_them(self):
        top2000 = self._top2000(
            Song("7", *self.SG), Song("9", "Paul Simon", "The Sound of Silence")
        )
        catalog = self._merged(aliases=[Alias("Paul Simon", "The Sound of Silence")])
        index = CatalogIndex.from_datasets([self._top40(), top2000], catalog, log)
        result = check_catalog(index, catalog)
        assert (
            "ambiguous fallback: song 1 (Simon & Garfunkel - The Sound of Silence) "
            "top2000: 7 (Simon & Garfunkel - The Sound of Silence), "
            "9 (Paul Simon - The Sound of Silence)"
        ) in result.lines
        assert result.problems == 0

    def test_check_is_silent_about_unambiguous_fallbacks(self):
        catalog = self._merged()
        index = CatalogIndex.from_datasets(
            [self._top40(), self._top2000()], catalog, log
        )
        lines = check_catalog(index, catalog).lines
        assert not [line for line in lines if "fallback" in line]


HITLISTS = {"top40": ["year", "week"], "top2000": ["year"]}


def _acquired(axes, *entries):
    """entries: (artist, title, source_ids)."""
    raw = tuple(
        RawEntry(i + 1, (RawSong(a, t),), ids) for i, (a, t, ids) in enumerate(entries)
    )
    return AcquiredEdition(EditionRef(axes), len(raw), raw)


def _acquire(data_dir, existing, chart, editions):
    data, _ = merge_acquired(
        existing,
        chart,
        HITLISTS[chart],
        editions,
        data_dir / f"{chart}.json",
        log,
        replace=existing is not None,
    )
    write_dataset_file(data, data_dir / f"{chart}.json", HITLISTS, log)


def _history(index):
    scorpions = index.lookup("Scorpions", "Hello Josephine")
    nena = index.lookup("Nena", "99 Luftballons")
    return scorpions, nena


class TestDurability:
    """The criterion's third clause: hand corrections survive a full
    re-acquisition, both --force over the file and from scratch."""

    V1_TOP40 = [
        _acquired(
            {"year": 1965, "week": 1},
            ("The Scorpions ((GBR))", "Hello Josephine", {"top40.nl/title": "75"}),
            ("Nena", "99 Luftballons", {"top40.nl/title": "900"}),
        )
    ]
    V1_TOP2000 = [
        _acquired(
            {"year": 2023},
            ("Scorpions", "Hello Josephine", {}),
            ("Nena", "99 Luftballons", {}),
        )
    ]
    # The source respelled every song: the Top 40 keeps its ids (re-bind by
    # source id); the Top 2000 has none, so Scorpions re-binds by name and
    # Nena's new title is dangling by design.
    V2_TOP40 = [
        _acquired(
            {"year": 1965, "week": 1},
            (
                "Scorpions ((GBR)) & The Hurricanes",
                "Hello Josephine",
                {"top40.nl/title": "75"},
            ),
            ("Nena", "99 Luftballons", {"top40.nl/title": "900"}),
        )
    ]
    V2_TOP2000 = [
        _acquired(
            {"year": 2023},
            ("The Scorpions", "Hello Josephine", {}),
            ("Nena", "99 Luftballons (1983)", {}),
        )
    ]

    def _seed(self, tmp_path):
        data_dir = tmp_path / "data"
        _acquire(data_dir, None, "top40", self.V1_TOP40)
        _acquire(data_dir, None, "top2000", self.V1_TOP2000)
        datasets = {d.chart: d for d in read_dataset(data_dir, HITLISTS, log)}
        catalog = Catalog(
            {
                "1": CatalogSong(
                    "1",
                    "Scorpions",
                    "Hello Josephine",
                    [Alias("Scorpions", "Hello Josephine")],
                    [
                        Link(
                            "top40",
                            "1",
                            "The Scorpions ((GBR))",
                            "Hello Josephine",
                            {"top40.nl/title": "75"},
                        ),
                        Link("top2000", "1", "Scorpions", "Hello Josephine"),
                    ],
                ),
                "2": CatalogSong(
                    "2",
                    "Nena",
                    "99 Luftballons",
                    [Alias("Nena", "99 Luftballons")],
                    [
                        Link(
                            "top40",
                            "2",
                            "Nena",
                            "99 Luftballons",
                            {"top40.nl/title": "900"},
                        ),
                        Link("top2000", "2", "Nena", "99 Luftballons"),
                    ],
                ),
            },
            catalog_path(data_dir),
        )
        write_catalog_file(catalog, catalog.source, log)
        return data_dir, datasets

    def _assert_v1(self, index):
        scorpions, nena = _history(index)
        assert scorpions.placements == {
            "top40": [Placement({"year": 1965, "week": 1}, 1, 2)],
            "top2000": [Placement({"year": 2023}, 1, 2)],
        }
        assert nena.placements == {
            "top40": [Placement({"year": 1965, "week": 1}, 2, 2)],
            "top2000": [Placement({"year": 2023}, 2, 2)],
        }

    def _assert_v2(self, index):
        scorpions, nena = _history(index)
        assert scorpions.placements == {
            "top40": [Placement({"year": 1965, "week": 1}, 1, 2)],
            "top2000": [Placement({"year": 2023}, 1, 2)],
        }
        assert scorpions.unbound_charts == set()
        assert nena.placements == {
            "top40": [Placement({"year": 1965, "week": 1}, 2, 2)]
        }
        assert nena.unbound_charts == {"top2000"}

    def test_before_any_reacquisition(self, tmp_path):
        data_dir, datasets = self._seed(tmp_path)
        catalog = read_catalog(catalog_path(data_dir), log)
        self._assert_v1(
            CatalogIndex.from_datasets(list(datasets.values()), catalog, log)
        )

    def test_survives_force_reacquisition(self, tmp_path):
        data_dir, datasets = self._seed(tmp_path)
        _acquire(data_dir, datasets["top40"], "top40", self.V2_TOP40)
        _acquire(data_dir, datasets["top2000"], "top2000", self.V2_TOP2000)
        live = read_dataset(data_dir, HITLISTS, log)
        # --force keeps the songs table: the respelled songs got new ids 3.
        assert {d.chart: sorted(d.songs) for d in live} == {
            "top40": ["1", "2", "3"],
            "top2000": ["1", "2", "3", "4"],
        }
        catalog = read_catalog(catalog_path(data_dir), log)
        index = CatalogIndex.from_datasets(live, catalog, log)
        self._assert_v2(index)
        states = {(s.link.chart, s.state) for s in index.bind_report.all()}
        assert states == {
            ("top40", "rebound"),
            ("top40", "bound"),
            ("top2000", "rebound"),
            ("top2000", "dangling"),
        }
        # Verify the Top 40 Scorpions link re-bound by source_id: its
        # artist changed to a different match_key, so only the carried id can
        # re-bind it.
        (scorpions_top40,) = [
            s
            for s in index.bind_report.all()
            if s.link.chart == "top40" and s.state == "rebound"
        ]
        assert scorpions_top40.previous == "1"
        assert scorpions_top40.link.song == "3"
        assert scorpions_top40.link.source_ids == {"top40.nl/title": "75"}
        assert scorpions_top40.link.artist == "Scorpions ((GBR)) & The Hurricanes"

    def test_survives_from_scratch_reacquisition(self, tmp_path):
        data_dir, _ = self._seed(tmp_path)
        for name in ("top40.json", "top2000.json"):
            (data_dir / name).unlink()
        _acquire(data_dir, None, "top40", self.V2_TOP40)
        _acquire(data_dir, None, "top2000", self.V2_TOP2000)
        live = read_dataset(data_dir, HITLISTS, log)
        assert {d.chart: sorted(d.songs) for d in live} == {
            "top40": ["1", "2"],
            "top2000": ["1", "2"],
        }
        catalog = read_catalog(catalog_path(data_dir), log)
        index = CatalogIndex.from_datasets(live, catalog, log)
        self._assert_v2(index)
        states = {(s.link.chart, s.state) for s in index.bind_report.all()}
        assert states == {
            ("top40", "bound"),
            ("top2000", "bound"),
            ("top2000", "dangling"),
        }

    def test_survives_from_scratch_reacquisition_in_another_order(self, tmp_path):
        # The source now lists Nena first, so from scratch the two Top 40 ids
        # swap: each link's only candidate is the id the other is leaving.
        data_dir, _ = self._seed(tmp_path)
        for name in ("top40.json", "top2000.json"):
            (data_dir / name).unlink()
        swapped = [
            _acquired(
                {"year": 1965, "week": 1},
                ("Nena", "99 Luftballons", {"top40.nl/title": "900"}),
                ("The Scorpions ((GBR))", "Hello Josephine", {"top40.nl/title": "75"}),
            )
        ]
        _acquire(data_dir, None, "top40", swapped)
        _acquire(data_dir, None, "top2000", self.V1_TOP2000)
        live = read_dataset(data_dir, HITLISTS, log)
        catalog = read_catalog(catalog_path(data_dir), log)
        index = CatalogIndex.from_datasets(live, catalog, log)
        assert index.bind_report.with_state("dangling") == []
        scorpions, nena = _history(index)
        assert scorpions.placements["top40"] == [
            Placement({"year": 1965, "week": 1}, 2, 2)
        ]
        assert nena.placements["top40"] == [Placement({"year": 1965, "week": 1}, 1, 2)]
        write_catalog_file(catalog, catalog.source, log)


class TestCheck:
    def test_report_lines_counts_rebound_dangling_and_pairs(self, tmp_path):
        s40 = Song("9", "Scorpions ((GBR))", "Hello Josephine")
        b40 = Song("5", "Bangles", "Eternal Flame")
        top40 = _data(
            "top40",
            [s40, b40],
            [_week(1965, 1, (1, [s40], {"top40.nl/title": "75"}), (2, [b40], {}))],
        )
        b100 = Song("3", "The Bangles", "Eternal Flame")
        top100 = _data(
            "top100", [b100], [Edition({"year": 1989}, 100, [Entry(4, [b100])])]
        )
        catalog = Catalog(
            {
                "1": CatalogSong(
                    "1",
                    "Scorpions",
                    "Hello Josephine",
                    [Alias("Scorpions", "Hello Josephine")],
                    [
                        Link(
                            "top40",
                            "1",
                            "The Scorpions ((GBR))",
                            "Hello Josephine",
                            {"top40.nl/title": "75"},
                        ),
                        Link("top2000", "77", "Scorpions", "Hello Josephine"),
                    ],
                ),
                "2": CatalogSong(
                    "2",
                    "Bangles",
                    "Eternal Flame",
                    links=[Link("top40", "5", "Bangles", "Eternal Flame")],
                ),
                "3": CatalogSong(
                    "3",
                    "The Bangles",
                    "Eternal Flame",
                    links=[Link("top100", "3", "The Bangles", "Eternal Flame")],
                ),
            },
            tmp_path / "catalog.json",
        )
        index = CatalogIndex.from_datasets([top40, top100], catalog, log)
        result = check_catalog(index, catalog)
        assert result.lines == [
            "catalog: 3 songs, 1 alias, 4 links",
            "links: 2 bound, 1 re-bound, 1 dangling",
            "re-bound: song 1 (Scorpions - Hello Josephine) top40 1 -> 9",
            "dangling: song 1 (Scorpions - Hello Josephine) top2000 77 "
            "(recorded: Scorpions - Hello Josephine)",
            "implicit alias pair: top100 3 and top40 5 (The Bangles - Eternal Flame) "
            "link different songs",
        ]
        assert result.problems == 2
        assert result.changed

    def test_clean_report(self, tmp_path):
        raw = Song("1", "A", "T")
        data = _data("top40", [raw], [_week(1965, 1, (1, [raw], {}))])
        catalog = Catalog(
            {"1": CatalogSong("1", "A", "T", links=[Link("top40", "1", "A", "T")])},
            tmp_path / "catalog.json",
        )
        result = check_catalog(
            CatalogIndex.from_datasets([data], catalog, log), catalog
        )
        assert result == CheckResult(
            [
                "catalog: 1 song, 0 aliases, 1 link",
                "links: 1 bound, 0 re-bound, 0 dangling",
            ],
            0,
            False,
        )

    def test_a_rebind_held_by_another_song_names_it(self):
        # #173 through check: song 1's only candidate is song 2's raw song.
        raw = Song("5", "Scorpions", "Hello Josephine")
        data = _data(
            "top40", [raw], [_week(1965, 1, (1, [raw], {"top40.nl/title": "75"}))]
        )
        ids = {"top40.nl/title": "75"}
        one = CatalogSong(
            "1",
            "Scorpions",
            "Hello Josephine",
            links=[Link("top40", "9", "Scorpions", "Hello Josephine", dict(ids))],
        )
        two = CatalogSong(
            "2",
            "Scorpions",
            "Hello Josephine (live)",
            links=[Link("top40", "5", "Scorpions", "Hello Josephine", dict(ids))],
        )
        catalog = Catalog({"1": one, "2": two}, Path("mem"))
        result = check_catalog(
            CatalogIndex.from_datasets([data], catalog, log), catalog
        )
        assert (
            "dangling: song 1 (Scorpions - Hello Josephine) top40 9 (recorded: "
            "Scorpions - Hello Josephine; top40 5 is linked by @2)"
        ) in result.lines
        assert result.problems == 1

    def test_stray_catalog_files(self, tmp_path):
        (tmp_path / "catalog.json").write_text(
            '{"catalog": 1, "songs": {}}', encoding="utf-8"
        )
        sub = tmp_path / "old"
        sub.mkdir()
        (sub / "catalog.json").write_text(
            '{"catalog": 1, "songs": {}}', encoding="utf-8"
        )
        (sub / "top40.json").write_text('{"chart": "top40"}', encoding="utf-8")
        (sub / "broken.json").write_text("{", encoding="utf-8")
        assert stray_catalog_files(tmp_path, log) == [sub / "catalog.json"]
