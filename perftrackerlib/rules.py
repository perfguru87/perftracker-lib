#!/usr/bin/env python

"""
What a suite expects from the results of a test in numbers:

    ptStep("Search orders, 8 workers", run, charts,
           slower={500000: 60, 1000000: 130},           # with 500,000 orders a request may be 60% slower than with 0
           scaling=ptScaling(until=8, efficiency=0.5),  # up to 8 workers, each one gives a half of a single one or more
           errors_allowed=0,                            # in % of the requests, 0.01 by default
           variation=15,                                # in %: how far a typical result may be from the trend
           because="the page has 50 rows, only the index gets deeper")
    ptStep("Connect a shop", run, charts,
           connections=ptConnections(hold=50000, because="2 GB / 40 KB"), dimension='connections')

PerfTracker 1.0.0-alpha.21 or newer checks them, and shows each one in the table of the job. An older one ignores them.
Take the numbers from a requirement or from a model of the product, and not from the last run.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import math
from dataclasses import dataclass, field
from typing import Any

from perftrackerlib.code import here

DIMENSIONS = ('data', 'workers', 'connections')
MAX_BECAUSE = 500


def _number(value, least, most):
    return type(value) in (int, float) and math.isfinite(value) and least <= value <= most


def _check(is_right, text, value):
    if not is_right:
        raise ValueError("%s: %r" % (text, value))


def _reason(because):
    _check(isinstance(because, str) and len(because) <= MAX_BECAUSE,
           "because must be a text of %d characters or less" % MAX_BECAUSE, because)


@dataclass(frozen=True)
class ptScaling:
    """
    How the rate grows with the workers: with N of them it must be at least
    `rate of one worker * min(N, until) * efficiency`. The test must run with one worker too
    """

    until: float
    efficiency: float
    because: str = ""
    # Where the suite has written it. PerfTracker shows this code
    code: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        object.__setattr__(self, 'code', self.code or here())  # the class is frozen
        _check(_number(self.until, 1, 1e12), "until must be a number of workers from 1", self.until)
        _check(_number(self.efficiency, 0, 1000) and self.efficiency > 0,
               "efficiency must be a part of the rate of one worker, like 0.5", self.efficiency)
        _reason(self.because)


@dataclass(frozen=True)
class ptConnections:
    """So many connections must stay open without a failed one"""

    hold: int
    because: str = ""
    # Where the suite has written it. PerfTracker shows this code
    code: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        object.__setattr__(self, 'code', self.code or here())  # the class is frozen
        _check(_number(self.hold, 1, 1e12), "hold must be a number of connections from 1", self.hold)
        _reason(self.because)


def expectedRules(slower=None, scaling=None, connections=None, errors_allowed=None, dimension=None, because="",
                  variation=None):
    """Checks the arguments, and returns them as the server needs them, see `rules` of ptTest. None if there are none"""
    _reason(because)
    rules, reasons = {}, {}
    if slower is not None:
        _check(isinstance(slower, dict) and slower and len(slower) <= 20 and all(
            _number(place, 0, 1e15) and place > 0 and _number(percent, 0, 1000000)
            for place, percent in slower.items()),
            "slower must be like {500000: 60, 1000000: 130}: a value of the X axis, and by how many percents a request "
            "may be slower there than at the start", slower)
        rules['slower'] = {'%.15g' % place: percent for place, percent in slower.items()}
    if errors_allowed is not None:
        _check(_number(errors_allowed, 0, 100), "errors_allowed must be a number of percents from 0 to 100",
               errors_allowed)
        rules['errors_allowed'] = errors_allowed
    if variation is not None:
        _check(_number(variation, 0, 1000) and variation > 0,
               "variation must be a number of percents, more than 0 and up to 1000", variation)
        rules['variation'] = variation
    if because:
        reasons = {name: because for name in ('slower', 'errors_allowed', 'variation') if name in rules}
    if scaling is not None:
        _check(isinstance(scaling, ptScaling), "scaling must be a ptScaling, like ptScaling(until=8, efficiency=0.5)",
               scaling)
        rules['scaling'] = {'until': scaling.until, 'efficiency': scaling.efficiency}
        reasons['scaling'] = scaling.because
    if connections is not None:
        _check(isinstance(connections, ptConnections), "connections must be a ptConnections, like "
               "ptConnections(hold=50000)", connections)
        rules['connections'] = {'hold': connections.hold}
        reasons['connections'] = connections.because
    if dimension is not None:
        _check(dimension in DIMENSIONS, "dimension must be one of: %s" % ', '.join(DIMENSIONS), dimension)
        rules['dimension'] = dimension
    reasons = {name: text for name, text in reasons.items() if text}
    if reasons:
        rules['because'] = reasons
    return rules or None
