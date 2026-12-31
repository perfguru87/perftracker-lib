#!/usr/bin/env python

"""Checks the notes that a suite leaves about its run and its results"""

import json
import unittest

from perftrackerlib.client import MAX_NOTE_LEN, MAX_NOTES, ptSuite, ptTest


def sent(suite):
    return json.loads(suite.toJson())


class NotesTest(unittest.TestCase):
    def test_job_and_test(self):
        suite = ptSuite(suite_name='s')
        self.assertNotIn('notes', sent(suite))
        suite.addNote(' The database is new ')
        suite.addNote('The database is new')
        test = ptTest('read', scores=[1], notes='Cold cache')
        test.addNote('**Slow** disk')
        suite.addTest(test)
        suite.addTest(ptTest('write', scores=[1]))
        job = sent(suite)
        self.assertEqual(job['notes'], ['The database is new'])
        self.assertEqual([t.get('notes') for t in job['tests']], [['Cold cache', '**Slow** disk'], None])

    def test_same_test_twice(self):
        suite = ptSuite(suite_name='s')
        for note in ('first', 'second', 'first'):
            suite.addTest(ptTest('read', scores=[1], notes=[note]))
        self.assertEqual(sent(suite)['tests'][0]['notes'], ['first', 'second'])

    def test_saved_job(self):
        suite = ptSuite(suite_name='s')
        suite.addNote('About the run')
        suite.addTest(ptTest('read', scores=[1], notes=['About the test']))
        copy = ptSuite()
        copy.initFromJson(sent(suite))
        self.assertEqual(sent(copy)['notes'], ['About the run'])
        self.assertEqual(sent(copy)['tests'][0]['notes'], ['About the test'])

    def test_wrong(self):
        suite = ptSuite(suite_name='s')
        for text in (None, 5, '', '  ', 'x' * (MAX_NOTE_LEN + 1)):
            self.assertRaises(AssertionError, suite.addNote, text)
        for n in range(MAX_NOTES):
            suite.addNote(str(n))
        self.assertRaises(AssertionError, suite.addNote, 'one more')


if __name__ == '__main__':
    unittest.main()
