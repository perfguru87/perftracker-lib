#!/usr/bin/env python

"""Shows its progress on the 'Jobs' page while it is running. Try to stop it with Ctrl+C, kill or kill -9"""

from optparse import OptionParser
import logging
import os
import random
import sys
import time

bindir, basename = os.path.split(sys.argv[0])
sys.path.insert(0, os.path.join(bindir, ".."))

from perftrackerlib.client import ptSuite, ptTest


def main(suite, count, duration):
    suite.planTests("Benchmark", ["%d clients" % (n + 1) for n in range(count)])
    for n in range(count):
        suite.setProgress(n, count)
        time.sleep(duration)
        suite.addTest(ptTest("Benchmark", category="%d clients" % (n + 1), metrics="loops/sec",
                             scores=[random.randint(10, 20)], duration_sec=duration))
        suite.upload()
    suite.setProgress(count, count)


if __name__ == "__main__":
    op = OptionParser("PerfTracker suite example")
    op.add_option("-n", "--count", type="int", default=20, help="number of tests, default %default")
    op.add_option("-d", "--duration", type="float", default=3, help="duration of one test (sec), default %default")

    suite = ptSuite(suite_ver="1.0.0", product_name="My product", product_ver="1.0-123", project_name="Default project",
                    job_title="Suite with progress")
    suite.addOptions(op)
    opts, args = op.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(module)s - %(levelname)s - %(message)s")
    suite.handleOptions(opts)

    main(suite, opts.count, opts.duration)
