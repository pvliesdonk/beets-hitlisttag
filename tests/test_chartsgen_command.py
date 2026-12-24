"""Command-level tests for chartsgen.

Existing CHARTS tags are seeded through the *file* (via MediaFile), never
through the beets database: a prototype of this command read existing charts
from the database and destroyed file-only charts whenever the database lagged
the file (recorded on issue #78). Database-seeded tests cannot observe that
class of bug.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from beets import config, ui
from beets.library import Item
from beets.plugins import find_plugins, load_plugins
from beets.util import syspath
from mediafile import MediaFile

from beetsplug.hitlisttag import HitlistTag
from beetsplug.hitlisttag.charts import Chart, ChartList

RSRC = Path(__file__).parent / "rsrc"

_counter = itertools.count()


@pytest.fixture
def env(tmp_path):
    """A TestHelper with the plugin loaded and dataset_dir pointing at tmp_path.

    Imported inside the fixture for the same sys.path reason as
    tests/test_commands.py. Yields (helper, plugin, dataset_dir).
    """
    from beets.test.helper import TestHelper

    helper = TestHelper()
    with helper:
        config["plugins"] = ["hitlisttag"]
        config["hitlisttag"]["dataset_dir"] = str(tmp_path)
        load_plugins()
        plugin = next(p for p in find_plugins() if isinstance(p, HitlistTag))
        yield helper, plugin, tmp_path


def _opts(**kwargs):
    return SimpleNamespace(**kwargs)


def _helper_temp_path(helper) -> Path:
    """TestHelper's temp dir as a Path across beets versions.

    beets 2.13 renamed ``TestHelper.temp_dir`` (bytes) to ``temp_path``
    (a ``Path``); the declared floor is beets 2.12, so support both.
    """
    if hasattr(helper, "temp_path"):
        return helper.temp_path
    return Path(os.fsdecode(helper.temp_dir))


def _add_file_item(helper, **kwargs):
    """Add a library item backed by a real copied audio file."""
    dest = _helper_temp_path(helper) / f"track_{next(_counter)}.mp3"
    shutil.copy(RSRC / "empty.mp3", dest)
    return helper.add_item(path=str(dest), format="MP3", **kwargs)


def _write_dataset(dataset_dir: Path, name: str, data: dict) -> None:
    (dataset_dir / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")


def _seed_file_charts(item, chartlist: ChartList) -> None:
    """Write a CHARTS tag directly to the item's file, bypassing the DB."""
    mf = MediaFile(syspath(item.path))
    mf.charts = chartlist.to_json_string()
    mf.save()


def _file_charts(item) -> list[dict]:
    """Read the CHARTS tag back from the file as parsed JSON."""
    raw = MediaFile(syspath(item.path)).charts
    return json.loads(raw) if raw else []


def _make_chart(
    name: str,
    chart_type: tuple[str, ...] = ("year",),
    positions: dict | None = None,
    score: int = 100,
    highest: int = 1,
) -> Chart:
    chart = Chart(name)
    chart.score = score
    chart.highest = highest
    chart.chart_type = list(chart_type)
    chart.positions = positions if positions is not None else {"1999": 2}
    return chart


_TOP2000 = {
    "chart": "top2000",
    "songs": {"1": {"artist": "Artist A", "title": "Song A"}},
    "editions": [
        {
            "axes": {"year": 2022},
            "size": 3,
            "entries": [{"position": 1, "songs": ["1"]}],
        },
        {
            "axes": {"year": 2023},
            "size": 3,
            "entries": [{"position": 3, "songs": ["1"]}],
        },
    ],
}


class TestRegistrationAndGuards:
    def test_chartsgen_command_registered(self, env):
        helper, plugin, dataset_dir = env
        assert "chartsgen" in [c.name for c in plugin.commands()]

    def test_unconfigured_dataset_dir_is_user_error(self, env):
        helper, plugin, dataset_dir = env
        config["hitlisttag"]["dataset_dir"] = None
        with pytest.raises(ui.UserError, match="dataset_dir"):
            plugin.generate(helper.lib, _opts(), [])

    def test_malformed_dataset_is_user_error(self, env):
        helper, plugin, dataset_dir = env
        (dataset_dir / "broken.json").write_text("{not json", encoding="utf-8")
        with pytest.raises(ui.UserError, match="broken.json"):
            plugin.generate(helper.lib, _opts(), [])

    def test_empty_run_prints_summary(self, env, capsys):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        plugin.generate(helper.lib, _opts(), [])
        assert "Generated charts for 0 of 0 tracks." in capsys.readouterr().out

    def test_empty_dataset_dir_is_user_error(self, env):
        helper, plugin, dataset_dir = env
        with pytest.raises(ui.UserError, match="no chart data"):
            plugin.generate(helper.lib, _opts(), [])


class TestGeneration:
    def test_matched_track_gets_tag_written_to_file(self, env, capsys):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Artist A", title="Song A")

        plugin.generate(helper.lib, _opts(), [])

        charts = _file_charts(item)
        assert charts == [
            {
                "name": "top2000",
                "score": 4,  # (3+1-1) + (3+1-3)
                "highest": 1,
                "chart_type": ["year"],
                "positions": {"2022": 1, "2023": 3},
            }
        ]
        assert "Generated charts for 1 of 1 tracks." in capsys.readouterr().out

    def test_flexible_fields_materialized_like_chartsupdate(self, env):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Artist A", title="Song A")

        plugin.generate(helper.lib, _opts(), [])

        fresh = helper.lib.get_item(item.id)
        assert fresh["top2000"] is True
        assert fresh["top2000_score"] == 4
        assert fresh["top2000_highest"] == "1"

    def test_unknown_chart_in_file_survives(self, env):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Artist A", title="Song A")
        foreign = _make_chart("someones_chart", positions={"1999": 2}, score=7)
        _seed_file_charts(item, ChartList([foreign]))

        plugin.generate(helper.lib, _opts(), [])

        charts = {c["name"]: c for c in _file_charts(item)}
        assert charts["someones_chart"] == foreign.to_dict()
        assert "top2000" in charts

    def test_covered_chart_without_match_survives(self, env):
        # Dataset covers top2000, but only with Artist A; the item's
        # externally written top2000 object must survive untouched, while
        # its top40 match is generated (decision 1 in the spec).
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        _write_dataset(
            dataset_dir,
            "top40",
            {
                "chart": "top40",
                "songs": {"1": {"artist": "Artist B", "title": "Song B"}},
                "editions": [
                    {
                        "axes": {"year": 2023, "week": 40},
                        "size": 40,
                        "entries": [{"position": 2, "songs": ["1"]}],
                    }
                ],
            },
        )
        item = _add_file_item(helper, artist="Artist B", title="Song B")
        external_top2000 = _make_chart("top2000", positions={"1999": 5}, score=42)
        _seed_file_charts(item, ChartList([external_top2000]))

        plugin.generate(helper.lib, _opts(), [])

        charts = {c["name"]: c for c in _file_charts(item)}
        assert charts["top2000"] == external_top2000.to_dict()
        assert charts["top40"]["positions"] == {"2023": {"40": 2}}
        assert charts["top40"]["score"] == 39

    def test_unmatched_track_reported_not_touched(self, env, capsys):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Nobody", title="Nothing")

        plugin.generate(helper.lib, _opts(), [])

        out = capsys.readouterr().out
        assert "Generated charts for 0 of 1 tracks." in out
        assert "Unmatched tracks:" in out
        assert _file_charts(item) == []

    def test_ambiguous_chart_reported_and_skipped(self, env, capsys):
        helper, plugin, dataset_dir = env
        ambiguous = {
            "chart": "top2000",
            "songs": {
                "1": {"artist": "Artist A", "title": "Song A"},
                "2": {"artist": "artist a", "title": "song a"},
            },
            "editions": [
                {
                    "axes": {"year": 2023},
                    "size": 3,
                    "entries": [
                        {"position": 1, "songs": ["1"]},
                        {"position": 2, "songs": ["2"]},
                    ],
                }
            ],
        }
        _write_dataset(dataset_dir, "top2000", ambiguous)
        item = _add_file_item(helper, artist="Artist A", title="Song A")

        plugin.generate(helper.lib, _opts(), [])

        out = capsys.readouterr().out
        assert "Generated charts for 0 of 1 tracks." in out
        assert "Ambiguous tracks" in out
        assert "top2000" in out
        assert _file_charts(item) == []

    def test_partial_ambiguity_still_generates_matched_chart(self, env, capsys):
        # Ambiguous in top2000 but cleanly matched in top40: the matched
        # chart is generated, the ambiguity is reported, and the track
        # counts as generated (not unmatched).
        helper, plugin, dataset_dir = env
        ambiguous = {
            "chart": "top2000",
            "songs": {
                "1": {"artist": "Artist A", "title": "Song A"},
                "2": {"artist": "artist a", "title": "song a"},
            },
            "editions": [
                {
                    "axes": {"year": 2023},
                    "size": 3,
                    "entries": [
                        {"position": 1, "songs": ["1"]},
                        {"position": 2, "songs": ["2"]},
                    ],
                }
            ],
        }
        _write_dataset(dataset_dir, "top2000", ambiguous)
        _write_dataset(
            dataset_dir,
            "top40",
            {
                "chart": "top40",
                "songs": {"1": {"artist": "Artist A", "title": "Song A"}},
                "editions": [
                    {
                        "axes": {"year": 2023, "week": 40},
                        "size": 40,
                        "entries": [{"position": 2, "songs": ["1"]}],
                    }
                ],
            },
        )
        item = _add_file_item(helper, artist="Artist A", title="Song A")

        plugin.generate(helper.lib, _opts(), [])

        out = capsys.readouterr().out
        charts = _file_charts(item)
        assert [c["name"] for c in charts] == ["top40"]
        assert charts[0]["positions"] == {"2023": {"40": 2}}
        assert "Ambiguous tracks" in out
        assert "top2000" in out
        assert "Generated charts for 1 of 1 tracks." in out

    def test_unnormalizable_track_reported_separately(self, env, capsys):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        _add_file_item(helper, artist="!!!", title="???")

        plugin.generate(helper.lib, _opts(), [])

        out = capsys.readouterr().out
        assert "Tracks whose artist/title normalize to nothing:" in out
        assert "Unmatched tracks:" not in out

    def test_unparseable_tag_overwritten_and_reported(self, env, capsys):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Artist A", title="Song A")
        mf = MediaFile(syspath(item.path))
        mf.charts = "this is not json"
        mf.save()

        plugin.generate(helper.lib, _opts(), [])

        charts = _file_charts(item)
        assert [c["name"] for c in charts] == ["top2000"]
        assert "Existing CHARTS tags that did not parse:" in capsys.readouterr().out

    def test_unparseable_tag_on_unmatched_track_left_on_disk(self, env, capsys):
        """A miss never writes, so the corrupt tag survives — but is reported.

        The overwrite of an unparseable tag is a consequence of generating
        data for the track, not an end in itself: a track that matches
        nothing keeps whatever its file held.
        """
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Nobody", title="Nothing")
        mf = MediaFile(syspath(item.path))
        mf.charts = "this is not json"
        mf.save()

        plugin.generate(helper.lib, _opts(), [])

        assert MediaFile(syspath(item.path)).charts == "this is not json"
        out = capsys.readouterr().out
        assert "Existing CHARTS tags that did not parse:" in out
        assert "Unmatched tracks:" in out

    def test_query_restricts_generation_to_matched_items(self, env, capsys):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        matched = _add_file_item(
            helper, artist="Artist A", title="Song A", album="AlbumOne"
        )
        other = _add_file_item(
            helper, artist="Artist A", title="Song A", album="AlbumTwo"
        )

        plugin.generate(helper.lib, _opts(), ["album:AlbumOne"])

        assert _file_charts(matched) != []
        assert _file_charts(other) == []
        assert "Generated charts for 1 of 1 tracks." in capsys.readouterr().out


class TestFileErrors:
    def test_unreadable_file_skipped_run_continues(self, env, capsys):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        bad = _add_file_item(helper, artist="Artist A", title="Song A")
        Path(bad.path.decode()).write_text("not audio", encoding="utf-8")
        good = _add_file_item(helper, artist="Artist A", title="Song A")

        plugin.generate(helper.lib, _opts(), [])

        out = capsys.readouterr().out
        assert "Generated charts for 1 of 2 tracks." in out
        assert "Unreadable files:" in out
        assert _file_charts(good) != []

    def test_write_failure_reported(self, env, capsys, monkeypatch):
        from beets.library import Item

        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        _add_file_item(helper, artist="Artist A", title="Song A")
        monkeypatch.setattr(Item, "try_write", lambda self, *a, **k: False)

        plugin.generate(helper.lib, _opts(), [])

        out = capsys.readouterr().out
        assert "Generated charts for 0 of 1 tracks." in out
        assert "Files that could not be written:" in out

        fresh = next(iter(helper.lib.items()))
        assert "top2000" not in fresh._values_flex
        assert "charts" not in fresh._values_flex


# ── round trip: the milestone's indistinguishability criterion ──────────────


class TestRoundTrip:
    def test_generated_tag_indistinguishable_from_external(self, env, capsys):
        """The consuming commands treat a generated tag exactly as an
        externally produced one.

        The external item receives the very bytes chartsgen wrote for the
        generated item — seeded through the file with matching audio
        metadata and pulled in via ``Item.read()``, the way an import
        would. ``chartsupdate`` must then materialize identical fields,
        and ``charts``/``hitlist`` must show both items alike.
        """
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        gen = _add_file_item(
            helper, artist="Artist A", title="Song A", album="GenAlbum"
        )
        ext = _add_file_item(
            helper, artist="Artist A", title="Song A", album="ExtAlbum"
        )

        plugin.generate(helper.lib, _opts(), ["album:GenAlbum"])

        raw = MediaFile(syspath(gen.path)).charts
        assert raw
        mf = MediaFile(syspath(ext.path))
        mf.artist = "Artist A"
        mf.title = "Song A"
        mf.album = "ExtAlbum"
        mf.charts = raw
        mf.save()
        ext.read()
        ext.store()

        plugin.update(helper.lib, _opts(), [])

        fresh_gen = helper.lib.get_item(gen.id)
        fresh_ext = helper.lib.get_item(ext.id)
        assert (
            fresh_gen["charts"].to_json_string() == fresh_ext["charts"].to_json_string()
        )
        for field in (
            "top2000",
            "top2000_score",
            "top2000_highest",
            "top2000_when",
        ):
            assert fresh_gen[field] == fresh_ext[field]

        capsys.readouterr()
        plugin.show_charts(helper.lib, _opts(full=False), [])
        out = capsys.readouterr().out
        assert out.count("top2000:") == 2

        plugin.show_hitlist(
            helper.lib,
            _opts(format=None, show_missing=False),
            ["top2000", "2022"],
        )
        out = capsys.readouterr().out
        assert "GenAlbum" in out
        assert "ExtAlbum" in out


class TestUnchangedNotRewritten:
    """#150: a track whose CHARTS data would not change is not rewritten."""

    def _count_writes(self, monkeypatch) -> list[str]:
        writes: list[str] = []
        real = Item.try_write

        def counting(self, *args, **kwargs):
            writes.append(self.title)
            return real(self, *args, **kwargs)

        monkeypatch.setattr(Item, "try_write", counting)
        return writes

    def test_second_run_writes_nothing(self, env, capsys, monkeypatch):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Artist A", title="Song A")
        plugin.generate(helper.lib, _opts(), [])
        capsys.readouterr()
        mtime = os.stat(syspath(item.path)).st_mtime_ns
        writes = self._count_writes(monkeypatch)

        plugin.generate(helper.lib, _opts(), [])

        assert writes == []
        assert os.stat(syspath(item.path)).st_mtime_ns == mtime
        out = capsys.readouterr().out
        assert "Generated charts for 1 of 1 tracks." in out
        assert "Already up to date, not rewritten: 1." in out

    def test_changed_dataset_still_writes(self, env, monkeypatch):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Artist A", title="Song A")
        plugin.generate(helper.lib, _opts(), [])
        grown = json.loads(json.dumps(_TOP2000))
        grown["editions"].append(
            {
                "axes": {"year": 2024},
                "size": 3,
                "entries": [{"position": 2, "songs": ["1"]}],
            }
        )
        _write_dataset(dataset_dir, "top2000", grown)
        writes = self._count_writes(monkeypatch)

        plugin.generate(helper.lib, _opts(), [])

        assert writes == ["Song A"]
        assert _file_charts(item)[0]["positions"] == {"2022": 1, "2023": 3, "2024": 2}

    def test_same_data_formatted_differently_is_unchanged(self, env, monkeypatch):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Artist A", title="Song A")
        plugin.generate(helper.lib, _opts(), [])
        mf = MediaFile(syspath(item.path))
        mf.charts = json.dumps(json.loads(mf.charts), indent=2, sort_keys=True)
        mf.save()
        writes = self._count_writes(monkeypatch)

        plugin.generate(helper.lib, _opts(), [])

        assert writes == []

    def test_database_behind_the_file_is_updated_without_a_write(
        self, env, monkeypatch
    ):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Artist A", title="Song A")
        plugin.generate(helper.lib, _opts(), [])
        # The file holds the generated tag; make the database forget it.
        item = helper.lib.get_item(item.id)
        item.charts = None
        for field in ("top2000", "top2000_score"):
            del item[field]
        item.store()
        assert helper.lib.get_item(item.id).get("top2000_score") is None
        writes = self._count_writes(monkeypatch)

        plugin.generate(helper.lib, _opts(), [])

        assert writes == []
        fresh = helper.lib.get_item(item.id)
        assert fresh.charts.get_chart("top2000").score == 4
        assert fresh["top2000"] is True
        assert fresh["top2000_score"] == 4
        assert fresh["top2000_highest"] == "1"  # declared a string field

    def test_second_run_with_a_foreign_chart_in_the_tag_writes_nothing(
        self, env, monkeypatch
    ):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Artist A", title="Song A")
        _seed_file_charts(item, ChartList([_make_chart("kerst")]))
        plugin.generate(helper.lib, _opts(), [])
        assert [c["name"] for c in _file_charts(item)] == ["kerst", "top2000"]
        writes = self._count_writes(monkeypatch)

        plugin.generate(helper.lib, _opts(), [])

        assert writes == []

    def _generated_tag(self, env) -> tuple:
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Artist A", title="Song A")
        plugin.generate(helper.lib, _opts(), [])
        return item, _file_charts(item)

    @pytest.mark.parametrize(
        ("key", "value"),
        [("score", 4.0), ("highest", True)],
        ids=["float-score-unparseable", "bool-highest"],
    )
    def test_equal_by_value_but_not_by_type_is_rewritten(
        self, env, monkeypatch, key, value
    ):
        helper, plugin, dataset_dir = env
        item, charts = self._generated_tag(env)
        charts[0][key] = value
        mf = MediaFile(syspath(item.path))
        mf.charts = json.dumps(charts)
        mf.save()
        writes = self._count_writes(monkeypatch)

        plugin.generate(helper.lib, _opts(), [])

        assert writes == ["Song A"]
        assert _file_charts(item)[0][key] == {"score": 4, "highest": 1}[key]
        assert type(_file_charts(item)[0][key]) is int


# ── the song catalog and the `variants` setting ─────────────────────────────


def _edition(axes: dict, size: int, *entries: tuple[int, str]) -> dict:
    return {
        "axes": axes,
        "size": size,
        "entries": [{"position": p, "songs": [sid]} for p, sid in entries],
    }


def _dataset(dataset_dir, chart, songs: dict, *editions: dict) -> None:
    """``songs`` maps a raw id to (artist, title)."""
    _write_dataset(
        dataset_dir,
        chart,
        {
            "chart": chart,
            "songs": {s: {"artist": a, "title": t} for s, (a, t) in songs.items()},
            "editions": list(editions),
        },
    )


def _link(chart, song, artist="Artist A", title="Song A") -> dict:
    return {"chart": chart, "song": song, "artist": artist, "title": title}


def _entry(artist, title, links, aliases=()) -> dict:
    """One catalog song."""
    return {
        "artist": artist,
        "title": title,
        "aliases": [{"artist": a, "title": t} for a, t in aliases],
        "links": list(links),
    }


def _write_catalog(dataset_dir, *entries: dict) -> None:
    """Songs get the ids 1, 2, ... in the order given."""
    songs = {str(n): entry for n, entry in enumerate(entries, 1)}
    _write_dataset(dataset_dir, "catalog", {"catalog": 1, "songs": songs})


def _top40(dataset_dir, songs: dict, *entries: tuple[int, str]) -> None:
    """One weekly edition per entry, in week order."""
    _dataset(
        dataset_dir,
        "top40",
        songs,
        *(
            _edition({"year": 2023, "week": week}, 40, entry)
            for week, entry in enumerate(entries, 1)
        ),
    )


def _charts_by_name(item) -> dict[str, dict]:
    return {c["name"]: c for c in _file_charts(item)}


def _file_bytes(item) -> bytes:
    return Path(os.fsdecode(item.path)).read_bytes()


_FRIENDS = "Artist A and Friends"
_RELINK = "Tracks whose catalog song has a link to re-link"
_CONFLICT = "Tracks whose title and shortened title are different catalog songs"
_CLASH = "Tracks with two positions in one edition"
_SHORTENED = "Matched without a version suffix: 1."


def _merged_song(dataset_dir) -> None:
    """Two top40 spellings and one top2000 spelling, merged into one song.

    The later top40 spelling is linked first, so the links are in reverse
    chronological order.
    """
    _top40(
        dataset_dir,
        {"1": ("Artist A", "Song A"), "2": (_FRIENDS, "Song A")},
        (2, "1"),
        (5, "2"),
    )
    _dataset(
        dataset_dir,
        "top2000",
        {"1": ("Artist Alpha", "Song A")},
        _edition({"year": 2023}, 10, (4, "1")),
    )
    _write_catalog(
        dataset_dir,
        _entry(
            "Artist A",
            "Song A",
            [
                _link("top40", "2", _FRIENDS),
                _link("top40", "1"),
                _link("top2000", "1", "Artist Alpha"),
            ],
        ),
    )


class TestCatalog:
    @pytest.mark.parametrize("artist", ["Artist A", _FRIENDS])
    def test_merged_spellings_give_one_history(self, env, artist):
        helper, plugin, dataset_dir = env
        _merged_song(dataset_dir)
        item = _add_file_item(helper, artist=artist, title="Song A")

        plugin.generate(helper.lib, _opts(), [])

        charts = _charts_by_name(item)
        assert charts["top40"]["positions"] == {"2023": {"1": 2, "2": 5}}
        assert charts["top40"]["score"] == 39 + 36
        assert charts["top2000"]["positions"] == {"2023": 4}

    def test_merged_tag_indistinguishable_from_external(self, env, capsys):
        helper, plugin, dataset_dir = env
        _merged_song(dataset_dir)
        gen = _add_file_item(
            helper, artist="Artist A", title="Song A", album="GenAlbum"
        )
        ext = _add_file_item(
            helper, artist="Artist A", title="Song A", album="ExtAlbum"
        )

        plugin.generate(helper.lib, _opts(), ["album:GenAlbum"])

        mf = MediaFile(syspath(ext.path))
        mf.artist = "Artist A"
        mf.title = "Song A"
        mf.album = "ExtAlbum"
        mf.charts = MediaFile(syspath(gen.path)).charts
        mf.save()
        ext.read()
        ext.store()
        plugin.update(helper.lib, _opts(), [])

        fresh_gen = helper.lib.get_item(gen.id)
        fresh_ext = helper.lib.get_item(ext.id)
        assert (
            fresh_gen["charts"].to_json_string() == fresh_ext["charts"].to_json_string()
        )
        for chart in ("top2000", "top40"):
            for suffix in ("", "_score", "_highest", "_when"):
                assert fresh_gen[chart + suffix] == fresh_ext[chart + suffix]

        capsys.readouterr()
        plugin.show_charts(helper.lib, _opts(full=False), [])
        out = capsys.readouterr().out
        assert out.count("top40:") == 2
        plugin.show_hitlist(
            helper.lib,
            _opts(format=None, show_missing=False),
            ["top40", "2023", "2"],
        )
        out = capsys.readouterr().out
        assert "GenAlbum" in out
        assert "ExtAlbum" in out

    def test_second_run_over_a_merged_song_writes_nothing(
        self, env, capsys, monkeypatch
    ):
        helper, plugin, dataset_dir = env
        _merged_song(dataset_dir)
        item = _add_file_item(helper, artist="Artist A", title="Song A")
        plugin.generate(helper.lib, _opts(), [])
        charts = _charts_by_name(item)
        assert charts["top40"]["positions"] == {"2023": {"1": 2, "2": 5}}
        assert charts["top2000"]["positions"] == {"2023": 4}
        capsys.readouterr()
        writes: list[str] = []
        monkeypatch.setattr(Item, "try_write", lambda self, *a, **k: writes.append(1))

        plugin.generate(helper.lib, _opts(), [])

        assert writes == []
        assert "Already up to date, not rewritten: 1." in capsys.readouterr().out

    def test_radio_edit_matches_by_default(self, env, capsys):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Artist A", title="Song A (radio edit)")

        plugin.generate(helper.lib, _opts(), [])

        assert _charts_by_name(item)["top2000"]["positions"] == {"2022": 1, "2023": 3}
        assert _SHORTENED in capsys.readouterr().out

        # Counted again when the tag turns out to be up to date already.
        plugin.generate(helper.lib, _opts(), [])

        assert _SHORTENED in capsys.readouterr().out

    def test_shortened_match_not_counted_when_the_write_fails(
        self, env, capsys, monkeypatch
    ):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        _add_file_item(helper, artist="Artist A", title="Song A (radio edit)")
        monkeypatch.setattr(Item, "try_write", lambda self, *a, **k: False)

        plugin.generate(helper.lib, _opts(), [])

        out = capsys.readouterr().out
        assert "Files that could not be written:" in out
        assert "without a version suffix" not in out

    def test_shortened_match_is_logged_with_the_title_used(self, env, caplog):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        _add_file_item(helper, artist="Artist A", title="Song A (radio edit)")

        with caplog.at_level(logging.DEBUG, logger="beets.hitlisttag"):
            plugin.generate(helper.lib, _opts(), [])

        assert any(
            "top2000 matched as 'Song A'" in record.getMessage()
            for record in caplog.records
        )

    def test_live_track_keeps_its_tag_and_is_reported(self, env, capsys):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Artist A", title="Song A (live)")
        _seed_file_charts(item, ChartList([_make_chart("top2000")]))
        before = _file_bytes(item)

        plugin.generate(helper.lib, _opts(), [])

        assert _file_bytes(item) == before
        lines = capsys.readouterr().out.splitlines()
        unmatched = lines[lines.index("Unmatched tracks:") + 1]
        assert "Song A (live)" in unmatched
        assert unmatched.endswith("[charted as: Artist A - Song A]")

    def test_strict_and_loose(self, env, capsys):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        edit = _add_file_item(helper, artist="Artist A", title="Song A (radio edit)")
        live = _add_file_item(helper, artist="Artist A", title="Song A (live)")

        config["hitlisttag"]["variants"] = "strict"
        plugin.generate(helper.lib, _opts(), [])

        out = capsys.readouterr().out
        assert "Generated charts for 0 of 2 tracks." in out
        assert out.count("[charted as: Artist A - Song A]") == 2
        assert _file_charts(edit) == []

        config["hitlisttag"]["variants"] = "loose"
        plugin.generate(helper.lib, _opts(), [])

        assert "Generated charts for 2 of 2 tracks." in capsys.readouterr().out
        assert "top2000" in _charts_by_name(live)

    @pytest.mark.parametrize("value", ["Loose", None, True])
    def test_invalid_variants_is_user_error(self, env, value):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        item = _add_file_item(helper, artist="Artist A", title="Song A")
        before = _file_bytes(item)
        config["hitlisttag"]["variants"] = value

        with pytest.raises(ui.UserError, match="strict, recording, loose"):
            plugin.generate(helper.lib, _opts(), [])

        assert _file_bytes(item) == before

    def test_malformed_catalog_is_user_error(self, env):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        _write_catalog(dataset_dir, _entry("Artist A", "Song A", links=[]))
        item = _add_file_item(helper, artist="Artist A", title="Song A")
        before = _file_bytes(item)

        with pytest.raises(ui.UserError, match="catalog.json"):
            plugin.generate(helper.lib, _opts(), [])

        assert _file_bytes(item) == before

    def test_dangling_chart_left_alone_others_generated(self, env, capsys):
        helper, plugin, dataset_dir = env
        _top40(dataset_dir, {"1": ("Artist A", "Song A")}, (2, "1"))
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        _write_catalog(
            dataset_dir,
            _entry(
                "Artist A",
                "Song A",
                [
                    _link("top40", "1"),
                    _link("top40", "9", title="Gone"),
                    _link("top2000", "1"),
                ],
            ),
        )
        item = _add_file_item(helper, artist="Artist A", title="Song A")
        external = _make_chart(
            "top40", ("year", "week"), {"1999": {"1": 7}}, score=123, highest=7
        )
        _seed_file_charts(item, ChartList([external]))
        before = _charts_by_name(item)["top40"]

        plugin.generate(helper.lib, _opts(), [])

        charts = _charts_by_name(item)
        assert json.dumps(charts["top40"]) == json.dumps(before)
        assert charts["top2000"]["positions"] == {"2022": 1, "2023": 3}
        lines = capsys.readouterr().out.splitlines()
        heading = next(i for i, line in enumerate(lines) if line.startswith(_RELINK))
        assert lines[heading + 1].endswith("[top40]")

    def test_only_dangling_is_listed_for_relinking_not_unmatched(self, env, capsys):
        helper, plugin, dataset_dir = env
        _top40(dataset_dir, {"1": ("Artist B", "Song B")}, (2, "1"))
        _write_catalog(
            dataset_dir,
            _entry(
                "Artist A",
                "Song A",
                [_link("top40", "9")],
                aliases=[("Artist A", "Song A")],
            ),
        )
        item = _add_file_item(helper, artist="Artist A", title="Song A")

        plugin.generate(helper.lib, _opts(), [])

        out = capsys.readouterr().out
        assert _RELINK in out
        assert "Unmatched tracks:" not in out
        assert _file_charts(item) == []

    def test_link_to_unconfigured_chart_is_reported(self, env, capsys):
        helper, plugin, dataset_dir = env
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        _write_catalog(
            dataset_dir,
            _entry(
                "Artist A",
                "Song A",
                [_link("top2000", "1"), _link("oldchart", "1")],
            ),
        )
        item = _add_file_item(helper, artist="Artist A", title="Song A")

        plugin.generate(helper.lib, _opts(), [])

        out = capsys.readouterr().out
        assert _RELINK in out
        assert "[oldchart]" in out
        assert list(_charts_by_name(item)) == ["top2000"]

    def test_conflict_names_both_songs(self, env, capsys):
        helper, plugin, dataset_dir = env
        _top40(dataset_dir, {"1": ("Artist A", "Song A")}, (2, "1"))
        _dataset(
            dataset_dir,
            "top2000",
            {"1": ("Artist A", "Song A (edit)")},
            _edition({"year": 2023}, 10, (4, "1")),
        )
        _write_catalog(
            dataset_dir,
            _entry(
                "Artist A",
                "The Edit",
                [_link("top2000", "1", title="Song A (edit)")],
            ),
            _entry("Artist A", "The Original", [_link("top40", "1")]),
        )
        item = _add_file_item(helper, artist="Artist A", title="Song A (edit)")

        plugin.generate(helper.lib, _opts(), [])

        out = capsys.readouterr().out
        assert _CONFLICT in out
        assert "[top40: @1 Artist A - The Edit, @2 Artist A - The Original]" in out
        assert list(_charts_by_name(item)) == ["top2000"]

    def test_conflict_with_nothing_to_generate_is_not_unmatched(self, env, capsys):
        helper, plugin, dataset_dir = env
        _top40(dataset_dir, {"1": ("Artist A", "Song A")}, (2, "1"))
        _write_catalog(
            dataset_dir,
            _entry(
                "Artist A",
                "The Edit",
                [_link("top2000", "9", title="Gone")],
                aliases=[("Artist A", "Song A (edit)")],
            ),
            _entry("Artist A", "The Original", [_link("top40", "1")]),
        )
        item = _add_file_item(helper, artist="Artist A", title="Song A (edit)")

        plugin.generate(helper.lib, _opts(), [])

        out = capsys.readouterr().out
        assert _CONFLICT in out
        assert _RELINK in out
        assert "Unmatched tracks:" not in out
        assert _file_charts(item) == []

    def test_shorter_title_claimed_by_two_songs_is_ambiguous(self, env, capsys):
        helper, plugin, dataset_dir = env
        _top40(dataset_dir, {"1": ("Artist A", "Song A")}, (2, "1"))
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        _write_catalog(
            dataset_dir,
            _entry("Artist A", "One", [_link("top40", "1")]),
            _entry("Artist A", "Two", [_link("top2000", "1")]),
        )
        item = _add_file_item(helper, artist="Artist A", title="Song A (radio edit)")

        plugin.generate(helper.lib, _opts(), [])

        out = capsys.readouterr().out
        assert "Ambiguous tracks" in out
        assert "[top2000, top40]" in out
        assert "Unmatched tracks:" not in out
        assert _file_charts(item) == []

    def test_two_positions_in_one_edition(self, env, capsys):
        helper, plugin, dataset_dir = env
        _dataset(
            dataset_dir,
            "top2000",
            {"1": ("Artist A", "Song A"), "2": ("Artist Alpha", "Song A")},
            _edition({"year": 2023}, 10, (2, "1"), (6, "2")),
        )
        _write_catalog(
            dataset_dir,
            _entry(
                "Artist A",
                "Song A",
                [_link("top2000", "1"), _link("top2000", "2", "Artist Alpha")],
            ),
        )
        item = _add_file_item(helper, artist="Artist A", title="Song A")

        plugin.generate(helper.lib, _opts(), [])

        chart = _charts_by_name(item)["top2000"]
        assert chart["positions"] == {"2023": 2}
        assert chart["score"] == 9
        lines = capsys.readouterr().out.splitlines()
        heading = next(i for i, line in enumerate(lines) if line.startswith(_CLASH))
        assert lines[heading + 1].endswith("[top2000]")

    def test_rebind_is_used_but_not_written(self, env):
        helper, plugin, dataset_dir = env
        _top40(dataset_dir, {"1": (_FRIENDS, "Song A")}, (2, "1"))
        _write_dataset(dataset_dir, "top2000", _TOP2000)
        _write_catalog(
            dataset_dir,
            _entry(
                "Artist A",
                "Song A",
                [_link("top2000", "1"), _link("top40", "77", _FRIENDS)],
            ),
        )
        catalog = (dataset_dir / "catalog.json").read_bytes()
        # Spelled as in the top2000, so the top40 data can only come through
        # the re-bound link.
        item = _add_file_item(helper, artist="Artist A", title="Song A")

        plugin.generate(helper.lib, _opts(), [])

        assert _charts_by_name(item)["top40"]["positions"] == {"2023": {"1": 2}}
        assert (dataset_dir / "catalog.json").read_bytes() == catalog
