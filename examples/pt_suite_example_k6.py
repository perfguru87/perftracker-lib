#!/usr/bin/env python

"""Measures a GET request with k6 and different numbers of workers: pt_suite_example_k6.py http://localhost/"""

from optparse import OptionParser
import logging
import os
import sys
import tempfile

bindir, basename = os.path.split(os.path.abspath(sys.argv[0]))
sys.path.insert(0, os.path.join(bindir, ".."))

from perftrackerlib.client import ptHost, ptSuite, ptTest, ptVM
from perftrackerlib.load.k6 import ptK6


def main(suite, url, workers, seconds):
    host = ptHost.local()
    suite.registerHost(host)
    suite.addNode(ptVM.localDocker(host) or host)

    scripts = os.path.join(bindir, "k6")
    ptK6.copyHelper(scripts)
    k6 = ptK6(tempfile.mkdtemp(prefix="pt-k6-"), scripts)
    for n, count in enumerate(workers):
        suite.setProgress(n, len(workers))
        category = "%d workers" % count
        k6.on_start = lambda cmdline: suite.setCurrentTest("GET", category=category, cmdline=cmdline)
        run = k6.run("get.js", "get-%d" % count, url=url, workers=count, seconds=seconds)
        suite.setCurrentTest(None)
        suite.addTest(ptTest("GET", category=category, metrics="ms, p95", less_better=True,
                             scores=[run.get("get_duration", "p(95)")], loops=run.get("get_duration"),
                             errors=run.get("get_failed"), cmdline=run.cmdline, begin=run.begin, end=run.end,
                             duration_sec=(run.end - run.begin).total_seconds()))
        suite.upload(must_succeed=False)
    suite.setProgress(len(workers), len(workers))
    suite.upload()


if __name__ == "__main__":
    op = OptionParser("%prog [options] URL")
    op.add_option("-w", "--workers", default="1,4,16", help="comma separated numbers of workers, default %default")
    op.add_option("-s", "--seconds", type="int", default=5, help="duration of one test (sec), default %default")

    suite = ptSuite(suite_ver="1.0.0", product_name="My web site", product_ver="1.0-123",
                    project_name="Default project", job_title="Suite with k6")
    suite.addOptions(op)
    opts, args = op.parse_args()
    if len(args) != 1:
        op.error("one URL is needed")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(module)s - %(levelname)s - %(message)s")
    suite.handleOptions(opts)

    main(suite, args[0], [int(w) for w in opts.workers.split(",")], opts.seconds)
