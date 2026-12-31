from __future__ import print_function, absolute_import

# -*- coding: utf-8 -*-
__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2018, The PerfTracker project"
__license__ = "MIT"

import sys
import os
import mimetypes
import optparse
import platform
import requests
import json
import math
import datetime
import uuid
import inspect
import itertools
import logging
import shlex
import shutil
import subprocess
import bz2
import dataclasses
import random
import re
import time
import citizenshell
import ast
from dataclasses import dataclass
from math import sqrt
from typing import Optional
from dateutil import parser

from optparse import OptionParser, OptionGroup

from perftrackerlib import __version__ as LIB_VERSION
from perftrackerlib import heartbeat as pt_heartbeat
from perftrackerlib import lock as pt_lock
from perftrackerlib.code import ptCode, here
from perftrackerlib.expect import checkExpectations
from perftrackerlib.redact import ptRedact
from perftrackerlib.suite_info import ptSuiteInfo
from perftrackerlib.helpers.tee import Tee
from perftrackerlib.helpers.decorators import cached_property
from perftrackerlib.helpers.ptshell import ptShell, ptShellFromFile

from dateutil.tz import tzlocal
from collections import OrderedDict

if sys.version_info >= (3, 0):
    import http.client as httplib
else:
    import httplib

API_VER = '1.0'
PT_SERVER_DEFAULT_URL = "http://127.0.0.1:9000"

# The longest texts that the server can store, it refuses the whole job if one of them is longer
MAX_TEXT_LEN = 1024
MAX_ARTIFACT_NAME_LEN = 128
MAX_CONFIGS = 64  # of a job
MAX_ARTIFACT_DESCRIPTION_LEN = 256
# The server shows the logs of a test in the sidebar of its result, and stores them for this time
LOG_KINDS = {'server': 'server_log', 'client': 'client_log'}
LOG_TTL_DAYS = 90

# The server refuses a job with another uid or with more dashboards
DASHBOARD_UID_RE = re.compile(r'[A-Za-z0-9_-]{1,40}')
MAX_VOLUME_VALUES = 32  # of setVolume(), the server takes no more
MAX_DASHBOARDS = 20
MAX_NOTES = 20  # of a job, and of each test
MAX_NOTE_LEN = 10000

# (connect, read) timeouts in seconds: a server that doesn't answer must not hang the suite forever
PT_SERVER_TIMEOUT_SEC = (10, 300)

TEST_STATUSES = ['NOTTESTED', 'SKIPPED', 'INPROGRESS', 'SUCCESS', 'FAILED']


def pt_float(value):
    if value > 100 or value < -100:
        return int(round(value))

    val = abs(float(value))
    if val < 0.00000001:
        return 0

    thr = 100
    prec = 0
    while val < thr:
        prec += 1
        thr /= 10.0
    fmt = "%." + str(prec) + "f"
    return float(fmt % (val)) * (1 if value > 0 else -1)


def get_timestamp_from_datetime(time):
    assert isinstance(time, datetime.datetime)
    if time.tzinfo is None:
        time = time.replace(tzinfo=tzlocal())
    return int(time.timestamp() * 1000)


class ptRuntimeException(Exception):
    pass


def _check(condition, message):
    """Like assert, but it also works with python -O"""
    if not condition:
        raise AssertionError(message)


class ptJsonEncoder(json.JSONEncoder):
    def default(self, obj):
        j = OrderedDict()
        if not inspect.isclass(type(obj)):
            return json.dumps(obj)
        if isinstance(obj, datetime.datetime):
            # A time without a time zone is local
            return (obj if obj.tzinfo else obj.replace(tzinfo=tzlocal())).isoformat()
        if isinstance(obj, uuid.UUID):
            return str(obj)

        for key in obj.__dict__.keys():
            if key.startswith("_"):
                continue
            val = obj.__dict__[key]
            if val is None or not val:
                continue
            if isinstance(val, str):
                try:
                    val = val.decode(errors='ignore').encode('utf-8')
                except AttributeError as e:
                    pass
                if key in getattr(obj, '_cut_texts', ()):
                    val = val[:MAX_TEXT_LEN]
            j[key] = val
        return j

    @staticmethod
    def pretty(obj):
        return json.dumps(obj, cls=ptJsonEncoder, sort_keys=True, indent=4, separators=(',', ': '))


class ptServer:
    def __init__(self, pt_server_url=None, timeout=PT_SERVER_TIMEOUT_SEC):
        """
        timeout - the timeout of the requests (sec), or a tuple of the connect and read timeouts
        """
        if pt_server_url is None:
            pt_server_url = PT_SERVER_DEFAULT_URL
        self._timeout = timeout
        self.url = None
        self.api_url = None
        self.setUrl(pt_server_url)

    def setUrl(self, pt_server_url):
        if not pt_server_url.startswith("http"):
            logging.debug("adding http:// prefix to server url: %s" % pt_server_url)
            pt_server_url = "http://%s" % pt_server_url
        self.url = pt_server_url.rstrip("/")
        self.api_url = "%s/api/v%s" % (self.url, API_VER)

    def getProjectId(self, project_name):
        if not project_name:
            return None

        resp = self.get("/0/project/")

        if resp.status_code != httplib.OK:
            raise ptRuntimeException("can't get the list of existing projects: %d, %s" %
                                     (resp.status_code, resp.text))

        for project_json in resp.json:
            if project_json['name'] == project_name:
                return project_json['id']

        msg = "\n".join(["project name validation failed, project '%s' doesn't exist" % project_name,
                         "available projects are: %s" % (", ".join(["'%s'" % p['name'] for p in resp.json]))])
        raise ptRuntimeException(msg)

    def _http_request(self, method, url, decode_json=True, *args, **kwargs):

        url = "%s/%s" % (self.api_url, url.lstrip("/"))

        logging.debug("%s %s ..." % (method, url))

        # FIXME: handle retry
        headers = {'Content-Type': 'application/json'} if method == "GET" else {}
        kwargs.setdefault('timeout', self._timeout)
        try:
            response = requests.__dict__[method](url, headers=headers, *args, **kwargs)
        except requests.exceptions.RequestException as e:
            raise ptRuntimeException(str(e))

        if decode_json or response.status_code != httplib.OK:
            text = response.text.encode(response.encoding if response.encoding else 'utf-8', 'strict')
            text = text.decode('utf-8', 'strict')
            try:
                j = json.loads(text)
                response.json = j
            except ValueError as e:
                if response.status_code == httplib.OK:
                    raise ptRuntimeException("%s\nresponse:%s" % (str(e), str(text.encode('utf-8'))))
                # E.g. an HTML page of a proxy: the caller needs the status, not an error of the json parser
                response.json = {'message': text}

        if response.status_code == httplib.OK:
            if logging.getLogger().isEnabledFor(logging.DEBUG):
                if decode_json:
                    logging.debug("%s %s ... response:\n%s" % (method, url, ptJsonEncoder.pretty(j)))
                else:
                    logging.debug("%s %s ... response size %d" % (method, url, len(response.content)))
        else:
            logging.error("%s %s status: %s, message: %s" %
                          (method, url, response.status_code, text))

        return response

    def post(self, url, decode_json=True, *args, **kwargs):
        return self._http_request('post', url, decode_json=decode_json, *args, **kwargs)

    def get(self, url, decode_json=True, *args, **kwargs):
        return self._http_request('get', url, decode_json=decode_json, *args, **kwargs)

    def delete(self, url, decode_json=True, *args, **kwargs):
        return self._http_request('delete', url, decode_json=decode_json, *args, **kwargs)

    def patch(self, url, decode_json=True, *args, **kwargs):
        return self._http_request('patch', url, decode_json=decode_json, *args, **kwargs)


class ptArtifact:
    def __init__(self, pt_server=None, uuid1=None, filename='', description='', ttl_days=None,
                 mime=None, inline=None, compression=None, linked_uuids=None, validate=True, kind=None):
        """
        ttl_days, mime, inline, compression - None means the default of the server for a new artifact (180 days,
                      guessed from the file name, False, False), and no change for an existing one
        kind        - 'server_log' or 'client_log' for a log of a test, see ptSuite.attachTestLog()
        """
        assert isinstance(pt_server, ptServer)
        assert linked_uuids is None or type(linked_uuids) is list

        self.uuid = uuid1 if uuid1 else uuid.uuid1()
        self.mime = mime  # None means auto
        self.size = 0
        self.filename = filename
        self.description = description
        self.ttl_days = ttl_days
        self.uploaded_dt = datetime.datetime.now()
        self.expires_dt = datetime.datetime.now() + datetime.timedelta(days=180 if ttl_days is None else ttl_days)
        self.inline = inline
        self.compression = compression
        self.kind = kind
        self.linked_uuids = set([str(u) for u in linked_uuids]) if linked_uuids else set()
        self.unlinked_uuids = set()
        self._redact = None  # ptRedact: the suite sets it, then the paths of this computer are hidden in a text file

        self._pt_server = pt_server
        self._url_list = "/0/artifact/"
        self._url = "/0/artifact/%s" % (self.uuid)
        self._url_download = "/0/artifact_content/%s" % (self.uuid)

        if validate:
            self.validate()

    def validate(self):
        _check(self._pt_server is not None, "the artifact needs a ptServer")

    def delete(self):
        return self._pt_server.delete(self._url)

    def info(self):
        return self._pt_server.get(self._url)

    def link(self, uuids):
        assert type(uuids) is list
        uuids = [str(u) for u in uuids]
        self.linked_uuids |= set(uuids)
        self.unlinked_uuids -= set(uuids)
        data = {'linked_uuids': json.dumps(list(self.linked_uuids))}
        return self._pt_server.post(self._url, data=data)

    def unlink(self, uuids):
        assert type(uuids) is list
        uuids = [str(u) for u in uuids]
        self.linked_uuids -= set(uuids)
        self.unlinked_uuids |= set(uuids)
        data = {'unlinked_uuids': json.dumps(list(self.unlinked_uuids))}
        return self._pt_server.post(self._url, data=data)

    def _fields(self):
        """
        Returns what update() and upload() send. A field that is None or empty is not sent, so the server keeps what
        it has
        """
        return {'description': self.description or None, 'ttl_days': self.ttl_days, 'mime': self.mime,
                'filename': self.filename or None, 'inline': self.inline, 'compression': self.compression,
                'kind': self.kind,
                'linked_uuids': json.dumps(list(self.linked_uuids)),
                'unlinked_uuids': json.dumps(list(self.unlinked_uuids))
                }

    def update(self):
        """Changes the attributes of an uploaded artifact"""
        assert self.uuid is not None

        data = self._fields()
        del data['compression']  # the file on the server stays as it is
        return self._pt_server.post(self._url, data=data)

    def upload(self, filepath):
        assert self.uuid is not None

        if not self.filename:
            self.filename = os.path.basename(filepath)

        redact = self._redact if self._redact and ptRedact.isText(self.mime, self.filename) else None
        with open(filepath, 'rb') as f:
            parts = iter(lambda: f.read(2 ** 20), b'')
            if redact:
                stream = redact.stream(binary=True)
                parts = itertools.chain((stream.feed(part) for part in parts), (stream.flush() for _ in (0,)))
            if self.compression:
                # In parts: a large file is not in the memory together with its compressed copy
                compressor = bz2.BZ2Compressor()
                parts = [compressor.compress(part) for part in parts]
                data = b''.join(parts + [compressor.flush()])
            else:
                data = b''.join(parts)

        files = {'file': data}

        return self._pt_server.post(self._url, files=files, data=self._fields())

    def list(self, limit=10, offset=0):
        """Returns the response and not more than 'limit' artifacts, without the first 'offset' ones"""
        resp = self._pt_server.get(self._url_list)
        if resp.status_code != httplib.OK:
            return resp, []

        ret = []

        def _bool(val):
            return val in ("True", "true", True, "Yes", "yes", "y", 1)

        for item in resp.json[offset:offset + limit if limit else None]:
            a = ptArtifact(self._pt_server, uuid1=item['uuid'])
            a.ttl_days = int(item['ttl_days'])
            a.description = item['description']
            a.uploaded_dt = parser.parse(item['uploaded_dt'])
            a.expires_dt = parser.parse(item['expires_dt'])
            a.mime = item['mime']
            a.filename = item['filename']
            a.size = int(item['size'])
            a.inline = _bool(item['inline'])
            a.compression = _bool(item['compression'])
            ret.append(a)

        return resp, ret

    def download(self, filepath=None):
        resp = self._pt_server.get(self._url_download, decode_json=False)
        if resp.status_code == httplib.OK:
            if filepath is not None:
                f = open(filepath, 'wb')
                f.write(resp.content)
                f.close()
        return resp


# The default thresholds are in the server: 20% for the shapes, 0% for the limits
_GROWTH_RE = re.compile(r'flat|linear-growing|linear-stick|zero|(below|above)-(-?\d+(\.\d+)?)')
MAX_THRESHOLD = 1000


def expectedGrowth(growth, threshold=None, strict=False, tolerance=None, limit=None, less_better=False):
    """
    Checks how the values of a chart are expected to change, and returns it as the server needs it. See ptTest

        expectedGrowth('flat', 10)               # {'growth': 'flat', 'threshold': 10}
        expectedGrowth('flat', 10, strict=True)  # {'growth': 'flat', 'threshold': 10, 'strict': True}
        expectedGrowth('flat', tolerance=0)      # {'growth': 'flat', 'tolerance': 0}
        expectedGrowth('flat', limit=50)         # {'growth': 'flat', 'limit': 50}
        expectedGrowth(None, limit=50, less_better=True)  # {'growth': 'below-50', 'tolerance': 0}

    Returns None if nothing is expected. Raises AssertionError if there is no such growth
    """
    _check(isinstance(strict, bool), "strict must be True or False: %r" % (strict,))
    _check(limit is None or (type(limit) in (int, float) and math.isfinite(limit)),
           "limit must be a number in the units of the test: %r" % (limit,))
    if growth is None and limit is not None and threshold is None and not strict and tolerance is None:
        # Nothing is known about the shape. All servers know this form
        text = '%.9f' % limit
        return {'growth': '%s-%s' % ('below' if less_better else 'above', text.rstrip('0').rstrip('.')), 'tolerance': 0}
    if growth is None:
        _check(threshold is None, "a threshold needs the expected growth, for example expected='flat'")
        _check(not strict, "strict needs the expected growth, for example expected='flat'")
        _check(tolerance is None, "a tolerance needs the expected growth, for example expected='flat'")
        return None
    _check(isinstance(growth, str) and _GROWTH_RE.fullmatch(growth),
           "expected must be flat, linear-growing, linear-stick, zero, below-X or above-X, where X is a number: %r" %
           (growth,))
    result = {'growth': growth}
    if limit is not None:
        result['limit'] = limit
    if strict:
        result['strict'] = True
    if tolerance is not None:
        _check(isinstance(tolerance, (int, float)) and not isinstance(tolerance, bool) and 0 <= tolerance <= 100,
               "tolerance must be a number of percents from 0 to 100: %r" % (tolerance,))
        result['tolerance'] = tolerance
    if threshold is None:
        return result
    _check(isinstance(threshold, (int, float)) and not isinstance(threshold, bool) and 0 <= threshold <= MAX_THRESHOLD,
           "threshold must be a number of percents from 0 to %d: %r" % (MAX_THRESHOLD, threshold))
    result['threshold'] = threshold
    return result


def expectedSpeedup(speedup):
    """
    Checks how much better the results with more workers must be, and returns it as the server needs it. See ptTest

        expectedSpeedup({8: 4, 64: 12})  # {'8': 4, '64': 12}
    """
    if speedup is None:
        return None
    _check(isinstance(speedup, dict) and speedup and all(
        type(workers) is int and workers > 1 and type(times) in (int, float) and 0 < times <= 1000000
        for workers, times in speedup.items()),
        "speedup must be like {8: 4, 64: 12}: numbers of workers from 2, and how many times better than one worker: "
        "%r" % (speedup,))
    return {str(workers): times for workers, times in speedup.items()}


LINES = ('solid', 'dashed', 'dotted')
_COLOR_RE = re.compile(r'#[0-9a-fA-F]{6}')


@dataclass(frozen=True)
class ptStyle:
    """
    How to draw the chart of a test, see `style` of ptTest, ptStep and ptResult:

        ptStyle(line='dashed')
        ptStyle(shading=True, shading_transparency=70)
        ptStyle(background='#fff4d6')

    None leaves a field to PerfTracker, and its defaults suit most charts. A user can choose something else in the
    settings of the charts on the page, and that is stronger than a style.
    """
    # 'solid', 'dashed' or 'dotted'. Solid by default
    line: Optional[str] = None
    # The filled area under the line. By default a chart has it if higher is better, and does not if less_better
    shading: Optional[bool] = None
    # '#rrggbb'. By default it is the color of the line. A chart with a color or a transparency of the shading has the
    # shading, unless shading=False
    shading_color: Optional[str] = None
    # From 0, a solid color, to 100, not visible. 85 by default
    shading_transparency: Optional[int] = None
    # What is behind the chart, '#rrggbb'. White by default
    background: Optional[str] = None
    # From 0 to 100, too. By default it is 0 if higher is better, and 80 if less_better
    background_transparency: Optional[int] = None

    def __post_init__(self):
        _check(self.line is None or self.line in LINES,
               "line must be %s or %s: %r" % (', '.join(LINES[:-1]), LINES[-1], self.line))
        _check(self.shading is None or isinstance(self.shading, bool),
               "shading must be True or False: %r" % (self.shading,))
        for name in ('shading_color', 'background'):
            value = getattr(self, name)
            _check(value is None or (isinstance(value, str) and _COLOR_RE.fullmatch(value)),
                   "%s must be a color like '#1767ab': %r" % (name, value))
        for name in ('shading_transparency', 'background_transparency'):
            value = getattr(self, name)
            _check(value is None or (type(value) is int and 0 <= value <= 100),
                   "%s must be a whole number from 0 to 100: %r" % (name, value))

    def fields(self):
        """Only what is chosen, for the server"""
        return {f.name: getattr(self, f.name) for f in dataclasses.fields(self) if getattr(self, f.name) is not None}

    def over(self, other):
        """This style, with the fields of the other one where this one has no choice"""
        return self if other is None else ptStyle(**{**other.fields(), **self.fields()})


def checkStyle(style):
    _check(style is None or isinstance(style, ptStyle),
           "style must be a ptStyle, like ptStyle(line='dashed'): %r" % (style,))


def _addNote(notes, text):
    """Adds the note to the list, if it is not there yet"""
    _check(isinstance(text, str) and text.strip(), "a note must be a text: %r" % (text,))
    text = text.strip()
    _check(len(text) <= MAX_NOTE_LEN, "a note can have up to %d characters" % MAX_NOTE_LEN)
    if text not in notes:
        _check(len(notes) < MAX_NOTES, "a job or a test can have up to %d notes" % MAX_NOTES)
        notes.append(text)


class ptTest:
    _cut_texts = ('cmdline', 'description')  # ptJsonEncoder cuts them to MAX_TEXT_LEN

    def __init__(self, tag=None, uuid1=None, group=None, binary=None, cmdline=None, description=None,
                 loops=None, scores=None, deviations=None, category=None, metrics="loops/sec",
                 links=None, attribs=None, less_better=False, errors=None, warnings=None,
                 begin=None, end=None, duration_sec=0, status='SUCCESS', validate=True, expected=None,
                 threshold=None, strict=False, style=None, speedup=None, tolerance=None, expectations=None,
                 limit=None, rules=None, background_load=None, notes=None):
        """
        tag         - keyword used to match tests results in different suites: hdd sequential read
        group       - test group: memory, disk, cpu, ...)
        binary      - test binary: hdd_seq_read.exe
        cmdline     - test command line: -f /root/file/ -O 100M -s 1
        description - test description: disk seq read test\nCreates /root/file with 100MB size
                      and do sequential read by 1MB in a loop
        scores      - test iteration scores: [12.21, 14.23, 12.94]
        deviations  - test iteration deviatons: [0.02, 0.03, 0.01]
        loops       - test loops: 1000
        category    - test category to be used in charts: 1-thread
        metrics     - test metrics: MB/s
        links       - arbitrary links to other systems:
                      {'test logs': 'http://logs.domain/231241.log', 'grafana': 'http://grafana.domain/cluster3'}
        attribs     - set of test attributes: {'version': '12.4', 'branch': 'mybranch'}
        less_better - set to True if the less is value the better
        errors      - total number or list of errors: ['failed to create a file, permission denied']
        warnings    - total number or list of warnings: ['I/O request timed out, retrying....',
                      'I/O request timed out, retrying...']
        begin       - time when the test started in datetime.datetime format
        end         - time when the test ended in datetime.datetime format
        duration_sec - test duration (sec)
        status      - test status: PASS, FAIL, SKIPPED, INPROGRESS, NOTSTARTED
        expected    - how the values of the chart of this test should change along the X axis:
                      'flat'           - they stay the same
                      'linear-growing' - they follow the line Y = k * X + c, where k is not negative
                      'linear-stick'   - they are flat in the beginning, then grow linearly
                      'zero'           - all of them are exactly 0
                      'below-100'      - all of them are 100 or less, the number can be any
                      'above-100'      - all of them are 100 or more
                      The server finds the level and the slope itself. The page of the job shows the allowed zone on the
                      chart, marks the points out of it, and has the filter "To check" for them. All the tests
                      of a chart need the same value, a server that does not know it ignores it
        threshold   - how far from the expected value a point can be, in %. By default 20 for the first three, and 0
                      for a limit. 'zero' has no threshold
        strict      - by default a point that is better than expected is fine: above the zone, or below it if
                      less_better. True marks the points on both sides. 'zero', 'below-100' and 'above-100' are always
                      checked as they are. An older server than 1.0.0-alpha.11 always marks both sides
        tolerance   - a few points may be out of the zone if the line comes back to it. They are a problem only if they
                      are this part of the results of the line or more, in %. By default 5. The last point alone is
                      fine too, the next one can be in the zone again. Always a problem are the 3 last points together,
                      and a point that is 3 times worse than expected. 0 marks every point out of the zone. It needs
                      PerfTracker 1.0.0-alpha.16, an older server ignores it and marks every point
        limit       - the worst result that is still fine, in the units of the test: the highest one if less_better,
                      else the lowest one. `expected` alone checks only the shape of the chart, so a result can be slow
                      everywhere and still as expected. One result over the limit is a problem. With `expected` it needs
                      PerfTracker 1.0.0-alpha.19, an older server ignores it then. See perftrackerlib.limits for the
                      limits of different computers and profiles
        speedup     - how many times better than with one worker the result must be with more workers: {8: 4, 64: 12}
                      means at least 4 times better with 8 workers, and 12 times with 64. Better is a higher result,
                      or a lower one if less_better. The server compares the tests with the same tag but for the number,
                      like 'Read, 1 worker' and 'Read, 8 workers', at each category, and marks the points that are
                      not good enough. Give the same dict to all of them. 'threads', 'clients' and so on work too.
                      There is no default. A server that does not know it ignores it
        style       - how to draw the chart of this test, instead of the defaults of PerfTracker:
                      ptStyle(line='dashed'). The latest test of a line on a chart decides. A server
                      that does not know it ignores it
        expectations - what the suite expects from the load of the tested system during the test, with the verdicts:
                      the answer of perftrackerlib.expect.judge(). ptGrowthSuite sets it from ptStep(expect=...) and
                      run(guards=...). It needs PerfTracker 1.0.0-alpha.17, an older server ignores it
        rules       - what the suite expects in numbers: how much slower with more data, what more workers give, how
                      many connections it holds, how many errors are allowed. The answer of
                      perftrackerlib.rules.expectedRules(). It needs PerfTracker 1.0.0-alpha.21, an older server
                      ignores it
        background_load - if the tested system was quiet before the test, the answer of
                      perftrackerlib.settle.ptQuietWatch.wait(). ptGrowthSuite sets it. The same servers know it

        notes       - what a reader of this result should know, a list of texts in Markdown: ['the cache was cold'].
                      See addNote()

        seq_num is the number of the test in the job, ptSuite.addTest() sets it. The server shows the charts of a job
        in the order of the numbers of their first tests. To choose another order, set it before addTest()
        """

        self.seq_num = None
        self.uuid = uuid1 if uuid1 else uuid.uuid1()
        self.tag = tag
        self.group = group
        self.binary = binary
        self.cmdline = cmdline
        self.description = description
        self.scores = [pt_float(s) for s in scores] if scores else []
        self.loops = loops
        self.deviations = [pt_float(d) for d in deviations] if deviations else []
        self.category = category
        self.metrics = metrics
        self.links = links if links else {}
        self.attribs = attribs if attribs else {}
        self.less_better = less_better
        self.errors = errors
        self.warnings = warnings
        self.begin = begin if begin else datetime.datetime.now()
        self.end = end if end else datetime.datetime.now()
        self.duration_sec = int(duration_sec)
        self.status = status
        self.expected = expectedGrowth(expected, threshold, strict, tolerance, limit, less_better)
        self.speedup = expectedSpeedup(speedup)
        self.expectations = checkExpectations(expectations)
        self.rules = rules
        self.background_load = background_load
        self.notes = []
        for note in [notes] if isinstance(notes, str) else notes or []:
            self.addNote(note)
        checkStyle(style)
        # A dict: ptJsonEncoder skips False and 0 of an object
        self.style = style.fields() or None if style else None

        self._code = here()  # ptGrowthSuite knows better, and removes it
        self._auto_end = end
        self._auto_begin = begin
        self._run_begin = None  # of the first execute()

        if validate:
            self.validate()

    def __eq__(self, other):
        """The same test: its results can be added to the results of the other one"""
        if not isinstance(other, ptTest):
            return NotImplemented
        attributes = ["tag", "group", "category", "metrics", "less_better"]
        return all(map(lambda attr: getattr(self, attr) == getattr(other, attr),
                       attributes))

    # A test changes while it runs, so in a set or as a key of a dict it is this very object
    __hash__ = object.__hash__

    def validate(self):
        _check(self.tag is not None, "the test needs a tag")
        _check(self.links is None or type(self.links) is dict, "links must be a dict")
        _check(self.attribs is None or type(self.attribs) is dict, "attribs must be a dict")
        _check(self.errors is None or type(self.errors) in (int, list), "errors must be a number or a list")
        _check(self.warnings is None or type(self.warnings) in (int, list), "warnings must be a number or a list")
        _check(self.scores is None or type(self.scores) is list, "scores must be a list")
        _check(self.loops is None or type(self.loops) is int, "loops must be an integer")
        _check(self.deviations is None or type(self.deviations) is list, "deviations must be a list")
        _check(not self.deviations or (self.scores is not None and len(self.scores) == len(self.deviations)),
               "every score needs its deviation")
        _check(self.begin is None or type(self.begin) is datetime.datetime, "begin must be a datetime")
        _check(self.end is None or type(self.end) is datetime.datetime, "end must be a datetime")
        _check(self.duration_sec is None or type(self.duration_sec) is int, "duration_sec must be an integer")
        _check(self.status in TEST_STATUSES, "status must be one of %s" % ", ".join(TEST_STATUSES))

    def __repr__(self):
        return "ptTest('%s', group='%s', category='%s' scores=%s, duration_sec=%.1f, less_better=%s, status=%s)" % \
               (self.tag, self.group, self.category, str(self.scores),
                self.duration_sec, str(self.less_better), self.status)

    def execute(self, cmdline=None, shell=None, exc_on_err=False, log_file=None):
        """
        Simple test executor. While it works, the page of the job shows this test as the running one.

        shell - Shell instance where to execute the test, keep None for local launch: '192.168.0.100'
        path - path to search tests (list): ['/tmp/tests', '/opt/tests/bin/']
        """

        if shell is None:
            shell = ptShell()
        if not (isinstance(shell, ptShell) or isinstance(shell, ptShellFromFile)):
            raise ptRuntimeException("shell argument must be an instance of the Shell class, got: " + str(type(shell)))

        if cmdline is None:
            cmdline = self.cmdline
        if cmdline is None:
            raise ptRuntimeException("execute() must be supplied with the 'cmdline' argument, got None")

        pt_heartbeat.testMayStart()
        if self._auto_begin is None:
            self.begin = datetime.datetime.now()

        # The time of a test with several iterations counts from the first one
        if self._run_begin is None:
            self._run_begin = datetime.datetime.now().astimezone().isoformat()
        running = None
        if self.tag:
            # self.cmdline goes to the server with the results anyway, the argument can have secrets
            running = {'tag': str(self.tag), 'group': self.group or '',
                       'category': str(self.category) if self.category is not None else '',
                       'description': self.description or '', 'cmdline': self.cmdline or '', 'begin': self._run_begin}
        with pt_heartbeat.executing(running):
            status, out, err = shell.execute(cmdline, raise_exc=exc_on_err)
        if log_file:
            logging.debug("Storing the output to: %s" % log_file)
            lf = open(log_file, "a")
            if out:
                lf.write("=============== stdout =================\n\n")
                lf.write(out)
            if err:
                lf.write("=============== stderr =================\n\n")
                lf.write(err)
            lf.close()

        if self._auto_end is None:
            self.end = datetime.datetime.now()

        return status, out, err

    def addNote(self, text):
        """
        Leaves a note about this result on its page, Markdown: test.addNote("The cache was cold, see `warmup.log`").
        Call it before ptSuite.addTest(). It needs a server since 1.0.0-alpha.25, an older one ignores it.
        """
        _addNote(self.notes, text)

    def add_score(self, score):
        if isinstance(score, list):
            for s in score:
                self.scores.append(pt_float(s))
        else:
            self.scores.append(pt_float(score))

    def add_deviation(self, dev):
        self.deviations.append(pt_float(dev))

    def add_artifact(self, artifact):
        assert isinstance(artifact, ptArtifact)
        artifact.link([self.uuid])


class ptEnvNode:
    def __init__(self, name=None, version=None, node_type=None, ip=None, hostname=None, params=None,
                 cpus=0, cpus_topology=None, cpu_info=None, ram_info=None,
                 ram_mb=0, ram_gb=0, disk_gb=0, links=None, scan_info=False,
                 ssh_user=None, ssh_password=None, validate=True, disk_iops=None, disk_mbps=None, software=None,
                 disk_read_iops=None, disk_write_iops=None):
        """
        disk_iops and disk_mbps are the limits of the disk of the node: operations per second and MB per second, for the
        reads and for the writes each. None means no limit. A server that does not know them ignores them

        disk_read_iops and disk_write_iops are for a disk that has different limits, instead of disk_iops. Of a host
        they are what its disk can do

        software is what is installed on the node, with the versions: {'PostgreSQL': '18.7'}. The server shows it next
        to the node. To add a file of the node, for example the configuration of its database, see ptSuite.attachFile()
        """
        self.name = name
        self.version = version
        self.node_type = node_type
        self.ip = ip
        self.ssh_user = ssh_user
        self._ssh_password = ssh_password
        self.hostname = hostname
        self.uuid = uuid.uuid1()

        self.params = params
        self.cpus = cpus
        self.cpus_topology = cpus_topology
        self.cpu_info = cpu_info
        self.ram_info = ram_info

        self.ram_mb = ram_mb if ram_mb else ram_gb * 1024
        self.disk_gb = disk_gb
        self.disk_iops = disk_iops
        self.disk_read_iops = disk_read_iops
        self.disk_write_iops = disk_write_iops
        self.disk_mbps = disk_mbps

        self.links = links if links else {}
        self.software = dict(software) if software else {}
        if validate:
            self.validate()

        self.children = []  # start with x to show children in the end of prettified json

        self._scan_info = scan_info
        if self._scan_info and self._shell:
            if not self.hostname:
                self.hostname = self._shell.os_info.hostname
            if not self.ram_mb:
                self.ram_mb = int(round(self._shell.hw_info.ram_kb / 1024, 0))
            if not self.cpus:
                self.cpus = self._shell.hw_info.cpu_count
            if not self.cpus_topology:
                self.cpus_topology = self._shell.hw_info.cpu_topology
            if not self.cpu_info:
                self.cpu_info = self._shell.hw_info.cpu_info
            if not self.version:
                self.version = "%s %s" % (self._shell.os_info.family, self._shell.os_info.version)

    @property
    def ssh_password(self):
        """Is used to scan the node only. It is never sent to the server, and is not in the json of the job"""
        return self._ssh_password

    @ssh_password.setter
    def ssh_password(self, value):
        self._ssh_password = value

    @cached_property
    def _shell(self):
        if self.ip in (None, "127.0.0.1", "localhost"):
            return ptShell(citizenshell.LocalShell())
        if self.ssh_user:
            return ptShell(
                citizenshell.SecureShell(hostname=self.ip, username=self.ssh_user, password=self.ssh_password))
        return None

    def validate(self):
        _check(self.name is not None, "the node needs a name")
        _check(self.cpus is None or type(self.cpus) is int, "cpus must be an integer")
        _check(self.ram_mb is None or type(self.ram_mb) is int, "ram_mb must be an integer")
        _check(self.disk_gb is None or type(self.disk_gb) is int, "disk_gb must be an integer")
        for key in ('disk_iops', 'disk_read_iops', 'disk_write_iops'):
            _check(getattr(self, key) is None or type(getattr(self, key)) is int, "%s must be an integer" % key)
        _check(self.disk_iops is None or (self.disk_read_iops is None and self.disk_write_iops is None),
               "use disk_iops, or disk_read_iops and disk_write_iops")
        _check(self.disk_mbps is None or type(self.disk_mbps) is int, "disk_mbps must be an integer")
        _check(self.links is None or type(self.links) is dict, "links must be a dict")
        _check(all(isinstance(text, str) for item in self.software.items() for text in item),
               "software must be a dict of names and versions, both are texts")

    def addNode(self, node):
        assert isinstance(node, ptEnvNode)
        self.children.append(node)
        return node


class ptHost(ptEnvNode):
    def __init__(self, name=None, model=None, hw_uuid=None, serial_num=None, numa_nodes=None, vendor=None, **kwargs):
        ptEnvNode.__init__(self, name=name, **kwargs)
        self.node_type = "Host"
        self.vendor = vendor
        self.numa_nodes = numa_nodes
        self.model = model
        self.hw_uuid = hw_uuid
        self.serial_num = serial_num

        if self._scan_info and self._shell:
            if not self.vendor:
                self.vendor = self._shell.hw_info.vendor
            if not self.model:
                self.model = self._shell.hw_info.model
            if not self.hw_uuid:
                self.hw_uuid = self._shell.hw_info.uuid
            if not self.serial_num:
                self.serial_num = self._shell.hw_info.serial

    @classmethod
    def local(cls, name=None, **kwargs):
        """
        The computer that runs this code, with its OS and hardware. The arguments are the same as in ptHost, and are
        stronger than what is found.

        Unlike scan_info=True, it does not send the identifiers of the hardware: hw_uuid is made of a hash, and
        serial_num is empty. hw_uuid is the same for all runs on this computer.
        """
        hw = ptShell().hw_info
        hostname = platform.node()
        found = {
            'hostname': hostname,
            'hw_uuid': str(uuid.uuid5(uuid.NAMESPACE_OID, hw.machine_id or hostname)),
            'version': _localOs(),
            'vendor': hw.vendor,
            'model': hw.model,
            'cpus': hw.cpu_count or os.cpu_count(),
            'cpus_topology': hw.cpu_topology,
            'cpu_info': hw.cpu_info,
            'disk_gb': int(shutil.disk_usage(os.path.abspath(os.sep)).total / 1e9),
        }
        if not kwargs.get('ram_gb'):
            found['ram_mb'] = int(round(hw.ram_kb / 1024))
        found.update(kwargs)
        return cls(name or hostname.split('.')[0], **found)


def _localOs():
    """The name of the OS, its kernel and architecture: 'Ubuntu 24.04.4 LTS, 6.8.0-60-generic x86_64'"""
    name = platform.system()
    if name == 'Darwin':
        name = 'macOS %s' % platform.mac_ver()[0]
    elif name == 'Linux':
        try:
            with open('/etc/os-release') as f:
                name = next((line.split('=', 1)[1].strip().strip('"\'') for line in f
                             if line.startswith('PRETTY_NAME=')), name)
        except OSError:
            pass
    return '%s, %s %s' % (name, platform.release(), platform.machine())


# The virtual machines of Docker by the name that the machine has in `docker info`, the first match counts
_DOCKER_VMS = (('colima', 'Colima'), ('docker-desktop', 'Docker Desktop'), ('orbstack', 'OrbStack'),
               ('lima-rancher-desktop', 'Rancher Desktop'), ('lima-', 'Lima'))


class ptVM(ptEnvNode):
    def __init__(self, name=None, virt_type=None, **kwargs):
        """
        virt_type - KVM VM, ESX VM, k8s pod, docker image
        """
        ptEnvNode.__init__(self, name=name, **kwargs)
        self.node_type = virt_type

    @classmethod
    def localDocker(cls, host, nested=False, **kwargs):
        """
        The virtual machine that Docker uses on this computer: on macOS and Windows, or with Docker Desktop. Containers
        can use only its CPUs and memory. The other arguments are the same as in ptVM, and are stronger than what is
        found.

        host   - ptHost.local(). The job is linked to this host too, see ptSuite.registerHost()
        nested - True if you add the machine to the host, so that the job has all layers: the host, the machine and
                 the containers. Then the machine has only its own name, and not the hardware of the host

        Returns None if there is no such machine, then the containers use the host itself:

            host = suite.addNode(ptHost.local())
            machine = ptVM.localDocker(host, nested=True)
            docker = host.addNode(machine) if machine else host
            docker.addNode(ptVM('server', virt_type='Docker container', cpus=2, ram_gb=8))

        Without `nested` the machine is instead of the host: suite.addNode(ptVM.localDocker(host) or host)

        The `software` of the machine is the program that runs it, with its version if it is known:
        {'Colima': '0.10.3'}. The `version` is the OS inside of the machine
        """
        try:
            out = subprocess.run(['docker', 'info', '--format', '{{json .}}'], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=20).stdout
            info = json.loads(out.decode('utf-8', 'replace'))
        except (OSError, subprocess.SubprocessError, ValueError):
            return None  # no docker, or it doesn't run
        # Without a virtual machine it is the name of the host
        if not info.get('Name') or info['Name'] == platform.node():
            return None
        found = {
            'virt_type': 'Docker VM',
            'version': info.get('OperatingSystem'),
            'cpus': info.get('NCPU') or 0,
        }
        program = next((title for name, title in _DOCKER_VMS if info['Name'].startswith(name)), None)
        if program:
            version, driver = cls._dockerProgram(program, info['Name'])
            found['software'] = {program: version}
            if driver and nested:  # without `nested`, the parameters are the settings of the run
                found['params'] = 'driver=%s' % driver
            if found['version'] == program and info.get('KernelVersion'):
                # Some of them give their own name in place of the OS
                found['version'] = 'Linux %s' % info['KernelVersion']
        if not nested:
            found['cpu_info'] = host.cpu_info
        if not kwargs.get('ram_gb'):
            found['ram_mb'] = (info.get('MemTotal') or 0) // 2 ** 20
        found.update(kwargs)
        if nested:
            return cls(found.pop('name', None) or info['Name'], **found)
        vm = cls(found.pop('name', None) or '%s on %s' % (info['Name'], host.name), **found)
        vm.hw_uuid = host.hw_uuid
        return vm

    @staticmethod
    def _dockerProgram(program, machine):
        """(version, driver) of the program that runs the virtual machine of Docker, '' if they are not known. The
        driver is the hypervisor, for example QEMU: the speed of the disk depends on it"""
        def run(*command):
            try:
                out = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20).stdout
                return out.decode('utf-8', 'replace')
            except (OSError, subprocess.SubprocessError):
                return ''

        version, driver = '', ''
        if program == 'Colima':
            found = re.search(r'^colima version v?(\S+)', run('colima', 'version'), re.M)
            version = found.group(1) if found else ''
            try:
                # The machine of the profile 'x' is 'colima-x'
                status = json.loads(run('colima', 'status', '-p', machine[len('colima-'):] or 'default', '--json'))
                driver = str(status.get('driver') or '')
            except (AttributeError, ValueError):
                pass
        elif program == 'Docker Desktop':
            name = run('docker', 'version', '--format', '{{.Server.Platform.Name}}')
            found = re.search(r'^Docker Desktop v?(\d\S*)', name)
            version = found.group(1) if found else ''
        return version[:64], driver[:128]


class ptComponent(ptEnvNode):
    def __init__(self, name=None, version=None, links=None, **kwargs):
        ptEnvNode.__init__(self, name=name, version=version, links=links, **kwargs)
        self.node_type = 'service'


class ptProduct:
    def __init__(self, name="", version=None):
        self.name = name
        self.version = None if version is None else str(version)


class ptSuite:
    _cut_texts = ('cmdline',)  # ptJsonEncoder cuts it to MAX_TEXT_LEN

    def __init__(self, job_title='job title', project_name=None, cmdline=None,
                 product_name=None, product_ver=None, regression_name=None,
                 suite_name=None, suite_ver=None,
                 uuid1=None, append=False, replace=False, begin=None, end=None, links=None,
                 pt_server_url=PT_SERVER_DEFAULT_URL, save_to_file=None, heartbeat=True, live_results=True,
                 live_output=True, lock=pt_lock.HOST, redact_paths=True, description=None, source_url=None,
                 deployments=None):
        """
        job_name   - job title on portal: '[disk tests] KVM 2.6.32'
        redact_paths - hide the full paths of this computer in what goes to the server, see `redact` and redact.py
        lock       - what only one job at a time can use: 'host' (this computer, the default), 'suite' (this suite, on
                     any computers), or None. start() takes the lock and waits while another job has it. It needs the
                     heartbeat. A suite can also change `self.lock` before start(), and the user has --pt-lock
        suite_name - suite name to filter/search: 'disk tests'
        description, source_url, deployments - what the suite is, for its page: a text, a link to its code, and all
                     ptDeployment that it can run with. See perftrackerlib.suite_info, most of it is found by itself
        uuid       - unique job run uuid, pass existing one to overwrite/append data
        append     - set to True to append data to existing job data with given uuid
        begin      - time when job started (must have the datetime.datetime type)
        end        - time when job ended (must have the datetime.datetime type)
        heartbeat  - report to the server that the job is running, its progress and how it has ended, see start()
        live_results - send every test to the server soon after addTest(), needs the heartbeat. The suite still has to
                     call upload() in the end
        """

        self._seq_num = 0
        self._redact = ptRedact.local() if redact_paths else None
        self.job_title = job_title
        self.cmdline = cmdline if cmdline else " ".join(map(shlex.quote, sys.argv))
        self.project_name = project_name
        self.project_id = None
        self.product_name = product_name
        self.regression_name = regression_name
        self.product_ver = product_ver
        self.suite_name = suite_name
        self.suite_ver = suite_ver
        self.uuid = uuid1 if uuid1 else uuid.uuid1()
        self._new_uuid = None if uuid1 else self.uuid
        self.append = append
        self.replace = replace

        self._auto_end = end

        self.begin = begin if begin else datetime.datetime.now()
        self.end = end if end else datetime.datetime.now()

        self.env_nodes = []
        # The limits that the tests ran with, for the page of the job: {'name': 'small', 'about': '2 vCPU and 8 GB'}.
        # The `about` is optional. ptGrowthSuite.describe() sets it. An older server ignores it
        self.env_profile = None
        # How the product is laid out, and the settings of its parts: see setDeployment() and addConfig(). They are
        # written here before the job is sent. An older server ignores them
        self.deployment = None
        self.configs = []
        # The version of this library, and what the suite is: they are written here before the job is sent. A job from
        # a file keeps the ones of the file
        self.lib_ver = None
        self.suite_info = None
        self._info = ptSuiteInfo(description, source_url)
        self._info.setDeployments(deployments)
        self._from_json = False
        self._deployment = None
        self._configs = []  # [(ptConfig, uuid of its attached file)]
        self.volume = None  # from setVolume()
        self.links = links if links else {}

        self._id2node = {}

        self.tests = []
        self._key2test = {}
        self.planned_tests = []  # from planTests()
        self.dashboards = []  # the uids from addDashboard()
        self.notes = []  # from addNote()

        self.pt_server = ptServer(pt_server_url)
        self._save_to_file = save_to_file
        self._pt_options_added = False

        self._stdout_filename = None
        self._stderr_filename = None
        self._stdout_artifact = None
        self._stderr_artifact = None
        self._code = ptCode(self)
        self._attached = {}  # {(uuid of the job or of a node, file name): ptArtifact} from attachFile()

        self._heartbeat_enabled = heartbeat
        self._live_results = live_results
        self._live_output = live_output
        self._heartbeat = None
        self.lock = lock
        self.locked = None  # True: the job has the lock. None: no lock is asked for, or the server has no locks
        self._lock_wait = None  # while the suite waits for the lock: what the server shows as the reason
        self._current_test = None
        self._tells_tests = False
        self._uploaded = False
        self._progress = None  # (done, total, eta_sec) from setProgress()
        self._pace_begin = None  # (time, done) when the work has started
        self._pace_last = None  # (time, done) of the last change

        self.validate()

    def validate(self):
        _check(type(self.begin) is datetime.datetime, "begin must be a datetime")
        _check(type(self.end) is datetime.datetime, "end must be a datetime")
        _check(self.links is None or type(self.links) is dict, "links must be a dict")

    def __getstate__(self):
        # The job belongs to this process, a copy of the suite in another one doesn't report
        state = self.__dict__.copy()
        state['_heartbeat'] = None
        state['_heartbeat_enabled'] = False
        return state

    def start(self, lock=True):
        """
        Starts reporting to the server that the job is running. The job appears on the server at once.

        Then it takes the lock of `self.lock`, by default of this computer: if another job runs there, it waits until
        that job ends, and the server shows this job as waiting. `self.locked` tells if the job has the lock.

        handleOptions() and upload() call it, so call it only if your suite doesn't use handleOptions(), and its first
        upload() is not in the very beginning. upload() takes no lock: the tests are over there.
        """
        if self._heartbeat or not self._heartbeat_enabled or self._save_to_file or not self.project_name:
            return
        if not self.project_id:
            self.validateProjectName()
        self._heartbeat = pt_heartbeat.ptHeartbeat(self)
        self._heartbeat.start()
        if lock and self.lock and self._heartbeat.supported:
            self.locked = pt_lock.acquire(self, self.lock)

    def _setLockWait(self, message):
        """lock.py: the suite waits for a lock (the reason), or does not wait any more (None)"""
        if message != self._lock_wait:
            self._lock_wait = message
            if self._heartbeat:
                self._heartbeat.wakeStatus()

    def setProgress(self, done, total, eta_sec=None):
        """
        done    - completed amount of work in any units: tests, rounds, bytes
        total   - total amount of work in the same units
        eta_sec - remaining time (sec), by default it is estimated from the average speed

        Without this method the progress is the number of the completed tests, if the suite adds all of its tests in
        advance with the NOTTESTED status.
        """
        # In this order: the heartbeat thread needs the pace as soon as it sees the progress
        self._updatePace(float(done))
        self._progress = (float(done), float(total), eta_sec)

    def setVolume(self, values):
        """
        Tells the server how much data the tested product has now, for the details of the job. The next heartbeat sends
        it, so call it as often as you like, for example once a minute. Each call replaces the previous values.

            suite.setVolume({"Database size": (1.5, "GB"), "Tenants": 40000, "Tasks": 81200})

        values - {name: value or (value, unit)}, up to 32 of them. A value is a number or a short text. The names and
                 the texts have up to 64 characters

        The library can't measure it on its own. Do it between the tests, because a query that counts millions of rows
        spoils the results of a test. ptGrowthSuite.run() has the parameter `volume` for that.
        It needs a server since 1.0.0-alpha.11, an older one ignores it.
        """
        _check(isinstance(values, dict) and 0 < len(values) <= MAX_VOLUME_VALUES,
               "volume must be a dict with 1 to %d values" % MAX_VOLUME_VALUES)
        items = []
        for name, value in values.items():
            value, unit = value if isinstance(value, tuple) and len(value) == 2 else (value, '')
            name, unit = str(name).strip(), str(unit or '').strip()
            if isinstance(value, str):
                value = value.strip()
                is_good = 0 < len(value) <= 64
            else:
                is_good = not isinstance(value, bool)
                try:
                    # Decimal of a database driver, numpy, etc
                    value = int(value) if value == int(value) else float(value)
                except (TypeError, ValueError, OverflowError):  # also NaN and Infinity
                    is_good = False
            is_good = is_good and 0 < len(name) <= 64 and len(unit) <= 64
            _check(is_good, "wrong value of the volume: %r" % ((name, value),))
            items.append({'name': name, 'value': value, 'unit': unit})
        self.volume = {'at': datetime.datetime.now().astimezone().isoformat(), 'values': items}

    def planTests(self, tag, categories, group=None):
        """
        tag, group - the same as in the tests
        categories - categories of all the tests with this tag that the suite is going to run: ['1 thread', '2 threads']

        While the job is running, the chart of these tests has the X axis of the whole run, with the points that are
        ready. The server takes it from the last completed run of the same command, so this method is needed only for
        the first run, or if the next one is different. The plan is sent in the next upload().
        Another call with the same tag and group replaces the plan.
        """
        group = group or ''
        self.planned_tests = [p for p in self.planned_tests if (p['tag'], p['group']) != (tag, group)]
        self.planned_tests.append({'tag': tag, 'group': group, 'categories': [str(c) for c in categories]})

    def setCurrentTest(self, tag, group=None, category=None, description=None, cmdline=None):
        """
        Tells the server which test runs now, so that the page of the job shows it. ptTest.execute() does it on its own,
        so call this method only if your suite runs its tests in another way: before the test starts, and
        setCurrentTest(None) when nothing runs. The arguments are the same as in ptTest.

        Another call with the same tag, group and category, e.g. when the command line gets known, does not restart the
        time of the test.
        """
        current = None
        self._tells_tests = True
        if tag is not None:
            pt_heartbeat.testStarts()
            current = {'tag': str(tag), 'group': group or '', 'category': str(category) if category is not None else '',
                       'description': description or '', 'cmdline': cmdline or ''}
            previous = self._current_test
            same = previous and all(previous[key] == current[key] for key in ('tag', 'group', 'category'))
            if not same:
                pt_heartbeat.waitIfPaused()
            current['begin'] = previous['begin'] if same else datetime.datetime.now().astimezone().isoformat()
        self._current_test = current
        if self._heartbeat:
            self._heartbeat.wakeStatus()

    def waitIfPaused(self):
        """
        Waits while the job is paused in PerfTracker. ptTest.execute(), setCurrentTest() and upload() do it on their
        own, so call it only if your suite uses none of them between its tests
        """
        pt_heartbeat.waitIfPaused()

    def _skipPause(self, seconds):
        """The time of a pause does not count in the pace of the tests, from which the remaining time is estimated"""
        if self._pace_begin:
            self._pace_begin = (self._pace_begin[0] + seconds, self._pace_begin[1])
        if self._pace_last:
            self._pace_last = (self._pace_last[0] + seconds, self._pace_last[1])

    def _pauseAfterUpload(self):
        """A suite that does not tell when its tests start is between them after an upload, if it is not the last one"""
        done, total, _ = self._getProgress()
        is_over = total and done >= total
        if self._heartbeat and not self._tells_tests and not is_over and sys.exc_info()[0] is None:
            pt_heartbeat.testMayStart()

    def complete(self):
        """The job has done its work. Not needed if the process exits after that"""
        self._finish(pt_heartbeat.COMPLETED)

    def abort(self, reason=''):
        """The job can't go on. Not needed after an unhandled exception, but it is if you exit with sys.exit()"""
        self._finish(pt_heartbeat.ABORTED, reason)

    def cancel(self, reason=''):
        """The user has stopped the job. Not needed after Ctrl+C, SIGTERM or SIGHUP"""
        self._finish(pt_heartbeat.CANCELLED, reason)

    def _finish(self, status, reason=''):
        self.start(lock=False)
        if self._heartbeat:
            self._heartbeat.finish(status, str(reason))

    def _updatePace(self, done):
        now = time.monotonic()
        if self._pace_begin is None:
            self._pace_begin = (now, done)
        if self._pace_last is None or self._pace_last[1] != done:
            self._pace_last = (now, done)

    def _getProgress(self):
        """Returns (done, total, eta_sec), all of them are None if the progress is unknown"""
        eta_sec = None
        if self._progress:
            done, total, eta_sec = self._progress
        else:
            tests = list(self.tests)
            done = float(sum(1 for t in tests if t.status not in ('NOTTESTED', 'INPROGRESS')))
            total = float(len(tests))
            if self._pace_begin is None and not any(t.status == 'NOTTESTED' for t in tests):
                return None, None, None  # the suite adds its tests when it runs them, so the total is unknown
            self._updatePace(done)

        begin, last = self._pace_begin, self._pace_last
        if eta_sec is None and last[1] > begin[1]:
            # Until the next change the estimated end stays the same, so the remaining time goes down
            sec_per_unit = (last[0] - begin[0]) / (last[1] - begin[1])
            eta_sec = max(0, (total - last[1]) * sec_per_unit - (time.monotonic() - last[0]))
        return done, total, eta_sec

    def _canSendLiveResults(self):
        # A job with a given uuid can have the results of the previous run. They stay until the first upload() replaces
        # them
        return self._live_results and (self.append or self._uploaded or self.uuid == self._new_uuid)

    def _encodeTest(self, test):
        return self._clean(json.dumps(test, cls=ptJsonEncoder))

    @property
    def code(self):
        """The ptCode: the source code of the suite that PerfTracker shows. See perftrackerlib.code"""
        return self._code

    @property
    def redact(self):
        """
        The ptRedact that hides the full paths of this computer in everything that goes to the server or to the file of
        --pt-to-file. More paths: suite.redact.add('/mnt/data/john', 'data'). None if the paths are sent as they are
        """
        return self._redact

    @redact.setter
    def redact(self, redact):
        self._redact = redact

    def _clean(self, value):
        """The text, or the dicts and lists with texts, without the full paths of this computer"""
        return self._redact.data(value) if self._redact else value

    def _outputUrl(self):
        """Where ptHeartbeat sends the output of this process"""
        return "%s/%d/job/%s/output" % (self.pt_server.api_url, self.project_id, self.uuid)

    def _heartbeatRequest(self):
        """Returns the url and the json for ptHeartbeat"""
        done, total, eta_sec = self._getProgress()
        begin = self.begin if self.begin.tzinfo else self.begin.astimezone()
        return "%s/%d/job/%s/heartbeat" % (self.pt_server.api_url, self.project_id, self.uuid), self._clean({
            'title': self.job_title,
            'cmdline': self.cmdline,
            'suite_name': self.suite_name,
            'suite_ver': self.suite_ver,
            'lib_ver': self.lib_ver or LIB_VERSION,
            'product_name': self.product_name,
            'product_ver': self.product_ver,
            'begin': begin.isoformat(),
            'progress_done': done,
            'progress_total': total,
            'eta': eta_sec,
            'current_test': self._current_test or pt_heartbeat.executingTest(),
            'can_stop': True,  # see ptHeartbeat: the answer can tell to stop the job, or to pause it
            'can_pause': True,
            **({'volume': self.volume} if self.volume else {}),
        })

    def addNode(self, node):
        assert isinstance(node, ptEnvNode)
        self.env_nodes.append(node)
        return node

    def addLink(self, name, url):
        """
        name    - link name: 'monitoring dashboard'
        url     - link url:  'http://grafana.localdomain/host1'
        """
        self.links[str(name)] = str(url)

    def addNote(self, text):
        """
        Leaves a note about this run on the page of the job, Markdown. upload() sends it. The notes of people stay when
        the suite uploads the job again, and the ones of the suite are replaced. For a note about one result see
        ptTest.addNote(). It needs a server since 1.0.0-alpha.25, an older one ignores it.
        """
        _addNote(self.notes, text)

    def addDashboard(self, dashboard):
        """
        Sends a dashboard of Grafana to the server, which puts it into its Grafana, and links the job to it. So the
        suite needs no address and no password of Grafana. Call it at every start, after handleOptions(): the server
        does nothing if it has this version already.

            suite.addDashboard("grafana/my-product.json")

        dashboard - the JSON file of the dashboard, or its content as a dict. It must have an own "uid" and "title".
                    The link has the variables of the job: var-run is the first 8 characters of its uuid, like the
                    label `run` of ptRunMetrics

        Returns the uid. A dashboard is not a reason to stop a test, so if something is wrong, then it logs a warning
        and returns None. It needs a server since 0.5.2 or 1.0.0-alpha.3.
        """
        if self._save_to_file or not self.project_name:
            return None
        name = dashboard if isinstance(dashboard, (str, os.PathLike)) else 'of the suite'
        try:
            if not isinstance(dashboard, dict):
                with open(dashboard, encoding='utf-8') as f:
                    dashboard = json.load(f)
            uid = dashboard.get('uid') if isinstance(dashboard, dict) else None
            if not isinstance(uid, str) or not DASHBOARD_UID_RE.fullmatch(uid):
                raise ValueError("it needs a 'uid': up to 40 letters, digits, '-' and '_'")
            if uid not in self.dashboards and len(self.dashboards) >= MAX_DASHBOARDS:
                raise ValueError("a job can have up to %d dashboards" % MAX_DASHBOARDS)
            # The dashboards belong to all projects
            response = self.pt_server.post('/0/dashboard/', json={'dashboard': dashboard})
        except (OSError, ValueError, TypeError, ptRuntimeException) as e:
            logging.warning("the dashboard %s is not in perftracker: %s" % (name, e))
            return None
        answer = response.json if isinstance(response.json, dict) else {}
        if response.status_code != httplib.OK or 'uid' not in answer:
            reason = "the server is too old" if response.status_code == httplib.NOT_FOUND else \
                answer.get('message') or "status %d" % response.status_code
            logging.warning("the dashboard %s is not in perftracker: %s" % (name, reason))
            return None
        if uid not in self.dashboards:
            self.dashboards.append(uid)
        if answer.get('message'):
            # The server tries again later, so the job keeps the dashboard
            logging.warning("the dashboard %s is in perftracker, but not in Grafana yet: %s", name, answer['message'])
        else:
            state = "updated" if answer.get('changed') else "already"
            logging.info("the dashboard %s is %s in perftracker" % (name, state))
        return uid

    def addGrafanaLink(self, grafana_url):
        """
        if recieved grafana_address and tag dashboards will be added without filtering node instances
        :param grafana_url: grafana url in format http://{domain_or_ip}/d/{dashboard_id}/{dashboard_name}?{params}
        """
        # The name of the dashboard is the last part of the path, a URL of another format has none
        dashboard = grafana_url.split('?')[0].split('://')[-1].rstrip('/').split('/')[1:]
        if "?" in grafana_url:
            grafana_url += "&"
        else:
            grafana_url += "?"
        self.addLink(name=("Grafana metrics %s" % (dashboard[-1] if dashboard else '')).strip(),
                     url=grafana_url + "from={}&to={}".format(str(get_timestamp_from_datetime(self.begin)),
                                                              str(get_timestamp_from_datetime(
                                                                  datetime.datetime.now()))))

    def addTest(self, test):
        assert isinstance(test, ptTest)
        if test._code and not self.code.hasChart(test.group, test.tag):
            self.code.addRules(test.group, test.tag, {rule: [test._code] for rule in ('test',) + tuple(
                name for name, value in (('expected', test.expected), ('speedup', test.speedup),
                                         *(test.rules or {}).items()) if value is not None and name != 'because')})
        added_test = self.getTest(tag=test.tag, group=test.group, category=test.category)
        if added_test is None:
            if isinstance(test.seq_num, int):
                # The suite has set the number: the server shows the charts in the order of the numbers of their tests
                self._seq_num = max(self._seq_num, test.seq_num)
            elif not self.append:
                self._seq_num += 1
                test.seq_num = self._seq_num
            self.tests.append(test)
            self._key2test[self._testKey(test.tag, test.group, test.category)] = test
        elif added_test == test:
            # The deviations are kept only if every score of both tests has one
            if len(added_test.deviations) == len(added_test.scores) and len(test.deviations) == len(test.scores):
                added_test.deviations.extend(test.deviations)
            else:
                added_test.deviations = []
            added_test.add_score(test.scores)
            for note in test.notes:
                added_test.addNote(note)
        else:
            raise ptRuntimeException("ptTest with received tag, group, category already exists, but other "
                                     "attributes differs")
        if self._heartbeat:
            self._heartbeat.wake()

    def addArtifact(self, uuid1=None):
        artifact = ptArtifact(pt_server=self.pt_server, uuid1=uuid1)
        artifact._redact = self._redact
        return artifact

    def attachFile(self, filepath, description='', filename=None, mime=None, inline=True, ttl_days=180, node=None,
                   tests=None, kind=None):
        """
        Uploads a file and links it to the job. Another call with the same file name replaces the file, so a suite can
        attach a log many times while it grows.

        filename - name of the file on the server, by default the same as in filepath
        mime     - by default it is guessed from the file name
        inline   - show the file in the browser, otherwise download it
        node     - a ptEnvNode of the job. Then the file belongs to this node and not to the job, and the server
                   offers it next to the node: the configuration of a database, for example
        tests    - a list of ptTest. Then the file belongs to these tests and not to the job, see attachTestLog()
        kind     - see ptArtifact

        Returns the ptArtifact, or None if the job is not uploaded to a server (see upload()), or if the server is
        configured to store no artifacts.
        """
        if self._save_to_file or not self.project_name:
            return None
        filename = (filename or os.path.basename(filepath))[-MAX_ARTIFACT_NAME_LEN:]  # keep the extension
        owners = [test.uuid for test in tests] if tests else [node.uuid if node else self.uuid]
        owner = owners[0]
        artifact = self._attached.get((owner, filename)) or self.addArtifact()
        artifact.filename = filename
        artifact.description = self._clean(description)[:MAX_ARTIFACT_DESCRIPTION_LEN]
        # The server doesn't know what a .log is, and a browser would download it
        artifact.mime = 'text/plain' if filename.endswith('.log') else mimetypes.guess_type(filename)[0]
        artifact.mime = mime or artifact.mime
        artifact.inline = inline
        artifact.compression = True
        artifact.ttl_days = ttl_days
        artifact.kind = kind
        artifact.linked_uuids = {str(uuid1) for uuid1 in owners}

        response = artifact.upload(filepath)
        if response.status_code == httplib.NOT_IMPLEMENTED:
            logging.warning("the file %s is not attached, the perftracker server doesn't store artifacts" % filepath)
            return None
        if response.status_code != httplib.OK:
            raise ptRuntimeException("can't attach the file %s, status %d: %s" %
                                     (filepath, response.status_code, response.text))
        if not tests:  # a run has thousands of tests, and nobody attaches a log of a test again
            self._attached[(owner, filename)] = artifact
        return artifact

    def attachTestLog(self, tests, filepath, kind='server', description='', filename=None):
        """
        Uploads what the tested server or the load tool wrote while a test ran. The page of the job shows it in the
        sidebar of the result, in "Server logs" or "Client logs". The server stores it for 90 days.

        tests - a ptTest, or a list of them if the file is the log of several results of one measurement
        kind  - 'server' or 'client'

        Returns the same as attachFile(). The tests can be added to the job and uploaded later.
        """
        _check(kind in LOG_KINDS, "the kind of a log must be one of: %s" % ', '.join(LOG_KINDS))
        tests = [tests] if isinstance(tests, ptTest) else list(tests)
        _check(tests, "a log needs a test")
        return self.attachFile(filepath, description, filename=filename, mime='text/plain', ttl_days=LOG_TTL_DAYS,
                               tests=tests, kind=LOG_KINDS[kind])

    def registerHost(self, host):
        """
        Adds the host to the page 'Hosts' of the server, or updates its OS and hardware there. What people edit on this
        page stays. The server finds the host by its hw_uuid. It also links the jobs to the host, so call this method
        before the first upload():

            host = suite.addNode(ptHost.local())
            suite.registerHost(host)

        Returns the id of the host. If it can't be registered, then it logs a warning and returns None: the tests can
        run without it.
        """
        assert isinstance(host, ptHost)
        if self._save_to_file or not self.project_name:
            return None
        # name on the server: (value, the longest text)
        fields = {'hw_uuid': (host.hw_uuid, None), 'name': (host.name, 64),
                  'hostname': (host.hostname or host.name, 256),
                  'os': (host.version, 128), 'vendor': (host.vendor, 64), 'model': (host.model, 128),
                  'cpu_info': (host.cpu_info, 64), 'ram_info': (host.ram_info, 64), 'cpus_count': (host.cpus, None),
                  'ram_gb': (round((host.ram_mb or 0) / 1024.0, 1), None),
                  'storage_tb': (round((host.disk_gb or 0) / 1000.0, 2), None)}
        profile = {key: value[:length] if length else value for key, (value, length) in fields.items() if value}
        try:
            if not self.project_id:
                self.validateProjectName()
            response = self.pt_server.post('%d/hw_farm/' % self.project_id, data=self._clean(json.dumps(profile)))
            answer = response.json if isinstance(response.json, dict) else {}
            if response.status_code == httplib.OK and 'id' in answer:
                logging.info("the host %s is #%d in perftracker" % (host.name, answer['id']))
                return answer['id']
            # An old server ignores the data and returns the list of the hosts
            reason = "the server is too old" if response.status_code == httplib.OK else answer.get('message', answer)
        except (ptRuntimeException, requests.exceptions.RequestException) as e:
            reason = e
        logging.warning("the host %s is not registered in perftracker: %s" % (host.name, reason))
        return None

    def initFromJson(self, json_obj):
        """
        Loads a job from the json that toJson() or --pt-to-file has made: its attributes, tests and nodes. The server
        is not loaded, it stays as it is set in the code or in the options.
        """
        logging.debug("initializing data from json: %s" % str(json_obj))

        def _newItem(el_name, member, j):
            """Returns an empty object for an item of a list, None if the item stays as it is in the json"""
            if not isinstance(j, dict):
                return None
            if el_name == 'tests':
                return ptTest(validate=False)
            if el_name in ('env_nodes', 'children'):
                return (ptHost if j.get('node_type') == 'Host' else ptEnvNode)(validate=False)
            if len(member) and hasattr(member[0], 'validate'):
                return member[0].__class__(validate=False)
            return None

        def _parseTime(el_name, value):
            if isinstance(value, datetime.datetime):
                return value
            try:
                value = parser.parse(value)
            except (TypeError, ValueError, OverflowError) as e:
                raise ptRuntimeException("can't parse the time in '%s': %s" % (el_name, str(e)))
            # The other times of the library are local and have no time zone
            return value.astimezone().replace(tzinfo=None) if value.tzinfo else value

        def _initFromJson(obj, json_obj):
            for el_name in json_obj:
                if str(el_name) not in obj.__dict__:
                    if isinstance(obj, ptEnvNode) and not str(el_name).startswith('_'):
                        # The attributes of the subclasses: ptVM.localDocker() sets hw_uuid
                        obj.__dict__[el_name] = json_obj[el_name]
                        continue
                    logging.debug("skipping unrecognized element: %s = %s, while obj is: %s" %
                                  (str(el_name), json_obj[el_name], obj.__dict__))
                    continue

                member = obj.__dict__[el_name]

                if member is None:
                    obj.__dict__[el_name] = json_obj[el_name]
                elif type(member) is list:
                    for j in json_obj[el_name]:
                        new_obj = _newItem(el_name, member, j)
                        if new_obj is not None:
                            _initFromJson(new_obj, j)
                        member.append(j if new_obj is None else new_obj)
                elif member.__class__.__name__.startswith('pt'):
                    pass  # ptServer
                elif type(member) is datetime.datetime:
                    obj.__dict__[el_name] = _parseTime(el_name, json_obj[el_name])
                    if '_auto_' + el_name in obj.__dict__:
                        # A given time: upload() and execute() don't replace it with the current one
                        obj.__dict__['_auto_' + el_name] = obj.__dict__[el_name]
                elif type(member) is dict:
                    try:
                        obj.__dict__[el_name] = dict(json_obj[el_name])
                    except ValueError as e:
                        obj.__dict__[el_name] = ast.literal_eval(json_obj[el_name])
                else:
                    obj.__dict__[el_name] = type(member)(json_obj[el_name])

        _initFromJson(self, json_obj)
        self._from_json = True

        # For getTest(), and for the numbers of the tests that are added later
        for test in self.tests:
            if isinstance(test, ptTest):
                self._key2test[self._testKey(test.tag, test.group, test.category)] = test
                if isinstance(test.seq_num, int):
                    self._seq_num = max(self._seq_num, test.seq_num)

    def getTest(self, tag, group=None, category=None):
        return self._key2test.get(self._testKey(tag, group, category), None)

    @staticmethod
    def _testKey(tag, group, category):
        return str(tag), str(group), str(category)

    def setDeployment(self, deployment):
        """
        Tells how the tested product is laid out: its parts, their instances and modes, and the nodes they run on.
        The page of the job shows it, and a comparison tells what differs.

        deployment - perftrackerlib.deployment.ptDeployment, None for no deployment
        """
        self._deployment = deployment
        self.deployment = None

    def setKnownDeployments(self, deployments):
        """All ptDeployment that the suite can run with, for its page. The one of the job is always there"""
        self._info.setDeployments(deployments)

    def setKnownProfiles(self, profiles):
        """
        All profiles of the limits that the suite can run with. The page of the job and the page of the suite show them.
        ptGrowthSuite does it by itself.

        profiles - ptProfiles
        """
        self._info.setProfiles(profiles)

    def addConfig(self, config):
        """
        Adds the settings that a component ran with. The page of the job shows them, and a comparison tells which
        settings differ. A configuration with the same component and name replaces the one before.

        config - perftrackerlib.configs.ptConfig. If it has a `file`, the file is attached to the job, see attachFile()
        """
        key = (config.component, config.name)
        if key not in [(old.component, old.name) for old, _ in self._configs] and len(self._configs) >= MAX_CONFIGS:
            raise ptRuntimeException("a job has at most %d configurations" % MAX_CONFIGS)
        artifact = None
        if config.file:
            artifact = self.attachFile(config.file, "Configuration of the %s" % config.component, node=config.node)
        self._configs = [item for item in self._configs if (item[0].component, item[0].name) != key]
        self._configs.append((config, artifact.uuid if artifact else None))
        return config

    def _describeProfiles(self):
        """The version of the library, the suite, and the deployment and the configurations as they are now: a suite can
        change them until the job is sent"""
        if self._deployment is not None:
            self.deployment = self._deployment.toDict()
        if self._configs:
            self.configs = [config.toDict(file) for config, file in self._configs]
        self.lib_ver = self.lib_ver or LIB_VERSION
        if not self._from_json:  # the options of the program that uploads a file are not the ones of the suite
            self.suite_info = self._info.toDict(self.deployment)

    def toJson(self, pretty=False):
        self._describeProfiles()
        if pretty:
            return self._clean(json.dumps(self, cls=ptJsonEncoder, indent=4, separators=(',', ': ')))
        return self._clean(json.dumps(self, cls=ptJsonEncoder))

    def validateProjectName(self):
        if not self.project_name:
            return
        if self._save_to_file:
            return
        self.project_id = self.pt_server.getProjectId(self.project_name)
        if self.project_id is None:
            sys.exit(-1)

    def upload(self, must_succeed=True):
        """
        Sends the whole job to the server.

        must_succeed - set to False between the tests of a long suite: then a server that is down for a while doesn't
                       break the suite, the method logs a warning and returns False. The next upload() sends all the
                       results again, so the last one must succeed.
        """
        try:
            result = self._upload()
        except (ptRuntimeException, requests.exceptions.RequestException) as e:
            if must_succeed:
                raise
            logging.warning("the results are not uploaded to perftracker, the next upload has them too: %s" % e)
            result = False
        if self._uploaded:
            self.code.upload()
        self._pauseAfterUpload()
        return result

    def _upload(self):
        if not self.project_name and not self._save_to_file:
            msg = "Skipping upload() because project name is not specified"
            if self._pt_options_added:
                logging.warning("%s, either use --pt-project or ptSuite(..., project_name=, ...)" % msg)
            else:
                logging.warning("%s, pass it as ptSuite(..., project_name=, ...)" % msg)
            return

        if not self.project_id:
            self.validateProjectName()

        if self._auto_end is None:
            self.end = datetime.datetime.now()

        json_prettified = self.toJson(pretty=True)

        if self._save_to_file:
            if self._save_to_file == "-":
                print("Job json:")
                print(json_prettified)
            else:
                with open(self._save_to_file, 'w') as f:
                    f.write(json_prettified)
                logging.info("saving json data to %s" % self._save_to_file)
            return True

        self.start(lock=False)  # the tests are over, or the suite has the lock already

        logging.debug("posting data to %s:\n%s" % ('/%d/job/' % self.project_id, json_prettified))

        def _post():
            return self.pt_server.post('%d/job/' % self.project_id, decode_json=False, data=self.toJson())

        response = self._heartbeat.results.upload(self, _post) if self._heartbeat else _post()

        if response.status_code != httplib.OK:
            logging.error("job json upload failed, status %d, %s" % (response.status_code, response.text))
            raise ptRuntimeException("Suite run results upload failed, status %d:\n%s" %
                                     (response.status_code, response.text))
        self._uploaded = True
        logging.info("status %d - job json uploaded, %s" % (response.status_code, response.text))
        return True

    def addOptions(self, option_parser, pt_url=None, pt_project=None):
        self._pt_options_added = True
        if pt_url is not None:
            logging.error("the addOptions(pt_url=...) is deprecated, use ptSuite(pt_server_url=...)")
            self.pt_server.setUrl(pt_url)
        if pt_project is not None:
            logging.error("the addOptions(pt_project=...) is deprecated, use ptSuite(project_name=...)")
            self.project_name = pt_project

        g = optparse.OptionGroup(option_parser, "PerfTracker options")
        g.add_option("--pt-to-file", type="str", help="Dump the job results json to a file instead of upload")
        g.add_option("--pt-project", type="str", help="The PerfTracker project name", default=self.project_name)
        g.add_option("--pt-url", type="str", help="The PerfTracker portal URL, default: %default",
                     default=self.pt_server.url)
        g.add_option("--pt-replace", type="str", help="replace tests results in the job with given UUID")
        g.add_option("--pt-append", type="str", help="append tests results to the job with given UUID")
        g.add_option("--pt-title", type="str", help="PerfTracker job title to be used")
        g.add_option("--pt-version", type="str", help="PerfTracker suite version")
        g.add_option("--pt-regression-tag", type="str", help="PerfTracker suite regression tag")
        g.add_option("--pt-regression-name", type="str", help="PerfTracker suite regression name")
        g.add_option("--pt-product-version", type="str", help="The version of the product being tested")
        g.add_option("--pt-product-name", type="str", help="The name of the product being tested")
        g.add_option("--pt-log-upload", action="store_true",
                     help="Upload stdout & stderr to perftracker and attach to the job")
        g.add_option("--pt-log-ttl", type="int", default=180,
                     help="stdout & stderr logs time to live (days), default %default")
        g.add_option("--pt-no-heartbeat", action="store_true",
                     help="Do not report to perftracker that the job is running, its progress and how it has ended")
        g.add_option("--pt-no-live-results", action="store_true",
                     help="Do not send every result at once, only when the suite uploads the whole job")
        g.add_option("--pt-lock", type="choice", choices=list(pt_lock.SCOPES) + ['none'],
                     help="What only one job at a time can use: 'host' is this computer, 'suite' is this suite on any "
                          "computers, 'none' takes no lock. A job waits while another one has the lock. "
                          "The default is the choice of the suite, usually 'host'")
        g.add_option("--pt-keep-paths", action="store_true",
                     help="Send the full paths of this computer as they are. By default the folder of the git checkout "
                          "becomes its name, and the home folder becomes '~'")
        g.add_option("--pt-no-code", action="store_true",
                     help="Do not send the source code of the suite, so perftracker can't show how a rule is "
                          "configured and what a command runs")
        g.add_option("--pt-no-live-output", action="store_true",
                     help="Do not send what this process prints to stdout and stderr, so the job has no 'Test output'")
        option_parser.add_option_group(g)
        self._info.setParser(option_parser)

    def handleOptions(self, options):
        self._info.readOptions()
        if not options:
            return

        def _exists(options, key):
            return options.__dict__.get(key, None) is not None

        if _exists(options, 'pt_to_file'):
            self._save_to_file = options.pt_to_file
        if _exists(options, 'pt_url'):
            self.pt_server.setUrl(options.pt_url)
        if _exists(options, 'pt_replace'):
            self.uuid = options.pt_replace
            self.replace = True
        if _exists(options, 'pt_project'):
            self.project_name = options.pt_project
        if _exists(options, 'pt_title'):
            self.job_title = options.pt_title
        if _exists(options, 'pt_version'):
            self.suite_ver = options.pt_version
        if _exists(options, 'pt_regression_tag'):
            self.regression_tag = options.pt_regression_tag
        if _exists(options, 'pt_regression_name'):
            self.regression_name = options.pt_regression_name
        if _exists(options, 'pt_product_name'):
            self.product_name = options.pt_product_name
        if _exists(options, 'pt_product_version'):
            self.product_ver = options.pt_product_version
        if _exists(options, 'pt_append'):
            self.uuid = options.pt_append
            self.append = True
        if _exists(options, 'pt_log_upload'):
            self._stdout_filename = Tee('stdout').filename
            self._stderr_filename = Tee('stderr').filename
            self._stdout_artifact = ptArtifact(self.pt_server, filename="stdout.txt", inline=True,
                                               compression=True, ttl_days=options.pt_log_ttl,
                                               linked_uuids=[self.uuid])
            self._stderr_artifact = ptArtifact(self.pt_server, filename="stderr.txt", inline=True,
                                               compression=True, ttl_days=options.pt_log_ttl,
                                               linked_uuids=[self.uuid])
        if _exists(options, 'pt_no_heartbeat'):
            self._heartbeat_enabled = False
        if _exists(options, 'pt_no_live_results'):
            self._live_results = False
        if _exists(options, 'pt_no_live_output'):
            self._live_output = False
        if _exists(options, 'pt_no_code'):
            self.code.off()
            self._info.no_source = True
        if _exists(options, 'pt_keep_paths'):
            self._redact = None
        if _exists(options, 'pt_lock'):
            self.lock = None if options.pt_lock == 'none' else options.pt_lock

        self.validateProjectName()
        self.start()

    def fini(self):
        if self._heartbeat:
            self._heartbeat.finish(suite=self)
        for name in ('stdout', 'stderr'):
            artifact, filename = self.__dict__['_%s_artifact' % name], self.__dict__['_%s_filename' % name]
            self.__dict__['_%s_artifact' % name] = None
            if not artifact:
                continue
            # The suite is over, so a lost log is not a reason to fail
            try:
                if os.path.getsize(filename):
                    response = artifact.upload(filename)
                    if response.status_code != httplib.OK:
                        logging.warning("the %s of the suite is not uploaded to perftracker, status %d" %
                                        (name, response.status_code))
            except (ptRuntimeException, OSError) as e:
                logging.warning("the %s of the suite is not uploaded to perftracker: %s" % (name, str(e)))

    def __del__(self):
        # Nothing to do if __init__ has failed
        if '_uploaded' in self.__dict__:
            self.fini()


##############################################################################
# Autotests
##############################################################################

def _coverage():
    suite = ptSuite(suite_ver="1.0.0", product_name="My web app", product_ver="1.0-1234",
                    project_name="Test", uuid1="11111111-2222-11e8-85cb-8c85907924aa")

    op = OptionParser("PerfTracker suite example")

    suite.addOptions(op)
    opts, args = op.parse_args()
    opts.pt_log_upload = True
    suite.handleOptions(opts)

    logging.basicConfig(level=logging.DEBUG)

    suite.addLink('Grafana', 'http://grafana.localdomain/')
    suite.setProgress(0, 2)
    suite.planTests("Login time", ["%d parallel users" % 2 ** p for p in range(0, 7)], group="Latency tests")

    s1 = suite.addNode(ptHost("s1", ip="192.168.0.1", hostname="server1.domain", version="RHEL7.4", cpus=8, ram_gb=8))
    s2 = suite.addNode(ptHost("s2", ip="192.168.0.2", hostname="server2.domain", version="RHEL7.4", cpus=8, ram_gb=8))

    vm1 = s1.addNode(ptVM("vm1", ip="192.168.100.1", version="CentOS 7.4", virt_type="KVM VM", cpus=4, ram_gb=32))
    vm2 = s1.addNode(ptVM("vm2", ip="192.168.100.2", version="CentOS 7.4", virt_type="KVM VM", cpus=4, ram_gb=32))

    host = ptHost.local()
    suite.registerHost(host)
    suite.addNode(ptVM.localDocker(host) or host)

    vm1.addNode(ptComponent("backend", version="1.2.3"))
    vm2.addNode(ptComponent("database", version="10.0"))

    for p in range(1, 5 + random.randint(0, 2)):
        suite.addTest(ptTest("Login time", group="Latency tests", metrics="sec", less_better=True,
                             category="%d parallel users" % (2 ** p),
                             scores=[0.3 + sqrt(p) + random.randint(0, 20) / 40.0]))

    for p in range(1, 5 + random.randint(0, 2)):
        suite.addTest(ptTest("Home page throughput", group="Throughput tests", metrics="pages/sec",
                             category="%d parallel clients" % (2 ** p),
                             scores=[10 + sqrt(p) + random.randint(0, 20) / 5]))

    suite.addTest(ptTest("Login time", group="Latency tests", metrics="sec", less_better=True,
                         category="2 parallel users",
                         scores=[0.3 + sqrt(2) + random.randint(0, 20) / 40.0], notes=["The same test again"]))
    suite.addNote("The numbers are random")

    a = suite.addArtifact(uuid1="11111111-3333-11e8-85cb-8c85907924aa")
    a.compression = True
    a.inline = True
    a.upload(os.path.abspath(__file__))
    a.link([suite.uuid])
    a.unlink([suite.uuid])
    assert (a.linked_uuids, a.unlinked_uuids) == (set(), {str(suite.uuid)})
    a.link([suite.uuid])
    a.description = "The source of the client"
    a.update()
    a.info()
    assert a.download().content
    resp, artifacts = a.list(limit=2)
    assert resp.status_code == httplib.OK and 1 <= len(artifacts) <= 2, artifacts
    suite.attachFile(os.path.abspath(__file__), "The source of the client")

    suite.setProgress(1, 2)
    suite.upload(must_succeed=False)
    suite.setProgress(2, 2)
    suite.complete()
    j = suite.toJson()
    suite.initFromJson(json.loads(j))

    # What is not sent, and what is sent as it is
    s1.ssh_password = "secret"
    assert s1.ssh_password == "secret" and "secret" not in suite.toJson()
    assert [pt_float(v) for v in (-150.4, -3.2, -1e-9, 0.5)] == [-150, -3.2, 0, 0.5]
    utc = datetime.datetime(2026, 7, 1, 12, 0, tzinfo=datetime.timezone.utc)
    assert json.loads(json.dumps({'t': utc}, cls=ptJsonEncoder))['t'] == '2026-07-01T12:00:00+00:00'
    assert get_timestamp_from_datetime(utc) == int(utc.timestamp() * 1000)

    # Tests
    test = ptTest("Login time", group="Latency tests", metrics="sec", less_better=True, category="2 parallel users")
    assert test == suite.getTest("Login time", group="Latency tests", category="2 parallel users")
    assert test != ptTest("Another test") and test != "Login time" and len({test, test}) == 1
    try:
        ptTest("Login time", status="DONE")
        raise ptRuntimeException("a wrong status is accepted")
    except AssertionError:
        pass
    assert ptProduct("My web app").version is None
    suite.addGrafanaLink("http://grafana.localdomain/d/abc/my-dashboard?orgId=1")
    assert "Grafana metrics my-dashboard" in suite.links

    # A job from a file
    loaded = ptSuite(heartbeat=False, save_to_file=os.devnull)
    loaded.initFromJson(json.loads(j))
    assert [type(t) for t in loaded.tests] == [ptTest] * len(json.loads(j)['tests'])
    login = loaded.getTest("Login time", group="Latency tests", category="2 parallel users")
    assert login.scores and (loaded.notes, login.notes) == (["The numbers are random"], ["The same test again"])
    assert [(type(n), n.name) for n in loaded.env_nodes[:2]] == [(ptHost, "s1"), (ptHost, "s2")]
    assert [n.name for n in loaded.env_nodes[0].children] == ["vm1", "vm2"]
    assert type(loaded.begin) is datetime.datetime and loaded.begin.tzinfo is None
    end = loaded.end
    assert loaded.upload() and loaded.end == end
    try:
        loaded.initFromJson({'end': 'yesterday evening'})
        raise ptRuntimeException("a wrong time is accepted")
    except ptRuntimeException:
        pass

    print("Done, job: %s" % suite.uuid)


if __name__ == "__main__":
    try:
        _coverage()
    except ptRuntimeException as e:
        print(e)
        sys.exit(-1)
