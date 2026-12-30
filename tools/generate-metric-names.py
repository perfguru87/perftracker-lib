#!/usr/bin/env python

"""
Writes perftrackerlib/metrics/names.py from the catalog of the metrics, perftrackerlib/metrics/schemas/metrics.json.
Run it after each change of the catalog. With --check it only tells if the file is old.
"""

import json
import os
import sys
import textwrap

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'perftrackerlib', 'metrics')
CATALOG, NAMES = os.path.join(ROOT, 'schemas', 'metrics.json'), os.path.join(ROOT, 'names.py')

HEADER = '''#!/usr/bin/env python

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
'''

ABOUT = {
    'container': "A part of the tested system: container('server'), 'database' or 'client'",
    'host': "The whole computer that runs the test",
    'docker_host': "The computer or the virtual machine that runs Docker",
    'db': "PostgreSQL",
    'load_client': "The containers that make the load, see perftrackerlib.guards. They need no --metrics-url",
    'this_computer': "The computer that runs the suite, around the virtual machine of Docker",
    'unused': "What is free around a container at its limit, see perftrackerlib.starved. They need no --metrics-url",
    'errors': "What went wrong during a step, see perftrackerlib.guards",
}

FOOTER = '''

GROUPS = (%s)


def _metrics(group):
    return {name: metric for name, metric in vars(group).items() if isinstance(metric, ptMetric)}


def byCode(parts):
    """{name in Python: ptMetric} with the containers of these parts of the tested system"""
    groups = [("container('%%s')" %% part, container(part)) for part in parts]
    groups += [(group.__name__, group) for group in GROUPS]
    return {'%%s.%%s' %% (name, code): m for name, group in groups for code, m in _metrics(group).items()}


def byName(parts):
    """{(panel, series): ptMetric}, see byCode()"""
    return {(m.panel, m.series): m for m in byCode(parts).values()}
'''


def metric(m, indent, name):
    panel = "%r %% part" % m['panel'].replace('{part}', '%s') if '{part}' in m['panel'] else repr(m['panel'])
    first = "%s%s = ptMetric(" % (indent, name)
    args = [panel, repr(m['series']), repr(m['unit']), repr(m['per_request']), repr(m['id'])]
    # An editor shows the text that is after an attribute
    about = '"""%s"""' % (m['description'] + ('. Unit: %s' % m['unit'] if m['unit'] else ''))
    inside = indent + '    '
    return [first, '%s%s,' % (inside, ', '.join(args[:4])), '%s%s)' % (inside, args[4])] + textwrap.wrap(
        about, 120, initial_indent=indent, subsequent_indent=indent)


def names():
    with open(CATALOG, encoding='utf-8') as f:
        catalog = json.load(f)
    text, groups = HEADER, list(dict.fromkeys(m['group'] for m in catalog))
    for group in groups:
        of_group = [m for m in catalog if m['group'] == group]
        lines = ['', '', 'class %s:' % group, '    """%s"""' % ABOUT[group], '']
        if group == 'container':
            lines.append('    def __init__(self, part: str):')
            for m in of_group:
                lines += metric(m, ' ' * 8, 'self.' + m['code'])
        else:
            for m in of_group:
                lines += metric(m, ' ' * 4, m['code'])
        text += '\n'.join(lines) + '\n'
    return text + FOOTER % ', '.join(group for group in groups if group != 'container')


def main():
    text = names()
    if '--check' in sys.argv[1:]:
        with open(NAMES, encoding='utf-8') as f:
            if f.read() != text:
                sys.exit("perftrackerlib/metrics/names.py is old, run tools/generate-metric-names.py")
        return
    with open(NAMES, 'w', encoding='utf-8') as f:
        f.write(text)


if __name__ == '__main__':
    main()
