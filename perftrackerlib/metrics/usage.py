#!/usr/bin/env python

"""
What the containers, the computer and PostgreSQL did during a test. The one list of charts for the dashboards of Grafana
and for the suites.

The dashboard of a whole run shows these expressions over time. For the dashboard of one chart, the suite takes all
their samples from the time of the load of a test, and sends the 95th percentile of each as `perf_usage`, see
ptRunMetrics. So one dot of these charts belongs to one test, and has the same X axis as its result.

The dashboards are in https://github.com/perfguru87/perftracker, they find `perf_usage` by the titles of the charts and
the names of the series. So generate them again after a change here.

A new series also needs an entry in schemas/metrics.json, so that a suite can expect something from it. Run
tools/generate-metric-names.py after that.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import requests

from perftrackerlib.expect import unitOf

# The names of the containers that the dashboard of a whole run knows. Each suite has its own ones, so that the
# containers of two suites can exist together: `my_suite_perf_client`. The metrics of a run have only its containers
CONTAINERS = {
    "client": 'name=~"(.+_)?perf_client"',
    "server": 'name=~"(.+_)?perf_server"',
    "database": 'name=~"(.+_)?perf_database"',
    # A container of a suite is never one of these, whatever its name begins with
    "PerfTracker, all containers": 'name=~"perftracker_.+",name!~"(.+_)?perf_.+"',
}

# Each has a row with its CPU, memory, disk, and network
ROWS = {
    "server": "Server", "database": "Database", "client": "Test Client", "PerfTracker, all containers": "PerfTracker",
}


@dataclass
class Series:
    name: str
    expression: str
    # Draw it on the right axis, with this unit
    right: str = ""


@dataclass
class Chart:
    row: str
    title: str
    unit: str
    series: list
    help: str = ""


class Expressions:
    """Builds PromQL for one run. `window` is the time between two samples of a rate."""

    def __init__(self, run: str, window: str):
        self.run, self.window = run, window

    def rate(self, metric: str, *labels: str) -> str:
        return f"sum(rate({metric}{{{self._labels(labels)}}}[{self.window}]))"

    def disk_rate(self, metric: str, *labels: str) -> str:
        """cAdvisor has no metric for a container that did not use the disk yet."""
        return f"({self.rate(metric, *labels)} or vector(0))"

    def gauge(self, metric: str, *labels: str, function: str = "sum") -> str:
        selector = f"{metric}{{{self._labels(labels)}}}"
        return f"{function}({selector})"

    def _labels(self, labels) -> str:
        return ",".join([f'run="{self.run}"', *labels])


def charts(e, containers=None, rows=None):
    """
    All charts, row by row.

    e          - Expressions
    containers - {part of the tested system: selector of its containers in the metrics of cAdvisor},
                 by default CONTAINERS
    rows       - {part: title of its row}, by default ROWS, or the names of the parts if there are other containers
    """
    if rows is None:
        rows = {part: part for part in containers} if containers else ROWS
    containers = containers or CONTAINERS
    cores = f'count(count({e.gauge("node_cpu_seconds_total", function="")[1:-1]}) by (cpu))'
    host_memory = e.gauge("node_memory_MemTotal_bytes")
    found = []

    def cpu(row: str, part: str):
        name = containers[part]
        found.append(Chart(row, f"CPU: {part}", "cores", [
            Series("user", e.rate("container_cpu_user_seconds_total", name)),
            Series("system", e.rate("container_cpu_system_seconds_total", name)),
            Series("% of all CPUs", f'{e.rate("container_cpu_usage_seconds_total", name)} / {cores}', "percentunit"),
            # Both are 0 while the container has enough CPU. cAdvisor has no periods for a container without a limit
            Series("throttled", f'({e.rate("container_cpu_cfs_throttled_periods_total", name)} / '
                                f'{e.rate("container_cpu_cfs_periods_total", name)}) or vector(0)', "percentunit"),
            Series("time waiting", e.rate("container_pressure_cpu_waiting_seconds_total", name), "percentunit"),
        ], "Throttled: share of the periods when the CPU limit of the container stopped it. Time waiting: share of "
           "the time when some process waited for a CPU. If one of them is not 0 for the client, then the client "
           "limits the load, and the result is not the limit of the server"))

    def memory(row: str, part: str):
        name = containers[part]
        used = e.gauge("container_memory_working_set_bytes", name)
        limit = e.gauge("container_spec_memory_limit_bytes", name)
        found.append(Chart(row, f"Memory: {part}", "bytes", [
            Series("used", used),
            Series("file cache", e.gauge("container_memory_cache", name)),
            Series("used, % of the limit", f"{used} / (({limit} > 0) or {host_memory})", "percentunit"),
        ], "The limit is the memory limit of the container, or the memory of the Docker host if it has none"))

    def disk_requests(row: str, part: str):
        name = containers[part]
        found.append(Chart(row, f"Disk requests: {part}", "iops", [
            Series("reads", e.disk_rate("container_fs_reads_total", name)),
            Series("writes", e.disk_rate("container_fs_writes_total", name)),
            Series("time waiting", e.rate("container_pressure_io_waiting_seconds_total", name), "percentunit"),
        ], "Time waiting: share of the time when some process waited for the disk"))

    def disk_traffic(row: str, part: str):
        name = containers[part]
        found.append(Chart(row, f"Disk traffic: {part}", "Bps", [
            Series("read", e.disk_rate("container_fs_reads_bytes_total", name)),
            Series("written", e.disk_rate("container_fs_writes_bytes_total", name)),
        ]))

    def network(row: str, part: str):
        name = containers[part]
        found.append(Chart(row, f"Network: {part}", "Bps", [
            Series("received", e.rate("container_network_receive_bytes_total", name)),
            Series("sent", e.rate("container_network_transmit_bytes_total", name)),
            Series("packets, both ways", f'{e.rate("container_network_receive_packets_total", name)} + '
                                         f'{e.rate("container_network_transmit_packets_total", name)}', "pps"),
        ]))

    def host(title: str, unit: str, series: list, help: str = ""):
        about = f"The whole computer that runs the test. {help}".strip()
        found.append(Chart("Host", f"{title}: host", unit, series, about))

    for part, row in rows.items():
        for draw in (cpu, memory, disk_traffic, network):
            draw(row, part)

    # ptHostSampler sends these
    user, system = (e.rate("perf_host_cpu_seconds_total", f'mode="{mode}"') for mode in ("user", "system"))
    used = e.gauge("perf_host_memory_used_bytes")
    host("CPU", "cores", [
        Series("user", user), Series("system", system),
        Series("% of all CPUs", f'({user} + {system}) / {e.gauge("perf_host_cpus")}', "percentunit"),
    ])
    host("Memory", "bytes", [
        Series("used", used),
        Series("swap", e.gauge("perf_host_swap_used_bytes")),
        Series("used, % of all", f'{used} / {e.gauge("perf_host_memory_total_bytes")}', "percentunit"),
    ])
    host("Disk traffic", "Bps", [
        Series("read", e.rate("perf_host_disk_bytes_total", 'direction="read"')),
        Series("written", e.rate("perf_host_disk_bytes_total", 'direction="written"')),
        Series("space used", e.gauge("perf_host_disk_space_used_ratio"), "percentunit"),
    ])
    host("Disk requests", "iops", [
        Series("reads", e.rate("perf_host_disk_requests_total", 'direction="read"')),
        Series("writes", e.rate("perf_host_disk_requests_total", 'direction="written"')),
        Series("at the same time", e.rate("perf_host_disk_busy_seconds_total"), "short"),
    ], "At the same time: average number of requests that wait or run")

    def database(*args, **kwargs):
        found.append(Chart("PostgreSQL", *args, **kwargs))

    hit, read = e.rate("pg_stat_database_blks_hit"), e.rate("pg_stat_database_blks_read")
    database("Transactions", "ops", [
        Series("commits", e.rate("pg_stat_database_xact_commit")),
        Series("rollbacks", e.rate("pg_stat_database_xact_rollback")),
    ])
    database("Rows written", "ops", [
        Series("inserted", e.rate("pg_stat_database_tup_inserted")),
        Series("updated", e.rate("pg_stat_database_tup_updated")),
        Series("deleted", e.rate("pg_stat_database_tup_deleted")),
    ])
    database("Rows read", "ops", [
        Series("by index", e.rate("pg_stat_database_tup_fetched")),
        Series("scanned", e.rate("pg_stat_database_tup_returned")),
    ])
    database("Cache", "Bps", [
        Series("read from disk", f"{read} * 8192"),
        Series("cache hits", f"{hit} / ({hit} + {read})", "percentunit"),
    ])
    database("WAL", "Bps", [Series("written", e.rate("pg_wal_written_bytes"))])
    database("Database size", "bytes", [Series("all databases", e.gauge("pg_database_size_bytes"))])
    database("Connections", "short", [
        Series("active", e.gauge("pg_stat_activity_count", 'state="active"')),
        Series("idle", e.gauge("pg_stat_activity_count", 'state="idle"')),
        Series("idle in transaction", e.gauge("pg_stat_activity_count", 'state="idle in transaction"')),
    ])
    database("Locks and deadlocks", "short", [
        Series("locks", e.gauge("pg_locks_count")),
        Series("deadlocks per second", e.rate("pg_stat_database_deadlocks"), "short"),
    ])
    database("Time to read blocks", "s", [
        Series("read time", f'{e.rate("pg_stat_database_blk_read_time")} / 1000'),
    ], help="Seconds per second")
    database("Temporary files", "Bps", [Series("written", e.rate("pg_stat_database_temp_bytes"))])
    database("Checkpoints", "short", [
        Series("by time, per minute", f'60 * {e.rate("pg_stat_checkpointer_num_timed_total")}'),
        Series("by WAL size, per minute", f'60 * {e.rate("pg_stat_checkpointer_num_requested_total")}'),
    ])
    disk = 'device=~"[sv]d[a-z]+|nvme[0-9]+n[0-9]+"'
    found.append(Chart("PostgreSQL", "Disk queue of the Docker host", "short", [
        Series("queue", e.rate("node_disk_io_time_weighted_seconds_total", disk)),
        Series("busy", f'max(rate(node_disk_io_time_seconds_total{{{e._labels((disk,))}}}[{e.window}]))',
               "percentunit"),
    ], "Queue: average number of requests that wait or run. Busy: share of the time when the busiest disk had "
       "requests. All containers share one disk."))
    found.append(Chart("Host", "Pressure of the Docker host", "percentunit", [
        Series("CPU", e.rate("node_pressure_cpu_waiting_seconds_total")),
        Series("disk", e.rate("node_pressure_io_waiting_seconds_total")),
        Series("memory", e.rate("node_pressure_memory_waiting_seconds_total")),
    ], "Share of the time when some process waited for the resource. With a high one, the containers disturb "
       "each other, and the results depend on the computer."))

    for part in containers:
        disk_requests("Disk requests of the containers", part)
    return found


# The collectors read the containers about twice per second, and PostgreSQL once per second. A rate needs two samples.
RATE_WINDOW_SEC = 1
STEP_SEC = 0.5


def p95(expression, seconds):
    """The 95th percentile of all values during the last seconds. The first rate needs one window of samples"""
    span = max(STEP_SEC, seconds - RATE_WINDOW_SEC)
    return "quantile_over_time(0.95, (%s)[%dms:%dms])" % (expression, round(span * 1000), round(STEP_SEC * 1000))


def values(measured):
    """
    The answer of measure() for perftrackerlib.expect: {(panel, series): (value, unit)}. A share is in percents, and
    the unit is as a person reads it
    """
    found = {}
    for chart, series, value in measured:
        unit = series.right or chart.unit
        found[(chart.title, series.name)] = (value * 100 if unit == "percentunit" else value, unitOf(unit))
    return found


def measure(victoria, run, begin, end, containers=None):
    """The 95th percentile of every series between two moments (datetime): [(chart, series, value)]"""
    seconds = (end - begin).total_seconds()

    def ask(chart, series):
        return chart, series, victoria.query(p95(series.expression, seconds), end)

    try:
        with ThreadPoolExecutor(8) as pool:
            jobs = [pool.submit(ask, chart, series)
                    for chart in charts(Expressions(run, "%ds" % RATE_WINDOW_SEC), containers)
                    for series in chart.series]
            return [found for found in (job.result() for job in jobs) if found[2] is not None]
    except requests.exceptions.RequestException as e:
        logging.warning("the usage of a test is missing in VictoriaMetrics: %s" % e)
        return []
