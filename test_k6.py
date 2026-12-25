#!/usr/bin/env python

"""Checks how ptK6 starts k6 and reads its results. k6 and docker are fake here"""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from perftrackerlib.load.k6 import ptK6, ptK6Exception

# Saves how it was called, and writes the summary as pt.js does
FAKE = """#!%s
import json, os, sys
folder = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(folder, 'call.json'), 'w') as f:
    json.dump({'args': sys.argv, 'env': dict(os.environ)}, f)
print('some output')
print(os.environ.get('MESSAGE', ''), file=sys.stderr)
if 'NO_SUMMARY' not in os.environ:
    with open(os.path.join(folder, os.path.basename(os.environ['PT_SUMMARY'])), 'w') as f:
        json.dump({'metrics': {
            'pt_started': {'values': {'min': 1000500}}, 'pt_finished': {'values': {'max': 1003000}},
            'http_reqs': {'values': {'count': 7, 'rate': 2.5}}}}, f)
sys.exit(int(os.environ.get('CODE', 0)))
""" % sys.executable


@unittest.skipIf(os.name == 'nt', 'the fake programs are scripts')
class K6Test(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = os.path.realpath(folder.name)
        for name in ('k6', 'docker'):
            path = os.path.join(self.folder, name)
            with open(path, 'w') as f:
                f.write(FAKE)
            os.chmod(path, 0o755)
        patch = mock.patch.dict(os.environ, {'PATH': self.folder})
        patch.start()
        self.addCleanup(patch.stop)

    def call(self):
        with open(os.path.join(self.folder, 'call.json')) as f:
            return json.load(f)

    def test_local(self):
        run = ptK6(self.folder, '/my scripts').run('get.js', 'get-1', url='http://s1', workers=8)
        call = self.call()
        self.assertEqual(call['args'][1:], ['run', '--quiet', '--no-usage-report', '/my scripts/get.js'])
        self.assertEqual((call['env']['URL'], call['env']['WORKERS']), ('http://s1', '8'))
        self.assertEqual(call['env']['PT_SUMMARY'], os.path.join(self.folder, 'get-1.json'))
        self.assertEqual(run.cmdline, "k6 run -e URL=http://s1 -e WORKERS=8 '/my scripts/get.js'")
        with open(os.path.join(self.folder, 'get-1.log')) as f:
            self.assertIn('some output', f.read())

    def test_container(self):
        k6 = ptK6(self.folder, '/scripts', container='client', container_results_dir='/results')
        run = k6.run('get.js', 'get-1', token='abc', users='x' * 101)
        call = self.call()
        self.assertEqual(call['args'][1:], [
            'exec', '-e', 'TOKEN', '-e', 'USERS', '-e', 'PT_SUMMARY', 'client', 'k6', 'run', '--quiet',
            '--no-usage-report', '/scripts/get.js'])
        self.assertEqual((call['env']['TOKEN'], call['env']['PT_SUMMARY']), ('abc', '/results/get-1.json'))
        self.assertEqual(run.cmdline, "docker exec client k6 run -e 'TOKEN=***' -e USERS=... /scripts/get.js")
        with self.assertRaises(ValueError):
            ptK6(self.folder, container='client')

    def test_live_metrics(self):
        k6 = ptK6(self.folder, otlp_url='http://vm:8428/opentelemetry/v1/metrics', tags={'run': '1', 'test': 'all'})
        k6.run('get.js', 'get-1', tags={'test': 'get'})
        call = self.call()
        self.assertEqual(call['args'][4:-1], ['--out', 'opentelemetry', '--tag', 'run=1', '--tag', 'test=get'])
        self.assertEqual([call['env']['K6_OTEL_HTTP_EXPORTER_' + key] for key in ('ENDPOINT', 'URL_PATH', 'INSECURE')],
                         ['vm:8428', '/opentelemetry/v1/metrics', 'true'])

    def test_results(self):
        run = ptK6(self.folder).run('get.js', 'get-1')
        self.assertEqual((run.get('http_reqs'), run.get('http_reqs', 'rate'), run.get('errors')), (7, 2.5, 0))
        self.assertEqual((run.begin.timestamp(), run.end.timestamp()), (1000.5, 1003))
        self.assertIsNotNone(run.begin.tzinfo)

    def test_on_start(self):
        started = []
        run = ptK6(self.folder, on_start=started.append).run('get.js', 'get-1')
        self.assertEqual(started, [run.cmdline])

    def test_log(self):
        logs = []
        k6 = ptK6(self.folder, on_log=logs.append)
        run = k6.run('get.js', 'get-1')
        self.assertEqual(logs, [os.path.join(self.folder, 'get-1.log')])
        with open(logs[0]) as f:
            first, *output, last = f.read().splitlines()
        self.assertRegex(first, r'^time="\d{4}-\d\d-\d\dT[\d:.]+\+00:00" level=info msg="%s" source=perftracker$' %
                         run.cmdline)
        self.assertIn('some output', output)
        self.assertRegex(last, 'level=info msg="k6 has finished with the exit code 0"')
        k6.run('get.js', 'get-2', code=99)
        with self.assertRaises(ptK6Exception):
            k6.run('get.js', 'get-3', code=107, message='no such file')
        self.assertEqual([os.path.basename(path) for path in logs], ['get-1.log', 'get-2.log', 'get-3.log'])
        ends = ('level=info msg="k6 has finished with the exit code 99, its thresholds are not met"',
                'level=error msg="k6 has finished with the exit code 107"')
        for path, text in zip(logs[1:], ends):
            with open(path) as f:
                self.assertIn(text, f.read().splitlines()[-1])

    def test_thresholds(self):
        self.assertTrue(ptK6(self.folder).run('get.js', 'get-1').thresholds_ok)
        self.assertFalse(ptK6(self.folder).run('get.js', 'get-1', code=99).thresholds_ok)

    def test_errors(self):
        k6 = ptK6(self.folder)
        with self.assertRaisesRegex(ptK6Exception, 'failed with 107(.|\n)*no such file'):
            k6.run('get.js', 'get-1', code=107, message='no such file')
        k6.run('get.js', 'get-1')
        with self.assertRaisesRegex(ptK6Exception, 'has written no results'):  # and does not read the old ones
            k6.run('get.js', 'get-1', no_summary=1)
        os.unlink(os.path.join(self.folder, 'k6'))
        with self.assertRaisesRegex(ptK6Exception, 'k6 is not installed'):
            k6.run('get.js', 'get-1')

    def test_copy_helper(self):
        with tempfile.TemporaryDirectory() as folder:
            with open(ptK6.copyHelper(folder)) as f:
                self.assertIn('export function handleSummary', f.read())


if __name__ == '__main__':
    unittest.main()
