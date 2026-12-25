"""Command-level tests for chartscatalog."""

from __future__ import annotations

import json
import logging
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest
from beets import config, ui
from beets.plugins import find_plugins, load_plugins
from mediafile import MediaFile

from beetsplug.hitlisttag import HitlistTag
from beetsplug.hitlisttag.catalog import write_catalog_file
from beetsplug.hitlisttag.seedfile import SeedFileError, read_entries, write_entries

RSRC = Path(__file__).parent / "rsrc"
HITLISTS = {"top40": ["year", "week"], "top2000": ["year"]}
TOP = (1970, 1, 1)  # number 1 in the first week
LOSES = "another track would lose history"
log = logging.getLogger("test.chartscatalog")


@pytest.fixture
def env(tmp_path):
    from beets.test.helper import TestHelper

    helper = TestHelper()
    with helper:
        config["plugins"] = ["hitlisttag"]
        config["hitlisttag"]["hitlists"] = HITLISTS
        config["hitlisttag"]["dataset_dir"] = str(tmp_path / "data")
        load_plugins()
        plugin = next(p for p in find_plugins() if isinstance(p, HitlistTag))
        yield SimpleNamespace(helper=helper, plugin=plugin, data=tmp_path / "data")


def _run(env, *args, **opts):
    env.plugin.catalog_command(env.helper.lib, SimpleNamespace(**opts), list(args))


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _dataset(env, chart, songs, editions):
    _write(
        env.data / f"{chart}.json",
        {"chart": chart, "songs": songs, "editions": editions},
    )


def _seed(env, top40_song="The Scorpions ((GBR))"):
    _dataset(
        env,
        "top40",
        {"1": {"artist": top40_song, "title": "Hello Josephine"}},
        [
            {
                "axes": {"year": 1965, "week": 1},
                "size": 40,
                "entries": [
                    {
                        "position": 1,
                        "songs": ["1"],
                        "source_ids": {"top40.nl/title": "75"},
                    }
                ],
            }
        ],
    )
    _write(
        env.data / "catalog.json",
        {
            "catalog": 1,
            "songs": {
                "1": {
                    "artist": "Scorpions",
                    "title": "Hello Josephine",
                    "aliases": [{"artist": "Scorpions", "title": "Hello Josephine"}],
                    "links": [
                        {
                            "chart": "top40",
                            "song": "1",
                            "artist": "The Scorpions ((GBR))",
                            "title": "Hello Josephine",
                            "source_ids": {"top40.nl/title": "75"},
                        }
                    ],
                }
            },
        },
    )


class TestCheck:
    def test_registered(self, env):
        assert "chartscatalog" in [c.name for c in env.plugin.commands()]

    def test_clean_catalog_reports_and_exits_zero(self, env, capsys):
        _seed(env)
        _run(env, "check")
        out = capsys.readouterr().out
        assert "catalog: 1 song, 1 alias, 1 link" in out
        assert "links: 1 bound, 0 re-bound, 0 dangling" in out

    def test_ambiguous_fallback_is_reported_and_exits_zero(self, env, capsys):
        _seed(env)
        _dataset(
            env,
            "top2000",
            {
                "3": {"artist": "Scorpions", "title": "Hello Josephine"},
                "4": {"artist": "Scorpions (UK)", "title": "Hello Josephine"},
            },
            [
                {
                    "axes": {"year": 2023},
                    "size": 2000,
                    "entries": [
                        {"position": 9, "songs": ["3"]},
                        {"position": 11, "songs": ["4"]},
                    ],
                }
            ],
        )
        catalog = json.loads((env.data / "catalog.json").read_text(encoding="utf-8"))
        catalog["songs"]["1"]["aliases"].append(
            {"artist": "Scorpions (UK)", "title": "Hello Josephine"}
        )
        _write(env.data / "catalog.json", catalog)
        _run(env, "check")  # no UserError: not counted as a problem
        out = capsys.readouterr().out
        assert (
            "ambiguous fallback: song 1 (Scorpions - Hello Josephine) top2000: "
            "3 (Scorpions - Hello Josephine), 4 (Scorpions (UK) - Hello Josephine)"
        ) in out

    def test_missing_catalog_is_empty_and_exits_zero(self, env, capsys):
        _dataset(env, "top40", {}, [])
        _run(env, "check")
        assert "catalog: 0 songs, 0 aliases, 0 links" in capsys.readouterr().out

    def test_rebind_is_persisted_and_reported(self, env, capsys):
        _seed(env)
        # The source respelled the song: a --force run minted id 2 and kept 1.
        _dataset(
            env,
            "top40",
            {
                "1": {"artist": "The Scorpions ((GBR))", "title": "Hello Josephine"},
                "2": {"artist": "Scorpions ((GBR))", "title": "Hello Josephine"},
            },
            [
                {
                    "axes": {"year": 1965, "week": 1},
                    "size": 40,
                    "entries": [
                        {
                            "position": 1,
                            "songs": ["2"],
                            "source_ids": {"top40.nl/title": "75"},
                        }
                    ],
                }
            ],
        )
        _run(env, "check")
        out = capsys.readouterr().out
        assert "re-bound: song 1 (Scorpions - Hello Josephine) top40 1 -> 2" in out
        stored = json.loads((env.data / "catalog.json").read_text(encoding="utf-8"))
        link = stored["songs"]["1"]["links"][0]
        assert link["song"] == "2"
        assert link["artist"] == "Scorpions ((GBR))"

    def test_no_write_when_nothing_changed(self, env):
        _seed(env)
        path = env.data / "catalog.json"
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        _run(env, "check")
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before

    def test_dangling_link_is_named_and_exits_one(self, env, capsys):
        _seed(env)
        _dataset(env, "top40", {}, [])  # the song is gone
        with pytest.raises(ui.UserError, match="1 dangling link"):
            _run(env, "check")
        out = capsys.readouterr().out
        assert (
            "dangling: song 1 (Scorpions - Hello Josephine) top40 1 "
            "(recorded: The Scorpions ((GBR)) - Hello Josephine)" in out
        )

    def test_a_rebind_onto_an_already_linked_id_is_dangling_not_an_error(
        self, env, capsys
    ):
        _dataset(
            env,
            "top2000",
            {"11": {"artist": "The Scorpions", "title": "Hello Josephine"}},
            [
                {
                    "axes": {"year": 2023},
                    "size": 2000,
                    "entries": [{"position": 1, "songs": ["11"]}],
                }
            ],
        )
        links = [
            {
                "chart": "top2000",
                "song": song,
                "artist": artist,
                "title": "Hello Josephine",
            }
            for song, artist in (("10", "Scorpions"), ("11", "The Scorpions"))
        ]
        _write(
            env.data / "catalog.json",
            {
                "catalog": 1,
                "songs": {
                    "1": {
                        "artist": "Scorpions",
                        "title": "Hello Josephine",
                        "aliases": [],
                        "links": links,
                    }
                },
            },
        )
        path = env.data / "catalog.json"
        before = path.read_bytes()
        with pytest.raises(ui.UserError, match="1 dangling link"):
            _run(env, "check")
        assert "links: 1 bound, 0 re-bound, 1 dangling" in capsys.readouterr().out
        assert path.read_bytes() == before

    def test_implicit_pair_exits_one(self, env, capsys):
        _dataset(
            env,
            "top40",
            {"5": {"artist": "Bangles", "title": "Eternal Flame"}},
            [
                {
                    "axes": {"year": 1989, "week": 1},
                    "size": 40,
                    "entries": [{"position": 1, "songs": ["5"]}],
                }
            ],
        )
        _dataset(
            env,
            "top2000",
            {"3": {"artist": "The Bangles", "title": "Eternal Flame"}},
            [
                {
                    "axes": {"year": 2023},
                    "size": 2000,
                    "entries": [{"position": 9, "songs": ["3"]}],
                }
            ],
        )
        _write(
            env.data / "catalog.json",
            {
                "catalog": 1,
                "songs": {
                    "1": {
                        "artist": "Bangles",
                        "title": "Eternal Flame",
                        "aliases": [],
                        "links": [
                            {
                                "chart": "top40",
                                "song": "5",
                                "artist": "Bangles",
                                "title": "Eternal Flame",
                            }
                        ],
                    },
                    "2": {
                        "artist": "The Bangles",
                        "title": "Eternal Flame",
                        "aliases": [],
                        "links": [
                            {
                                "chart": "top2000",
                                "song": "3",
                                "artist": "The Bangles",
                                "title": "Eternal Flame",
                            }
                        ],
                    },
                },
            },
        )
        with pytest.raises(ui.UserError, match="1 implicit alias pair"):
            _run(env, "check")
        assert "implicit alias pair: top2000 3 and top40 5" in capsys.readouterr().out

    def test_dataset_file_at_the_reserved_path_is_a_user_error(self, env):
        _write(
            env.data / "catalog.json", {"chart": "catalog", "songs": {}, "editions": []}
        )
        with pytest.raises(ui.UserError, match="reserved"):
            _run(env, "check")

    def test_stray_catalog_file_is_warned_about(self, env, caplog):
        _seed(env)
        _write(env.data / "old" / "catalog.json", {"catalog": 1, "songs": {}})
        with caplog.at_level(logging.WARNING, logger="beets.hitlisttag"):
            _run(env, "check")
        assert "looks like a catalog file" in caplog.text

    def test_malformed_catalog_is_a_user_error(self, env):
        _dataset(env, "top40", {}, [])
        _write(env.data / "catalog.json", {"catalog": 1, "songs": [], "x": 1})
        with pytest.raises(ui.UserError, match="hitlisttag: .*catalog.json"):
            _run(env, "check")


def _songs(env):
    _dataset(
        env,
        "top40",
        {
            "1": {"artist": "Pretend Act", "title": "Made Up Tune"},
            "2": {"artist": "Pretend Act", "title": "Made-Up Tune"},
            "3": {"artist": "Other Act", "title": "Cheer"},
        },
        [
            {
                "axes": {"year": 1970, "week": 1},
                "size": 40,
                "entries": [
                    {"position": 1, "songs": ["1"]},
                    {"position": 2, "songs": ["3"]},
                ],
            },
            {
                "axes": {"year": 1970, "week": 2},
                "size": 40,
                "entries": [{"position": 1, "songs": ["2"]}],
            },
        ],
    )


def _catalog(env):
    return json.loads((env.data / "catalog.json").read_text(encoding="utf-8"))


class TestCurate:
    def test_merge_with_yes_writes(self, env, capsys):
        _songs(env)
        _run(env, "merge", "top40:1", "top40:2", yes=True)
        written = _catalog(env)
        assert written["next_id"] == 2
        assert [ln["song"] for ln in written["songs"]["1"]["links"]] == ["1", "2"]
        assert "merge into new song @1" in capsys.readouterr().out

    def test_a_declined_prompt_writes_nothing(self, env, monkeypatch):
        _songs(env)
        monkeypatch.setattr(ui, "input_yn", lambda *a, **k: False)
        _run(env, "merge", "top40:1", "top40:2")
        assert not (env.data / "catalog.json").exists()

    def test_the_prompt_has_no_default(self, env, monkeypatch):
        _songs(env)
        seen = {}

        def answer(prompt, require=False):
            seen["require"] = require
            return True

        monkeypatch.setattr(ui, "input_yn", answer)
        _run(env, "merge", "top40:1", "top40:2")
        assert seen == {"require": True} and _catalog(env)["songs"]

    def test_a_query_is_picked_from(self, env, monkeypatch):
        _songs(env)
        monkeypatch.setattr(ui, "input_", lambda *a, **k: "1 2")
        monkeypatch.setattr(ui, "input_yn", lambda *a, **k: True)
        _run(env, "merge", "made", "tune")
        assert [ln["song"] for ln in _catalog(env)["songs"]["1"]["links"]] == ["1", "2"]

    @pytest.mark.parametrize("answer", ["0", "3", "x"])
    def test_a_pick_out_of_range_is_refused(self, env, monkeypatch, answer):
        _songs(env)
        monkeypatch.setattr(ui, "input_", lambda *a, **k: answer)
        with pytest.raises(ui.UserError, match="pick numbers from 1 to 2"):
            _run(env, "merge", "made", "tune")

    def test_an_empty_pick_writes_nothing(self, env, monkeypatch):
        _songs(env)
        monkeypatch.setattr(ui, "input_", lambda *a, **k: "")
        _run(env, "merge", "made", "tune")
        assert not (env.data / "catalog.json").exists()

    def test_yes_with_a_query_needs_exactly_one_match(self, env):
        _songs(env)
        with pytest.raises(ui.UserError, match="matches 2 songs"):
            _run(env, "merge", "top40:3", "made", "tune", yes=True)
        _run(env, "alias", "cheer", "Other Act - Cheers", yes=True)
        assert _catalog(env)["songs"]["1"]["aliases"] == [
            {"artist": "Other Act", "title": "Cheers"}
        ]

    def test_a_query_with_too_many_matches_is_refused(self, env, monkeypatch):
        _dataset(
            env,
            "top40",
            {str(i): {"artist": "Act", "title": f"Love {i}"} for i in range(1, 25)},
            [
                {
                    "axes": {"year": 1970, "week": 1},
                    "size": 40,
                    "entries": [
                        {"position": i, "songs": [str(i)]} for i in range(1, 25)
                    ],
                }
            ],
        )
        with pytest.raises(ui.UserError, match="24 songs match.*narrow"):
            _run(env, "merge", "love")

    def test_name_folds(self, env):
        _songs(env)
        _run(env, "merge", "top40:3", name="Other Act - Cheer!", yes=True)
        song = _catalog(env)["songs"]["1"]
        assert (song["artist"], song["title"]) == ("Other Act", "Cheer!")

    def test_unlink_unalias_drop(self, env):
        _songs(env)
        _run(env, "merge", "top40:1", "top40:2", name="Pretend Act - Tune", yes=True)
        _run(env, "unlink", "@1", "top40:2", yes=True)
        _run(env, "unalias", "@1", "Pretend Act - Tune", yes=True)
        assert _catalog(env)["songs"]["1"]["aliases"] == []
        _run(env, "drop", "@1", yes=True)
        assert _catalog(env) == {"catalog": 1, "next_id": 2, "songs": {}}

    def test_find_and_show_print(self, env, capsys):
        _songs(env)
        _run(env, "find", "cheer")
        assert capsys.readouterr().out.startswith("top40:3")
        _run(env, "show", "top40:3")
        assert "linked by no catalog song" in capsys.readouterr().out

    def test_a_rebind_is_written_with_the_change(self, env, capsys):
        # _seed's link records raw id 1 with title id 75; the live data now
        # cites that song as id 5, so the link re-binds by the title id.
        _seed(env)
        _dataset(
            env,
            "top40",
            {"5": {"artist": "The Scorpions ((GBR))", "title": "Hello Josephine"}},
            [
                {
                    "axes": {"year": 1965, "week": 1},
                    "size": 40,
                    "entries": [
                        {
                            "position": 1,
                            "songs": ["5"],
                            "source_ids": {"top40.nl/title": "75"},
                        }
                    ],
                }
            ],
        )
        _run(env, "alias", "@1", "Scorpions - Hello Josefine", yes=True)
        assert "also writing a re-bind: @1 top40 1 -> 5" in capsys.readouterr().out
        assert _catalog(env)["songs"]["1"]["links"][0]["song"] == "5"

    def test_rebinds_are_written_even_when_the_change_is_none(self, env, capsys):
        _seed(env)  # @1 already has the alias Scorpions - Hello Josephine
        _dataset(
            env,
            "top40",
            {"5": {"artist": "The Scorpions ((GBR))", "title": "Hello Josephine"}},
            [
                {
                    "axes": {"year": 1965, "week": 1},
                    "size": 40,
                    "entries": [
                        {
                            "position": 1,
                            "songs": ["5"],
                            "source_ids": {"top40.nl/title": "75"},
                        }
                    ],
                }
            ],
        )
        _run(env, "alias", "@1", "Scorpions - Hello Josephine", yes=True)
        out = capsys.readouterr().out
        assert "already has that alias" in out
        assert "also writing a re-bind: @1 top40 1 -> 5" in out
        assert _catalog(env)["songs"]["1"]["links"][0]["song"] == "5"

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (("merge", "top40:9", "top40:1"), "top40:9 is not in the current data"),
            (("drop", "@7"), "no catalog song @7"),
            (("alias", "@1", "No Dash"), "Artist - Title"),
            (("merge", "top40:1"), "two references"),
            (("find",), "find needs words"),
            (("show", "top40:1", "top40:2"), "show takes one song"),
            (("unalias", "top40:1", "A - B"), "unalias takes a catalog song"),
            (("drop", "top40:1"), "drop takes one catalog song"),
            (("unlink", "@1"), "unlink takes a catalog song and a raw song"),
            (("check", "now"), "check takes no arguments"),
            (("merge", "top40:1", "top40:1"), "two references"),
            (("merge", "@1", "@1", "top40:1"), "named twice"),
            (("merge", "top2000:5", "top40:1"), "top2000:5 is not in the current data"),
        ],
    )
    def test_errors_write_nothing(self, env, args, message):
        _songs(env)
        with pytest.raises(ui.UserError, match=message):
            _run(env, *args, yes=True)
        assert not (env.data / "catalog.json").exists()


class TestPreconditions:
    def test_unknown_action(self, env):
        with pytest.raises(ui.UserError, match="one action: check"):
            _run(env, "verify")
        with pytest.raises(ui.UserError, match="one action: check"):
            _run(env)

    def test_dataset_dir_unset(self, env):
        config["hitlisttag"]["dataset_dir"] = None
        with pytest.raises(ui.UserError, match="requires the dataset_dir option"):
            _run(env, "check")


def _tag(chart, positions):
    """One chart of a CHARTS tag; positions: (year, week, position) or (year,
    position)."""
    nested: dict = {}
    for *axes, last, position in positions:
        node = nested
        for value in axes:
            node = node.setdefault(str(value), {})
        node[str(last)] = position
    return {
        "name": chart,
        "score": 1,
        "highest": min(position for *_, position in positions),
        "chart_type": HITLISTS.get(chart, ["year"]),
        "positions": nested,
    }


def _track(env, artist, title, **charts):
    tag = [_tag(chart, positions) for chart, positions in charts.items()]
    extra = {"charts": json.dumps(tag)} if tag else {}
    return env.helper.add_item(artist=artist, title=title, **extra)


def _store_charts(env, item, value):
    """Store a value that the field itself would turn into null."""
    with env.helper.lib.transaction() as tx:
        tx.mutate(
            "INSERT INTO item_attributes (entity_id, key, value) VALUES (?, ?, ?)",
            (item.id, "charts", value),
        )


def _rows(env):
    with env.helper.lib.transaction() as tx:
        return [
            [tuple(row) for row in tx.query(f"SELECT * FROM {table} ORDER BY id")]
            for table in ("items", "item_attributes", "albums", "album_attributes")
        ]


class _Said(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.said = []

    def emit(self, record):
        self.said.append(record.getMessage())


@pytest.fixture
def said(env):
    """Everything the plugin logs."""
    handler, logger = _Said(), logging.getLogger("beets.hitlisttag")
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield handler.said
    logger.setLevel(level)
    logger.removeHandler(handler)


@pytest.fixture
def no_prompt(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("prompted")

    monkeypatch.setattr(ui, "input_yn", refuse)


@pytest.fixture
def seeding(env, tmp_path):
    """The synthetic library, with a review file to be written."""
    config["hitlisttag"]["hitlists"] = {**HITLISTS, "kerst": ["year"]}
    songs = {
        "1": ("Pretend Act & Friend", "Made Up Tune"),
        "2": ("Other Act", "Cheer"),
        "3": ("Remix Act", "Dance"),
        "4": ("Duo Act", "Side One"),
        "5": ("Duo Act", "Side Two"),
        "6": ("Medley Act", "Part One"),
        "7": ("Medley Act", "Part Two"),
        "8": ("Match Act", "Match"),
    }
    first = [["1"], ["2"], ["3"], ["4", "5"], ["6"], ["8"]]
    _dataset(
        env,
        "top40",
        {sid: {"artist": a, "title": t} for sid, (a, t) in songs.items()},
        [
            {
                "axes": {"year": 1970, "week": week},
                "size": 40,
                "entries": [
                    {"position": n, "songs": ids} for n, ids in enumerate(entries, 1)
                ],
            }
            for week, entries in ((1, first), (2, [["7"]]))
        ],
    )
    _track(env, "Pretend Act feat. Friend", "Made Up Tune", top40=[(1970, 1, 1)])
    _track(env, "Wrong Band", "Nonsense", top40=[(1970, 1, 2)])
    _track(env, "Remix Act", "Dance (Club Mix)", top40=[(1970, 1, 3)])
    _track(env, "Duo Acts", "Both Sides", top40=[(1970, 1, 4)])
    _track(env, "Medley Act", "Medley", top40=[(1970, 1, 5), (1970, 2, 1)])
    _track(env, "Match Act", "Match", top40=[(1970, 1, 6)], kerst=[(1980, 3)])
    _track(env, "Nobody", "Nothing", top40=[(1970, 1, 30)])
    _track(env, "Untagged Act", "Song")
    env.file = tmp_path / "review" / "seed.yaml"
    return env


def _media(env, artist, title, **charts):
    """A track with a file that holds the same tag."""
    item = _track(env, artist, title, **charts)
    path = env.data.parent / f"{item.id}.mp3"
    path.write_bytes((RSRC / "empty.mp3").read_bytes())
    media = MediaFile(path)
    media.charts = json.dumps([_tag(chart, at) for chart, at in charts.items()])
    media.save()
    item.path = str(path)
    item.store()
    return path


def _generated(env, path):
    """The tag's positions after ``chartsgen``."""
    env.plugin.generate(env.helper.lib, SimpleNamespace(), [])
    return {c["name"]: c["positions"] for c in json.loads(MediaFile(path).charts)}


def _seed_file(env, **opts):
    _run(env, "seed", str(env.file), **opts)


def _entries(env):
    return {(e.artist, e.title): e for e in read_entries(env.file)}


def _note(env, title, note, answer=None):
    entries = read_entries(env.file)
    (entry,) = [e for e in entries if e.title == title]
    entry.note, entry.answer = note, answer
    write_entries(env.file, entries)


def _answer(env, answers):
    entries = read_entries(env.file)
    for entry in entries:
        entry.answer = answers.get(entry.title, entry.answer)
    write_entries(env.file, entries)


class TestSeed:
    def test_seed_places_and_reports(self, seeding, capsys, said):
        _seed_file(seeding, yes=True)

        assert capsys.readouterr().out.splitlines() == [
            "Seeding from 7 tagged tracks:",
            "  1 already matches",
            "  1 placed by rule, 0 by answer",
            "  0 answered no",
            f"  4 waiting for an answer in {seeding.file}",
            "  1 tagged chart without a dataset: kerst 1",
            "  1 tagged chart whose positions name no song: Nobody - Nothing [top40]",
        ]
        assert _catalog(seeding)["songs"] == {
            "1": {
                "artist": "Pretend Act & Friend",
                "title": "Made Up Tune",
                "aliases": [
                    {"artist": "Pretend Act feat. Friend", "title": "Made Up Tune"}
                ],
                "links": [
                    {
                        "chart": "top40",
                        "song": "1",
                        "artist": "Pretend Act & Friend",
                        "title": "Made Up Tune",
                    }
                ],
            }
        }
        assert {k: (e.reason, e.placed) for k, e in _entries(seeding).items()} == {
            ("Pretend Act feat. Friend", "Made Up Tune"): ("clear", "@1"),
            ("Wrong Band", "Nonsense"): ("title and artist differ", None),
            ("Remix Act", "Dance (Club Mix)"): ("names another version", None),
            ("Duo Acts", "Both Sides"): ("several songs fit", None),
            ("Medley Act", "Medley"): ("several songs fit", None),
        }
        assert (
            "placed by rule in @1: Pretend Act feat. Friend - Made Up Tune [top40:1]"
        ) in [line.removeprefix("hitlisttag: ") for line in said]

    def test_declined_prompt_writes_only_the_file(self, seeding, monkeypatch, capsys):
        seen = []

        def decline(prompt, require=False):
            # The report and the file are there to read before agreeing.
            seen.append((len(_entries(seeding)), capsys.readouterr().out))
            return False

        monkeypatch.setattr(ui, "input_yn", decline)
        _seed_file(seeding)

        ((entries, report),) = seen
        assert entries == 5 and "1 placed by rule" in report
        assert capsys.readouterr().out == "the catalog is unchanged\n"
        assert not (seeding.data / "catalog.json").exists()
        assert [e.placed for e in _entries(seeding).values()] == [None] * 5
        before = seeding.file.read_bytes()
        _seed_file(seeding)
        assert seeding.file.read_bytes() == before

    def test_second_run_changes_nothing(self, seeding, no_prompt, capsys):
        _seed_file(seeding, yes=True)
        _answer(seeding, {"Nonsense": False, "Dance (Club Mix)": True})
        _seed_file(seeding, yes=True)
        catalog = seeding.data / "catalog.json"
        before = catalog.read_bytes(), seeding.file.read_bytes()
        capsys.readouterr()

        _seed_file(seeding)

        assert (catalog.read_bytes(), seeding.file.read_bytes()) == before
        out = capsys.readouterr().out
        assert "3 already match\n" in out
        assert "  0 placed by rule, 0 by answer\n  1 answered no\n  2 waiting" in out
        assert out.endswith("nothing to change\n")

    def test_answers_are_applied(self, seeding, capsys):
        _seed_file(seeding, yes=True)
        _answer(
            seeding,
            {
                "Dance (Club Mix)": True,
                "Nonsense": False,
                "Both Sides": [("top40", "5")],
                "Medley": [("top40", "6"), ("top40", "7")],
            },
        )
        capsys.readouterr()
        _seed_file(seeding, yes=True)

        out = capsys.readouterr().out
        assert "  0 placed by rule, 3 by answer\n  1 answered no\n  0 waiting" in out
        links = {
            song["aliases"][0]["title"]: [link["song"] for link in song["links"]]
            for song in _catalog(seeding)["songs"].values()
        }
        assert links == {
            "Made Up Tune": ["1"],
            "Dance (Club Mix)": ["3"],
            "Both Sides": ["5"],
            "Medley": ["6", "7"],
        }
        marks = {title: e.placed for (_, title), e in _entries(seeding).items()}
        assert marks.pop("Nonsense") is None
        assert set(marks.values()) == {"@1", "@2", "@3", "@4"}

    def test_rerun_after_unmarked_file(self, seeding, no_prompt, capsys):
        """The catalog was written, but the run ended before it marked FILE."""
        _seed_file(seeding, yes=True)
        _answer(seeding, {"Dance (Club Mix)": True})
        unmarked = seeding.file.read_bytes()
        _seed_file(seeding, yes=True)
        catalog = (seeding.data / "catalog.json").read_bytes()
        marked = seeding.file.read_bytes()
        assert marked != unmarked
        seeding.file.write_bytes(unmarked)
        capsys.readouterr()

        _seed_file(seeding)

        assert (seeding.data / "catalog.json").read_bytes() == catalog
        assert seeding.file.read_bytes() == marked
        out = capsys.readouterr().out
        assert "0 placed by rule, 1 by answer" in out
        assert out.endswith("nothing to change\n")

    def test_seed_then_chartsgen(self, seeding, tmp_path):
        media = tmp_path / "track.mp3"
        media.write_bytes((RSRC / "empty.mp3").read_bytes())
        item = _track(seeding, "Pretend Act ft Friend", "Made Up Tune", top40=[TOP])
        item.path = str(media)
        item.store()
        _seed_file(seeding, yes=True)

        seeding.plugin.generate(seeding.helper.lib, SimpleNamespace(), ["ft Friend"])

        (chart,) = json.loads(MediaFile(media).charts)
        assert chart["name"] == "top40"
        assert chart["positions"] == _tag("top40", [TOP])["positions"]

    def test_library_and_files_untouched(self, seeding, tmp_path):
        media = tmp_path / "track.mp3"
        media.write_bytes((RSRC / "empty.mp3").read_bytes())
        item = _track(seeding, "Pretend Act ft Friend", "Made Up Tune", top40=[TOP])
        item.path = str(media)
        item.store()
        _store_charts(seeding, _track(seeding, "Broken", "Tag"), "[")
        rows, stat = _rows(seeding), (media.stat().st_mtime_ns, media.read_bytes())

        _seed_file(seeding, yes=True)

        assert _catalog(seeding)["songs"]
        assert _rows(seeding) == rows
        assert (media.stat().st_mtime_ns, media.read_bytes()) == stat

    def test_unreadable_tag_is_named(self, seeding, capsys):
        twice = json.dumps([_tag("top40", [(1970, 1, 1)])] * 2)
        _store_charts(seeding, _track(seeding, "Artist", "Title"), twice)
        _seed_file(seeding, yes=True)
        out = capsys.readouterr().out
        assert "  1 tag can't be read: Artist - Title\n" in out
        assert "Seeding from 7 tagged tracks" in out

        # Against the axes in the configuration; the other chart still counts.
        odd = {**_tag("top2000", [(1970, 1)]), "chart_type": ["month"]}
        both = json.dumps([odd, _tag("kerst", [(1980, 3)])])
        _store_charts(seeding, _track(seeding, "Another", "Title"), both)
        _store_charts(seeding, _track(seeding, "No", "Charts"), "")
        _seed_file(seeding, yes=True)
        out = capsys.readouterr().out
        assert "  2 tags can't be read: Another - Title, Artist - Title\n" in out
        assert "Seeding from 8 tagged tracks" in out
        assert "2 tagged charts without a dataset: kerst 2" in out

    def test_a_name_that_matches_nothing_is_reported(self, seeding, capsys):
        _track(seeding, "???", "!!!", top40=[TOP])
        _seed_file(seeding, yes=True)
        assert "  1 track whose name matches nothing: ??? - !!!\n" in (
            capsys.readouterr().out
        )

    def test_an_answer_that_must_wait_names_the_merge(self, seeding, capsys):
        """Its name and its song belong to two catalog songs."""
        _run(seeding, "alias", "top40:3", "Remix Act - Dance (Club Mix)", yes=True)
        _run(seeding, "alias", "top40:2", "Wrong Band - Nonsense (live)", yes=True)
        _track(seeding, "Remix Act", "Dance (Club Mix)", top40=[(1970, 1, 2)])
        _seed_file(seeding, yes=True)
        _answer(seeding, {"Dance (Club Mix)": True})
        capsys.readouterr()

        _seed_file(seeding, yes=True)

        out = capsys.readouterr().out
        assert (
            f"  3 waiting for an answer in {seeding.file}\n"
            "  1 answer can't be carried out yet:\n"
            "    Remix Act - Dance (Club Mix): joins separate songs; "
            "first run: beet chartscatalog merge @1 @2\n"
        ) in out
        entry = _entries(seeding)[("Remix Act", "Dance (Club Mix)")]
        # The entry keeps saying why it was asked.
        assert (entry.reason, entry.placed) == (
            "chartsgen finds other positions",
            None,
        )

    def test_a_merge_with_a_song_not_yet_written_waits_for_it(
        self, seeding, monkeypatch, capsys
    ):
        _run(seeding, "alias", "top40:3", "Medley Act - Medley", yes=True)
        _track(seeding, "Someone", "Else", top40=[(1970, 1, 5)])
        _seed_file(seeding, yes=True)
        medley = [("top40", "6"), ("top40", "7")]
        _answer(seeding, {"Else": True, "Medley": medley})
        capsys.readouterr()

        def report(**opts):
            _seed_file(seeding, **opts)
            out = capsys.readouterr().out
            return next(ln for ln in out.splitlines() if "Medley Act - Medley" in ln)

        waits = "    Medley Act - Medley: joins separate songs; "
        merge = "run: beet chartscatalog merge @1 @3"
        monkeypatch.setattr(ui, "input_yn", lambda *a, **k: False)
        assert report() == f"{waits}once the catalog is written, {merge}"
        assert report(yes=True) == f"{waits}once the catalog is written, {merge}"
        assert report() == f"{waits}first {merge}"

    def test_a_clear_entry_that_waits_says_why(self, seeding, no_prompt, capsys):
        """Its tag names a song of each of two catalog songs."""
        _dataset(
            seeding,
            "top2000",
            {"9": {"artist": "Pretend Act", "title": "Made-Up Tune"}},
            [
                {
                    "axes": {"year": 1999},
                    "size": 10,
                    "entries": [{"position": 1, "songs": ["9"]}],
                }
            ],
        )
        _run(seeding, "alias", "top40:1", "Shown - One", yes=True)
        _run(seeding, "alias", "top2000:9", "Shown - Two", yes=True)
        _track(
            seeding,
            "Pretend Act ft. Friend",
            "Made Up Tune",
            top40=[TOP],
            top2000=[(1999, 1)],
        )
        _seed_file(seeding, yes=True)
        reasons = {e.artist: e.reason for e in read_entries(seeding.file)}
        assert reasons["Pretend Act ft. Friend"] == "joins separate songs"
        before = seeding.file.read_bytes()
        assert "carried out" not in capsys.readouterr().out
        _seed_file(seeding)
        assert seeding.file.read_bytes() == before

    @pytest.fixture
    def two_rounds(self, env, tmp_path):
        """Two copies of a track. The answer for the one settles the chart that
        kept the other from being clear."""
        for chart, title, axes in (
            ("top40", "Tune", {"year": 1970, "week": 1}),
            ("top2000", "Tune (remix)", {"year": 1999}),
        ):
            songs = {"1": {"artist": "Pretend Act feat. Zed", "title": title}}
            entries = [{"position": 1, "songs": ["1"]}]
            _dataset(env, chart, songs, [{"axes": axes, "size": 9, "entries": entries}])
        _track(env, "Zed", "Tune (remix)", top40=[TOP])
        _track(env, "Zed", "Tune (remix)", top40=[TOP], top2000=[(1999, 1)])
        env.file = tmp_path / "seed.yaml"
        _seed_file(env, yes=True)
        entries = read_entries(env.file)
        for entry in entries:
            if len(entry.charts) == 1:
                entry.answer = True
        write_entries(env.file, entries)
        return env

    def test_a_placement_that_frees_another_is_one_run(
        self, two_rounds, monkeypatch, capsys, said
    ):
        env = two_rounds
        assert not (env.data / "catalog.json").exists()
        capsys.readouterr()

        monkeypatch.setattr(ui, "input_yn", lambda *a, **k: False)
        _seed_file(env)
        assert [e.placed for e in read_entries(env.file)] == [None, None]
        assert "1 placed by rule, 1 by answer" in capsys.readouterr().out

        said.clear()
        _seed_file(env, yes=True)
        assert "1 placed by rule, 1 by answer" in capsys.readouterr().out
        assert sum("placed by" in line for line in said) == 2
        assert [e.placed for e in read_entries(env.file)] == ["@1", "@1"]
        assert len(_catalog(env)["songs"]["1"]["links"]) == 2

        before = (env.data / "catalog.json").read_bytes(), env.file.read_bytes()
        _seed_file(env, yes=True)
        after = (env.data / "catalog.json").read_bytes(), env.file.read_bytes()
        assert after == before
        assert capsys.readouterr().out.endswith("nothing to change\n")

    def test_the_rounds_are_limited(self, two_rounds, monkeypatch, capsys):
        monkeypatch.setattr("beetsplug.hitlisttag._SEED_ROUNDS", 1)
        capsys.readouterr()
        _seed_file(two_rounds, yes=True)
        out = capsys.readouterr().out
        assert "0 placed by rule, 1 by answer" in out
        assert "more may be placed by running this again" in out
        _seed_file(two_rounds, yes=True)
        assert "1 placed by rule, 0 by answer" in capsys.readouterr().out

    @pytest.mark.parametrize("note", [None, "looked up"])
    def test_a_question_the_run_would_settle_stays_until_it_is_written(
        self, seeding, monkeypatch, note
    ):
        """The other version's placement makes this track match, but only once
        it is written."""
        config["hitlisttag"]["variants"] = "loose"
        edition = "Made Up Tune (live)"
        key = ("Pretend Act feat. Friend", edition)
        _track(seeding, *key, top40=[TOP])
        monkeypatch.setattr(ui, "input_yn", lambda *a, **k: False)
        _seed_file(seeding)
        _note(seeding, edition, note)
        before = seeding.file.read_bytes()

        _seed_file(seeding)

        assert _entries(seeding)[key].reason == "names another version"
        assert seeding.file.read_bytes() == before
        _seed_file(seeding, yes=True)
        assert _catalog(seeding)["songs"]
        entry = _entries(seeding).get(key)
        assert (entry and entry.note) == note
        before = seeding.file.read_bytes()
        _seed_file(seeding, yes=True)
        assert seeding.file.read_bytes() == before

    def test_an_edit_at_the_prompt_stops_the_run(self, seeding, monkeypatch):
        def edit(*args, **kwargs):
            _note(seeding, "Made Up Tune", "wrong tag", False)
            return True

        monkeypatch.setattr(ui, "input_yn", edit)
        with pytest.raises(ui.UserError, match="^hitlisttag: .*changed.*run .*again"):
            _seed_file(seeding)

        entry = _entries(seeding)[("Pretend Act feat. Friend", "Made Up Tune")]
        assert (entry.answer, entry.note, entry.placed) == (False, "wrong tag", None)
        assert not (seeding.data / "catalog.json").exists()

    def test_an_edit_while_the_library_is_read_stops_the_run(
        self, seeding, monkeypatch
    ):
        _seed_file(seeding, yes=True)
        catalog = (seeding.data / "catalog.json").read_bytes()
        read = seeding.plugin._tagged_library

        def edit(*args):
            _note(seeding, "Nonsense", "just now", False)
            return read(*args)

        monkeypatch.setattr(seeding.plugin, "_tagged_library", edit)
        with pytest.raises(ui.UserError, match="^hitlisttag: .*changed.*run .*again"):
            _seed_file(seeding, yes=True)
        assert _entries(seeding)[("Wrong Band", "Nonsense")].note == "just now"
        assert (seeding.data / "catalog.json").read_bytes() == catalog

    def test_an_edit_right_after_the_file_is_written_stops_the_run(
        self, seeding, monkeypatch, no_prompt
    ):
        def write(*args):
            data = write_entries(*args)
            _note(seeding, "Nonsense", "just now", False)
            return data

        monkeypatch.setattr("beetsplug.hitlisttag.write_entries", write)
        with pytest.raises(ui.UserError, match="^hitlisttag: .*changed.*run .*again"):
            _seed_file(seeding, yes=True)
        assert _entries(seeding)[("Wrong Band", "Nonsense")].note == "just now"
        assert not (seeding.data / "catalog.json").exists()

    def test_an_edit_before_the_marks_is_kept(self, seeding, monkeypatch, no_prompt):
        def write(*args):
            write_catalog_file(*args)
            _note(seeding, "Nonsense", "just now", False)

        monkeypatch.setattr("beetsplug.hitlisttag.write_catalog_file", write)
        with pytest.raises(ui.UserError, match="the catalog is written, but .*changed"):
            _seed_file(seeding, yes=True)
        assert _entries(seeding)[("Wrong Band", "Nonsense")].note == "just now"

        _seed_file(seeding)
        entries = _entries(seeding)
        assert entries[("Wrong Band", "Nonsense")].note == "just now"
        placed = entries[("Pretend Act feat. Friend", "Made Up Tune")]
        assert (placed.reason, placed.placed) == ("clear", "@1")

    def test_an_interruption_before_the_marks_loses_no_placement(
        self, seeding, monkeypatch, no_prompt
    ):
        with monkeypatch.context() as patch:
            patch.setattr(ui, "input_yn", lambda *a, **k: False)
            _seed_file(seeding)
        _note(seeding, "Made Up Tune", "checked by hand")
        unmarked = seeding.file.read_bytes()
        _seed_file(seeding, yes=True)
        marked = seeding.file.read_bytes()
        assert marked != unmarked
        seeding.file.write_bytes(unmarked)

        _seed_file(seeding)

        assert seeding.file.read_bytes() == marked

    def test_an_open_entry_its_track_does_not_reach_is_not_marked(self, seeding):
        """The catalog holds the song under the shorter title, which ``strict``
        never tries."""
        config["hitlisttag"]["variants"] = "strict"
        _run(seeding, "alias", "top40:3", "Remix Act ft X - Dance", yes=True)
        title = "Dance (radio edit)"
        _track(seeding, "Remix Act ft X", title, top40=[(1970, 1, 3), (1970, 2, 30)])
        for _ in range(2):
            _seed_file(seeding, yes=True)
            entry = _entries(seeding)[("Remix Act ft X", title)]
            assert entry.reason == "some positions name no song"
            assert entry.placed is None

    def test_an_entry_is_not_marked_while_its_chart_has_no_data(self, seeding):
        """As above, but the chart's file is away for a while: nothing can say
        then whether the track gets its history."""
        config["hitlisttag"]["variants"] = "strict"
        songs = {"9": {"artist": "Some Act", "title": "Some Song"}}
        entries = [{"position": 1, "songs": ["9"]}]
        edition = {"axes": {"year": 1999}, "size": 10, "entries": entries}
        _dataset(seeding, "top2000", songs, [edition])
        _run(seeding, "alias", "top40:3", "Remix Act ft X - Dance", yes=True)
        key = ("Remix Act ft X", "Dance (radio edit)")
        _track(seeding, *key, top40=[(1970, 1, 3), (1970, 2, 30)])
        _seed_file(seeding, yes=True)
        _note(seeding, key[1], "searched")
        chart = seeding.data / "top40.json"
        chart.rename(chart.with_suffix(".away"))
        _seed_file(seeding, yes=True)
        assert _entries(seeding)[key].placed is None

        chart.with_suffix(".away").rename(chart)
        _seed_file(seeding, yes=True)
        assert _entries(seeding)[key].placed is None

    def test_a_note_outlasts_a_missing_chart_file(self, seeding, monkeypatch, capsys):
        songs = {"9": {"artist": "Some Act", "title": "Some Song"}}
        edition = {
            "axes": {"year": 1999},
            "size": 10,
            "entries": [{"position": 1, "songs": ["9"]}],
        }
        _dataset(seeding, "top2000", songs, [edition])
        monkeypatch.setattr(ui, "input_yn", lambda *a, **k: False)
        _seed_file(seeding)
        _note(seeding, "Nonsense", "searched, unsure")
        _note(seeding, "Made Up Tune", "looks right")
        before = seeding.file.read_bytes()
        entries = _entries(seeding)
        chart = seeding.data / "top40.json"
        chart.rename(chart.with_suffix(".away"))
        capsys.readouterr()

        for _ in range(2):
            _seed_file(seeding)
            assert _entries(seeding) == {k: e for k, e in entries.items() if e.note}
            assert "  0 waiting for an answer" in capsys.readouterr().out

        chart.with_suffix(".away").rename(chart)
        _seed_file(seeding)
        assert seeding.file.read_bytes() == before

    def test_a_song_without_a_usable_name_is_warned_about_once(self, seeding, said):
        """Placing builds the lookup again, in every round."""
        path = seeding.data / "top40.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["songs"]["2"] = {"artist": "???", "title": "!!!"}
        _write(path, data)
        said.clear()
        _seed_file(seeding, yes=True)
        assert _catalog(seeding)["songs"]
        assert sum("empty key" in line for line in said) == 1

    def test_a_rebind_is_written_and_logged_once(self, seeding, capsys, said):
        _run(seeding, "alias", "top40:8", "Match Act - Matched", yes=True)
        catalog = _catalog(seeding)
        catalog["songs"]["1"]["links"][0]["song"] = "88"
        _write(seeding.data / "catalog.json", catalog)
        capsys.readouterr()
        said.clear()

        _seed_file(seeding, yes=True)

        assert "also writing a re-bind: @1 top40 88 -> 8" in capsys.readouterr().out
        assert sum("re-bound" in line for line in said) == 1
        assert _catalog(seeding)["songs"]["1"]["links"][0]["song"] == "8"

    def test_argument_errors(self, seeding, tmp_path):
        good = str(seeding.file)

        def refused(match, *args):
            with pytest.raises(ui.UserError, match=f"^hitlisttag: .*{match}"):
                _run(seeding, "seed", *args, yes=True)
            assert not seeding.file.exists()
            assert not (seeding.data / "catalog.json").exists()

        refused("seed takes one argument")
        refused("seed takes one argument", good, good)
        inside = seeding.data / "sub" / "seed.yaml"
        refused("dataset directory", str(inside))
        (tmp_path / "link").symlink_to(seeding.data)
        refused("dataset directory", str(tmp_path / "link" / "seed.yaml"))
        assert not inside.exists()
        malformed = tmp_path / "bad.yaml"
        malformed.write_text("- artist: 1\n", encoding="utf-8")
        refused("bad.yaml", str(malformed))
        assert malformed.read_text(encoding="utf-8") == "- artist: 1\n"
        config["hitlisttag"]["variants"] = "some"
        refused("variants must be one of", good)
        config["hitlisttag"]["variants"] = "recording"
        (seeding.data / "top40.json").unlink()
        refused("no chart data", good)

    def test_an_unknown_home_directory_is_a_plain_name(
        self, seeding, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        _run(seeding, "seed", "~nosuchuser/seed.yaml", yes=True)
        assert (tmp_path / "~nosuchuser" / "seed.yaml").exists()

    def test_a_failed_mark_says_the_catalog_is_written(self, seeding, monkeypatch):
        calls = []

        def write(path, entries):
            calls.append(path)
            if len(calls) == 2:
                raise SeedFileError("disk full")

        monkeypatch.setattr("beetsplug.hitlisttag.write_entries", write)
        with pytest.raises(ui.UserError, match="the catalog is written, but .*full"):
            _seed_file(seeding, yes=True)
        assert _catalog(seeding)["songs"]

    def test_a_file_that_cannot_be_written_stops_the_run(self, seeding, tmp_path):
        (tmp_path / "file").write_text("", encoding="utf-8")
        seeding.file = tmp_path / "file" / "seed.yaml"
        with pytest.raises(ui.UserError, match="^hitlisttag: .*review file"):
            _seed_file(seeding, yes=True)
        assert not (seeding.data / "catalog.json").exists()


ONE = [(1970, 1, 1), (1970, 2, 2)]
TWO = [(1980, 1, 5), (1980, 2, 6), (1980, 3, 7)]
KEPT = {"top40": _tag("top40", TWO)["positions"]}
FOUND = {"top40": _tag("top40", ONE)["positions"]}


class TestSeedKeepsTags:
    """``chartsgen`` finds nothing for "Act Band - Tune", so it leaves the tag
    alone; another track's alias would make it find song 1."""

    @pytest.fixture
    def tagged(self, env, tmp_path):
        songs = {
            "1": {"artist": "Act", "title": "Tune"},
            "2": {"artist": "Act Band", "title": "Tuna"},
        }
        editions = [
            {
                "axes": {"year": year, "week": week},
                "size": 40,
                "entries": [{"position": position, "songs": [sid]}],
            }
            for sid, at in (("1", ONE), ("2", TWO))
            for year, week, position in at
        ]
        _dataset(env, "top40", songs, editions)
        env.file = tmp_path / "review" / "seed.yaml"
        return env

    @pytest.mark.parametrize("title", ["Tune (radio edit)", "Tune"])
    def test_an_open_entrys_tag_is_kept(self, tagged, title):
        """Another edition, or a copy whose tag says another song."""
        _media(tagged, "Act Band", title, top40=ONE)
        other = _media(tagged, "Act Band", "Tune", top40=TWO)
        _seed_file(tagged, yes=True)

        entries = read_entries(tagged.file)
        assert [e.placed for e in entries] == [None, None]
        assert LOSES in {e.reason for e in entries}
        assert _generated(tagged, other) == KEPT

        before = tagged.file.read_bytes()
        _seed_file(tagged, yes=True)
        assert tagged.file.read_bytes() == before

    def test_an_answer_waits_and_names_who_would_lose(self, tagged, capsys):
        remix = "Tune (Someone remix)"
        _media(tagged, "Act Band", remix, top40=ONE)
        other = _media(tagged, "Act Band", remix, top40=TWO)
        _seed_file(tagged, yes=True)

        def answer(raw, value):
            entries = read_entries(tagged.file)
            for entry in entries:
                if entry.charts["top40"][0][0] == raw:
                    entry.answer = value
            write_entries(tagged.file, entries)

        answer("1", True)
        capsys.readouterr()
        _seed_file(tagged, yes=True)
        out = capsys.readouterr().out
        assert (
            f"    Act Band - {remix}: another track would lose history: "
            f"Act Band - {remix}\n"
        ) in out
        assert _generated(tagged, other) == KEPT

        # Its own answer lifts the wait: the tag wasn't its history.
        answer("2", False)
        capsys.readouterr()
        _seed_file(tagged, yes=True)
        assert "1 by answer\n  1 answered no" in capsys.readouterr().out
        assert _generated(tagged, other) == FOUND

    def test_a_no_lets_the_other_edition_be_placed(self, tagged):
        edit = "Tune (radio edit)"
        placed = _media(tagged, "Act Band", edit, top40=ONE[:1])
        _media(tagged, "Act Band", "Tune", top40=TWO)
        _seed_file(tagged, yes=True)
        assert _entries(tagged)[("Act Band", edit)].placed is None

        _answer(tagged, {"Tune": False})
        _seed_file(tagged, yes=True)

        assert _entries(tagged)[("Act Band", edit)].placed == "@1"
        assert _generated(tagged, placed) == FOUND


class TestSeedAnswerChanged:
    """A placement is undone with the other actions: seeding only adds."""

    def _advised(self, env, capsys):
        """Seed, and run what the report says to run first."""
        capsys.readouterr()
        _seed_file(env, yes=True)
        out = capsys.readouterr().out
        lines = [line for line in out.splitlines() if "first run: " in line]
        for command in " ".join(lines).split("beet chartscatalog ")[1:]:
            _run(env, *shlex.split(command.removesuffix("; then: ")), yes=True)
        capsys.readouterr()
        _seed_file(env, yes=True)
        return out, lines, capsys.readouterr().out

    @pytest.mark.parametrize("marked", [True, False])
    def test_no_for_a_placed_entry(self, seeding, capsys, marked):
        """Also where the run that placed it ended before it marked the file."""
        name = ("Pretend Act feat. Friend", "Made Up Tune")
        _seed_file(seeding, yes=True)
        entries = read_entries(seeding.file)
        for entry in entries:
            if entry.placed:
                entry.answer, entry.placed = False, entry.placed if marked else None
        write_entries(seeding.file, entries)

        out, lines, after = self._advised(seeding, capsys)

        assert "  0 answered no\n" in out
        assert "  1 changed answer waits for a change of the catalog:\n" in out
        assert lines == [
            f"    {' - '.join(name)}: answered no, but still placed in @1; "
            "first run: beet chartscatalog drop @1"
        ]
        assert "  1 answered no\n" in after and "first run" not in after
        assert _entries(seeding)[name].placed is None
        assert _catalog(seeding)["songs"] == {}

    def test_no_for_one_of_two_tracks_on_a_song(self, seeding, capsys):
        other = ("Pretend Act ft. Friend", "Made Up Tune!")
        _track(seeding, *other, top40=[TOP])
        _seed_file(seeding, yes=True)
        _answer(seeding, {"Made Up Tune": False})

        out, lines, after = self._advised(seeding, capsys)

        assert lines == [
            "    Pretend Act feat. Friend - Made Up Tune: answered no, but still "
            "placed in @1; first run: beet chartscatalog unalias @1 "
            "'Pretend Act feat. Friend - Made Up Tune'"
        ]
        assert "  1 answered no\n" in after and "first run" not in after
        marks = {e.title: e.placed for e in read_entries(seeding.file)}
        assert (marks["Made Up Tune"], marks["Made Up Tune!"]) == (None, "@1")

    @pytest.mark.parametrize("alone", [True, False])
    @pytest.mark.parametrize("alias", [True, False])
    def test_no_for_a_track_spelled_like_a_linked_song(
        self, seeding, capsys, alias, alone
    ):
        """Without the alias, it still gets there by that song's name. Where
        another track is on the song, taking the link out could harm its tag."""
        if alone:
            for item in seeding.helper.lib.items("artist:'feat. Friend'"):
                item.remove()
        songs = {"9": {"artist": "Pretend Act ft Friend", "title": "Made Up Tune"}}
        entries = [{"position": 1, "songs": ["9"]}]
        edition = {"axes": {"year": 1999}, "size": 10, "entries": entries}
        _dataset(seeding, "top2000", songs, [edition])
        name = ("Pretend Act ft Friend", "Made Up Tune")
        _track(seeding, *name, top40=[TOP], top2000=[(1999, 1)])
        _seed_file(seeding, yes=True)
        label = " - ".join(name)
        first = f"beet chartscatalog unalias @1 '{label}'; then: "
        if not alias:
            _run(seeding, "unalias", "@1", label, yes=True)
            first = ""
        entries = read_entries(seeding.file)
        for entry in entries:
            if (entry.artist, entry.title) == name:
                entry.answer = False
        write_entries(seeding.file, entries)

        out, lines, after = self._advised(seeding, capsys)

        assert lines == [
            f"    {label}: answered no, but still placed in @1; first run: "
            + (
                f"{first}beet chartscatalog unlink @1 top2000:9"
                if alone
                else "beet chartscatalog drop @1"
            )
        ]
        assert "  1 answered no\n" in after and "first run" not in after

    @pytest.mark.parametrize("shorter", [["6"], ["7"]])
    def test_a_shorter_list_for_a_placed_entry(self, seeding, capsys, shorter):
        _seed_file(seeding, yes=True)
        _answer(seeding, {"Medley": [("top40", "6"), ("top40", "7")]})
        _seed_file(seeding, yes=True)
        _answer(seeding, {"Medley": [("top40", sid) for sid in shorter]})

        out, lines, after = self._advised(seeding, capsys)

        (left,) = {"6", "7"} - set(shorter)
        assert lines == [
            "    Medley Act - Medley: @2 still links what the answer leaves out; "
            f"first run: beet chartscatalog unlink @2 top40:{left}"
        ]
        assert "first run" not in after
        assert [ln["song"] for ln in _catalog(seeding)["songs"]["2"]["links"]] == (
            shorter
        )

    def test_a_list_that_swaps_the_song(self, seeding, capsys):
        """Seeding can't join the new song to the old one."""
        _seed_file(seeding, yes=True)
        _answer(seeding, {"Both Sides": [("top40", "5")]})
        _seed_file(seeding, yes=True)
        _answer(seeding, {"Both Sides": [("top40", "4")]})

        out, lines, after = self._advised(seeding, capsys)

        assert "changed answer" not in out
        assert lines == [
            "    Duo Acts - Both Sides: joins separate songs; "
            "first run: beet chartscatalog unlink @2 top40:5"
        ]
        assert "1 by answer" in after and "first run" not in after

    def test_a_no_that_was_never_placed_needs_no_advice(self, seeding, capsys):
        _seed_file(seeding, yes=True)
        _answer(seeding, {"Nonsense": False})
        out, lines, _ = self._advised(seeding, capsys)
        assert "  1 answered no\n" in out and lines == []

    def test_a_no_that_strict_keeps_off_the_song_needs_no_advice(self, seeding, capsys):
        """The other edition's alias is this one's shorter title, which
        ``strict`` never tries."""
        config["hitlisttag"]["variants"] = "strict"
        edition = "Made Up Tune (radio edit)"
        _track(seeding, "Pretend Act feat. Friend", edition, top40=[TOP])
        _seed_file(seeding, yes=True)
        (seeding.data / "catalog.json").unlink()
        _answer(seeding, {edition: False})
        _seed_file(seeding, yes=True)
        entries = _entries(seeding)
        assert entries[("Pretend Act feat. Friend", "Made Up Tune")].placed == "@1"

        out, lines, _ = self._advised(seeding, capsys)

        assert "  1 answered no\n" in out and lines == []

    @pytest.mark.parametrize("shown", [True, False])
    def test_a_shorter_list_leaves_the_other_tracks_tag_alone(
        self, seeding, capsys, shown
    ):
        """Only linking song 7, the other track would lose it with the link: by
        its own entry, or without one, by an alias made by hand."""
        two = _media(seeding, "Someone", "Else", top40=[(1970, 2, 1)])
        both = [("top40", "6"), ("top40", "7")]
        _seed_file(seeding, yes=True)
        _answer(seeding, {"Medley": both, "Else": True if shown else None})
        if not shown:
            _run(seeding, "merge", "top40:6", "top40:7", yes=True)
            _run(seeding, "alias", "@2", "Someone - Else", yes=True)
        _seed_file(seeding, yes=True)
        _answer(seeding, {"Medley": both[:1]})

        out, lines, after = self._advised(seeding, capsys)

        assert lines == [
            "    Medley Act - Medley: @2 still links what the answer leaves out; "
            "first run: beet chartscatalog drop @2"
        ]
        assert "first run" not in after
        assert _generated(seeding, two) == {
            "top40": _tag("top40", [(1970, 2, 1)])["positions"]
        }

    def test_a_no_leaves_the_other_tracks_tag_alone(self, seeding, capsys):
        """The refused track is spelled like the only song the other one has."""
        two = _media(seeding, "Someone", "Else", top40=[(1970, 2, 1)])
        _track(seeding, "Medley Act", "Part Two", top40=[(1970, 1, 5), (1970, 2, 1)])
        both = [("top40", "6"), ("top40", "7")]
        _seed_file(seeding, yes=True)
        _answer(seeding, {"Part Two": both, "Else": True})
        _seed_file(seeding, yes=True)
        _answer(seeding, {"Part Two": False})

        out, lines, after = self._advised(seeding, capsys)

        assert lines == [
            "    Medley Act - Part Two: answered no, but still placed in @2; "
            "first run: beet chartscatalog drop @2"
        ]
        assert "first run" not in after
        assert _generated(seeding, two) == {
            "top40": _tag("top40", [(1970, 2, 1)])["positions"]
        }
