#!/usr/bin/env python

"""
What every run expects without a word from the suite: the load client and the computer have room, and nobody writes an
error into a log. ptGrowthSuite.run() uses these lists by default, and an own list or [] instead of one of them turns it
off or changes it:

    suite.run(tests)                                                   # everything below
    suite.run(tests, guards=[g for g in GUARDS if g is not COMPUTER])  # without one of them
    suite.run(tests, guards=[g for g in GUARDS if g not in LIMITS])    # without the ones about too low limits
    suite.run(tests, guards=[], errors=[])                             # nothing. The same as --no-guards

LIMITS are the guards that make a verdict only unsure: a container is at its limit while the computer around it has much
left, see perftrackerlib.starved. The result is right for this limit, but the product can probably do more.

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
from perftrackerlib.metrics.names import docker_host, errors, load_client, this_computer, unused
from perftrackerlib.settle import ptDockerLoad
from perftrackerlib.starved import CPU, MEMORY, UNUSED, cpuLimit, ptLimitMeter, usedMemory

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

_BECAUSE = "a limit that is reached while the computer around it has much left holds the product back"
UNUSED_CPU = ptExpect(unused.cpu_percent <= UNUSED, because=_BECAUSE, unsure=True)
UNUSED_MEMORY = ptExpect(unused.memory_percent <= UNUSED, because=_BECAUSE, unsure=True)
UNUSED_DISK = ptExpect(unused.disk_percent <= UNUSED, because=_BECAUSE, unsure=True)
LIMITS = [UNUSED_CPU, UNUSED_MEMORY, UNUSED_DISK]
FREE = UNUSED_CPU.panel

# About the test itself: PerfTracker does not use the results of a step with a disproved one, except for LIMITS
GUARDS = [CLIENT_CPU, CLIENT_THROTTLED, CLIENT_MEMORY, HOST_CPU, HOST_MEMORY, COMPUTER] + LIMITS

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
        self._configs = {}  # {id of a container: its HostConfig}
        self._size = None

    def running(self):
        """{name: id} of all running containers"""
        return {name.lstrip('/'): item['Id'] for item in self.get('/containers/json') for name in item['Names']}

    def clients(self, name):
        """{name: id} of the running containers of the load client: 'perf_client' has 'perf_clients_01' too"""
        return {key: value for key, value in self.running().items()
                if key.startswith(name) and re.match(r's?([_-]\d+)?$', key[len(name):])}

    def config(self, container):
        """The limits of a container"""
        if container not in self._configs:
            self._configs[container] = self.get('/containers/%s/json' % container).get('HostConfig') or {}
        return self._configs[container]

    def cores(self, container):
        return cpuLimit(self.config(container))

    def size(self):
        """(CPUs, bytes of memory) of the Docker host"""
        if self._size is None:
            info = self.get('/info')
            self._size = info['NCPU'], info['MemTotal']
        return self._size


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
                    self.highest = max(self.highest, usedMemory(self._docker.stats(container)) or 0)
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
        usage = meter.stop()  # {(panel, series): (value, unit[, text])}, for perftrackerlib.expect.judge()

    tested - the names of the tested containers, for LIMITS
    client - the name of the container of the load client. The containers with the same name and a number at its end
             belong to it: perf_client_2, perf_clients_01. The one with the highest load counts. None if the client
             runs on this computer
    What can't be measured is not in the answer. It never raises: the results are more important
    """

    def __init__(self, client=None, docker=None, kernel=_kernel, computer=_computer, clock=time.monotonic,
                 watch=_MemoryWatch, tested=(), limits=ptLimitMeter):
        self._name = client
        self._docker = docker or _Docker()
        self._kernel = kernel
        self._computer = computer
        self._clock = clock
        self._before = None
        self._newWatch = watch
        self._tested = list(tested)
        self._limits = limits(self._docker, self._tested)
        self._watch = None
        self._is_told = False

    def limited(self):
        """The series of LIMITS that make sense here: something has this limit"""
        # Without a container nobody can measure the virtual machine of Docker
        has_machine = sys.platform != 'linux' and bool(self._name or self._tested)
        return self._limits.limited(has_machine and self._computer() is not None)

    def _failed(self, error):
        if not self._is_told:
            logging.warning("nobody knows if the load client and the computer have room: %s" % error)
        self._is_told = True

    def _snapshot(self):
        found = {'at': self._clock(), 'clients': {}, 'cpu': None, 'memory': None, 'computer': None,
                 'tested': self._limits.snapshot()}
        try:
            if sys.platform != 'linux':  # there Docker has no virtual machine, and it would be the same number again
                found['computer'] = self._computer()
            if self._name:
                ids = self._docker.clients(self._name)
                for name, container in ids.items():
                    found['clients'][name] = (container, self._docker.stats(container), self._docker.cores(container))
            else:
                ids = {}
            names = list(ids) + list(found['tested'])  # each container sees the kernel of the Docker host
            if names or sys.platform == 'linux' and not self._name:
                found['cpu'], found['memory'] = self._readKernel(names)
        except (OSError, ValueError, KeyError, AttributeError, subprocess.SubprocessError) as e:
            self._failed(e)
        return found

    def _readKernel(self, names):
        if sys.platform == 'linux':
            return self._kernel()
        error = None
        for name in names:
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
        host = {CPU: found.get((HOST, HOST_CPU.series)), MEMORY: found.get((HOST, HOST_MEMORY.series))}
        host = {name: value for name, value in host.items() if value is not None}
        free = self._limits.values(before['tested'], after['tested'], seconds, host,
                                   found.get((THIS, COMPUTER.series)))
        return {**{key: (value, '%') for key, value in found.items()},
                **{(FREE, name): (value, '%', text) for name, (value, text) in free.items()}}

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
        memory = usedMemory(after)
        if memory is not None:
            found[CLIENT_MEMORY.series] = memory
        return found
