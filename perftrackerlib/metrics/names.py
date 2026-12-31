#!/usr/bin/env python

"""
The names of everything that a suite can expect from the load of the tested system. An editor completes them:

    from perftrackerlib.metrics.names import container, db

    ptExpect(db.rows_scanned.per_request < 100, because="a page has 50 rows, found by an index")
    ptExpect(container("server").memory_percent < 80, because="there is room for a peak")

`python3 -m perftrackerlib.metrics` prints them all.

This file is generated from schemas/metrics.json by tools/generate-metric-names.py, do not change it.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

from perftrackerlib.metrics.metric import ptMetric


class container:
    """A part of the tested system: container('server'), 'database' or 'client'"""

    def __init__(self, part: str):
        self.cpu_user = ptMetric(
            'CPU: %s' % part, 'user', 'cores', True,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_cpu_user.v0')
        """CPU cores that its own code uses. Unit: cores"""
        self.cpu_system = ptMetric(
            'CPU: %s' % part, 'system', 'cores', True,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_cpu_system.v0')
        """CPU cores that the kernel uses for it: network, disk, memory. Unit: cores"""
        self.cpu_percent = ptMetric(
            'CPU: %s' % part, '% of all CPUs', '%', False,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_cpu_percent.v0')
        """Its CPU, as a share of all CPUs of the Docker host and not of its own limit. Unit: %"""
        self.cpu_throttled = ptMetric(
            'CPU: %s' % part, 'throttled', '%', False,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_cpu_throttled.v0')
        """Share of the periods when its CPU limit stopped it. 0 if it has no limit. Unit: %"""
        self.cpu_waiting = ptMetric(
            'CPU: %s' % part, 'time waiting', '%', False,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_cpu_waiting.v0')
        """Share of the time when some of its processes waited for a CPU. Unit: %"""
        self.memory_used = ptMetric(
            'Memory: %s' % part, 'used', 'bytes', False,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_memory_used.v0')
        """Memory that it can't give back. Unit: bytes"""
        self.memory_file_cache = ptMetric(
            'Memory: %s' % part, 'file cache', 'bytes', False,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_memory_file_cache.v0')
        """Files that the kernel keeps in memory for it. It can give them back. Unit: bytes"""
        self.memory_percent = ptMetric(
            'Memory: %s' % part, 'used, % of the limit', '%', False,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_memory_percent.v0')
        """Its memory, as a share of its limit, or of the memory of the Docker host if it has none. Unit: %"""
        self.disk_read = ptMetric(
            'Disk traffic: %s' % part, 'read', 'bytes per second', True,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_disk_read.v0')
        """What it reads from the disk. Unit: bytes per second"""
        self.disk_written = ptMetric(
            'Disk traffic: %s' % part, 'written', 'bytes per second', True,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_disk_written.v0')
        """What it writes to the disk. Unit: bytes per second"""
        self.disk_reads = ptMetric(
            'Disk requests: %s' % part, 'reads', 'per second', True,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_disk_reads.v0')
        """How many times it reads from the disk. Unit: per second"""
        self.disk_writes = ptMetric(
            'Disk requests: %s' % part, 'writes', 'per second', True,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_disk_writes.v0')
        """How many times it writes to the disk. Unit: per second"""
        self.disk_waiting = ptMetric(
            'Disk requests: %s' % part, 'time waiting', '%', False,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_disk_waiting.v0')
        """Share of the time when some process of it waited for the disk. Unit: %"""
        self.network_received = ptMetric(
            'Network: %s' % part, 'received', 'bytes per second', True,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_network_received.v0')
        """What it receives. Unit: bytes per second"""
        self.network_sent = ptMetric(
            'Network: %s' % part, 'sent', 'bytes per second', True,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_network_sent.v0')
        """What it sends. Unit: bytes per second"""
        self.network_packets = ptMetric(
            'Network: %s' % part, 'packets, both ways', 'packets per second', True,
            'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.container_network_packets.v0')
        """Packets that it receives and sends. Unit: packets per second"""


class host:
    """The whole computer that runs the test"""

    cpu_user = ptMetric(
        'CPU: host', 'user', 'cores', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.host_cpu_user.v0')
    """CPU cores that the programs of the computer use. Unit: cores"""
    cpu_system = ptMetric(
        'CPU: host', 'system', 'cores', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.host_cpu_system.v0')
    """CPU cores that its kernel uses. Unit: cores"""
    cpu_percent = ptMetric(
        'CPU: host', '% of all CPUs', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.host_cpu_percent.v0')
    """The used CPU, as a share of all CPUs of the computer. Unit: %"""
    memory_used = ptMetric(
        'Memory: host', 'used', 'bytes', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.host_memory_used.v0')
    """The used memory of the computer. Unit: bytes"""
    memory_swap = ptMetric(
        'Memory: host', 'swap', 'bytes', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.host_memory_swap.v0')
    """Memory that was moved to the disk. Unit: bytes"""
    memory_percent = ptMetric(
        'Memory: host', 'used, % of all', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.host_memory_percent.v0')
    """The used memory, as a share of all memory of the computer. Unit: %"""
    disk_read = ptMetric(
        'Disk traffic: host', 'read', 'bytes per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.host_disk_read.v0')
    """What the computer reads from the disk. Unit: bytes per second"""
    disk_written = ptMetric(
        'Disk traffic: host', 'written', 'bytes per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.host_disk_written.v0')
    """What the computer writes to the disk. Unit: bytes per second"""
    disk_space_percent = ptMetric(
        'Disk traffic: host', 'space used', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.host_disk_space_percent.v0')
    """The used space of the disk. Unit: %"""
    disk_reads = ptMetric(
        'Disk requests: host', 'reads', 'per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.host_disk_reads.v0')
    """How many times the computer reads from the disk. Unit: per second"""
    disk_writes = ptMetric(
        'Disk requests: host', 'writes', 'per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.host_disk_writes.v0')
    """How many times the computer writes to the disk. Unit: per second"""
    disk_at_once = ptMetric(
        'Disk requests: host', 'at the same time', '', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.host_disk_at_once.v0')
    """Average number of requests to the disk that wait or run"""


class docker_host:
    """The computer or the virtual machine that runs Docker"""

    disk_queue = ptMetric(
        'Disk queue of the Docker host', 'queue', '', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.docker_host_disk_queue.v0')
    """Average number of requests to the disk that wait or run. All containers share one disk"""
    disk_busy = ptMetric(
        'Disk queue of the Docker host', 'busy', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.docker_host_disk_busy.v0')
    """Share of the time when the busiest disk had requests. Unit: %"""
    pressure_cpu = ptMetric(
        'Pressure of the Docker host', 'CPU', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.docker_host_pressure_cpu.v0')
    """Share of the time when some process waited for a CPU. A container that waits because of its own limit counts too.
    Unit: %"""
    pressure_disk = ptMetric(
        'Pressure of the Docker host', 'disk', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.docker_host_pressure_disk.v0')
    """Share of the time when some process waited for a disk. Unit: %"""
    pressure_memory = ptMetric(
        'Pressure of the Docker host', 'memory', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.docker_host_pressure_memory.v0')
    """Share of the time when some process waited for memory. Unit: %"""
    cpu_percent = ptMetric(
        'Docker host', 'CPU used', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.docker_host_cpu_percent.v0')
    """The used CPU, as a share of all CPUs of the Docker host. It is an average of the whole step. Unit: %"""
    memory_percent = ptMetric(
        'Docker host', 'memory used', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.docker_host_memory_percent.v0')
    """The used memory, as a share of all memory of the Docker host. It is the value at the end of the step. Unit: %"""


class db:
    """PostgreSQL"""

    commits = ptMetric(
        'Transactions', 'commits', 'per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_commits.v0')
    """Transactions that are done. Unit: per second"""
    rollbacks = ptMetric(
        'Transactions', 'rollbacks', 'per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_rollbacks.v0')
    """Transactions that are cancelled. Unit: per second"""
    rows_inserted = ptMetric(
        'Rows written', 'inserted', 'per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_rows_inserted.v0')
    """New rows. Unit: per second"""
    rows_updated = ptMetric(
        'Rows written', 'updated', 'per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_rows_updated.v0')
    """Changed rows. Unit: per second"""
    rows_deleted = ptMetric(
        'Rows written', 'deleted', 'per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_rows_deleted.v0')
    """Deleted rows. Unit: per second"""
    rows_by_index = ptMetric(
        'Rows read', 'by index', 'per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_rows_by_index.v0')
    """Rows that are found by an index. Unit: per second"""
    rows_scanned = ptMetric(
        'Rows read', 'scanned', 'per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_rows_scanned.v0')
    """Rows that are read by scans of tables, and entries that are read from indexes. If it is much more than the rows
    of an answer, an index is missing. Unit: per second"""
    cache_read = ptMetric(
        'Cache', 'read from disk', 'bytes per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_cache_read.v0')
    """Data that is not in the own cache of PostgreSQL. It can still be in the file cache of the kernel, see
    container('database').disk_read for the disk itself. Unit: bytes per second"""
    cache_hits = ptMetric(
        'Cache', 'cache hits', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_cache_hits.v0')
    """Share of the data that is in the own cache of PostgreSQL. Unit: %"""
    wal_written = ptMetric(
        'WAL', 'written', 'bytes per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_wal_written.v0')
    """What is written to the write-ahead log. Unit: bytes per second"""
    size = ptMetric(
        'Database size', 'all databases', 'bytes', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_size.v0')
    """The size of all databases on the disk. Unit: bytes"""
    connections_active = ptMetric(
        'Connections', 'active', '', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_connections_active.v0')
    """Connections that run a query"""
    connections_idle = ptMetric(
        'Connections', 'idle', '', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_connections_idle.v0')
    """Connections that do nothing"""
    connections_idle_in_transaction = ptMetric(
        'Connections', 'idle in transaction', '', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_connections_idle_in_transaction.v0')
    """Connections that do nothing and keep a transaction open, with its locks"""
    locks = ptMetric(
        'Locks and deadlocks', 'locks', '', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_locks.v0')
    """Locks that exist at the same time"""
    deadlocks = ptMetric(
        'Locks and deadlocks', 'deadlocks per second', '', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_deadlocks.v0')
    """Transactions per second that waited for each other, so that one of them was cancelled"""
    read_time = ptMetric(
        'Time to read blocks', 'read time', 'seconds', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_read_time.v0')
    """Seconds per second that all connections wait for data that is not in the own cache of PostgreSQL. It needs
    track_io_timing. Unit: seconds"""
    temp_written = ptMetric(
        'Temporary files', 'written', 'bytes per second', True,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_temp_written.v0')
    """Data of sorts and joins that does not fit the memory of a query. Unit: bytes per second"""
    checkpoints_by_time = ptMetric(
        'Checkpoints', 'by time, per minute', '', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_checkpoints_by_time.v0')
    """Checkpoints because it is time for the next one, it is normal"""
    checkpoints_by_wal = ptMetric(
        'Checkpoints', 'by WAL size, per minute', '', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.db_checkpoints_by_wal.v0')
    """Checkpoints because the write-ahead log is full: too much is written for max_wal_size"""


class load_client:
    """The containers that make the load, see perftrackerlib.guards. They need no --metrics-url"""

    cpu_percent = ptMetric(
        'Load client', 'CPU used, % of its limit', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.load_client_cpu_percent.v0')
    """The CPU of the load client, as a share of its limit, or of all CPUs if it has none. It is an average of the whole
    step. Unit: %"""
    throttled_percent = ptMetric(
        'Load client', 'time stopped by its CPU limit', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.load_client_throttled_percent.v0')
    """Share of the time when the load client was stopped by its CPU limit. Unit: %"""
    memory_percent = ptMetric(
        'Load client', 'memory used, % of its limit', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.load_client_memory_percent.v0')
    """The highest memory of the load client during the step, as a share of its limit, or of the memory of the Docker
    host if it has none. Unit: %"""


class this_computer:
    """The computer that runs the suite, around the virtual machine of Docker"""

    cpu_percent = ptMetric(
        'This computer', 'CPU used', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.this_computer_cpu_percent.v0')
    """The used CPU, as a share of all CPUs of the computer around the virtual machine of Docker. It is not measured on
    Linux, see docker_host there. Unit: %"""


class unused:
    """What is free around a container at its limit, see perftrackerlib.starved. They need no --metrics-url"""

    cpu_percent = ptMetric(
        'Free while a limit is reached', 'CPU', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.unused_cpu_percent.v0')
    """The free part of the CPUs around a container that uses more than 80% of its CPU limit, or 0 if there is none. The
    Docker host is inside of this computer in the same way, except on Linux. Unit: %"""
    memory_percent = ptMetric(
        'Free while a limit is reached', 'memory', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.unused_memory_percent.v0')
    """The free part of the memory around a container that uses more than 80% of its memory limit, or 0 if there is
    none. The Docker host is inside of this computer in the same way, except on Linux. Unit: %"""
    disk_percent = ptMetric(
        'Free while a limit is reached', 'disk', '%', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.unused_disk_percent.v0')
    """The share of the time when the disk had no requests while a container used more than 80% of a limit of the disk,
    requests or bytes per second, or 0 if there is none. Unit: %"""


class errors:
    """What went wrong during a step, see perftrackerlib.guards"""

    server_log_lines = ptMetric(
        'Errors', 'lines in the logs of the tested system', '', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.errors_server_log_lines.v0')
    """Lines with the level ERROR or worse in the logs of the tested system"""
    client_log_lines = ptMetric(
        'Errors', 'lines in the logs of the load client', '', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.errors_client_log_lines.v0')
    """Lines with the level ERROR or worse in the logs of the load client"""
    failed_containers = ptMetric(
        'Errors', 'containers that stopped or had no memory', '', False,
        'gts.pt.perftracker.core.metric.v0~pt.perftracker.metric.errors_failed_containers.v0')
    """Containers of the tested system that stopped or had no memory during the step"""


GROUPS = (host, docker_host, db, load_client, this_computer, unused, errors)


def _metrics(group):
    return {name: metric for name, metric in vars(group).items() if isinstance(metric, ptMetric)}


def byCode(parts):
    """{name in Python: ptMetric} with the containers of these parts of the tested system"""
    groups = [("container('%s')" % part, container(part)) for part in parts]
    groups += [(group.__name__, group) for group in GROUPS]
    return {'%s.%s' % (name, code): m for name, group in groups for code, m in _metrics(group).items()}


def byName(parts):
    """{(panel, series): ptMetric}, see byCode()"""
    return {(m.panel, m.series): m for m in byCode(parts).values()}
