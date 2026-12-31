#!/bin/env python
from __future__ import absolute_import, division, print_function, unicode_literals
import os
import sys
from os import sys, path

root = os.path.join(os.path.dirname(os.path.realpath(__file__)))
sys.path.append(root)
from execute import execute

libs = [("perftrackerlib/client.py", 73),
        ("perftrackerlib/heartbeat.py", 0),
        ("perftrackerlib/live_results.py", 0),
        ("perftrackerlib/load/k6.py", 0),
        ("perftrackerlib/load/kinds.py", 0),
        ("perftrackerlib/growth.py", 0),
        ("perftrackerlib/expect.py", 0),
        ("perftrackerlib/containers.py", 0),
        ("perftrackerlib/guards.py", 0),
        ("perftrackerlib/stack.py", 0),
        ("perftrackerlib/deployment.py", 0),
        ("perftrackerlib/configs.py", 0),
        ("perftrackerlib/suite_info.py", 0),
        ("perftrackerlib/metrics/victoria.py", 0),
        ("perftrackerlib/metrics/host.py", 0),
        ("perftrackerlib/metrics/usage.py", 0),
        ("perftrackerlib/metrics/run.py", 0),
        ("perftrackerlib/metrics/metric.py", 0),
        ("perftrackerlib/metrics/names.py", 0),
        ("perftrackerlib/metrics/__main__.py", 0),
        ("perftrackerlib/units.py", 0),
        ("perftrackerlib/metrics/dashboards.py", 0),
        ("perftrackerlib/metrics/collectors.py", 0),
        ("perftrackerlib/helpers/tee.py", 100),
        ("perftrackerlib/helpers/ptshell.py", 50),
        ("perftrackerlib/helpers/decorators.py", 75),
        ("perftrackerlib/helpers/timeparser.py", 98),
        ("perftrackerlib/helpers/timeline.py", 89),
        ("perftrackerlib/helpers/largelogfile.py", 98),
        ("perftrackerlib/helpers/texttable.py", 82),
        ("perftrackerlib/helpers/timehelpers.py", 100),
        ("perftrackerlib/helpers/textparser.py", 100),
        ("perftrackerlib/helpers/html.py", 100),
        ]


tests = [("./examples/pt_suite_example_growth.py --quick --pause 0 --pt-project Test"),
         ("./tools/pt-artifact-ctl.py list"),
         ("./tools/pt-artifact-ctl.py upload ./test.py 11111111-4444-11e8-85cb-8c85907924ab -iz"),
         ("./tools/pt-artifact-ctl.py info 11111111-4444-11e8-85cb-8c85907924ab"),
         ("./tools/pt-artifact-ctl.py update 11111111-4444-11e8-85cb-8c85907924ab --description=desc -t 0"),
         ("./tools/pt-artifact-ctl.py dump 11111111-4444-11e8-85cb-8c85907924ab"),
         ("./tools/pt-artifact-ctl.py link 11111111-4444-11e8-85cb-8c85907924ab 11111111-3333-11e8-85cb-8c85907924ab"),
         ("./tools/pt-artifact-ctl.py unlink 11111111-4444-11e8-85cb-8c85907924ab "
          "11111111-3333-11e8-85cb-8c85907924ab"),
         ("./tools/pt-suite-uploader.py -f ./examples/data/sample.txt --pt-project Test --pt-replace "
          "11111111-5555-11e8-85cb-8c85907924ab"),
         ("./tools/pt-suite-uploader.py -j ./examples/data/sample.json --pt-project Test --pt-replace "
          "11111111-5555-11e8-85cb-8c85907924ab"),
         ]


def test_one(cmdline):
    print("Testing: %s ..." % cmdline, end=' ')
    sys.stdout.flush()
    execute(cmdline)
    print("OK")


def lib2mod(lib):
    modname = lib[0:len(lib) - 3] if lib.endswith(".py") else lib
    return modname.replace("/", ".")


def coverage_one(lib, coverage_target):
    # Use '# pragma: no cover' to exclude code
    # see http://coverage.readthedocs.io/en/coverage-4.2/excluding.html

    print("coverage run %s ..." % lib, end=' ')
    execute("coverage run -m \"%s\"" % lib2mod(lib))
    _, out, ext = execute("coverage report | grep %s" % lib)
    try:
        coverage = out.split()[3].decode("utf-8")
        if not coverage.endswith("%"):
            raise RuntimeError("can't parse: %s" % coverage)
        coverage = int(coverage[:-1])
        if coverage < coverage_target:
            print("FAILED, code coverage is %d%%, must be >= %d%%" % (coverage, coverage_target))
            print("NOTE: to debug the problem manually run:")
            print("          coverage run -m \"%s\"" % lib2mod(lib))
            print("          coverage report -m")
            sys.exit(-1)
        print("OK, %d%%" % coverage)
    except RuntimeError as e:
        print("FAILED, can't parse coverage")
        raise


def test_all():
    csopts = "--max-line-length=120 --ignore=E402"
    test_one("pycodestyle %s *.py tools/generate-metric-names.py" % csopts)
    for lib, _ in libs:
        test_one("pycodestyle %s \"%s\"" % (csopts, os.path.join(root, lib)))

    test_one("\"%s\" -m unittest test_heartbeat test_client test_k6 test_metrics test_growth test_expect "
             "test_catalog test_limits test_rules test_containers test_redact test_guards test_kinds "
             "test_stack test_deployment test_configs test_suite_info test_starved test_notes" % sys.executable)

    for lib, coverage_target in libs:
        if coverage_target:
            coverage_one(lib, coverage_target)

    for test in tests:
        test_one("\"%s\" %s" % (sys.executable, test))

    for lib, _ in libs:
        mod = lib2mod(lib)
        test_one("\"%s\" -m \"%s\"" % (sys.executable, mod))

#   test_one("2to3 -p \"%s\"" % root)
#   for t in tests:
#       test_one("python2 -m \"tests.%s\"" % t)
#       test_one("python3 -m \"tests.%s\"" % t)


if __name__ == '__main__':
    test_all()

    print(("=" * 80))
    print("Good job, no errors")
