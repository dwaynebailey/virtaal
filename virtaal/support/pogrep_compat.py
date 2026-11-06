#
# Copyright (C) Virtaal contributors.
#
# This file is part of Virtaal. It is distributed under the GPL2 or
# later license. See the LICENSE file for a copy of the license and
# the AUTHORS.md file for copyright and authorship information.

"""Compatibility shim around translate-toolkit's pogrep.GrepFilter.

GrepFilter.getmatches() always ORs re.LOCALE into its flags, even
though it only ever compiles str patterns - Python 3.14+ raises
"ValueError: cannot use LOCALE flag with a str pattern" instead of
silently accepting it, crashing every search/replace. It also wraps
the pattern in a group, which moves a leading inline flag such as
"(?i)" off the start - an error since Python 3.11. Upstream bugs;
drop this shim once translate-toolkit fixes them.

The shim also stops at max_matches instead of raising ValueError, which
the search never caught (#4395), and runs an expression that can take
exponential time in a child process with a time limit, raising
SearchTimeout if it's stopped (#4692); keep those when the rest goes.

GrepFilter matches in NFC, where a combining mark that composes with its
letter is gone, so a search for the mark alone missed it (#4513). The
text is searched in NFD too, for matches starting with a mark; such a
match covers the whole composed character, with the rest of that
character kept in its prefix and suffix for replace(). Not for an
expression run in the child process.
"""

import bisect
import re
import unicodedata

from translate.lang import data
from translate.tools.pogrep import GrepFilter as _UpstreamGrepFilter
from translate.tools.pogrep import GrepMatch, find_matches

from virtaal.support import regexsearch
from virtaal.support.regexsearch import SearchTimeout  # noqa: F401


class _Match:
    def __init__(self, start, end):
        self._start = start
        self._end = end

    def start(self):
        return self._start

    def end(self):
        return self._end


class _FoundSpans:
    """Stands in for the compiled expression in find_matches(), with
    the matches a child process found."""

    def __init__(self, spans):
        self.spans = spans

    def finditer(self, string):
        return [_Match(*span) for span in self.spans.get(string, ())]


class GrepFilter(_UpstreamGrepFilter):
    """GrepFilter with the re.LOCALE and inline-flag errors fixed."""

    def getmatches(self, units):
        if not self.searchstring:
            return [], []

        searchstring = self.searchstring
        # Same flags as upstream, minus re.LOCALE (invalid for str
        # patterns - see module docstring above).
        flags = re.MULTILINE | re.UNICODE

        if self.ignorecase:
            flags |= re.IGNORECASE
        if not self.useregexp:
            searchstring = re.escape(searchstring)
        self.re_search = re.compile(searchstring, flags)
        pattern = self.re_search
        if self.useregexp and regexsearch.is_risky(searchstring, flags):
            strings = {
                data.normalize(string)
                for unit in units
                for _part, unit_strings in self._parts(unit)
                for string in unit_strings
                if string
            }
            strings = sorted(strings)
            spans = regexsearch.find_spans(searchstring, flags, strings)
            pattern = _FoundSpans(dict(zip(strings, spans, strict=False)))
        self.re_search_nfd = self._nfd_pattern(flags, pattern)

        # Everything below here is upstream's getmatches(), except that
        # it stops at max_matches instead of raising.
        matches = []
        indexes = []

        for index, unit in enumerate(units):
            unit_matches = self._unit_matches(unit, pattern)
            if unit_matches:
                matches.extend(unit_matches)
                indexes.append(index)

            # Upstream raises ValueError here; stop at the limit instead,
            # keeping the matches found so far (#4395).
            if self.max_matches and len(matches) >= self.max_matches:
                del matches[self.max_matches :]
                break

        return matches, indexes

    def _nfd_pattern(self, flags, pattern):
        """What finds a match starting with a combining mark in NFD text,
        or None."""
        if not self.useregexp:
            # Unescaped, a decomposed pattern would change a regex's classes.
            nfd = unicodedata.normalize('NFD', self.searchstring)
            return re.compile(re.escape(nfd), flags)
        if pattern is self.re_search:
            return self.re_search
        # Only the child process runs a risky expression.
        return None

    def _unit_matches(self, unit, pattern):
        matches = []
        for part, unit_strings in self._parts(unit):
            found = find_matches(unit, part, unit_strings, pattern)
            if self.re_search_nfd is not None:
                found += _mark_matches(unit, part, unit_strings, self.re_search_nfd, found)
            matches.extend(sorted(found, key=lambda m: (m.part_n, m.start, m.end)))
        return matches

    def _parts(self, unit):
        """The (part, strings) of unit to search, in upstream's order."""
        if self.search_target:
            yield "target", unit.target.strings if unit.hasplural() else [unit.target]
        if self.search_source:
            yield "source", unit.source.strings if unit.hasplural() else [unit.source]
        if self.search_notes:
            yield "notes", unit.getnotes()
        if self.search_locations:
            yield "locations", unit.getlocations()


def _is_mark(char):
    return unicodedata.category(char).startswith('M')


def _mark_spans(string, re_search):
    """(start, end, prefix, suffix) of each match in the NFD form of
    C{string} that starts with a combining mark, in C{string}'s offsets."""
    nfd = unicodedata.normalize('NFD', string)
    if nfd == unicodedata.normalize('NFC', string):
        return
    # bounds[i]: where the original string's character i starts in nfd.
    bounds = [0]
    for char in string:
        bounds.append(bounds[-1] + len(unicodedata.normalize('NFD', char)))
    for matchobj in re_search.finditer(nfd):
        start, end = matchobj.span()
        if start == end or not _is_mark(nfd[start]):
            continue
        # Not a letter without the marks that follow it.
        if end < len(nfd) and _is_mark(nfd[end]) and not _is_mark(nfd[end - 1]):
            continue
        first = bisect.bisect_right(bounds, start) - 1
        last = bisect.bisect_left(bounds, end)
        if unicodedata.normalize('NFD', string[first:last]) != nfd[bounds[first] : bounds[last]]:
            # Marks reordered across characters: take the whole cluster.
            while first > 0 and _is_mark(string[first]):
                first -= 1
            while last < len(string) and _is_mark(string[last]):
                last += 1
        yield first, last, nfd[bounds[first] : start], nfd[end : bounds[last]]


def _mark_matches(unit, part, strings, re_search, found):
    """Matches in the NFD form of C{strings} that start with a combining
    mark, other than those in C{found}."""
    seen = {(m.part_n, m.start, m.end) for m in found}
    matches = []
    for n, string in enumerate(strings):
        if not string:
            continue
        for first, last, prefix, suffix in _mark_spans(string, re_search):
            if (n, first, last) in seen:
                continue
            seen.add((n, first, last))
            match = GrepMatch(unit, part=part, part_n=n, start=first, end=last)
            match.prefix = prefix
            match.suffix = suffix
            matches.append(match)
    return matches


def replacement(match, replace_str):
    """What replaces C{match}'s text when it is replaced by C{replace_str}:
    a match on part of a composed character keeps the rest of it."""
    prefix = getattr(match, 'prefix', '')
    suffix = getattr(match, 'suffix', '')
    if not prefix and not suffix:
        return replace_str
    return unicodedata.normalize('NFC', prefix + replace_str + suffix)
