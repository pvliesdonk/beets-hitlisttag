"""The review file of seeding: what was proposed, and what was answered.

One YAML entry per candidate. A person or an agent edits ``answer`` and
``note``; answered and placed entries stay, so the file is the record of what
seeding did and why. A song is written as ``"<raw id> Artist - Title"`` and
compared by that name, because re-acquiring a chart may mint new ids. The file
is rewritten on each run, so it can't hold YAML comments.
"""

from __future__ import annotations

import os
import stat
import tempfile
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

from .catalog import Catalog, LiveChart
from .dataset import _id_sort_key
from .lookup import match_key
from .seed import Candidate, Track
from .variants import shorter_titles

_REQUIRED = ("artist", "title", "charts", "reason")
_FIELDS = (*_REQUIRED, "answer", "note", "placed")
_SAID_NO = "answered no before"


class SeedFileError(Exception):
    """The review file is malformed or cannot be used. The message names it."""


@dataclass
class Entry:
    artist: str
    title: str
    charts: dict[str, list[tuple[str, str]]]  # chart -> (raw id, "Artist - Title")
    reason: str
    answer: bool | list[tuple[str, str]] | None = None  # a list holds (chart, raw id)
    note: str | None = None
    placed: str | None = None  # the "@id" of the catalog song


# Only an empty value is typed, so a hand-written ``title: 1999`` or
# ``answer: no`` stays the text it looks like.
class _Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    yaml_implicit_resolvers = {
        first: [r for r in resolvers if r[0] == "tag:yaml.org,2002:null"]
        for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    def construct_mapping(self, node, deep=False):
        # YAML keeps the last of two equal keys, which would lose an answer.
        mapping = super().construct_mapping(node, deep)
        if len(mapping) < len(node.value):
            raise yaml.constructor.ConstructorError(
                None, None, "a key is written twice", node.start_mark
            )
        return mapping


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(
    bool,
    lambda dumper, value: dumper.represent_scalar(
        "tag:yaml.org,2002:bool", "yes" if value else "no"
    ),
)
_Dumper.add_representer(
    type(None),
    lambda dumper, _: dumper.represent_scalar("tag:yaml.org,2002:null", ""),
)


def read_entries(path: Path) -> list[Entry]:
    """The entries of the file at ``path``; a missing file has none."""
    try:
        if not path.exists():
            return []
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError) as err:
        raise SeedFileError(f"{path}: cannot read the review file: {err}") from err
    return _load(text, path)


def _load(text: str, path: Path) -> list[Entry]:
    try:
        data = yaml.load(text, Loader=_Loader)
    except (ValueError, yaml.YAMLError) as err:
        raise SeedFileError(f"{path}: cannot read the review file: {err}") from err
    _refuse_comments(text, path)
    if data is None:
        return []
    if not isinstance(data, list):
        raise SeedFileError(f"{path}: the review file must be a list of entries")
    entries: list[Entry] = []
    answers: dict[tuple, object] = {}
    for n, item in enumerate(data, 1):
        entry = _parse(item, f"{path}: entry {n}")
        entries.append(entry)
        if entry.answer is None:
            continue
        # With the ids: an answer asked again after they were re-minted shows
        # the same names as the old one.
        shown = frozenset(
            (chart, raw, _song_key(name))
            for chart, songs in entry.charts.items()
            for raw, name in songs
        )
        answer = entry.answer
        if isinstance(answer, list):
            answer = frozenset(answer)
        if answers.setdefault((_name_key(entry), shown), answer) != answer:
            raise SeedFileError(
                f"{path}: entry {n} ({entry.artist} - {entry.title}) is in the "
                f"file twice, with different answers"
            )
    return entries


def _refuse_comments(text: str, path: Path) -> None:
    """YAML drops a comment, so ``note: peaked at #3`` would lose its end."""
    if "#" not in text:
        return
    end = 0
    for token in yaml.scan(text, Loader=_Loader):
        start = token.start_mark.index
        # Comments lie between tokens, or after a block scalar's indicator.
        hidden = text[end:start]
        if isinstance(token, yaml.ScalarToken) and token.style in ("|", ">"):
            hidden += text[start : token.end_mark.index].partition("\n")[0]
        if "#" in hidden:
            at = end + text[end:].index("#")
            line = text.count("\n", 0, at) + 1
            raise SeedFileError(
                f"{path}: line {line}: YAML reads '#' as the start of a comment "
                f"and drops the rest; put the text in quotes"
            )
        end = max(end, token.end_mark.index)


def _parse(item: object, where: str) -> Entry:
    if not isinstance(item, dict):
        raise SeedFileError(f"{where} must be a mapping")
    artist, title = item.get("artist"), item.get("title")
    if isinstance(artist, str) and isinstance(title, str):
        where = f"{where} ({artist} - {title})"
    if unknown := sorted(str(key) for key in item.keys() - set(_FIELDS)):
        raise SeedFileError(f"{where}: unknown key(s) {', '.join(unknown)}")
    for key in _REQUIRED:
        if key != "charts" and not isinstance(item.get(key), str):
            raise SeedFileError(f"{where}: '{key}' must be text")
    for key in ("note", "placed"):
        if not isinstance(item.get(key), str | None):
            raise SeedFileError(f"{where}: '{key}' must be text")
    charts = _parse_charts(item.get("charts"), where)
    return Entry(
        artist,
        title,
        charts,
        item["reason"],
        _parse_answer(item.get("answer"), charts, where),
        item.get("note"),
        item.get("placed"),
    )


def _parse_charts(value: object, where: str) -> dict[str, list[tuple[str, str]]]:
    error = SeedFileError(
        f"{where}: 'charts' must hold lists of \"<id> Artist - Title\" per chart"
    )
    if not isinstance(value, dict) or not value:
        raise error
    charts = {}
    for chart, songs in value.items():
        if not isinstance(songs, list) or not songs:
            raise error
        parts = [s.partition(" ") if isinstance(s, str) else ("",) * 3 for s in songs]
        if not all(raw and name for raw, _, name in parts):
            raise error
        charts[chart] = [(raw, name) for raw, _, name in parts]
    return charts


def _parse_answer(
    value: object, charts: dict[str, list[tuple[str, str]]], where: str
) -> bool | list[tuple[str, str]] | None:
    if value is None:
        return None
    if isinstance(value, str) and value.lower() in ("yes", "true"):
        if any(len(songs) > 1 for songs in charts.values()):
            raise SeedFileError(
                f"{where}: several songs fit, so 'answer' needs a list of the "
                f"ones to use, such as [chart:id]"
            )
        return True
    if isinstance(value, str) and value.lower() in ("no", "false"):
        return False
    error = SeedFileError(f"{where}: 'answer' must be yes, no or a list of chart:id")
    if not isinstance(value, list) or not value:
        raise error
    refs = []
    for item in value:
        chart, _, raw = item.partition(":") if isinstance(item, str) else ("",) * 3
        if not chart or not raw:
            raise error
        if raw not in (shown for shown, _ in charts.get(chart, [])):
            raise SeedFileError(f"{where}: the entry doesn't show {item}")
        refs.append((chart, raw))
    return refs


def write_entries(path: Path, entries: list[Entry]) -> bytes:
    """Atomically replace ``path`` with ``entries``, in the file's own order,
    and return what it holds then. A file that already reads the same is left
    alone."""
    entries = sorted(entries, key=_order)
    text = yaml.dump(
        [_plain(entry) for entry in entries],
        Dumper=_Dumper,
        default_flow_style=None,
        sort_keys=False,
        allow_unicode=True,
        width=float("inf"),
    )
    path = path.resolve()  # through a symlink, so the link survives
    tmp: Path | None = None
    try:
        data = text.encode("utf-8")
        exists = path.exists()
        if exists and path.read_bytes() == data:
            return data
        for entry, back in zip(entries, _load(text, path), strict=True):
            if back != entry:
                raise SeedFileError(
                    f"{path}: not written: the entry {entry.artist} - {entry.title} "
                    f"would not read back as it was given"
                )
        path.parent.mkdir(parents=True, exist_ok=True)
        mode = stat.S_IMODE(path.stat().st_mode) if exists else 0o644
        fd, tmp_name = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp"
        )
        tmp = Path(tmp_name)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        return data
    except (OSError, UnicodeError) as err:
        raise SeedFileError(f"{path}: cannot write the review file: {err}") from err
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _plain(entry: Entry) -> dict:
    answer = entry.answer
    if isinstance(answer, list):
        answer = [f"{chart}:{raw}" for chart, raw in answer]
    out = {
        "artist": entry.artist,
        "title": entry.title,
        "charts": {
            chart: [f"{raw} {name}" for raw, name in songs]
            for chart, songs in entry.charts.items()
        },
        "reason": entry.reason,
        "answer": answer,
        "note": entry.note,
    }
    if entry.placed is not None:
        out["placed"] = entry.placed
    return out


def _order(entry: Entry) -> tuple:
    """What waits for an answer comes first: unanswered uncertain, unanswered
    clear, answered, placed."""
    if entry.placed is not None:
        group = 3
    elif entry.answer is not None:
        group = 2
    else:
        group = int(entry.reason == "clear")
    name = (entry.artist.casefold(), entry.title.casefold())
    return (group, *name, entry.artist, entry.title, sorted(entry.charts.items()))


def rebind(entry: Entry, live: Mapping[str, LiveChart]) -> dict[str, list[str]] | None:
    """Today's raw id of every song the entry shows, in its order, or ``None``
    if one of them can't be told."""
    out: dict[str, list[str]] = {}
    for chart, songs in entry.charts.items():
        ids = _todays(live.get(chart), songs)
        if None in ids:
            return None
        out[chart] = ids
    return out


def _todays(chart: LiveChart | None, songs: list[tuple[str, str]]) -> list:
    """Each shown song's id today. Two that land on one id can't be told apart:
    one of them is gone."""
    ids = [_today(chart, raw, name) for raw, name in songs]
    taken = Counter(sid for _, sid in set(zip(songs, ids, strict=True)))
    return [None if taken[sid] > 1 else sid for sid in ids]


def _today(chart: LiveChart | None, raw: str, name: str) -> str | None:
    """The recorded id while its song still has the name, else the one song of
    the chart that has it."""
    if chart is None:
        return None
    keys = set(_readings(name))
    if raw in chart.cited:
        song = chart.songs[raw]
        if name == f"{song.artist} - {song.title}" or chart.name_key(raw) in keys:
            return raw
    found = {sid for key in keys for sid in chart.by_key.get(key, ())}
    return found.pop() if len(found) == 1 else None


def _readings(name: str) -> Iterator[tuple[str, str]]:
    """The match keys of ``"Artist - Title"``, split at each separator in turn:
    either side may hold one."""
    parts = name.split(" - ")
    for cut in range(1, len(parts)):
        key = (
            match_key(" - ".join(parts[:cut])),
            match_key(" - ".join(parts[cut:])),
        )
        if all(key):
            yield key


def placed_song(
    entry: Entry, catalog: Catalog, live: Mapping[str, LiveChart]
) -> str | None:
    """The ``"@id"`` of the catalog song that links all the entry's songs (a
    list answer: the listed ones) and that the entry's name resolves to."""
    return placed_songs([entry], catalog, live)[0]


def placed_songs(
    entries: Iterable[Entry], catalog: Catalog, live: Mapping[str, LiveChart]
) -> list[str | None]:
    """``placed_song`` of each entry, reading the catalog's links only once."""
    holders = _holders(catalog, live)
    return [_placed(entry, *holders, catalog, live) for entry in entries]


def _holders(catalog: Catalog, live: Mapping[str, LiveChart]) -> tuple[dict, dict]:
    """Which catalog song links each raw song, and which link songs of each
    name. Built once: asking the catalog per entry scans it every time."""
    linked: dict[tuple[str, str], str] = {}
    named: dict[tuple[str, str], set[str]] = {}
    for sid, song in catalog.songs.items():
        for link in song.links:
            linked[(link.chart, link.song)] = sid
            chart = live.get(link.chart)
            if chart is not None and link.song in chart.songs:
                named.setdefault(chart.name_key(link.song), set()).add(sid)
    return linked, named


def _placed(
    entry: Entry,
    linked: dict,
    named: dict,
    catalog: Catalog,
    live: Mapping[str, LiveChart],
) -> str | None:
    holding: set[str | None] = set()
    for chart, songs in entry.charts.items():
        todays = _todays(live.get(chart), songs)
        for (raw, _), today in zip(songs, todays, strict=True):
            if isinstance(entry.answer, list) and (chart, raw) not in entry.answer:
                continue
            # Without the chart's data the link can only be the recorded one.
            # So for a placement made before its song was respelled: the link,
            # and the name resolving to its song, show that it still holds.
            if today is None and (chart not in live or entry.placed is not None):
                today = raw
            holding.add(linked.get((chart, today)))
    if len(holding) != 1 or (sid := holding.pop()) is None:
        return None
    return f"@{sid}" if song_of(entry, named, catalog) == sid else None


def names_of(
    entry: Entry | Track, variants: str = "recording"
) -> list[tuple[str, str]]:
    """The match keys an entry's track goes by: its title and, as an alias may
    have dropped a suffix, the shorter ones, which ``strict`` never tries."""
    titles = (entry.title, *shorter_titles(entry.title, variants))
    return [(match_key(entry.artist), match_key(title)) for title in titles]


def song_of(
    entry: Entry | Track,
    named: Mapping[tuple[str, str], set[str]],
    catalog: Catalog,
    variants: str = "recording",
) -> str | None:
    """The catalog song an entry's name leads to. As the lookup does: by an
    alias, else by a linked raw song's name, which ``named`` has."""
    for key in names_of(entry, variants):
        owner = catalog.alias_owner(key)
        if owner is None and len(named.get(key, ())) == 1:
            (owner,) = named[key]
        if owner is not None:
            return owner
    return None


def update(
    entries: list[Entry],
    candidates: list[Candidate],
    catalog: Catalog,
    live: Mapping[str, LiveChart],
) -> list[Entry]:
    """The new file's entries: the answered and placed ones, one for what each
    candidate shows that none of those covers, and, as the object given, each
    open one whose note would otherwise be lost."""
    holders = _holders(catalog, live)
    kept: list[Entry] = []
    unanswered: dict[tuple[str, str], list[Entry]] = {}
    said_no: set[tuple[str, str]] = set()
    stale: dict[tuple[str, str], list[Entry]] = {}
    covered: dict[tuple[str, str], set[tuple]] = {}
    for entry in entries:
        if entry.placed is not None:
            entry = replace(entry, placed=_placed(entry, *holders, catalog, live))
        if entry.answer is False or (entry.answer is None and entry.reason == _SAID_NO):
            said_no.add(_name_key(entry))
        if entry.answer is None and entry.placed is None:
            unanswered.setdefault(_name_key(entry), []).append(entry)
            continue
        kept.append(entry)
        # An answer whose song was renamed can't be carried out: ask again.
        if entry.placed is None and _renamed(entry, live):
            stale.setdefault(_name_key(entry), []).append(entry)
        else:
            seen = covered.setdefault(_name_key(entry), set())
            seen.update(_shown(entry))
            if entry.placed is not None:
                seen.update(_respelled(entry, live))

    new: dict[tuple, Entry] = {}
    for candidate in candidates:
        name = _name_key(candidate)
        charts = {}
        for chart, ids in candidate.options.items():
            songs = live[chart].songs
            uncovered = [
                (raw, label)
                for raw in ids
                for label in [f"{songs[raw].artist} - {songs[raw].title}"]
                if (chart, _song_key(label)) not in covered.get(name, ())
            ]
            if uncovered:
                charts[chart] = uncovered
        if not charts:
            continue
        entry = Entry(candidate.artist, candidate.title, charts, candidate.reason)
        held = new.setdefault(_identity(entry), entry)
        if held is not entry:
            _join(held, entry)
    moved: set[int] = set()  # the open entries whose note a new one has
    for identity, entry in new.items():
        name = identity[0]
        if entry.reason == "clear" and name in said_no:
            entry.reason = _SAID_NO
        taken = _taken(entry, unanswered.get(name, []))
        before = [
            old
            for old in stale.get(name, [])
            if old.charts.keys() & entry.charts.keys()
        ]
        entry.note = _joined([*(old.note for old in taken), _earlier(before)])
        moved.update(map(id, taken))
    kept += [
        old
        for olds in unanswered.values()
        for old in olds
        if old.note and id(old) not in moved
    ]
    return sorted(kept + list(new.values()), key=_order)


def _join(held: Entry, other: Entry) -> None:
    """Candidates left showing the same songs are one question. Their raw ids
    may still differ, where a chart has two songs of one name."""
    for chart, songs in other.charts.items():
        held.charts[chart] = sorted(
            {*held.charts[chart], *songs}, key=lambda song: _id_sort_key(song[0])
        )
    if held.reason == "clear":
        held.reason = other.reason
    if held.reason == "clear" and any(len(songs) > 1 for songs in held.charts.values()):
        held.reason = "several songs fit"


def _name_key(named: Entry | Candidate) -> tuple[str, str]:
    return (match_key(named.artist), match_key(named.title))


def _song_key(label: str) -> tuple[str, ...]:
    artist, _, title = label.partition(" - ")
    return (match_key(artist) or artist, match_key(title) or title)


def _shown(entry: Entry) -> set[tuple]:
    return {
        (chart, _song_key(name))
        for chart, songs in entry.charts.items()
        for _, name in songs
    }


def _identity(entry: Entry) -> tuple:
    return (_name_key(entry), frozenset(_shown(entry)))


def _respelled(entry: Entry, live: Mapping[str, LiveChart]) -> set[tuple]:
    """A placement's songs under the names they have since taken."""
    out = set()
    for chart, songs in entry.charts.items():
        data = live.get(chart)
        if data is None:
            continue
        for (raw, _), today in zip(songs, _todays(data, songs), strict=True):
            if today is None and raw in data.cited:
                song = data.songs[raw]
                out.add((chart, _song_key(f"{song.artist} - {song.title}")))
    return out


def _renamed(entry: Entry, live: Mapping[str, LiveChart]) -> bool:
    """Whether a song can no longer be told in a chart that is there. A chart
    without data says nothing about its songs."""
    return any(
        chart in live and None in _todays(live[chart], songs)
        for chart, songs in entry.charts.items()
    )


def _taken(entry: Entry, unanswered: list[Entry]) -> list[Entry]:
    """The track's open entries that ``entry`` takes the place of: the one
    showing the same songs, else those sharing a chart or a song."""
    shown = _shown(entry)
    if same := [old for old in unanswered if _shown(old) == shown]:
        return same
    songs = {song for _, song in shown}
    return [
        old
        for old in unanswered
        if old.charts.keys() & entry.charts.keys()
        or songs & {song for _, song in _shown(old)}
    ]


def _joined(notes: Iterable[str | None]) -> str | None:
    """One note from several, each thing said once; a single one as it is."""
    said = list(dict.fromkeys(note for note in notes if note))
    if len(said) > 1:
        said = list(dict.fromkeys(part for note in said for part in note.split(" / ")))
    return " / ".join(said) or None


def _earlier(entries: list[Entry]) -> str | None:
    """The answers given for a name before its songs changed."""
    said = []
    for entry in entries:
        answer = _plain(entry)["answer"]
        if isinstance(answer, bool):
            answer = "yes" if answer else "no"
        else:
            answer = f"[{', '.join(answer)}]"
        songs = ", ".join(
            f"{chart} {raw} {name}"
            for chart, shown in entry.charts.items()
            for raw, name in shown
        )
        note = f"; {entry.note}" if entry.note else ""
        said.append(f"earlier answer: {answer} for {songs}{note}")
    return " / ".join(said) or None
