#!/usr/bin/env python

import json
import os
import tempfile
import unittest
from unittest import mock

from perftrackerlib.client import expectedGrowth, ptTest
from perftrackerlib.limits import ptResultLimits

TABLE = {
    'common': {'Get*': 200, 'Read': 5},
    'profiles': {'small': {'Get*': 100}},
    'environments': {
        'lab-*': {'common': {'Get*': 50}, 'profiles': {'small': {'Get*': 80, 'Orders / Read': 7}}},
        'lab-2': {'common': {'Get*': 40}},
        'home': {'common': {'Get, latency': None}},
    },
}


class LimitsTest(unittest.TestCase):
    def test_places(self):
        limits = ptResultLimits(TABLE)
        for environment, profile, limit in (
                ('other', None, 200), ('other', 'large', 200), ('other', 'small', 100), ('lab-1', None, 50),
                ('lab-1', 'large', 50), ('lab-1', 'small', 80), ('lab-2', 'large', 40),
                ('lab-2', 'small', 80), ('home', 'small', None), ('my-lab-1', None, 200)):
            self.assertEqual(limits.of('Get, latency', '', environment, profile), limit, (environment, profile))
        self.assertIsNone(limits.of('Search', '', 'lab-1', 'small'))
        self.assertEqual(limits.of('Read', 'Orders', 'lab-1', 'small'), 7)
        self.assertEqual(limits.of('Read', 'Customers', 'lab-1', 'small'), 5)
        with mock.patch('platform.node', return_value='lab-1.example.com'):
            self.assertEqual(limits.of('Get'), 50)
        self.assertIsNone(ptResultLimits({}).of('Get'))

    def test_names(self):
        # Only * is special, and the last name that fits is used
        limits = ptResultLimits({'common': {'*': 1, 'Get (a|b) [x]?': 2, 'Get*latency': 3}})
        tags = ('Get a x', 'Get (a|b) [x]?', 'Get one, latency', 'Get one, latency 2')
        self.assertEqual([limits.of(tag) for tag in tags], [1, 2, 3, 1])

    def test_wrong(self):
        for wrong in ([], {'hosts': {}}, {'common': 5}, {'common': {'Get': '5'}}, {'common': {'Get': True}},
                      {'common': {'Get': float('nan')}}, {'common': {'': 1}}, {'profiles': {'small': 5}},
                      {'environments': {'lab': {'Get': 5}}},
                      {'environments': {'lab': {'profiles': {'small': {'Get': '5'}}}}}):
            with self.assertRaises(ValueError, msg=wrong):
                ptResultLimits(wrong)

    def test_load(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'limits.json')
            for text, error in ((json.dumps(TABLE), None), ('{', 'limits.json'), ('{"common": 5}', 'limits.json')):
                with open(path, 'w') as file:
                    file.write(text)
                if error:
                    with self.assertRaisesRegex(ValueError, error):
                        ptResultLimits.load(path)
                else:
                    self.assertEqual(ptResultLimits.load(path).of('Get', '', 'lab-1', 'small'), 80)

    def test_expected(self):
        self.assertEqual(expectedGrowth('flat', 10, limit=50), {'growth': 'flat', 'threshold': 10, 'limit': 50})
        for limit, less_better, growth in (
                (50, True, 'below-50'), (4000, False, 'above-4000'), (0.25, True, 'below-0.25'),
                (1e-05, True, 'below-0.00001'), (100.0, True, 'below-100'), (0, False, 'above-0')):
            test = ptTest('Get', scores=[1], less_better=less_better, limit=limit)
            self.assertEqual(test.expected, {'growth': growth, 'tolerance': 0})
        self.assertIsNone(ptTest('Get', scores=[1]).expected)
        for wrong in ('5', True, float('inf')):
            with self.assertRaises(Exception, msg=wrong):
                expectedGrowth('flat', limit=wrong)


if __name__ == '__main__':
    unittest.main()
