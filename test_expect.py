#!/usr/bin/env python

import unittest

from perftrackerlib.expect import checkExpectations, judge, ptExpect, summary, unitOf

USAGE = {('Disk requests: database', 'reads'): (120.0, 'per second'), ('CPU: client', 'throttled'): (12.5, '%'),
         ('Rows read', 'scanned'): (4000.0, 'per second'), ('CPU: server', 'user'): (1.5, 'cores')}


class ExpectTest(unittest.TestCase):
    def test_verdicts(self):
        reads = ptExpect('Disk requests: database', 'reads', '<', 500, because='it is read from the cache')
        self.assertEqual(reads.judge(USAGE), {
            'what': 'Disk requests: database: reads', 'op': '<', 'bound': 500, 'unit': 'per second',
            'because': 'it is read from the cache', 'guard': False, 'value': 120.0, 'verdict': 'proved'})
        self.assertEqual(ptExpect('Disk requests: database', 'reads', '<', 100).judge(USAGE)['verdict'], 'disproved')
        for op, bound, verdict in (('<=', 120, 'proved'), ('>', 120, 'disproved'), ('>=', 120, 'proved'),
                                   ('=', 120, 'proved'), ('=', 0, 'disproved')):
            self.assertEqual(ptExpect('Disk requests: database', 'reads', op, bound).judge(USAGE)['verdict'], verdict)

    def test_not_measured(self):
        reads = ptExpect('Disk requests: database', 'reads', '<', 500)
        for usage in (None, {}, {('Disk requests: database', 'reads'): (float('nan'), '')}):
            found = reads.judge(usage)
            self.assertEqual((found['value'], found['verdict'], found['unit']), (None, 'not_measured', ''))

    def test_per_request(self):
        scanned = ptExpect('Rows read', 'scanned', '<', 10, per_request=True)
        self.assertEqual(scanned.what, 'Rows read: scanned, per request')
        found = scanned.judge(USAGE, rate=1000)
        self.assertEqual((found['value'], found['unit'], found['verdict']), (4.0, 'per request', 'proved'))
        cores = ptExpect('CPU: server', 'user', '<', 0.001, per_request=True).judge(USAGE, rate=1000)
        self.assertEqual((cores['value'], cores['unit'], cores['verdict']), (0.0015, 'cores per request', 'disproved'))
        # A step that does not tell its loops has no rate
        self.assertEqual(scanned.judge(USAGE)['verdict'], 'not_measured')
        self.assertEqual(scanned.judge(USAGE, rate=0)['verdict'], 'not_measured')

    def test_guards(self):
        guard = ptExpect('CPU: client', 'throttled', '=', 0, because='the client must not limit the load')
        found = judge([ptExpect('Disk requests: database', 'reads', '<', 500)], [guard], USAGE)
        self.assertEqual([(e['what'], e['guard'], e['verdict']) for e in found], [
            ('Disk requests: database: reads', False, 'proved'), ('CPU: client: throttled', True, 'disproved')])
        self.assertEqual(summary(found), ['guard: CPU: client: throttled is 12.5 %, expected = 0'])
        self.assertEqual(summary(judge(None, [guard])), [])
        self.assertIsNone(judge(None, None, USAGE))
        self.assertIsNone(judge([], []))

    def test_unsure(self):
        """A guard that keeps the results valid. The third item of a value explains it"""
        guard = ptExpect('Free', 'CPU', '<=', 40, because='a low limit', unsure=True)
        found = judge([], [guard], {('Free', 'CPU'): (75.0, '%', 'server uses 99% of its limit')})
        self.assertEqual(found, [{
            'what': 'Free: CPU', 'op': '<=', 'bound': 40, 'unit': '%', 'guard': True, 'value': 75.0,
            'because': 'a low limit. server uses 99% of its limit', 'verdict': 'disproved', 'unsure': True}])
        self.assertEqual(checkExpectations(found), found)
        self.assertEqual(summary(found), [
            'guard: Free: CPU is 75 %, expected <= 40, because a low limit. server uses 99% of its limit'])
        self.assertNotIn('unsure', guard.judge())  # it is not used as a guard

    def test_wrong(self):
        for args in (('', 'reads', '<', 1), ('Cache', ' ', '<', 1), ('Cache', 'reads', '!=', 1),
                     ('Cache', 'reads', '<', '1'), ('Cache', 'reads', '<', True), ('Cache', 'reads', '<', float('inf')),
                     ('Cache', 'reads', '<', 1, 5)):
            with self.assertRaises(ValueError, msg=args):
                ptExpect(*args)

    def test_check(self):
        good = {'what': 'CPU', 'op': '<', 'bound': 1}
        self.assertEqual(checkExpectations([good]), [{
            'what': 'CPU', 'op': '<', 'bound': 1, 'unit': '', 'because': '', 'guard': False, 'value': None,
            'verdict': 'not_measured'}])
        self.assertIsNone(checkExpectations(None))
        self.assertIsNone(checkExpectations([]))
        for wrong in ('text', [1], [{}], [dict(good, what='')], [dict(good, what='x' * 201)], [dict(good, op='~')],
                      [dict(good, bound=None)], [dict(good, value='1')], [dict(good, verdict='ok')],
                      [dict(good, verdict='proved')], [dict(good, value=1)], [dict(good, unit=1)],
                      [dict(good, because='x' * 501)], [dict(good, unsure=True)], [good] * 51):
            with self.assertRaises(ValueError, msg=wrong):
                checkExpectations(wrong)

    def test_units(self):
        self.assertEqual([unitOf(unit) for unit in ('percentunit', 'short', 'iops', 'cores')],
                         ['%', '', 'per second', 'cores'])


if __name__ == '__main__':
    unittest.main()
