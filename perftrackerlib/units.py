#!/usr/bin/env python

"""Units for the bounds of expectations: ptExpect(db.cache_read.per_request <= 8 * KiB, because="one block")"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

# Bytes
KB, MB, GB = 10 ** 3, 10 ** 6, 10 ** 9
KiB, MiB, GiB = 2 ** 10, 2 ** 20, 2 ** 30

# Seconds
ms = 0.001
