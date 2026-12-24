"""Version suffixes on track titles: which ones name the charted recording.

A track title such as "Levels (radio edit)" carries a suffix that names a
version of the song. `split_suffix` peels the last suffix off a title,
`same_recording` decides whether a suffix still names the same recording, and
`shorter_titles` yields the titles a lookup may fall back to, as far as the
`variants` setting allows.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from .lookup import match_key, normalize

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
