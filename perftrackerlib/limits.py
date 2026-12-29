#!/usr/bin/env python

"""
The worst results that are still fine. They depend on the computer and on the profile of the containers, so a suite has
a table of them:

    limits = ptResultLimits({
        "common": {"Get an order, latency*": 200},              # everywhere
        "profiles": {
            "small": {"Get an order, latency*": 100},           # with this profile, on any computer
        },
        "environments": {
            "lab-*": {                                          # on these computers, with any profile
                "common": {"Get an order, latency*": 50},
                "profiles": {
                    "small": {"Get an order, latency*": 80,     # on these computers with this profile
                              "Create an order, rate*": 4000},
                },
            },
        },
    })
    suite = ptGrowthSuite(..., limits=limits)

Every part of it is optional, and so is the table itself: a chart without a limit is only checked for its shape. The
more is known about a place, the stronger is its limit: environment and profile, environment, profile, common.

A chart is the tag of a test, or "group / tag" if two groups have the same tag. * is any text. If several names of one
section fit a chart, the last one is used. The limit is in the units of the chart: the highest result if less is better,
else the lowest one. None is no limit here.

The table can be in a file, so that it can change without the suite: ptResultLimits.load("limits.json").
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import json
import math
import platform
import re

from perftrackerlib.code import here


def _fits(pattern, text):
    return re.fullmatch('.*'.join(map(re.escape, pattern.split('*'))), text, re.DOTALL) is not None


def _dict(value, where):
    if not isinstance(value, dict) or not all(isinstance(key, str) and key for key in value):
        raise ValueError("%s must be a dict with names: %r" % (where, value))
    return value


def _sections(value, where, known):
    unknown = set(_dict(value, where)) - set(known)
    if unknown:
        raise ValueError("unknown sections of %s: %s" % (where, ', '.join(sorted(unknown))))
    return [value.get(name) or {} for name in known]


def _charts(value, where):
    for chart, limit in _dict(value, where).items():
        if limit is not None and (type(limit) not in (int, float) or not math.isfinite(limit)):
            raise ValueError("%s: the limit of '%s' must be a number or None: %r" % (where, chart, limit))
    return value


class ptResultLimits:
    """The limits of the results by the environment and the profile. See the example at the top of this file"""

    def __init__(self, data):
        self.code = here()
        # [(pattern of the environment or None, profile or None, {chart: limit})], the weakest one first
        self._layers = []
        common, profiles, environments = _sections(data, 'the limits', ('common', 'profiles', 'environments'))
        self._add(None, common, profiles, 'the limits')
        for name, own in _dict(environments, 'environments').items():
            where = "the environment '%s'" % name
            self._add(name, *_sections(own, where, ('common', 'profiles')), where)
        # An environment with a profile is stronger than all environments without one
        self._layers.sort(key=lambda layer: (layer[0] is not None, layer[1] is not None))

    def _add(self, environment, common, profiles, where):
        self._layers.append((environment, None, _charts(common, where)))
        for profile, charts in _dict(profiles, "the profiles of %s" % where).items():
            self._layers.append((environment, profile, _charts(charts, "%s, the profile '%s'" % (where, profile))))

    @classmethod
    def load(cls, path):
        """From a file with the same table in JSON"""
        with open(path, encoding='utf-8') as file:
            try:
                return cls(json.load(file))
            except ValueError as e:
                raise ValueError("%s: %s" % (path, e)) from e

    @staticmethod
    def thisEnvironment():
        """The name of this computer without its domain"""
        return platform.node().split('.')[0]

    @property
    def profiles(self):
        """The names of all profiles that have limits"""
        return {profile for _, profile, _ in self._layers if profile is not None}

    def at(self, environment=None, profile=None):
        """
        The limits of one place: a list of {chart: limit}, the weakest one first.

        environment - by default this computer
        profile     - its name, None if there is no profile
        """
        environment = self.thisEnvironment() if environment is None else environment
        return [charts for own, name, charts in self._layers if charts and
                (own is None or _fits(own, environment)) and (name is None or name == profile)]

    def of(self, tag, group='', environment=None, profile=None):
        """The limit of a chart, None if it has no limit in this place"""
        limit = None
        for charts in self.at(environment, profile):
            for name, value in charts.items():
                if self.isChart(name, tag, group):
                    limit = value
        return limit

    @staticmethod
    def isChart(name, tag, group=''):
        """Does this name of the table mean this chart?"""
        return _fits(name, tag) or _fits(name, '%s / %s' % (group, tag))
