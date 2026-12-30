#!/usr/bin/env python

"""
What a suite expects from the load of the tested system during a test, and why. A run then proves it or disproves it.

A test gives a number. An expectation says what the system should do to give it:

    from perftrackerlib.metrics.names import container, db

    ptStep("Get an order, 8 workers", ..., expect=[
        ptExpect(container("database").disk_reads < 500, because="the order is read from the cache"),
        ptExpect(db.rows_scanned.per_request < 10, because="it is found by its key"),
    ])

A guard is an expectation about the test itself. If it is disproved, then the results of the step say nothing about the
tested system, and PerfTracker shows them as not valid:

    suite.run(tests, guards=[
        ptExpect(container("client").cpu_percent < 20, because="the client must not limit the load"),
    ])

A guard with unsure=True only makes the verdict unsure: the results stay valid, for example if a limit of the tested
system is lower than it has to be. See LIMITS in perftrackerlib.guards.

`python3 -m perftrackerlib.metrics` prints all metrics. They are the series of perftrackerlib.metrics.usage, the same
that the dashboard of a run shows in Grafana. The value is the 95th percentile of the series during the load of the
step. A share is in percents: 70 means 70%.

The title of a panel and the name of its series work too: ptExpect("Rows read", "scanned", "<", 10, per_request=True).
ptGrowthSuite checks both forms before the first step, so a misprint stops the suite at once.

The verdicts: 'proved', 'disproved', and 'not_measured' if the run has no such series, for example without
--metrics-url.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import math
import operator
from dataclasses import dataclass, field
from typing import Any, Optional, Union

from perftrackerlib.code import here
from perftrackerlib.metrics.metric import ptBound

PROVED, DISPROVED, NOT_MEASURED = 'proved', 'disproved', 'not_measured'
VERDICTS = (PROVED, DISPROVED, NOT_MEASURED)

OPS = {'<': operator.lt, '<=': operator.le, '>': operator.gt, '>=': operator.ge, '=': operator.eq}

MAX_EXPECTATIONS = 50
MAX_WHAT_LEN = 200
MAX_UNIT_LEN = 40
MAX_BECAUSE_LEN = 500

# How Grafana names the units of the panels, and how a person reads them
_UNITS = {'percentunit': '%', 'short': '', 'ops': 'per second', 'iops': 'per second', 'Bps': 'bytes per second',
          'pps': 'packets per second', 's': 'seconds'}
PER_REQUEST = 'per request'


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


@dataclass
class ptExpect:
    """
    ptExpect(db.rows_scanned.per_request < 10, because="it is found by its key"), or with the names as texts:

    panel       - title of a panel of the load: 'CPU: server', 'Disk requests: database', 'Rows read', 'Cache'
    series      - name of its series: 'user', 'reads', 'scanned', 'cache hits'
    op          - '<', '<=', '>', '>=' or '='
    bound       - a number, in the unit of the series. A share is in percents
    because     - the reason. It is the model of the author: when the expectation is disproved, it says what is wrong
    per_request - divide the value by the rate of the step, so the bound is for one request. The rate is the highest
                  `loops` of the results of the step, divided by its time
    unsure      - only for a guard: if it is disproved, the results are still valid, and the verdict is unsure
    """

    panel: Union[ptBound, str]
    series: str = ""
    op: str = ""
    bound: Optional[float] = None
    because: str = ""
    per_request: bool = False
    unsure: bool = False
    # Where the suite has written it. PerfTracker shows this code
    code: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        self.code = self.code or here()
        if isinstance(self.panel, ptBound):
            _check(not self.series and not self.op and self.bound is None and not self.per_request,
                   "a metric with a bound needs only the reason: ptExpect(db.commits > 100, because=\"...\")")
            _check(isinstance(self.because, str) and self.because.strip(),
                   "write why you expect it: ptExpect(..., because=\"...\")")
            metric, self.op, self.bound = self.panel.metric, self.panel.op, self.panel.number
            self.panel, self.series, self.per_request = metric.panel, metric.series, metric.is_per_request
        for name in ('panel', 'series'):
            value = getattr(self, name)
            _check(isinstance(value, str) and value.strip(), "the %s of an expectation is empty: %r" % (name, value))
        _check(self.op in OPS, "the op of an expectation must be one of %s: %r" % (' '.join(OPS), self.op))
        _check(_number(self.bound), "the bound of an expectation must be a number: %r" % (self.bound,))
        _check(isinstance(self.because, str), "the reason of an expectation must be a text: %r" % (self.because,))

    @property
    def what(self):
        return '%s: %s%s' % (self.panel.strip(), self.series.strip(), ', ' + PER_REQUEST if self.per_request else '')

    def judge(self, usage=None, rate=None, guard=False):
        """
        Returns the expectation with its verdict, as a server needs it.

        usage - {(panel, series): (value, unit)} of the step, see perftrackerlib.metrics.usage.values(). None if the
                load is not measured yet. A third item is a text that explains the value
        rate  - requests per second of the step, for per_request
        """
        value, unit, *texts = (usage or {}).get((self.panel.strip(), self.series.strip()), (None, ''))
        if value is not None and self.per_request:
            value = value / rate if rate else None
            if 'per second' in unit:
                unit = unit.replace('per second', PER_REQUEST)
            else:
                unit = (unit + ' ' + PER_REQUEST).strip()
        if value is not None and not math.isfinite(value):
            value = None
        if value is None:
            verdict = NOT_MEASURED
        else:
            verdict = PROVED if OPS[self.op](value, self.bound) else DISPROVED
        because = '. '.join(text for text in [self.because.strip()] + texts if text)
        found = {'what': self.what[:MAX_WHAT_LEN], 'op': self.op, 'bound': self.bound, 'unit': unit[:MAX_UNIT_LEN],
                 'because': because[:MAX_BECAUSE_LEN], 'guard': bool(guard), 'value': value, 'verdict': verdict}
        return {**found, 'unsure': True} if guard and self.unsure else found


def unitOf(grafana_unit):
    """The unit of a series as a person reads it: 'percentunit' -> '%'"""
    return _UNITS.get(grafana_unit, grafana_unit)


def judge(expect, guards, usage=None, rate=None):
    """The expectations of a step and the guards of the run with their verdicts, for ptTest. None if there are none"""
    found = [e.judge(usage, rate) for e in expect or ()] + [e.judge(usage, rate, guard=True) for e in guards or ()]
    return checkExpectations(found)


def checkExpectations(expectations):
    """Checks the expectations of a test, and returns them as the server needs them. See ptTest"""
    if expectations is None or expectations == []:
        return None
    _check(isinstance(expectations, list) and all(isinstance(e, dict) for e in expectations),
           "expectations must be a list of dicts, see perftrackerlib.expect: %r" % (expectations,))
    _check(len(expectations) <= MAX_EXPECTATIONS, "a test can have at most %d expectations" % MAX_EXPECTATIONS)
    for e in expectations:
        _check(isinstance(e.get('what'), str) and e['what'].strip() and len(e['what']) <= MAX_WHAT_LEN,
               "an expectation needs 'what', a text up to %d characters: %r" % (MAX_WHAT_LEN, e))
        _check(e.get('op') in OPS, "the op of an expectation must be one of %s: %r" % (' '.join(OPS), e))
        _check(_number(e.get('bound')), "the bound of an expectation must be a number: %r" % (e,))
        _check(e.get('value') is None or _number(e['value']), "the value of an expectation must be a number: %r" % (e,))
        _check(e.get('verdict', NOT_MEASURED) in VERDICTS,
               "the verdict of an expectation must be one of %s: %r" % (', '.join(VERDICTS), e))
        _check(not e.get('unsure') or e.get('guard'), "only a guard can be unsure: %r" % (e,))
        _check((e.get('value') is None) == (e.get('verdict', NOT_MEASURED) == NOT_MEASURED),
               "only an expectation that is not measured has no value: %r" % (e,))
        for name, limit in (('unit', MAX_UNIT_LEN), ('because', MAX_BECAUSE_LEN)):
            _check(isinstance(e.get(name, ''), str) and len(e.get(name, '')) <= limit,
                   "the %s of an expectation must be a text up to %d characters: %r" % (name, limit, e))
    return [{'what': e['what'].strip(), 'op': e['op'], 'bound': e['bound'], 'unit': e.get('unit', ''),
             'because': e.get('because', ''), 'guard': bool(e.get('guard')), 'value': e.get('value'),
             'verdict': e.get('verdict', NOT_MEASURED), **({'unsure': True} if e.get('unsure') else {})}
            for e in expectations]


def summary(expectations):
    """What is wrong, in words, for the log: ['CPU: client: throttled is 12 %, expected = 0']"""
    return ['%s%s is %.4g%s, expected %s %g%s' % (
        'guard: ' if e['guard'] else '', e['what'], e['value'], (' ' + e['unit']).rstrip(), e['op'], e['bound'],
        ', because ' + e['because'] if e.get('unsure') and e['because'] else '')
        for e in expectations or () if e['verdict'] == DISPROVED]
