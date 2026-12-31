#!/usr/bin/env python

"""
Sends the results of a suite, and what the computers did during its tests, to the dashboards of Grafana that come with
the perftracker server. Adds the links to these dashboards to the job and to its tests.

    metrics = ptRunMetrics(suite, "http://localhost:8031", "http://localhost:8032/grafana")
    metrics.start()
    for size in 1000, 2000, 3000:
        test = ptTest("Search", category="%d rows" % size, ..., begin=begin, end=end)
        metrics.addStep("Search", size, begin, end)
        metrics.addTest(test, "Search", size)
        suite.addTest(test)
    metrics.sendUsage()
    metrics.stop()
    suite.upload()

A step is one time of load. It can give several tests, for example a rate and a latency. The size is the X axis of the
charts in Grafana, for example the size of the tested data. A test can have another X value, and each size is then a
line of its chart: see addTest().
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import datetime
import logging
import re
import time
from urllib.parse import urlencode

from perftrackerlib.metrics import usage
from perftrackerlib.metrics.dashboards import RUN_DASHBOARD
from perftrackerlib.metrics.victoria import ptVictoriaMetrics

# The dashboards of the perftracker server: the whole run over time is RUN_DASHBOARD, a suite can have its own version
# of it. The others are one chart with the size as the X axis, and all results of a job
CHART_DASHBOARD = 'perf-chart'
RESULTS_DASHBOARD = 'perf-results'
# The whole run over time, a link of the job. And the same dashboard at the time of one test, a link of the test
RUN_LINK = 'Grafana: whole run'
TEST_LINK = 'Grafana: this test'
# The server shows this link of a job next to its environment. Before 1.0.0-alpha.13 it knows no other one
ENV_LINK = 'Grafana: environment'
# The server shows a link of a test with this name as an icon of the chart. Older servers know only
# 'Grafana chart', so update the server first. The X axis is the size of the data, or the own X value of the tests
CHART_LINK = 'Grafana: this chart by data size'
# A short test has few points, so its link also shows what was before and after
MARGIN = datetime.timedelta(seconds=15)
# The last samples of the containers are on their way
SAMPLES_DELAY_SEC = 3


# A value of an X axis: the number, and the name of the axis
X_RE = re.compile(r'^\s*(-?\d+(?:\.\d+)?)\s*(.*?)\s*$')


def chartTitle(tag, line):
    """The tag of a test without the name of its line: ('Search, 1000 rows in DB: rate', '1000 rows in DB') ->
    'Search: rate'"""
    if not line or line not in tag:
        return tag
    before, after = tag.split(line, 1)
    title = before.rstrip(' ,;:-') + (after if after[:1] in ('', ':', ';') else ', ' + after.lstrip(' ,-'))
    return title.strip(' ,;:-') or tag


class ptRunMetrics:
    def __init__(self, suite, metrics_url, grafana_url, containers=None, disk_path=None, run_dashboard=None):
        """
        Create it after suite.handleOptions(), because the options can change the uuid of the job.

        metrics_url - VictoriaMetrics, None to do nothing at all
        grafana_url - for the links: 'http://localhost:8032/grafana'
        containers  - see usage.charts(). The dashboard of the whole run knows only the default ones
        disk_path   - see ptHostSampler
        run_dashboard - the uid of the own version of the main dashboard, see dashboards.runDashboard(). It must be the
                      answer of suite.addDashboard(). By default the links lead to the one of the server
        """
        self.run_id = str(suite.uuid)[:8]
        self.victoria = ptVictoriaMetrics(metrics_url, {'run': self.run_id}) if metrics_url else None
        self._suite = suite
        self._grafana_url = (grafana_url or '').rstrip('/')
        self._containers = containers
        self._disk_path = disk_path
        self._run_dashboard = run_dashboard or RUN_DASHBOARD
        self._sampler = None
        self._dashboards = {}
        self._steps = []

    def start(self, dashboards=None):
        """
        Adds the run to the filter of the dashboards, and starts to send the load of this computer.

        dashboards - more dashboards for the links of the job: {'Grafana: my product': 'uid of the dashboard'}. They
                     have to be in Grafana. suite.addDashboard() uploads a dashboard, and needs no link here
        """
        if not self.victoria:
            return
        labels = {'suite': self._suite.suite_name, 'title': '%s (%s)' % (self._suite.job_title, self.run_id)}
        if self._run_dashboard != RUN_DASHBOARD:
            # The other dashboards find the own version of the suite by this label
            labels['dashboard'] = self._run_dashboard
        self._dashboards = {RUN_LINK: self._run_dashboard, ENV_LINK: self._run_dashboard}
        self._dashboards.update(dashboards or {})
        self.victoria.send('perf_run', 1, labels, self._now())
        self._sendLimits()
        self.updateLinks()
        try:
            from perftrackerlib.metrics.host import ptHostSampler
        except ImportError:
            logging.warning("the load of this computer is not measured, run: pip install 'perftrackerlib[perf]'")
            return
        self._sampler = ptHostSampler(self.victoria, self._disk_path)
        self._sampler.start()

    def _sendLimits(self):
        """
        The CPUs, the memory and the limits of the disk of all nodes of the job, so add the nodes before start(). The
        main dashboard shows the load of a node as a part of them
        """
        def limits(node):
            found = {'cpu': node.cpus, 'memory': (node.ram_mb or 0) * 2 ** 20, 'disk_iops': node.disk_iops,
                     'disk_read_iops': node.disk_read_iops, 'disk_write_iops': node.disk_write_iops,
                     'disk_bps': (node.disk_mbps or 0) * 10 ** 6}
            lines = [self.victoria.line('perf_limit', value, {'node': node.name, 'resource': resource}, self._now())
                     for resource, value in found.items() if value and node.name]
            return lines + [line for child in node.children for line in limits(child)]

        lines = [line for node in self._suite.env_nodes for line in limits(node)]
        if lines:
            self.victoria.trySend(''.join(lines))

    def stop(self):
        if self._sampler:
            self._sampler.stop()
            self._sampler = None

    def addStep(self, name, size, begin, end):
        """The load ran between these two moments (datetime). The dashboard of the whole run shows a marker there"""
        if not self.victoria:
            return
        # The value is the exact time, for the marker
        self.victoria.send('perf_step', int(begin.timestamp() * 1000), {'step': name, 'size': size}, begin)
        self._steps.append((name, size, begin, end))

    def addTest(self, test, step, size, score=None, chart=True, x=None, line=''):
        """
        Sends the result of a test, and adds the links to the test. Call it before suite.addTest().

        step  - name of its step
        score - by default it is the average of the scores of the test, but they are rounded
        chart - False if the test has no place on a chart of Grafana. Then the result is not sent, and the test has no
                link to the chart
        x     - the X value of the test, if the X axis of its chart is not the size of the data: 8 or '8 clients'.
                The text after the number is the name of the X axis. A value without a number is like chart=False
        line  - the name of the line of the chart that has this test: '1000 rows in DB'. By default a chart has one
                line. The name is taken out of the name of the chart, if the tag of the test has it: the tests
                'Search, 1000 rows in DB' and 'Search, 2000 rows in DB' are two lines of the chart 'Search'

        The dashboard of a PerfTracker server up to 0.5.1 knows only the size of the data, so update the server
        before you use x or line.
        """
        if not self.victoria:
            return
        test.links[TEST_LINK] = self.link(self._run_dashboard, test.begin - MARGIN, test.end + MARGIN)
        point = None if x is None else X_RE.match(str(x))
        if not chart or (x is not None and not point):
            return
        if score is None:
            score = sum(test.scores) / len(test.scores)
        errors = len(test.errors) if isinstance(test.errors, list) else test.errors or 0
        chart = '%s, %s' % (chartTitle(test.tag, line), test.metrics)
        labels = {'suite': self._suite.suite_name, 'group': test.group or '', 'chart': chart, 'step': step,
                  'size': size}
        if point:
            labels.update({'x': point.group(1), 'x_name': point.group(2) or 'X'})
        if line:
            labels['line'] = line
        self.victoria.trySend(''.join(self.victoria.line(metric, value, labels, test.end)
                                      for metric, value in (('perf_result', score), ('perf_errors', errors))))
        test.links[CHART_LINK] = self.link(CHART_DASHBOARD, **{'var-chart': chart})

    def sendUsage(self):
        """
        Sends what the containers and this computer did during the steps since the last call. It takes several seconds,
        and must not run during a test, so call it from time to time between the tests.

        Returns [(name, begin, usage)] of these steps, where usage is the answer of usage.values(), to check the
        expectations of the steps. Without metrics it is empty
        """
        steps, self._steps = self._steps, []
        if not steps:
            return []
        time.sleep(SAMPLES_DELAY_SEC)
        found = []
        for name, size, begin, end in steps:
            measured = usage.measure(self.victoria, self.run_id, begin, end, self._containers)
            self.victoria.trySend(''.join(
                self.victoria.line('perf_usage', value, {
                    'step': name, 'size': size, 'panel': chart.title, 'series': series.name}, end)
                for chart, series, value in measured))
            found.append((name, begin, usage.values(measured)))
        return found

    def updateLinks(self):
        """The links of the job show the time from its begin until now. Call it before suite.upload()"""
        for title, dashboard in self._dashboards.items():
            self._suite.addLink(title, self.link(dashboard, self._suite.begin, self._now() + MARGIN))

    def link(self, dashboard, begin=None, end=None, **parameters):
        """The link to a dashboard of this run"""
        query = {'var-run': self.run_id}
        query.update(parameters)
        if begin:
            query.update({'from': int(begin.timestamp() * 1000), 'to': int(end.timestamp() * 1000)})
        return '%s/d/%s?%s' % (self._grafana_url, dashboard, urlencode(query))

    @staticmethod
    def _now():
        return datetime.datetime.now(datetime.timezone.utc)
