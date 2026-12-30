#!/usr/bin/env python

"""Checks how the load client and the computer are measured, without Docker"""

import os
import tempfile
import time
import unittest
from unittest import mock

from perftrackerlib import guards
from perftrackerlib.expect import judge
from perftrackerlib.guards import CLIENT, FREE, GUARDS, HOST, THIS, UNUSED_DISK, countLogErrors, ptGuardMeter

from perftrackerlib.starved import ptLimitMeter


def stats(cpu, stopped=0, memory=0):
    return {'cpu_stats': {'cpu_usage': {'total_usage': cpu * 1e9}, 'online_cpus': 16,
                          'throttling_data': {'throttled_periods': stopped}},
            'memory_stats': {'usage': memory + 5, 'limit': 100, 'stats': {'inactive_file': 5}}}


class Docker:
    """Answers with the next moment of a list: {name: (id, stats, cores)}"""

    def __init__(self, *moments):
        self.moments = list(moments)

    def clients(self, name):
        self.now = self.moments.pop(0)
        if isinstance(self.now, Exception):
            raise self.now
        return {name: item[0] for name, item in self.now.items()}

    def _of(self, container):
        return next(item for item in self.now.values() if item[0] == container)

    def stats(self, container):
        return self._of(container)[1]

    def cores(self, container):
        return self._of(container)[2]

    def size(self):
        return 16, 32 * 2 ** 30


class GuardsTest(unittest.TestCase):
    def setUp(self):
        self.watch = mock.Mock()
        self.watch.return_value.stop.return_value = 0

    def measure(self, *moments, client='perf_client', kernel=((100, 1000), 40), kernel2=((400, 2000), 50)):
        meter = ptGuardMeter(client, Docker(*moments), mock.Mock(side_effect=[kernel, kernel2]),
                             mock.Mock(side_effect=[(10, 100), (60, 200)]), mock.Mock(side_effect=[0, 10]), self.watch,
                             limits=lambda docker, tested: ptLimitMeter(docker, tested, memory=lambda: 50))
        with mock.patch.object(guards.sys, 'platform', 'darwin'):
            meter.start()
            return {key: value[0] for key, value in meter.stop().items()}

    def test_measure(self):
        found = self.measure({'perf_client': ('a', stats(5, 10, 20), 4)}, {'perf_client': ('a', stats(35, 30, 60), 4)})
        self.assertEqual(found, {
            (CLIENT, 'CPU used, % of its limit'): 75, (CLIENT, 'time stopped by its CPU limit'): 20,
            (CLIENT, 'memory used, % of its limit'): 60, (HOST, 'CPU used'): 30, (HOST, 'memory used'): 50,
            (THIS, 'CPU used'): 50, (FREE, 'CPU'): 0, (FREE, 'memory'): 0})
        verdicts = {e['what']: e['verdict'] for e in judge([], GUARDS, {key: (v, '%') for key, v in found.items()})}
        self.assertEqual({what: verdict for what, verdict in verdicts.items() if verdict != 'proved'}, {
            'Load client: time stopped by its CPU limit': 'disproved', UNUSED_DISK.what: 'not_measured'})

    def test_limits(self):
        """The tested containers are compared with the computer around them, also without a load client"""
        limits = mock.Mock()
        limits.return_value.snapshot.side_effect = [{'server': 'before'}, {'server': 'after'}]
        limits.return_value.values.return_value = {'CPU': (80, 'server is at its limit')}
        kernel = mock.Mock(side_effect=[((100, 1000), 40), ((400, 2000), 50)])
        meter = ptGuardMeter(None, Docker(), kernel, mock.Mock(side_effect=[(10, 100), (10, 100), (60, 200)]),
                             mock.Mock(side_effect=[0, 10]), tested=['server'], limits=limits)
        with mock.patch.object(guards.sys, 'platform', 'darwin'):
            meter.limited()
            limits.return_value.limited.assert_called_once_with(True)
            meter.start()
            found = meter.stop()
        kernel.assert_called_with('server')
        limits.return_value.values.assert_called_once_with(
            {'server': 'before'}, {'server': 'after'}, 10, {'CPU': 30, 'memory': 50}, 50)
        self.assertEqual(found[(FREE, 'CPU')], (80, '%', 'server is at its limit'))
        # Without a container there is nothing to compare
        with mock.patch.object(guards.sys, 'platform', 'darwin'):
            self.assertEqual(ptGuardMeter(None, Docker()).limited(), set())

    def test_the_highest_memory(self):
        """The load tool has ended before the second moment, and its memory is free again"""
        self.watch.return_value.stop.return_value = 95
        found = self.measure({'perf_client': ('a', stats(5), 4)}, {'perf_client': ('a', stats(7, 0, 1), 4)})
        self.assertEqual(found[(CLIENT, 'memory used, % of its limit')], 95)
        self.watch.assert_called_once_with('perf_client')

    def test_memory_watch(self):
        with mock.patch.object(guards._MemoryWatch, 'INTERVAL_SEC', 0.001), \
                mock.patch.object(guards, '_Docker') as docker:
            docker.return_value.clients.return_value = {'perf_client': 'a'}
            moments = [stats(0, 0, 30), OSError('ended'), stats(0, 0, 70)] + [stats(0)] * 9999
            docker.return_value.stats.side_effect = moments
            watch = guards._MemoryWatch('perf_client')
            watch.start()
            while docker.return_value.stats.call_count < 5:
                time.sleep(0.001)
            self.assertEqual(watch.stop(), 70)

    def test_the_busiest_client_counts(self):
        """A container that is new, or has started again, counts from zero. Without a limit it can use all CPUs"""
        found = self.measure({'perf_client': ('a', stats(5), 4)},
                             {'perf_client': ('a', stats(7), 4), 'perf_clients_01': ('b', stats(80), None)})
        self.assertEqual(found[(CLIENT, 'CPU used, % of its limit')], 50)

    def test_not_measured(self):
        found = self.measure({}, {})  # the client is not there
        self.assertEqual(set(found), {(THIS, 'CPU used')})
        with self.assertLogs(level='WARNING') as logs:
            found = self.measure(OSError('no Docker'), OSError('no Docker'))
        self.assertEqual((set(found), len(logs.output)), ({(THIS, 'CPU used')}, 1))
        self.assertEqual(ptGuardMeter('perf_client', Docker()).stop(), {})

    def test_names(self):
        docker = guards._Docker()
        docker.get = lambda path: [{'Names': ['/' + name], 'Id': name} for name in (
            'perf_client', 'perf_clients_01', 'perf_client-2', 'perf_client_old', 'my_perf_client', 'perf_server')]
        self.assertEqual(set(docker.clients('perf_client')), {'perf_client', 'perf_clients_01', 'perf_client-2'})

    def test_running_containers(self):
        """`db` can be the beginning of the ID of another container"""
        with mock.patch.object(guards._Docker, 'get', return_value=[{'Names': ['/perf_db'], 'Id': 'db12'}]):
            self.assertEqual(guards.runningContainers(['db', 'perf_db']), ['perf_db'])
        with mock.patch.object(guards._Docker, 'get', side_effect=OSError('no')), self.assertLogs(level='WARNING'):
            self.assertEqual(guards.runningContainers(['db']), [])

    def test_log_errors(self):
        lines = {
            '2026-12-29T13:48:36.249Z  WARN http_request: an error': 0,
            '2026-12-29T13:48:36.249Z \x1b[31mERROR\x1b[0m db: it is closed': 1,
            '2026-12-29T13:48:38.532Z  INFO access_log: uri=/error': 0,
            'time="2026-12-29T13:48:38Z" level=warning msg="Request Failed" error="refused"': 0,
            'time="2026-12-29T13:48:38Z" level=error msg="GET job/1 500"': 1,
            '2026-12-29 13:48:38 UTC [7] FATAL:  too many clients': 1,
            '2026-12-29 13:48:38 UTC [7] LOG:  no ERROR here': 0,
            '{"level":"error","msg":"no"}': 1,
            'tenant 5: http_500': 0}
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'a.log')
            for line, count in lines.items():
                with open(path, 'w') as f:
                    f.write(line + '\n')
                self.assertEqual(countLogErrors(path), count, line)


if __name__ == '__main__':
    unittest.main()
