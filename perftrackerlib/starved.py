#!/usr/bin/env python

"""
Finds a limit that holds the tested system back for no reason: the server has 1 CPU and uses all of it, and the computer
around it has 16 CPUs and 80% of them are free. The product could be faster, so its result is about the limit.

The rule, for each environment that is inside of another one:

    1. it uses more than SATURATED % of its CPU, memory or disk limit,
    2. and more than UNUSED % of the same resource is free in the environment around it.

A container is inside of the Docker host. On macOS and Windows the Docker host is a virtual machine inside of this
computer, so it is checked too. A container without a limit can take all that the Docker host has, so it is never held
back. The load client is not here, it has its own guards.

    CPU     the average of the step
    memory  at the end of the step, without the files that the kernel can forget at any moment
    disk    the average of the step: the requests or the bytes per second, the one that is closer to its limit. A disk
            has no known maximum, so its free part is the share of the time when it had no requests

The value of a guard is the free part of the resource around an environment that is at its limit, and 0 if none is.
See UNUSED_CPU and the others in perftrackerlib.guards.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import logging
import os
import re
import subprocess

SATURATED = 80
UNUSED = 40

CPU, MEMORY, DISK = 'CPU', 'memory', 'disk'
GB = 2 ** 30
MB = 10 ** 6

# The limits of Docker, the counter of the cgroup, and how a person reads them
_DISK_LIMITS = (('BlkioDeviceReadIOps', 'rios', 1, 'reads per second'),
                ('BlkioDeviceWriteIOps', 'wios', 1, 'writes per second'),
                ('BlkioDeviceReadBps', 'rbytes', MB, 'MB per second of reads'),
                ('BlkioDeviceWriteBps', 'wbytes', MB, 'MB per second of writes'))


def usedMemory(stats):
    """The used part of the memory limit of a container, in %, or None"""
    memory = stats.get('memory_stats') or {}
    if not memory.get('limit'):
        return None
    # The kernel can take the cache of files back at any moment
    cache = (memory.get('stats') or {}).get('inactive_file') or 0
    return 100 * max(memory.get('usage', 0) - cache, 0) / memory['limit']


def cpuLimit(config):
    """The CPUs that a container can use, None without a limit. config - HostConfig of Docker"""
    quota, period = config.get('CpuQuota') or 0, config.get('CpuPeriod') or 100000
    return (config.get('NanoCpus') or 0) / 1e9 or max(quota, 0) / period or None


def diskLimits(config):
    """[(device, counter, limit, unit, text)] of a container. config - HostConfig of Docker"""
    return [(os.path.basename(item['Path']), counter, item['Rate'], unit, text)
            for name, counter, unit, text in _DISK_LIMITS for item in config.get(name) or [] if item.get('Rate')]


def readDisk(container):
    """{device: {counter: value}} of a container. `busy` is the time in ms when the disk had requests of anybody"""
    text = subprocess.run(['docker', 'exec', container, 'cat', '/proc/diskstats', '/sys/fs/cgroup/io.stat'],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
                          check=True).stdout.decode('utf-8', 'replace')
    names, found = {}, {}
    for number, name, rest in re.findall(r'^ *(\d+ +\d+) (\S+) (.+)$', text, re.M):
        numbers = rest.split()
        if len(numbers) >= 10:
            names[':'.join(number.split())] = name
            found[name] = {'busy': int(numbers[9])}
    for number, rest in re.findall(r'^(\d+:\d+) (.+)$', text, re.M):
        if number in names:
            found[names[number]].update((key, int(value)) for key, value in re.findall(r'(\w+)=(\d+)', rest))
    return found


def freeMemory():
    """The free part of the memory of this computer, in %, None without psutil"""
    try:
        import psutil
    except ImportError:
        return None
    memory = psutil.virtual_memory()
    return 100 * memory.available / memory.total


class ptLimitMeter:
    """
    Compares the limits of the tested containers with the computer around them. It never raises.

    docker - gives running(), config(id), stats(id) and size(), see perftrackerlib.guards
    names  - of the containers
    """

    def __init__(self, docker, names=(), disk=readDisk, memory=freeMemory):
        self._docker = docker
        self._names = list(names)
        self._readDisk = disk
        self._freeMemory = memory
        self._told = set()

    def _failed(self, what, error):
        if what not in self._told:
            logging.warning("nobody knows if %s: %s" % (what, error))
        self._told.add(what)

    def limited(self, has_computer):
        """The resources that have a limit, and that can be measured. has_computer - see values()"""
        found = {CPU, MEMORY} if has_computer else set()
        for container, config in self._containers().values():
            found |= {CPU} if cpuLimit(config) else set()
            found |= {MEMORY} if config.get('Memory') else set()
            if diskLimits(config) and self._disk(container):
                found.add(DISK)
        return found

    def _containers(self):
        """{name: (id, HostConfig)} of the ones that run"""
        if not self._names:
            return {}
        try:
            running = self._docker.running()
            return {name: (running[name], self._docker.config(running[name]))
                    for name in self._names if name in running}
        except (OSError, ValueError, KeyError) as e:
            self._failed("the limits of the containers are too low", e)
            return {}

    def _disk(self, container):
        try:
            return self._readDisk(container)
        except (OSError, ValueError, subprocess.SubprocessError) as e:  # an image can have no `cat`
            self._failed("the disk limits of the containers are too low", e)
            return {}

    def snapshot(self):
        """{name: (id, HostConfig, stats, counters of the disks)}"""
        found = {}
        for name, (container, config) in self._containers().items():
            try:
                found[name] = (container, config, self._docker.stats(container),
                               self._disk(container) if diskLimits(config) else {})
            except (OSError, ValueError) as e:
                self._failed("the limits of the containers are too low", e)
        return found

    def values(self, before, after, seconds, host, computer=None):
        """
        {resource: (free % around an environment at its limit or 0, text or '')}

        before, after - of snapshot()
        host          - {CPU: used %, MEMORY: used %} of the Docker host, without what is not known
        computer      - the used CPU of this computer in %, if the Docker host is a virtual machine in it, else None
        """
        found = {}

        def add(resource, who, used, limit, around, free):
            value, text = 0, ''
            if used > SATURATED and free > 0:
                value = min(free, 100)
                text = "%s uses %.0f%% of its %s, with %.0f%% of %s free" % (who, used, limit, value, around)
            if resource not in found or value > found[resource][0]:
                found[resource] = value, text

        cpus, memory = self._size() if after or computer is not None else (None, None)
        for name, (container, config, stats, disks) in after.items():
            old = before.get(name)
            if not old or old[0] != container:
                continue  # it has started in this step, so nobody knows its average
            cores = cpuLimit(config)
            if cores and CPU in host:
                used = (self._cpu(stats) - self._cpu(old[2])) / 1e9 / seconds / cores * 100
                add(CPU, name, used, "limit of %g CPU" % cores, "the %s of the Docker host" % self._cpus(cpus),
                    100 - host[CPU])
            used = usedMemory(stats)
            if config.get('Memory') and used is not None and MEMORY in host:
                add(MEMORY, name, used, "limit of %.3g GB of memory" % (config['Memory'] / GB),
                    "the %smemory of the Docker host" % self._gb(memory), 100 - host[MEMORY])
            for device, counter, limit, unit, text in diskLimits(config):
                new, first = disks.get(device), old[3].get(device)
                if new and first:
                    used = (new.get(counter, 0) - first.get(counter, 0)) / seconds / limit * 100
                    add(DISK, name, used, "limit of %g %s" % (limit / unit, text),
                        "the time of the disk of the Docker host",
                        100 - (new['busy'] - first['busy']) / 10 / seconds)
        if computer is not None and CPU in host:
            add(CPU, "The Docker host", host[CPU], self._cpus(cpus),
                "the %s of this computer" % self._cpus(os.cpu_count()), 100 - computer)
        free = self._freeMemory() if computer is not None and MEMORY in host else None
        if free is not None:
            add(MEMORY, "The Docker host", host[MEMORY], "%smemory" % self._gb(memory), "the memory of this computer",
                free)
        return found

    def _size(self):
        try:
            return self._docker.size()
        except (OSError, ValueError, KeyError):
            return None, None

    @staticmethod
    def _cpu(stats):
        return ((stats.get('cpu_stats') or {}).get('cpu_usage') or {}).get('total_usage') or 0

    @staticmethod
    def _cpus(number):
        return '%d CPUs' % number if number else 'CPUs'

    @staticmethod
    def _gb(size):
        return '%.3g GB of ' % (size / GB) if size else ''
