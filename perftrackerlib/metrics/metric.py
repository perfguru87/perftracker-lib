#!/usr/bin/env python

"""
A metric of the catalog, and a bound on it. A suite takes the metrics from perftrackerlib.metrics.names:

    ptExpect(db.cache_read.per_request <= 8 * KiB, because="one block at most")

The catalog is perftrackerlib/metrics/schemas/metrics.json, instances of the GTS type in metric.json next to it.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import difflib
from dataclasses import dataclass, replace
from typing import Union

LOWER, UPPER = ('>', '>='), ('<', '<=')


@dataclass(frozen=True, eq=False)
class ptMetric:
    """A comparison of a metric with a number is a ptBound"""

    panel: str
    series: str
    unit: str
    has_per_request: bool
    id: str
    is_per_request: bool = False

    @property
    def per_request(self) -> 'ptMetric':
        """The same for one request: the value is divided by the rate of the step"""
        if not self.has_per_request:
            raise ValueError("'%s: %s' is a level and not work, so there is none of it for one request" % (
                self.panel, self.series))
        return replace(self, is_per_request=True)

    def _bound(self, op, number):
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            return NotImplemented
        return ptBound(self, op, number)

    def __lt__(self, number: float) -> 'ptBound':
        return self._bound('<', number)

    def __le__(self, number: float) -> 'ptBound':
        return self._bound('<=', number)

    def __gt__(self, number: float) -> 'ptBound':
        return self._bound('>', number)

    def __ge__(self, number: float) -> 'ptBound':
        return self._bound('>=', number)

    def __eq__(self, number: object) -> 'ptBound':  # type: ignore[override]
        return self._bound('=', number)

    def __ne__(self, number: object) -> bool:
        if self._bound('=', number) is NotImplemented:
            return NotImplemented
        raise TypeError("an expectation can't be !=, use one of < <= > >= ==")

    __hash__ = object.__hash__


@dataclass(frozen=True)
class ptBound:
    metric: ptMetric
    op: str
    number: Union[int, float]

    def __bool__(self):
        # Python makes `a and b` of 10 < metric < 20, and the first half would be lost
        raise TypeError("a bound is not true or false before the run. For two bounds, write two ptExpect")


def _closest(name, known):
    """The known name that a misprint means, also if only the capitals differ"""
    lower = {k.lower(): k for k in known}
    # 'Locks' is far from 'Locks and deadlocks' by its letters
    found = difflib.get_close_matches(name.lower(), lower, 1) or [k for k in lower if name and name.lower() in k]
    return lower[found[0]] if found else None


def _place(code):
    """Where the suite has written it, see perftrackerlib.code.here()"""
    return " (%s:%d)" % tuple(code[0][:2]) if code else ""


def _wrongName(panel, series, known):
    panels = {}
    for p, s in known:
        panels.setdefault(p, []).append(s)
    if panel not in panels:
        closest = _closest(panel, panels)
        text = "unknown panel '%s'" % panel
        if not closest:
            return text + ", see: python3 -m perftrackerlib.metrics"
        return text + ", did you mean '%s'? Its series: %s" % (closest, _list(panels[closest]))
    closest = _closest(series, panels[panel])
    return "the panel '%s' has no series '%s'%s. Its series: %s" % (
        panel, series, ", did you mean '%s'?" % closest if closest else "", _list(panels[panel]))


def _list(names):
    return ', '.join("'%s'" % name for name in names)


def _contradicts(a, b):
    """Can no value be right for both?"""
    for low, high in ((a, b), (b, a)):
        if low.op in LOWER + ('=',) and high.op in UPPER + ('=',):
            is_exact = {low.op, high.op} <= {'>=', '<=', '='}
            if low.bound > high.bound or low.bound == high.bound and not is_exact:
                return True
    return False


def mistakes(expectations, known):
    """
    What is wrong with these ptExpect of one step, as texts: a name that nobody measures, a bound that makes no sense,
    and two of them that can't be both true. So a misprint stops a suite before its load, and not after hours.

    known - {(panel, series): ptMetric}, see perftrackerlib.metrics.names.byName()
    """
    found, by_name = [], {}
    for e in expectations:
        panel, series = e.panel.strip(), e.series.strip()
        metric = known.get((panel, series))
        if metric is None:
            found.append(_wrongName(panel, series, known) + _place(e.code))
            continue
        if e.per_request and not metric.has_per_request:
            found.append("'%s: %s' is a level and not work, so it can't be per_request%s" % (
                panel, series, _place(e.code)))
        if metric.unit == '%' and not 0 <= e.bound <= 100:
            found.append("'%s' is a share from 0 to 100%%, and not %g%s" % (e.what, e.bound, _place(e.code)))
        for other in by_name.setdefault(e.what, []):
            if _contradicts(other, e):
                found.append("'%s' can't be both %s %g%s and %s %g%s" % (
                    e.what, other.op, other.bound, _place(other.code), e.op, e.bound, _place(e.code)))
        by_name[e.what].append(e)
    return found
