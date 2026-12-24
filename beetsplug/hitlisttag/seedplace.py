"""Turning the review file's entries into a proposed song catalog.

The songs an entry stands for become links of one catalog song, and the
track's name an alias. Answers are placed first, then what the rule calls
clear. Entries that share a raw song or a name go to the same catalog song,
so the order of the library never matters. A placement that would cost any
track of the library a position is withdrawn.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace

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
from .seedfile import Entry, _holders, _name_key, _order, _placed, rebind
from .variants import resolve, shorter_titles

_JOINS = "joins separate songs"
_LOSES = "another track would lose history"
_GONE = "a song it shows can't be found today"
_CONTRADICTS = "it has two different answers"
_BROKEN = "a catalog link needs re-linking first"
_NAMELESS = "its name matches nothing"

Raw = tuple[str, str]  # (chart, raw id)
Name = tuple[str, str]  # (artist, title), as spelled or as match keys
# (chart, the edition's axis values, position)
Held = tuple[str, tuple[tuple[str, int], ...], int]


@dataclass
class Placement:
    artist: str
    title: str
    song: str  # the "@id" of the catalog song
    raws: list[Raw]
    by_answer: bool


@dataclass
class Waiting:
    artist: str
    title: str
    reason: str
    merge: list[str]  # the "@id"s to join first, or empty


@dataclass
class Proposal:
    """Both lists are in the review file's order. ``waiting`` holds every entry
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
    song: str | None = None

    def names(self) -> list[Alias]:
        return [Alias(self.entry.artist, title) for title in self.titles]


@dataclass(eq=False)
class _Group:
    """Requests that belong to one catalog song: ``target``, or a new one."""

    requests: list[_Request]
    target: str | None

    def wait(self, reason: str, merge: Iterable[str] = ()) -> None:
        for request in self.requests:
            request.reason, request.merge = reason, list(merge)


def propose(
    catalog: Catalog,
    datasets: list[HitlistData],
    entries: list[Entry],
    tracks: list[Track],
    variants: str,
    log: logging.Logger,
) -> Proposal:
    """The catalog with every entry placed that can be. ``tracks`` is the whole
    library, tagged or not; ``catalog``'s links are bound to the live data."""
    entries = sorted(entries, key=_order)
    live = live_charts(datasets)
    holders = _holders(catalog, live)
    todays = [rebind(entry, live) for entry in entries]
    contradicting = _contradicting(entries, todays)
    results: list[Placement | Waiting | _Request] = []
    for n, (entry, ids) in enumerate(zip(entries, todays, strict=True)):
        # The file's mark may be older than the catalog, so it is not trusted.
        held = _placed(entry, *holders, catalog, live)
        if held is not None and entry.placed is not None:
            continue
        if n in contradicting:
            results.append(_waiting(entry, _CONTRADICTS))
        elif entry.answer is False:
            continue
        elif entry.answer is None and entry.reason != "clear":
            results.append(_waiting(entry, entry.reason))
        elif ids is None:
            if held is None:
                results.append(_waiting(entry, _GONE))
            else:
                results.append(_placement(entry, held, _recorded(entry)))
        else:
            titles = [entry.title]
            if variants != "strict":
                titles += shorter_titles(entry.title, "recording")
            request = _Request(entry, _chosen(entry, ids), titles)
            if held is not None and _reaches(
                request, held[1:], catalog, live, holders[1]
            ):
                results.append(_placement(entry, held, request.raws))
                continue
            if not all(request.names()[-1].key()):
                request.reason = _NAMELESS
            results.append(request)

    requests = [r for r in results if isinstance(r, _Request) and r.reason is None]
    if requests:
        library = _Library(catalog, datasets, live, tracks, variants, log)
        for by_rule in (False, True):
            catalog = _place(
                catalog,
                [r for r in requests if (r.entry.answer is None) == by_rule],
                library,
                by_rule,
            )
    placed: list[Placement] = []
    waiting: list[Waiting] = []
    for result in results:
        if isinstance(result, _Request):
            if result.reason is None:
                result = _placement(result.entry, f"@{result.song}", result.raws)
            else:
                result = _waiting(result.entry, result.reason, result.merge)
        (placed if isinstance(result, Placement) else waiting).append(result)
    return Proposal(catalog, placed, waiting)


def _reaches(
    request: _Request,
    sid: str,
    catalog: Catalog,
    live: Mapping[str, LiveChart],
    named: dict[Name, set[str]],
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
    return Placement(entry.artist, entry.title, song, raws, entry.answer is not None)


def _waiting(entry: Entry, reason: str, merge: Iterable[str] = ()) -> Waiting:
    return Waiting(entry.artist, entry.title, reason, list(merge))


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
        asked.setdefault((_name_key(entry), shown), {})[n] = frozenset(said)
    return {n for said in asked.values() if len(set(said.values())) > 1 for n in said}


class _Library:
    """What every track gets from a catalog. What doesn't depend on the catalog
    is built once, as each round of ``_place`` asks again."""

    def __init__(
        self,
        catalog: Catalog,
        datasets: list[HitlistData],
        live: Mapping[str, LiveChart],
        tracks: list[Track],
        variants: str,
        log: logging.Logger,
    ):
        self.live = live
        self._raw = SongLookupIndex.from_datasets(datasets, log)
        self.variants = variants
        self._names = dict.fromkeys((track.artist, track.title) for track in tracks)
        self._placements = placements_by_song(datasets)
        self._raw_names = {
            (chart, sid): (song.artist, song.title)
            for chart, data in live.items()
            for sid, song in data.songs.items()
        }
        # Catalogs share their links, and a link made here is always bound.
        self._states = {
            id(state.link): state for state in bind_links(catalog, datasets, log).all()
        }
        self._last: tuple[Catalog, CatalogIndex, dict[Name, set[Held]]] | None = None

    def dangling(self, link: Link) -> bool:
        state = self._states.get(id(link))
        return state is not None and state.state == "dangling"

    def resolved(self, catalog: Catalog) -> tuple[CatalogIndex, dict[Name, set[Held]]]:
        """An index over ``catalog``, and the positions each track gets."""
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
            held = {name: self._held(index, *name) for name in self._names}
            self._last = (catalog, index, held)
        return self._last[1:]

    def _held(self, index: CatalogIndex, artist: str, title: str) -> set[Held]:
        """The positions ``chartsgen`` would write."""
        out: set[Held] = set()
        found = resolve(index, artist, title, self.variants).placements
        for chart, placements in found.items():
            if placements:
                kept, _ = one_per_edition(sorted(placements[0].axes), placements)
                out.update((chart, _edition(p.axes), p.position) for p in kept)
        return out

    def positions(self, song: CatalogSong) -> set[Held]:
        """Every position of the raw songs a catalog song links."""
        return {
            (link.chart, _edition(p.axes), p.position)
            for link in song.links
            for p in self._placements.get((link.chart, link.song), ())
        }


def _edition(axes: dict[str, int]) -> tuple[tuple[str, int], ...]:
    return tuple(sorted(axes.items()))


def _place(
    catalog: Catalog, requests: list[_Request], library: _Library, by_rule: bool
) -> Catalog:
    """``catalog`` with the requests that no track loses by. The others get
    their reason to wait."""
    groups = _groups(catalog, requests, library, by_rule)
    if not groups:
        return catalog
    before = library.resolved(catalog)[1]
    # Each round withdraws a group, so this ends.
    while True:
        proposed, changed = _build(catalog, groups, library)
        if not changed:
            return catalog
        withdrawn = _costly(before, proposed, changed, library, by_rule)
        if not withdrawn:
            return proposed
        for group in withdrawn:
            group.wait(_LOSES)
        groups = [group for group in groups if group not in withdrawn]


def _groups(
    catalog: Catalog, requests: list[_Request], library: _Library, by_rule: bool
) -> list[_Group]:
    """The requests by the catalog song they belong to, without those that
    can't be placed: they get their reason here."""
    owners: dict[tuple, set[str]] = {}
    # A dangling link keeps its raw id from others and its chart from its song.
    held: set[Raw] = set()
    unbound: dict[str | None, set[str]] = {}
    for sid, song in catalog.songs.items():
        for alias in song.aliases:
            owners.setdefault(("name", *alias.key()), set()).add(sid)
        for link in song.links:
            raw = (link.chart, link.song)
            if library.dangling(link):
                held.add(raw)
                unbound.setdefault(sid, set()).add(link.chart)
                continue
            owners.setdefault(("raw", *raw), set()).add(sid)
            key = library.live[link.chart].name_key(link.song)
            owners.setdefault(("name", *key), set()).add(sid)

    parent: dict[tuple, tuple] = {}

    def root(node: tuple) -> tuple:
        while (up := parent.setdefault(node, node)) != node:
            parent[node] = node = parent[up]
        return node

    for n, request in enumerate(requests):
        keys = [alias.key() for alias in request.names()]
        keys += [library.live[chart].name_key(sid) for chart, sid in request.raws]
        nodes = [("name", *key) for key in keys if all(key)]
        nodes += [("raw", *raw) for raw in request.raws]
        nodes += [("song", sid) for node in nodes for sid in owners.get(node, ())]
        for node in nodes:
            parent[root(node)] = root(("request", n))

    members: dict[tuple, list[_Request]] = {}
    for n, request in enumerate(requests):
        members.setdefault(root(("request", n)), []).append(request)
    touched: dict[tuple, list[str]] = {}
    for sid in sorted(catalog.songs, key=_id_sort_key):
        if ("song", sid) in parent:
            touched.setdefault(root(("song", sid)), []).append(sid)

    groups = []
    for top, together in members.items():
        songs = touched.get(top, [])
        group = _Group(together, songs[0] if songs else None)
        raws = {raw for request in together for raw in request.raws}
        charts = {chart for chart, _ in raws}
        if len(songs) > 1:
            # A merge is only worth proposing where someone vouched for it.
            group.wait(_JOINS, () if by_rule else [f"@{sid}" for sid in songs])
        elif raws & held or charts & unbound.get(group.target, set()):
            group.wait(_BROKEN)
        elif by_rule and _two_of_a_chart(catalog, group.target, raws):
            group.wait(_JOINS)
        else:
            groups.append(group)
    return groups


def _two_of_a_chart(catalog: Catalog, target: str | None, raws: set[Raw]) -> bool:
    links = catalog.songs[target].links if target is not None else ()
    raws = raws | {(link.chart, link.song) for link in links}
    return len({chart for chart, _ in raws}) < len(raws)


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


def _costly(
    before: dict[Name, set[Held]],
    proposed: Catalog,
    changed: dict[str, _Group],
    library: _Library,
    by_rule: bool,
) -> list[_Group]:
    """The groups that cost a track a position it had before."""
    index, after = library.resolved(proposed)
    # An answer may give its own track another song, in the charts it is about.
    answered: dict[Name, set[str]] = {}
    if not by_rule:
        for group in changed.values():
            for request in group.requests:
                charts = answered.setdefault(_name_key(request.entry), set())
                charts.update(chart for chart, _ in request.raws)
    losses: dict[Name, set[Held]] = {}
    for name, held in before.items():
        if lost := held - after[name]:
            own = answered.get(Alias(*name).key(), ())
            if lost := {at for at in lost if at[0] not in own}:
                losses[name] = lost
    if not losses:
        return []
    holders: dict[Held, set[str]] = {}
    for sid in changed:
        for at in library.positions(proposed.songs[sid]):
            holders.setdefault(at, set()).add(sid)
    blamed: set[str] = set()
    for (artist, title), lost in losses.items():
        songs = {
            index.lookup(artist, known).catalog_song
            for known in (title, *shorter_titles(title, library.variants))
        }
        songs.update(sid for at in lost for sid in holders.get(at, ()))
        if not songs & changed.keys():
            return list(changed.values())  # rather none than a loss
        blamed |= songs & changed.keys()
    return [group for sid, group in changed.items() if sid in blamed]
