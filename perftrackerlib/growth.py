#!/usr/bin/env python

"""
A suite that shows what gets slower when the data grows. It repeats the whole list of tests:

    round 1: all tests, the data grows by one batch
    round 2: all tests, the data grows by one batch
    ...      until the target size or the time limit

Every round adds one point to every chart. The X axis is the planned size of the data before the test, so the charts of
two runs always have the same X axis.

    suite = ptGrowthSuite("My suite", unit="rows", batch=1000, target=10000, workers=[1, 8])

    class Insert:
        def grows(self, options):         # how many rows it adds, 0 if it leaves them as they are
            return options.batch

        def steps(self, options, size):   # the size is the planned number of rows before the test
            for workers, rows in splitBatch(options.batch, options.workers).items():
                tag = "Insert, %d workers" % workers
                yield ptStep(tag, functools.partial(self.measure, tag, workers, rows), charts=[("Insert", tag)])

        def measure(self, tag, workers, rows):
            ...                           # the load
            yield ptResult("Insert", tag, rate, "rows/sec")

    options = suite.parse()
    suite.describe("My product", "1.0")
    sys.exit(suite.run([Insert(), ...]))

A run can start with data that is already there: suite.run(tests, start=500000). Then the first round has this size.

A chart can have another X axis than the size of the data, for example the number of clients. Then each size is a line
of the chart, so run such a test only at a few sizes, see ptSizes:

    class Clients:
        sizes = ptSizes(1000, 100000)

        def grows(self, options):
            return 0

        def steps(self, options, size):
            if self.sizes.reached(size):
                tag = "Search, %d rows" % size
                for clients in (1, 8, 64):
                    yield ptStep("%s, %d clients" % (tag, clients), functools.partial(self.measure, tag, clients),
                                 charts=[("Search by clients", tag)], x="%d clients" % clients)
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import datetime
import logging
import subprocess
import sys
import time
from dataclasses import dataclass, field
from optparse import OptionParser
from typing import Any, Callable, Optional

from perftrackerlib.heartbeat import pausedSec
from perftrackerlib import expect as pt_expect
from perftrackerlib.code import here
from perftrackerlib.guards import (CLIENT, CLIENT_LOG, CONTAINERS, FREE, GUARDS, HOST, LOG_ERRORS, SERVER_LOG, THIS,
                                   countLogErrors, ptGuardMeter, runningContainers)
from perftrackerlib.client import checkStyle, expectedGrowth, expectedSpeedup, ptHost, ptStyle, ptSuite, ptTest, ptVM
from perftrackerlib.deployment import ptDeployment
from perftrackerlib.metrics.metric import mistakes
from perftrackerlib.metrics.names import byName
from perftrackerlib.metrics.run import ptRunMetrics
from perftrackerlib.metrics.usage import CONTAINERS as PARTS
from perftrackerlib.rules import ptConnections, ptScaling, expectedRules
from perftrackerlib.settle import ptDockerLoad, ptQuietWatch, ptSettle


def splitBatch(batch, workers, equal=False):
    """
    Divides a batch between the steps with these numbers of workers: {workers: items}. The sum is exactly the batch.

    The parts are in proportion to the workers, so all steps take about the same time if the tested system scales well.
    With equal parts, the step with one worker is longer.
    """
    if equal:
        part, rest = divmod(batch, len(workers))
        return {count: part + (number < rest) for number, count in enumerate(workers)}
    parts = {count: max(1, round(batch * count / sum(workers))) for count in workers}
    parts[max(workers)] += batch - sum(parts.values())
    return parts


def gitVersion(folder):
    """The commit of a git repository: '5cc0b36', or '5cc0b36+changes' if its files have changes. None on errors"""
    def git(*args):
        return subprocess.run(('git',) + args, cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              check=True).stdout.decode().strip()
    try:
        return git('rev-parse', '--short', 'HEAD') + ('+changes' if git('status', '--porcelain', '-uno') else '')
    except (OSError, subprocess.CalledProcessError) as e:
        logging.warning("the version of %s is unknown: %s" % (folder, e))
        return None


@dataclass
class ptResult:
    """One point of one chart"""

    group: str
    tag: str
    score: float
    metrics: str
    less_better: bool = False
    errors: int = 0
    loops: int = 0
    # When the load ran: datetime or Unix time. Only the usage of the CPU, memory, etc of this time belongs to the test.
    # By default it is the time of ptStep.run()
    begin: Any = None
    end: Any = None
    attribs: dict = field(default_factory=dict)
    # What the test does, and the command that made the load
    description: str = ""
    cmdline: str = ""
    # How the values of the chart should change when the data grows: 'flat', 'linear-growing', 'linear-stick', 'zero',
    # 'below-100', 'above-100', and how far from it a point can be, in %. See ptTest. By default they are from ptStep
    expected: Optional[str] = None
    threshold: Optional[float] = None
    # A point that is better than expected is a problem too
    strict: Optional[bool] = None
    # How many times better than with one worker it must be: {8: 4, 64: 12}. By default it is from ptStep
    speedup: Optional[dict] = None
    # How to draw its chart: ptStyle(line='dashed'). The fields that it does not choose are from ptStep
    style: Optional[ptStyle] = None
    # How many points of the line can be out of the zone if it comes back, in %, see ptTest. By default from ptStep
    tolerance: Optional[float] = None
    # The worst result that is still fine, see ptTest. The `limits` of ptGrowthSuite are stronger
    limit: Optional[float] = None
    # How much slower it may be with more data, in %, instead of the one of ptStep: {500000: 60}. {} is for a
    # result that ptStep(slower=...) is not about
    slower: Optional[dict] = None
    # How much it may jump, in %, instead of the one of ptStep
    variation: Optional[float] = None
    # Where the suite has made it. PerfTracker shows this code
    code: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        self.code = self.code or here()


@dataclass
class ptStep:
    """
    One measurement. It lasts from the first begin to the last end of its results.

    run    - returns or yields ptResult. There can be several, for example a rate and a latency
    charts - [(group, tag)] of these results. They are known before the run, for its plan
    """

    name: str
    run: Callable
    charts: list
    # What the step does, PerfTracker shows it while the step is running
    description: str = ""
    # The X value of its results, if it is not the size of the data: '8 clients'. The steps of a chart must have
    # different values. The size of the data belongs to the tag then, so that each size is a line of the chart
    x: str = ""
    # Seconds before this step, None for the option --pause. After a step that leaves no work behind, the next one can
    # begin sooner. Metrics that arrive every 5 seconds can't tell apart steps that are close to each other
    pause: Optional[float] = None
    # The expected growth of its results that have none of their own, see ptResult. A threshold alone is for all of them
    expected: Optional[str] = None
    threshold: Optional[float] = None
    # Also mark the points that are better than expected, of all its results that have no choice of their own
    strict: Optional[bool] = None
    # How many times better than with one worker its results must be with more workers: {8: 4, 64: 12}. It is only for
    # the results where higher is better: more workers do not make a latency lower. For a latency, give it to ptResult
    speedup: Optional[dict] = None
    # How to draw the charts of its results: ptStyle(line='dashed'). A result can have a style of its own
    style: Optional[ptStyle] = None
    # How many points can be out of the zone, in %, for all its results that have no choice of their own. See ptTest
    tolerance: Optional[float] = None
    # What the load of the tested system should be during the step, and why: [ptExpect(db.rows_scanned.per_request < 10,
    # because="it is found by its key")]. All results of the step get the verdicts
    expect: Optional[list] = None
    # How much slower than at the start of the run a request may be at some sizes of the data, in %: {500000: 60,
    # 1000000: 130}. It is for the rates and for the latencies: a rate that is two times lower is 100% slower
    slower: Optional[dict] = None
    # What more workers give: ptScaling(until=8, efficiency=0.5). Give it to the steps with all numbers of workers
    scaling: Optional[ptScaling] = None
    # How many connections must stay open: ptConnections(hold=50000)
    connections: Optional[ptConnections] = None
    # The part of the requests that may fail, in %. By default 0.01, and 0 is for a test where no error is allowed
    errors_allowed: Optional[float] = None
    # How far a typical result may be from the trend of its line, in %. The growth itself does not count, `slower` is
    # about it. Without this number PerfTracker has a warning from 20%, and with it more than that is a fail
    variation: Optional[float] = None
    # What grows along the X axis if its unit does not tell it: 'data', 'workers' or 'connections'. For example, more
    # shops in the database are more connections if each of them is connected
    dimension: Optional[str] = None
    # The reason of `slower`, `errors_allowed` and `variation`, PerfTracker shows it next to them
    because: str = ""
    # How long the system may work after this step: ptSettle(most=120) if it builds an index in the background
    settle: Optional[ptSettle] = None
    # Where the suite has made it. PerfTracker shows this code
    code: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        self.code = self.code or here()

    def codeOf(self, result=None):
        """Where each rule of a result is written, for ptCode.addRules(). Without a result, only the ones of the step"""
        found = {'test': [self.code]}
        if result is not None:
            found['test'].append(result.code)
        for name in ('expected', 'slower', 'speedup', 'limit', 'errors_allowed', 'variation'):
            own = getattr(result, name, None)
            if own is not None:
                found[name] = [result.code]
            elif getattr(self, name, None) is not None:
                found[name] = [self.code]
        for name in ('scaling', 'connections'):
            if getattr(self, name):
                found[name] = [getattr(self, name).code, self.code]
        for expect in self.expect or ():
            found['expect: ' + expect.what] = [expect.code, self.code]
        return found

    def rulesOf(self, result=None):
        """What the suite expects from a result of this step, for the server"""
        slower = self.slower if result is None or result.slower is None else result.slower
        variation = self.variation if result is None or result.variation is None else result.variation
        return expectedRules(slower or None, self.scaling, self.connections, self.errors_allowed, self.dimension,
                             self.because, variation)

    def growthOf(self, result):
        """(expected, threshold, strict, tolerance) of a result of this step"""
        expected = self.expected if result.expected is None else result.expected
        if expected is None:
            return None, result.threshold, bool(result.strict), result.tolerance
        strict = bool(self.strict if result.strict is None else result.strict)
        tolerance = self.tolerance if result.tolerance is None else result.tolerance
        if result.threshold is not None:
            return expected, result.threshold, strict, tolerance
        # If the step has a growth too, then its threshold is only for this growth
        return expected, self.threshold if self.expected in (None, expected) else None, strict, tolerance


class ptSizes:
    """
    Says at which sizes of the data a test runs, if it does not run in every round: at the first planned size that is
    not smaller than each of the given ones. Call reached() once for every size, in the order of the plan, as
    steps() of a test does.

        sizes = ptSizes(1000, 100000)
        sizes.reached(0), sizes.reached(1500), sizes.reached(3000)   # False, True, False
    """

    def __init__(self, *sizes):
        self._left = sorted(sizes)

    def reached(self, size):
        found = False
        while self._left and size >= self._left[0]:
            self._left.pop(0)
            found = True
        return found


@dataclass
class ptLog:
    """
    What the tested server or the load tool wrote during one step. PerfTracker shows it in the sidebar of each result
    of the step, in "Server logs" or "Client logs", and stores it for 90 days.

    path - the file. The suite uploads it right after the step, so the next step can write to the same path
    kind - 'server' or 'client'
    filename - its name in PerfTracker, by default the same as in the path
    """

    path: str
    kind: str = 'server'
    description: str = ""
    filename: str = None


# When to measure the volume of the data, see `volume` of ptGrowthSuite.run(): after each of the first steps, then at
# this interval (sec). A slow measurement must not take more than this part of the time of the run
VOLUME_FIRST_STEPS = 10
VOLUME_INTERVAL_SEC = 60
VOLUME_MAX_PART = 0.05


# The load client in a profile of the limits
CLIENT_ROLE = 'client'

# More rounds than any run has. The number of a test in the job is the number of its chart and of its point
MAX_ROUNDS = 100000


class ptGrowthSuite:
    """
    Runs the tests in rounds, and reports to PerfTracker. A test is any object with:

        grows(options)       - how many items it adds to the data, 0 for a test that only reads
        steps(options, size) - returns its ptSteps. The size is the planned size of the data before the test. The suite
                               calls it for all rounds before the run, so it must not touch the tested system
        prepare()            - optional, the suite calls it before the steps of the test in every round

    Attributes: suite (ptSuite), parser (OptionParser, to add more options before parse()), options (after parse()),
    run_id (after parse(), the label `run` of the metrics)
    """

    def __init__(self, name, unit, batch, target, workers=None, quick=None, metrics_url='', grafana_url='',
                 disk_path=None, profiles=None, container_names='%s', limits=None,
                 **kwargs):
        """
        unit        - what the data consists of, in plural: 'rows'
        batch       - how many of them one test adds in a round
        target      - the size of the data to stop at
        workers     - steps of a test that adds data: [1, 8, 64]. By default there is no option --workers
        quick       - options of a short run to check the suite: {'batch': 100, 'target': 1000, 'workers': '1,8'}
        metrics_url - VictoriaMetrics, see ptRunMetrics. By default there are no metrics
        grafana_url - for the links to the dashboards
        disk_path   - any path on the disk whose used space to measure
        profiles    - ptProfiles, the limits of the tested containers. Adds the option --profile, then self.profile has
                      the selected one. The suite itself has to start the containers with these limits
        container_names - how the containers of the profile are called, see ptProfile.addNodes()
        limits      - ptResultLimits, the worst results that are still fine, for each computer and profile. Adds the
                      option --environment. A place without limits is fine, its charts are only checked for their shape
        kwargs      - for ptSuite: pt_server_url, project_name, description, deployments, etc
        """
        self.unit = unit
        self.options = None
        self.run_id = None
        self.failed = 0
        self.profile = None
        self.nodes = {}  # of the containers of the profile, after describe(): {role: ptVM}
        self._profiles = profiles
        self._container_names = container_names
        self._limits = limits
        self._quick = quick or {}
        self._disk_path = disk_path
        self._dashboards = {}
        self._run_dashboard = None
        self._metrics = None
        self._after_round = None
        self._problems = None
        self._guards = None
        self._errors = None
        self._meter = None  # ptGuardMeter
        self._quiet = None  # ptQuietWatch
        self._before = None  # ptStep that has just ended
        self._judged = []  # (name of a step, begin, its ptStep, rate, tests) that wait for their usage
        self.disproved = 0  # expectations and guards, of all steps
        self._logs = None
        self._volume = None
        self._volume_steps = 0
        self._volume_due = 0  # time.monotonic()
        self._step_logs = []  # ptLog of the current step, see addLog()
        self._logs_off = False
        self._ranks = {}  # {chart: its place in the job}
        self._points = {}  # {place: number of results}
        self._current = None
        self._upload_failed = False
        self._done = self._total = 0
        self.suite = ptSuite(**dict({'suite_name': name, 'suite_ver': '1', 'job_title': name}, **kwargs))

        self.parser = OptionParser(usage="%prog [options]")
        add = self.parser.add_option
        add('-v', '--verbose', action='store_true', help="show more messages")
        add('--quick', action='store_true', help="a short run to check the suite: %s" % self._quick)
        add('--batch', type=int, default=batch, help="%s that one test adds in a round, default %%default" % unit)
        if workers:
            add('--workers', default=','.join(map(str, workers)),
                help="steps of a test that adds data, each has this number of workers, default %default")
        add('--target', type=int, default=target, help="stop at this number of %s, default %%default" % unit)
        add('--time-limit', type=float, default=0,
            help="start no new round after this time (minutes), default: no limit")
        add('--pause', type=float, default=2,
            help="pause before each step of a test that has no pause of its own (seconds), default %default")
        add('--settle', type=float, default=ptSettle.most,
            help="wait for the work after a step at most so long, see quiet of run() (seconds), 0 to only make the "
                 "pause, default %default")
        add('--no-guards', action='store_true',
            help="do not check the load client, this computer and the errors in the logs of each step, see "
                 "perftrackerlib.guards")
        add('--metrics-url', default=metrics_url,
            help="VictoriaMetrics of PerfTracker, empty to collect no metrics, default '%default'")
        add('--grafana-url', default=grafana_url, help="for the links in the job, default '%default'")
        if profiles:
            add('--profile', default=profiles.default, choices=list(profiles),
                help="limits of the CPU, memory and disk of the containers, default %default. They are listed below")
            self.suite.setKnownProfiles(profiles)
            self.parser.format_epilog = lambda formatter: profiles.help()  # optparse would join the lines of epilog
        if limits:
            add('--environment', default=limits.thisEnvironment(),
                help="whose limits of the results to use, default is this computer: %default")
            unknown = limits.profiles - set(profiles or ())
            if unknown:
                raise ValueError("the limits have unknown profiles: %s" % ', '.join(sorted(unknown)))
        self.suite.addOptions(self.parser)

    def parse(self, args=None):
        """Reads the command line, and sets up the logging. Returns the options"""
        options, rest = self.parser.parse_args(args)
        self.suite._info.readOptions()  # with the usual defaults, not the ones of --quick
        if options.quick:
            # The options of the command line are stronger than the ones of --quick
            self.parser.set_defaults(**self._quick)
            options, rest = self.parser.parse_args(args)
        if rest:
            self.parser.error("unknown arguments: %s" % rest)
        if options.batch < 1:
            self.parser.error("--batch must be at least 1")
        if hasattr(options, 'workers'):
            try:
                options.workers = sorted({int(count) for count in options.workers.split(',')})
            except ValueError:
                self.parser.error("--workers must be numbers: 1,8,64")
            if options.workers[0] < 1 or options.batch < sum(options.workers):
                self.parser.error("a batch needs at least one item for each worker")
        logging.basicConfig(level=logging.DEBUG if options.verbose else logging.INFO,
                            format='%(asctime)s %(levelname).3s %(message)s', datefmt='%H:%M:%S')
        logging.getLogger('urllib3').setLevel(logging.WARNING)
        self.options = options
        if self._profiles:
            self.profile = self._profiles[options.profile]
        self.suite.handleOptions(options)
        self.run_id = str(self.suite.uuid)[:8]
        return options

    def describe(self, product, version=None, params=None, dashboards=None, docker=False, deployment=None):
        """
        Adds the tested product, this computer, and the settings of the run to the job. Registers the computer on the
        page 'Hosts' of PerfTracker.

        version    - for example gitVersion(folder)
        params     - more settings: {'storage': 'PostgreSQL 18'}. They are the first ones, because a comparison names
                     its jobs after the first parameter that differs
        dashboards - more dashboards of Grafana for the links of the job: {'Grafana: my product': 'its uid'}. They have
                     to be in Grafana. suite.suite.addDashboard() uploads a dashboard, and needs no link here
        docker     - True if the tested product runs in Docker on this computer. If Docker has a virtual machine, then
                     the job shows this machine inside of the computer, because the tests can use only its CPUs and
                     memory

        deployment - ptDeployment: how the product is laid out. By default, with profiles, each container of the profile
                     is a component with one instance, and the deployment is 'single-node'. self.nodes has the nodes
                     of the containers for a deployment of your own. False sends none

        With profiles, the job also gets the profile, and the containers with their limits. The page of the job shows
        both. A comparison names its jobs after the profile, if only the profile differs.
        Returns the node that has the containers: the virtual machine of Docker or the computer. Add other nodes to it,
        or set the `software` of its children
        """
        # The command line is stronger, see --pt-product-name and --pt-product-version
        self.suite.product_name = self.suite.product_name or product
        self.suite.product_ver = self.suite.product_ver or version
        settings = {}
        if self.profile:
            self.suite.env_profile = {'name': self.profile.name, 'about': self.profile.about}
            # Also for a server that does not know env_profile. The limits are in the nodes of the containers
            settings['profile'] = self.profile
        settings.update(params or {})
        settings['batch'] = self.options.batch
        if hasattr(self.options, 'workers'):
            settings['workers'] = self.options.workers
        text = ', '.join('%s=%s' % item for item in settings.items())
        computer = ptHost.local(params=text)
        self.suite.registerHost(computer)
        # All layers are in the job: the computer, the virtual machine of Docker if there is one, and the containers
        # PerfTracker shows the topology next to the number of CPUs, and the model of the CPU says more there
        computer.cpus_topology = computer.cpu_info or computer.cpus_topology
        node = self.suite.addNode(computer)
        machine = ptVM.localDocker(computer, nested=True) if docker else None
        if machine:
            node = computer.addNode(machine)
        if self.profile:
            self.nodes = self.profile.addNodes(node, self._container_names)
        if deployment is None and self.nodes:
            deployment = ptDeployment()
            for role, container in self.nodes.items():
                # The name and the version come from the `software` of the node, when the suite sets it
                deployment.add(role, nodes=[container])
        if deployment:
            self.suite.setDeployment(deployment)
        self._dashboards = dashboards or {}
        return node

    def setRunDashboard(self, dashboard):
        """
        The own version of the main dashboard, with the rows of this suite: the answer of
        perftrackerlib.metrics.dashboards.runDashboard(). Call it before run(), which sends it to the server. If the
        server does not take it, then the links of the job lead to the main dashboard without these rows
        """
        self._run_dashboard = dashboard

    def run(self, tests, after_round=None, problems=None, logs=None, start=0, volume=None, guards=None,
            quiet=None, errors=None):
        """
        Runs the rounds. Returns the exit code: 1 if a test has errors.

        after_round - is called after every round, for example to attach the log of the server while the job is running
        problems    - is called after every step, and returns a list of what went wrong outside of the test, for example
                      ptContainersWatch(...).problems. Each problem is an error of all results of the step
        logs        - is called after every step as logs(begin, end) with the datetimes of the step, and returns a list
                      of ptLog: what the tested server wrote in this time. The suite attaches them to the results of
                      the step, together with the logs of addLog()
        start       - the size of the data that is already there, if the run does not begin with no data. It is the size
                      of the first round, so give a multiple of the batch to have the same X axis as other runs
        volume      - returns how much data the tested product has now: {"Database size": (1.5, "GB"), "Rows": 40000},
                      see ptSuite.setVolume(). PerfTracker shows it in the details of the job. The suite calls it before
                      the first step, after each of the first 10 steps, then about once a minute, and at the end. It is
                      always between the steps, so it does not spoil their results. If it is slow, then it is called
                      less often
        guards      - [ptExpect] about the test itself, checked for every step: the load client has enough CPU, nothing
                      else loads the computer. If one is disproved, then the results of the step say nothing about the
                      tested system: PerfTracker shows them as not valid. See perftrackerlib.expect. By default it is
                      perftrackerlib.guards.GUARDS, which need no --metrics-url. An own list replaces them, and [] is
                      none. They do not change the errors of the tests and the exit code. The ones of
                      perftrackerlib.guards.LIMITS only make a verdict unsure, and need a container with a limit
        errors      - [ptExpect] about the errors that are not failed requests: lines in the logs of the step, see
                      `logs` and addLog(), and stopped containers, see `problems`. By default it is
                      perftrackerlib.guards.LOG_ERRORS, and [] is none
        quiet       - names of the containers of the tested system: ["perf_server", "perf_database"]. Then each step
                      waits after its pause until they are quiet: their CPU and disk are near the level before the first
                      step. It takes from half a second up to --settle, or up to `settle` of the step before.
                      PerfTracker shows the tests that started too early. The pause can be short then: --pause 0.
                      By default it is all containers of the profile except the load client, and [] is none
        """
        roles = list(self.profile.containers) if self.profile else []
        tested = runningContainers(self._containerName(role) for role in roles if role != CLIENT_ROLE) if roles else []
        if quiet is None:
            quiet = tested
        tested += [name for name in quiet if name not in tested]
        self._quiet = ptQuietWatch(ptDockerLoad(quiet)) if quiet and self.options.settle else None
        self._before = None
        self._after_round = after_round
        self._problems = problems
        is_off = self.options.no_guards
        self._guards = [] if is_off else self._measurable(roles) if guards is None else list(guards)
        self._errors = [] if is_off else list(LOG_ERRORS if errors is None else errors)
        client = self._containerName(CLIENT_ROLE) if CLIENT_ROLE in roles else None
        self._meter = None
        if any(g.panel in (CLIENT, HOST, THIS, FREE) for g in self._guards):
            self._meter = ptGuardMeter(client, tested=tested)
            if any(g.panel == FREE for g in self._guards):
                limited = self._meter.limited()  # a container without a limit can't be held back by it
                self._guards = [g for g in self._guards if g.panel != FREE or g.series in limited]
        self._logs = logs
        self._volume = volume
        self._volume_steps, self._volume_due = 0, 0
        own = self._run_dashboard if self.options.metrics_url else None
        self._metrics = ptRunMetrics(self.suite, self.options.metrics_url, self.options.grafana_url,
                                     disk_path=self._disk_path,
                                     run_dashboard=self.suite.addDashboard(own) if own else None)
        self._metrics.start(self._dashboards)
        try:
            return self._run(tests, start)
        finally:
            self._metrics.stop()

    def _containerName(self, role):
        names = self._container_names
        return names[role] if isinstance(names, dict) else names % role

    @staticmethod
    def _measurable(roles):
        """The predefined guards without the ones that nobody can measure in this suite"""
        found = [g for g in GUARDS if g.panel != THIS or sys.platform != 'linux']
        if CLIENT_ROLE in roles:
            return found
        return [g for g in found if g.panel in (THIS, FREE) or g.panel == HOST and sys.platform == 'linux']

    def reportCommand(self, cmdline):
        """PerfTracker shows this command while the current step is running. Can be on_start of ptK6"""
        if self._current:
            self._current['cmdline'] = cmdline
            self._reportCurrent()

    def addLog(self, path, kind='client', description=''):
        """
        Adds a file to the logs of the current step, by default as a log of the load tool. Can be on_log of ptK6: then
        every result has the output of k6 in PerfTracker
        """
        self._step_logs.append(ptLog(str(path), kind, description))

    def _logsOfStep(self, step, begin, end):
        """(logs, {kind: number of errors in them}). The kinds that nobody could read are not there. The logs must not
        break a run: the results are more important"""
        logs, self._step_logs = self._step_logs, []
        if self._logs_off and not self._errors:
            return [], {}
        errors = {'client': 0} if logs else {}
        try:
            if self._logs:
                logs = list(self._logs(begin, end)) + logs
                errors['server'] = 0
        except Exception as e:
            logging.warning("step '%s': there are no logs: %s" % (step.name, e))
        for log in logs if self._errors else ():
            try:
                errors[log.kind] += countLogErrors(log.path)
            except (KeyError, OSError):
                errors.pop(log.kind, None)
        return logs, errors

    def _attachLogs(self, step, tests, logs):
        if self._logs_off:
            return
        try:
            for log in logs:
                if self.suite.attachTestLog(tests, log.path, log.kind, log.description, log.filename) is None:
                    self._logs_off = True  # there is no server, or it stores no files
                    return
        except Exception as e:
            logging.warning("step '%s': the logs are not attached: %s" % (step.name, e))

    def _measureVolume(self, is_step=True):
        if not self._volume:
            return
        begin = time.monotonic()
        self._volume_steps += is_step
        if is_step and self._volume_steps > VOLUME_FIRST_STEPS and begin < self._volume_due:
            return
        try:
            self.suite.setVolume(self._volume())
        except Exception as e:  # the results are more important
            logging.warning("the volume of the data is unknown: %s" % e)
        end = time.monotonic()
        self._volume_due = end + max(VOLUME_INTERVAL_SEC, (end - begin) / VOLUME_MAX_PART)

    def _run(self, tests, start=0):
        options = self.options
        started = time.monotonic()
        rounds = self._plan(tests, start)
        self._checkLimits()
        self._done, self._total = 0, sum(len(step.charts) for steps in rounds for _, _, step in steps)
        logging.info("the plan: %d rounds, %d results" % (len(rounds), self._total))
        # Only a whole upload has the plan. Without it, the charts of the first round have no final X axis
        self._upload()
        self._measureVolume(is_step=False)
        if self._quiet:
            self._quiet.start()
        for number, steps in enumerate(rounds, 1):
            size = steps[0][1]
            minutes = (time.monotonic() - started - pausedSec()) / 60
            if options.time_limit and minutes >= options.time_limit:
                logging.info("the time limit is reached at %d %s" % (size, self.unit))
                break
            logging.info("round %d of %d, %d %s" % (number, len(rounds), size, self.unit))
            try:
                previous = None
                for test, size, step in steps:
                    self._reportProgress(started)
                    if test is not previous and hasattr(test, 'prepare'):
                        test.prepare()
                    previous = test
                    self._runStep(step, size)
                    self._measureVolume()
                    self._done += len(step.charts)
            finally:
                # After an error, the job keeps the results until now
                self._judge(self._metrics.sendUsage())
                # A server that is down for a while must not end a long run, the next upload has all the results
                self._upload_failed = self._upload(must_succeed=False) is False
                self._finishRound()
        self.suite.setProgress(self._total, self._total)
        self._measureVolume(is_step=False)
        if self._upload_failed:
            self._upload()  # the last chance, and the run must fail if the results are not saved
        logging.info("finished in %.1f min, %d results with errors%s" % (
            (time.monotonic() - started) / 60, self.failed,
            ", %d expectations disproved" % self.disproved if self.disproved else ""))
        return 1 if self.failed else 0

    def _finishRound(self):
        if not self._after_round:
            return
        try:
            self._after_round()
        except Exception as e:  # the results are more important than a file
            logging.warning("the work after this round failed: %s" % e)

    def _plan(self, tests, start=0):
        """
        Goes through the whole run without any load, and tells PerfTracker the X axis of every chart.
        Returns the rounds, each one is a list of (test, size of the data before it, step)
        """
        if start >= self.options.target:
            raise ValueError("the data has %d %s already, so --target must be more than %d" % (
                start, self.unit, self.options.target))
        # A test that deletes data has a negative number. A round as a whole must add data
        if sum(test.grows(self.options) for test in tests) <= 0:
            raise ValueError("the tests of a round do not add data in total, the suite would never end")
        rounds, categories, size = [], {}, start
        known, wrong = byName(PARTS), {}
        while size < self.options.target:
            steps = []
            for test in tests:
                for step in test.steps(self.options, size):
                    if step.expected is not None:  # a mistake must stop the suite here, and not after hours
                        expectedGrowth(step.expected, step.threshold, bool(step.strict), step.tolerance)
                    checkStyle(step.style)
                    expectedSpeedup(step.speedup)
                    step.rulesOf()
                    for text in mistakes(list(step.expect or ()) + (self._guards or []) + (self._errors or []), known):
                        wrong.setdefault(text, step.name)
                    steps.append((test, size, step))
                    for chart in step.charts:
                        if tuple(chart) not in categories:
                            self._showCode(step, *chart)
                        categories.setdefault(tuple(chart), []).append(step.x or self._category(size))
                size += test.grows(self.options)
            if not steps:
                raise ValueError("the tests have no steps")
            rounds.append(steps)
        if wrong:
            raise ValueError("the suite expects what can't be checked:\n%s" % '\n'.join(
                "  step '%s': %s" % (name, text) for text, name in wrong.items()))
        for (group, tag), names in categories.items():
            self.suite.planTests(tag, names, group=group)
        # The server shows the charts in the order of their first tests. A step can give results of several groups, so
        # without this their charts would be mixed. The groups are in the order of their first chart
        groups = list(dict.fromkeys(group for group, _ in categories))
        charts = sorted(categories, key=lambda chart: groups.index(chart[0]))
        self._ranks = {chart: rank for rank, chart in enumerate(charts, 1)}
        return rounds

    def _showCode(self, step, group, tag, result=None):
        """Tells where the rules of a chart are written"""
        places = step.codeOf(result)
        for expected in (self._guards or []) + (self._errors or []):
            places['expect: ' + expected.what] = [expected.code]
        if 'limit' not in places and self._limitOf(group, tag) is not None:
            places['limit'] = [self._limits.code]
        growth = {name: getattr(result, name, None) or getattr(step, name) for name in ('expected', 'threshold')}
        self.suite.code.addRules(group, tag, places, {k: v for k, v in growth.items() if v is not None})

    def _limitOf(self, group, tag):
        if not self._limits:
            return None
        return self._limits.of(tag, group, self.options.environment, self.profile.name if self.profile else None)

    def _checkLimits(self):
        """Tells how many charts have a limit, and which names of the table fit no chart: it can be a mistake"""
        if not self._limits:
            return
        charts = list(self._ranks)
        profile = self.profile.name if self.profile else None
        found = sum(self._limitOf(*chart) is not None for chart in charts)
        logging.info("%d of %d charts have a limit in the environment '%s'%s" % (
            found, len(charts), self.options.environment, " with the profile '%s'" % profile if profile else ""))
        names = {name for layer in self._limits.at(self.options.environment, profile) for name in layer}
        unused = sorted(name for name in names
                        if not any(self._limits.isChart(name, tag, group) for group, tag in charts))
        if unused:
            logging.warning("these limits fit no chart of this run: %s" % ', '.join(unused))

    def _category(self, size):
        return '%d %s' % (size, self.unit)

    def _reportProgress(self, started):
        """Shows the part of the results that are ready, or the used part of the time limit if it will end the run"""
        done = self._done
        if self.options.time_limit:
            used = (time.monotonic() - started - pausedSec()) / 60 / self.options.time_limit
            # The round that has begun before the limit still has to finish
            done = max(done, self._total * min(used, 0.99))
        self.suite.setProgress(done, self._total)

    def _reportCurrent(self):
        self.suite.setCurrentTest(**(self._current or {'tag': None}))

    def _wait(self, pause):
        """Returns what is known about the background load, for the tests of the next step"""
        if not self._quiet:
            time.sleep(pause)
            return None
        before = self._before
        settle = before.settle if before and before.settle else ptSettle(most=self.options.settle)
        return self._quiet.wait(pause, before.name if before else '', settle)

    def _runStep(self, step, size):
        # The tested system finishes its background work, and the steps are easy to tell apart in Grafana
        background_load = self._wait(self.options.pause if step.pause is None else step.pause)
        self._current = {'tag': step.name, 'group': step.charts[0][0] if step.charts else None,
                         'category': step.x or self._category(size), 'description': step.description}
        self._reportCurrent()
        self._step_logs = []
        if self._meter:
            self._meter.start()
        run_begin = time.time()
        try:
            results = list(step.run())
        finally:
            room = self._meter.stop() if self._meter else {}
            self._current = None
            self._reportCurrent()
            self._before = step
        run_end = time.time()
        if {(result.group, result.tag) for result in results} != {tuple(chart) for chart in step.charts}:
            logging.warning("step '%s' gave other charts than planned, the progress is not exact" % step.name)
        if not results:
            return
        for result in results:
            result.begin = self._datetime(run_begin if result.begin is None else result.begin)
            result.end = self._datetime(run_end if result.end is None else result.end)
        # Not the time around run(), if the results know better: it also starts the load tool, waits for background work
        begin, end = min(result.begin for result in results), max(result.end for result in results)
        self._metrics.addStep(step.name, size, begin, end)
        problems = self._problems() if self._problems else []
        if problems:
            logging.error("step '%s': %s" % (step.name, ', '.join(problems)))
        tests = []
        for result in results:
            result.errors += len(problems)
            tests.append(self._addResult(step, result, size, begin, end, background_load))
        logs, errors = self._logsOfStep(step, begin, end)
        self._attachLogs(step, tests, logs)
        if self.suite._uploaded:  # the first round can take long, and people look at it already
            self.suite.code.upload(every=60)
        if step.expect or self._guards or self._errors:
            # What is known without the metrics
            usage = {**room, **{(e.panel, e.series): (errors[kind], '') for kind, e in (
                ('client', CLIENT_LOG), ('server', SERVER_LOG)) if kind in errors}}
            if self._problems:
                usage[(CONTAINERS.panel, CONTAINERS.series)] = (len(problems), '')
            duration = (end - begin).total_seconds()
            loops = max(result.loops for result in results)
            rate = loops / duration if loops and duration > 0 else None
            for test in tests:
                test.expectations = pt_expect.judge(self._expected(step, usage), self._guards, usage, rate)
            self._judged.append((step.name, begin, step, rate, tests, usage))

    def _judge(self, usages):
        """Gives the verdicts of the expectations to the tests of the last steps, by the usage of these steps"""
        usages = {(name, begin): usage for name, begin, usage in usages}
        judged, self._judged = self._judged, []
        for name, begin, step, rate, tests, known in judged:
            # Without metrics, or if they have failed for this step, only `known` is measured
            usage = {**(usages.get((name, begin)) or {}), **known}
            found = pt_expect.judge(self._expected(step, usage), self._guards, usage, rate)
            wrong = pt_expect.summary(found)
            self.disproved += len(wrong)
            if wrong:
                logging.warning("step '%s': %s" % (name, '; '.join(wrong)))
            for test in tests:
                test.expectations = found

    def _expected(self, step, usage):
        """A suite without logs has not promised anything about them"""
        errors = [e for e in self._errors or () if e not in LOG_ERRORS or (e.panel, e.series) in usage]
        return list(step.expect or ()) + errors

    @staticmethod
    def _datetime(moment):
        """With the time zone of this computer, like everything in the job"""
        if not isinstance(moment, datetime.datetime):
            moment = datetime.datetime.fromtimestamp(moment, datetime.timezone.utc)
        return moment.astimezone()

    def _addResult(self, step, result, size, begin, end, background_load=None):
        self.failed += bool(result.errors)
        expected, threshold, strict, tolerance = step.growthOf(result)
        logging.info("  %-52s %10.1f %-13s%s" % (result.tag, result.score, result.metrics,
                                                 " ERRORS: %s" % result.errors if result.errors else ""))
        style = result.style.over(step.style) if result.style else step.style
        limit = self._limitOf(result.group, result.tag)
        speedup = step.speedup if result.speedup is None and not result.less_better else result.speedup
        test = ptTest(
            result.tag, group=result.group, category=step.x or self._category(size), metrics=result.metrics,
            scores=[result.score], less_better=result.less_better, errors=result.errors, loops=int(result.loops),
            duration_sec=(result.end - result.begin).total_seconds(), begin=begin, end=end,
            attribs={key: str(value) for key, value in result.attribs.items()},
            description=result.description, cmdline=result.cmdline, expected=expected, threshold=threshold,
            strict=strict, style=style, speedup=speedup, tolerance=tolerance,
            limit=result.limit if limit is None else limit,
            expectations=pt_expect.judge(step.expect, self._guards), rules=step.rulesOf(result),
            background_load=background_load)
        test._code = None  # it is here, and not in the suite
        rank = self._ranks.get((result.group, result.tag))
        if not self._points.get(rank):  # the first point of the chart
            self._showCode(step, result.group, result.tag, result)
        if rank:
            self._points[rank] = self._points.get(rank, 0) + 1
            test.seq_num = rank * MAX_ROUNDS + self._points[rank]
        # A step with its own X value: the size of the data is a line of its chart, in PerfTracker and in Grafana
        own = {'x': step.x, 'line': self._category(size)} if step.x else {}
        self._metrics.addTest(test, step.name, size, score=result.score, **own)
        self.suite.addTest(test)
        return test

    def _upload(self, must_succeed=True):
        self._metrics.updateLinks()
        return self.suite.upload(must_succeed=must_succeed)
