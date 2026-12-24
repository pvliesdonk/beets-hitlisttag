"""Version suffixes on track titles, and resolving a track despite them.

A track title such as "Levels (radio edit)" carries a suffix that names a
version of the song. `split_suffix` peels the last suffix off a title,
`same_recording` decides whether a suffix still names the same recording, and
`shorter_titles` yields the titles a lookup may fall back to, as far as the
`variants` setting allows. `resolve` looks a track up in the song catalog by
its title and then by those shorter ones, chart by chart.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

from .catalog import CatalogIndex
from .lookup import LookupResult, Placement, match_key, normalize

VARIANTS = ("strict", "recording", "loose")

_SUFFIX = re.compile(
    r"^(.*\S)\s*(?:\(([^()]*)\)|\[([^\[\]]*)\])\s*$"  # a trailing (…) or […]
    r"|^(.*\S)\s+[-–—]\s+(.+?)\s*$"  # or the part after a spaced dash
)

_DIFFERENT = frozenset(
    "live unplugged remix acoustic akoestisch demo karaoke instrumental "
    "instrumentaal dub cover extended remixed rerecorded".split()
)
_DIFFERENT_PAIRS = ("re recorded", "re mix", "re mixed")  # hyphenated spellings
_SAME = frozenset(
    "radio single album lp original studio mono stereo edit mix version versie "
    "a side 7 inch".split()
)
_WEAK = frozenset({"version", "versie", "mix", "a", "side"})  # say nothing alone
_MIX_WITH = frozenset({"original", "radio", "single", "album", "mono", "stereo"})
_REMASTER = frozenset({"remaster", "remastered"})
_YEAR = re.compile(r"(19|20)\d\d")


def _balanced(text: str) -> bool:
    """Whether every "(" and "[" in text is closed, and nothing closes early."""
    depth = {"(": 0, "[": 0}
    closer = {")": "(", "]": "["}
    for char in text:
        if char in depth:
            depth[char] += 1
        elif char in closer:
            depth[closer[char]] -= 1
            if depth[closer[char]] < 0:
                return False
    return not any(depth.values())


def split_suffix(title: str) -> tuple[str, str] | None:
    """Return the title without its last suffix, and the suffix's text.

    The suffix is a trailing "(…)", "[…]" or "- …" part. None when the title
    has no suffix, or when what remains has no matching key of its own. A
    dash suffix with unbalanced brackets is not a suffix: the dash sits
    inside a bracket.
    """
    found = _SUFFIX.match(title)
    if found is None:
        return None
    if found.group(1) is not None:
        base = found.group(1)
        suffix = found.group(2) if found.group(2) is not None else found.group(3)
    else:
        base, suffix = found.group(4), found.group(5)
        if not (_balanced(base) and _balanced(suffix)):
            return None
    if not match_key(base):
        return None
    return base, suffix


def same_recording(suffix: str) -> bool:
    """Whether a version suffix names the same recording as the base title."""
    words = normalize(suffix).split()
    present = set(words)
    padded = f" {' '.join(words)} "
    if present & _DIFFERENT or any(f" {pair} " in padded for pair in _DIFFERENT_PAIRS):
        return False
    if "mix" in present and not present & _MIX_WITH:
        return False
    if present & _REMASTER:
        rest = {
            word
            for word in present - _REMASTER - {"digital", "digitally"}
            if not _YEAR.fullmatch(word)
        }
        return not rest & {"version", "versie", "edit", "mix"} or rest <= _SAME
    return present <= _SAME and not present <= _WEAK


def shorter_titles(title: str, variants: str) -> Iterator[str]:
    """Yield the titles a lookup may fall back to, nearest first.

    Each step drops the title's last suffix. `strict` yields nothing,
    `recording` stops at the first suffix that is not the same recording,
    and `loose` drops every suffix.
    """
    if variants not in VARIANTS:
        raise ValueError(f"unknown variants setting: {variants!r}")
    while (split := split_suffix(title)) is not None:
        base, suffix = split
        if variants == "strict":
            return
        if variants == "recording" and not same_recording(suffix):
            return
        yield base
        title = base


@dataclass(frozen=True)
class Conflict:
    """The titles of a track belong to different catalog songs."""

    owner: str  # catalog song id of the first title that resolved to one
    other: str  # the first shorter title's that differs
    charts: list[str]  # sorted; charts left unresolved because of it


@dataclass
class Resolution:
    """What a track gets per chart, and why it gets nothing where it doesn't."""

    placements: dict[str, list[Placement]] = field(default_factory=dict)
    ambiguous_charts: set[str] = field(default_factory=set)
    unbound_charts: set[str] = field(default_factory=set)
    shortened: dict[str, str] = field(default_factory=dict)  # chart -> title used
    conflict: Conflict | None = None
    suggestion: str | None = None  # shorter title that charted; only on a miss
    unnormalizable: bool = False

    @property
    def is_miss(self) -> bool:
        return not (self.unnormalizable or self.conflict or _decided(self))


def resolve(index: CatalogIndex, artist: str, title: str, variants: str) -> Resolution:
    """Look a track up by its title, then fill the charts it left undecided
    from shorter titles, nearest first, as far as ``variants`` allows.

    A shorter title belonging to another catalog song than the track's ends the
    filling: the two may be separate on purpose. The charts that this title and
    the still shorter ones would have filled are reported as the conflict.
    """
    full = index.lookup(artist, title)
    if full.unnormalizable:
        return Resolution(unnormalizable=True)
    result = Resolution()
    _fill(result, full, None)
    owner = full.catalog_song
    other: str | None = None
    # Past another catalog song, what filling would have gone on to decide.
    withheld = Resolution()
    for shorter in shorter_titles(title, variants):
        found = index.lookup(artist, shorter, unclaimed=True)
        if other is None:
            song = found.catalog_song
            if owner is None or song is None or song == owner:
                owner = owner or song
                _fill(result, found, shorter)
                continue
            other = song
            withheld = Resolution(
                placements=dict(result.placements),
                ambiguous_charts=set(result.ambiguous_charts),
                unbound_charts=set(result.unbound_charts),
            )
        _fill(withheld, found, shorter)
    lost = sorted(set(withheld.placements) - set(result.placements))
    if lost:
        result.conflict = Conflict(owner, other, lost)
    if result.is_miss:
        result.suggestion = _charted(index, artist, title)
    return result


def _decided(result: Resolution) -> set[str]:
    """The charts a shorter title may no longer fill."""
    return set(result.placements) | result.ambiguous_charts | result.unbound_charts


def _fill(result: Resolution, found: LookupResult, shorter: str | None) -> None:
    """Add what ``found`` says about the charts ``result`` has not decided."""
    decided = _decided(result)
    result.unbound_charts |= found.unbound_charts - decided
    for chart, placements in found.placements.items():
        # A partly dangling chart gives nothing: half a history is not written.
        if chart not in decided and chart not in found.unbound_charts:
            result.placements[chart] = placements
            if shorter is not None:
                result.shortened[chart] = shorter
    result.ambiguous_charts |= found.ambiguous_charts - decided


def _charted(index: CatalogIndex, artist: str, title: str) -> str | None:
    """The nearest shorter title that charted, whatever suffix it drops."""
    for shorter in shorter_titles(title, "loose"):
        found = index.lookup(artist, shorter, unclaimed=True)
        if found.placements or found.ambiguous_charts:
            return shorter
    return None
