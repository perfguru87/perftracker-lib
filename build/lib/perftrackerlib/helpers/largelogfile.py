#!/usr/bin/env python

from __future__ import print_function, absolute_import

# -*- coding: utf-8 -*-
__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2018, The PerfTracker project"
__license__ = "MIT"

"""The library to work efficiently with very large log files
"""

import os
import sys
import gzip
import bz2
import shutil
import tempfile
import datetime
import logging

from .timeparser import TimeParser, TimeParserException


class LargeFileException(RuntimeError):
    pass


class FileWithBackspaces:
    def __init__(self, file_obj):
        self._file_obj = file_obj
        self._next_line = None
        self._backspaces = [r'', r'', r'\x08']

    def readline(self):
        if self._next_line:
            line = self._next_line
        else:
            line = self._file_obj.readline()

        if not line:
            return line

        self._next_line = self._file_obj.readline()
        while self._next_line:
            # handle backspace
            if not self._next_line[0] in self._backspaces:
                return line

            # loop below (a) just skips '\x08\n' and (b) cuts '\x08'
            while self._next_line:
                if not self._next_line[0] in self._backspaces:
                    break
                for b in self._backspaces:
                    self._next_line = self._next_line.lstrip(b)
                if self._next_line != "\n":
                    break
                self._next_line = self._file_obj.readline()

            line = line.rstrip('\n').rstrip('\r') + self._next_line
            self._next_line = self._file_obj.readline()

        return line

    def rewind(self):
        self.seek(0, os.SEEK_SET)

    def seek(self, offset, whence=0):
        self._next_line = None
        return self._file_obj.seek(offset, whence)

    def tell(self):
        t = self._file_obj.tell()
        if self._next_line:
            return t - len(self._next_line)
        return t

    def close(self):
        self._file_obj.close()


class LargeLogFile:
    """
    Extracts parts of a log file based on a begin_time and end_time (both are optional)
    Uses binary search logic for fast search
    """

    def __init__(self, filename, begin_time=None, end_time=None):
        self.filename = filename
        self._timeparser = TimeParser()

        if begin_time is not None:
            if type(begin_time) is str:
                begin_time, _ = self._timeparser.parse(begin_time)
            assert type(begin_time) is datetime.datetime, "Unsupported begin_time type: " + str(type(begin_time))

        if end_time is not None:
            if type(end_time) is str:
                end_time, _ = self._timeparser.parse(end_time)
            assert type(end_time) is datetime.datetime, "Unsupported end_time type: " + str(type(end_time))

        self.begin_time = begin_time
        self.end_time = end_time

        self._range_begin_pos = None
        self._range_end_pos = None
        self._curr_line_begin_pos = None
        self._curr_line_end_pos = None

        self._open()

    def _open(self):  # pragma: no cover
        if self.filename == '-':
            self.begin_time = None
            self.end_time = None
            self._file_obj = sys.stdin
            return

        # In the text mode, as the plain files: the parser needs str
        if self.filename.endswith(".gz"):
            f = gzip.open(self.filename, 'rt')
        elif self.filename.endswith(".bz2"):
            f = bz2.open(self.filename, 'rt')
        else:
            f = open(self.filename, 'r')  # FIXME: we need rb for correct behaviour on Windows
        self._file_obj = FileWithBackspaces(f)

        self._range_begin_pos = self._find_pos(self.begin_time) if self.begin_time else None
        self._range_end_pos = self._find_pos(self.end_time) if self.end_time else None

        self.rewind()

        if self._range_begin_pos:
            self._file_obj.seek(self._range_begin_pos, os.SEEK_SET)

    def close(self):
        if self._file_obj != sys.stdin:
            self._file_obj.close()
            self._file_obj = None

    def rewind(self):
        self._file_obj.rewind()
        self._curr_line_begin_pos = self._file_obj.tell()
        self._curr_line_end_pos = None

    def fetch_line(self):

        while True:
            self._curr_line_begin_pos = self._file_obj.tell()
            line = self._file_obj.readline()
            self._curr_line_end_pos = self._file_obj.tell()

            if self._curr_line_begin_pos is not None and self._range_end_pos is not None and \
                    self._curr_line_begin_pos >= self._range_end_pos:
                return None, None

            if not line:
                return None, None
            try:
                dt, tail = self._timeparser.parse(str(line))
                return dt, tail.strip()
            except TimeParserException:
                pass

    def readlines_with_time(self):
        while True:
            dt, tail = self.fetch_line()
            if not dt:
                break
            yield dt, tail

    def _find_pos(self, needle_dt):
        """
        Binary search of the first line in the file which has datetime >= needle_dt.
        Returns the position of this line, or the end of the file if there is no such line
        """

        self._file_obj.seek(0, os.SEEK_END)

        # The lines with a time that begin before 'start' are older than needle_dt, the one at 'found' is not, and
        # no line with a time begins between 'end' and 'found'
        start = 0
        end = found = self._file_obj.tell()

        while start < end:
            pos = start + (end - start) // 2

            # The first line that begins at 'pos' or after it. 'start' is always the beginning of a line
            if pos > start:
                self._file_obj.seek(pos - 1)
                self._file_obj.readline()
            else:
                self._file_obj.seek(pos)

            line_dt = None
            while line_dt is None:
                line_pos = self._file_obj.tell()
                line = self._file_obj.readline() if line_pos < end else None
                if not line:
                    break
                try:
                    line_dt, _ = self._timeparser.parse(str(line))
                except TimeParserException:
                    pass

            if line_dt is None:
                end = pos
            elif line_dt >= needle_dt:
                end = found = line_pos
            else:
                start = self._file_obj.tell()

        return found


##############################################################################
# Autotests
##############################################################################


def _coverage():
    dir_path = os.path.dirname(os.path.realpath(__file__))
    tmp_dir = tempfile.mkdtemp()

    with open(os.path.join(dir_path, '.testdata', 'large_file.txt'), 'rb') as f:
        data = f.read()
    shutil.copy(os.path.join(dir_path, '.testdata', 'large_file.txt'), tmp_dir)
    with gzip.open(os.path.join(tmp_dir, 'large_file.gz'), 'wb') as f:
        f.write(data)
    with bz2.open(os.path.join(tmp_dir, 'large_file.bz2'), 'wb') as f:
        f.write(data)

    for filename in ['large_file.txt', 'large_file.gz', 'large_file.bz2']:
        for case in [(10, None, None),
                     (9, None, "2018-06-05 04:05:01"),
                     (6, "2018-05-05 02:01:00.012000", None),
                     (0, "2018-05-05 00:00:00", "2018-05-05 00:00:03"),
                     (10, "2018-05-05 00:00:00", "2020-05-05 00:00:00"),
                     (2, "2018-05-05 00:00:00", datetime.datetime.strptime('May 5 2018  1:02AM', '%b %d %Y %I:%M%p')),
                     (5, "2018-05-05 03:04:00", "2018-06-10 03:04:00")]:
            lines, begin, end = case
            f = LargeLogFile(os.path.join(tmp_dir, filename), begin, end)
            seen_lines = list(f.readlines_with_time())
            if lines != len(seen_lines):
                raise RuntimeError("file %s, case '%s' failed! %d lines found instead of %d:\n  %s" %
                                   (filename, case, len(seen_lines), lines,
                                    "\n  ".join(["%s %s" % (d, l) for d, l in seen_lines])))
            print("file %s, case '%s': OK" % (filename, str(case)))
            f.close()

    # A file where the binary search has many steps, and the lines without a time belong to the line before them
    begin = datetime.datetime(2018, 5, 5)
    with open(os.path.join(tmp_dir, 'many_lines.txt'), 'w') as f:
        for n in range(0, 100000):
            f.write("%s line %d\n" % (begin + datetime.timedelta(seconds=n // 2), n))
            if n % 1000 == 0:
                f.write("    a line without a time\n" * 3)
    for seconds, usec, lines in [(0, 0, 100000), (1000, 0, 98000), (40000, 0, 20000), (40000, 1, 19998),
                                 (49999, 0, 2), (50000, 0, 0)]:
        f = LargeLogFile(os.path.join(tmp_dir, 'many_lines.txt'),
                         begin + datetime.timedelta(seconds=seconds, microseconds=usec))
        seen_lines = len(list(f.readlines_with_time()))
        if lines != seen_lines:
            raise RuntimeError("many_lines.txt from %d.%06d sec: %d lines found instead of %d" %
                               (seconds, usec, seen_lines, lines))
        f.close()
    print("file many_lines.txt: OK")

    shutil.rmtree(tmp_dir)
    print("OK")


if __name__ == "__main__":
    _coverage()
