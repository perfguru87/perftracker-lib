#!/usr/bin/env python

"""Checks the profiles of containers and what ptDocker does with them, without Docker"""

import json
import os
import subprocess
import unittest
from unittest import mock

from perftrackerlib import containers
from perftrackerlib.client import ptHost
from perftrackerlib.containers import GB, ptContainersWatch, ptDocker, ptDockerException, ptLimits, ptProfiles

DATA = {
    'common': {'client': {'cpus': 4, 'memory_gb': 2}},
    'external': {'monitoring': {'cpus': 1, 'memory_gb': 2}},
    'profiles': {
        'small': {'about': 'a small one', 'server': {'cpus': 2, 'memory_gb': 8},
                  'database': {'cpus': 2, 'memory_gb': 8, 'disk_iops': 3600, 'disk_mbps': 80}},
        'unlimited': {'server': {}, 'database': None},
    },
}


class LimitsTest(unittest.TestCase):
    def test_text(self):
        self.assertEqual(str(ptLimits(0.5, 2, 100)), '0.5 CPU, 2 GB RAM, IO: 100 iops, unlim MB/sec')
        self.assertEqual(str(ptLimits()), 'unlim CPU, unlim GB RAM, IO: unlim iops, unlim MB/sec')

    def test_wrong(self):
        for value in (-1, '2', None, True, float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                ptLimits(cpus=value)

    def test_compose(self):
        self.assertEqual(ptLimits().composeService(), {})
        self.assertEqual(ptLimits(1.5, 0.5).composeService(),
                         {'cpus': 1.5, 'mem_limit': GB // 2, 'memswap_limit': GB // 2})
        self.assertEqual(ptLimits(disk_iops=100, disk_mbps=80).composeService('/dev/vdb'), {'blkio_config': {
            'device_read_iops': [{'path': '/dev/vdb', 'rate': 100}],
            'device_write_iops': [{'path': '/dev/vdb', 'rate': 100}],
            'device_read_bps': [{'path': '/dev/vdb', 'rate': 80000000}],
            'device_write_bps': [{'path': '/dev/vdb', 'rate': 80000000}]}})
        with self.assertRaises(ValueError):
            ptLimits(disk_iops=100).composeService()

    def test_reads_and_writes(self):
        limits = ptLimits(disk_read_iops=500, disk_write_iops=200)
        self.assertEqual(str(limits), 'unlim CPU, unlim GB RAM, IO: 500 read / 200 write iops, unlim MB/sec')
        self.assertEqual(limits.composeService('/dev/vdb'), {'blkio_config': {
            'device_read_iops': [{'path': '/dev/vdb', 'rate': 500}],
            'device_write_iops': [{'path': '/dev/vdb', 'rate': 200}]}})
        # One of them is enough, and the other one is disk_iops then
        self.assertEqual(ptLimits(disk_iops=100, disk_read_iops=0).diskIops(), {'disk_write_iops': 100})
        self.assertEqual(list(ptLimits(disk_write_iops=200).composeService('/dev/vdb')['blkio_config']),
                         ['device_write_iops'])
        # The server gets one number if they are the same: an older one knows only this name
        self.assertEqual(ptLimits(disk_read_iops=300, disk_write_iops=300).diskIops(), {'disk_iops': 300})
        self.assertEqual(ptLimits().diskIops(), {})
        self.assertEqual(limits.override({'disk_iops': 50}).iops, (50, 50))
        self.assertEqual(ptLimits(disk_iops=100).override({'disk_read_iops': 500}).iops, (500, 100))
        for value in (-1, '2', True):
            with self.assertRaises(ValueError):
                ptLimits(disk_read_iops=value)
        node = ptProfiles({'profiles': {'p': {'database': {'disk_read_iops': 500, 'disk_write_iops': 200}}}},
                          default='p')['p'].addNodes(ptHost('h'))['database']
        self.assertEqual((node.disk_iops, node.disk_read_iops, node.disk_write_iops), (None, 500, 200))


class ProfilesTest(unittest.TestCase):
    def test_profiles(self):
        profiles = ptProfiles(DATA)
        self.assertEqual((list(profiles), profiles.default), (['small', 'unlimited'], 'small'))
        small = profiles['small']
        self.assertEqual(small.containers, {'client': ptLimits(4, 2), 'server': ptLimits(2, 8),
                                            'database': ptLimits(2, 8, 3600, 80)})
        self.assertEqual(small.external, {'monitoring': ptLimits(1, 2)})
        self.assertEqual(small.total(), (9, 20))
        self.assertTrue(small.has_disk)
        self.assertEqual(profiles['unlimited'].containers['database'], ptLimits())
        self.assertFalse(profiles['unlimited'].has_disk)
        # The other containers are not in the file, somebody else starts them
        self.assertEqual(set(small.composeFile('/dev/vdb')['services']), {'client', 'server', 'database'})
        self.assertEqual(profiles['unlimited'].composeFile(),
                         {'services': {'client': {'cpus': 4, 'mem_limit': 2 * GB, 'memswap_limit': 2 * GB}}})

    def test_overrides(self):
        profiles = ptProfiles(DATA, None, {
            'common': {'client': {'cpus': 1}, 'cache': {'memory_gb': 1}},
            'profiles': {'small': {'database': {'memory_gb': 4, 'disk_iops': 0}, 'client': {'memory_gb': 3}},
                         'tiny': {'server': {'cpus': 1}}},
        }, default='tiny')
        self.assertEqual(profiles['small'].containers, {
            'client': ptLimits(1, 3), 'cache': ptLimits(0, 1), 'server': ptLimits(2, 8),
            'database': ptLimits(2, 4, 0, 80)})
        self.assertEqual(profiles['small'].about, 'a small one')
        self.assertEqual(profiles['unlimited'].containers['client'], ptLimits(1, 2))
        self.assertEqual(profiles.default, 'tiny')
        self.assertEqual(profiles['tiny'].containers['server'], ptLimits(1))
        self.assertEqual(ptProfiles(DATA)['small'].containers['client'], ptLimits(4, 2))  # DATA has not changed

    def test_new_profile_gets_the_base(self):
        """A profile that only an override has still gets the common and the external containers"""
        tiny = ptProfiles(DATA, {'profiles': {'tiny': {'server': {'cpus': 1}}}})['tiny']
        self.assertEqual(tiny.containers, {'client': ptLimits(4, 2), 'server': ptLimits(1)})
        self.assertEqual(tiny.external, {'monitoring': ptLimits(1, 2)})

    def test_mistakes(self):
        for data, text in (({'profiles': {'a': {'server': {'cpu': 1}}}}, "profile 'a': server: unknown limits: cpu"),
                           ({'profiles': {'a': {'server': {'cpus': 'x'}}}}, "profile 'a': server: cpus must be"),
                           ({'profiles': {'a': {'server': 5}}}, "profile 'a': server"),
                           ({'profile': {}}, 'unknown sections'), ({}, 'no profiles')):
            with self.assertRaisesRegex(ValueError, text):
                ptProfiles(data)
        with self.assertRaisesRegex(KeyError, 'small, unlimited'):
            ptProfiles(DATA, default='big')

    def test_help(self):
        text = ptProfiles(DATA).help()
        self.assertIn('small      a small one (default)', text)
        self.assertIn('monitoring: 1 CPU, 2 GB RAM', text)
        self.assertIn('client:     4 CPU, 2 GB RAM', text)

    def test_nodes(self):
        host = ptHost('host')
        ptProfiles(DATA, {'common': {'client': {'cpus': 0.5}}})['small'].addNodes(host, 'perf_%s')
        nodes = {node.name: node for node in host.children}
        self.assertEqual(set(nodes), {'perf_client', 'perf_server', 'perf_database'})
        node = nodes['perf_database']
        self.assertEqual((node.cpus, node.ram_mb, node.disk_iops, node.disk_mbps, node.node_type),
                         (2, 8192, 3600, 80, 'Docker container'))
        self.assertEqual((nodes['perf_client'].cpus, nodes['perf_client'].params[:7]), (0, '0.5 CPU'))
        host = ptHost('host')
        ptProfiles(DATA)['small'].addNodes(host, {'server': 'web'})
        self.assertEqual({node.name for node in host.children}, {'client', 'web', 'database'})


class DockerTest(unittest.TestCase):
    """The commands of docker and colima get their answers from here"""

    COLIMA = 'unix:///Users/me/.colima/default/docker.sock'

    def setUp(self):
        self.commands = []
        self.info = {'NCPU': 8, 'MemTotal': 16732606464, 'CgroupVersion': '2'}
        self.answers = {'context': self.COLIMA, 'ps': 'aaa\nbbb'}
        for patch in (mock.patch.object(containers.subprocess, 'run', self.run_command),
                      mock.patch.object(containers.os, 'cpu_count', return_value=18),
                      mock.patch.object(containers.os, 'sysconf', side_effect={
                          'SC_PAGE_SIZE': 1, 'SC_PHYS_PAGES': 64 * GB}.get),
                      mock.patch.dict(os.environ)):
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop('DOCKER_HOST', None)
        os.environ.pop('DOCKER_CONTEXT', None)
        self.small, self.unlimited = (ptProfiles(DATA)[name] for name in ('small', 'unlimited'))

    def run_command(self, command, **kwargs):
        self.commands.append(' '.join(command))
        if command[:2] == ['colima', 'start']:
            self.info['NCPU'] = int(command[command.index('--cpus') + 1])
            self.info['MemTotal'] = int(command[command.index('--memory') + 1]) * GB * 0.975
        answer = json.dumps(self.info) if command[1] == 'info' else self.answers.get(command[1], '')
        if isinstance(answer, Exception):
            raise answer
        code = 1 if answer is None else 0
        return subprocess.CompletedProcess(command, code, (answer or '').encode(), b'it failed')

    def test_no_docker(self):
        self.info = {'ServerErrors': ['cannot connect']}
        with self.assertRaisesRegex(ptDockerException, 'cannot connect'):
            ptDocker()
        with mock.patch.object(containers.subprocess, 'run', side_effect=OSError('not found')):
            with self.assertRaisesRegex(ptDockerException, 'not found'):
                ptDocker()

    def test_colima(self):
        self.assertEqual(ptDocker().colima, 'default')
        for host, name in (('unix:///var/run/docker.sock', None),
                           ('unix:///home/me/.config/colima/my/docker.sock', 'my'),
                           ('unix:///Users/me/.docker/run/docker.sock', None)):
            self.answers['context'] = host
            self.assertEqual(ptDocker().colima, name)
        os.environ['DOCKER_HOST'] = self.COLIMA
        self.assertEqual(ptDocker().colima, 'default')
        os.environ['DOCKER_CONTEXT'] = 'other'  # stronger than DOCKER_HOST
        self.assertIsNone(ptDocker().colima)

    def test_problems(self):
        docker = ptDocker()
        errors, warnings = docker.problems(self.small)
        self.assertEqual((errors, len(warnings)), ([], 1))
        self.assertIn('9 CPUs and 20 GB, but Docker has 8 CPUs and 15.6 GB', warnings[0])
        self.assertEqual(docker.problems(self.unlimited), ([], []))
        with self.assertLogs(level='WARNING') as logs:
            docker.check(self.small)
        self.assertIn('colima stop -p default && colima start -p default --cpus 10 --memory 22', logs.output[0])

        medium = ptProfiles(DATA, {'profiles': {'small': {'server': {'memory_gb': 16}}}})['small']
        with self.assertRaisesRegex(ptDockerException, "server of the profile 'small' needs 2 CPU, 16 GB RAM"):
            docker.check(medium)
        self.info['CgroupVersion'] = '1'
        with self.assertRaisesRegex(ptDockerException, 'cgroup v2'):
            ptDocker().check(self.small)

    def test_needed_size(self):
        docker = ptDocker()
        self.assertEqual(docker.neededSize(self.small), (10, 22))
        self.assertEqual(docker.neededSize(self.unlimited), (8, 16))  # never less than now
        self.answers['context'] = 'unix:///var/run/docker.sock'
        self.assertIn('10 CPUs and 22 GB in its settings', ptDocker().resizeHelp(self.small))
        large = ptProfiles(DATA, {'common': {'server': {'cpus': 16}}})['small']
        self.assertIn('this computer has 18 and 64 GB', docker.resizeHelp(large))

    def test_resize(self):
        docker = ptDocker()
        self.commands.clear()
        self.assertTrue(docker.resize(self.small))
        self.assertEqual(self.commands[:5], [
            'docker ps -q --no-trunc', 'colima stop -p default',
            'colima start -p default --cpus 10 --memory 22', 'docker start aaa', 'docker start bbb'])
        self.assertEqual((docker.cpus, docker.problems(self.small)), (10, ([], [])))
        self.commands.clear()
        self.assertFalse(docker.resize(self.small))
        self.assertEqual(self.commands, [])

    def test_resize_a_container_fails(self):
        docker = ptDocker()
        self.answers['start'] = None
        real = self.run_command

        def run_command(command, **kwargs):
            if command[0] == 'colima':
                return subprocess.CompletedProcess(command, 0, b'', b'')
            return real(command, **kwargs)

        with mock.patch.object(containers.subprocess, 'run', run_command), self.assertLogs(level='WARNING') as logs:
            docker.resize(self.small)
        self.assertEqual(len(logs.output), 2)

    def test_resize_impossible(self):
        docker = ptDocker()
        self.commands.clear()
        with self.assertRaisesRegex(ptDockerException, 'smaller profile'):
            docker.resize(ptProfiles(DATA, {'common': {'server': {'cpus': 16}}})['small'])
        docker.colima = None
        with self.assertRaisesRegex(ptDockerException, 'in its settings'):
            docker.resize(self.small)
        self.assertEqual(self.commands, [])

    def test_disk(self):
        self.answers['run'] = '/dev/vdb\n'
        self.assertEqual(ptDocker().dataDisk('postgres:18'), '/dev/vdb')
        self.answers['run'] = None
        with self.assertRaisesRegex(ptDockerException, 'without limits of the disk'):
            ptDocker().dataDisk('postgres:18')

    def test_watch(self):
        watch = ptContainersWatch(['db'])

        def state(kills=None, **state):
            self.answers['inspect'] = json.dumps(state) if state else None
            self.answers['exec'] = None if kills is None else 'low 0\noom 5\noom_kill %d' % kills
            return watch.problems()

        self.assertEqual(state(0, Running=True), [])
        self.assertEqual(state(2, Running=True), ['db was out of memory'])
        self.assertEqual(state(2, Running=True), [])
        self.assertEqual(state(None, Running=True), [])  # an image without cat
        self.assertEqual(state(Running=False, OOMKilled=True), ['db was out of memory and stopped'])
        self.assertEqual(state(Running=False, OOMKilled=True), [])
        self.assertEqual(state(0, Running=True), [])
        self.assertEqual(state(), ['db does not run any more'])


if __name__ == '__main__':
    unittest.main()
