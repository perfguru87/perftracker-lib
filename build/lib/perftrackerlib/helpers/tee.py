from __future__ import print_function, absolute_import

# -*- coding: utf-8 -*-
__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2018, The PerfTracker project"
__license__ = "MIT"

import os
import sys
import logging
import tempfile


# tee sys.stdout or sys.stderr to a file
class Tee(object):
    def __init__(self, stream_name):
        assert stream_name == 'stdout' or stream_name == 'stderr'

        fd, self.filename = tempfile.mkstemp()
        os.close(fd)  # required on Windows, otherwise __del__ fails
        logging.debug("copying sys.%s stream to %s" % (stream_name, self.filename))

        self._stream_name = stream_name
        self._file = open(self.filename, 'w')
        self._stream = sys.__dict__[stream_name]
        sys.__dict__[self._stream_name] = self

    def __del__(self):
        self._file.flush()
        sys.__dict__[self._stream_name] = self._stream
        self._file.close()
        os.unlink(self.filename)

    def write(self, data):
        self._stream.write(data)
        self._file.write(data)
        self._file.flush()

    def flush(self):
        self._stream.flush()
        self._file.flush()

    def __getattr__(self, name):
        # isatty(), fileno(), encoding and the rest of the stream. Not '_stream' itself: it is missing if __init__
        # has failed
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self._stream, name)


##############################################################################
# Autotests
##############################################################################


def _coverage():
    t = Tee('stdout')
    sys.stdout.flush()
    print("OK")
    assert open(t.filename, 'r').readline().strip() == "OK"
    assert sys.stdout.isatty() == sys.__stdout__.isatty()
    assert sys.stdout.encoding == sys.__stdout__.encoding
    assert not hasattr(sys.stdout, '_no_such_attribute')
    del sys.stdout


if __name__ == "__main__":
    _coverage()
