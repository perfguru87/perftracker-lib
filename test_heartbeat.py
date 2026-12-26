#!/usr/bin/env python

"""Runs small suites in separate processes against a fake server, and checks what they report and send"""

import json
import os
import re
import signal
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.realpath(__file__))

HEADER = """
import os, signal, sys, time
from perftrackerlib import heartbeat
from perftrackerlib.client import ptSuite, ptTest
heartbeat.INTERVAL_SEC = 0.2
suite = ptSuite(project_name='Test', job_title='My job', suite_ver='1', pt_server_url=sys.argv[1])
"""


class Handler(BaseHTTPRequestHandler):
    def _answer(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._answer(200, [{'id': 7, 'name': 'Test'}])

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path.endswith('/heartbeat'):
            self.server.heartbeats.append((self.path, data))
            is_asked = len(self.server.heartbeats) > 1 and self.server.stop_title in (None, data['title'])
            stop = self.server.stop if is_asked else None
            answer = {'stop': stop} if stop else {}
            if self.server.pause and len(self.server.heartbeats) > 1:
                answer['pause'] = self.server.pause
            self._answer(self.server.heartbeat_code, answer)
        elif self.path.endswith('/lock'):
            self.server.locks.append((self.path, data))
            # The answers in turn, the last one repeats. None: a server without locks
            answers = self.server.lock_answers
            answer = answers[min(len(self.server.locks), len(answers)) - 1] if answers else None
            if answer is None:
                self._answer(404, {})
            else:
                self._answer(200, answer)
        elif self.path.endswith('/output'):
            if self.server.output_code != 200:
                self._answer(self.server.output_code, self.server.output_answer)
                return
            self.server.outputs.append((self.path, data))
            self._answer(200, {'next': data['first'] + len(data['chunks']), **self.server.output_answer})
        else:
            self.server.uploads.append(data)
            self._answer(200, 'OK')

    def do_DELETE(self):
        self.server.unlocks.append(self.path)
        self._answer(200, {'released': 1})

    def do_PATCH(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        time.sleep(self.server.patch_delay)
        self.server.patches.append((self.path, body['tests']))
        self._answer(self.server.patch_code, {})

    def log_message(self, *args):
        pass


class HeartbeatTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.heartbeats, self.server.uploads, self.server.heartbeat_code = [], [], 200
        self.server.patches, self.server.patch_code, self.server.patch_delay = [], 200, 0
        self.server.outputs, self.server.output_code, self.server.output_answer = [], 200, {}
        self.server.locks, self.server.unlocks, self.server.lock_answers = [], [], []
        self.server.stop = self.server.stop_title = self.server.pause = None
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    @staticmethod
    def reset_signals():
        # A shell starts its background jobs with SIGINT ignored, and the suite would inherit it
        signal.signal(signal.SIGINT, signal.SIG_DFL)

    def start(self, code):
        script = HEADER + textwrap.dedent(code)
        process = subprocess.Popen([sys.executable, '-c', script, 'http://127.0.0.1:%d' % self.server.server_port],
                                   cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   preexec_fn=None if os.name == 'nt' else self.reset_signals)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def run_suite(self, code):
        """Returns the exit code"""
        process = self.start(code)
        self.output = process.communicate(timeout=30)[0]
        return process.returncode

    def stop_suite(self, signum, code='suite.start(); time.sleep(30)'):
        process = self.start(code)
        deadline = time.monotonic() + 20
        while len(self.server.heartbeats) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        process.send_signal(signum)
        self.output = process.communicate(timeout=30)[0]
        return process.returncode

    def reports(self):
        # A heartbeat that is being sent at the exit can come after the final report. The real server ignores it
        return sorted((data for _, data in self.server.heartbeats), key=lambda data: data['status'] != 'RUNNING')

    def check_end(self, status, message=''):
        reports = self.reports()
        self.assertTrue(reports, self.output)
        self.assertEqual((reports[-1]['status'], reports[-1]['status_msg']), (status, message), self.output)
        self.assertEqual([r['status'] for r in reports[:-1]], ['RUNNING'] * (len(reports) - 1))

    def test_completed(self):
        self.assertEqual(self.run_suite("suite.start(); time.sleep(1); suite.upload()"), 0)
        self.check_end('COMPLETED')
        self.assertGreaterEqual(len(self.reports()), 4)
        path, first = self.server.heartbeats[0]
        self.assertEqual(path, '/api/v1.0/7/job/%s/heartbeat' % self.server.uploads[0]['uuid'])
        self.assertEqual((first['title'], first['suite_ver']), ('My job', '1'))
        self.assertRegex(first['begin'], r'[+-]\d\d:\d\d$')
        self.assertEqual(len({r['session'] for r in self.reports()}), 1)

    def test_upload_starts_heartbeats(self):
        self.run_suite("suite.upload()")
        self.check_end('COMPLETED')

    def test_deleted_suite(self):
        self.run_suite("suite.upload(); del suite; time.sleep(1)")
        self.check_end('COMPLETED')
        self.assertLessEqual(len(self.reports()), 3)

    def test_explicit_end(self):
        self.run_suite("suite.start(); suite.abort('no disk'); suite.upload(); time.sleep(0.5)")
        self.check_end('ABORTED', 'no disk')

    def test_exit_without_results(self):
        self.assertEqual(self.run_suite("suite.start(); sys.exit(3)"), 3)
        self.check_end('ABORTED', 'the suite has exited without results')

    def test_exception(self):
        self.assertEqual(self.run_suite("suite.upload(); raise ValueError('password')"), 1)
        self.check_end('ABORTED', 'ValueError')
        self.assertIn('Traceback', self.output)

    @unittest.skipIf(os.name == 'nt', "POSIX signals")
    def test_signals(self):
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(signum=signum):
                self.server.heartbeats.clear()
                self.assertEqual(self.stop_suite(signum), -signum)
                self.check_end('CANCELLED', signum.name)

    @unittest.skipIf(os.name == 'nt', "POSIX signals")
    def test_signal_handler_of_the_suite(self):
        code = "signal.signal(signal.SIGTERM, lambda *args: sys.exit(5)); suite.upload(); time.sleep(30)"
        self.assertEqual(self.stop_suite(signal.SIGTERM, code), 5)
        self.check_end('CANCELLED', 'SIGTERM')

    @unittest.skipIf(os.name == 'nt', "POSIX signals")
    def test_handled_signal_and_no_more_tests(self):
        # The suite stops on its own after the signal
        code = "signal.signal(signal.SIGHUP, lambda *args: None); suite.upload(); time.sleep(2)"
        self.assertEqual(self.stop_suite(signal.SIGHUP, code), 0)
        self.check_end('CANCELLED', 'SIGHUP')

    @unittest.skipIf(os.name == 'nt', "POSIX signals")
    def test_suite_goes_on_after_a_signal(self):
        next_test = "suite.addTest(ptTest('next', scores=[1])); suite.upload()"
        for signum, code in ((signal.SIGHUP, """
                                 signal.signal(signal.SIGHUP, lambda *args: None)
                                 suite.start()
                                 time.sleep(2)
                                 suite.setCurrentTest('next')
                                 """),
                             (signal.SIGINT, """
                                 try:  # start() is inside: with the lock the second heartbeat can come before its end
                                     suite.start()
                                     time.sleep(30)
                                 except KeyboardInterrupt:
                                     pass
                                 ptTest('next').execute('true')
                                 """)):
            with self.subTest(signum=signum):
                self.server.heartbeats.clear()
                self.assertEqual(self.stop_suite(signum, textwrap.dedent(code) + next_test), 0)
                self.check_end('COMPLETED')

    @unittest.skipIf(os.name == 'nt', "POSIX signals")
    def test_sigkill(self):
        self.stop_suite(signal.SIGKILL)
        self.assertEqual({r['status'] for r in self.reports()}, {'RUNNING'})

    @unittest.skipUnless(hasattr(os, 'fork'), "needs fork")
    def test_forked_child_does_not_end_the_job(self):
        self.run_suite("""
            suite.upload()
            for end in (lambda: sys.exit(0), lambda: os.kill(os.getpid(), signal.SIGTERM)):
                if not os.fork():
                    end()
                os.wait()
            time.sleep(0.5)
        """)
        self.check_end('COMPLETED')

    def test_pickle(self):
        self.run_suite("import pickle; suite.upload(); pickle.loads(pickle.dumps(suite)).upload()")
        self.check_end('COMPLETED')
        self.assertEqual(len(self.server.uploads), 2)

    def test_progress(self):
        self.run_suite("""
            suite.start()
            for n in range(3):
                suite.setProgress(n, 4)
                time.sleep(0.5)
            suite.upload()
        """)
        first, last = self.reports()[0], self.reports()[-1]
        self.assertEqual((first['progress_done'], first['progress_total'], first['eta']), (None, None, None))
        self.assertEqual((last['progress_done'], last['progress_total']), (2, 4))
        self.assertAlmostEqual(last['eta'], 0.5, delta=0.3)

    def test_progress_of_the_tests_added_in_advance(self):
        self.run_suite("""
            tests = [ptTest('t%d' % n, status='NOTTESTED') for n in range(4)]
            for t in tests:
                suite.addTest(t)
            suite.start()
            for t in tests:
                t.status = 'SUCCESS'
            suite.upload()
        """)
        self.assertEqual(self.reports()[0]['progress_done'], 0)
        self.assertEqual((self.reports()[-1]['progress_done'], self.reports()[-1]['progress_total']), (4, 4))

    def test_no_progress_if_the_total_is_unknown(self):
        self.run_suite("suite.addTest(ptTest('t')); suite.upload()")
        self.assertIsNone(self.reports()[-1]['progress_total'])

    def test_planned_tests(self):
        self.run_suite("""
            suite.upload()
            suite.planTests('t', ['old'])
            suite.planTests('t', [1, 2], group='g')
            suite.planTests('t', ['1 thread', '2 threads'])
            suite.upload()
        """)
        first, last = self.server.uploads
        self.assertNotIn('planned_tests', first)
        self.assertEqual(last['planned_tests'], [{'tag': 't', 'group': 'g', 'categories': ['1', '2']},
                                                 {'tag': 't', 'group': '', 'categories': ['1 thread', '2 threads']}])

    def test_volume(self):
        self.run_suite('''
            from decimal import Decimal
            suite.start()
            suite.setVolume({'Database size': (1.5, 'GB'), 'Tasks': Decimal(7), 'Storage': ' S3 '})
            time.sleep(0.5)
            for wrong in ({}, 5, {'a': None}, {'a': True}, {'a': float('nan')}, {'a': float('inf')}, {'': 1},
                          {'a' * 65: 1}, {'a': (1, 'x' * 65)}, {n: n for n in range(33)}):
                try:
                    suite.setVolume(wrong)
                except AssertionError as e:
                    assert 'volume' in str(e), e
                else:
                    raise ValueError(wrong)
            suite.upload()
            suite.setVolume({'Tasks': 8})
        ''')
        beats = [beat.get('volume') for _, beat in self.server.heartbeats]
        self.assertIsNone(beats[0])
        volumes = [volume['values'] for volume in beats if volume]
        first = [{'name': 'Database size', 'value': 1.5, 'unit': 'GB'}, {'name': 'Tasks', 'value': 7, 'unit': ''},
                 {'name': 'Storage', 'value': 'S3', 'unit': ''}]
        self.assertEqual(volumes[0], first)
        self.assertEqual(self.server.uploads[0]['volume']['values'], first)
        # The last heartbeat has the last one
        self.assertEqual(volumes[-1], [{'name': 'Tasks', 'value': 8, 'unit': ''}])
        self.assertRegex(beats[-1]['at'], r'^20\d\d-.*T.*[+-]\d\d:\d\d$')

    def test_current_test(self):
        self.run_suite("""
            heartbeat.INTERVAL_SEC = 60
            suite.start()
            suite.setCurrentTest('t', group='g', category=1)
            time.sleep(1.5)
            suite.setCurrentTest('t', group='g', category=1, cmdline='run')
            time.sleep(1.5)
            suite.setCurrentTest(None)
            time.sleep(1.5)
        """)
        # Each change is reported at once, not after the interval
        first, started, named, finished = [data['current_test'] for data in self.reports()][:4]
        self.assertEqual((first, finished), (None, None), self.output)
        self.assertEqual((started['tag'], started['group'], started['category'], started['cmdline']),
                         ('t', 'g', '1', ''))
        self.assertEqual((named['cmdline'], named['begin']), ('run', started['begin']))

    def test_executed_test(self):
        self.run_suite("""
            heartbeat.INTERVAL_SEC = 60
            suite.start()
            test = ptTest('t', group='g', category=1, cmdline='sleep 1.5')
            test.execute()
            time.sleep(1.5)
            test.execute()
            time.sleep(1.5)
        """)
        first, running, finished, again = [data['current_test'] for data in self.reports()][:4]
        self.assertEqual((first, finished), (None, None), self.output)
        self.assertEqual((running['tag'], running['group'], running['category'], running['cmdline']),
                         ('t', 'g', '1', 'sleep 1.5'))
        self.assertEqual(again, running)  # the time counts from the first iteration

    def test_old_server(self):
        self.server.heartbeat_code = 404
        self.assertEqual(self.run_suite("suite.start(); time.sleep(0.5); suite.upload()"), 0)
        self.assertEqual((len(self.reports()), len(self.server.uploads)), (1, 1))

    def test_server_errors_do_not_break_the_suite(self):
        self.server.heartbeat_code = 500
        self.assertEqual(self.run_suite("suite.start(); time.sleep(1); suite.upload()"), 0)
        self.assertGreaterEqual(len(self.reports()), 4)
        self.assertEqual(self.output.count("can't report"), 1)

    def test_turned_off(self):
        self.run_suite("suite._heartbeat_enabled = False; suite.upload()")
        self.run_suite("suite._save_to_file = '-'; suite.start(); suite.upload()")
        self.assertEqual(self.reports(), [])

    def patches(self):
        return [[(t['tag'], t['scores']) for t in tests] for _, tests in self.server.patches]

    def test_live_results(self):
        self.run_suite("""
            suite.start()
            suite.addTest(ptTest('a', scores=[1]))
            suite.addTest(ptTest('b', scores=[2]))
            time.sleep(1.5)
            suite.addTest(ptTest('c', scores=[3]))
            time.sleep(1.5)
            suite.addTest(ptTest('a', scores=[4]))  # one more score of the same test
            time.sleep(1.5)
            suite.upload()
            time.sleep(0.5)
        """)
        self.assertEqual(self.patches(), [[('a', [1]), ('b', [2])], [('c', [3])], [('a', [1, 4])]], self.output)
        upload, = self.server.uploads
        self.assertEqual({path for path, _ in self.server.patches}, {'/api/v1.0/7/job/%s' % upload['uuid']})
        self.assertEqual(self.server.patches[0][1][1], upload['tests'][1])
        self.check_end('COMPLETED')

    def test_live_results_changed_by_the_suite(self):
        self.run_suite("""
            t = ptTest('a', status='NOTTESTED')
            suite.addTest(t)
            suite.start()
            time.sleep(0.5)
            t.add_score(1)
            t.status = 'SUCCESS'
            time.sleep(1)
        """)
        self.assertEqual(self.patches(), [[('a', [1])]])

    def test_live_results_of_a_crashed_suite(self):
        self.run_suite("suite.start(); suite.addTest(ptTest('a', scores=[1])); raise ValueError()")
        self.assertEqual(self.patches(), [[('a', [1])]])
        self.check_end('ABORTED', 'ValueError')

    def test_no_live_results_until_the_old_job_is_replaced(self):
        self.run_suite("""
            suite.uuid = '11111111-2222-11e8-85cb-8c85907924aa'
            suite.start()
            suite.addTest(ptTest('a', scores=[1]))
            time.sleep(1)
            suite.upload()
            suite.addTest(ptTest('b', scores=[2]))
            time.sleep(1)
        """)
        self.assertEqual(self.patches(), [[('b', [2])]])

    def test_many_live_results(self):
        self.run_suite("""
            suite.start()
            for n in range(250):
                suite.addTest(ptTest('t%d' % n, scores=[1]))
            time.sleep(3)
        """)
        self.assertEqual([len(p) for p in self.patches()], [100, 100, 50])

    def test_server_without_live_results(self):
        for code in (400, 404):
            with self.subTest(code=code):
                self.server.patches.clear()
                self.server.uploads.clear()
                self.server.patch_code = code
                self.assertEqual(self.run_suite("""
                    suite.start()
                    suite.addTest(ptTest('a', scores=[1]))
                    time.sleep(1.5)
                    suite.upload()
                """), 0)
                self.assertEqual((len(self.patches()), len(self.server.uploads)), (1, 1))

    def test_live_results_are_sent_again_after_an_error(self):
        self.server.patch_code = 500
        self.run_suite("suite.start(); suite.addTest(ptTest('a', scores=[1])); time.sleep(1.5); suite.upload()")
        self.assertGreater(len(self.patches()), 2)
        self.assertEqual(self.output.count("can't send new results"), 1)
        self.check_end('COMPLETED')

    @unittest.skipIf(os.name == 'nt', "POSIX signals")
    def test_signal_while_results_are_sent(self):
        self.server.patch_delay = 2
        code = "suite.start(); suite.addTest(ptTest('a', scores=[1])); time.sleep(30)"
        self.assertEqual(self.stop_suite(signal.SIGTERM, code), -signal.SIGTERM)
        self.check_end('CANCELLED', 'SIGTERM')

    def test_live_results_turned_off(self):
        self.run_suite("""
            suite._live_results = False
            suite.start()
            suite.addTest(ptTest('a', scores=[1]))
            time.sleep(1)
        """)
        self.assertEqual(self.patches(), [])

    def printed(self, stream=None):
        """What the server has got, in the order of the numbers of the chunks"""
        chunks = {}
        for _, data in self.server.outputs:
            for number, chunk in enumerate(data['chunks'], data['first']):
                chunks[number] = chunk
        self.assertEqual(sorted(chunks), list(range(len(chunks))), "the numbers have gaps")
        return ''.join(chunk['text'] for _, chunk in sorted(chunks.items()) if stream in (None, chunk['stream']))

    def test_output(self):
        code = self.run_suite("""
            suite.start()
            print('to stdout', flush=True)
            print('to stderr', file=sys.stderr)
            os.system('echo from a child; echo an error of a child >&2')
            os.write(1, 'not through Python: \u00e4\\n'.encode())
            suite.upload()
        """)
        self.assertEqual(code, 0, self.output)
        self.assertEqual(self.printed('stdout'), 'to stdout\nfrom a child\nnot through Python: \u00e4\n')
        self.assertIn('to stderr\nan error of a child\n', self.printed('stderr'))
        self.assertEqual(self.server.outputs[0][0], self.server.heartbeats[0][0].replace('/heartbeat', '/output'))
        # The suite prints as it did without the capture
        for line in ('to stdout', 'to stderr', 'from a child', 'an error of a child', 'not through Python'):
            self.assertIn(line, self.output)
        self.check_end('COMPLETED')

    def test_output_has_no_full_paths(self):
        code = self.run_suite("""
            suite.start()
            print('open ' + os.getcwd() + '/k6/a.js', flush=True)
            os.system('echo saved ~/.cache/b.log')
            sys.stdout.write('the last one: ' + os.getcwd()); sys.stdout.flush()
            time.sleep(1)
            suite.upload()
        """)
        self.assertEqual(code, 0, self.output)
        name = os.path.basename(ROOT)
        self.assertEqual(self.printed('stdout'),
                         'open %s/k6/a.js\nsaved ~/.cache/b.log\nthe last one: %s' % (name, name))
        # The terminal has the paths as they are
        self.assertIn('open %s/k6/a.js' % os.path.realpath(ROOT), self.output)
        self.assertNotIn(os.path.expanduser('~'), json.dumps(self.server.heartbeats))

    def test_output_is_sent_while_the_suite_runs(self):
        process = self.start("suite.start(); print('first', flush=True); time.sleep(30)")
        deadline = time.monotonic() + 20
        while not self.server.outputs and time.monotonic() < deadline:
            time.sleep(0.05)
        process.kill()
        self.assertEqual(self.printed(), 'first\n')

    def test_output_of_a_crashed_suite(self):
        self.assertEqual(self.run_suite("suite.start(); print('before'); raise ValueError('boom')"), 1)
        self.assertIn('before\n', self.printed('stdout'))
        self.assertIn('ValueError: boom', self.printed('stderr'))
        self.check_end('ABORTED', 'ValueError')

    def test_output_after_the_end_of_the_job_is_not_caught(self):
        code = self.run_suite("suite.start(); suite.upload(); suite.complete(); "
                              "print('later', flush=True); os.system('echo child later')")
        self.assertEqual(code, 0, self.output)
        self.assertNotIn('later', self.printed())
        self.assertIn('later\nchild later\n', self.output.replace('\r', ''))

    def test_much_output(self):
        code = self.run_suite("""
            suite.start()
            for number in range(20000):
                print('line %06d %s' % (number, 'x' * 100))
            suite.upload()
        """)
        self.assertEqual(code, 0, self.output[-2000:])
        lines = self.printed('stdout').splitlines()
        self.assertEqual((len(lines), lines[0][:11], lines[-1][:11]), (20000, 'line 000000', 'line 019999'))
        self.assertGreater(len(self.server.outputs), 1)

    def test_output_is_sent_again_after_an_error(self):
        self.server.output_code = 500
        process = self.start("suite.start(); print('first', flush=True); "
                             "time.sleep(2); print('second'); suite.upload()")
        time.sleep(1)
        self.server.output_code = 200
        self.output = process.communicate(timeout=30)[0]
        self.assertEqual(self.printed('stdout'), 'first\nsecond\n')

    def test_server_without_output(self):
        self.server.output_code, self.server.output_answer = 404, 'Not found'
        code = self.run_suite("suite.start(); print('first', flush=True); "
                              "time.sleep(1); print('second'); suite.upload()")
        self.assertEqual(code, 0, self.output)
        self.assertIn('first\nsecond\n', self.output)
        self.check_end('COMPLETED')

    def test_full_output(self):
        self.server.output_answer = {'full': True}
        code = self.run_suite("suite.start(); print('first', flush=True); "
                              "time.sleep(1); print('second'); suite.upload()")
        self.assertEqual(code, 0, self.output)
        self.assertEqual(self.printed(), 'first\n')
        self.assertIn('first\nsecond\n', self.output)

    def test_output_turned_off(self):
        code = self.run_suite("""
            suite = ptSuite(project_name='Test', job_title='My job', pt_server_url=sys.argv[1], live_output=False)
            suite.start(); print('first'); suite.upload()
        """)
        self.assertEqual(code, 0, self.output)
        self.assertEqual(self.server.outputs, [])

    # The lock of the host or of the suite, see lock.py

    HELD = {'acquired': False, 'holder': {'job_id': 5, 'title': 'Other'},
            'message': "Waiting for the host mac: job #5 'Other' runs there"}
    FREE = {'acquired': True, 'holder': None, 'message': ''}
    LOCK = "from perftrackerlib import lock; lock.POLL_SEC = 0.3; "

    def test_start_takes_the_lock_of_the_host(self):
        self.server.lock_answers = [self.FREE]
        self.assertEqual(self.run_suite(self.LOCK + "suite.start(); print('locked', suite.locked); suite.upload()"), 0)
        self.assertIn('locked True', self.output)
        (path, data), = self.server.locks
        self.assertEqual(path, '/api/v1.0/7/job/%s/lock' % self.server.uploads[0]['uuid'])
        self.assertEqual((data['scope'], len(data['key']), bool(data['name'])), ('host', 36, True))
        self.check_end('COMPLETED')

    def test_suite_waits_for_the_lock_and_reports_it(self):
        self.server.lock_answers = [self.HELD, self.HELD, self.HELD, self.FREE]
        code = "import datetime; was = suite.begin; suite.start(); "
        code += "print('locked', suite.locked, suite.begin > was); time.sleep(1.5); suite.upload()"
        self.assertEqual(self.run_suite(self.LOCK + code), 0)
        self.assertIn('locked True True', self.output)
        self.assertEqual(len(self.server.locks), 4)
        waiting = [r for r in self.reports() if r['status'] == 'WAITING']
        self.assertTrue(waiting, self.output)
        self.assertEqual({r['status_msg'] for r in waiting}, {self.HELD['message']})
        # It runs after it has got the lock, and ends as usual
        statuses = [data['status'] for _, data in self.server.heartbeats]
        self.assertEqual(statuses[-1], 'COMPLETED')
        self.assertIn('RUNNING', statuses[statuses.index('WAITING'):])

    def test_lock_of_the_suite_and_no_lock(self):
        self.server.lock_answers = [self.FREE]
        self.run_suite("suite.suite_name = 'disk tests'; suite.lock = 'suite'; suite.start(); suite.upload()")
        self.assertEqual([(d['scope'], d['key'], d['name']) for _, d in self.server.locks],
                         [('suite', 'disk tests', 'disk tests')])
        self.server.locks.clear()
        self.run_suite("suite.lock = None; suite.start(); print('locked', suite.locked); suite.upload()")
        self.assertEqual(self.server.locks, [])
        self.assertIn('locked None', self.output)

    def test_option_sets_the_lock(self):
        self.server.lock_answers = [self.FREE]
        code = """
            import optparse
            parser = optparse.OptionParser()
            suite.addOptions(parser)
            suite.handleOptions(parser.parse_args(['--pt-url', sys.argv[1], '--pt-lock', %r])[0])
            suite.upload()
        """
        self.run_suite(code % 'suite')
        self.assertEqual([d['scope'] for _, d in self.server.locks], ['suite'])
        self.server.locks.clear()
        self.run_suite(code % 'none')
        self.assertEqual(self.server.locks, [])

    def test_server_without_locks(self):
        self.assertEqual(self.run_suite("suite.start(); print('locked', suite.locked); suite.upload()"), 0)
        self.assertIn('locked None', self.output)
        self.assertEqual(len(self.server.locks), 1)
        self.check_end('COMPLETED')

    def test_upload_takes_no_lock(self):
        self.server.lock_answers = [self.HELD]
        self.assertEqual(self.run_suite("suite.upload()"), 0)
        self.assertEqual(self.server.locks, [])

    def test_suite_does_not_wait_for_the_job_it_is_a_part_of(self):
        job = '11111111-1111-11e8-85cb-8c85907924ab'
        self.server.lock_answers = [self.FREE, dict(self.HELD, holder={'job_id': 5, 'job_uuid': job, 'title': 'Outer'})]
        inner = "inner = ptSuite(project_name='Test', pt_server_url=%s); inner.start(); "
        inner += "print('inner', inner.locked); inner.upload()"
        outer = self.LOCK + "suite.uuid = '%s'; suite.start(); print('outer', suite.locked); " % job
        # In the same process
        self.assertEqual(self.run_suite(outer + inner % 'sys.argv[1]' + "; suite.upload()"), 0)
        self.assertIn('outer True', self.output)
        self.assertIn('inner None', self.output)
        # In a process that the suite starts
        self.server.locks.clear()
        child = "import sys; from perftrackerlib.client import ptSuite; " + inner % 'sys.argv[1]'
        code = outer + "import subprocess; "
        code += "subprocess.run([sys.executable, '-c', %r, sys.argv[1]], check=True); suite.upload()"
        self.assertEqual(self.run_suite(code % child), 0)
        self.assertIn('inner None', self.output)
        self.assertEqual(len(self.server.locks), 2)

    def test_lock_with_a_timeout(self):
        self.server.lock_answers = [self.HELD]
        code = "suite.lock = None; suite.start(); "
        code += "print('got', lock.acquire(suite, 'host', timeout_sec=0.5)); suite.upload()"
        self.assertEqual(self.run_suite(self.LOCK + code), 0)
        self.assertIn('got False', self.output)
        self.assertEqual(len(self.server.unlocks), 1)

    # A user stops the job in PerfTracker

    def stop_in_perftracker(self, code, by='admin'):
        """The server tells to stop from the second heartbeat. Returns (exit code, seconds)"""
        self.server.stop = {'by': by}
        begin = time.monotonic()
        process = self.start("from perftrackerlib import heartbeat; heartbeat.INTERVAL_SEC = 1; "
                             "heartbeat.STOP_GRACE_SEC = 3\n" + textwrap.dedent(code))
        self.output = process.communicate(timeout=30)[0]
        return process.returncode, time.monotonic() - begin

    def check_stopped(self):
        final = [r for r in self.reports() if r['status'] != 'RUNNING']
        self.assertEqual([(r['status'], r['status_msg']) for r in final],
                         [('CANCELLED', 'Stopped by admin in PerfTracker')], self.output)

    def test_stop_interrupts_the_suite(self):
        for work in ("time.sleep(25)", "import subprocess; subprocess.run(['sleep', '25'])",
                     "threading.Event().wait(25)", "ptTest('a').execute('sleep 25')"):
            with self.subTest(work=work):
                self.server.heartbeats.clear()
                code, seconds = self.stop_in_perftracker("""
                    import threading
                    suite.start()
                    try:
                        %s
                    finally:
                        print('cleaned up')
                """ % work)
                self.assertEqual(code, -signal.SIGINT, self.output)
                self.assertLess(seconds, 10)
                self.assertIn('cleaned up', self.output)
                self.check_stopped()
        self.assertTrue(self.server.heartbeats[0][1]['can_stop'])

    def test_forced_stop_ends_the_commands_too(self):
        # A command that ignores the signals of the stop, in a session of its own
        code, _ = self.stop_in_perftracker("""
            import subprocess
            child = subprocess.Popen([sys.executable, '-c', 'import signal, time; '
                                      'signal.signal(signal.SIGINT, signal.SIG_IGN); '
                                      'signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(25)'],
                                     start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            print('child %d.' % child.pid)
            suite.start()
            while True:
                try:
                    time.sleep(25)
                except KeyboardInterrupt:
                    pass
        """)
        self.assertEqual(code, 130, self.output)
        pid = int(self.output.split('child ')[1].split('.')[0])
        time.sleep(0.5)
        self.assertRaises(ProcessLookupError, os.kill, pid, 0)
        self.check_stopped()

    def test_children_without_ps(self):
        from perftrackerlib import heartbeat
        with subprocess.Popen(['sleep', '25']) as child:
            try:
                self.assertIn((child.pid, os.getpgrp()), heartbeat._get_children())
                if os.path.exists('/proc/self/stat'):
                    self.assertIn([child.pid, os.getpid(), os.getpgrp()], heartbeat._read_proc())
            finally:
                child.kill()

    def test_stop_when_sigint_is_ignored(self):
        # As in a background job of a shell
        code, _ = self.stop_in_perftracker("""
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            suite.start()
            try:
                time.sleep(25)
            finally:
                print('cleaned up')
        """)
        self.assertNotEqual(code, 0)
        self.assertIn('cleaned up', self.output)
        self.check_stopped()

    def test_stop_of_a_suite_that_goes_on(self):
        code, seconds = self.stop_in_perftracker("""
            suite.start()
            while True:
                try:
                    suite.setCurrentTest('next')
                    time.sleep(0.2)
                except KeyboardInterrupt:
                    print('no')
        """)
        self.assertEqual(code, 130, self.output)
        self.assertLess(seconds, 15)
        self.check_stopped()

    def test_stop_when_both_signals_are_ignored(self):
        code, _ = self.stop_in_perftracker("""
            for s in (signal.SIGINT, signal.SIGTERM):
                signal.signal(s, signal.SIG_IGN)
            suite.start()
            time.sleep(25)
        """)
        self.assertEqual(code, 130, self.output)
        self.check_stopped()

    def test_stop_while_the_suite_waits_for_a_lock(self):
        self.server.lock_answers = [self.HELD]
        code, _ = self.stop_in_perftracker("suite.start(); print('no', 'lock')")
        self.assertEqual(code, -signal.SIGINT, self.output)
        # Not the text in the code: the traceback of Python 3.13 and newer shows the code
        self.assertNotIn('no lock', self.output)
        self.assertEqual(self.server.heartbeats[-1][1]['status'], 'CANCELLED')

    def ends(self):
        """{the title of a job: its final status and message}"""
        return {r['title']: (r['status'], r['status_msg']) for r in self.reports() if r['status'] != 'RUNNING'}

    def test_stop_sends_the_last_results(self):
        self.stop_in_perftracker("""
            suite.start()
            try:
                time.sleep(25)
            finally:
                suite.addTest(ptTest('partial', scores=[5]))
        """)
        self.check_stopped()
        self.assertEqual(self.patches(), [[('partial', [5])]])

    def test_stop_ends_all_suites_of_the_process(self):
        self.server.stop_title = 'My job'
        code, _ = self.stop_in_perftracker("""
            other = ptSuite(project_name='Test', job_title='Other', suite_ver='1', pt_server_url=sys.argv[1], lock=None)
            other.start()
            suite.start()
            time.sleep(25)
        """)
        self.assertEqual(code, -signal.SIGINT, self.output)
        self.assertEqual(self.ends(), dict.fromkeys(['My job', 'Other'],
                                                    ('CANCELLED', 'Stopped by admin in PerfTracker')))

    def test_stop_ends_a_suite_that_the_suite_runs(self):
        self.server.stop_title = 'My job'
        code, seconds = self.stop_in_perftracker("""
            import subprocess
            suite.start()
            subprocess.run([sys.executable, '-c', """ + repr(HEADER.replace('My job', 'Nested') + """
suite.start()
try:
    time.sleep(25)
finally:
    print('nested', 'cleaned up')
""") + """, sys.argv[1]])
        """)
        self.assertEqual(code, -signal.SIGINT, self.output)
        self.assertLess(seconds, 15)
        self.assertIn('nested cleaned up', self.output)
        self.assertEqual({title: status for title, (status, _) in self.ends().items()},
                         {'My job': 'CANCELLED', 'Nested': 'CANCELLED'}, self.output)

    def test_stop_of_a_suite_with_threads(self):
        # KeyboardInterrupt ends only the main thread, and Python waits for the other ones at the exit
        code, seconds = self.stop_in_perftracker("""
            import threading
            suite.start()
            threading.Thread(target=time.sleep, args=(25,)).start()
            time.sleep(25)
        """)
        self.assertEqual(code, 130, self.output)
        self.assertLess(seconds, 15)
        self.check_stopped()

    def test_other_answers_do_not_stop(self):
        for answer in (None, False, {}, '', 0):
            with self.subTest(answer=answer):
                self.server.heartbeats.clear()
                self.server.stop = answer
                self.assertEqual(self.run_suite("suite.start(); time.sleep(0.7); suite.upload()"), 0, self.output)
                self.check_end('COMPLETED')

    def test_process_goes_on_after_the_end_of_the_stopped_job(self):
        code, _ = self.stop_in_perftracker("""
            suite.start()
            try:
                time.sleep(25)
            except KeyboardInterrupt:
                suite.cancel('Stopped by admin in PerfTracker')
            time.sleep(4)
            print('other work')
        """)
        self.assertEqual(code, 0, self.output)
        self.assertIn('other work', self.output)
        self.check_stopped()

    # A user pauses the job in PerfTracker

    def pause_in_perftracker(self, code, during_pause=None):
        """The server pauses the job from the second heartbeat, for 2 seconds after the suite has begun to wait"""
        self.server.pause = {'by': 'admin'}
        process = self.start("import logging; logging.basicConfig(level=logging.INFO)\n"
                             "heartbeat.PAUSE_POLL_SEC = 0.2\n" + textwrap.dedent(code))
        deadline = time.monotonic() + 20
        while not self.statuses('PAUSED') and time.monotonic() < deadline and process.poll() is None:
            time.sleep(0.05)
        (during_pause or (lambda process: time.sleep(2)))(process)
        self.server.pause = None
        self.output = process.communicate(timeout=30)[0]
        return process.returncode

    def statuses(self, status):
        return [data for _, data in list(self.server.heartbeats) if data['status'] == status]

    def test_pause_and_resume(self):
        # The time from the end of the first test to the begin of the second one. The first one is not interrupted
        for test in ("ptTest(name).execute('sleep 1')",
                     "suite.setCurrentTest(name); suite.setCurrentTest(name, cmdline='x'); time.sleep(1); "
                     "suite.setCurrentTest(None)",
                     "suite.waitIfPaused(); time.sleep(1)",
                     "time.sleep(1); suite.addTest(ptTest(name, scores=[1])); suite.upload()"):
            with self.subTest(test=test):
                self.server.heartbeats.clear()
                code = self.pause_in_perftracker("""
                    suite.lock = None  # it takes time, and the pause would come before the first test
                    suite.start()
                    def run(name):
                        %s
                    run('first')
                    end = time.monotonic()
                    run('second')
                    print('took %%.1f.' %% (time.monotonic() - end))
                    suite.setProgress(1, 1)
                    suite.upload()
                """ % test)
                self.assertEqual(code, 0, self.output)
                paused = self.statuses('PAUSED')
                self.assertGreater(len(paused), 3)      # it asks more often than a running suite
                self.assertEqual({r['status_msg'] for r in paused}, {'Paused by admin in PerfTracker'})
                self.assertIn('the job is resumed', self.output)
                self.assertEqual(self.statuses('COMPLETED')[0]['status_msg'], '')
                if 'upload' not in test:
                    self.assertGreater(float(re.search(r'took ([\d.]+)\.', self.output).group(1)), 2.5)
        self.assertTrue(paused[0]['can_pause'])

    def test_pause_does_not_count_in_the_remaining_time(self):
        self.pause_in_perftracker("""
            suite.start()
            suite.setProgress(0, 4)
            time.sleep(1)
            suite.setProgress(1, 4)
            suite.waitIfPaused()
            print('eta', '%.0f.' % suite._getProgress()[2], 'paused', heartbeat.pausedSec() > 1.5)
            suite.upload()
        """)
        self.assertIn('eta 3. paused True', self.output)

    def test_stop_and_signals_end_a_paused_suite(self):
        def stop(process):
            self.server.stop = {'by': 'admin'}
            process.wait(timeout=20)

        def interrupt(process):
            process.send_signal(signal.SIGINT)
            process.wait(timeout=20)

        for end, message in ((stop, 'Stopped by admin in PerfTracker'), (interrupt, 'SIGINT')):
            with self.subTest(message=message):
                self.server.heartbeats.clear()
                self.server.stop = None
                code = self.pause_in_perftracker("suite.start(); time.sleep(1); suite.waitIfPaused(); time.sleep(25)",
                                                 end)
                self.assertEqual(code, -signal.SIGINT, self.output)
                self.assertEqual([r['status_msg'] for r in self.statuses('CANCELLED')], [message])

    def test_pause_survives_a_server_that_is_down(self):
        def down(process):
            self.server.heartbeat_code = 500
            time.sleep(1.5)
            self.assertIsNone(process.poll())
            self.server.heartbeat_code = 200

        code = self.pause_in_perftracker("suite.start(); time.sleep(1); begin = time.monotonic(); "
                                         "suite.waitIfPaused(); "
                                         "print('long', time.monotonic() - begin > 1.4); suite.upload()", down)
        self.assertEqual(code, 0, self.output)
        self.assertIn('long True', self.output)

    def test_forked_child_is_not_paused(self):
        # The child has a copy of the pause, and no heartbeats that would end it
        code = self.pause_in_perftracker("""
            suite.start()
            while not heartbeat._pause_reason():
                time.sleep(0.05)
            if os.fork() == 0:
                heartbeat.waitIfPaused()
                os._exit(7)
            print('child', os.waitstatus_to_exitcode(os.wait()[1]))
            suite.waitIfPaused()
            suite.upload()
        """)
        self.assertEqual(code, 0, self.output)
        self.assertIn('child 7', self.output)


if __name__ == '__main__':
    unittest.main()
