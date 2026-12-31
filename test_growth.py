#!/usr/bin/env python

"""Checks the rounds, the plan and the results of ptGrowthSuite, without a server"""

import contextlib
import datetime
import functools
import io
import json
import logging
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from perftrackerlib import growth
from perftrackerlib.client import ptHost, ptJsonEncoder, ptRuntimeException
from perftrackerlib.containers import ptProfiles
from perftrackerlib.expect import ptExpect
from perftrackerlib.guards import CLIENT_CPU, FREE, GUARDS, SERVER_LOG, UNUSED_CPU
from perftrackerlib.limits import ptResultLimits
from perftrackerlib.metrics.names import container, db
from perftrackerlib.rules import ptScaling
from perftrackerlib.settle import ptSettle
from perftrackerlib.growth import gitVersion, ptGrowthSuite, ptLog, ptResult, ptSizes, ptStep, ptStyle, splitBatch

BEGIN = 1767323045.5  # 2026-01-02 03:04:05.5 UTC


class Write:
    """Two steps, the first one has two charts"""

    def __init__(self, log):
        self.log = log

    def grows(self, options):
        return options.batch

    def prepare(self):
        self.log.append('prepare')

    def steps(self, options, size):
        yield ptStep('write 1', functools.partial(self.measure, size), [('Write', 'rate'), ('Write', 'latency')])
        yield ptStep('write 2', functools.partial(self.measure2, size), [('Write', 'rate 2')])

    def measure(self, size):
        self.log.append('write %d' % size)
        yield ptResult('Write', 'rate', 12.345678, 'rows/sec', begin=BEGIN + 1, end=BEGIN + 5, attribs={'mb': 5},
                       loops=10.0, description='d', cmdline='c')
        yield ptResult('Write', 'latency', 7, 'ms', less_better=True, begin=BEGIN, end=BEGIN + 3)

    def measure2(self, size):
        return [ptResult('Write', 'rate 2', 1, 'rows/sec')]


class Read:
    errors = 0

    def grows(self, options):
        return 0

    def steps(self, options, size):
        yield ptStep('read', self.measure, [('Read', 'read')])

    def measure(self):
        yield ptResult('Read', 'read', 1, 'ms', errors=self.errors)


class GrowthTest(unittest.TestCase):
    def setUp(self):
        self.log = []
        for patch in (mock.patch.object(growth, 'ptRunMetrics'), mock.patch.object(growth.time, 'sleep')):
            started = patch.start()
            self.addCleanup(patch.stop)
            if patch.attribute == 'ptRunMetrics':
                self.metrics = started.return_value
                self.metrics.sendUsage.return_value = []
        # Nothing here asks Docker and the kernel
        for name in ('ptGuardMeter', 'runningContainers'):
            patch = mock.patch.object(growth, name)
            started = patch.start()
            self.addCleanup(patch.stop)
            if name == 'ptGuardMeter':
                self.meter = started
                started.return_value.stop.return_value = {}
            else:
                self.running = started
                started.return_value = []
        # basicConfig() must not print the messages of the suites here
        patch = mock.patch.object(logging, 'basicConfig')
        patch.start()
        self.addCleanup(patch.stop)

    def suite(self, *args, **kwargs):
        kwargs = dict({'unit': 'rows', 'batch': 10, 'target': 30, 'heartbeat': False}, **kwargs)
        suite = ptGrowthSuite('my suite', **kwargs)
        with mock.patch.object(suite.suite, 'validateProjectName'):
            suite.parse(list(args))
        suite.suite.upload = mock.Mock(side_effect=lambda must_succeed=True: self.log.append('upload'))
        return suite

    def error(self, *args, **kwargs):
        with contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit):
            self.suite(*args, **kwargs)
        return stderr.getvalue()

    # The command line

    def test_options(self):
        options = self.suite('--target', '50', workers=[8, 1], quick={'batch': 9, 'target': 20}).options
        self.assertEqual((options.batch, options.target, options.workers), (10, 50, [1, 8]))
        options = self.suite('--quick', '--target', '50', workers=[8, 1], quick={'batch': 9, 'target': 20}).options
        self.assertEqual((options.batch, options.target), (9, 50))
        self.assertFalse(hasattr(self.suite().options, 'workers'))

    def test_wrong_options(self):
        self.assertIn('unknown arguments', self.error('something'))
        self.assertIn('--batch', self.error('--batch', '0'))
        self.assertIn('at least one item for each worker', self.error('--batch', '8', workers=[1, 8]))
        self.assertIn('must be numbers', self.error('--workers', '1,a', workers=[1]))
        self.assertIn('no such option', self.error('--workers', '1'))

    # The rounds

    def test_run(self):
        suite = self.suite()
        after = mock.Mock(side_effect=lambda: self.log.append('after'))
        self.assertEqual(suite.run([Write(self.log), Read()], after_round=after), 0)
        one = ['prepare', 'write %d', 'upload', 'after']
        self.assertEqual(self.log, ['upload'] + [line.replace('%d', str(size)) for size in (0, 10, 20) for line in one])
        # The size of the data before the test, so the reads have the rows of their round
        self.assertEqual([test.category for test in suite.suite.tests if test.tag == 'read'],
                         ['10 rows', '20 rows', '30 rows'])
        self.assertEqual([test.category for test in suite.suite.tests if test.tag == 'rate'],
                         ['0 rows', '10 rows', '20 rows'])
        self.assertEqual(suite.suite._progress[:2], (12, 12))
        self.assertEqual([(call[0]) for call in self.metrics.method_calls if call[0] in ('start', 'stop')],
                         ['start', 'stop'])
        self.assertEqual(self.metrics.sendUsage.call_count, 3)

    def test_rules_and_background_load(self):
        class Search:
            def grows(self, options):
                return 0

            def steps(self, options, size):
                yield ptStep('search', self.measure, [('Search', 'rate'), ('Search', 'latency')], slower={20: 60},
                             scaling=ptScaling(8, 0.5), variation=15, because='why',
                             settle=ptSettle(most=100))
                yield ptStep('count', lambda: [ptResult('Search', 'count', 1, 'ms')], [('Search', 'count')], pause=1)

            def measure(self):
                yield ptResult('Search', 'rate', 50, 'rows/sec')
                yield ptResult('Search', 'latency', 7, 'ms', slower={}, variation=30)

        suite = self.suite('--pause', '0', '--settle', '7', target=20)
        with mock.patch.object(growth, 'ptDockerLoad') as load, mock.patch.object(growth, 'ptQuietWatch') as watch:
            wait = watch.return_value.wait
            wait.side_effect = lambda pause, after, settle: {'quiet': True, 'wait': pause, 'after': after}
            suite.run([Write(self.log), Search()], quiet=['server', 'database'])
        load.assert_called_once_with(['server', 'database'])
        self.assertEqual([(call[1][0], call[1][1], call[1][2].most) for call in wait.mock_calls[:5]], [
            (0, '', 7), (0, 'write 1', 7), (0, 'write 2', 7), (1, 'search', 100), (0, 'count', 7)])
        rate, latency, count = [test for test in suite.suite.tests if test.group == 'Search'][:3]
        scaling = {'until': 8, 'efficiency': 0.5}
        self.assertEqual(rate.rules, {'slower': {'20': 60}, 'scaling': scaling, 'variation': 15,
                                      'because': {'slower': 'why', 'variation': 'why'}})
        self.assertEqual(latency.rules, {'scaling': scaling, 'variation': 30, 'because': {'variation': 'why'}})
        self.assertIsNone(count.rules)
        self.assertEqual(tuple(test.background_load['after'] for test in (rate, latency, count)),
                         ('write 2', 'write 2', 'search'))
        # Without the names of the containers there is only the pause
        suite = self.suite('--pause', '0', target=20)
        suite.run([Write(self.log)])
        self.assertEqual({test.background_load for test in suite.suite.tests}, {None})

    def test_wrong_rules_stop_the_plan(self):
        class Search(Read):
            def steps(self, options, size):
                yield ptStep('read', self.measure, [('Read', 'read')], slower={})
                yield ptStep('read 2', self.measure, [('Read', 'read')], errors_allowed=-1)

        with self.assertRaises(ValueError):
            self.suite().run([Write(self.log), Search()])
        self.assertEqual(self.log, [])

    def test_wrong_metrics_stop_the_plan(self):
        class Search(Read):
            def steps(self, options, size):
                yield ptStep('read', self.measure, [('Read', 'read')], expect=[ptExpect('Cahce', 'cache hits', '>', 9)])
                yield ptStep('read 2', self.measure, [('Read', 'read')], expect=[
                    ptExpect(db.commits < 5, because='why')])

        # All mistakes at once, and each one once although the test runs in every round. A guard is checked too
        with self.assertRaises(ValueError) as error:
            self.suite(target=20).run([Write(self.log), Search()], guards=[
                ptExpect(container('clinet').cpu_user < 1, because='why'), ptExpect(db.commits > 5, because='why')])
        text = str(error.exception)
        self.assertEqual(text.count("did you mean 'Cache'?"), 1)
        self.assertEqual(text.count("did you mean 'CPU: client'?"), 1)
        self.assertEqual(text.count("can't be both"), 1)
        self.assertEqual(self.log, [])

    def test_expectations(self):
        class Search:
            def grows(self, options):
                return 0

            def steps(self, options, size):
                yield ptStep('search', self.measure, [('Search', 'rate'), ('Search', 'latency')], expect=[
                    ptExpect('Rows read', 'scanned', '<', 10, per_request=True, because='it uses the index')])
                yield ptStep('count', lambda: [ptResult('Search', 'count', 1, 'ms')], [('Search', 'count')])

            def measure(self):
                yield ptResult('Search', 'rate', 50, 'rows/sec', begin=BEGIN, end=BEGIN + 4, loops=200)
                yield ptResult('Search', 'latency', 7, 'ms', begin=BEGIN, end=BEGIN + 4)

        def usage():
            """Round 1: 2000 rows per second with 50 requests per second. Round 2: the metrics have failed"""
            calls = [call[1] for call in self.metrics.addStep.mock_calls]
            if len(calls) > 4:
                return []
            return [(name, begin, {('Rows read', 'scanned'): (2000.0, 'per second'),
                                   ('CPU: client', 'user'): (0.0, 'cores')}) for name, _, begin, _ in calls]

        self.metrics.sendUsage.side_effect = usage
        suite = self.suite(target=20)
        guards = [ptExpect('CPU: client', 'user', '=', 0, because='the client must not limit the load')]
        with self.assertLogs(level='WARNING') as logs:
            self.assertEqual(suite.run([Write(self.log), Search()], guards=guards, errors=[]), 0)
        tests = [test for test in suite.suite.tests if test.group == 'Search']
        self.assertEqual([test.tag for test in tests], ['rate', 'latency', 'count'] * 2)
        rate, latency, count = tests[:3]
        self.assertEqual(rate.expectations, latency.expectations)
        self.assertEqual(rate.expectations, [
            {'what': 'Rows read: scanned, per request', 'op': '<', 'bound': 10, 'unit': 'per request',
             'because': 'it uses the index', 'guard': False, 'value': 40.0, 'verdict': 'disproved'},
            {'what': 'CPU: client: user', 'op': '=', 'bound': 0, 'unit': 'cores',
             'because': 'the client must not limit the load', 'guard': True, 'value': 0.0, 'verdict': 'proved'}])
        # A step without expectations has only the guards of the run
        self.assertEqual([(e['what'], e['verdict']) for e in count.expectations],
                         [('CPU: client: user', 'proved')])
        self.assertEqual({e['verdict'] for test in tests[3:] for e in test.expectations}, {'not_measured'})
        self.assertEqual(suite.disproved, 1)
        self.assertIn("step 'search': Rows read: scanned, per request is 40 per request, expected < 10",
                      logs.output[0])
        self.assertIn('"verdict": "disproved"', json.dumps(tests[0], cls=ptJsonEncoder))

    def test_no_expectations(self):
        for args, off in ((['--no-guards'], {}), ([], {'guards': [], 'errors': []})):
            suite = self.suite(*args)
            suite.run([Write(self.log), Read()], **off)
            self.assertTrue(all(test.expectations is None for test in suite.suite.tests))
            self.assertNotIn('expectations', json.dumps(suite.suite.tests[0], cls=ptJsonEncoder))
        self.meter.assert_not_called()

    def test_predefined_guards(self):
        """A suite that says nothing has the guards, the errors in the logs, and the wait for the containers"""
        profiles = ptProfiles({'profiles': {'small': {
            'server': {'cpus': 1}, 'db': {'cpus': 1}, 'client': {'cpus': 4}}}})
        self.running.side_effect = list
        self.meter.return_value.limited.return_value = {'CPU'}
        self.meter.return_value.stop.return_value = {
            (g.panel, g.series): (95 if g is CLIENT_CPU else 0, '%') for g in GUARDS}
        with tempfile.TemporaryDirectory() as folder:
            log = os.path.join(folder, 'server.log')
            with open(log, 'w') as f:
                f.write('INFO an error is not here\nERROR it is here\n')
            suite = self.suite(target=10, profiles=profiles, container_names='perf_%s')
            suite.suite.attachTestLog = mock.Mock()
            with mock.patch.object(growth, 'ptDockerLoad') as load, mock.patch.object(growth, 'ptQuietWatch') as watch:
                watch.return_value.wait.return_value = {'quiet': True, 'wait': 0, 'after': ''}
                self.assertEqual(suite.run([Write(self.log)], logs=lambda *a: [ptLog(log)],
                                           problems=lambda: ['perf_db was out of memory']), 1)
        load.assert_called_once_with(['perf_server', 'perf_db'])
        self.meter.assert_called_once_with('perf_client', tested=['perf_server', 'perf_db'])
        found = {e['what']: e for e in suite.suite.tests[0].expectations}
        self.assertEqual(found[CLIENT_CPU.what]['verdict'], 'disproved')
        # Only the CPU has a limit here
        self.assertEqual([what for what in found if what.startswith(FREE)], [UNUSED_CPU.what])
        self.assertTrue(found[UNUSED_CPU.what]['unsure'])
        errors = {what: (e['value'], e['guard'], e['verdict']) for what, e in found.items()
                  if what.startswith('Errors')}
        self.assertEqual(errors, {
            SERVER_LOG.what: (1, False, 'disproved'),
            'Errors: containers that stopped or had no memory': (1, False, 'disproved')})
        self.assertEqual({e['verdict'] for what, e in found.items() if what not in errors and what != CLIENT_CPU.what},
                         {'proved'})

    def test_a_suite_without_containers(self):
        """What nobody can measure is not expected"""
        suite = self.suite(target=10)
        suite.run([Write(self.log)])
        what = {e['what'] for e in suite.suite.tests[0].expectations}
        self.assertFalse([text for text in what if 'Load client: ' in text or 'tested system' in text], what)

    def test_plan(self):
        suite = self.suite()
        with mock.patch.object(suite.suite, 'planTests') as plan:
            suite.run([Write(self.log), Read()])
        self.assertEqual(plan.call_args_list, [
            mock.call('rate', ['0 rows', '10 rows', '20 rows'], group='Write'),
            mock.call('latency', ['0 rows', '10 rows', '20 rows'], group='Write'),
            mock.call('rate 2', ['0 rows', '10 rows', '20 rows'], group='Write'),
            mock.call('read', ['10 rows', '20 rows', '30 rows'], group='Read')])

    def test_endless(self):
        with self.assertRaisesRegex(ValueError, 'never end'):
            self.suite().run([Read()])
        self.metrics.stop.assert_called_once_with()

    def test_result(self):
        suite = self.suite('--target', '10')
        suite.run([Write(self.log)])
        rate, latency, rate2 = suite.suite.tests
        self.assertEqual((rate.tag, rate.group, rate.metrics, rate.less_better), ('rate', 'Write', 'rows/sec', False))
        self.assertEqual((rate.loops, rate.attribs, rate.description, rate.cmdline, rate.duration_sec),
                         (10, {'mb': '5'}, 'd', 'c', 4))
        self.assertTrue(latency.less_better)
        # All results of a step have its time: from the first begin to the last end
        for test in (rate, latency):
            self.assertEqual((test.begin.timestamp(), test.end.timestamp()), (BEGIN, BEGIN + 5))
            self.assertIsNotNone(test.begin.tzinfo)
        # Without a time, it is the time of run()
        self.assertLess(abs(datetime.datetime.now().timestamp() - rate2.begin.timestamp()), 60)
        name, size, begin, end = self.metrics.addStep.call_args_list[0][0]
        self.assertEqual((name, size, begin.timestamp(), end.timestamp()), ('write 1', 0, BEGIN, BEGIN + 5))
        self.metrics.addTest.assert_any_call(rate, 'write 1', 0, score=12.345678)  # not rounded

    def test_expected_growth(self):
        def sent(step, result):
            class Test(Read):
                def steps(self, options, size):
                    yield ptStep('read', self.measure, [('Read', 'read')], **step)

                def measure(self):
                    yield ptResult('Read', 'read', 1, 'ms', **result)

            suite = self.suite('--target', '10')
            suite.run([Write(self.log), Test()])
            return [t.expected for t in suite.suite.tests if t.tag == 'read'][0]

        self.assertIsNone(sent({}, {}))
        self.assertIsNone(sent({'threshold': 5}, {}))
        self.assertEqual(sent({'expected': 'flat'}, {}), {'growth': 'flat'})
        self.assertEqual(sent({'expected': 'flat', 'threshold': 5}, {}), {'growth': 'flat', 'threshold': 5})
        self.assertEqual(sent({'expected': 'flat', 'threshold': 5}, {'threshold': 7}),
                         {'growth': 'flat', 'threshold': 7})
        self.assertEqual(sent({'threshold': 5}, {'expected': 'flat'}), {'growth': 'flat', 'threshold': 5})
        # 5% is for the flat results of the step
        self.assertEqual(sent({'expected': 'flat', 'threshold': 5}, {'expected': 'below-10'}), {'growth': 'below-10'})
        # The step is strict for all its results, a result can have its own choice
        strict = {'growth': 'flat', 'strict': True}
        self.assertEqual(sent({'expected': 'flat', 'strict': True}, {}), strict)
        self.assertEqual(sent({'strict': True}, {'expected': 'flat'}), strict)
        self.assertEqual(sent({'expected': 'flat'}, {'strict': True}), strict)
        self.assertEqual(sent({'expected': 'flat', 'strict': True}, {'strict': False}), {'growth': 'flat'})
        self.assertIsNone(sent({'strict': True}, {}))
        # So is the tolerance
        self.assertEqual(sent({'expected': 'flat', 'tolerance': 10}, {}), {'growth': 'flat', 'tolerance': 10})
        self.assertEqual(sent({'tolerance': 10}, {'expected': 'zero', 'tolerance': 0}),
                         {'growth': 'zero', 'tolerance': 0})
        self.assertIsNone(sent({'tolerance': 10}, {}))
        # A mistake stops the suite before its first test
        self.log.clear()
        with self.assertRaisesRegex(AssertionError, 'expected must be'):
            sent({'expected': 'linear'}, {})
        self.assertEqual(self.log, [])

    def test_style(self):
        def sent(step, result=None):
            class Test(Read):
                def steps(self, options, size):
                    yield ptStep('read', self.measure, [('Read', 'read')], style=step)

                def measure(self):
                    yield ptResult('Read', 'read', 1, 'ms', style=result)

            suite = self.suite('--target', '10')
            suite.run([Write(self.log), Test()])
            return [t.style for t in suite.suite.tests if t.tag == 'read'][0]

        self.assertIsNone(sent(None))
        self.assertEqual(sent(ptStyle(line='dashed')), {'line': 'dashed'})
        # The result decides about its fields, and the step about the others
        self.assertEqual(sent(ptStyle(line='dashed', shading=True), ptStyle(shading=False)),
                         {'line': 'dashed', 'shading': False})
        self.assertEqual(sent(None, ptStyle(background_transparency=0)), {'background_transparency': 0})
        self.log.clear()
        with self.assertRaisesRegex(AssertionError, 'style must be'):
            sent('dashed')
        self.assertEqual(self.log, [])  # before the first test

    def test_speedup(self):
        def sent(step, *results):
            class Test(Read):
                def steps(self, options, size):
                    yield ptStep('read', self.measure, [('Read', 'read')], speedup=step)

                def measure(self):
                    for n, (less_better, speedup) in enumerate(results):
                        yield ptResult('Read', 'read %d' % n, 1, 'x', less_better=less_better, speedup=speedup)

            suite = self.suite('--target', '10')
            suite.run([Write(self.log), Test()])
            return [t.speedup for t in suite.suite.tests if t.tag in ('read 0', 'read 1', 'read 2')][:len(results)]

        # The one of the step is not for a latency
        self.assertEqual(sent({8: 4}, (False, None), (False, {8: 2}), (True, None)), [{'8': 4}, {'8': 2}, None])
        self.assertEqual(sent({8: 4}, (True, {8: 0.5})), [{'8': 0.5}])
        self.log.clear()
        with self.assertRaisesRegex(AssertionError, 'speedup must be like'):
            sent({1: 4}, (False, None))
        self.assertEqual(self.log, [])  # before the first test

    def test_datetime(self):
        moment = datetime.datetime.fromtimestamp(BEGIN, datetime.timezone.utc)
        self.assertEqual(ptGrowthSuite._datetime(moment), ptGrowthSuite._datetime(BEGIN))

    def test_errors_of_a_test(self):
        read = Read()
        read.errors = 3
        self.assertEqual(self.suite('--target', '10').run([Write(self.log), read]), 1)

    def test_problems(self):
        suite = self.suite('--target', '10')
        problems = mock.Mock(side_effect=[['db was out of memory', 'web does not run any more'], []])
        with self.assertLogs(level='ERROR') as logs:
            self.assertEqual(suite.run([Write(self.log)], problems=problems), 1)
        self.assertIn("step 'write 1': db was out of memory, web does not", logs.output[0])
        self.assertEqual([test.errors for test in suite.suite.tests], [2, 2, 0])

    def test_logs(self):
        suite = self.suite('--target', '20')
        attached, asked = [], []
        suite.suite.attachTestLog = lambda tests, path, kind, description, filename: attached.append(
            ([test.tag for test in tests], tests[0].category, path, kind, description, filename)) or True

        class Client(Read):
            def measure(self):
                suite.addLog('/k6/read.log')
                return super().measure()

        def logs(begin, end):
            asked.append((begin, end))
            return [ptLog('/server.log', description='Server'), ptLog('/db.log', filename='database.log')]

        suite.run([Write(self.log), Client()], logs=logs)
        self.assertEqual(len(asked), 6)
        self.assertEqual(asked[0], (suite._datetime(BEGIN), suite._datetime(BEGIN + 5)))
        self.assertEqual(attached[:2], [(['rate', 'latency'], '0 rows', '/server.log', 'server', 'Server', None),
                                        (['rate', 'latency'], '0 rows', '/db.log', 'server', '', 'database.log')])
        self.assertEqual([log for log in attached if log[2] == '/k6/read.log'],
                         [(['read'], '%d rows' % size, '/k6/read.log', 'client', '', None) for size in (10, 20)])
        self.assertEqual(len(attached), 14)

    def test_volume(self):
        now, calls = [1000.0], []

        def volume():
            calls.append(len([line for line in self.log if line == 'step']))
            now[0] += cost[0]
            return {'Rows': len(calls)}

        class Steps:
            def grows(self, options):
                return options.batch

            def steps(self, options, size):
                yield ptStep('read', self.measure, [('Read', 'read')])

            def measure(this):
                self.log.append('step')
                now[0] += 25
                yield ptResult('Read', 'read', 1, 'ms')

        # Before the first step, after each of the first 10, then every minute, and at the end
        for cost, later in (([0], [13, 16, 19, 20]), ([10], [18, 20])):
            del self.log[:], calls[:]
            suite = self.suite('--target', '200')
            with mock.patch.object(growth.time, 'monotonic', side_effect=lambda: now[0]):
                self.assertEqual(suite.run([Steps()], volume=volume), 0)
            self.assertEqual(calls, list(range(11)) + later)
            self.assertEqual(suite.suite.volume['values'], [{'name': 'Rows', 'value': len(calls), 'unit': ''}])

    def test_volume_does_not_break_a_run(self):
        for wrong in (mock.Mock(side_effect=OSError('no database')), lambda: {}, lambda: {'Rows': None}):
            suite = self.suite()
            with self.assertLogs(level='WARNING') as logs:
                self.assertEqual(suite.run([Write(self.log)], volume=wrong), 0)
            self.assertIn('the volume of the data is unknown', logs.output[0])
            self.assertIsNone(suite.suite.volume)

    def test_logs_do_not_break_a_run(self):
        suite = self.suite('--target', '20')
        with self.assertLogs(level='WARNING') as warnings:
            self.assertEqual(suite.run([Write(self.log), Read()], logs=mock.Mock(side_effect=OSError('no docker'))), 0)
        self.assertEqual(len(warnings.output), 6)
        self.assertIn("step 'write 1': there are no logs: no docker", warnings.output[0])
        # Without a server, or if it stores no files, the suite asks for the logs only once
        suite, logs = self.suite('--target', '20'), mock.Mock(return_value=[ptLog('/server.log')])
        suite.suite.attachTestLog = mock.Mock(return_value=None)
        suite.run([Write(self.log), Read()], logs=logs)
        # They are still read: the errors in them count
        self.assertEqual((logs.call_count, suite.suite.attachTestLog.call_count), (6, 1))

    def test_order_of_charts(self):
        """All charts of a group are together, also if a step gives results of several groups"""
        class Mixed(Write):
            def steps(self, options, size):
                for name in ('a', 'b'):
                    charts = [('rate', name), ('latency', name)]
                    yield ptStep(name, functools.partial(self.results, charts), charts)

            @staticmethod
            def results(charts):
                return [ptResult(group, tag, 1, 'ms') for group, tag in charts]

        suite = self.suite('--target', '20')
        suite.run([Mixed(self.log)])
        tests = sorted(suite.suite.tests, key=lambda test: test.seq_num)
        self.assertEqual([(test.group, test.tag) for test in tests[::2]],
                         [('rate', 'a'), ('rate', 'b'), ('latency', 'a'), ('latency', 'b')])
        self.assertEqual([test.category for test in tests], ['0 rows', '10 rows'] * 4)
        self.assertEqual(len({test.seq_num for test in tests}), 8)

    def test_deletes(self):
        class Delete(Read):
            def __init__(self, count):
                self.count = count

            def grows(self, options):
                return -self.count

        suite = self.suite('--target', '10')
        with mock.patch.object(suite.suite, 'planTests') as plan:
            suite.run([Write(self.log), Delete(5)])
        self.assertEqual(plan.call_args_list[0][0][1], ['0 rows', '5 rows'])
        with self.assertRaisesRegex(ValueError, 'never end'):
            self.suite().run([Write(self.log), Delete(10)])

    def test_start(self):
        """The data of an earlier run is there already."""
        suite = self.suite('--target', '50')
        suite.run([Write(self.log), Read()], start=30)
        self.assertEqual([test.category for test in suite.suite.tests if test.tag == 'read'], ['40 rows', '50 rows'])
        self.assertEqual([line for line in self.log if line.startswith('write')], ['write 30', 'write 40'])
        self.assertEqual(self.metrics.addStep.call_args_list[0][0][:2], ('write 1', 30))
        with self.assertRaisesRegex(ValueError, 'has 30 rows already'):
            self.suite().run([Write(self.log)], start=30)

    def test_another_x_axis(self):
        """The X axis of a chart is the number of clients, and each size of the data is a line."""
        class Clients(Read):
            def __init__(self):
                self.sizes = ptSizes(10, 25)

            def steps(self, options, size):
                if self.sizes.reached(size):
                    tag = 'Search, %d rows' % size
                    for clients in (1, 8):
                        yield ptStep('%s, %d clients' % (tag, clients), functools.partial(self.measure, tag, clients),
                                     [('Search by clients', tag)], x='%d clients' % clients)

            def measure(self, tag, clients):
                yield ptResult('Search by clients', tag, clients, 'ms')

        suite = self.suite()
        with mock.patch.object(suite.suite, 'planTests') as plan:
            suite.run([Write(self.log), Read(), Clients()])
        self.assertEqual(plan.call_args_list[-2:], [
            mock.call('Search, 10 rows', ['1 clients', '8 clients'], group='Search by clients'),
            mock.call('Search, 30 rows', ['1 clients', '8 clients'], group='Search by clients')])
        tests = [test for test in suite.suite.tests if test.group == 'Search by clients']
        self.assertEqual([(test.tag, test.category, test.scores) for test in tests], [
            ('Search, 10 rows', '1 clients', [1]), ('Search, 10 rows', '8 clients', [8]),
            ('Search, 30 rows', '1 clients', [1]), ('Search, 30 rows', '8 clients', [8])])
        # Grafana gets the X value of such a test, and the size of the data as the name of its line
        own = {(call[0][0].tag, call[0][0].category): call[1] for call in self.metrics.addTest.call_args_list}
        self.assertEqual(own[('Search, 30 rows', '8 clients')], {'score': 8, 'x': '8 clients', 'line': '30 rows'})
        self.assertEqual(own[('read', '30 rows')], {'score': 1})
        # The step is still in Grafana, with the real size of the data
        self.assertIn(('Search, 30 rows, 8 clients', 30), [call[0][:2] for call in self.metrics.addStep.call_args_list])

    def test_sizes(self):
        sizes = ptSizes(1000, 100, 5000)
        self.assertEqual([sizes.reached(size) for size in (0, 100, 200, 2000, 3000, 9000, 9500)],
                         [False, True, False, True, False, True, False])
        # A batch that jumps over two of them gives one run
        sizes = ptSizes(10, 20)
        self.assertEqual([sizes.reached(size) for size in (0, 50, 100)], [False, True, False])

    def test_pause(self):
        """A step can have a pause of its own, also 0. The others have the one of the command line"""
        class Pauses(Write):
            def steps(self, options, size):
                for name, pause in (('a', None), ('b', 0.5), ('c', 0)):
                    yield ptStep(name, lambda name=name: [ptResult('g', name, 1, 'ms')], [('g', name)], pause=pause)

        for args, default in (((), 2), (('--pause', '3'), 3)):
            growth.time.sleep.reset_mock()
            self.suite('--target', '10', *args).run([Pauses(self.log)])
            self.assertEqual([call[0][0] for call in growth.time.sleep.call_args_list], [default, 0.5, 0])

    def test_other_charts(self):
        class Wrong(Write):
            def steps(self, options, size):
                yield ptStep('s', lambda: [], [('g', 't')])
                yield ptStep('s2', lambda: [ptResult('g', 'other', 1, 'ms')], [('g', 't2')])

        suite = self.suite('--target', '10')
        with self.assertLogs(level='WARNING') as logs:
            suite.run([Wrong(self.log)])
        self.assertEqual(len(logs.output), 2)
        self.assertEqual([test.tag for test in suite.suite.tests], ['other'])

    def test_exception(self):
        """The results until now are uploaded, and the caller gets the exception"""
        read = Read()
        read.measure = mock.Mock(side_effect=RuntimeError('broken'))
        suite = self.suite()
        with self.assertRaisesRegex(RuntimeError, 'broken'):
            suite.run([Write(self.log), read])
        self.assertEqual(self.log, ['upload', 'prepare', 'write 0', 'upload'])
        self.assertIsNone(suite._current)
        self.metrics.stop.assert_called_once_with()

    def test_server_is_down(self):
        suite = self.suite()
        suite.suite.upload = mock.Mock(side_effect=[None, False, False, False, None])
        self.assertEqual(suite.run([Write(self.log)]), 0)
        self.assertEqual([call[1]['must_succeed'] for call in suite.suite.upload.call_args_list],
                         [True, False, False, False, True])
        suite.suite.upload = mock.Mock(side_effect=[None, False, False, False, ptRuntimeException('down')])
        with self.assertRaises(ptRuntimeException):
            suite.run([Write(self.log)])

    def test_after_round_fails(self):
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.suite().run([Write(self.log)], after_round=mock.Mock(side_effect=OSError('x'))), 0)

    def test_time_limit(self):
        suite = self.suite('--time-limit', '1')
        clock = iter(range(0, 100000, 25))  # every look at the clock takes 25 seconds
        with mock.patch.object(growth.time, 'monotonic', lambda: next(clock)):
            suite.run([Write(self.log)])
        self.assertEqual(self.log.count('prepare'), 1)

    def test_current_test(self):
        suite = self.suite('--target', '10')
        calls = []
        suite.suite.setCurrentTest = lambda **kwargs: calls.append(kwargs)
        write = Write(self.log)
        write.measure2 = lambda size: suite.reportCommand('k6 run') or [ptResult('Write', 'rate 2', 1, 'rows/sec')]
        suite.run([write])
        step = {'tag': 'write 2', 'group': 'Write', 'category': '0 rows', 'description': ''}
        self.assertEqual(calls[1:], [{'tag': None}, step, dict(step, cmdline='k6 run'), {'tag': None}])
        suite.reportCommand('after the step')
        self.assertEqual(len(calls), 5)

    # The description of the job

    def test_describe(self):
        vm = growth.ptVM('colima', virt_type='Docker VM')
        for docker, machine, node in ((False, vm, 'host'), (True, vm, 'vm'), (True, None, 'host')):
            suite = self.suite(workers=[1, 2])
            suite.suite.registerHost, suite.suite.addNode = mock.Mock(), mock.Mock(side_effect=lambda node: node)
            host = ptHost('host')
            with mock.patch.object(growth.ptHost, 'local', return_value=host) as local, \
                    mock.patch.object(growth.ptVM, 'localDocker', return_value=machine) as local_docker:
                added = suite.describe('product', 'v1', params={'storage': 'x'}, docker=docker)
            # The job always has the computer, and the virtual machine of Docker is inside of it
            self.assertEqual(added, host if node == 'host' else vm)
            self.assertEqual(host.children, [vm] if node == 'vm' else [])
            if docker:
                local_docker.assert_called_once_with(host, nested=True)
            local.assert_called_once_with(params='storage=x, batch=10, workers=[1, 2]')
            suite.suite.registerHost.assert_called_once_with(host)
            suite.suite.addNode.assert_called_once_with(host)
            self.assertEqual((suite.suite.product_name, suite.suite.product_ver), ('product', 'v1'))

    def test_limits(self):
        class Search:
            def grows(self, options):
                return 0

            def steps(self, options, size):
                charts = [('Search', name) for name in ('rate', 'latency', 'size')]
                yield ptStep('search', self.measure, charts, expected='flat')

            def measure(self):
                yield ptResult('Search', 'rate', 5, 'rows/sec')
                yield ptResult('Search', 'latency', 7, 'ms', less_better=True, limit=9)
                yield ptResult('Search', 'size', 7, 'MB', limit=1)

        limits = ptResultLimits({'common': {'rate': 1, 'late*': 200}, 'environments': {'lab-*': {
            'common': {'latency': 50, 'typo': 1}, 'profiles': {'small': {'latency': 80}}}}})
        profiles = ptProfiles({'profiles': {'small': {'db': {'cpus': 1}}, 'large': {'db': {'cpus': 2}}}})

        def run(*args, **kwargs):
            suite = self.suite(*args, **dict({'limits': limits, 'profiles': profiles}, **kwargs))
            with self.assertLogs(level='INFO') as logs:
                suite.run([Write(self.log), Search()])
            expected = {test.tag: test.expected for test in suite.suite.tests}
            found = [expected[tag] and expected[tag].get('limit') for tag in ('rate', 'latency', 'size')]
            return found, '\n'.join(logs.output)

        self.assertEqual(run('--environment', 'lab-1')[0], [1, 80, 1])
        found, log = run('--environment', 'lab-1', '--profile', 'large')
        self.assertEqual(found, [1, 50, 1])
        self.assertIn("4 of 6 charts have a limit in the environment 'lab-1' with the profile 'large'", log)
        self.assertIn('these limits fit no chart of this run: typo', log)
        found, log = run('--environment', 'home')
        self.assertEqual(found, [1, 200, 1])
        self.assertNotIn('fit no chart', log)
        # Without the table, or without limits for this place, the suite works as before
        for none in (None, ptResultLimits({}), ptResultLimits({'environments': {'other': {'common': {'rate': 3}}}})):
            self.assertEqual(run(limits=none)[0], [None, 9, 1])
        self.assertIn('no such option', self.error('--environment', 'lab-1', limits=None))
        with self.assertRaisesRegex(ValueError, 'unknown profiles: tiny'):
            self.suite(limits=ptResultLimits({'profiles': {'tiny': {}}}), profiles=profiles)

    def test_profiles(self):
        profiles = ptProfiles({'profiles': {'small': {'db': {'cpus': 1}},
                                            'large': {'about': 'a large one', 'db': {'cpus': 4}}}})
        self.assertEqual(self.suite(profiles=profiles).profile.name, 'small')
        self.assertIsNone(self.suite().profile)
        self.assertIn('invalid choice', self.error('--profile', 'medium', profiles=profiles))
        suite = self.suite('--profile', 'large', profiles=profiles, container_names='perf_%s')
        suite.suite.registerHost = mock.Mock()
        node = suite.describe('product', params={'storage': 'x'})
        # The profile is a field of the job, and not a part of its title. The limits are only in the nodes
        self.assertEqual(suite.suite.job_title, 'my suite')
        self.assertEqual(json.loads(suite.suite.toJson())['env_profile'], {'name': 'large', 'about': 'a large one'})
        self.assertEqual(node.params, 'profile=large, storage=x, batch=10')
        self.assertEqual([(child.name, child.cpus) for child in node.children], [('perf_db', 4)])
        self.assertIn('Profiles (--profile):', suite.parser.format_help())

    def test_deployment(self):
        profiles = ptProfiles({'profiles': {'small': {'server': {'cpus': 1}, 'database': {'cpus': 2}}}})

        def described(**kwargs):
            suite = self.suite(profiles=profiles, container_names='perf_%s')
            suite.suite.registerHost = mock.Mock()
            suite.describe('product', **kwargs)
            return suite

        # Each container of the profile is a component, on its node
        suite = described()
        self.assertEqual(sorted(suite.nodes), ['database', 'server'])
        suite.nodes['database'].software = {'PostgreSQL': '16.4'}
        job = json.loads(suite.suite.toJson())
        self.assertEqual(job['deployment']['name'], 'single-node')
        self.assertEqual({c['role']: (c.get('name'), c['nodes']) for c in job['deployment']['components']},
                         {'server': (None, [str(suite.nodes['server'].uuid)]),
                          'database': ('PostgreSQL', [str(suite.nodes['database'].uuid)])})
        # The one of the suite
        own = growth.ptDeployment('3 servers').add('server', instances=3)
        self.assertEqual(json.loads(described(deployment=own).suite.toJson())['deployment']['name'], '3 servers')
        self.assertNotIn('deployment', json.loads(described(deployment=False).suite.toJson()))
        # Without profiles nobody knows the parts
        suite = self.suite()
        suite.suite.registerHost = mock.Mock()
        suite.describe('product')
        self.assertNotIn('deployment', json.loads(suite.suite.toJson()))

    def test_describe_command_line(self):
        suite = self.suite('--pt-product-version', 'v2')
        suite.suite.registerHost = mock.Mock()
        suite.describe('product', 'v1')
        self.assertEqual((suite.suite.product_name, suite.suite.product_ver), ('product', 'v2'))
        self.assertNotIn('env_profile', json.loads(suite.suite.toJson()))  # no profiles

    # Functions

    def test_split(self):
        self.assertEqual(splitBatch(1000, [1, 8, 64]), {1: 14, 8: 110, 64: 876})
        self.assertEqual(splitBatch(1000, [1, 8, 64], equal=True), {1: 334, 8: 333, 64: 333})
        for batch in range(73, 300):
            self.assertEqual(sum(splitBatch(batch, [1, 8, 64]).values()), batch)
            self.assertGreater(min(splitBatch(batch, [1, 8, 64]).values()), 0)

    def test_git_version(self):
        def git(*args):
            settings = ('-c', 'user.name=n', '-c', 'user.email=e@example.com', '-c', 'commit.gpgsign=false')
            subprocess.run(('git',) + settings + args, cwd=folder, check=True, stdout=subprocess.DEVNULL)

        with tempfile.TemporaryDirectory() as folder:
            with self.assertLogs(level='WARNING'):
                self.assertIsNone(gitVersion(folder))
            git('init', '-q')
            path = os.path.join(folder, 'file')
            open(path, 'w').close()
            git('add', '.')
            git('commit', '-qm', 'first')
            self.assertRegex(gitVersion(folder), r'^[0-9a-f]{7,}$')
            with open(path, 'w') as file:
                file.write('changed')
            self.assertRegex(gitVersion(folder), r'^[0-9a-f]{7,}\+changes$')


if __name__ == '__main__':
    unittest.main()
