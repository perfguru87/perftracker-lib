#!/usr/bin/env python

"""Checks the expectations in numbers, and the wait until the tested system is quiet"""

import json
import unittest

from perftrackerlib import settle
from perftrackerlib.client import ptJsonEncoder, ptTest
from perftrackerlib.rules import ptConnections, ptScaling, expectedRules
from perftrackerlib.settle import MB, ptQuietWatch, ptSettle


class RulesTest(unittest.TestCase):
    def test_all(self):
        self.assertEqual(
            expectedRules({500000: 60, 1e6: 130}, ptScaling(8, 0.5, "3 queries"), ptConnections(50000), 0, 'data',
                          "why"),
            {'slower': {'500000': 60, '1000000': 130}, 'scaling': {'until': 8, 'efficiency': 0.5},
             'connections': {'hold': 50000}, 'errors_allowed': 0, 'dimension': 'data',
             'because': {'slower': "why", 'errors_allowed': "why", 'scaling': "3 queries"}})
        self.assertEqual(expectedRules(variation=15, because="small numbers"),
                         {'variation': 15, 'because': {'variation': "small numbers"}})
        self.assertIsNone(expectedRules())
        self.assertIsNone(expectedRules(because="nothing is expected"))

    def test_mistakes(self):
        for wrong in ({'slower': {}}, {'slower': {0: 5}}, {'slower': {'500000': 5}}, {'slower': 5}, {'slower': {5: -1}},
                      {'scaling': 8}, {'connections': 5}, {'errors_allowed': 101}, {'errors_allowed': True},
                      {'variation': 0}, {'variation': 1001}, {'variation': '15'}, {'variation': True},
                      {'dimension': 'tenants'}, {'because': None}):
            with self.subTest(wrong), self.assertRaises(ValueError):
                expectedRules(**wrong)
        for wrong in ((0, 0.5), (8, 0), (8, '1'), (float('nan'), 1)):
            with self.subTest(wrong), self.assertRaises(ValueError):
                ptScaling(*wrong)
        with self.assertRaises(ValueError):
            ptConnections(0)

    def test_what_the_server_gets(self):
        test = ptTest('t', rules=expectedRules(errors_allowed=0),
                      background_load={'quiet': False, 'wait': 0, 'after': 'a'})
        sent = json.loads(json.dumps(test, cls=ptJsonEncoder))
        self.assertEqual(sent['rules'], {'errors_allowed': 0})
        self.assertEqual(sent['background_load'], {'quiet': False, 'wait': 0, 'after': 'a'})


class System:
    """Containers with this load after each moment: [(second, CPU cores, bytes per second)]"""

    def __init__(self, *load):
        self.now = self.cpu = self.disk = 0.0
        self.load = load
        self.is_broken = False

    def sleep(self, seconds):
        _, cpu, disk = [item for item in self.load if item[0] <= self.now][-1]
        self.now += seconds
        self.cpu += cpu * seconds
        self.disk += disk * seconds

    def __call__(self):
        if self.is_broken:
            raise OSError("no Docker")
        return self.cpu, self.disk

    def watch(self):
        watch = ptQuietWatch(self, clock=lambda: self.now, sleep=self.sleep)
        watch.start()
        return watch


class QuietTest(unittest.TestCase):
    def test_quiet(self):
        system = System((0, 0.05, MB))
        watch = system.watch()
        begin = system.now
        self.assertEqual(watch.wait(0, 'a'), {'quiet': True, 'wait': 0.5, 'after': 'a'})
        self.assertEqual(system.now - begin, 0.5)
        # The pause is the least
        self.assertEqual(watch.wait(2, 'b'), {'quiet': True, 'wait': 2, 'after': 'b'})

    def test_work_after_a_step(self):
        for load in ((2, 3, 0), (2, 0.05, 50 * MB)):
            with self.subTest(load):
                found = System((0, 0.05, MB), load, (7, 0.05, MB)).watch().wait(0, 'a')
                self.assertEqual((found['quiet'], found['wait']), (True, 5.5))
                self.assertEqual(found['limit'], {'cpu': 0.25, 'disk': 6 * MB})
                self.assertEqual(len(found['samples']), 22)
                self.assertEqual(found['samples'][0], [0.25, load[1], load[2]])

    def test_work_that_begins_in_the_pause(self):
        self.assertEqual(System((0, 0, 0), (3, 2, 0), (5, 0, 0)).watch().wait(2, 'a')['wait'], 3.5)

    def test_never_quiet(self):
        with self.assertLogs(level='WARNING') as log:
            found = System((0, 0, 0), (2, 1.5, 0)).watch().wait(0, 'a', ptSettle(most=40))
        self.assertEqual((found['quiet'], found['wait'], found['samples'][-1]), (False, 40, [40, 1.5, 0]))
        self.assertLessEqual(len(found['samples']), settle.MAX_SAMPLES)
        self.assertIn("still busy 40 s after 'a'", log.output[0])

    def test_no_docker(self):
        system = System((0, 0, 0))
        system.is_broken = True
        with self.assertLogs(level='WARNING') as log:
            watch = system.watch()
            self.assertEqual(watch.wait(2, 'a'), {'quiet': None, 'wait': 2, 'after': 'a'})
        self.assertEqual((system.now, len(log.output)), (2, 1))
        # It stops in the middle of the run
        system = System((0, 0, 0))
        watch = system.watch()
        system.is_broken = True
        with self.assertLogs(level='WARNING'):
            self.assertIsNone(watch.wait(3)['quiet'])
        self.assertEqual(system.now, 5)

    def test_a_restarted_container(self):
        system = System((0, 0, 0))
        watch = system.watch()
        system.cpu = -100
        self.assertTrue(watch.wait(0)['quiet'])

    def test_wrong_numbers(self):
        with self.assertRaises(ValueError):
            ptSettle(most=-1)


if __name__ == '__main__':
    unittest.main()
