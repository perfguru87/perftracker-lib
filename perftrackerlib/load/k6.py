#!/usr/bin/env python

"""
Runs a k6 script, on this computer or in a running container, and reads its results.

    k6 = ptK6("/tmp/results", scripts_dir="k6")
    ptK6.copyHelper("k6")
    run = k6.run("get.js", "get-8-workers", url="http://localhost", workers=8)
    run.get("http_req_duration", "p(95)")

The script gets the parameters in upper case: __ENV.URL, __ENV.WORKERS. It has to export handleSummary() of the helper
pt.js, which writes the results.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import datetime
import json
import logging
import os
import posixpath
import shlex
import shutil
import subprocess

from perftrackerlib.code import mountedPath, usedScript

HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pt.js')
SECRET_WORDS = ('token', 'password', 'passwd', 'secret', 'api_key', 'apikey', 'credential')
# Longer parameters, such as a list of users, are not shown in the command line for people
MAX_SHOWN_VALUE_LEN = 100
# k6 has done its work, but the results are worse than the thresholds of the script
EXIT_THRESHOLDS = 99


class ptK6Exception(Exception):
    pass


class ptK6:
    def __init__(self, results_dir, scripts_dir='.', container=None, container_results_dir=None, otlp_url=None,
                 tags=None, on_start=None, on_log=None):
        """
        results_dir - folder on this computer for the summary and the log of every run
        scripts_dir - folder with the scripts, as k6 sees it: with a container, it is a path in the container
        container   - name of a running container that has k6, by default k6 runs on this computer
        container_results_dir - results_dir as the container sees it, needed with a container
        otlp_url    - send live metrics there with OpenTelemetry: 'http://localhost:8428/opentelemetry/v1/metrics'
        tags        - tags for the live metrics of all runs: {'run': '5cc0b364'}
        on_start    - is called before every run with its command line for people
        on_log      - is called after every run with the path of its log, also if k6 has failed. The log has the
                      command line, what k6 has printed, and the exit code
        """
        if container and not container_results_dir:
            raise ValueError("container_results_dir is needed with a container")
        self.results_dir = os.path.abspath(results_dir)
        self.scripts_dir = scripts_dir
        self.container = container
        self.otlp_url = otlp_url
        self.tags = tags or {}
        self.on_start = on_start
        self.on_log = on_log
        self._local = {}  # {script: its path on this computer or None}
        self._k6_results_dir = container_results_dir if container else self.results_dir
        os.makedirs(self.results_dir, exist_ok=True)

    @staticmethod
    def copyHelper(folder):
        """Copies pt.js to the folder with the scripts, so that they can import './pt.js'"""
        return shutil.copy(HELPER, folder)

    def run(self, script, name, tags=None, **params):
        """
        script - file name in scripts_dir
        name   - name of the files with the summary and the log, the next run with the same name replaces them
        tags   - tags for the live metrics of this run
        params - parameters of the script

        Returns ptK6Run. Raises ptK6Exception if k6 fails. Thresholds that are not met are not a failure, see
        ptK6Run.thresholds_ok
        """
        join = posixpath.join if self.container else os.path.join
        summary = os.path.join(self.results_dir, '%s.json' % name)
        log = os.path.join(self.results_dir, '%s.log' % name)
        if os.path.exists(summary):
            os.unlink(summary)

        env = {key.upper(): str(value) for key, value in params.items()}
        env.update(self._otelEnv())
        env['PT_SUMMARY'] = join(self._k6_results_dir, os.path.basename(summary))

        program = 'docker' if self.container else 'k6'
        path = shutil.which(program)
        if not path:
            raise ptK6Exception("%s is not installed" % program)
        cmd = [path]
        if self.container:
            # Only the names: docker takes the values from its environment, so 'ps' does not show the secrets
            cmd += ['exec'] + [arg for key in env for arg in ('-e', key)] + [self.container, 'k6']
        cmd += ['run', '--quiet', '--no-usage-report']
        if self.otlp_url:
            cmd += ['--out', 'opentelemetry']
        all_tags = dict(self.tags)
        all_tags.update(tags or {})
        for key, value in all_tags.items():
            cmd += ['--tag', '%s=%s' % (key, value)]
        cmd.append(join(self.scripts_dir, script))

        self._showCode(join(self.scripts_dir, script))
        cmdline = self._cmdlineForPeople(join(self.scripts_dir, script), params)
        if self.on_start:
            self.on_start(cmdline)
        logging.debug("%s ..." % cmdline)
        started = self._logLine('info', cmdline)
        process = subprocess.run(cmd, env={**os.environ, **env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 encoding='utf-8', errors='replace')
        output = process.stdout + process.stderr
        failed = process.returncode not in (0, EXIT_THRESHOLDS)
        if output and not output.endswith('\n'):
            output += '\n'
        finished = 'k6 has finished with the exit code %d%s' % (
            process.returncode, ', its thresholds are not met' * (process.returncode == EXIT_THRESHOLDS))
        with open(log, 'w', encoding='utf-8') as f:
            f.write(started + output + self._logLine('error' if failed else 'info', finished))
        if self.on_log:
            self.on_log(log)
        if process.returncode not in (0, EXIT_THRESHOLDS):
            raise ptK6Exception("k6 failed with %d, see %s:\n%s" % (process.returncode, log, process.stderr[-2000:]))
        if not os.path.exists(summary):
            raise ptK6Exception("%s has written no results, does it export handleSummary() of pt.js? See %s" %
                                (script, log))
        for line in list(filter(str.strip, process.stderr.splitlines()))[:3]:
            logging.warning("k6: %s" % line[:300])
        with open(summary, encoding='utf-8') as f:
            return ptK6Run(json.load(f), cmdline, process.returncode != EXIT_THRESHOLDS)

    def _showCode(self, path):
        """PerfTracker shows the script next to the command. A container has it from a folder of this computer"""
        if path not in self._local:
            self._local[path] = mountedPath(self.container, path) if self.container else path
        if self._local[path]:
            usedScript(self._local[path], path, self.container)

    @staticmethod
    def _logLine(level, message):
        """In the format of the lines of k6"""
        now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds')
        return 'time="%s" level=%s msg=%s source=perftracker\n' % (now, level, json.dumps(message))

    def _cmdlineForPeople(self, script, params):
        """Without secrets, long values and the export of metrics"""
        cmd = ['docker', 'exec', self.container] if self.container else []
        cmd += ['k6', 'run']
        for key, value in params.items():
            value = '***' if any(word in key.lower() for word in SECRET_WORDS) else str(value)
            cmd += ['-e', '%s=%s' % (key.upper(), value if len(value) <= MAX_SHOWN_VALUE_LEN else '...')]
        return ' '.join(map(shlex.quote, cmd + [script]))

    def _otelEnv(self):
        if not self.otlp_url:
            return {}
        scheme, _, address = self.otlp_url.partition('://')
        host, _, path = address.partition('/')
        return {
            'K6_OTEL_EXPORTER_PROTOCOL': 'http/protobuf',
            'K6_OTEL_HTTP_EXPORTER_INSECURE': 'true' if scheme == 'http' else 'false',
            'K6_OTEL_HTTP_EXPORTER_ENDPOINT': host,
            'K6_OTEL_HTTP_EXPORTER_URL_PATH': '/' + path,
            'K6_OTEL_METRIC_PREFIX': 'k6_',
            'K6_OTEL_SERVICE_NAME': 'perf-k6',
            'K6_OTEL_FLUSH_INTERVAL': '1s',
            'K6_OTEL_EXPORT_INTERVAL': '1s',
        }


class ptK6Run:
    """
    Results of one run

    cmdline       - the command for people, for ptTest(cmdline=...)
    thresholds_ok - False if the results are worse than the thresholds of the script
    """
    def __init__(self, summary, cmdline='', thresholds_ok=True):
        self._metrics = summary['metrics']
        self.cmdline = cmdline
        self.thresholds_ok = thresholds_ok

    def get(self, metric, value='count', default=0):
        """
        metric  - name of a k6 metric: 'http_req_duration'
        value   - 'count' or 'rate' of a counter, 'p(95)', 'min', 'max' and so on of a trend
        default - is returned if the script never used the metric
        """
        return self._metrics.get(metric, {}).get('values', {}).get(value, default)

    @property
    def begin(self):
        """When the first worker entered measured() or repeat() of pt.js, None if the script doesn't use them"""
        return self._time('pt_started', 'min')

    @property
    def end(self):
        """When the last worker left it"""
        return self._time('pt_finished', 'max')

    def _time(self, metric, value):
        ms = self.get(metric, value, None)
        return None if ms is None else datetime.datetime.fromtimestamp(ms / 1000.0, datetime.timezone.utc).astimezone()
