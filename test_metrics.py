#!/usr/bin/env python

"""Checks what ptRunMetrics and ptHostSampler send to a fake VictoriaMetrics, and what they read from it"""

import datetime
import json
import re
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import requests

from perftrackerlib.client import ptSuite, ptTest, ptVM
from perftrackerlib.metrics import run, usage
from perftrackerlib.metrics.dashboards import ROW_TITLES, STICKY, ptChart, ptRow, runDashboard
from perftrackerlib.metrics.run import chartTitle
from perftrackerlib.metrics.host import ptHostSampler
from perftrackerlib.metrics.victoria import ptVictoriaMetrics

BEGIN = datetime.datetime(2026, 1, 2, 3, 4, 5, 500000, datetime.timezone.utc)
END = BEGIN + datetime.timedelta(seconds=10)
BEGIN_MS, END_MS = 1767323045500, 1767323055500


class Handler(BaseHTTPRequestHandler):
    def _answer(self, data):
        body = json.dumps(data).encode()
        self.send_response(self.server.code)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        query = parse_qs(urlsplit(self.path).query)
        self.server.queries.append(query)
        value = self.server.value(query['query'][0])
        self._answer({'data': {'result': [] if value is None else [{'value': [0, value]}]}})

    def do_POST(self):
        self.server.lines += self.rfile.read(int(self.headers['Content-Length'])).decode().splitlines()
        self._answer({})

    def log_message(self, *args):
        pass


class MetricsTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.lines, self.server.queries, self.server.code = [], [], 200
        self.server.value = lambda query: '1.5'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = 'http://127.0.0.1:%d' % self.server.server_port
        self.suite = ptSuite(job_title='My job', suite_name='my suite', heartbeat=False,
                             uuid1='11111111-2222-11e8-85cb-8c85907924aa')
        patch = mock.patch.object(run, 'SAMPLES_DELAY_SEC', 0)
        patch.start()
        self.addCleanup(patch.stop)

    def metrics(self, **kwargs):
        return run.ptRunMetrics(self.suite, self.url, 'http://grafana/', **kwargs)

    def link(self, url):
        url = urlsplit(url)
        return url.path, {key: value for key, (value,) in parse_qs(url.query).items()}

    # ptVictoriaMetrics

    def test_line(self):
        victoria = ptVictoriaMetrics(self.url, {'run': 'r1'})
        self.assertEqual(victoria.line('m', 1.5), 'm{run="r1"} 1.5\n')
        self.assertEqual(victoria.line('m', 1, {'a': 'x"\\é\n', 'size': 5}, BEGIN),
                         'm{run="r1",a="x\\"\\\\é\\n",size="5"} 1 %d\n' % BEGIN_MS)

    def test_query(self):
        victoria = ptVictoriaMetrics(self.url)
        self.assertEqual(victoria.query('up', END), 1.5)
        self.assertEqual(self.server.queries[0]['time'], ['1767323055.500'])
        for value in (None, 'NaN', '+Inf'):
            self.server.value = lambda query: value
            self.assertIsNone(victoria.query('up', END))

    def test_failures(self):
        self.server.code = 500
        victoria = ptVictoriaMetrics(self.url)
        with self.assertLogs(level='WARNING'):
            self.assertFalse(victoria.trySend('m 1\n'))
        with self.assertRaises(requests.exceptions.RequestException):
            victoria.query('up', END)
        with self.assertLogs(level='WARNING'):
            self.assertEqual(usage.measure(victoria, 'r1', BEGIN, END), [])

    # ptRunMetrics

    def test_run(self):
        metrics = self.metrics()
        with mock.patch('perftrackerlib.metrics.host.ptHostSampler') as sampler:
            metrics.start({'Grafana: my product': 'my-product'})
            metrics.stop()
        sampler.return_value.start.assert_called_once_with()
        sampler.return_value.stop.assert_called_once_with()
        self.assertRegex(self.server.lines[0],
                         r'^perf_run{run="11111111",suite="my suite",title="My job \(11111111\)"} 1 \d+$')
        self.assertEqual(list(self.suite.links), ['Grafana: whole run', 'Grafana: environment', 'Grafana: my product'])
        for title in ('Grafana: whole run', 'Grafana: environment'):
            self.assertEqual(self.link(self.suite.links[title])[0], '/d/perf-run')
        path, query = self.link(self.suite.links['Grafana: my product'])
        self.assertEqual((path, query['var-run']), ('/d/my-product', '11111111'))
        self.assertGreater(int(query['to']), int(query['from']))

    def test_own_dashboard(self):
        """The links of the job and of its tests lead to the own version of the suite."""
        metrics = self.metrics(run_dashboard='perf-run-my')
        with mock.patch('perftrackerlib.metrics.host.ptHostSampler'):
            metrics.start()
        self.assertIn('dashboard="perf-run-my"', self.server.lines[0])
        self.assertEqual({title: self.link(url)[0] for title, url in self.suite.links.items()}, {
            'Grafana: whole run': '/d/perf-run-my', 'Grafana: environment': '/d/perf-run-my'})
        test = ptTest('Search', metrics='ms', scores=[1], begin=BEGIN, end=END)
        metrics.addTest(test, 'Search', 1000)
        self.assertEqual(self.link(test.links['Grafana: this test'])[0], '/d/perf-run-my')

    # runDashboard

    def rows(self, dashboard):
        """{title of a row: the titles of its panels}"""
        found, title = {}, None
        for panel in dashboard['panels']:
            if panel['type'] == 'row':
                title = panel['title']
                found[title] = [inner['title'] for inner in panel['panels']]
            else:
                found[title].append(panel['title'])
        return found

    def test_dashboard(self):
        board = runDashboard()
        rows = self.rows(board)
        self.assertEqual(list(rows), ['Saturation', 'Load', *ROW_TITLES.values()])
        self.assertEqual(rows['Server'], ['CPU, cores', 'Memory', 'Disk requests', 'Disk traffic', 'Network'])
        self.assertEqual([p['title'][:10] for p in board['panels'] if p['id'] == STICKY], ['Saturation'])
        self.assertEqual([(a['name'], a['enable']) for a in board['annotations']['list']], [('Steps', True)])
        # The limits have the name of a container in another label, and there is no filter by the usual one
        limits = re.findall(r'perf_limit\{(.*?)\}', ' '.join(
            t['expr'] for p in board['panels'] for t in p.get('targets', [])))
        self.assertTrue(limits)
        self.assertFalse([labels for labels in limits if re.search(r'\bname\b', labels)])

    def test_dashboard_of_a_suite(self):
        rows = [ptRow('A', [ptChart('one', {'x': '1', 'y': '2'}, 'ms', right={'y': 'short'}, colors={'x': 'red'}),
                            ptChart('two', {'x': '1'})]),
                ptRow('B', [ptChart('three', {'x': '1'}, width=24)], collapsed=True)]
        board = runDashboard('perf-run-my', 'My', rows, hide=['perftracker', 'host'], links={'My product': 'my'},
                             titles={'server': 'API server'})
        found = self.rows(board)
        self.assertEqual(list(found), ['Saturation', 'A', 'B', 'API server', 'Database', 'Test Client', 'PostgreSQL'])
        self.assertEqual((found['A'], found['B']), (['one', 'two'], ['three']))
        self.assertEqual(board['links'][0]['url'], '/grafana/d/my?var-run=$run&${comparison:queryparam}')
        one = next(panel for panel in board['panels'] if panel['title'] == 'one')
        self.assertEqual([o['matcher']['options'] for o in one['fieldConfig']['overrides']], ['y', 'x'])
        # No panel is on another one, and all have their own number
        panels = [inner for panel in board['panels'] for inner in [panel, *panel.get('panels', [])]]
        cells = [(x, y) for p in panels for g in [p['gridPos']]
                 for x in range(g['x'], g['x'] + g['w']) for y in range(g['y'], g['y'] + g['h'])]
        self.assertEqual(len(cells), len(set(cells)))
        self.assertLess(max(x for x, y in cells), 24)
        self.assertEqual(len(panels), len({panel['id'] for panel in panels}))
        self.assertEqual(list(self.rows(runDashboard(rows=[], hide=list(ROW_TITLES)))), ['Saturation'])
        with self.assertRaisesRegex(ValueError, 'unknown rows: hosts'):
            runDashboard(hide=['hosts'])

    def test_limits_of_the_nodes(self):
        """The main dashboard shows the load as a part of them."""
        machine = self.suite.addNode(ptVM('colima', cpus=16, ram_gb=32))
        machine.addNode(ptVM('my_perf_database', virt_type='Docker container', validate=False, cpus=8, ram_mb=2048,
                             disk_iops=12000, disk_mbps=290))
        machine.addNode(ptVM('my_perf_client', virt_type='Docker container', validate=False))
        machine.addNode(ptVM('my_perf_server', validate=False, disk_read_iops=500, disk_write_iops=200))
        metrics = self.metrics()
        with mock.patch('perftrackerlib.metrics.host.ptHostSampler'):
            metrics.start()
        limits = sorted(line.rsplit(' ', 1)[0] for line in self.server.lines if line.startswith('perf_limit'))
        label = 'perf_limit{run="11111111",node="%s",resource="%s"} %s'
        self.assertEqual(limits, sorted([
            label % ('colima', 'cpu', 16), label % ('colima', 'memory', 32 * 2 ** 30),
            label % ('my_perf_database', 'cpu', 8), label % ('my_perf_database', 'memory', 2 ** 31),
            label % ('my_perf_server', 'disk_read_iops', 500), label % ('my_perf_server', 'disk_write_iops', 200),
            label % ('my_perf_database', 'disk_iops', 12000), label % ('my_perf_database', 'disk_bps', 290000000)]))

    def test_step_and_test(self):
        metrics = self.metrics()
        metrics.addStep('Search', 1000, BEGIN, END)
        test = ptTest('Search', group='g', category='1000 rows', metrics='ms', scores=[1234.56], errors=['a', 'b'],
                      begin=BEGIN, end=END)
        metrics.addTest(test, 'Search', 1000, score=1234.56)
        labels = '{run="11111111",suite="my suite",group="g",chart="Search, ms",step="Search",size="1000"}'
        self.assertEqual(self.server.lines, [
            'perf_step{run="11111111",step="Search",size="1000"} %d %d' % (BEGIN_MS, BEGIN_MS),
            'perf_result%s 1234.56 %d' % (labels, END_MS), 'perf_errors%s 2 %d' % (labels, END_MS)])
        self.assertEqual(self.link(test.links['Grafana: this test']), ('/d/perf-run', {
            'var-run': '11111111', 'from': str(BEGIN_MS - 15000), 'to': str(END_MS + 15000)}))
        self.assertEqual(self.link(test.links['Grafana: this chart by data size']), ('/d/perf-chart', {
            'var-run': '11111111', 'var-chart': 'Search, ms'}))

    def test_test_with_another_x_axis(self):
        """The X axis is the number of clients, and the size of the data is a line of the chart."""
        metrics = self.metrics()
        test = ptTest('Search, 1000 rows', group='g', category='8 clients', metrics='ms', scores=[5], begin=BEGIN,
                      end=END)
        metrics.addTest(test, 'Search', 1000, x=test.category, line='1000 rows')
        labels = ('{run="11111111",suite="my suite",group="g",chart="Search, ms",step="Search",size="1000",x="8",'
                  'x_name="clients",line="1000 rows"}')
        self.assertEqual(self.server.lines, ['perf_result%s 5.0 %d' % (labels, END_MS),
                                             'perf_errors%s 0 %d' % (labels, END_MS)])
        self.assertEqual(self.link(test.links['Grafana: this chart by data size'])[1]['var-chart'], 'Search, ms')

    def test_test_without_a_chart(self):
        """No result and no link to the chart: on request, and for an X value that is not a number."""
        for more in ({'chart': False}, {'x': 'after the restart'}):
            metrics = self.metrics()
            test = ptTest('Search', group='g', category='c', metrics='ms', scores=[5], begin=BEGIN, end=END)
            metrics.addTest(test, 'Search', 1000, **more)
            self.assertEqual(self.server.lines, [])
            self.assertEqual(list(test.links), ['Grafana: this test'])

    def test_chart_title(self):
        for tag, line, title in (
                ('Search, 1000 rows in DB', '1000 rows in DB', 'Search'),
                ('Warmup, clients: time of the connect, 400 tenants in DB', '400 tenants in DB',
                 'Warmup, clients: time of the connect'),
                ('Search, 1000 rows: rate', '1000 rows', 'Search: rate'),
                ('Search, 1000 rows, rate', '1000 rows', 'Search, rate'),
                ('1000 rows', '1000 rows', '1000 rows'), ('Search', '8 rows', 'Search'), ('Search', '', 'Search')):
            self.assertEqual(chartTitle(tag, line), title)

    def test_usage(self):
        self.server.value = lambda query: '2' if 'container_cpu_user' in query and 'web' in query else None
        metrics = self.metrics(containers={'web server': 'name="web"'})
        metrics.addStep('Search', 1000, BEGIN, END)
        self.server.lines.clear()
        self.assertEqual(metrics.sendUsage(), [('Search', BEGIN, {('CPU: web server', 'user'): (2.0, 'cores')})])
        labels = '{run="11111111",step="Search",size="1000",panel="CPU: web server",series="user"}'
        self.assertEqual(self.server.lines, ['perf_usage%s 2.0 %d' % (labels, END_MS)])
        self.assertIn({'quantile_over_time(0.95, (sum(rate(container_cpu_user_seconds_total{run="11111111",name="web"}'
                       '[1s])))[9000ms:500ms])'}, [set(query['query']) for query in self.server.queries])
        self.server.queries.clear()
        self.assertEqual(metrics.sendUsage(), [])  # only the new steps
        self.assertEqual(self.server.queries, [])
        # A share is in percents for the expectations, and stays a share in the metrics
        self.server.value = lambda query: '0.25' if 'container_cpu_usage' in query and 'web' in query else None
        metrics.addStep('Search', 2000, BEGIN, END)
        self.assertEqual(metrics.sendUsage(), [('Search', BEGIN, {('CPU: web server', '% of all CPUs'): (25.0, '%')})])
        self.assertIn(' 0.25 ', self.server.lines[-1])

    def test_no_metrics(self):
        metrics = run.ptRunMetrics(self.suite, None, None)
        test = ptTest('Search', scores=[1])
        metrics.start()
        metrics.addStep('Search', 1000, BEGIN, END)
        metrics.addTest(test, 'Search', 1000)
        metrics.sendUsage()
        metrics.updateLinks()
        metrics.stop()
        self.assertEqual((self.suite.links, test.links), ({}, {}))

    def test_no_psutil(self):
        metrics = self.metrics()
        with mock.patch.dict(sys.modules, {'perftrackerlib.metrics.host': None}):
            with self.assertLogs(level='WARNING') as logs:
                metrics.start()
        self.assertIn('perftrackerlib[perf]', logs.output[0])
        metrics.stop()

    # The list of charts

    def test_charts(self):
        charts = usage.charts(usage.Expressions('r1', '1s'))
        titles = [chart.title for chart in charts]
        self.assertEqual(len(titles), len(set(titles)))  # the dashboards find the usage by the title
        self.assertIn('CPU: server', titles)
        charts = usage.charts(usage.Expressions('r1', '1s'), {'web': 'name="web"'})
        self.assertEqual([chart.title for chart in charts if chart.row == 'web'],
                         ['CPU: web', 'Memory: web', 'Disk traffic: web', 'Network: web'])
        self.assertFalse([chart for chart in charts if 'perf_server' in str(chart)])

    # ptHostSampler

    def test_sampler(self):
        sampler = ptHostSampler(ptVictoriaMetrics(self.url, {'run': 'r1'}))
        sampler.start()
        time.sleep(0.8)
        sampler.stop()
        names = {re.match(r'(\w+){run="r1"[^}]*} [\d.e+]+$', line).group(1) for line in self.server.lines}
        self.assertLessEqual({'perf_host_cpu_seconds_total', 'perf_host_cpus', 'perf_host_memory_used_bytes'}, names)
        self.assertEqual(sum('perf_host_cpus' in line for line in self.server.lines), 2)

    def test_sampler_goes_on_after_an_error(self):
        self.server.code = 500
        with self.assertLogs(level='WARNING') as logs:
            sampler = ptHostSampler(ptVictoriaMetrics(self.url))
            sampler.start()
            time.sleep(0.8)
            sampler.stop()
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(sum('perf_host_cpus' in line for line in self.server.lines), 2)


if __name__ == '__main__':
    unittest.main()
