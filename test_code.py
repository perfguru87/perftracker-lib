#!/usr/bin/env python

"""Checks which source code of a suite goes to PerfTracker, and that every rule has its place there"""

import json
import os
import pickle
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from perftrackerlib import code
from perftrackerlib.client import ptSuite, ptTest

KIT = """
    from perftrackerlib.expect import ptExpect
    from perftrackerlib.rules import ptScaling


    def _expect(*args, **kwargs):
        return ptExpect(*args, **kwargs)


    GUARDS = [
        _expect("CPU: client", "user", "<", 1),
    ]
    NO_DEADLOCKS = _expect("Locks and deadlocks", "deadlocks per second", "=", 0,
                           because="one order")
    SCALING = ptScaling(8, 0.5) if ptScaling else None
    STEADY = {"expected": "flat", "threshold": 30}
    GROWING = {"expected": "linear-growing", "threshold": 30}


    def expecting(*expectations, **numbers):
        return {"expect": list(expectations), **numbers}
"""

SUITE = """
    import dataclasses
    import os
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'kit'))
    from rules_kit import GROWING, GUARDS, NO_DEADLOCKS, SCALING, STEADY, expecting
    from perftrackerlib.growth import ptGrowthSuite, ptResult, ptStep
    from perftrackerlib.load.k6 import ptK6

    SLOWER = {200: 60}
    PASSWORD = "hunter2"
    HOME = %(home)r


    class Create:
        def grows(self, options):
            return options.batch

        def steps(self, options, size):
            step = ptStep("create", self.run, [("g", "rate"), ("g", "latency")],
                          **expecting(NO_DEADLOCKS, scaling=SCALING, slower=SLOWER))
            yield dataclasses.replace(step, description="a copy")

        def run(self):
            grows = False
            k6._showCode(os.path.join(os.path.dirname(__file__), 'k6', 'get.js'))
            yield ptResult("g", "rate", 10, "req/s", loops=1)
            yield ptResult("g", "latency", 1, "ms", less_better=True, loops=1,
                           **(GROWING if grows else STEADY))


    suite = ptGrowthSuite("s", "rows", 100, 100, project_name="Test", heartbeat=False)
    suite.suite.validateProjectName = lambda: None
    k6 = ptK6(os.path.join(os.path.dirname(__file__), 'results'))
    suite.parse(["--pause", "0"])
    suite.suite.upload = lambda **kwargs: True
    suite.run([Create()], guards=GUARDS)
    import json
    print(json.dumps(suite.suite.code.data()))
"""


class CodeTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = os.path.realpath(folder.name)

    def file(self, name, text):
        path = os.path.join(self.folder, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(textwrap.dedent(text).lstrip('\n'))
        return path

    def run_suite(self):
        os.makedirs(os.path.join(self.folder, 'product', '.git'))
        self.file('product/kit/rules_kit.py', KIT)
        self.file('product/suite/k6/get.js', "import { a } from './pt.js';\nimport http from 'k6/http';\n")
        self.file('product/suite/k6/pt.js', "export const a = 1;\n")
        main = self.file('product/suite/main.py', SUITE % {'home': os.path.join(self.folder, 'product', 'x')})
        done = subprocess.run([sys.executable, main], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              cwd=os.path.dirname(main),
                              env={**os.environ, 'PYTHONPATH': os.path.dirname(os.path.abspath(code.__file__)) + '/..'})
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        return json.loads(done.stdout.decode().splitlines()[-1])

    def test_growth_suite(self):
        data = self.run_suite()
        files = {f['path']: f for f in data['files']}
        self.assertEqual(sorted(files), ['kit/rules_kit.py', 'suite/k6/get.js', 'suite/k6/pt.js', 'suite/main.py'])
        self.assertEqual(files['suite/k6/pt.js']['language'], 'javascript')
        text = files['suite/main.py']['text']
        self.assertIn('PASSWORD = "***"', text)
        self.assertIn("HOME = 'product/x'", text)
        self.assertNotIn(self.folder, json.dumps(data))

        def shown(tag, rule):
            chart, = [c for c in data['charts'] if c['tag'] == tag]
            ret = []
            for number, line, end, name in chart['rules'][rule]:
                file = data['files'][number]
                lines = file['text'].splitlines()[line - 1:end]
                ret.append((os.path.basename(file['path']), name, lines[0].strip(), len(lines)))
            return ret

        step = ('main.py', 'step', 'step = ptStep("create", self.run, [("g", "rate"), ("g", "latency")],', 2)
        scaling = ('rules_kit.py', 'SCALING', 'SCALING = ptScaling(8, 0.5) if ptScaling else None', 1)
        self.assertEqual(shown('rate', 'scaling'), [scaling, step])
        self.assertEqual(shown('rate', 'slower'), [('main.py', 'SLOWER', 'SLOWER = {200: 60}', 1), step])
        self.assertEqual(shown('rate', 'expect: Locks and deadlocks: deadlocks per second'), [
            ('rules_kit.py', 'NO_DEADLOCKS',
             'NO_DEADLOCKS = _expect("Locks and deadlocks", "deadlocks per second", "=", 0,', 2), step])
        self.assertEqual(shown('rate', 'expect: CPU: client: user'), [
            ('rules_kit.py', '', '_expect("CPU: client", "user", "<", 1),', 1)])
        # Two constants are in the call, and the result has the second one
        result = ('main.py', '', 'yield ptResult("g", "latency", 1, "ms", less_better=True, loops=1,', 2)
        self.assertEqual(shown('latency', 'expected'), [
            ('rules_kit.py', 'STEADY', 'STEADY = {"expected": "flat", "threshold": 30}', 1), result])
        self.assertEqual(shown('latency', 'test'), [step, result])
        script, = data['scripts']
        self.assertEqual((script['container'], data['files'][script['file']]['path']), ('', 'suite/k6/get.js'))
        self.assertTrue(script['seen'].endswith('suite/k6/get.js'))

    def new_suite(self):
        return ptSuite(project_name='Test', heartbeat=False, pt_server_url='http://127.0.0.1:1')

    def test_a_suite_without_the_growth_model(self):
        suite = self.new_suite()
        suite.addTest(ptTest('t', group='g', expected='flat', rules={'errors_allowed': 0, 'because': {}}))
        suite.code.addScript(__file__, '/app/main.py', 'client')
        data = suite.code.data()
        chart, = data['charts']
        self.assertEqual(sorted(chart['rules']), ['errors_allowed', 'expected', 'test'])
        self.assertEqual(data['files'][chart['rules']['test'][0][0]]['path'][-12:], 'test_code.py')
        self.assertIn({'container': 'client', 'seen': '/app/main.py', 'file': 0}, data['scripts'])
        self.assertNotIn('code', json.loads(suite.toJson()))
        pickle.loads(pickle.dumps(suite)).addTest(ptTest('t2'))

    def test_upload(self):
        suite, sent = self.new_suite(), []

        def attach(path, description, **kwargs):
            with open(path, encoding='utf-8') as f:
                sent.append((json.load(f), kwargs))
            return object()

        with mock.patch.object(suite, 'attachFile', attach):
            suite.code.upload()  # nothing yet
            suite.addTest(ptTest('t'))
            suite.code.upload()
            suite.code.upload()  # the same
            self.assertEqual(len(sent), 1)
            self.assertEqual((sent[0][1]['filename'], sent[0][1]['kind']), ('code.json', 'source'))
            suite.addTest(ptTest('t2'))
            suite.code.upload(every=60)  # too early
            self.assertEqual(len(sent), 1)
            suite.code.upload()
            self.assertEqual(len(sent), 2)
        with mock.patch.object(suite, 'attachFile', side_effect=OSError("an old server")) as attach:
            for tag in 'ab':
                suite.addTest(ptTest(tag))
                suite.code.upload()
            attach.assert_called_once()

    def test_no_code(self):
        suite = self.new_suite()
        suite.code.off()
        suite.addTest(ptTest('t'))
        with mock.patch.object(suite, 'attachFile') as attach:
            suite.code.upload()
        attach.assert_not_called()

    def test_mounted_path(self):
        script = self.file('k6/get.js', '')
        mounts = [{'Source': '/', 'Destination': '/other'},
                  {'Source': os.path.dirname(script), 'Destination': '/scripts'}]
        answer = mock.Mock(stdout=json.dumps(mounts).encode())
        with mock.patch.object(code.subprocess, 'run', return_value=answer):
            self.assertEqual(code.mountedPath('c', '/scripts/get.js'), script)
            self.assertIsNone(code.mountedPath('c', '/scripts/other.js'))
            self.assertIsNone(code.mountedPath('c', '/scripts2/get.js'))
        with mock.patch.object(code.subprocess, 'run', side_effect=OSError):
            self.assertIsNone(code.mountedPath('c', '/scripts/get.js'))


if __name__ == '__main__':
    unittest.main()
