#!/usr/bin/env python

"""
Builds the main dashboard of a run for Grafana: what the test did over time, and what limited it.

    Saturation    the used part of the limits of each node. nginx of the perftracker server keeps it at the top
    ...           the own rows of a suite, from 0 to as many as it needs
    Server, Database, Test Client, PerfTracker, Host
                  the CPU, the memory, the disk and the network of each. A suite can hide any of these rows
    PostgreSQL    what the database did

The perftracker server has it as `perf-run`, for the suites that have no rows of their own. A suite sends its version:

    dashboard = runDashboard('perf-run-my-product', 'Performance: my product', hide=['perftracker'], rows=[
        ptRow('My product', [
            ptChart('Requests per second', {'{{route}}': 'sum(rate(my_requests{run="$run"}[$__interval])) by (route)'}),
        ])])
    uid = suite.addDashboard(dashboard)
    metrics = ptRunMetrics(suite, metrics_url, grafana_url, run_dashboard=uid)

ptGrowthSuite does the last two steps itself, see its setRunDashboard().
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import re
from dataclasses import dataclass, field

from perftrackerlib.metrics.usage import CONTAINERS, Expressions, charts

# The uid of the dashboard in Grafana for the suites without own rows
RUN_DASHBOARD = 'perf-run'
SOURCE = {"type": "prometheus", "uid": "victoriametrics"}
RUN = 'run="$run"'
# nginx of the perftracker server keeps the panel with this number at the top of the page
STICKY = 1000
USED = "% of the limit"

# The rows that a suite can hide, and their titles
ROW_TITLES = {
    "server": "Server", "database": "Database", "client": "Test Client", "perftracker": "PerfTracker", "host": "Host",
    "postgresql": "PostgreSQL",
}
# The rows with the containers, and the names of these containers in usage.CONTAINERS
NODES = {"server": "server", "database": "database", "client": "client", "perftracker": "PerfTracker, all containers"}
# The nodes that can limit the result of a test
SATURATION = {"client": "Client", "server": "Server", "database": "Database"}


@dataclass
class ptChart:
    """
    A chart over time.

    series   - {name: MetricsQL}. An expression selects its run with run="$run". A name can have labels: '{{route}}'
    unit     - of Grafana: 'reqps', 'ms', 's', 'bytes', 'Bps', 'short'
    width    - of 24
    right    - {name of a series: its unit}, these are dashed lines on the right axis
    colors   - {name of a line, with the values of its labels: a color of Grafana}, for example to give a kind of
               requests the same color in several charts. The other lines get the next free colors
    interval - the shortest time between two points, and so the shortest $__interval. Take 3 times the interval of the
               metrics or more for a rate, for example '15s' for metrics that come every 5 seconds
    """
    title: str
    series: dict
    unit: str = "short"
    help: str = ""
    width: int = 12
    height: int = 7
    right: dict = field(default_factory=dict)
    interval: str = "2s"
    colors: dict = field(default_factory=dict)


@dataclass
class ptRow:
    """A row with charts. The user can collapse it, and `collapsed` says how it is at first"""
    title: str
    charts: list
    collapsed: bool = False


class Dashboard:
    """Puts panels from the left to the right, and below each other"""

    def __init__(self, uid: str, title: str, variables: list, **more):
        self._panels, self._y, self._x = [], 0, 0
        self._target = self._panels
        self._number = 0
        self.json = {
            "uid": uid, "title": title, "tags": ["perf"], "timezone": "browser", "schemaVersion": 39, "graphTooltip": 1,
            "time": {"from": "now-30m", "to": "now"}, "templating": {"list": variables}, "panels": self._panels, **more,
        }

    def row(self, title: str, collapsed: bool = False) -> None:
        self._line_end()
        self._target = self._panels
        panel = {"type": "row", "title": title, "collapsed": collapsed, "panels": []}
        self._add(panel, 24, 1)
        self._line_end()
        if collapsed:
            # Grafana keeps the panels of a collapsed row inside of it
            self._target = panel["panels"]

    def add(self, panel: dict, width: int = 6, height: int = 7, number: int = None) -> None:
        self._add({"datasource": SOURCE, **panel}, width, height, number)

    def _add(self, panel, width, height, number=None):
        if self._x + width > 24:
            self._line_end()
        self._number += 1
        self._height = height
        self._target.append({"id": number or self._number, **panel,
                             "gridPos": {"x": self._x, "y": self._y, "w": width, "h": height}})
        self._x += width

    def column(self, panels: list, width: int, height: int) -> None:
        """Puts panels below each other, to the right of the last panel. `height` is the height of all together."""
        each = height // len(panels)
        for n, panel in enumerate(panels):
            self._number += 1
            self._target.append({"id": self._number, "datasource": SOURCE, **panel,
                                 "gridPos": {"x": self._x, "y": self._y + n * each, "w": width, "h": each}})
        self._x += width

    def _line_end(self):
        if self._x:
            self._y += self._height
            self._x = 0


def whole_run(metric: str, labels: str = "") -> str:
    """Finds single samples of a run for any time range of the dashboard: 30 days back and 30 days ahead."""
    return f"last_over_time({metric}{{{labels}}}[60d] offset -30d)"


def variable(name: str, label: str, query: str, regex: str, **more) -> dict:
    query = f"query_result({query})"
    return {"name": name, "label": label, "type": "query", "datasource": SOURCE, "refresh": 2, "regex": regex,
            "query": {"query": query, "refId": name}, "definition": query, "sort": 7, **more}


def run_variables() -> list:
    """The filters `Comparison` and `Job`. A comparison is optional, and it limits the choice of jobs.

    PerfTracker lists its comparisons in the metric `perf_comparison`. The value of the filter is a regular expression
    for the names of the runs, for example `comparison-2|5cc0b364|c0952dd4`.
    """
    jobs = whole_run("perf_run", 'run=~"${comparison:raw}"').replace("last_", "tlast_")
    return [
        # The comparisons of now: the user can create them later than the time range of the dashboard
        variable("comparison", "Comparison", "perf_comparison @ now()",
                 '/runs="(?<value>[^"]+)".*title="(?<text>[^"]+)"/',
                 sort=4, includeAll=True, allValue=".*", current={"text": "All", "value": "$__all"}),
        # The newest job is the first
        variable("run", "Job", f"sort_desc({jobs})", '/run="(?<value>[^"]+)".*title="(?<text>[^"]+)"/', sort=0),
    ]


def run_dashboard_variable() -> dict:
    """The hidden variable `board`: the uid of the main dashboard of the selected job. The own one of its suite, or
    `perf-run`."""
    found = whole_run("perf_run", RUN)
    query = (f'label_match({found}, "dashboard", ".+") or '
             f'label_set(label_mismatch({found}, "dashboard", ".+"), "dashboard", "{RUN_DASHBOARD}")')
    return variable("board", "board", query, '/dashboard="([^"]+)"/', hide=2)


def right_axis(name: str, unit: str) -> dict:
    return {"matcher": {"id": "byName", "options": name}, "properties": [
        {"id": "unit", "value": unit}, {"id": "custom.axisPlacement", "value": "right"},
        {"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [6, 4]}},
    ]}


def percent_of_limit(name: str) -> dict:
    axis = right_axis(name, "percentunit")
    axis["properties"] += [{"id": "custom.axisSoftMax", "value": 1},
                           {"id": "color", "value": {"mode": "fixed", "fixedColor": "red"}}]
    return axis


def over_time(title: str, targets: list, unit: str, overrides: list = (), interval: str = "2s", **more) -> dict:
    return {
        "type": "timeseries", "title": title, "interval": interval, **more,
        "targets": [{"refId": chr(65 + n), "datasource": SOURCE, "expr": query, "legendFormat": name}
                    for n, (name, query) in enumerate(targets)],
        "fieldConfig": {"defaults": {"unit": unit, "min": 0, "custom": {"showPoints": "never", "spanNulls": 15000}},
                        "overrides": list(overrides)},
        "options": {"tooltip": {"mode": "multi", "sort": "desc"},
                    "legend": {"displayMode": "list", "placement": "bottom"}},
    }


def steps_marker() -> dict:
    """The starts of the steps are flags on all charts, with a switch at the top of the dashboard."""
    return {
        "name": "Steps", "enable": True, "iconColor": "rgba(130, 140, 255, 0.35)", "datasource": SOURCE,
        "expr": f"last_over_time(perf_step{{{RUN}}}[$__interval])", "step": "5s", "useValueForTime": "on",
        "titleFormat": "Start: {{step}}", "textFormat": "size of the data: {{size}}",
    }


def dashboard_link(title: str, uid: str, **more) -> dict:
    """A link at the top of a dashboard. It keeps the selected job and comparison"""
    return {"type": "link", "title": title, "icon": "dashboard",
            "url": f"/grafana/d/{uid}?var-run=$run&${{comparison:queryparam}}", **more}


def connectionsChart(title: str = "Server: open connections", more: dict = None, help: str = "", **chart) -> ptChart:
    """The TCP connections of the tested server, by the collectors of ptDockerStack. `more` are more series."""
    total = f"sum(node_sockstat_TCP_inuse{{{RUN}}}) + (sum(node_sockstat_TCP6_inuse{{{RUN}}}) or vector(0))"
    text = "The TCP connections of the container of the server. The ones to the database are among them"
    return ptChart(title, {"open TCP connections": total, **(more or {})}, "short", f"{text}. {help}" if help else text,
                   **chart)


def responseTimeChart(title: str = "Client: response time, p95", **chart) -> ptChart:
    """What the clients of k6 have seen, for each name of a request."""
    latency = f"histogram_quantile(0.95, sum(last_over_time(k6_http_req_duration_bucket{{{RUN}}}[3s])) by (le, name))"
    return ptChart(title, {"{{name}}": latency}, "ms", "By the clock of k6, with the time in the network", **chart)


def load_row() -> ptRow:
    """The load of k6, for the suites without own rows."""
    requests = f"rate(sum(last_over_time(k6_http_reqs{{{RUN}}}[1d])) by (name)[10s:2s])"
    latency = f"histogram_quantile(0.95, sum(last_over_time(k6_http_req_duration_bucket{{{RUN}}}[3s])) by (le, name))"
    return ptRow("Load", [ptChart("Requests per second", {"{{name}}": requests}, "reqps"),
                          ptChart("Response time, p95", {"{{name}}": latency}, "ms")])


def _greater(first: str, second: str) -> str:
    return f"(({first} >= {second}) or {second})"


def _used(e: Expressions, part: str) -> dict:
    """The used part of each limit of a node: {resource: expression}.

    The suite sends the limits as `perf_limit`, see ptRunMetrics. A node without a limit of the CPU or the memory is
    compared with the whole Docker host, and a disk without a limit has no line.
    """
    name = CONTAINERS[part]
    cores = f"count(count(node_cpu_seconds_total{{{RUN}}}) by (cpu))"

    def limit(resource):
        node = re.sub(r'\bname([!=]~)', r'node\1', name)
        labels = f'{RUN},{node},resource="{resource}"'
        return f"max({whole_run('perf_limit', labels)})"

    memory_limit = e.gauge("container_spec_memory_limit_bytes", name)
    # `disk_iops` is one limit for the reads and for the writes. Each of them can also have its own one, or none
    reads, writes = (f'{e.disk_rate(f"container_fs_{what}s_total", name)} / '
                     f'({limit(f"disk_{what}_iops")} or {limit("disk_iops")})' for what in ("read", "write"))
    traffic = _greater(e.disk_rate("container_fs_reads_bytes_total", name),
                       e.disk_rate("container_fs_writes_bytes_total", name))
    return {
        "CPU": f'{e.rate("container_cpu_usage_seconds_total", name)} / ({limit("cpu")} or {cores})',
        "memory": f'{e.gauge("container_memory_working_set_bytes", name)} / '
                  f'({limit("memory")} or ({memory_limit} > 0) or {e.gauge("node_memory_MemTotal_bytes")})',
        "disk requests": f"{_greater(reads, writes)} or {reads}",
        "disk traffic": f'{traffic} / {limit("disk_bps")}',
    }


def _saturation(e: Expressions) -> dict:
    panel = over_time(
        "Saturation: the used part of the limits of each node",
        [(f"{title}: {resource}", expression) for part, title in SATURATION.items()
         for resource, expression in _used(e, part).items()],
        "percentunit", description="100% means that the node can't do more: the client limits the load, or the server "
        "or the database limits the result. A node without a limit of the CPU or the memory is compared with the whole "
        "Docker host. A disk without a limit has no line.")
    panel["fieldConfig"]["defaults"]["custom"]["axisSoftMax"] = 1
    panel["options"]["legend"] = {"displayMode": "table", "placement": "right", "calcs": ["max", "mean"]}
    return panel


def _node_panels(e: Expressions, part: str) -> list:
    """[(panel, its width)]: the CPU, the memory, the disk and the network of a node."""
    name, used = CONTAINERS[part], _used(e, part)
    waiting = "time waiting for the disk"
    percent = [percent_of_limit(USED)]
    disk = "The limit is for reads and for writes each, the line shows the greater of them. No line: the disk has no " \
           "limit"
    return [
        (over_time("CPU, cores", [
            ("user", e.rate("container_cpu_user_seconds_total", name)),
            ("system", e.rate("container_cpu_system_seconds_total", name)), (USED, used["CPU"])], "short", percent,
            description="The limit is the CPU limit of the container, or all CPUs of the Docker host if it has none"),
         5),
        (over_time("Memory", [
            ("used", e.gauge("container_memory_working_set_bytes", name)),
            ("file cache", e.gauge("container_memory_cache", name)), (USED, used["memory"])], "bytes", percent,
            description="The limit is the memory limit of the container, or the memory of the Docker host if it has "
                        "none"),
         5),
        (over_time("Disk requests", [
            ("reads", e.disk_rate("container_fs_reads_total", name)),
            ("writes", e.disk_rate("container_fs_writes_total", name)), (USED, used["disk requests"]),
            (waiting, e.rate("container_pressure_io_waiting_seconds_total", name))], "iops",
            [*percent, right_axis(waiting, "percentunit")],
            description=f"{disk}. Time waiting: share of the time when some process waited for the disk"), 5),
        (over_time("Disk traffic", [
            ("read", e.disk_rate("container_fs_reads_bytes_total", name)),
            ("written", e.disk_rate("container_fs_writes_bytes_total", name)), (USED, used["disk traffic"])], "Bps",
            percent, description=disk), 5),
        (over_time("Network", [
            ("received", e.rate("container_network_receive_bytes_total", name)),
            ("sent", e.rate("container_network_transmit_bytes_total", name))], "Bps"), 4),
    ]


def _usage_panels(e: Expressions, row: str) -> list:
    """[(panel, its width)]: the charts of a row of usage.charts()."""
    found = []
    for chart in charts(e):
        if chart.row == row:
            cores = chart.unit == "cores"
            found.append((over_time(
                f"{chart.title}, cores" if cores else chart.title, [(one.name, one.expression) for one in chart.series],
                "short" if cores else chart.unit,
                [right_axis(one.name, one.right) for one in chart.series if one.right],
                description=chart.help), 6))
    return found


def _host_panels(e: Expressions) -> list:
    """The computer that runs the test, and Docker on it: often this is a virtual machine with own limits."""
    cpu = f"sum(rate(node_cpu_seconds_total{{{RUN},mode!='idle'}}[$__interval])) by (mode)"
    free = f"node_memory_MemAvailable_bytes{{{RUN}}}"
    return _usage_panels(e, "Host") + [
        (over_time("CPU of the Docker host, cores", [("{{mode}}", cpu)], "short"), 12),
        (over_time("Memory of the Docker host", [
            ("used", f"node_memory_MemTotal_bytes{{{RUN}}} - {free}"), ("free", free)], "bytes"), 12)]


def _postgresql_panels(e: Expressions) -> list:
    slowest = f"topk(5, sum(rate(pg_stat_statements_seconds_total{{{RUN}}}[$__interval])) by (datname, queryid))"
    return _usage_panels(e, "PostgreSQL") + [
        (over_time("Slowest statements by total time", [("{{datname}} {{queryid}}", slowest)], "s",
                   description="Seconds per second. Find the text by queryid in pg_stat_statements."), 24)]


def _own_panel(chart: ptChart) -> dict:
    overrides = [right_axis(name, unit) for name, unit in chart.right.items()]
    overrides += [{"matcher": {"id": "byName", "options": name}, "properties": [
        {"id": "color", "value": {"mode": "fixed", "fixedColor": color}}]} for name, color in chart.colors.items()]
    return over_time(chart.title, list(chart.series.items()), chart.unit, overrides, chart.interval,
                     description=chart.help)


def runDashboard(uid=RUN_DASHBOARD, title="Performance: whole run", rows=None, hide=(), links=None, titles=None):
    """
    Returns the JSON of the main dashboard, for ptSuite.addDashboard().

    uid    - 'perf-run-my-product'. The server keeps 'perf-run' for its own one
    rows   - list of ptRow, they are below the saturation. None is one row with the load of k6, [] is no row
    hide   - the rows of the nodes that this suite does not need, see ROW_TITLES: ['perftracker', 'host']
    links  - more links at the top, in addition to the ones to the results and to PerfTracker:
             {'My product': uid of its dashboard}. None is a link to every dashboard with the tag perf-gear
    titles - other titles of the rows: {'server': 'API server'}
    """
    unknown = (set(hide) | set(titles or {})) - set(ROW_TITLES)
    if unknown:
        raise ValueError("unknown rows: %s. There are: %s" % (", ".join(sorted(unknown)), ", ".join(ROW_TITLES)))
    top = [{"type": "dashboards", "tags": ["perf-gear"], "title": "Gear", "includeVars": True, "keepTime": True}]
    if links is not None:
        top = [dashboard_link(name, other, keepTime=True) for name, other in links.items()]
    top += [dashboard_link("Results", "perf-results", keepTime=True),
            {"type": "link", "title": "PerfTracker server", "icon": "dashboard", "url": "/grafana/d/perftracker",
             "keepTime": True}]
    board = Dashboard(uid, title, run_variables(), annotations={"list": [steps_marker()]}, links=top)
    e = Expressions("$run", "$__interval")

    board.row("Saturation")
    board.add(_saturation(e), 24, 5, STICKY)
    for row in [load_row()] if rows is None else rows:
        board.row(row.title, row.collapsed)
        for chart in row.charts:
            board.add(_own_panel(chart), chart.width, chart.height)
    for key, name in {**ROW_TITLES, **(titles or {})}.items():
        if key in hide:
            continue
        board.row(name)
        panels = _node_panels(e, NODES[key]) if key in NODES else \
            _host_panels(e) if key == "host" else _postgresql_panels(e)
        for panel, width in panels:
            board.add(panel, width)
    return board.json
