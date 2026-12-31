#!/usr/bin/env python

"""
Waits until the tested system is quiet, so that the work of one test does not go into the next one: after many writes a
database still writes its files and cleans up.

A fixed pause is too long after most tests and too short after some of them. Here the CPU and the disk of the containers
are compared with the level before the first test. ptGrowthSuite does it before each step, see `quiet` of its run().
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import http.client
import json
import logging
import os
import socket
import subprocess
import time
from dataclasses import dataclass
from urllib.parse import quote

INTERVAL_SEC = 0.25
# It is quiet when so many intervals in a row are quiet
QUIET_INTERVALS = 2
# How long the quiet level is measured before the first step
BASELINE_SEC = 2
# A shorter wait, or one that is not longer than the pause, is not interesting, so its measurements are not sent
NOTABLE_SEC = 3
MAX_SAMPLES = 60
MB = 10 ** 6


@dataclass(frozen=True)
class ptSettle:
    """
    How long the system may work after a step.

    most    - the next step starts after so many seconds anyway, and PerfTracker shows that it was not quiet
    cpu     - so many CPU cores more than the quiet level are still quiet, for all containers together
    disk_mb - the same for the disk, 10^6 bytes per second
    """

    most: float = 30
    cpu: float = 0.2
    disk_mb: float = 5

    def __post_init__(self):
        for name in ('most', 'cpu', 'disk_mb'):
            value = getattr(self, name)
            if type(value) not in (int, float) or not 0 <= value < 1e9:
                raise ValueError("%s must be a number from 0: %r" % (name, value))


class _Connection(http.client.HTTPConnection):
    """HTTP through a socket file"""

    def __init__(self, path):
        super().__init__('localhost', timeout=5)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


class ptDockerLoad:
    """What some containers have used since their start. It asks Docker itself, the command `docker stats` is slow"""

    def __init__(self, containers):
        self._containers = list(containers)
        self._connection = None

    @staticmethod
    def _socketPath():
        host = os.environ.get('DOCKER_HOST') if not os.environ.get('DOCKER_CONTEXT') else None
        if not host:
            done = subprocess.run(['docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
            host = done.stdout.decode('utf-8', 'replace').strip()
        if not host.startswith('unix://'):
            raise OSError("Docker has no local socket: '%s'" % host)
        return host[len('unix://'):]

    def get(self, path):
        """The answer of Docker, from its JSON. Raises OSError or ValueError"""
        try:
            if self._connection is None:
                self._connection = _Connection(self._socketPath())
            self._connection.request('GET', path)
            answer = self._connection.getresponse()
            data = answer.read()
        except (http.client.HTTPException, OSError, subprocess.SubprocessError) as e:
            self._connection = None
            raise OSError(str(e) or type(e).__name__)
        if answer.status != 200:
            raise OSError("Docker answers %s to %s" % (answer.status, path))
        return json.loads(data.decode('utf-8'))

    def stats(self, container):
        """What a container has used since its start, see the Docker API"""
        return self.get('/containers/%s/stats?stream=false&one-shot=true' % quote(container))

    def __call__(self):
        """(CPU seconds, bytes of the disk) of all containers together. Raises OSError or ValueError"""
        cpu = disk = 0
        try:
            for container in self._containers:
                stats = self.stats(container)
                cpu += ((stats.get('cpu_stats') or {}).get('cpu_usage') or {}).get('total_usage') or 0
                for item in (stats.get('blkio_stats') or {}).get('io_service_bytes_recursive') or []:
                    if str(item.get('op')).lower() in ('read', 'write'):
                        disk += item.get('value') or 0
        except ValueError as e:
            self._connection = None
            raise OSError(str(e))
        return cpu / 1e9, disk


class ptQuietWatch:
    """
    Waits between the steps.

        watch = ptQuietWatch(ptDockerLoad(["perf_server", "perf_database"]))
        watch.start()                    # before the first step, when nothing runs
        background_load = watch.wait(0, "Create")  # after the step "Create", for `background_load` of the next tests
    """

    def __init__(self, load, clock=time.monotonic, sleep=time.sleep):
        self._load = load
        self._clock = clock
        self._sleep = sleep
        self._quiet = None  # (CPU cores, bytes per second) without load
        self._is_told = False

    def _failed(self, error):
        if not self._is_told:
            logging.warning("nobody knows if the system is quiet between the steps: %s" % error)
        self._is_told = True

    def _samples(self):
        """Yields (seconds since the first call, CPU cores, bytes per second) of each interval"""
        begin = before = self._clock()
        cpu, disk = self._load()
        while True:
            self._sleep(INTERVAL_SEC)
            now, (new_cpu, new_disk) = self._clock(), self._load()
            passed = max(now - before, 1e-3)
            # A container that has started again counts from zero
            yield now - begin, max(0, new_cpu - cpu) / passed, max(0, new_disk - disk) / passed
            before, cpu, disk = now, new_cpu, new_disk

    def start(self):
        """Measures the level without load"""
        try:
            found = []
            for at, cpu, disk in self._samples():
                found.append((cpu, disk))
                if at >= BASELINE_SEC:
                    break
        except OSError as e:
            return self._failed(e)
        middle = len(found) // 2
        self._quiet = tuple(sorted(values)[middle] for values in zip(*found))
        logging.info("without load the containers use %.2f CPU cores and %.1f MB/s of the disk" % (
            self._quiet[0], self._quiet[1] / MB))

    def wait(self, least, after='', settle=ptSettle()):
        """
        Returns when the system is quiet, but not before `least` seconds, and not after settle.most.

        after - the step whose work is waited for
        """
        begin = self._clock()
        unknown = {'quiet': None, 'wait': least, 'after': after}
        if self._quiet is None or not settle.most:
            self._sleep(least)
            return unknown
        limit = (self._quiet[0] + settle.cpu, self._quiet[1] + settle.disk_mb * MB)
        samples, streak = [], 0
        try:
            for at, cpu, disk in self._samples():
                samples.append([round(at, 2), round(cpu, 3), round(disk)])
                streak = streak + 1 if cpu <= limit[0] and disk <= limit[1] else 0
                # It must be quiet right before the next step, and not only at the beginning of the pause
                if at >= least and (streak >= QUIET_INTERVALS or at >= settle.most):
                    break
        except OSError as e:
            self._failed(e)
            self._sleep(max(0, least - (self._clock() - begin)))
            return unknown
        is_quiet = streak >= QUIET_INTERVALS
        if is_quiet:
            # The first test can begin while the system still starts, then the real quiet level is lower
            last = samples[-QUIET_INTERVALS:]
            self._quiet = tuple(min(old, sum(s[n] for s in last) / len(last)) for n, old in enumerate(self._quiet, 1))
        waited = samples[-1][0]
        is_notable = not is_quiet or waited >= max(NOTABLE_SEC, least + 1)
        if not is_quiet:
            logging.warning("the system is still busy %.0f s after '%s': %.2f CPU cores, %.1f MB/s of the disk" % (
                waited, after, samples[-1][1], samples[-1][2] / MB))
        elif is_notable:
            logging.info("waited %.1f s for the work after '%s'" % (waited, after))
        found = {'quiet': is_quiet, 'wait': waited, 'after': after}
        if is_notable:
            step = -(-len(samples) // MAX_SAMPLES)
            found['limit'] = {'cpu': round(limit[0], 3), 'disk': round(limit[1])}
            found['samples'] = samples[::-1][::step][::-1]  # the last one is always there
        return found
