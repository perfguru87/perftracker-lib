#!/usr/bin/env python

"""Checks the catalog of the metrics, its Python names, and that a wrong name stops a suite before its load"""

import json
import os
import subprocess
import sys
import unittest

from perftrackerlib.expect import ptExpect
from perftrackerlib.guards import GUARDS, LOG_ERRORS
from perftrackerlib.metrics import usage
from perftrackerlib.metrics.metric import mistakes
from perftrackerlib.metrics.names import byCode, byName, container, db, docker_host, host
from perftrackerlib.units import GB, KiB, MiB, ms

try:
    from gts.ops import GtsOps
except ImportError:
    GtsOps = None

ROOT = os.path.dirname(os.path.abspath(__file__))
SCHEMAS = os.path.join(ROOT, 'perftrackerlib', 'metrics', 'schemas')
TYPE = 'gts.pt.perftracker.core.metric.v1~'
PARTS = usage.CONTAINERS


def load(name):
    with open(os.path.join(SCHEMAS, name), encoding='utf-8') as f:
        return json.load(f)


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.catalog = load('metrics.json')

    def test_ids(self):
        self.assertEqual(len({m['id'] for m in self.catalog}), len(self.catalog))
        for m in self.catalog:
            self.assertEqual(m['id'], '%spt.perftracker.metric.%s_%s.v1' % (TYPE, m['group'], m['code']))

    @unittest.skipIf(GtsOps is None, "there is no gts-python, see .github/workflows/tests.yml")
    def test_gts(self):
        """The type and all its instances are right for the reference library of GTS"""
        ops = GtsOps()
        self.assertTrue(ops.add_entity(load('metric.json')).ok)
        self.assertTrue(ops.validate_schema(TYPE).ok)
        for m in self.catalog:
            self.assertTrue(ops.add_entity(m).ok, m['id'])
            done = ops.validate_instance(m['id'])
            self.assertTrue(done.ok, '%s: %s' % (m['id'], done.error))
        wrong = {**self.catalog[0], 'id': TYPE + 'pt.perftracker.metric.wrong.v1', 'unit': 'apples'}
        ops.add_entity(wrong)
        self.assertFalse(ops.validate_instance(wrong['id']).ok)

    def test_it_has_all_that_is_measured(self):
        """Nothing is missing in the catalog, and nothing in it is impossible to measure"""
        measured = [(chart, series, 0.5) for chart in usage.charts(usage.Expressions('r1', '1s'))
                    for series in chart.series]
        found = {name: unit for name, (_, unit) in usage.values(measured).items()}
        self.assertEqual(len(found), len(measured))
        # These are measured without the dashboard, see test_guards.py
        guards = {(g.panel, g.series): '%' for g in GUARDS}
        guards.update({(e.panel, e.series): '' for e in LOG_ERRORS})
        self.assertFalse(set(guards) & set(found))
        self.assertEqual({name: m.unit for name, m in byName(PARTS).items()}, {**found, **guards})

    def test_the_names_are_generated(self):
        done = subprocess.run([sys.executable, os.path.join(ROOT, 'tools', 'generate-metric-names.py'), '--check'],
                              stderr=subprocess.PIPE)
        self.assertEqual((done.returncode, done.stderr.decode()), (0, ''))
        names = byCode(['server'])
        self.assertEqual({name.replace("container('server')", 'container'): (m.id, m.has_per_request)
                          for name, m in names.items()},
                         {'%s.%s' % (m['group'], m['code']): (m['id'], m['per_request']) for m in self.catalog})

    def test_the_list(self):
        def printed(*words):
            return subprocess.run([sys.executable, '-m', 'perftrackerlib.metrics', *words], cwd=ROOT, check=True,
                                  stdout=subprocess.PIPE).stdout.decode()

        self.assertEqual(printed().count('unit: '), len(self.catalog))
        self.assertEqual(printed('Cache', 'hits').splitlines(), [
            'db.cache_hits', '    Share of the data that is in the own cache of PostgreSQL', '    unit: %',
            '    as a text: "Cache", "cache hits"', ''])


class NamesTest(unittest.TestCase):
    def test_both_forms_are_equal(self):
        for new, old in (
                (db.cache_read.per_request <= 8 * KiB, ('Cache', 'read from disk', '<=', 8192, 'why', True)),
                (container('server').memory_used < 2 * GB, ('Memory: server', 'used', '<', 2 * 10 ** 9, 'why')),
                (docker_host.disk_queue > 1, ('Disk queue of the Docker host', 'queue', '>', 1, 'why')),
                (host.disk_read >= MiB, ('Disk traffic: host', 'read', '>=', 2 ** 20, 'why')),
                (db.deadlocks == 0, ('Locks and deadlocks', 'deadlocks per second', '=', 0, 'why')),
                # The number can be first
                (2 * ms > container('server').cpu_user.per_request, ('CPU: server', 'user', '<', .002, 'why', True))):
            self.assertEqual(ptExpect(new, because='why'), ptExpect(*old))

    def test_wrong(self):
        with self.assertRaises(AttributeError):
            db.cahce_read
        with self.assertRaisesRegex(ValueError, 'a level and not work'):
            db.size.per_request
        with self.assertRaisesRegex(TypeError, 'two ptExpect'):
            10 < db.commits < 20
        with self.assertRaisesRegex(TypeError, "can't be !="):
            db.commits != 5
        for number in ('5', None, True):
            with self.assertRaises(TypeError):
                db.commits < number
        with self.assertRaisesRegex(ValueError, 'write why'):
            ptExpect(db.commits > 5)
        for args in ((db.commits > 5, 'a reason'), (db.commits > 5, '', '<'), (db.commits > 5, '', '', 5)):
            with self.assertRaisesRegex(ValueError, 'only the reason'):
                ptExpect(*args, because='why')
        for value in (db.commits, db.commits == '5', 'Cache'):
            with self.assertRaises(ValueError):
                ptExpect(value, because='why')
        # A metric is still an ordinary object
        self.assertEqual({db.commits: 1}[db.commits], 1)
        self.assertTrue(db.commits in [db.rollbacks, db.commits])
        self.assertTrue(db.commits != db.rollbacks)


class MistakesTest(unittest.TestCase):
    def test_the_default_guards_are_known(self):
        self.assertEqual(mistakes(GUARDS + LOG_ERRORS, byName(PARTS)), [])

    def of(self, *expectations):
        found = mistakes(expectations, byName(PARTS))
        for text in found:
            self.assertRegex(text, r' \(.*test_catalog\.py:\d+\)|: ')
        return ' '.join(found)

    def test_good(self):
        self.assertEqual(self.of(
            ptExpect(db.cache_hits > 99, because='it fits'), ptExpect(db.cache_hits <= 100, because='always'),
            ptExpect(db.commits >= 5, because='why'), ptExpect(db.commits <= 5, because='why'),
            ptExpect(db.rows_scanned > 1000, because='why'),
            ptExpect(db.rows_scanned.per_request < 10, because='another number'),
            ptExpect(' Rows read', 'scanned ', '<', 2000)), '')

    def test_names(self):
        self.assertIn("unknown panel 'Cahce', did you mean 'Cache'? Its series: 'read from disk', 'cache hits' (",
                      self.of(ptExpect('Cahce', 'cache hits', '>', 9)))
        self.assertIn("the panel 'Cache' has no series 'Read from disk', did you mean 'read from disk'?",
                      self.of(ptExpect('Cache', 'Read from disk', '<', 9)))
        self.assertIn("unknown panel 'cache', did you mean 'Cache'?", self.of(ptExpect('cache', 'cache hits', '>', 9)))
        self.assertIn("unknown panel 'Memory: sevrer', did you mean 'Memory: server'?",
                      self.of(ptExpect(container('sevrer').memory_used < 9, because='why')))
        self.assertIn("unknown panel 'Locks', did you mean 'Locks and deadlocks'?",
                      self.of(ptExpect('Locks', 'deadlocks', '=', 0)))
        self.assertIn("unknown panel 'zzz', see: python3 -m perftrackerlib.metrics",
                      self.of(ptExpect('zzz', 'a', '<', 1)))

    def test_numbers(self):
        self.assertIn("is a share from 0 to 100%, and not 120", self.of(ptExpect(db.cache_hits > 120, because='why')))
        self.assertIn("can't be per_request", self.of(ptExpect('Cache', 'cache hits', '>', 9, per_request=True)))

    def test_contradictions(self):
        def both(a, b):
            return self.of(ptExpect(a, because='why'), ptExpect(b, because='why'))

        self.assertIn("'Transactions: commits' can't be both < 500", both(db.commits < 500, db.commits > 600))
        for a, b in ((db.commits < 5, db.commits > 5), (db.commits <= 5, db.commits > 5),
                     (db.commits == 5, db.commits < 5), (db.commits == 5, db.commits == 6)):
            self.assertIn("can't be both", both(a, b))
            self.assertIn("can't be both", both(b, a))
        for a, b in ((db.commits < 6, db.commits > 5), (db.commits == 5, db.commits <= 5),
                     (db.commits < 5, db.commits < 6)):
            self.assertEqual(both(a, b) + both(b, a), '')


if __name__ == '__main__':
    unittest.main()
