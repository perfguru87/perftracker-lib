#!/usr/bin/env python

"""
Sends the load of this computer to VictoriaMetrics while a test runs. Needs psutil: pip install perftrackerlib[perf]

On macOS and with Docker Desktop, the containers run in a virtual machine. node-exporter in a container sees only this
machine, so the suite itself has to measure the real computer.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import logging
import os
import threading
import time

import psutil

from perftrackerlib.metrics.victoria import ptVictoriaMetrics

INTERVAL_SEC = 0.5


def sample(disk_path):
    """The counters and gauges of the computer now: [(metric, labels, value)]"""
    cpu, memory, disk = psutil.cpu_times(), psutil.virtual_memory(), psutil.disk_io_counters()
    system = cpu.system + getattr(cpu, 'irq', 0) + getattr(cpu, 'softirq', 0)
    found = [
        ('perf_host_cpu_seconds_total', {'mode': 'user'}, cpu.user + getattr(cpu, 'nice', 0)),
        ('perf_host_cpu_seconds_total', {'mode': 'system'}, system),
        ('perf_host_cpus', {}, psutil.cpu_count()),
        ('perf_host_memory_used_bytes', {}, memory.total - memory.available),
        ('perf_host_memory_total_bytes', {}, memory.total),
        ('perf_host_swap_used_bytes', {}, psutil.swap_memory().used),
        ('perf_host_disk_space_used_ratio', {}, psutil.disk_usage(disk_path).percent / 100),
    ]
    if disk:  # None if there are no disks, e.g. in some containers
        found += [
            ('perf_host_disk_bytes_total', {'direction': 'read'}, disk.read_bytes),
            ('perf_host_disk_bytes_total', {'direction': 'written'}, disk.write_bytes),
            ('perf_host_disk_requests_total', {'direction': 'read'}, disk.read_count),
            ('perf_host_disk_requests_total', {'direction': 'written'}, disk.write_count),
            # Milliseconds that all requests took together
            ('perf_host_disk_busy_seconds_total', {}, (disk.read_time + disk.write_time) / 1000),
        ]
    return found


class ptHostSampler:
    """Sends the load of the computer twice per second, from start() until stop()"""

    def __init__(self, victoria, disk_path=None):
        """
        victoria  - ptVictoriaMetrics
        disk_path - any path on the disk whose used space to send, by default it is the home folder
        """
        # Its own connection, because it works in another thread
        self._victoria = ptVictoriaMetrics(victoria.url, victoria.labels)
        self._disk_path = disk_path or os.path.expanduser('~')
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._work, name='pt-host-sampler', daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stopped.set()
        self._thread.join(timeout=10)

    def _work(self):
        failed = False
        while not self._stopped.is_set():
            started = time.monotonic()
            try:
                # Without a time, so VictoriaMetrics uses its own clock. The metrics of the containers have the clock of
                # their virtual machine, and it can differ from the one of the computer.
                self._victoria.load(''.join(self._victoria.line(metric, value, labels)
                                            for metric, labels, value in sample(self._disk_path)), timeout=5)
                failed = False
            except Exception as e:  # the test is more important than its charts
                if not failed:
                    logging.warning("the load of the host is missing in VictoriaMetrics: %s" % e)
                failed = True
            self._stopped.wait(max(0, INTERVAL_SEC - (time.monotonic() - started)))
