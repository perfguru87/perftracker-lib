#!/usr/bin/env python

"""
What every run expects without a word from the suite: the load client and the computer have room, and nobody writes an
error into a log. ptGrowthSuite.run() uses these lists by default, and an own list or [] instead of one of them turns it
off or changes it:

    suite.run(tests)                                                   # everything below
    suite.run(tests, guards=[g for g in GUARDS if g is not COMPUTER])  # without one of them
    suite.run(tests, guards=[], errors=[])                             # nothing. The same as --no-guards

They need no VictoriaMetrics: ptGuardMeter asks Docker and the kernel before and after each step, which takes about 0.1
seconds and is not a part of the load. So a value is an average of the whole step. Only the memory of the load client is
the highest one, measured once per second: the load tool gives it back when it ends.

The pressure of the Docker host (PSI) is not one of them on purpose. A container that waits because of its own limit
counts as pressure of the whole host too, so a tested server at its limit looks like a computer without free CPUs.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import datetime
import logging
import re
import subprocess
import sys
import threading
import time

from perftrackerlib.expect import ptExpect
from perftrackerlib.metrics.names import docker_host, errors, load_client, this_computer
from perftrackerlib.settle import ptDockerLoad

CLIENT, HOST, THIS, ERRORS = 'Load client', 'Docker host', 'This computer', 'Errors'

CLIENT_CPU = ptExpect(load_client.cpu_percent < 80,
                      because="a client without a free CPU sends less than it should, so it is its own result")
CLIENT_THROTTLED = ptExpect(load_client.throttled_percent < 5,
                            because="a client that is stopped measures its own pauses as the latency of the server")
CLIENT_MEMORY = ptExpect(load_client.memory_percent < 90,
                         because="a client without memory slows down or is killed")
HOST_CPU = ptExpect(docker_host.cpu_percent < 90,
                    because="without a free CPU the containers disturb each other, and it is a test of the computer")
HOST_MEMORY = ptExpect(docker_host.memory_percent < 95, because="a computer without memory swaps, or kills a container")
COMPUTER = ptExpect(this_computer.cpu_percent < 90,
                    because="other programs take the CPUs from the virtual machine of Docker, and it can't see that")

# About the test itself: PerfTracker does not use the results of a step with a disproved one
GUARDS = [CLIENT_CPU, CLIENT_THROTTLED, CLIENT_MEMORY, HOST_CPU, HOST_MEMORY, COMPUTER]

SERVER_LOG = ptExpect(errors.server_log_lines == 0,
                      because="a server that answers can still fail inside, and only its log says so")
CLIENT_LOG = ptExpect(errors.client_log_lines == 0,
                      because="the load tool writes there what it could not do: a failed request, a wrong answer")
CONTAINERS = ptExpect(errors.failed_containers == 0,
                      because="the tested system must survive the load")

# About the tested system. The failed requests are not here: `errors_allowed` of a step is about them, 0.01% by default
LOG_ERRORS = [SERVER_LOG, CLIENT_LOG, CONTAINERS]

# The first level of a line decides, so an INFO about an error is not an error
_LEVEL = re.compile(rb"\b(FATAL|CRITICAL|PANIC|ERROR|WARNING|WARN|NOTICE|INFO|LOG|DEBUG|TRACE)\b", re.IGNORECASE)
_BAD = (b'FATAL', b'CRITICAL', b'PANIC', b'ERROR')
_MAYBE = re.compile(rb"FATAL|CRITICAL|PANIC|ERROR", re.IGNORECASE)
_COLOR = re.compile(rb"\x1b\[[0-9;]*m")
_TIME = re.compile(rb"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d")


def logErrorTimes(path):
    """
    {moment: the number of its lines with the level ERROR or worse} of a log, to show them over time. The moments are
    datetime with whole seconds, in UTC like in the logs of the servers. A line without a time belongs to the error
    before it, so it is not counted
    """
    found = {}
    with open(path, 'rb') as f:
        for line in f:
            line = line[:1000]
            if not _MAYBE.search(line):
                continue
            line = _COLOR.sub(b'', line)[:400]
            level, moment = _LEVEL.search(line), _TIME.search(line[:80])
            if level and moment and level.group(1).upper() in _BAD:
                second = datetime.datetime.fromisoformat(moment.group().decode()).replace(tzinfo=datetime.timezone.utc)
                found[second] = found.get(second, 0) + 1
    return found


def countLogErrors(path):
    """The number of lines with the level ERROR or worse in a log of a server, a database, or a load tool"""
    count = 0
    with open(path, 'rb') as f:
        for line in f:
            line = line[:1000]
            if _MAYBE.search(line):  # it is much faster than the rest, and most lines have no error
                level = _LEVEL.search(_COLOR.sub(b'', line)[:400])
                count += bool(level and level.group(1).upper() in _BAD)
    return count


class _Docker(ptDockerLoad):
    """Asks Docker about the containers of the load client"""

    def __init__(self):
        super().__init__([])
        self._limits = {}  # {id of a container: CPU cores or None}

    def running(self):
        """{name: id} of all running containers"""
        return {name.lstrip('/'): item['Id'] for item in self.get('/containers/json') for name in item['Names']}

    def clients(self, name):
        """{name: id} of the running containers of the load client: 'perf_client' has 'perf_clients_01' too"""
        return {key: value for key, value in self.running().items()
                if key.startswith(name) and re.match(r's?([_-]\d+)?$', key[len(name):])}

    def cores(self, container):
        if container not in self._limits:
            limits = self.get('/containers/%s/json' % container).get('HostConfig') or {}
            quota, period = limits.get('CpuQuota') or 0, limits.get('CpuPeriod') or 100000
            self._limits[container] = (limits.get('NanoCpus') or 0) / 1e9 or max(quota, 0) / period or None
        return self._limits[container]


def runningContainers(names):
    """The names of the containers that run. Docker takes an unknown name as the beginning of an ID, so an answer about
    `db` can be about another container"""
    try:
        running = _Docker().running()
    except (OSError, ValueError) as e:
        logging.warning("Docker does not tell its containers: %s" % e)
        return []
    return [name for name in names if name in running]


def _kernel(container=None):
    """(busy, all) CPU time of the computer that runs the containers, and the part of its memory in use, in %.
    /proc of a container is about the whole machine"""
    files = ['/proc/stat', '/proc/meminfo']
    if container is None:
        text = ''
        for name in files:
            with open(name) as f:
                text += f.read()
    else:
        text = subprocess.run(['docker', 'exec', container, 'cat'] + files, stdout=subprocess.PIPE, timeout=20,
                              stderr=subprocess.PIPE, check=True).stdout.decode('utf-8', 'replace')
    cpu = [int(value) for value in re.search(r'^cpu +(.*)$', text, re.M).group(1).split()[:8]]
    memory = {name: int(value) for name, value in re.findall(r'^(MemTotal|MemAvailable): +(\d+)', text, re.M)}
    return (sum(cpu) - cpu[3] - cpu[4], sum(cpu)), 100 * (1 - memory['MemAvailable'] / memory['MemTotal'])


def _computer():
    """(busy, all) CPU time of this computer, None without psutil"""
    try:
        import psutil
    except ImportError:
        return None
    times = psutil.cpu_times()
    total = sum(getattr(times, name, 0) for name in ('user', 'nice', 'system', 'idle', 'iowait', 'irq', 'softirq',
                                                     'steal'))
    return total - times.idle - getattr(times, 'iowait', 0), total


def _memory(stats):
    """The used part of the limit, in %, or None"""
    memory = stats.get('memory_stats') or {}
    if not memory.get('limit'):
        return None
    # The kernel can take the cache of files back at any moment
    cache = (memory.get('stats') or {}).get('inactive_file') or 0
    return 100 * max(memory.get('usage', 0) - cache, 0) / memory['limit']


class _MemoryWatch(threading.Thread):
    """The highest memory of the load client while a step runs"""

    INTERVAL_SEC = 1

    def __init__(self, name):
        super().__init__(name='pt-client-memory', daemon=True)
        self._name = name
        self._docker = _Docker()  # its own connection, because it is another thread
        self._stopped = threading.Event()
        self.highest = 0

    def run(self):
        while not self._stopped.wait(self.INTERVAL_SEC):
            try:
                for container in self._docker.clients(self._name).values():
                    self.highest = max(self.highest, _memory(self._docker.stats(container)) or 0)
            except (OSError, ValueError, KeyError):
                pass  # a container can end between two requests, and ptGuardMeter tells about Docker

    def stop(self):
        self._stopped.set()
        self.join(timeout=10)
        return self.highest


class ptGuardMeter:
    """
    Measures the values of GUARDS during a step:

        meter = ptGuardMeter("perf_client")
        meter.start()
        ...                   # the step
        usage = meter.stop()  # {(panel, series): (value, unit)}, for perftrackerlib.expect.judge()

    client - the name of the container of the load client. The containers with the same name and a number at its end
             belong to it: perf_client_2, perf_clients_01. The one with the highest load counts. None if the client
             runs on this computer
    What can't be measured is not in the answer. It never raises: the results are more important
    """

    def __init__(self, client=None, docker=None, kernel=_kernel, computer=_computer, clock=time.monotonic,
                 watch=_MemoryWatch):
        self._name = client
        self._docker = docker or _Docker()
        self._kernel = kernel
        self._computer = computer
        self._clock = clock
        self._before = None
        self._newWatch = watch
        self._watch = None
        self._is_told = False

    def _failed(self, error):
        if not self._is_told:
            logging.warning("nobody knows if the load client and the computer have room: %s" % error)
        self._is_told = True

    def _snapshot(self):
        found = {'at': self._clock(), 'clients': {}, 'cpu': None, 'memory': None, 'computer': None}
        try:
            if sys.platform != 'linux':  # there Docker has no virtual machine, and it would be the same number again
                found['computer'] = self._computer()
            if self._name:
                ids = self._docker.clients(self._name)
                for name, container in ids.items():
                    found['clients'][name] = (container, self._docker.stats(container), self._docker.cores(container))
                if ids:
                    found['cpu'], found['memory'] = self._readKernel(ids)
            elif sys.platform == 'linux':
                found['cpu'], found['memory'] = self._kernel()
        except (OSError, ValueError, KeyError, AttributeError, subprocess.SubprocessError) as e:
            self._failed(e)
        return found

    def _readKernel(self, ids):
        if sys.platform == 'linux':
            return self._kernel()
        error = None
        for name in ids:
            try:
                return self._kernel(name)
            except subprocess.SubprocessError as e:  # an image can have no `cat`
                error = e
        raise error

    def start(self):
        self._before = self._snapshot()
        if self._name and not self._is_told:
            self._watch = self._newWatch(self._name)
            self._watch.start()

    def stop(self):
        before, self._before = self._before, None
        watch, self._watch = self._watch, None
        highest = watch.stop() if watch else 0
        if before is None:
            return {}
        after = self._snapshot()
        seconds = max(after['at'] - before['at'], 1e-3)
        found = {}
        for name, (container, stats, cores) in after['clients'].items():
            old = before['clients'].get(name)
            # A container of this step, or one that has started again, counts from zero
            old = old[1] if old and old[0] == container else {}
            for series, value in self._client(old, stats, cores, seconds).items():
                found[(CLIENT, series)] = max(found.get((CLIENT, series), 0), value)
        if (CLIENT, CLIENT_MEMORY.series) in found:
            found[(CLIENT, CLIENT_MEMORY.series)] = max(found[(CLIENT, CLIENT_MEMORY.series)], highest)
        for key, name in (('cpu', HOST), ('computer', THIS)):
            if before[key] and after[key] and after[key][1] > before[key][1]:
                busy, total = (new - old for new, old in zip(after[key], before[key]))
                found[(name, 'CPU used')] = 100 * max(busy, 0) / total
        if after['memory'] is not None:
            found[(HOST, 'memory used')] = after['memory']
        return {key: (value, '%') for key, value in found.items()}

    @staticmethod
    def _client(before, after, cores, seconds):
        def cpu(stats, part, key):
            return ((stats.get('cpu_stats') or {}).get(part) or {}).get(key) or 0

        used = max(cpu(after, 'cpu_usage', 'total_usage') - cpu(before, 'cpu_usage', 'total_usage'), 0) / 1e9
        limit = cores or (after.get('cpu_stats') or {}).get('online_cpus')
        found = {}
        if limit:
            found[CLIENT_CPU.series] = 100 * used / seconds / limit
        # Docker divides the time into periods of 0.1 s. A container is stopped until the end of a period without quota
        stopped, earlier = (cpu(stats, 'throttling_data', 'throttled_periods') for stats in (after, before))
        found[CLIENT_THROTTLED.series] = min(100 * max(stopped - earlier, 0) * 0.1 / seconds, 100)
        memory = _memory(after)
        if memory is not None:
            found[CLIENT_MEMORY.series] = memory
        return found
