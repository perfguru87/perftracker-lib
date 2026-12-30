#!/usr/bin/env python

"""Prints the metrics that a suite can expect something from: python3 -m perftrackerlib.metrics [words]"""

import json
import os
import sys

CATALOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'schemas', 'metrics.json')


def main(words):
    with open(CATALOG, encoding='utf-8') as f:
        catalog = json.load(f)
    for m in catalog:
        name = ("container('server').%s" if m['group'] == 'container' else m['group'] + '.%s') % m['code']
        old = '"%s", "%s"' % (m['panel'].replace('{part}', 'server'), m['series'])
        unit = (m['unit'] or 'a number') + (', can be .per_request' if m['per_request'] else '')
        text = '%s\n    %s\n    unit: %s\n    as a text: %s\n' % (name, m['description'], unit, old)
        if all(word.lower() in text.lower() for word in words):
            print(text)


if __name__ == '__main__':
    main(sys.argv[1:])
