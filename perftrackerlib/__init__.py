#!/usr/bin/env python

from __future__ import print_function

import re
import sys

__version__ = "0.10.0"
__name__ = "perftrackerlib"


def _version_tuple(ver):
    return tuple(int(n) for n in re.findall(r"\d+", ver))


def perftrackerlib_require_version(ver_required):
    if _version_tuple(__version__) < _version_tuple(ver_required):
        print("Error: perftrackerlib version >= %s must be installed, found %s" %
              (ver_required, __version__))
        sys.exit(-2)
