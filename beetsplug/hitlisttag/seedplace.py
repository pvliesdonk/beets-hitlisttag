"""Turning the review file's entries into a proposed song catalog.

The songs an entry stands for become links of one catalog song, and the
track's name an alias. Answers are placed first, then what the rule calls
clear. Entries that share a raw song or a name go to the same catalog song,
so the order of the library never matters. A placement is withdrawn when it
would cost any track of the library a song or a position, also one that only
its tag holds, or would give a track a song that an answer refused it.
"""

from __future__ import annotations

import logging
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from itertools import chain, combinations, zip_longest

from .catalog import (
    Alias,
    BindReport,
    Catalog,
    CatalogIndex,
    CatalogSong,
    Link,
    LinkState,
    LiveChart,
    bind_links,
    live_charts,
    placements_by_song,
)
from .dataset import HitlistData, _id_sort_key
from .generate import one_per_edition
from .lookup import SongLookupIndex
from .seed import Track
from .seedfile import Entry, names_of, placed_songs, rebind, song_of
from .variants import resolve, shorter_titles

_JOINS = "joins separate songs"
_LOSES = "another track would lose history"
_REFUSED = "an answer rules this out"
_GONE = "a song it shows can't be found today"
_CONTRADICTS = "it has two different answers"
_BROKEN = "a catalog link needs re-linking first"
_NAMELESS = "its name matches nothing"

Raw = tuple[str, str]  # (chart, raw id)
Name = tuple[str, str]  # (artist, title), as spelled or as match keys
# (chart, the edition's axis values, position)
Position = tuple[str, tuple[tuple[str, int], ...], int]


@dataclass
class Placement:
    artist: str
    title: str
    song: str  # the "@id" of the catalog song
    raws: list[Raw]
    by_answer: bool
    entry: Entry


@dataclass
class Waiting:
    artist: str
    title: str
    reason: str
    merge: list[str]  # the "@id"s to join first, or empty
    entry: Entry
    loser: str | None = None  # a track that would lose history


@dataclass
class Proposal:
    """Both lists are sorted by name. ``waiting`` holds every entry
    that is neither placed nor answered ``no``."""

    catalog: Catalog
    placed: list[Placement]
    waiting: list[Waiting]


@dataclass(eq=False)
class _Request:
    """An entry to place: its songs of today and the titles it may be known by,
    the track's own first and the alias last."""

    entry: Entry
    raws: list[Raw]
    titles: list[str]
    reason: str | None = None  # why it waits after all
    merge: list[str] = field(default_factory=list)
    loser: str | None = None
    song: str | None = None

    def names(self) -> list[Alias]:
        return [Alias(self.entry.artist, title) for title in self.titles]

    def wait(
        self, reason: str, merge: Iterable[str] = (), loser: str | None = None
    ) -> None:
        self.reason, self.merge, self.loser = reason, list(merge), loser


@dataclass(eq=False)
class _Group:
    """Requests that belong to one catalog song: ``target``, or a new one."""

    requests: list[_Request]
    target: str | None


@dataclass
class _Held:
    """What a track gets: the positions ``chartsgen`` would write, and the raw
    songs they come from. Songs sharing an entry have a position in common, so
    neither tells the other."""

    positions: set[Position]
    raws: set[Raw]


def propose(
    catalog: Catalog,
    datasets: list[HitlistData],
    entries: list[Entry],
    tracks: list[Track],
    variants: str,
    log: logging.Logger,
    report: BindReport | None = None,
) -> Proposal:
    """The catalog with every entry placed that can be. ``tracks`` is the whole
    library, tagged or not. ``catalog``'s links are bound to the live data;
    ``report`` is what binding them said, if the caller has it."""
    entries = sorted(entries, key=_by_name)
    live = live_charts(datasets)
    named = _linked_names(catalog, live)
    todays = [rebind(entry, live) for entry in entries]
    contradicting = _contradicting(entries, todays)
    refused, unsettled = _refused(entries, contradicting, live)
    # The file's marks may be older than the catalog, so they are not trusted.
    songs = placed_songs(entries, catalog, live)
    results: list[Placement | Waiting | _Request] = []
    for n, (entry, ids, held) in enumerate(zip(entries, todays, songs, strict=True)):
        request = None
        if ids is not None:
            titles = [entry.title]
            if variants != "strict":
                titles += shorter_titles(entry.title, "recording")
            request = _Request(entry, _chosen(entry, ids), titles)
            if held and not _reaches(request, held[1:], catalog, live, named):
                held = None
        if held is not None and entry.placed is not None:
            continue
        if n in contradicting:
            results.append(_waiting(entry, _CONTRADICTS))
        elif entry.answer is False:
            continue
        elif entry.answer is None and entry.reason != "clear":
            results.append(_waiting(entry, entry.reason))
        elif held is not None:
            raws = _recorded(entry) if request is None else request.raws
            results.append(_placement(entry, held, raws))
        elif request is None:
            results.append(_waiting(entry, _GONE))
        else:
            # A shorter title that was refused one of these songs keeps out of
            # it: the alias is then the full title.
            if any(
                refused.get(alias.key(), set()) & set(request.raws)
                for alias in request.names()[1:]
            ):
                request.titles = [entry.title]
            if not all(request.names()[-1].key()):
                request.reason = _NAMELESS
            results.append(request)

    requests = [r for r in results if isinstance(r, _Request) and r.reason is None]
    if requests:
        library = _Library(
            catalog,
            datasets,
            live,
            tracks,
            entries,
            refused,
            unsettled,
            variants,
            log,
            report,
        )
        today = library.resolved(catalog)[1]
        for by_rule in (False, True):
            catalog = _place(
                catalog,
                [r for r in requests if (r.entry.answer is None) == by_rule],
                library,
                today,
                by_rule,
            )
            if not by_rule:
                catalog = _retry(catalog, requests, library, today)
    placed: list[Placement] = []
    waiting: list[Waiting] = []
    for result in results:
        if isinstance(result, _Request):
            if result.reason is None:
                result = _placement(result.entry, f"@{result.song}", result.raws)
            else:
                result = _waiting(
                    result.entry, result.reason, result.merge, result.loser
                )
        (placed if isinstance(result, Placement) else waiting).append(result)
    return Proposal(catalog, placed, waiting)


def _by_name(entry: Entry) -> tuple:
    return (entry.artist, entry.title, sorted(entry.charts.items()))


def _linked_names(
    catalog: Catalog, live: Mapping[str, LiveChart]
) -> dict[Name, set[str]]:
    """The catalog songs linking a raw song of each name."""
    named: dict[Name, set[str]] = {}
    for sid, song in catalog.songs.items():
        for link in song.links:
            chart = live.get(link.chart)
            if chart is not None and link.song in chart.songs:
                named.setdefault(chart.name_key(link.song), set()).add(sid)
    return named


def _reaches(
    request: _Request,
    sid: str,
    catalog: Catalog,
    live: Mapping[str, LiveChart],
    named: Mapping[Name, set[str]],
) -> bool:
    """Whether the track itself gets to the catalog song that holds its entry.
    The file goes by its shorter titles too, which doesn't help the track under
    ``strict``, or where its full title names another raw song."""
    linked = {(link.chart, link.song) for link in catalog.songs[sid].links}
    short, *needed = _aliases(request, linked, live)
    if len(request.titles) == 1:
        needed = [short]
    return all(
        catalog.alias_owner(key) == sid or named.get(key) == {sid}
        for key in (alias.key() for alias in needed)
    )


def _placement(entry: Entry, song: str, raws: list[Raw]) -> Placement:
    return Placement(
        entry.artist, entry.title, song, raws, entry.answer is not None, entry
    )


def _waiting(
    entry: Entry, reason: str, merge: Iterable[str] = (), loser: str | None = None
) -> Waiting:
    return Waiting(entry.artist, entry.title, reason, list(merge), entry, loser)


def _recorded(entry: Entry) -> list[Raw]:
    """The songs an entry stands for, under the ids it shows."""
    if isinstance(entry.answer, list):
        return list(entry.answer)
    return [(chart, raw) for chart, songs in entry.charts.items() for raw, _ in songs]


def _chosen(entry: Entry, todays: dict[str, list[str]]) -> list[Raw]:
    """The songs an entry stands for, under today's ids. ``todays`` covers all
    the songs it shows, so a list answer is matched by place."""
    recorded = set(_recorded(entry))
    chosen = [
        (chart, today)
        for chart, songs in entry.charts.items()
        for (raw, _), today in zip(songs, todays[chart], strict=True)
        if (chart, raw) in recorded
    ]
    return list(dict.fromkeys(chosen))


def _contradicting(
    entries: list[Entry], todays: list[dict[str, list[str]] | None]
) -> set[int]:
    """The answered entries that ask the same as another one and were answered
    differently. New ids can bring two old questions together, and nothing
    says which answer is the better one."""
    asked: dict[tuple, dict[int, frozenset[Raw]]] = {}
    for n, (entry, ids) in enumerate(zip(entries, todays, strict=True)):
        if entry.answer is None or ids is None:
            continue
        shown = frozenset((chart, sid) for chart, sids in ids.items() for sid in sids)
        said = () if entry.answer is False else _chosen(entry, ids)
        asked.setdefault((_key(entry), shown), {})[n] = frozenset(said)
    return {n for said in asked.values() if len(set(said.values())) > 1 for n in said}


def _key(entry: Entry) -> Name:
    return Alias(entry.artist, entry.title).key()


def _refused(
    entries: list[Entry], contradicting: set[int], live: Mapping[str, LiveChart]
) -> tuple[dict[Name, set[Raw]], dict[Name, set[Raw]]]:
    """The songs each track name was refused: by a ``no``, or by a list that
    leaves them out, unless another answer for the name chose them. Where the
    answers contradict each other, none has chosen anything. Then the songs
    that may still be the name's: chosen, unanswered or contradicted."""
    refused: dict[Name, set[Raw]] = {}
    chosen: dict[Name, set[Raw]] = {}
    unsettled: dict[Name, set[Raw]] = {}
    for n, entry in enumerate(entries):
        kept = set() if entry.answer is False else set(_recorded(entry))
        for chart, songs in entry.charts.items():
            for song in songs:
                # One by one: a song that is gone doesn't free the others.
                today = rebind(replace(entry, charts={chart: [song]}), live)
                if today is None:
                    continue
                raw = (chart, today[chart][0])
                yes = (chart, song[0]) in kept
                if yes or n in contradicting:
                    unsettled.setdefault(_key(entry), set()).add(raw)
                if entry.answer is not None:
                    names = chosen if yes and n not in contradicting else refused
                    names.setdefault(_key(entry), set()).add(raw)
    left = {name: raws - chosen.get(name, set()) for name, raws in refused.items()}
    return {name: raws for name, raws in left.items() if raws}, unsettled


@dataclass
class Leftover:
    """What the catalog still holds against a changed answer, as seeding never
    takes anything out of it."""

    entry: Entry
    song: str  # the "@id" of the catalog song
    commands: list[str]  # the ``chartscatalog`` actions that take it out


def leftovers(
    entries: list[Entry],
    catalog: Catalog,
    live: Mapping[str, LiveChart],
    tracks: list[Track],
    variants: str,
) -> list[Leftover]:
    """The entries whose answer refuses what ``catalog`` gives their track: a
    ``no`` for one it holds, and a list that leaves out a song it links."""
    tried = variants
    if variants != "strict":
        variants = "recording"  # what an alias drops, also under ``loose``
    named = _linked_names(catalog, live)
    todays = [rebind(entry, live) for entry in entries]
    refused, _ = _refused(entries, _contradicting(entries, todays), live)
    placed = placed_songs(entries, catalog, live)
    out = []
    for entry, held in zip(entries, placed, strict=True):
        sid = song_of(entry, named, catalog, variants)
        if sid is None:
            continue
        if entry.answer is False:
            if held != f"@{sid}":
                continue
            alone = placed.count(held) == 1
            commands = _undoing(
                entry, catalog.songs[sid], live, names_of(entry, variants), alone
            )
        elif isinstance(entry.answer, list):
            shown = {
                (chart, raw)
                for chart, songs in entry.charts.items()
                for song in songs
                for today in [rebind(replace(entry, charts={chart: [song]}), live)]
                for raw in (today or {}).get(chart, [])
            }
            left = shown & refused.get(_key(entry), set())
            commands = _unlinking(catalog.songs[sid], left)
        else:
            continue
        # Without the link, another track on the song would find the song's other
        # links, and ``chartsgen`` would write those over its tag. Dropped, the
        # song is made again for the tracks that belong there.
        if any(command.startswith("unlink") for command in commands) and (
            any(
                on == f"@{sid}" and other is not entry
                for other, on in zip(entries, placed, strict=True)
            )
            or any(
                song_of(track, named, catalog, tried) == sid
                for track in tracks
                if Alias(track.artist, track.title).key() != _key(entry)
            )
        ):
            commands = [f"drop @{sid}"]
        if commands:
            out.append(Leftover(entry, f"@{sid}", commands))
    return sorted(out, key=lambda one: _by_name(one.entry))


def _undoing(
    entry: Entry,
    song: CatalogSong,
    live: Mapping[str, LiveChart],
    keys: list[Name],
    alone: bool,
) -> list[str]:
    """What takes an entry's track, known by ``keys``, off ``song``. By a linked
    raw song's name it gets there without its alias too. ``alone``: no other
    entry is on it."""
    links = {(link.chart, link.song) for link in song.links}
    spelled = {
        (chart, raw)
        for chart, raw in links
        if chart in live
        and raw in live[chart].songs
        and live[chart].name_key(raw) in keys
    }
    aliases = [alias for alias in song.aliases if alias.key() in keys]
    if not spelled and alone and len(aliases) == len(song.aliases):
        if links <= set(_recorded(entry)):
            return [f"drop @{song.id}"]
    names = [
        shlex.quote(f"{alias.artist} - {alias.title}")
        for alias in aliases
        if spelled != links  # the last link takes the song and its aliases along
    ]
    return [f"unalias @{song.id} {name}" for name in names] + _unlinking(song, spelled)


def _unlinking(song: CatalogSong, raws: set[Raw]) -> list[str]:
    return [
        f"unlink @{song.id} {link.chart}:{link.song}"
        for link in song.links
        if (link.chart, link.song) in raws
    ]


class _Library:
    """What every track gets from a catalog. What doesn't depend on the catalog
    is built once, as each round of ``_place`` asks again."""

    def __init__(
        self,
        catalog: Catalog,
        datasets: list[HitlistData],
        live: Mapping[str, LiveChart],
        tracks: list[Track],
        entries: list[Entry],
        refused: dict[Name, set[Raw]],
        unsettled: dict[Name, set[Raw]],
        variants: str,
        log: logging.Logger,
        report: BindReport | None,
    ):
        self.live = live
        self._raw = SongLookupIndex.from_datasets(datasets, log)
        self.variants = variants
        # Sorted, so that a loss is told of the same track each time.
        self.names = dict.fromkeys(sorted((t.artist, t.title) for t in tracks))
        # A refusal holds for the name, also when its track is gone for now.
        answered = [(entry.artist, entry.title) for entry in entries]
        self.refused = {
            name: refused[key]
            for name in dict.fromkeys([*self.names, *answered])
            if (key := Alias(*name).key()) in refused
        }
        self._unsettled = unsettled
        self._cited: dict[Position, set[Raw]] = {}
        axes_of: dict[str, list[str]] = {}
        for chart, data in live.items():
            for sid, places in data.placements.items():
                for axes, at in places:
                    axes_of[chart] = list(axes)
                    where = (chart, _edition(axes), at)
                    self._cited.setdefault(where, set()).add((chart, sid))
        # Per track, not per name: the tags of two copies may differ.
        self._tags: dict[Name, list[list[set[Position]]]] = {}
        for track in tracks:
            tag = [
                {
                    (chart, _edition(dict(zip(axes, values, strict=True))), at)
                    for values, at in tagged
                }
                for chart, tagged in track.tagged.items()
                if (axes := axes_of.get(chart)) is not None
            ]
            if tag:
                self._tags.setdefault((track.artist, track.title), []).append(tag)
        self._placements = placements_by_song(datasets)
        self._raw_names = {
            (chart, sid): (song.artist, song.title)
            for chart, data in live.items()
            for sid, song in data.songs.items()
        }
        # A lookup gives placements, not the raw songs they are of.
        self._raw_of = {
            id(p): raw for raw, held in self._placements.items() for p in held
        }
        for chart, data in live.items():
            for key in data.by_key:
                for sid, held in self._raw.songs_for(key).get(chart, {}).items():
                    self._raw_of.update((id(p), (chart, sid)) for p in held)
        if report is None:
            report = bind_links(catalog, datasets, log)
        # Catalogs share their links, and a link made here is always bound.
        self._states = {id(state.link): state for state in report.all()}
        self._last: tuple[Catalog, CatalogIndex, dict[Name, _Held]] | None = None

    def dangling(self, link: Link) -> bool:
        state = self._states.get(id(link))
        return state is not None and state.state == "dangling"

    def resolved(self, catalog: Catalog) -> tuple[CatalogIndex, dict[Name, _Held]]:
        """An index over ``catalog``, and what each track gets from it."""
        if self._last is None or self._last[0] is not catalog:
            report = BindReport(
                {
                    sid: [
                        self._states.get(id(link)) or LinkState(sid, link, "bound")
                        for link in song.links
                    ]
                    for sid, song in catalog.songs.items()
                }
            )
            index = CatalogIndex(
                self._raw, catalog, self._placements, self._raw_names, report
            )
            names = self.names | self.refused
            held = {name: self._held(index, *name) for name in names}
            self._last = (catalog, index, held)
        return self._last[1:]

    def drops(self, name: Name, before: _Held, after: _Held, chosen: set[Raw]) -> bool:
        """Whether ``chartsgen`` would newly drop a position that a tag of this
        name holds: it replaces a chart it finds, and leaves the others alone.
        What the track's own answers refused, or chose otherwise by placing the
        ``chosen`` songs, is no loss."""
        if before.positions == after.positions:
            return False
        refused = self.refused.get(name, set())
        unsettled = self._unsettled.get(Alias(*name).key(), set())
        for charts in self._tags.get(name, ()):  # one track's
            own = any(self._cited.get(at, set()) & chosen for at in chain(*charts))
            for tag in charts:
                gone = _overwritten(tag, after) - _overwritten(tag, before)
                named = {at for at in tag if at in self._cited}
                settled = {
                    at
                    for at in named
                    if self._cited[at] & chosen
                    or (self._cited[at] & refused and not self._cited[at] & unsettled)
                }
                # A position without a song goes with the rest of its chart, or
                # with the track's answer where the whole chart names none.
                whole = settled == named if named else own
                if gone - settled and not whole:
                    return True
        return False

    def ties(self, catalog: Catalog) -> Iterable[list[tuple]]:
        """What a lookup may go through from one to the other: the titles of a
        track, and the names a catalog song is known by."""

        def nodes(names: Iterable[Alias]) -> list[tuple]:
            return [("name", *key) for key in (n.key() for n in names) if all(key)]

        for name in self.names | self.refused:
            yield nodes(_titles(name, self))
        for sid, song in catalog.songs.items():
            links = [(link.artist, link.title) for link in song.links]
            raws = [self._raw_names.get((ln.chart, ln.song)) for ln in song.links]
            names = [(song.artist, song.title), *links, *filter(None, raws)]
            known = [*song.aliases, *(Alias(*name) for name in names)]
            # Itself too: a raw song's name may match nothing.
            yield [("song", sid), *nodes(known)]

    def _held(self, index: CatalogIndex, artist: str, title: str) -> _Held:
        out = _Held(set(), set())
        found = resolve(index, artist, title, self.variants).placements
        for chart, placements in found.items():
            if placements:
                kept, _ = one_per_edition(sorted(placements[0].axes), placements)
                out.positions.update(
                    (chart, _edition(p.axes), p.position) for p in kept
                )
                out.raws.update(self._raw_of[id(p)] for p in placements)
        return out


def _edition(axes: dict[str, int]) -> tuple[tuple[str, int], ...]:
    return tuple(sorted(axes.items()))


def _overwritten(tag: set[Position], held: _Held) -> set[Position]:
    """The positions of one chart's tag that ``chartsgen`` would drop."""
    ((chart, *_), *_) = tag
    found = {at for at in held.positions if at[0] == chart}
    return tag - found if found else set()


def _place(
    catalog: Catalog,
    requests: list[_Request],
    library: _Library,
    today: dict[Name, _Held],
    by_rule: bool,
    before: dict[Name, _Held] | None = None,
) -> Catalog:
    """``catalog`` with the requests that no track loses by and no answer rules
    out. The others get their reason to wait."""
    if before is None:
        before = library.resolved(catalog)[1]
    # Each round withdraws a request, so this ends.
    while True:
        groups = _groups(catalog, requests, library, by_rule)
        proposed, changed = _build(catalog, groups, library)
        if not changed:
            return catalog
        if withdrawn := _ruled_out(today, proposed, changed, library):
            for request in withdrawn:
                request.wait(_REFUSED)
        elif costly := _costly(before, proposed, changed, library, by_rule):
            for request, loser in costly.items():
                request.wait(_LOSES, loser=loser)
        else:
            return proposed


def _retry(
    catalog: Catalog,
    requests: list[_Request],
    library: _Library,
    today: dict[Name, _Held],
) -> Catalog:
    """``catalog`` with the waiting answers that only a neighbour's conflict held
    up: those that fit by themselves and beside each other one that does. Tracks
    are compared with ``catalog``, so no answer may take away history that
    another has just been given."""
    before = library.resolved(catalog)[1]
    copies = {replace(r, reason=None, merge=[]): r for r in requests if r.reason}
    touching = _Touching(catalog, library)
    meeting = _together(list(copies), touching, library.ties(catalog))
    where = {r: n for n, some in enumerate(meeting) for r in some}

    def outcomes(trials: list[tuple[_Request, ...]]) -> dict[tuple, _Request]:
        """Each trial with each of its requests -> what became of that request.
        Trials that no track could bring together are made at once."""
        lanes: dict[int, list[tuple[_Request, ...]]] = {}
        for trial in trials:
            lanes.setdefault(where[trial[0]], []).append(trial)
        found = {}
        for batch in zip_longest(*lanes.values(), fillvalue=()):
            tried = {(trial, r): replace(r) for trial in batch for r in trial}
            _place(catalog, list(tried.values()), library, today, False, before)
            found |= tried
        return found

    for (_, request), copy in (alone := outcomes([(r,) for r in copies])).items():
        if copy.reason:
            copies[request].wait(copy.reason, copy.merge, copy.loser)
    near = [
        [r for r in some if not alone[(r,), r].reason]
        for some in _together(list(copies), touching)
    ]
    beside = outcomes([pair for some in near for pair in combinations(some, 2)])
    clashing = {request for (_, request), copy in beside.items() if copy.reason}
    again = [r for r in chain(*near) if r not in clashing]
    catalog = _place(catalog, again, library, today, False, before)
    for request in again:
        if request.reason is None:
            copies[request].reason, copies[request].song = None, request.song
    return catalog


class _Touching:
    """Which catalog songs the requests belong to, and what stands in the way."""

    def __init__(self, catalog: Catalog, library: _Library):
        self._catalog = catalog
        self._live = library.live
        self._owners: dict[tuple, set[str]] = {}
        # A dangling link keeps its raw id from others, its chart from its song.
        self._held: set[Raw] = set()
        self._unbound: dict[str, set[str]] = {}
        for sid, song in catalog.songs.items():
            for alias in song.aliases:
                self._owners.setdefault(("name", *alias.key()), set()).add(sid)
            for link in song.links:
                raw = (link.chart, link.song)
                if library.dangling(link):
                    self._held.add(raw)
                    self._unbound.setdefault(sid, set()).add(link.chart)
                    continue
                key = self._live[link.chart].name_key(link.song)
                self._owners.setdefault(("raw", *raw), set()).add(sid)
                self._owners.setdefault(("name", *key), set()).add(sid)

    def own(self, request: _Request) -> list[tuple]:
        """The names and raw songs a request is itself about."""
        keys = [alias.key() for alias in request.names()]
        nodes = [("name", *key) for key in keys if all(key)]
        return nodes + [("raw", *raw) for raw in request.raws]

    def all(self, request: _Request) -> list[tuple]:
        """Those, and the names of its raw songs."""
        keys = [self._live[chart].name_key(sid) for chart, sid in request.raws]
        return self.own(request) + [("name", *key) for key in keys if all(key)]

    def songs(self, nodes: Iterable[tuple]) -> list[str]:
        found = {sid for node in nodes for sid in self._owners.get(node, ())}
        return sorted(found, key=_id_sort_key)

    def target(self, requests: list[_Request]) -> str | None:
        """The catalog song the requests belong to, if they reach just one."""
        songs = self.songs(node for r in requests for node in self.all(r))
        return songs[0] if len(songs) == 1 else None

    def obstacle(
        self, requests: list[_Request], vouched: set[frozenset[Raw]]
    ) -> tuple[str, list[_Request]] | None:
        """Why the requests can't go to one catalog song, and which of them are
        in the way. ``vouched`` has the pairs of raw songs of one chart that an
        answer lists together."""
        reaching = {r: self.songs(self.all(r)) for r in requests}
        songs = {sid for found in reaching.values() for sid in found}
        if len(songs) > 1:
            return _JOINS, [r for r in requests if reaching[r]]
        unbound = {chart for sid in songs for chart in self._unbound.get(sid, ())}
        raws = {raw for r in requests for raw in r.raws}
        if stuck := {raw for raw in raws if raw in self._held or raw[0] in unbound}:
            return _BROKEN, _holding(requests, stuck)
        linked = {
            (link.chart, link.song)
            for sid in songs
            for link in self._catalog.songs[sid].links
        }
        apart = {
            raw
            for pair in _pairs(raws | linked)
            if pair not in vouched
            for raw in pair - linked
        }
        return (_JOINS, _holding(requests, apart)) if apart else None


def _holding(requests: list[_Request], raws: set[Raw]) -> list[_Request]:
    return [request for request in requests if raws & set(request.raws)]


def _pairs(raws: Iterable[Raw]) -> set[frozenset[Raw]]:
    """Every two of the raw songs that are in one chart."""
    return {
        frozenset(two) for two in combinations(set(raws), 2) if two[0][0] == two[1][0]
    }


def _groups(
    catalog: Catalog, requests: list[_Request], library: _Library, by_rule: bool
) -> list[_Group]:
    """The requests that don't wait yet, by the catalog song they belong to.
    Those that can't be placed get their reason here."""
    touching = _Touching(catalog, library)
    if by_rule:
        groups = []
        for together in _together(requests, touching):
            target = touching.target(together)
            obstacle = touching.obstacle(together, set())
            if obstacle is None and _two_of_a_chart(catalog, target):
                obstacle = _JOINS, together
            if obstacle is None:
                groups.append(_Group(together, target))
            else:
                # One bad tag may be behind it, and nothing says which.
                for request in together:
                    request.wait(obstacle[0])
        return groups
    # An answer may bring two songs together only by listing both. What can't
    # be placed is taken out first by itself and then where answers meet, so
    # that it doesn't hold up the rest or vouch for it.
    while True:
        waiting = [request for request in requests if request.reason is None]
        vouched = {pair for request in waiting for pair in _pairs(request.raws)}
        together = _together(waiting, touching)
        for tried in ([[request] for request in waiting], together):
            obstacles = [touching.obstacle(some, vouched) for some in tried]
            if any(obstacles):
                break
        else:
            return [_Group(some, touching.target(some)) for some in together]
        for reason, culprits in filter(None, obstacles):
            for request in culprits:
                songs = touching.songs(touching.own(request))
                joining = reason == _JOINS and len(songs) > 1
                request.wait(reason, [f"@{sid}" for sid in songs] if joining else ())


def _together(
    requests: list[_Request], touching: _Touching, ties: Iterable[list[tuple]] = ()
) -> list[list[_Request]]:
    """The requests that don't wait yet, split into those that share a raw
    song, a name or a catalog song, directly or through others. ``ties`` are
    more of those that belong together."""
    parent: dict[tuple, tuple] = {}

    def root(node: tuple) -> tuple:
        while (up := parent.setdefault(node, node)) != node:
            parent[node] = node = parent[up]
        return node

    requests = [request for request in requests if request.reason is None]
    for n, request in enumerate(requests):
        nodes = touching.all(request)
        for node in [*nodes, *(("song", sid) for sid in touching.songs(nodes))]:
            parent[root(node)] = root(("request", n))
    for nodes in ties:
        for node in nodes[1:]:
            parent[root(node)] = root(nodes[0])
    members: dict[tuple, list[_Request]] = {}
    for n, request in enumerate(requests):
        members.setdefault(root(("request", n)), []).append(request)
    return list(members.values())


def _two_of_a_chart(catalog: Catalog, sid: str | None) -> bool:
    links = catalog.songs[sid].links if sid is not None else ()
    return bool(_pairs((link.chart, link.song) for link in links))


def _build(
    catalog: Catalog, groups: list[_Group], library: _Library
) -> tuple[Catalog, dict[str, _Group]]:
    """The catalog with the groups' links and aliases, and the group of each
    song that changed. All at once: a catalog checks itself when it is made."""
    songs = dict(catalog.songs)
    changed: dict[str, _Group] = {}
    next_id = catalog.next_id
    for group in groups:
        old = catalog.songs[group.target] if group.target is not None else None
        links = list(old.links) if old else []
        aliases = list(old.aliases) if old else []
        linked = {(link.chart, link.song) for link in links}
        for raw in (raw for request in group.requests for raw in request.raws):
            if raw not in linked:
                linked.add(raw)
                links.append(library.live[raw[0]].link(raw[1]))
        known = {alias.key() for alias in aliases}
        for request in group.requests:
            for alias in _aliases(request, linked, library.live):
                if alias.key() not in known:
                    known.add(alias.key())
                    aliases.append(alias)
        if old is None:
            sid, next_id = str(next_id), next_id + 1
            new = CatalogSong(sid, links[0].artist, links[0].title, aliases, links)
        else:
            sid = old.id
            new = replace(old, aliases=aliases, links=links)
        for request in group.requests:
            request.song = sid
        if new != old:
            songs[sid] = new
            changed[sid] = group
    return Catalog(songs, catalog.source, next_id), changed


def _aliases(
    request: _Request, linked: set[Raw], live: Mapping[str, LiveChart]
) -> Iterable[Alias]:
    """The track's name without its same-recording suffixes, so that other
    editions match too. A longer title is tried first, so one that names some
    other raw song of the same chart has to be an alias as well."""
    *longer, short = request.names()
    yield short
    charts = {chart for chart, _ in request.raws}
    for alias in longer:
        named = {
            (chart, sid)
            for chart, data in live.items()
            for sid in data.by_key.get(alias.key(), ())
        }
        if charts & {chart for chart, _ in named} and not named & linked:
            yield alias


def _ruled_out(
    today: dict[Name, _Held],
    proposed: Catalog,
    changed: dict[str, _Group],
    library: _Library,
) -> list[_Request]:
    """The requests that give a track name a song it was refused. One that it
    gets today already is no news."""
    index, after = library.resolved(proposed)
    withdrawn: list[_Request] = []
    for name, refused in library.refused.items():
        gained = (after[name].raws - today[name].raws) & refused
        if not gained:
            continue
        titles = _titles(name, library)
        group = _blamed(titles, index, proposed, changed)
        # What gives the track its name is enough, where there is such a thing:
        # the song itself may be right for the others.
        keys = {alias.key() for alias in titles}
        naming = [r for r in group if keys & {alias.key() for alias in r.names()}]
        withdrawn += naming or group
    return withdrawn


def _costly(
    before: dict[Name, _Held],
    proposed: Catalog,
    changed: dict[str, _Group],
    library: _Library,
    by_rule: bool,
) -> dict[_Request, str]:
    """The requests on a catalog song that costs a track a song or a position
    it had before, or its tag one at the next ``chartsgen``; each with a track
    that would lose."""
    index, after = library.resolved(proposed)
    # An answer may give its own track another song, in the charts it is about.
    answered: dict[Name, set[Raw]] = {}
    if not by_rule:
        for group in changed.values():
            for request in group.requests:
                answered.setdefault(_key(request.entry), set()).update(request.raws)
    withdrawn: dict[_Request, str] = {}
    for name in library.names:
        chosen = answered.get(Alias(*name).key(), set())
        own = {chart for chart, _ in chosen}
        lost = [
            *(before[name].raws - after[name].raws),
            *(before[name].positions - after[name].positions),
        ]
        if any(at[0] not in own for at in lost) or library.drops(
            name, before[name], after[name], chosen
        ):
            for request in _blamed(_titles(name, library), index, proposed, changed):
                withdrawn.setdefault(request, " - ".join(name))
    return withdrawn


def _titles(name: Name, library: _Library) -> list[Alias]:
    """The names a track is looked up by."""
    artist, title = name
    titles = [title, *shorter_titles(title, library.variants)]
    return [Alias(artist, known) for known in titles]


def _blamed(
    titles: list[Alias],
    index: CatalogIndex,
    proposed: Catalog,
    changed: dict[str, _Group],
) -> list[_Request]:
    """The requests behind what a track gains or loses: those on the changed
    catalog songs its titles resolve to. Else its own song or raw song is the
    same, and what changed is a raw song of a name it goes by: linked by a
    catalog song, that one is no longer found by its name."""
    found = {index.lookup(alias.artist, alias.title).catalog_song for alias in titles}
    songs = found & changed.keys()
    if not songs:
        keys = {alias.key() for alias in titles}
        for sid in found - {None}:
            song = proposed.songs[sid]
            keys.add(Alias(song.artist, song.title).key())
            # Its aliases need no look: a raw song of that name is its own.
            keys.update(link.key() for link in song.links)
        songs = {
            sid
            for sid in changed
            if any(link.key() in keys for link in proposed.songs[sid].links)
        }
    # A track's lookups depend on nothing else, so there is always one to blame.
    # Were that wrong, no placement is better than a loss.
    return [
        request
        for sid, group in changed.items()
        if sid in songs or not songs
        for request in group.requests
    ]
