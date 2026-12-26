#!/usr/bin/env python

"""
Hides the full paths of this computer in what a suite sends to the perftracker server and writes with --pt-to-file:
the job and its tests, the output of the process, and the attached text files. A full path tells the name of the user
and where they keep the sources, and the job can be exported and shown to other people.

By default the folder of the git checkout that the suite runs in (or the current folder if it is not in a checkout)
becomes its own name, and the home folder becomes "~":

    /home/john/src/product/tests/perf/k6/create.js  ->  product/tests/perf/k6/create.js
    /home/john/.cache/tool/tool.log                 ->  ~/.cache/tool/tool.log

What the suite prints to its terminal, and its files on the disk, stay as they are.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import json
import os
import re

# A path ends here, so that /home/john does not match in /home/johnny
_END = r'(?![A-Za-z0-9_-])'
# Only such files are changed, a changed binary file would be broken
TEXT_MIMES = ('application/json', 'application/xml', 'application/x-yaml', 'application/yaml', 'application/x-sh',
              'application/javascript', 'application/x-ndjson', 'application/toml')
TEXT_SUFFIXES = ('+json', '+xml', '+yaml')


class ptRedact:
    """
    redact = ptRedact.local()
    redact.add('/mnt/data/john', 'data')
    redact.text('see /mnt/data/john/x.log')   # 'see data/x.log', also for bytes
    """

    def __init__(self, paths=()):
        self._paths = {}   # {text to find: replacement}
        self._compiled = {}
        for path, replacement in paths:
            self.add(path, replacement)

    @classmethod
    def local(cls):
        """The checkout (or the folder) that the process runs in, and the home folder of the user"""
        redact = cls()
        try:
            folder = os.getcwd()
        except OSError:
            folder = None
        if folder:
            root = cls._checkout(folder) or folder
            redact.add(root, os.path.basename(root.rstrip(os.sep)) or '.')
        home = os.path.expanduser('~')
        if home and home != '~':
            redact.add(home, '~')
        return redact

    @staticmethod
    def _checkout(folder):
        """The top folder of the git checkout, or None"""
        folder = os.path.abspath(folder)
        while True:
            if os.path.exists(os.path.join(folder, '.git')):
                return folder
            parent = os.path.dirname(folder)
            if parent == folder:
                return None
            folder = parent

    def add(self, path, replacement):
        """A path of an existing link is hidden both as it is written and as the real one. The first rule wins"""
        for variant in (os.path.abspath(path), os.path.realpath(path)):
            variant = variant.rstrip(os.sep)
            if len(variant) < 2:
                continue  # the root folder is in every path
            # In a JSON text the path has other characters if it has a backslash, a quote or a letter that is not ASCII
            for needle in (variant, json.dumps(variant)[1:-1], json.dumps(variant, ensure_ascii=False)[1:-1]):
                self._paths.setdefault(needle, replacement)
        self._compiled = {}

    def _rules(self, binary):
        if binary not in self._compiled:
            needles = sorted(self._paths, key=len, reverse=True)  # the longest path first
            convert = (lambda text: text.encode('utf-8')) if binary else (lambda text: text)
            pattern = convert('(?:%s)%s' % ('|'.join(re.escape(needle) for needle in needles), _END))
            self._compiled[binary] = (re.compile(pattern), {convert(n): convert(r) for n, r in self._paths.items()},
                                      [convert(n) for n in needles])
        return self._compiled[binary]

    def text(self, text):
        """Returns the str or the bytes without the paths"""
        if not text or not self._paths:
            return text
        regex, replacements, _ = self._rules(isinstance(text, bytes))
        return regex.sub(lambda match: replacements[match.group(0)], text)

    def data(self, value):
        """Returns a copy of the dicts, the lists and the texts in them, without the paths"""
        if isinstance(value, (str, bytes)):
            return self.text(value)
        if isinstance(value, dict):
            return {key: self.data(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(self.data(item) for item in value)
        return value

    def stream(self, binary=False):
        """For a text that comes in pieces, where a path can be in two of them"""
        return ptRedactStream(self, binary)

    @staticmethod
    def isText(mime, filename=''):
        mime = (mime or '').split(';')[0].strip().lower()
        if mime:
            return mime.startswith('text/') or mime in TEXT_MIMES or mime.endswith(TEXT_SUFFIXES)
        return filename.lower().endswith(('.log', '.txt', '.json', '.yaml', '.yml', '.conf', '.csv', '.md'))


class ptRedactStream:
    """
    stream = redact.stream()
    text = stream.feed(piece)   # can keep the end of the piece, if a path can go on in the next one
    text = stream.flush()       # the rest
    """

    def __init__(self, redact, binary=False):
        self._redact = redact
        self._kept = b'' if binary else ''

    def feed(self, piece):
        if not self._redact._paths:
            return piece
        text = self._kept + piece
        regex, replacements, needles = self._redact._rules(isinstance(text, bytes))
        # What can be the beginning of a path waits for the next piece. A whole path at the very end waits too: only
        # the next piece tells if the path ends there, or if it is a part of a longer one
        keep = 0
        for size in range(min(len(text), len(needles[0])), 0, -1):
            end = text[-size:]
            if any(needle.startswith(end) for needle in needles):
                keep = size
                break
        ready, parts, position = len(text) - keep, [], 0
        for match in regex.finditer(text):
            if match.end() > ready:
                ready = min(ready, match.start())
                break
            parts += [text[position:match.start()], replacements[match.group(0)]]
            position = match.end()
        parts.append(text[position:ready])
        self._kept = text[ready:]
        return text[:0].join(parts)

    def flush(self):
        kept, self._kept = self._kept, self._kept[:0]
        return self._redact.text(kept)
