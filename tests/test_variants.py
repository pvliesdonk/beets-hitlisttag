"""Tests for the version-suffix rule (beetsplug.hitlisttag.variants)."""

from __future__ import annotations

import pytest

from beetsplug.hitlisttag.variants import same_recording, shorter_titles, split_suffix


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
