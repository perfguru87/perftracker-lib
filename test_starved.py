#!/usr/bin/env python

"""Checks how a limit is found that is too low for the computer around it, without Docker"""

import subprocess
import unittest
from unittest import mock

from perftrackerlib import starved
from perftrackerlib.expect import judge
from perftrackerlib.guards import FREE, LIMITS
from perftrackerlib.starved import CPU, DISK, GB, MEMORY, ptLimitMeter

ONE_CPU = {'NanoCpus': 10 ** 9}
IOPS = {'BlkioDeviceReadIOps': [{'Path': '/dev/vda', 'Rate': 100}], 'BlkioDeviceWriteBps': [
    {'Path': '/dev/vda', 'Rate': 10 ** 7}]}


def stats(cpu=0, memory=0, cache=0):
    return {'cpu_stats': {'cpu_usage': {'total_usage': cpu * 1e9}},
            'memory_stats': {'usage': memory + cache, 'limit': 100, 'stats': {'inactive_file': cache}}}


class Docker:
    def __init__(self, configs):
        self.configs = configs
        self.now = {}

    def running(self):
        return {name: 'id_' + name for name in self.configs}

    def config(self, container):
        return self.configs[container[3:]]

    def stats(self, container):
        return self.now.get(container[3:]) or stats()

    def size(self):
        return 16, 32 * GB


class StarvedTest(unittest.TestCase):
    def values(self, configs, after, host, computer=None, disks=({}, {}), free=None):
        """A step of 10 seconds"""
        docker = Docker(configs)
        meter = ptLimitMeter(docker, configs, disk=mock.Mock(side_effect=disks), memory=lambda: free)
        before = meter.snapshot()
        docker.now = after
        return meter.values(before, meter.snapshot(), 10, host, computer)

    def test_cpu(self):
        """The rule: more than 80% of the limit, and more than 40% are free around it"""
        for used, host, value in ((10, 20, 80), (8.1, 20, 80), (8, 20, 0), (10, 60, 40), (10, 59, 41), (10, 100, 0),
                                  (1, 5, 0)):
            found = self.values({'server': ONE_CPU}, {'server': stats(used)}, {CPU: host})
            self.assertEqual(found[CPU][0], value, (used, host))
            verdict = judge([], LIMITS, {(FREE, key): (v, '%', text) for key, (v, text) in found.items()})[0]
            self.assertEqual(verdict['verdict'], 'disproved' if value > 40 else 'proved', (used, host))

    def test_text(self):
        found = self.values({'db': {'NanoCpus': 2 * 10 ** 9}, 'server': ONE_CPU},
                            {'db': stats(2), 'server': stats(9.9)}, {CPU: 20})
        self.assertEqual(found, {CPU: (
            80, 'server uses 99% of its limit of 1 CPU, with 80% of the 16 CPUs of the Docker host free')})

    def test_memory(self):
        """The cache of files does not count: the kernel gives it back"""
        for item, value in ((stats(memory=90), 70), (stats(memory=50, cache=45), 0)):
            found = self.values({'db': {'Memory': GB}}, {'db': item}, {MEMORY: 30})
            self.assertEqual(found[MEMORY][0], value)

    def test_disk(self):
        def disks(reads, written, busy):
            return ({'vda': {'rios': 0, 'wbytes': 0, 'busy': 0}},
                    {'vda': {'rios': reads, 'wbytes': written, 'busy': busy}})

        for args, value in (((990, 0, 2000), 80), ((0, 9 * 10 ** 7, 2000), 80), ((500, 0, 2000), 0),
                            ((990, 0, 9000), 10)):
            found = self.values({'db': IOPS}, {}, {}, disks=disks(*args))
            self.assertAlmostEqual(found[DISK][0], value, msg=args)
        self.assertEqual(self.values({'db': IOPS}, {}, {}, disks=disks(990, 0, 2000))[DISK][1],
                         'db uses 99% of its limit of 100 reads per second, with 80% of the time of the disk of the '
                         'Docker host free')

    def test_docker_in_a_virtual_machine(self):
        found = self.values({}, {}, {CPU: 95, MEMORY: 90}, computer=30, free=55)
        self.assertEqual({key: value for key, (value, _) in found.items()}, {CPU: 70, MEMORY: 55})
        self.assertRegex(found[CPU][1], r'^The Docker host uses 95% of its 16 CPUs, with 70% of the \d+ CPUs of this '
                                        r'computer free$')
        self.assertEqual(self.values({}, {}, {CPU: 50, MEMORY: 50}, computer=30, free=55),
                         {CPU: (0, ''), MEMORY: (0, '')})

    def test_limited(self):
        """A container without a limit can take everything, so nothing is expected from it"""
        def limited(configs, has_computer=False, disk=None):
            return ptLimitMeter(Docker(configs), configs, disk=disk or (lambda _: {'vda': {}})).limited(has_computer)

        self.assertEqual(limited({'db': {}}), set())
        self.assertEqual(limited({}, True), {CPU, MEMORY})
        self.assertEqual(limited({'db': IOPS, 'server': ONE_CPU}), {CPU, DISK})
        self.assertEqual(limited({'db': {'CpuQuota': 50000, 'Memory': GB}}), {CPU, MEMORY})
        with self.assertLogs(level='WARNING'):  # there is no `cat` in the image
            self.assertEqual(limited({'db': IOPS}, disk=mock.Mock(side_effect=OSError('no'))), set())

    def test_not_measured(self):
        """Docker does not answer, or the container has started again"""
        docker = Docker({'server': ONE_CPU})
        meter = ptLimitMeter(docker, ['server', 'other'])
        after = meter.snapshot()
        self.assertEqual(set(after), {'server'})
        self.assertEqual(meter.values({}, after, 10, {CPU: 20}), {})
        docker.running = mock.Mock(side_effect=OSError('no Docker'))
        with self.assertLogs(level='WARNING') as logs:
            self.assertEqual((meter.snapshot(), meter.snapshot()), ({}, {}))
        self.assertEqual(len(logs.output), 1)

    def test_read_disk(self):
        text = (' 254       0 vda 10 0 80 5 20 0 160 9 0 1234 14 0 0 0 0 0 0\n'
                ' 254       1 vda1 9 0 80 5 20 0 160 9 0 1200 14 0 0 0 0 0 0\n'
                '254:0 rbytes=4096 wbytes=8192 rios=1 wios=2 dbytes=0 dios=0\n7:0 \n')
        with mock.patch.object(subprocess, 'run', return_value=mock.Mock(stdout=text.encode())):
            found = starved.readDisk('db')
        self.assertEqual(found['vda'], {'busy': 1234, 'rbytes': 4096, 'wbytes': 8192, 'rios': 1, 'wios': 2,
                                        'dbytes': 0, 'dios': 0})
        self.assertEqual(found['vda1'], {'busy': 1200})


if __name__ == '__main__':
    unittest.main()
