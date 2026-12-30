#!/usr/bin/env python

"""
The containers of a performance test: the tested server, its database, and the load client. A suite describes them in
a file for Docker Compose, and this class does what every suite needs: the limits of a profile, free ports, a database
that stays for the next run, the wait for the server, the logs of each step, and the collectors of metrics.

    class Stack(ptDockerStack):
        def __init__(self, profile):
            super().__init__("my-perf", "my_suite_perf_%s", ["stack/compose.yaml"], ".work", profile, volume="database",
                             disk_image="postgres:18-alpine")

        def start(self, existing_db, new_db):
            self.prepare(existing_db, new_db)
            self.compose("up", "-d")
            self.waitUntilReady("http://127.0.0.1:%s/readyz" % self.port("server", 8000))

    stack = Stack(suite.profile)
    stack.collectMetrics(suite.run_id, "postgresql://postgres:perf@database:5432/postgres")  # before start()
    stack.start(options.existing_db, options.new_db)
    try:
        suite.run(tests, problems=stack.problems)
    finally:
        stack.stop()

In the file, a service has the name of its role, and `container_name` is the name here with the role:
`my_suite_perf_server`. See ptProfiles for the limits.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import datetime
import json
import logging
import os
import shlex
import shutil
import subprocess
import time

import requests

from perftrackerlib.configs import ptConfig
from perftrackerlib.containers import ptContainersWatch, ptDocker, ptDockerException
from perftrackerlib.metrics import collectors

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

GB = 2 ** 30
# The last lines of the log of a container that _tailSince() looks at first
TAIL_LINES = 1000
# The wait for the server: silent at first, then a warning from time to time
QUIET_SEC = 5
WARN_EVERY_SEC = 10
# From this moment, a server that says it can't start ends the wait. Before it, a slow start can still print such lines
FAIL_FAST_SEC = 60
# Commands that only read a state, many times: they would fill the output of the suite
QUIET_COMMANDS = ('inspect', 'logs', 'port', 'ps', 'cat', 'df')


class ptNotReady(Exception):
    """The server did not become ready. The message has the reason and the important lines of its log"""


def logCommand(command):
    """Every command of a suite is in its output, with the time, so that the page of the job shows what happens"""
    quiet = any(word in QUIET_COMMANDS for word in command[1:8])
    (logging.debug if quiet else logging.info)("$ %s", ' '.join(shlex.quote(str(word)) for word in command))


def _logTime(line):
    """The time that Docker puts before a line: 2026-12-26T07:56:53.104049613Z. Python knows only microseconds"""
    moment = line.split(b' ', 1)[0].decode().rstrip('Z')
    seconds, _, fraction = moment.partition('.')
    return datetime.datetime.fromisoformat('%s.%s+00:00' % (seconds, fraction[:6].ljust(6, '0')))


def _firstOfTail(container, lines):
    """The first one of the last lines of a log, with its time. Docker does not send the others"""
    with subprocess.Popen(['docker', 'logs', '--timestamps', '--tail', str(lines), container],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as docker:
        try:
            return docker.stdout.readline()
        finally:
            docker.kill()


def _tailSince(container, begin):
    """
    How many of the last lines of a log are enough to have all lines since `begin`.

    With --since alone, Docker reads the log from its start: 10 seconds for 2 GB, after every step. With --tail it reads
    from the end. So this looks at the first of the last 1,000 lines. If it is not older than `begin`, it goes 8 times
    further back, and so on. A step without a log needs one look, which takes some milliseconds
    """
    lines, before = TAIL_LINES, None
    while True:
        first = _firstOfTail(container, lines)
        try:
            # The same line again: the log has no older one
            is_enough = not first or first == before or _logTime(first) < begin
        except ValueError:  # an error of Docker, the caller gets it too
            is_enough = True
        if is_enough:
            # The container can write more lines before the next command reads them
            return lines + TAIL_LINES
        lines, before = lines * 8, first


class ptDockerStack:
    """
    The data of the database stays in a Docker volume after stop(). The next run continues with it, or removes it.

    Its attributes:

    project   - of Docker Compose
    profile   - ptProfile, the limits
    env       - the environment of all commands, for the variables of the files. A suite adds its own ones
    log       - the file of saveLog()
    label     - give it to the containers that the suite starts itself, see stop()
    otlp_url  - where the containers can send metrics with OpenTelemetry, None without collectMetrics()
    on_status - on_status(name, description) is called when something begins that takes long. A suite can show it on the
                page of its job
    """

    def __init__(self, project, names, files, work, profile, server='server', volume=None, disk_image='alpine',
                 lock=None, noise=(), stuck=(), stop_timeout=40):
        """
        names      - of the containers: 'my_suite_perf_%s'. The dashboards of Grafana know the roles server, database,
                     and client with names that end like these
        files      - of Docker Compose
        work       - the folder for the logs and the files that are made here
        server     - the role of the tested server
        volume     - with the data of the database, as the file calls it. None if there is none
        disk_image - any image with a shell that the suite uses anyway, to find the disk for the limits of a profile
        lock       - a file. Suites with the same one can't run at the same time. By default it is in `work`
        noise      - texts of the lines in the log of the server that say nothing about a slow start
        stuck      - texts, in lower case, that a server writes when it will never be ready
        """
        self.project, self.profile, self.work = project, profile, os.path.abspath(str(work))
        self.log = os.path.join(self.work, 'server.log')
        self.env = dict(os.environ)
        self.label = 'perf.stack=%s' % project
        self.otlp_url = None
        self.on_status = lambda name, description='': None
        self._names, self._server, self._volume = names, server, volume
        self._own_files = [os.path.abspath(str(file)) for file in files]
        self._more_files = {}
        self._disk_image, self._stop_timeout = disk_image, stop_timeout
        self._noise, self._stuck = tuple(noise), tuple(stuck)
        self._ports = {}
        self._watch = ptContainersWatch(self.container(role) for role in profile.containers)
        os.makedirs(self.work, exist_ok=True)
        self._lock = self._takeLock(str(lock or os.path.join(self.work, 'lock')))

    @staticmethod
    def _takeLock(path):
        """Two runs at the same time would use the same containers, and disturb each other"""
        file = open(path, 'w')
        if fcntl:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                file.close()
                raise ptDockerException("another performance test is running")
        return file

    # Docker

    def container(self, role):
        """The name of a container"""
        return self._names.replace('%s', role)

    def docker(self, *args):
        """Returns the output. Raises ptDockerException"""
        command = ['docker'] + [str(arg) for arg in args]
        logCommand(command)
        done = subprocess.run(command, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if done.returncode:
            raise ptDockerException("%s\n%s" % (' '.join(command), done.stderr.decode('utf-8', 'replace')[-3000:]))
        return done.stdout.decode('utf-8', 'replace').strip()

    def compose(self, *args):
        files = self._own_files + list(self._more_files.values())
        return self.docker('compose', '-p', self.project, *[part for file in files for part in ('-f', file)], *args)

    def port(self, service, port):
        """The port of this computer that leads to a port of a container. Docker chooses a free one"""
        if service not in self._ports:
            self._ports[service] = self.compose('port', service, port).rsplit(':', 1)[1]
        return self._ports[service]

    def isRunning(self, role):
        return self.docker('inspect', '-f', '{{.State.Running}}', self.container(role)) == 'true'

    # The start

    @property
    def volume(self):
        """The Docker volume with the data of the database"""
        return '%s_%s' % (self.project, self._volume)

    def hasData(self):
        """True if the data of an earlier run is still there"""
        done = subprocess.run(['docker', 'volume', 'inspect', self.volume], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE)
        return done.returncode == 0

    def removeData(self):
        """Stop the containers first"""
        if self.hasData():
            self.docker('volume', 'rm', self.volume)

    def prepare(self, existing_db=False, new_db=False):
        """
        What has to be done before the containers start: stops the ones of an earlier run, decides what happens to its
        data, and writes the limits. Raises ptDockerException if this Docker can't have them.

        existing_db - continue with the data of the earlier run
        new_db      - remove it. Without both, the start fails if there is some: a large database takes hours to fill,
                      so nobody should lose it by accident
        """
        self.stop()
        if self._volume:
            has_data = self.hasData()
            if existing_db and not has_data:
                raise ptDockerException(
                    "--existing-db, but there is no database of an earlier run (Docker volume %s)" % self.volume)
            if has_data and not existing_db:
                if not new_db:
                    raise ptDockerException(
                        "the database of an earlier run is still there (Docker volume %s).\n"
                        "       --existing-db continues with it, --new-db removes it and starts with an empty one"
                        % self.volume)
                logging.info("removing the database of the earlier run")
                self.removeData()
        self._ports = {}
        self._writeLimits()
        logging.info("starting the containers, profile %s", self.profile)
        for name, limits in self.profile.containers.items():
            logging.info("  %-9s %s", name + ':', limits)

    def _writeLimits(self):
        docker = ptDocker()
        docker.check(self.profile)
        limits = self.profile.composeFile(docker.dataDisk(self._disk_image) if self.profile.has_disk else None)
        self._more_files.pop('limits', None)
        if limits['services']:
            path = os.path.join(self.work, 'compose.limits.json')
            with open(path, 'w') as f:
                json.dump(limits, f, indent=2)
            self._more_files['limits'] = path

    def collectMetrics(self, run_id, database_url=None, scrape=(), host=collectors.VICTORIAMETRICS):
        """
        Starts the collectors together with the other containers. Call it before prepare(). Returns False if there is no
        VictoriaMetrics.

        run_id - ptGrowthSuite.run_id
        host   - the container of VictoriaMetrics on this computer, by default the one of PerfTracker

        For the others see perftrackerlib.metrics.collectors.composeFile()
        """
        try:
            networks = json.loads(self.docker('inspect', '-f', '{{json .NetworkSettings.Networks}}',
                                              host))
        except ptDockerException:
            networks = {}
        if not networks:
            logging.warning("no metrics, because the container %s does not run", host)
            return False
        self._more_files['metrics'] = collectors.composeFile(
            os.path.join(self.work, 'metrics'), self._names, run_id, next(iter(networks)), host=host,
            database_url=database_url, server=self._server, scrape=scrape)
        self.otlp_url = collectors.OTLP_URL
        return True

    def waitUntilReady(self, url, timeout=60):
        """
        Waits until the address answers 200, with longer and longer pauses. After some seconds it says what it waits
        for. Raises ptNotReady after `timeout` seconds, or earlier if the container has stopped or its log says that the
        server can't start
        """
        started = time.monotonic()
        pause, next_warning, reason = 0.1, QUIET_SEC, ''
        while True:
            try:
                if requests.get(url, timeout=2).status_code == 200:
                    waited = time.monotonic() - started
                    logging.log(logging.INFO if waited >= QUIET_SEC else logging.DEBUG,
                                "the server is ready after %.1f s", waited)
                    return
            except requests.RequestException:
                pass
            waited = time.monotonic() - started
            if not self.isRunning(self._server):
                reason = "the container of the server stopped"
            elif waited >= timeout:
                reason = "the server is not ready after %.0f s" % timeout
            elif waited >= FAIL_FAST_SEC and self._problemLines(stuck_only=True):
                reason = "the server is not ready after %.0f s, and its log says that it can't start" % waited
            if reason:
                break
            if waited >= next_warning:
                next_warning = waited + WARN_EVERY_SEC
                # A line that says why it can't start is more useful than the latest warning
                last = self._problemLines(stuck_only=True)[-1:] or self._problemLines()[-1:]
                text = "waiting for the server, %.0f of %.0f s. Its last warning: %s" % (
                    waited, timeout, last[0][:300] if last else "its log has no warnings")
                logging.warning(text)
                self.on_status("Starting the server", text)
            time.sleep(pause)
            pause = min(pause * 1.5, 2)
        self.saveLog()
        lines = self._problemLines(stuck_only=True) or self._problemLines()
        raise ptNotReady("%s. See %s. The last important lines:\n%s" % (reason, self.log, '\n'.join(lines[-8:])))

    def _problemLines(self, stuck_only=False):
        """The warnings and errors of the server until now, without the noise"""
        done = subprocess.run(['docker', 'logs', '--tail', '2000', self.container(self._server)],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        lines = []
        for line in done.stdout.decode('utf-8', 'replace').splitlines():
            low = line.lower()
            if any(noise in line for noise in self._noise):
                continue
            if any(text in low for text in self._stuck) or not stuck_only and (' warn ' in low or 'error' in low):
                lines.append(line.strip())
        return lines

    def configs(self, nodes=None, kernel=True, skip=()):
        """
        How Docker runs each container of the profile: the image, the command, the variables, the limits. And the
        settings of the kernel that the containers share. Call it when the containers run, and give each one to
        ptSuite.addConfig(). A container that does not run is left out with a warning.

        nodes  - {role: ptEnvNode} of the containers, ptGrowthSuite.nodes after describe()
        kernel - False for no settings of the kernel
        skip   - the settings to leave out, as 'env.BUILD_*'. The ports that Docker has chosen are not there anyway
        """
        def inspect(container):
            return json.loads(self.docker('inspect', container))[0]

        found, nodes = [], nodes or {}
        for role in self.profile.containers:
            try:
                found.append(ptConfig.fromDockerContainer(self.container(role), role, node=nodes.get(role), skip=skip,
                                                          inspect=inspect))
            except (ptDockerException, ValueError, IndexError) as e:
                logging.warning("no configuration of the container of the %s: %s", role, e)
        if kernel and found:
            # Every container has the kernel of the computer, or of the virtual machine of Docker
            reader = self.container(found[0].component)
            config = ptConfig.fromKernel(lambda file: self.docker('exec', reader, 'cat', file), node=nodes.get('host'))
            if len(config):
                found.append(config)
        return found

    # During the run

    def problems(self):
        """What went wrong with the containers since the last call. For ptGrowthSuite.run()"""
        return self._watch.problems()

    def restart(self, role):
        """Starts a container again that has crashed. It can have another port then"""
        self.docker('start', self.container(role))
        self._ports.pop(role, None)
        if role == self._server and self.otlp_url:
            # It has the network of the server from before the crash
            self.docker('restart', self.container('sockets'))

    def saveLog(self, tail=None):
        """Writes the log of the server to `log`. tail - only so many of its last lines"""
        with open(self.log, 'w') as log:
            subprocess.run(['docker', 'logs', '--tail', str(tail or 'all'), self.container(self._server)], stdout=log,
                           stderr=subprocess.STDOUT)

    def saveStepLogs(self, begin, end, roles=('server', 'database')):
        """
        What the containers wrote between two moments (datetime with a time zone): {role: file}. Without the ones that
        wrote nothing. The next call replaces the files
        """
        folder = os.path.join(self.work, 'logs')
        os.makedirs(folder, exist_ok=True)
        files = {}
        for role in roles:
            container, file = self.container(role), os.path.join(folder, '%s.log' % role)
            with open(file, 'w') as log:
                # Docker understands Unix time with any time zone of this computer
                subprocess.run(['docker', 'logs', '--tail', str(_tailSince(container, begin)), '--since',
                                '%.6f' % begin.timestamp(), '--until', '%.6f' % end.timestamp(), container],
                               stdout=log, stderr=subprocess.STDOUT)
            if os.path.getsize(file):
                files[role] = file
        return files

    def freeDisk(self, path, role='database'):
        """
        GB that are free: {disk: GB}. path - of the data in the container of this role. The disk of a virtual machine of
        Docker is a file on this computer that grows, so this computer can be full while Docker still has space
        """
        line = self.docker('exec', self.container(role), 'df', '-Pk', path).splitlines()[-1]
        return {"the disk of Docker": int(line.split()[3]) * 1024 / GB,
                "the disk of this computer": shutil.disk_usage(self.work).free / GB}

    def stop(self):
        """Removes all containers of the project, and the ones with the label. The data stays, see removeData()"""
        # They hold the network, so Docker Compose could not remove it
        more = self.docker('ps', '-aq', '-f', 'label=%s' % self.label).split()
        if more:
            self.docker('rm', '-f', *more)
        files = [part for file in self._own_files for part in ('-f', file)]
        # The collectors are not in these files. An earlier run could leave them, also if this one has no metrics
        self.docker('compose', '-p', self.project, *files, 'down', '--remove-orphans', '--timeout', self._stop_timeout)
