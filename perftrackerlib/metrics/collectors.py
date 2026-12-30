#!/usr/bin/env python

"""
The containers that collect the metrics of a test for the dashboards of Grafana: the load of all containers, of the
computer with Docker, and of PostgreSQL, the open connections of the server, and what the server says itself.

ptDockerStack.collectMetrics() starts them next to the tested system. Everything goes through one vmagent to
VictoriaMetrics, with the label `run`, see ptRunMetrics.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import json
import os
import re

# The PerfTracker on this computer: its VictoriaMetrics, and the names of its containers
VICTORIAMETRICS = 'perftracker_victoriametrics'
PERFTRACKER = 'perftracker_.+'

NODE_EXPORTER = 'prom/node-exporter:v1.13.1'
# The roles of the containers here
COLLECTORS = ('vmagent', 'cadvisor', 'node_exporter', 'sockets', 'postgres_exporter')
# Where the tested system and the load client can send metrics with OpenTelemetry, inside the network of the containers
OTLP_URL = 'http://vmagent:8429/opentelemetry/v1/metrics'

# What postgres-exporter does not have
QUERIES = {
    'pg_wal_written': {
        'query': "SELECT wal_records AS records, wal_fpi AS full_page_images, wal_bytes AS bytes FROM pg_stat_wal",
        'master': True,
        'metrics': [
            {'records': {'usage': 'COUNTER', 'description': "WAL records"}},
            {'full_page_images': {'usage': 'COUNTER', 'description': "Full page images in WAL"}},
            {'bytes': {'usage': 'COUNTER', 'description': "WAL bytes"}},
        ],
    },
    # It reads them only from PostgreSQL 17 and newer, so these have the names that it uses there. The newer versions
    # do not have these columns. A plain name of a column would be an error in the log of the database at every request,
    # and the exporter does not look at its option `runonserver`. So this query finds no rows there
    'pg_stat_checkpointer': {
        'query': "SELECT (old->>'checkpoints_timed')::bigint AS num_timed_total, "
                 "(old->>'checkpoints_req')::bigint AS num_requested_total "
                 "FROM (SELECT to_jsonb(b) AS old FROM pg_stat_bgwriter b) t "
                 "WHERE old->>'checkpoints_timed' IS NOT NULL",
        'master': True,
        'metrics': [
            {'num_timed_total': {'usage': 'COUNTER', 'description': "Checkpoints by time"}},
            {'num_requested_total': {'usage': 'COUNTER', 'description': "Checkpoints by the size of WAL"}},
        ],
    },
}


def composeFile(folder, names, run_id, network, host=VICTORIAMETRICS, database_url=None, server='server', scrape=()):
    """
    Writes the settings of the collectors to a folder. Returns the file for Docker Compose. Docker mounts the other
    files of the folder, so it has to be on this computer.

    names        - of the containers of the suite: 'my_suite_perf_%s'
    run_id       - the label `run` of all metrics
    network      - the network of Docker that has VictoriaMetrics
    host         - its container
    database_url - of PostgreSQL inside the network of the suite: 'postgresql://postgres:perf@database:5432/postgres'.
                   Take a database that the tested system does not use, so that its queries are not mixed with the ones
                   of the exporter. The slowest queries need the extension pg_stat_statements there. None is no metrics
                   of PostgreSQL
    server       - the service of Docker Compose with the tested server, for its open connections
    scrape       - more jobs in the format of Prometheus, for example for the metrics of the server itself:
                   [{'job_name': 'tested-server', 'static_configs': [{'targets': ['server:8000']}]}]
    """
    os.makedirs(folder, exist_ok=True)

    def write(name, data):
        path = os.path.join(os.path.abspath(folder), name)
        with open(path, 'w') as f:
            json.dump(data, f, indent=2)  # it is yaml too
        return path

    own = re.escape(names % 'ROLE').replace('ROLE', '.+')
    jobs = [
        {
            'job_name': 'containers', 'scrape_interval': '500ms', 'scrape_timeout': '500ms',
            # cAdvisor knows when it read each container. With the time of the request instead, the rates would be wrong
            'honor_timestamps': True,
            'static_configs': [{'targets': ['cadvisor:8080']}],
            'metric_relabel_configs': [
                # The containers of the suite and of PerfTracker, not of other projects on this computer
                {'action': 'keep', 'source_labels': ['name'], 'regex': '%s|%s' % (own, PERFTRACKER)},
                {'action': 'drop', 'source_labels': ['__name__'],
                 'regex': 'container_tasks_state|container_memory_failures_total|container_spec_cpu_.+|'
                          'container_spec_memory_reservation.+|container_spec_memory_swap.+'},
                {'action': 'labeldrop', 'regex': 'id|image'},
            ],
        },
        {'job_name': 'host', 'static_configs': [{'targets': ['node-exporter:9100']}]},
        # The exporter in the network of the server
        {'job_name': 'sockets', 'static_configs': [{'targets': ['%s:9100' % server]}]},
    ]
    services = {
        # The only way out for the metrics. It adds the label `run` to all of them
        'vmagent': {
            'image': 'victoriametrics/vmagent:v1.159.0',
            'command': ['-promscrape.config=/etc/scrape.yaml', '-remoteWrite.url=http://%s:8428/api/v1/write' % host,
                        '-remoteWrite.label=run=%s' % run_id, '-remoteWrite.tmpDataPath=/tmp/vmagent'],
            'networks': ['default', 'metrics'],
        },
        # CPU, memory, disk, and network of each container
        'cadvisor': {
            'image': 'ghcr.io/google/cadvisor:v0.61.1',
            'command': ['--docker_only=true', '--store_container_labels=false', '--housekeeping_interval=300ms',
                        '--allow_dynamic_housekeeping=false',
                        # Only what the dashboards show. The size of file systems (`disk`) is the most expensive
                        '--enable_metrics=cpu,memory,diskIO,network,pressure'],
            'privileged': True,
            'volumes': ['/:/rootfs:ro', '/var/run:/var/run:ro', '/sys:/sys:ro', '/var/lib/docker/:/var/lib/docker:ro',
                        '/dev/disk/:/dev/disk:ro'],
        },
        # The computer that runs Docker: total CPU, free memory, and the queue of the disk
        'node-exporter': {
            'image': NODE_EXPORTER,
            'command': ['--path.rootfs=/host', '--collector.disable-defaults', '--collector.cpu', '--collector.meminfo',
                        '--collector.diskstats', '--collector.loadavg', '--collector.pressure'],
            'pid': 'host',
            'volumes': ['/:/host:ro'],
        },
        # The number of TCP connections of the server. It shares the network of the server, and reads one small file of
        # the kernel, so it is cheap also with 100,000 connections
        'sockets': {
            'image': NODE_EXPORTER,
            'command': ['--collector.disable-defaults', '--collector.sockstat', '--web.disable-exporter-metrics'],
            'network_mode': 'service:%s' % server,
        },
    }
    if database_url:
        jobs.append({
            'job_name': 'database', 'static_configs': [{'targets': ['postgres-exporter:9187']}],
            'metric_relabel_configs': [{'action': 'drop', 'source_labels': ['__name__'], 'regex': 'pg_settings_.+'}]})
        services['postgres-exporter'] = {
            'image': 'prometheuscommunity/postgres-exporter:v0.21.1',
            'command': ['--collector.stat_checkpointer', '--collector.stat_statements',
                        '--collector.stat_statements.include_query', '--extend.query-path=/etc/queries.yaml'],
            'volumes': [write('postgres-queries.json', QUERIES) + ':/etc/queries.yaml:ro'],
            # Docker Compose replaces a single $
            'environment': {'DATA_SOURCE_NAME': '%s%ssslmode=disable' % (
                database_url.replace('$', '$$'), '&' if '?' in database_url else '?')},
        }
    services['vmagent']['volumes'] = [write('scrape.json', {
        'global': {'scrape_interval': '1s'},  # a step can take only a second or two
        'scrape_configs': jobs + list(scrape)}) + ':/etc/scrape.yaml:ro']
    for service, settings in services.items():
        settings['container_name'] = names.replace('%s', service.replace('-', '_'))
    return write('compose.metrics.json', {
        'services': services, 'networks': {'metrics': {'external': True, 'name': network}}})
