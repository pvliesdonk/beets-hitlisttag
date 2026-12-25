import json
import logging
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import confuse
from beets import config, library, ui
from beets import logging as beets_logging
from beets.dbcore import Results, types
from beets.dbcore.query import SQLiteType
from beets.importer import ImportSession, ImportTask
from beets.library import Item, Library
from beets.plugins import BeetsPlugin
from beets.ui import CommonOptionsParser, Subcommand
from beets.util import syspath
from mediafile import MediaFile, UnreadableFileError

from . import curate
from .acquire import acquire_chart
from .catalog import (
    BindReport,
    Catalog,
    CatalogError,
    CatalogIndex,
    LinkState,
    LiveChart,
    bind_links,
    catalog_path,
    check_catalog,
    live_charts,
    placements_by_song,
    read_catalog,
    stray_catalog_files,
    write_catalog_file,
)
from .charts import (
    Chart,
    ChartList,
    ChartsParseException,
    _collapse_range,
    charts_field,
)
from .curate import CurationError
from .dataset import DatasetError, HitlistData, read_dataset
from .generate import RunReport, build_chart, merge_charts, one_per_edition
from .ingest import DiscoveryError, discover_ingestors
from .lookup import SongLookupIndex, match_key
from .seed import Scan, Track, scan, tag_positions
from .seedfile import (
    Entry,
    SeedFileError,
    placed_songs,
    read_entries,
    rebind,
    update,
    write_entries,
)
from .seedplace import Leftover, Placement, Waiting, leftovers, propose
from .variants import VARIANTS, resolve

log = beets_logging.getLogger("beets.hitlisttag")

# Shipped hitlist definitions: name -> list of axis names. Used as the
# default for the `hitlists` config key. A present key replaces these
# defaults (it does not merge); the resolved definitions at runtime come
# from `HitlistTag.hitlists`, which reads that config key.
DEFAULT_HITLISTS = {
    "top2000": ["year"],
    "top100": ["year"],
    "top40": ["year", "week"],
    "zwaarstelijst": ["year"],
    "kerst": ["year"],
}

FIELDS = ["", "score", "highest", "when"]


def _same_charts(raw: str, charts: ChartList) -> bool:
    """True when a file's raw CHARTS tag holds the same data as ``charts``.

    Formatting and key order don't count; value types do (``1``, ``1.0`` and
    ``true`` differ), which plain ``==`` on parsed JSON would not see.
    """

    def canonical(text: str) -> str:
        return json.dumps(json.loads(text), sort_keys=True)

    try:
        return canonical(raw) == canonical(charts.to_json_string())
    except ValueError:
        return False


def _listed(positions: list[int]) -> str:
    """Positions as collapsed ranges for the missing-report, or "none"."""
    return _collapse_range(positions) or "none"


@dataclass
class _Seeding:
    """What one run of seeding proposes."""

    found: Scan  # with the catalog as it was
    catalog: Catalog
    entries: list[Entry]  # marked as if ``catalog`` were written
    settling: list[Entry]  # open ones that go once ``catalog`` is written
    placed: list[Placement]
    waiting: list[Waiting]
    settled: bool  # another run would find nothing more to place


_SEED_ROUNDS = 10


def _propose_seeding(
    catalog: Catalog,
    datasets: list[HitlistData],
    live: dict[str, LiveChart],
    report: BindReport,
    entries: list[Entry],
    tracks: list[Track],
    hitlists: dict[str, list[str]],
    variants: str,
    log: logging.Logger,
) -> _Seeding:
    """Scan and place until the catalog stops changing: what one round places
    can free something another one had to leave."""
    raw = SongLookupIndex.from_datasets(datasets, log)
    # Placing builds the same index again; its warnings have been given.
    quiet = logging.Logger("quiet")
    quiet.disabled = True
    placements = placements_by_song(datasets)
    names = {
        (chart, sid): (song.artist, song.title)
        for chart, data in live.items()
        for sid, song in data.songs.items()
    }
    states = {id(state.link): state for state in report.all()}
    first: Scan | None = None
    asked: list[Entry] = []
    entries = _marked_by(entries, catalog, live)
    # By entry: a later round may have to place one again.
    placed: dict[tuple, Placement] = {}
    for _ in range(_SEED_ROUNDS):
        # Links added by an earlier round are bound; the others stay as they were.
        bound = BindReport(
            {
                sid: [
                    states.get(id(link)) or LinkState(sid, link, "bound")
                    for link in song.links
                ]
                for sid, song in catalog.songs.items()
            }
        )
        index = CatalogIndex(raw, catalog, placements, names, bound)
        found = scan(tracks, live, index, hitlists, variants)
        if first is None:
            # A run that stopped before it marked the file left these.
            entries = _mark_open(entries, catalog, live, index, variants)
        before = entries
        entries = update(entries, found.candidates, catalog, live)
        # Kept for its note alone: no track asks for it now.
        idle = {id(e) for e in before if _is_open(e)} & {id(e) for e in entries}
        noted = [e for e in entries if id(e) in idle]
        entries = _mark_open(
            [e for e in entries if id(e) not in idle], catalog, live, index, variants
        )
        noted = _mark_open(noted, catalog, live, index, variants)
        asking = entries + [e for e in noted if not _is_open(e)]
        entries = entries + noted
        if first is None:
            first = found
            asked = [e for e in entries if _is_open(e)]
        proposal = propose(catalog, datasets, asking, tracks, variants, quiet, report)
        for one in proposal.placed:
            one.entry.placed = one.song  # keeps the entry in the next round
            key = (one.artist, one.title, str(sorted(one.entry.charts.items())))
            placed[key] = one
        settled = proposal.catalog.songs == catalog.songs
        catalog = proposal.catalog
        if settled:
            break
    for one in proposal.waiting:
        if one.entry.answer is None:  # else it keeps saying why it was asked
            one.entry.reason = one.reason
    shown = set().union(*map(_songs_shown, entries))
    settling = [replace(e, placed=None) for e in asked if _songs_shown(e) - shown]
    return _Seeding(
        first,
        catalog,
        entries,
        settling,
        list(placed.values()),
        proposal.waiting,
        settled,
    )


def _songs_shown(entry: Entry) -> set[tuple[str, ...]]:
    """Each raw song an entry asks about, with the track's name."""
    name = (match_key(entry.artist), match_key(entry.title))
    return {
        (*name, chart, raw) for chart, songs in entry.charts.items() for raw, _ in songs
    }


def _is_open(entry: Entry) -> bool:
    return entry.answer is None and entry.placed is None


def _mark_open(
    entries: list[Entry],
    catalog: Catalog,
    live: dict[str, LiveChart],
    index: CatalogIndex,
    variants: str,
) -> list[Entry]:
    """The entries, with a mark on the open ones that ``catalog`` carries out
    already: it links their songs, and their track gets those."""
    songs = iter(placed_songs([e for e in entries if _is_open(e)], catalog, live))

    def gets(entry: Entry) -> bool:
        found = resolve(index, entry.artist, entry.title, variants).placements
        todays = rebind(entry, live)  # None too where a chart has no data
        return todays is not None and all(
            at in [(p.axes, p.position) for p in found.get(chart, [])]
            for chart, raws in todays.items()
            for raw in raws
            for at in live[chart].placements[raw]
        )

    out = []
    for entry in entries:
        song = next(songs) if _is_open(entry) else None
        out.append(replace(entry, placed=song) if song and gets(entry) else entry)
    return out


def _marked_by(
    entries: list[Entry], catalog: Catalog, live: dict[str, LiveChart]
) -> list[Entry]:
    """The entries, with only the marks that ``catalog`` bears out."""
    songs = iter(placed_songs([e for e in entries if e.placed], catalog, live))
    return [replace(e, placed=next(songs)) if e.placed else e for e in entries]


def _seed_lines(
    seeding: _Seeding,
    left: list[Leftover],
    catalog: Catalog,
    unreadable: list[str],
    file: Path,
) -> list[str]:
    """The report of a seeding run: counts, and details only for problems.
    ``catalog`` is the one the commands it names would find."""

    def count(n: int, one: str, many: str) -> str:
        return f"{n:,} {one if n == 1 else many}"

    def first(commands: list[str]) -> str:
        each = "; then: ".join(f"beet chartscatalog {c}" for c in commands)
        return f"; first run: {each}"

    def same(one: Entry, other: Entry) -> bool:
        return replace(one, placed=None) == replace(other, placed=None)

    found = seeding.found
    answered = sum(one.by_answer for one in seeding.placed)
    refused = sum(entry.answer is False for entry in seeding.entries)
    refused -= sum(o.entry.answer is False for o in left)
    blocked = [one for one in seeding.waiting if one.entry.answer is not None]
    lines = [
        f"Seeding from {count(found.tagged, 'tagged track', 'tagged tracks')}:",
        f"  {count(found.matching, 'already matches', 'already match')}",
        f"  {len(seeding.placed) - answered:,} placed by rule, {answered:,} by answer",
        f"  {refused:,} answered no",
        f"  {len(seeding.waiting) - len(blocked):,} waiting for an answer in {file}",
    ]
    if blocked:
        answers = count(len(blocked), "answer", "answers")
        lines.append(f"  {answers} can't be carried out yet:")
    for one in blocked:
        line = f"    {one.artist} - {one.title}: {one.reason}"
        if one.loser:
            line += f": {one.loser}"
        commands = [c for o in left if same(o.entry, one.entry) for c in o.commands]
        if commands:
            line += first(commands)
        elif one.merge:
            new = {sid.removeprefix("@") for sid in one.merge} - catalog.songs.keys()
            when = "once the catalog is written, run" if new else "first run"
            line += f"; {when}: beet chartscatalog merge {' '.join(one.merge)}"
        lines.append(line)
    changed = [o for o in left if not any(same(o.entry, one.entry) for one in blocked)]
    if changed:
        answers = count(len(changed), "changed answer waits", "changed answers wait")
        lines.append(f"  {answers} for a change of the catalog:")
    for o in changed:
        said = (
            f"answered no, but still placed in {o.song}"
            if o.entry.answer is False
            else f"{o.song} still links what the answer leaves out"
        )
        lines.append(
            f"    {o.entry.artist} - {o.entry.title}: {said}{first(o.commands)}"
        )
    if found.no_dataset:
        charts = count(found.no_dataset.total(), "tagged chart", "tagged charts")
        each = ", ".join(
            f"{name} {n:,}" for name, n in sorted(found.no_dataset.items())
        )
        lines.append(f"  {charts} without a dataset: {each}")
    for some, one, many in (
        (
            [f"{track} [{chart}]" for track, chart in found.no_song],
            "tagged chart whose positions name no song",
            "tagged charts whose positions name no song",
        ),
        (
            found.unmatchable,
            "track whose name matches nothing",
            "tracks whose names match nothing",
        ),
        (unreadable, "tag can't be read", "tags can't be read"),
    ):
        if some:
            lines.append(f"  {count(len(some), one, many)}: {', '.join(some)}")
    if not seeding.settled:
        lines.append("  more may be placed by running this again")
    return lines


def _content(file: Path) -> bytes | None:
    """The file's bytes, or None where there is nothing to read."""
    try:
        return file.read_bytes()
    except OSError:
        return None


class ChartListType(types.Type[ChartList, None]):
    sql: str = "TEXT"

    @property
    def null(self) -> None:
        """The value to be exposed when the underlying value is None."""
        return None

    def format(self, value: ChartList | None) -> str:
        """Given a value of this type, produce a Unicode string
        representing the value. This is used in template evaluation.
        """
        if value is None:
            return ""
        return value.to_json_string()

    def parse(self, string: str) -> ChartList | None:
        """Parse a (possibly human-written) string and return the
        indicated value of this type.
        """
        try:
            return ChartList.from_json_string(string)
        except ChartsParseException:
            return None

    def normalize(self, value: Any) -> ChartList | None:
        """Normalize a value assigned to a charts field.

        None maps to the null value, a ChartList passes through, and a
        string is parsed as JSON via ChartList.from_json_string. Parse
        failures degrade to null with a warning so a corrupt CHARTS tag
        is diagnosable rather than silently lost.
        """
        if value is None:
            return self.null
        elif isinstance(value, ChartList):
            return value
        elif isinstance(value, str):
            try:
                return ChartList.from_json_string(value)
            except ChartsParseException as err:
                log.warning(
                    "Could not parse charts value, falling back to null: {}", err
                )
                return self.null
        else:
            log.error(
                "Could not interpret ChartList value of type '{}'",
                type(value).__name__,
            )
            return self.null

    def to_sql(self, model_value: "ChartList") -> SQLiteType:
        if isinstance(model_value, ChartList):
            return model_value.to_json_string()
        elif model_value is None:
            return None
        else:
            raise ChartsParseException(
                f"Could not encode modelvalue of type {type(model_value)} : "
                f"{model_value}"
            )


CHARTLISTTYPE = ChartListType()


class HitlistTag(BeetsPlugin):
    @property
    def item_types(self):
        out = {
            "charts": CHARTLISTTYPE,
        }

        for h in self.hitlists:
            out[f"{h}"] = types.BOOLEAN
            out[f"{h}_score"] = types.INTEGER
            out[f"{h}_highest"] = types.STRING
            out[f"{h}_when"] = types.STRING

        return out

    def __init__(self):
        super().__init__()

        self.config.add(
            {
                "auto": False,
                "overwrite": False,
                "format": "$artist - $album - $title",
                "hitlists": DEFAULT_HITLISTS,
                "dataset_dir": None,
                "ingestor_dir": "ingestors",
                "variants": "recording",
            }
        )

        if self.config["auto"]:
            self.import_stages = [self.imported]

        self.register_listener("pluginload", self.loaded)
        # potentially hook to database_change??

        self.add_media_field("charts", charts_field)

    @property
    def hitlists(self) -> dict[str, list[str]]:
        """Resolved hitlist definitions (name -> list of axis names).

        The `hitlists` key is registered with the shipped DEFAULT_HITLISTS
        by `config.add`, so absent user configuration resolves to those
        defaults. A malformed or empty value degrades to an empty dict so
        no per-chart fields are generated and commands report an empty
        hitlist set rather than crash. Individual entries whose axes are
        not a non-empty list of strings are dropped with a warning; the rest
        are kept.
        """
        try:
            raw = self.config["hitlists"].get(dict)
        except confuse.NotFoundError:
            return dict(DEFAULT_HITLISTS)
        except confuse.ConfigValueError as err:
            self._log.warning("hitlists config is malformed, ignoring: {}", err)
            return {}

        if not isinstance(raw, dict) or not raw:
            self._log.warning(
                "hitlists config is empty; no per-chart fields will be generated"
            )
            return {}

        resolved: dict[str, list[str]] = {}
        for name, axes in raw.items():
            if (
                not isinstance(axes, list)
                or not axes
                or not all(isinstance(a, str) for a in axes)
            ):
                self._log.warning(
                    "hitlist '{}' has invalid axes {!r}; skipping", name, axes
                )
                continue
            resolved[name] = axes
        return resolved

    @property
    def dataset_dir(self) -> Path | None:
        """Resolved dataset directory, or None when unconfigured.

        `as_path` raises on a None value, so the unset default is guarded
        explicitly. A set value is returned absolute and tilde-expanded,
        resolved relative to the config directory.
        """
        if self.config["dataset_dir"].get() is None:
            return None
        return self.config["dataset_dir"].as_path()

    @property
    def ingestor_dir(self) -> Path:
        """Resolved drop-in ingestor directory; always absolute.

        Defaults to ``ingestors`` under the beets configuration directory,
        so discovery works with no configuration at all. Resolution is done
        explicitly (``~`` expanded, a relative path joined to the config
        directory) rather than via confuse's ``as_path``, whose base for a
        value supplied by ``config.add`` is not the config directory.
        """
        raw = self.config["ingestor_dir"].as_str()
        path = Path(os.path.expanduser(raw))
        if not path.is_absolute():
            path = Path(config.config_dir()) / path
        return path

    @property
    def variants(self) -> str:
        """Which version suffixes chartsgen may drop from a title to match it."""
        try:
            return self.config["variants"].as_choice(VARIANTS)
        except confuse.ConfigError as err:
            raise ui.UserError(
                f"hitlisttag: variants must be one of {', '.join(VARIANTS)}"
            ) from err

    def loaded(self):
        self._log.info("HitlistTag plugin loaded")

    def commands(self) -> list[Subcommand]:
        cmd1 = Subcommand("chartsupdate", help="Read a 'CHARTS' tag and process it ")
        cmd1.func = self.update
        cmd2 = Subcommand("charts", help="Show chart entries")
        cmd2.parser.add_option(
            "-F",
            "--full",
            dest="full",
            action="store_true",
            help="Show all positions",
        )
        cmd2.func = self.show_charts

        cmd3 = Subcommand("hitlist", help="Show hitlist")
        cmd3.parser.set_usage("%prog [options] hitlist year [week*/]")
        cmd3.parser.add_option(
            "-M",
            "--missing",
            dest="show_missing",
            action="store_true",
            help="Summarize missing items",
        )
        cmd3.parser.add_path_option()
        cmd3.parser.add_format_option(target=library.Item)
        cmd3.func = self.show_hitlist

        cmd4 = Subcommand(
            "chartsgen", help="Generate CHARTS tags from the chart dataset"
        )
        cmd4.func = self.generate

        cmd5 = Subcommand(
            "chartsacquire",
            help="Acquire missing chart editions into the dataset from public sources",
        )
        cmd5.parser.set_usage("%prog [--force [--prune]] [CHART ...]")
        cmd5.parser.add_option(
            "-f",
            "--force",
            dest="force",
            action="store_true",
            default=False,
            help="re-acquire every edition the source lists, replacing held ones",
        )
        cmd5.parser.add_option(
            "--prune",
            dest="prune",
            action="store_true",
            default=False,
            help="with --force, drop editions the source no longer lists",
        )
        cmd5.func = self.acquire

        cmd6 = Subcommand(
            "chartscatalog",
            help="Check and curate the song catalog over the chart dataset",
        )
        cmd6.parser.set_usage(
            "%prog check\n"
            "       %prog find WORDS...\n"
            "       %prog show REF\n"
            "       %prog merge REFS... [--name 'ARTIST - TITLE'] [-y]\n"
            "       %prog alias REF 'ARTIST - TITLE' [-y]\n"
            "       %prog unlink @ID CHART:ID [-y]\n"
            "       %prog unalias @ID 'ARTIST - TITLE' [-y]\n"
            "       %prog drop @ID [-y]\n"
            "       %prog seed FILE [-y]\n"
            "REF is CHART:ID (a raw song), @ID (a catalog song) or words to search"
        )
        cmd6.parser.add_option(
            "-y",
            "--yes",
            dest="yes",
            action="store_true",
            default=False,
            help="apply without asking",
        )
        cmd6.parser.add_option(
            "--name",
            dest="name",
            default=None,
            help="merge: the song's display name, also added as an alias",
        )
        cmd6.func = self.catalog_command

        return [cmd1, cmd2, cmd3, cmd4, cmd5, cmd6]

    def show_charts(
        self, lib: Library, opts: CommonOptionsParser, args: list[str]
    ) -> None:
        if opts.full:
            self.show_charts_full(lib, opts, args)
        else:
            self.show_charts_summary(lib, opts, args)

    def show_charts_full(
        self, lib: Library, opts: CommonOptionsParser, args: list[str]
    ) -> None:
        items = lib.items(ui.decargs(args))
        item: Item
        for item in items:
            if "charts" not in item._values_flex.keys() or item.charts is None:
                self._log.info("No charts information for {0}", item)
                continue

            chartlist: ChartList = item.charts
            for chart in chartlist:
                ui.print_(f"Chart {chart.name} for {item}")
                ui.print_(chart.to_string())

    def show_charts_summary(
        self, lib: Library, opts: CommonOptionsParser, args: list[str]
    ) -> None:
        items = lib.items(ui.decargs(args))
        item: Item
        for item in items:
            if "charts" not in item._values_flex.keys() or item.charts is None:
                self._log.info("No charts information for {0}", item)
                continue
            chartlist: ChartList = item.charts
            ui.print_(f"\nChart summary for {item}:")
            for chart in chartlist:
                ui.print_(chart.summary())

    def update_item(self, item: Item) -> None:
        if "charts" not in item._values_flex.keys() or item.charts is None:
            self._log.debug(f"No charts information for {item}")
            return

        hitlists = self.hitlists
        chartlist: ChartList = item.charts
        self._log.debug(f"Parsing charts json for {item}:")
        for chart in chartlist:
            if chart.name not in hitlists:
                # Supported, not an error: the chart stays in the tag (#153).
                self._log.debug(
                    "{} is not a configured hitlist; its flexible fields are not set",
                    chart.name,
                )
                continue
            # existence
            item[f"{chart.name}"] = True
            # score
            item[f"{chart.name}_score"] = chart.score

            # highest
            item[f"{chart.name}_highest"] = chart.highest
            # when
            item[f"{chart.name}_when"] = chart.when()

        item.store()

    def update(self, lib: Library, opts: CommonOptionsParser, args: list[str]) -> None:
        items = lib.items(ui.decargs(args))
        self.update_items(items)

    def update_items(self, items: Results[Item]):
        item: Item
        for item in items:
            self.update_item(item)

    def imported(self, session: ImportSession, task: ImportTask) -> None:
        self.update_items(task.imported_items())

    def show_hitlist(
        self, lib: Library, opts: CommonOptionsParser, args: list[str]
    ) -> None:
        hitlists = self.hitlists
        available = "/".join(hitlists)
        if len(args) < 1:
            self._log.error(f"No hitlist provided. Options are [{available}]")
            return
        # parse arguments
        if args[0] not in hitlists:
            self._log.error(
                f"Unknown hitlist requested ({args[0]}). Options are [{available}]"
            )
            return
        else:
            hitlist = args[0]

        expected_args = hitlists[hitlist]
        if len(args) != 1 + len(expected_args):
            self._log.error(
                f"Not enough arguments for hitlist {hitlist}. "
                f"Please provide: {', '.join(expected_args)}"
            )
            return

        if not all([x.isnumeric() for x in args[1:]]):
            self._log.error(
                f"Arguments are not numeric: Please provide: {', '.join(expected_args)}"
            )
            return

        when = ", ".join(map(" ".join, zip(expected_args, args[1:], strict=False)))
        self._log.info(f"Generating hitlist {hitlist} for {when}")

        result = []

        items = lib.items()
        for item in items:
            if "charts" not in item._values_flex.keys() or item.charts is None:
                continue  # no chart information

            chartlist: ChartList = item.charts
            chart: Chart = chartlist.get_chart(hitlist)
            if chart is None:
                continue

            position = chart.get_position(*map(int, args[1:]))
            if position is None:
                continue

            result += [(position, item)]

        result = sorted(result, key=lambda x: x[0])

        size = None
        if opts.show_missing:
            axes = dict(zip(expected_args, map(int, args[1:]), strict=True))
            size = self._edition_size(hitlist, axes)

        if not result:
            ui.print_(f"No positions found for hitlist {hitlist} for {when}.")
            if size is not None:
                missing = list(range(1, size + 1))
                ui.print_(f"Missing the following positions: {_listed(missing)}")
            return

        found = {x[0] for x in result}

        if opts.format:
            fmt = ui.decargs([opts.format])[0]
        else:
            fmt = self.config["format"].get(str)
        for item in [r[1] for r in result]:
            ui.print_(format(item, fmt))

        if opts.show_missing:
            if size is None:
                # Without the edition's declared size, the highest position
                # found is only a lower bound on it.
                top = max(found)
                missing = [x for x in range(1, top) if x not in found]
                ui.print_(
                    f"Missing the following positions (up to {top}, the highest "
                    f"found; edition size unknown): {_listed(missing)}"
                )
            else:
                missing = [x for x in range(1, size + 1) if x not in found]
                ui.print_(f"Missing the following positions: {_listed(missing)}")

    def _edition_size(self, hitlist: str, axes: dict[str, int]) -> int | None:
        """The declared size of one edition in the chart dataset.

        None when there is no ``dataset_dir``, no file for the chart, no such
        edition in it, or the dataset cannot be read (logged as a warning).
        """
        dataset_dir = self.dataset_dir
        if dataset_dir is None:
            return None
        try:
            datasets = read_dataset(dataset_dir, self.hitlists, self._log)
        except DatasetError as err:
            self._log.warning(
                f"cannot read the chart dataset, so the edition size is unknown: {err}"
            )
            return None
        for data in datasets:
            if data.chart != hitlist:
                continue
            for edition in data.editions:
                if edition.axes == axes:
                    return edition.size
        return None

    def generate(
        self, lib: Library, opts: CommonOptionsParser, args: list[str]
    ) -> None:
        """Generate CHARTS tags from the chart dataset (chartsgen command)."""
        variants = self.variants
        dataset_dir = self.dataset_dir
        if dataset_dir is None:
            raise ui.UserError(
                "hitlisttag: chartsgen requires the dataset_dir option; "
                "set hitlisttag.dataset_dir in your beets config"
            )
        hitlists = self.hitlists
        try:
            datasets = read_dataset(dataset_dir, hitlists, self._log)
        except DatasetError as err:
            raise ui.UserError(f"hitlisttag: {err}") from err
        if not datasets:
            raise ui.UserError(
                f"hitlisttag: no chart data found under {dataset_dir}; "
                "check dataset_dir and the dataset files' chart names"
            )
        try:
            catalog = read_catalog(catalog_path(dataset_dir), self._log)
        except CatalogError as err:
            raise ui.UserError(f"hitlisttag: {err}") from err
        # A link that re-binds is used but not written back: a tag command
        # writing the curation store would be a surprise.
        index = CatalogIndex.from_datasets(datasets, catalog, self._log)

        report = RunReport()
        fmt = self.config["format"].get(str)
        for item in lib.items(ui.decargs(args)):
            self._generate_item(item, index, catalog, variants, report, fmt, hitlists)
        for line in report.lines():
            ui.print_(line)

    def acquire(self, lib: Library, opts: CommonOptionsParser, args: list[str]) -> None:
        """Acquire missing chart editions into the dataset (chartsacquire)."""
        force = getattr(opts, "force", False)
        prune = getattr(opts, "prune", False)
        if prune and not force:
            raise ui.UserError("hitlisttag: --prune requires --force")
        dataset_dir = self.dataset_dir
        if dataset_dir is None:
            raise ui.UserError(
                "hitlisttag: chartsacquire requires the dataset_dir option; "
                "set hitlisttag.dataset_dir in your beets config"
            )
        hitlists = self.hitlists
        try:
            ingestors = discover_ingestors(self.ingestor_dir, log=self._log)
        except DiscoveryError as err:
            raise ui.UserError(f"hitlisttag: {err}") from err
        try:
            datasets = (
                read_dataset(dataset_dir, hitlists, self._log, strict=True)
                if dataset_dir.exists()
                else []
            )
        except DatasetError as err:
            raise ui.UserError(f"hitlisttag: {err}") from err
        existing = {d.chart: d for d in datasets}

        charts = list(dict.fromkeys(args))
        if charts:
            unknown = [c for c in charts if c not in ingestors]
            if unknown:
                raise ui.UserError(
                    f"hitlisttag: no ingestor for {', '.join(unknown)}; "
                    f"available: {', '.join(sorted(ingestors)) or 'none'}"
                )
            unconfigured = [c for c in charts if c not in hitlists]
            if unconfigured:
                raise ui.UserError(
                    f"hitlisttag: {', '.join(unconfigured)} is not a configured "
                    "hitlist; add it to hitlisttag.hitlists"
                )
        else:
            for chart in sorted(set(ingestors) - set(hitlists)):
                self._log.info(f"skipping ingestor for unconfigured chart {chart!r}")
            charts = sorted(c for c in ingestors if c in hitlists)
            if not charts:
                raise ui.UserError(
                    "hitlisttag: no ingestor serves any configured hitlist"
                )

        failed: list[str] = []
        for chart in charts:
            data = existing.get(chart)
            path = data.source if data else dataset_dir / f"{chart}.json"
            result = acquire_chart(
                ingestors[chart],
                hitlists[chart],
                data,
                path,
                hitlists,
                self._log,
                force=force,
                prune=prune,
            )
            for line in result.lines(hitlists[chart]):
                ui.print_(line)
            if result.interrupted:
                # Ctrl-C: the chart's report is out; stop as beets does.
                raise KeyboardInterrupt
            if result.error is not None or result.failed:
                failed.append(chart)
        if failed:
            raise ui.UserError(
                f"hitlisttag: acquisition failed for {', '.join(failed)}"
            )

    _CATALOG_ACTIONS = (
        "check",
        "find",
        "show",
        "merge",
        "alias",
        "unlink",
        "unalias",
        "drop",
        "seed",
    )

    def catalog_command(
        self, lib: Library, opts: CommonOptionsParser, args: list[str]
    ) -> None:
        """chartscatalog: check the song catalog, and curate it (#162).

        A change shows its lines and asks before writing, once, unless -y;
        re-binds found on the way are written with it. ``check`` writes
        re-binds and exits 1 on dangling links or implicit alias pairs.
        """
        if not args or args[0] not in self._CATALOG_ACTIONS:
            raise ui.UserError(
                "hitlisttag: chartscatalog takes one action: "
                + ", ".join(self._CATALOG_ACTIONS)
            )
        action, rest = args[0], args[1:]
        if action == "check":
            if rest:
                raise ui.UserError("hitlisttag: chartscatalog check takes no arguments")
            self._catalog_check()
            return
        if action == "seed":
            self._catalog_seed(lib, rest, bool(getattr(opts, "yes", False)))
            return
        path, datasets, catalog = self._catalog_inputs()
        report = bind_links(catalog, datasets, self._log)
        live = live_charts(datasets)
        yes = bool(getattr(opts, "yes", False))
        try:
            if action == "find":
                for candidate in curate.find(catalog, live, rest):
                    ui.print_(candidate.line)
                return
            if action == "show":
                picked = self._resolve(rest, catalog, live, yes)
                if picked is None:
                    return
                raws, songs = picked
                if len(raws) + len(songs) != 1:
                    raise CurationError("show takes one song")
                for line in curate.describe(
                    catalog,
                    live,
                    report,
                    raw=raws[0] if raws else None,
                    song=songs[0] if songs else None,
                ):
                    ui.print_(line)
                return
            change = self._curate(action, rest, opts, catalog, live, yes)
        except CurationError as err:
            raise ui.UserError(f"hitlisttag: {err}") from err
        if change is not None:
            self._apply(change, report, path, yes)

    def _curate(self, action, rest, opts, catalog, live, yes):
        """Build the Change for a curating action, or None if a pick was
        cancelled."""
        if action == "merge":
            name_arg = getattr(opts, "name", None)
            name = curate.parse_name(name_arg) if name_arg else None
            picked = self._resolve(rest, catalog, live, yes)
            if picked is None:
                return None
            return curate.merge(catalog, live, picked[0], picked[1], name)
        if action in ("alias", "unalias"):
            if len(rest) < 2:
                raise CurationError(f"{action} takes a song and 'Artist - Title'")
            name = curate.parse_name(rest[-1])
            picked = self._resolve(rest[:-1], catalog, live, yes)
            if picked is None:
                return None
            raws, songs = picked
            if len(raws) + len(songs) != 1:
                raise CurationError(f"{action} takes one song")
            if action == "alias":
                return curate.alias(
                    catalog,
                    live,
                    name,
                    song=songs[0] if songs else None,
                    raw=raws[0] if raws else None,
                )
            if not songs:
                raise CurationError("unalias takes a catalog song (@ID)")
            return curate.unalias(catalog, songs[0], name)
        picked = self._resolve(rest, catalog, live, yes)
        if picked is None:
            return None
        raws, songs = picked
        if action == "unlink":
            if len(songs) != 1 or len(raws) != 1:
                raise CurationError("unlink takes a catalog song and a raw song")
            return curate.unlink(catalog, songs[0], raws[0])
        if len(songs) != 1 or raws:
            raise CurationError("drop takes one catalog song")
        return curate.drop(catalog, songs[0])

    _PICK_LIMIT = 20

    def _resolve(self, args, catalog, live, yes):
        """References from ``args``, with any words searched and picked from;
        None if the person cancels the pick."""
        raws, songs, words = curate.parse_refs(args, live, self.hitlists)
        if not words:
            return raws, songs
        query = " ".join(words)
        candidates = curate.find(catalog, live, words)
        if not candidates:
            raise CurationError(f"nothing matches {query!r}")
        if yes:
            if len(candidates) != 1:
                raise CurationError(
                    f"{query!r} matches {len(candidates)} songs; with -y a query "
                    f"must match exactly one"
                )
            chosen = candidates
        else:
            if len(candidates) > self._PICK_LIMIT:
                raise CurationError(
                    f"{len(candidates)} songs match {query!r}; narrow the query "
                    f"or use a reference"
                )
            for number, candidate in enumerate(candidates, 1):
                ui.print_(f"{number:>3}. {candidate.line}")
            answer = ui.input_("Pick by number (e.g. 1 3), or Enter to cancel:").strip()
            if not answer:
                ui.print_("cancelled; nothing written")
                return None
            try:
                numbers = [int(n) for n in answer.split()]
            except ValueError:
                numbers = [0]
            if not all(1 <= n <= len(candidates) for n in numbers):
                raise CurationError(f"pick numbers from 1 to {len(candidates)}")
            chosen = [candidates[n - 1] for n in numbers]
        for candidate in chosen:
            if candidate.raw is not None:
                raws.append(candidate.raw)
            else:
                songs.append(candidate.song)
        return raws, songs

    def _apply(
        self, change, report, path, yes, declined="nothing written", ready=None
    ) -> bool:
        """Show the change, ask, and write it; whether it was written. ``ready``
        is called after the prompt and may raise to stop the write."""
        lines = list(change.lines)
        for state in report.with_state("rebound"):
            lines.append(
                f"  also writing a re-bind: @{state.song_id} {state.link.chart} "
                f"{state.previous} -> {state.link.song}"
            )
        for line in lines:
            ui.print_(line)
        # bind_links re-binds the shared link objects in place, so a change
        # can't see them: a re-bind alone is still worth writing (#162 review).
        if not change.changed and not report.changed:
            ui.print_("nothing to change")
            return False
        if not change.changed:
            ui.print_("nothing to change but the re-binds")
        if not yes and not ui.input_yn("Apply? (y/n)", require=True):
            ui.print_(declined)
            return False
        if ready is not None:
            ready()
        try:
            write_catalog_file(change.catalog, path, self._log)
        except CatalogError as err:
            raise ui.UserError(f"hitlisttag: {err}") from err
        return True

    def _catalog_seed(self, lib: Library, args: list[str], yes: bool) -> None:
        """chartscatalog seed: propose catalog songs from the library's tags.
        The proposals go to the review file before the prompt, their marks
        after the catalog is written: a mark says what the catalog holds."""
        if len(args) != 1:
            raise ui.UserError(
                "hitlisttag: chartscatalog seed takes one argument, the review file"
            )
        file = Path(os.path.expanduser(args[0]))
        variants = self.variants
        path, datasets, catalog = self._catalog_inputs()
        if file.resolve().is_relative_to(path.parent.resolve()):
            raise ui.UserError(
                f"hitlisttag: {file}: the review file can't be in the dataset directory"
            )
        if not datasets:
            raise ui.UserError(
                f"hitlisttag: no chart data found under {path.parent}; "
                "check dataset_dir and the dataset files' chart names"
            )
        held = _content(file)

        def unchanged() -> None:
            """A person may save FILE at any moment; their text comes first."""
            if _content(file) != held:
                raise ui.UserError(
                    f"hitlisttag: {file} changed while the command ran, so nothing "
                    f"more is written; run the command again"
                )

        try:
            entries = read_entries(file)
        except SeedFileError as err:
            raise ui.UserError(f"hitlisttag: {err}") from err
        hitlists = self.hitlists
        tracks, unreadable = self._tagged_library(lib, hitlists)
        report = bind_links(catalog, datasets, self._log)
        live = live_charts(datasets)
        seeding = _propose_seeding(
            catalog,
            datasets,
            live,
            report,
            entries,
            tracks,
            hitlists,
            variants,
            self._log,
        )
        for one in seeding.placed:
            self._log.debug(
                "placed by {} in {}: {} - {} [{}]",
                "answer" if one.by_answer else "rule",
                one.song,
                one.artist,
                one.title,
                ", ".join(f"{chart}:{raw}" for chart, raw in one.raws),
            )
        # Until the catalog is written, what it would settle is still a question.
        asking = _marked_by(seeding.entries, catalog, live) + seeding.settling
        left = leftovers(asking, catalog, live, tracks, variants)
        change = curate.Change(
            seeding.catalog,
            _seed_lines(seeding, left, catalog, unreadable, file),
            seeding.catalog.songs != catalog.songs,
        )
        unchanged()
        try:
            # Not read back: an edit may already have followed it.
            held = write_entries(file, asking)
        except SeedFileError as err:
            raise ui.UserError(f"hitlisttag: {err}") from err
        if not self._apply(
            change, report, path, yes, "the catalog is unchanged", unchanged
        ):
            return
        if _content(file) != held:
            raise ui.UserError(
                f"hitlisttag: the catalog is written, but {file} changed meanwhile, "
                f"so it isn't marked; run the command again to mark it"
            )
        try:
            write_entries(file, _marked_by(seeding.entries, seeding.catalog, live))
        except SeedFileError as err:
            raise ui.UserError(
                f"hitlisttag: the catalog is written, but the review file isn't "
                f"marked: {err}"
            ) from err

    def _tagged_library(
        self, lib: Library, hitlists: dict[str, list[str]]
    ) -> tuple[list[Track], list[str]]:
        """Every track with its tagged positions, and the tracks whose tag, or
        a chart in it, can't be read."""
        # From the table: a value that doesn't parse shows as no value at all.
        with lib.transaction() as tx:
            stored = dict(
                tx.query(
                    f"SELECT entity_id, value FROM {Item._flex_table} "
                    "WHERE key = 'charts'"
                )
            )
        tracks: list[Track] = []
        unreadable: list[str] = []
        for item in lib.items():
            value = stored.get(item.id)
            charts = CHARTLISTTYPE.from_sql(value)
            tagged, unread = tag_positions(charts, hitlists)
            tracks.append(Track(item.artist, item.title, tagged))
            if unread or (value is not None and charts is None):
                unreadable.append(f"{item.artist} - {item.title}")
        return tracks, unreadable

    def _catalog_inputs(self):
        """The catalog's path, the strictly read datasets and the catalog; a
        missing dataset_dir or a malformed file is a UserError."""
        dataset_dir = self.dataset_dir
        if dataset_dir is None:
            raise ui.UserError(
                "hitlisttag: chartscatalog requires the dataset_dir option; "
                "set hitlisttag.dataset_dir in your beets config"
            )
        path = catalog_path(dataset_dir)
        exists = dataset_dir.exists()
        try:
            datasets = (
                read_dataset(dataset_dir, self.hitlists, self._log, strict=True)
                if exists
                else []
            )
            catalog = read_catalog(path, self._log)
        except (DatasetError, CatalogError) as err:
            raise ui.UserError(f"hitlisttag: {err}") from err
        if exists:
            for stray in stray_catalog_files(dataset_dir, self._log):
                self._log.warning(
                    "{0}: looks like a catalog file, but only {1} is read", stray, path
                )
        return path, datasets, catalog

    def _catalog_check(self) -> None:
        """chartscatalog check: re-bound links are written back; dangling
        links and implicit alias pairs are reported and make the command exit
        1, so a routine run notices."""
        path, datasets, catalog = self._catalog_inputs()
        index = CatalogIndex.from_datasets(datasets, catalog, self._log)
        result = check_catalog(index, catalog)
        for line in result.lines:
            ui.print_(line)
        if result.changed:
            try:
                write_catalog_file(catalog, path, self._log)
            except CatalogError as err:
                raise ui.UserError(f"hitlisttag: {err}") from err
        if result.problems:
            dangling = len(index.bind_report.with_state("dangling"))
            pairs = len(index.implicit_pairs)
            raise ui.UserError(
                f"hitlisttag: chartscatalog check found "
                f"{dangling} dangling link{'s' if dangling != 1 else ''} and "
                f"{pairs} implicit alias pair{'s' if pairs != 1 else ''}"
            )

    def _generate_item(
        self,
        item: Item,
        index: CatalogIndex,
        catalog: Catalog,
        variants: str,
        report: RunReport,
        fmt: str,
        hitlists: dict[str, list[str]],
    ) -> None:
        """Generate and write one item's CHARTS tag; record the outcome.

        The existing tag is read from the *file*, not the database: the
        database may lag the file (post-import writes, rebuilt databases,
        unparseable tags degraded to None), and merging against the
        database's copy destroys file-only charts.

        The file write gates the database store: a track whose write fails
        is left untouched in both stores and reported, so the two can never
        disagree about generated data.
        """
        report.total += 1
        display = format(item, fmt)

        try:
            mediafile = MediaFile(syspath(item.path))
        except UnreadableFileError as err:
            self._log.warning("cannot read {0}: {1}", display, err)
            report.unreadable.append(display)
            return

        existing = ChartList()
        raw = mediafile.charts
        parsed = False
        if raw:
            try:
                existing = ChartList.from_json_string(raw)
                parsed = True
            except ChartsParseException as err:
                # Decision: an unparseable tag is treated as absent and, if
                # generation writes, overwritten wholesale. Always reported.
                self._log.warning(
                    "cannot parse existing CHARTS tag for {0}: {1}", display, err
                )
                report.unparseable_tags.append(display)

        result = resolve(index, item.artist, item.title, variants)
        if result.unnormalizable:
            report.unnormalizable.append(display)
            return
        if result.ambiguous_charts:
            report.ambiguous.append((display, sorted(result.ambiguous_charts)))
        if result.unbound_charts:
            report.relink.append((display, sorted(result.unbound_charts)))
        if conflict := result.conflict:
            songs = ", ".join(
                f"@{sid} {catalog.songs[sid].artist} - {catalog.songs[sid].title}"
                for sid in (conflict.owner, conflict.other)
            )
            report.conflicts.append((display, f"{', '.join(conflict.charts)}: {songs}"))
        if result.is_miss:
            if result.suggestion is not None:
                display += f" [charted as: {item.artist} - {result.suggestion}]"
            report.unmatched.append(display)
            return
        if not result.placements:
            return  # every matched chart is held back; already reported

        generated = []
        clashing = []
        for chart, placements in sorted(result.placements.items()):
            kept, clash = one_per_edition(hitlists[chart], placements)
            if clash:
                clashing.append(chart)
            generated.append(build_chart(chart, hitlists[chart], kept))
        if clashing:
            report.clashes.append((display, clashing))
        for chart, title in sorted(result.shortened.items()):
            self._log.debug("{}: {} matched as {!r}", display, chart, title)
        item.charts = merge_charts(existing, generated)
        if parsed and _same_charts(raw, item.charts):
            # The file already holds exactly this: don't rewrite it, but
            # bring the database up to it, since the database may lag.
            self.update_item(item)
            report.generated += 1
            report.shortened += bool(result.shortened)
            report.unchanged += 1
            return
        if not item.try_write():
            report.unwritable.append(display)
            return
        self.update_item(item)
        report.generated += 1
        report.shortened += bool(result.shortened)
