#!/usr/bin/env python

"""
Runs a test with the same limits of the CPU, memory and disk every time, for any set of containers.

A profile has the limits of each container. The names are the ones of the services in Docker Compose:

    profiles = ptProfiles({
        "common": {                                     # in every profile
            "client": {"cpus": 4, "memory_gb": 2},
        },
        "external": {                                   # other containers on this Docker, somebody else starts them
            "monitoring": {"cpus": 1, "memory_gb": 2},
        },
        "profiles": {
            "small": {
                "about": "2 vCPU and 8 GB",
                "server": {"cpus": 2, "memory_gb": 8},
                "database": {"cpus": 2, "memory_gb": 8, "disk_iops": 3600, "disk_mbps": 80},
            },
            "unlimited": {"server": {}, "database": {}},
        },
    }, default="small")

    profile = profiles["small"]
    docker = ptDocker()
    docker.check(profile)                               # stops if the profile does not fit
    json.dump(profile.composeFile(docker.dataDisk("postgres:18")), file)   # docker compose -f compose.yaml -f file

A suite can change some limits: ptProfiles(data, {"profiles": {"small": {"database": {"memory_gb": 4}}}}).

Give the profiles to ptGrowthSuite, and it has the option --profile, and shows the limits in the job.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import json
import logging
import math
import os
import re
import subprocess
from dataclasses import asdict, dataclass, field, fields, replace

from perftrackerlib.client import ptVM

GB = 2 ** 30
# For the system of the Docker VM, and for the containers that have no limits, for example the collectors of metrics
RESERVE_CPUS = 1
RESERVE_MEMORY_GB = 2


class ptDockerException(Exception):
    pass


@dataclass(frozen=True)
class ptLimits:
    """
    The limits of one container, 0 is no limit. The ones of the disk are for the reads and for the writes each.
    disk_read_iops and disk_write_iops are for a disk that has different ones, None is the same as disk_iops
    """

    cpus: float = 0
    memory_gb: float = 0
    disk_iops: int = 0
    disk_mbps: int = 0  # 10^6 bytes per second
    disk_read_iops: int = None
    disk_write_iops: int = None

    def __post_init__(self):
        for name, value in asdict(self).items():
            if value is None and name in ('disk_read_iops', 'disk_write_iops'):
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < math.inf:
                raise ValueError("%s must be a number from 0, not %r" % (name, value))

    def __str__(self):
        def text(value):
            return '%g' % value if value else 'unlim'
        read, write = self.iops
        iops = text(read) if read == write else '%s read / %s write' % (text(read), text(write))
        return '%s CPU, %s GB RAM, IO: %s iops, %s MB/sec' % (
            text(self.cpus), text(self.memory_gb), iops, text(self.disk_mbps))

    @property
    def iops(self):
        """(the limit of the reads, the limit of the writes), 0 is no limit"""
        return tuple(self.disk_iops if own is None else own for own in (self.disk_read_iops, self.disk_write_iops))

    @property
    def has_disk(self):
        return bool(any(self.iops) or self.disk_mbps)

    def diskIops(self):
        """The limits that are set, by their names on the server. An older one knows only disk_iops"""
        read, write = self.iops
        found = {'disk_iops': read} if read == write else {'disk_read_iops': read, 'disk_write_iops': write}
        return {name: value for name, value in found.items() if value}

    def override(self, limits):
        """The same limits with some other ones: {'memory_gb': 4}"""
        unknown = set(limits) - {item.name for item in fields(self)}
        if unknown:
            raise ValueError("unknown limits: %s" % ', '.join(sorted(unknown)))
        if 'disk_iops' in limits:  # it is for both, so the old ones of the reads and of the writes are over
            limits = {'disk_read_iops': None, 'disk_write_iops': None, **limits}
        return replace(self, **limits)

    def composeService(self, disk=None):
        """The settings of a service for Docker Compose. disk - see ptDocker.dataDisk()"""
        service = {}
        if self.cpus:
            service['cpus'] = self.cpus
        if self.memory_gb:
            # The same value for both is no swap. With it, a container without memory gets slow at a random time
            service['mem_limit'] = service['memswap_limit'] = int(self.memory_gb * GB)
        if self.has_disk:
            if not disk:
                raise ValueError("the limits of the disk need the disk")
            service['blkio_config'] = {
                'device_%s_%s' % (direction, unit): [{'path': disk, 'rate': int(rate)}]
                for unit, rates in (('iops', self.iops), ('bps', (self.disk_mbps * 10 ** 6,) * 2))
                for direction, rate in zip(('read', 'write'), rates) if rate}
        return service


@dataclass(frozen=True)
class ptProfile:
    name: str
    about: str = ""
    containers: dict = field(default_factory=dict)  # {service: ptLimits}
    external: dict = field(default_factory=dict)  # the same, for the containers that somebody else starts

    def __str__(self):
        return self.name

    @property
    def has_disk(self):
        return any(limits.has_disk for limits in self.containers.values())

    def total(self):
        """(CPUs, GB) that all containers together can use. The ones without a limit are not in it"""
        everything = list(self.containers.values()) + list(self.external.values())
        return sum(limits.cpus for limits in everything), sum(limits.memory_gb for limits in everything)

    def composeFile(self, disk=None):
        """A file for Docker Compose that adds the limits to the services. Write it with json.dump() or as yaml"""
        services = {name: limits.composeService(disk) for name, limits in self.containers.items()}
        return {'services': {name: service for name, service in services.items() if service}}

    def addNodes(self, node, names='%s'):
        """
        Adds the containers with their limits to a node of the job.

        names - how the containers are called: 'perf_%s', or {service: name}

        Returns the new nodes: {service: ptVM}
        """
        nodes = {}
        for service, limits in self.containers.items():
            name = names.get(service, service) if isinstance(names, dict) else names.replace('%s', service)
            whole = limits.cpus == int(limits.cpus)  # the server has only whole CPUs, params have the exact number
            nodes[service] = node.addNode(ptVM(
                name, virt_type='Docker container', params=str(limits), cpus=int(limits.cpus) if whole else 0,
                ram_mb=int(limits.memory_gb * 1024), disk_mbps=int(limits.disk_mbps) or None,
                **{key: int(value) or None for key, value in limits.diskIops().items()}))
        return nodes


class ptProfiles:
    """A list of profiles. See the example at the top of this file"""

    def __init__(self, data, *overrides, **kwargs):
        """
        data      - {'common': {service: limits}, 'external': {container: limits},
                     'profiles': {profile: {'about': text, service: limits}}}
        overrides - the same, each one changes the limits that it has, and can add containers and profiles.
                    The common limits of an override are stronger than the limits of the profiles before it
        default   - name of the default profile, it is the first one if there is no such argument
        """
        self._profiles = {}
        self._base = ptProfile('')  # the start of a new profile: the common and external limits until now
        default = kwargs.pop('default', None)
        if kwargs:
            raise TypeError("unknown arguments: %s" % ', '.join(kwargs))
        for layer in (data,) + overrides:
            self._add(layer or {})
        if not self._profiles:
            raise ValueError("there are no profiles")
        self.default = default or next(iter(self._profiles))
        self[self.default]  # must exist

    def _add(self, layer):
        unknown = set(layer) - {'common', 'external', 'profiles'}
        if unknown:
            raise ValueError("unknown sections of the profiles: %s" % ', '.join(sorted(unknown)))
        layer = {name: section or {} for name, section in layer.items()}
        own = layer.get('profiles', {})
        for name in list(self._profiles) + [name for name in own if name not in self._profiles] + ['']:
            old = self._profiles.get(name) or self._base
            data = dict(own.get(name) or {})
            about = data.pop('about', old.about)
            try:
                containers = self._merge(self._merge(old.containers, layer.get('common', {})), data)
                external = self._merge(old.external, layer.get('external', {}))
            except (TypeError, ValueError) as e:
                raise ValueError("profile '%s': %s" % (name, e))
            profile = ptProfile(name, about, containers, external)
            if name:
                self._profiles[name] = profile
            else:
                self._base = profile

    @staticmethod
    def _merge(containers, changes):
        merged = dict(containers)
        for name, limits in changes.items():
            try:
                merged[name] = merged.get(name, ptLimits()).override(limits or {})
            except (TypeError, ValueError) as e:
                raise ValueError("%s: %s" % (name, e))
        return merged

    def __iter__(self):
        return iter(self._profiles)

    def __getitem__(self, name):
        if name not in self._profiles:
            raise KeyError("no profile '%s', there are: %s" % (name, ', '.join(self._profiles)))
        return self._profiles[name]

    def help(self):
        """The list for --help"""
        width = max(map(len, self._profiles))
        services = {service for profile in self._profiles.values()
                    for section in (profile.containers, profile.external) for service in section}
        service_width = max(map(len, services), default=0) + 1
        lines = ['', "Profiles (--profile):"]
        for name, profile in self._profiles.items():
            default = ' (default)' if name == self.default else ''
            lines.append(('  %-*s  %s%s' % (width, name, profile.about, default)).rstrip())
            for section, note in ((profile.containers, ''), (profile.external, ' (not started by the suite)')):
                lines += ['  %-*s    %-*s %s%s' % (width, '', service_width, service + ':', limits, note)
                          for service, limits in section.items()]
        return '\n'.join(lines + ['', "The limits of the disk are for reads and for writes each.", ''])


class ptDocker:
    """Docker on this computer: what it can give to the containers, and how to give it more"""

    def __init__(self):
        """Raises ptDockerException if Docker does not run"""
        info = json.loads(self._run('info', '--format', '{{json .}}'))
        if not info.get('NCPU'):
            raise ptDockerException("Docker does not run: %s" % ', '.join(info.get('ServerErrors') or ['no answer']))
        self.cpus = info['NCPU']
        self.memory_gb = info['MemTotal'] / GB
        self.cgroup = str(info.get('CgroupVersion') or '1')
        self.colima = self._findColima()

    @staticmethod
    def _run(*args, **kwargs):
        return ptDocker._command(['docker'] + list(args), **kwargs)

    @staticmethod
    def _command(command, timeout=120):
        try:
            done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as e:
            raise ptDockerException("%s: %s" % (command[0], e))
        if done.returncode:
            raise ptDockerException("%s: %s" % (' '.join(command), done.stderr.decode('utf-8', 'replace')[-3000:]))
        return done.stdout.decode('utf-8', 'replace').strip()

    def _findColima(self):
        """Name of the colima profile that Docker uses now, None if it is not colima"""
        try:
            host = os.environ.get('DOCKER_HOST') if not os.environ.get('DOCKER_CONTEXT') else None
            host = host or self._run('context', 'inspect', '--format', '{{.Endpoints.docker.Host}}')
        except ptDockerException:
            return None
        found = re.search(r'/\.?colima/([^/]+)/docker\.sock$', host)
        return found.group(1) if found else None

    def problems(self, profile):
        """Compares the profile with this Docker. Returns (errors, warnings), both are lists of texts"""
        errors, warnings = [], []
        have = "Docker has %d CPUs and %.1f GB" % (self.cpus, self.memory_gb)
        for name, limits in profile.containers.items():
            if limits.cpus > self.cpus or limits.memory_gb > self.memory_gb:
                errors.append("%s of the profile '%s' needs %s, but %s" % (name, profile, limits, have))
        if profile.has_disk and self.cgroup != '2':
            errors.append("the limits of the disk need cgroup v2 in Docker, v1 does not limit all writes")
        cpus, memory_gb = profile.total()
        if not errors and (cpus > self.cpus or memory_gb > self.memory_gb):
            warnings.append("all containers of the profile '%s' together can use %g CPUs and %g GB, but %s. They will "
                            "compete, and the results can be lower" % (profile, cpus, memory_gb, have))
        return errors, warnings

    def check(self, profile):
        """Raises ptDockerException if the profile can't work here. Only warns if the containers will compete"""
        errors, warnings = self.problems(profile)
        if errors:
            raise ptDockerException('\n'.join(errors + [self.resizeHelp(profile)]))
        for warning in warnings:
            logging.warning("%s\n%s" % (warning, self.resizeHelp(profile)))

    def neededSize(self, profile):
        """(CPUs, GB) for the virtual machine of Docker: all containers and a reserve, but not less than it has now"""
        cpus, memory_gb = profile.total()
        # The machine reports a bit less memory than it has, so 15.6 GB are 16
        return (max(self.cpus, math.ceil(cpus) + RESERVE_CPUS),
                max(math.ceil(self.memory_gb), math.ceil(memory_gb) + RESERVE_MEMORY_GB))

    def resizeHelp(self, profile):
        """Says how to give Docker what the profile needs"""
        cpus, memory_gb = self.neededSize(profile)
        size = "%d CPUs and %d GB" % (cpus, memory_gb)
        problem = self._tooBig(cpus, memory_gb)
        if problem:
            return problem
        if self.colima:
            return ("Give Docker %s, this restarts it with all its containers:\n"
                    "  colima stop -p %s && colima start -p %s --cpus %d --memory %d" % (
                        size, self.colima, self.colima, cpus, memory_gb))
        return "Give Docker %s in its settings, or use a smaller profile" % size

    @staticmethod
    def _tooBig(cpus, memory_gb):
        """Says if this computer does not have it, else None"""
        try:
            has_cpus, has_gb = os.cpu_count(), os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES') / GB
        except (AttributeError, OSError, ValueError):  # not on this system
            return None
        if cpus > has_cpus or memory_gb > has_gb:
            return "Use a smaller profile: this one needs %d CPUs and %d GB for Docker, and this computer has %d and " \
                   "%d GB" % (cpus, memory_gb, has_cpus, has_gb)
        return None

    def resize(self, profile):
        """
        Gives the virtual machine of Docker what the profile needs, only for colima. It restarts Docker, so all
        containers stop for about a minute. The ones that were running start again, without what they had only in memory

        Returns False if the machine is big enough already
        """
        cpus, memory_gb = self.neededSize(profile)
        if cpus <= self.cpus and memory_gb <= math.ceil(self.memory_gb):
            return False
        problem = self._tooBig(cpus, memory_gb)
        if problem or not self.colima:
            raise ptDockerException(problem or self.resizeHelp(profile))
        running = self._run('ps', '-q', '--no-trunc').split()
        logging.info("restarting colima with %d CPUs and %d GB, and %d containers in it" % (
            cpus, memory_gb, len(running)))
        self._command(['colima', 'stop', '-p', self.colima], timeout=600)
        self._command(['colima', 'start', '-p', self.colima, '--cpus', str(cpus), '--memory', str(memory_gb)],
                      timeout=900)
        for container in running:
            try:
                self._run('start', container)  # does nothing if its restart policy has started it
            except ptDockerException as e:
                logging.warning("a container did not start again: %s" % e)
        self.__init__()
        return True

    def dataDisk(self, image):
        """
        The disk that has the volumes, for the limits of the disk: '/dev/vdb'. Docker limits a whole disk, not a
        partition

        image - any image with a shell, it runs for a moment
        """
        script = """device=$(awk '$5 == "/probe" { print $3 }' /proc/self/mountinfo)
                    path=$(readlink -f /sys/dev/block/$device) || exit 1
                    [ -n "$device" ] && [ -e $path ] || exit 1
                    [ -e $path/partition ] && path=$(dirname $path)
                    echo /dev/$(basename $path)"""
        try:
            return self._run('run', '--rm', '-v', '/probe', '--entrypoint', 'sh', image, '-c', script, timeout=600)
        except ptDockerException as e:
            raise ptDockerException("the disk of the Docker volumes is not found, use a profile without limits of the "
                                    "disk: %s" % e)


class ptContainersWatch:
    """
    Finds the containers that reached their memory limit, so that the kernel stopped a process in them, or that do not
    run any more. For problems of ptGrowthSuite.run()
    """

    def __init__(self, containers):
        """containers - their names. They can start later, but before the first problems()"""
        self._containers = list(containers)
        self._kills = {}
        self._stopped = set()

    def problems(self):
        """What has happened since the last call: ['perf_database was out of memory']"""
        found = []
        for name in self._containers:
            try:
                state = json.loads(ptDocker._run('inspect', '--format', '{{json .State}}', name))
            except ptDockerException:
                state = {}
            if not state.get('Running'):
                if name not in self._stopped:
                    found.append("%s %s" % (name, "was out of memory and stopped" if state.get('OOMKilled')
                                            else "does not run any more"))
                self._stopped.add(name)
                continue
            self._stopped.discard(name)
            try:
                events = ptDocker._run('exec', name, 'cat', '/sys/fs/cgroup/memory.events')
                kills = int(dict(line.split() for line in events.splitlines())['oom_kill'])
            except (ptDockerException, KeyError, ValueError):
                continue  # an image without cat, or cgroup v1: only a stop is visible
            if kills > self._kills.get(name, 0):
                found.append("%s was out of memory" % name)
            self._kills[name] = kills
        return found
