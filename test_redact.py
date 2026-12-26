#!/usr/bin/env python

"""Checks that ptRedact hides the full paths of this computer"""

import json
import os
import tempfile
import unittest
from unittest import mock

from perftrackerlib.redact import ptRedact


class RedactTest(unittest.TestCase):
    def setUp(self):
        self.redact = ptRedact([('/home/john/src/product', 'product'), ('/home/john', '~')])

    def test_text(self):
        clean = self.redact.text
        self.assertEqual(clean('k6 run /home/john/src/product/k6/a.js -o /home/john/.cache/x.log'),
                         'k6 run product/k6/a.js -o ~/.cache/x.log')
        self.assertEqual(clean('cd /home/john/src/product; ls "/home/john"'), 'cd product; ls "~"')
        self.assertEqual(clean(b'file=/home/john/src/product/a\n'), b'file=product/a\n')
        # Other folders that begin with the same letters stay
        self.assertEqual(clean('/home/johnny/a /home/john/src/product-2/a'), '/home/johnny/a ~/src/product-2/a')
        self.assertEqual(clean('/home/john.old/a'), '~.old/a')
        for same in ('', None, 'a/relative/path', '/etc/hosts'):
            self.assertEqual(clean(same), same)
        self.assertEqual(ptRedact().text('/home/john'), '/home/john')

    def test_data(self):
        data = {'cmdline': 'run /home/john/x', 'list': ['/home/john/src/product', 5, None], 'n': 1.5,
                'in': {'t': ('/home/john/a',)}}
        self.assertEqual(self.redact.data(data),
                         {'cmdline': 'run ~/x', 'list': ['product', 5, None], 'n': 1.5, 'in': {'t': ('~/a',)}})
        self.assertEqual(data['cmdline'], 'run /home/john/x')

    def test_path_in_a_json_text(self):
        redact = ptRedact([('/home/j\u00f6rg/my "src"', 'src'), ('/home/a\\b', '~')])
        for path, expected in (('/home/j\u00f6rg/my "src"/a.log', 'src/a.log'), ('/home/a\\b/a.log', '~/a.log')):
            for ascii_only in (True, False):
                text = json.dumps({'path': path}, ensure_ascii=ascii_only)
                self.assertEqual(json.loads(redact.text(text)), {'path': expected})

    def test_stream(self):
        text = 'begin /home/john/src/product/a.log and /home/john/b, /home/johnny/c /home'
        expected = 'begin product/a.log and ~/b, /home/johnny/c /home'
        for binary in (False, True):
            whole = text.encode() if binary else text
            for size in range(1, len(text) + 1):
                stream = self.redact.stream(binary)
                got = [stream.feed(whole[i:i + size]) for i in range(0, len(whole), size)] + [stream.flush()]
                self.assertEqual(whole[:0].join(got), expected.encode() if binary else expected, size)
        # Only what can be the beginning of a path waits for the next piece
        stream = self.redact.stream()
        self.assertEqual((stream.feed('done\n'), stream.feed('see /ho'), stream.flush()), ('done\n', 'see ', '/ho'))

    def test_local(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = os.path.realpath(folder)
            checkout, home = os.path.join(folder, 'home', 'src', 'product'), os.path.join(folder, 'home')
            os.makedirs(os.path.join(checkout, '.git'))
            os.makedirs(os.path.join(checkout, 'tests', 'perf'))
            os.makedirs(os.path.join(folder, 'other'))
            with mock.patch('os.path.expanduser', return_value=home):
                with mock.patch('os.getcwd', return_value=os.path.join(checkout, 'tests', 'perf')):
                    redact = ptRedact.local()
                self.assertEqual(redact.text('%s/tests/perf/a.js %s/.cache/b %s' % (checkout, home, checkout)),
                                 'product/tests/perf/a.js ~/.cache/b product')
                # Not in a checkout: the current folder
                with mock.patch('os.getcwd', return_value=os.path.join(folder, 'other')):
                    redact = ptRedact.local()
                self.assertEqual(redact.text('%s/other/a %s/x' % (folder, folder)), 'other/a %s/x' % folder)

    def test_link(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = os.path.realpath(folder)
            os.makedirs(os.path.join(folder, 'real'))
            os.symlink(os.path.join(folder, 'real'), os.path.join(folder, 'link'))
            redact = ptRedact([(os.path.join(folder, 'link'), 'work')])
            self.assertEqual(redact.text('%s/link/a %s/real/a' % (folder, folder)), 'work/a work/a')

    def test_is_text(self):
        for mime, name, text in (('text/plain', '', True), ('application/json', '', True),
                                 ('image/png', 'a.log', False),
                                 ('application/zip', '', False), (None, 'server.log', True), (None, 'data.bin', False),
                                 ('application/vnd.x+json', '', True), ('text/html; charset=utf-8', '', True)):
            self.assertEqual(ptRedact.isText(mime, name), text, (mime, name))


if __name__ == '__main__':
    unittest.main()
