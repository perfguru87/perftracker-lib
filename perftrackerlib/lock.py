#!/usr/bin/env python

"""
The lock of a run: one job at a time runs on a host, or runs a suite.

Two performance tests on one computer spoil the results of each other. So a suite takes the lock of its host on the
perftracker server before it starts, and waits while another job has it. The server shows a waiting job as
'Waiting for a lock', with the job that it waits for.

- the lock belongs to the job: every heartbeat renews it, and the end of the job releases it
- a job that was killed stops to report, so the server frees its lock in a minute
- a suite does not wait for a job of its own process, or of a process that has started it: that job can wait for this
  suite, and both would wait forever. Such a suite goes on without the lock
- a server without locks, or one that does not answer, gives no lock: acquire() returns None, and the suite goes on

The scope 'host' locks this computer for all suites, 'suite' lets only one run of this suite at a time on any computers.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import datetime
import logging
import os
import platform
import time
import uuid

import requests

HOST = 'host'
SUITE = 'suite'
SCOPES = (HOST, SUITE)

POLL_SEC = 3
TIMEOUT_SEC = 10
# The server is asked this many times in a row before the suite goes on without the lock
ATTEMPTS = 3

HTTP_NOT_FOUND = 404

# The uuids of the jobs of this process and of its parents that have got a lock. The child processes inherit it
ENV_JOBS = 'PERFTRACKER_LOCK_JOBS'


def localHostKey():
    """Returns (the same hw_uuid as ptHost.local() sends, the short name of this computer)"""
    from .helpers.ptshell import ptShell  # here: the scan of the hardware is not needed without a lock
    hostname = platform.node()
    machine_id = ptShell().hw_info.machine_id
    return str(uuid.uuid5(uuid.NAMESPACE_OID, machine_id or hostname)), hostname.split('.')[0]


def _target(suite, scope):
    if scope == HOST:
        return localHostKey()
    name = suite.suite_name or suite.job_title
    return name, name


def _ownJobs():
    return os.environ.get(ENV_JOBS, '').split()


def acquire(suite, scope=HOST, timeout_sec=None, sleep=time.sleep):
    """
    Takes the lock for the job of the suite, and waits while another job has it. The job must exist on the server:
    ptSuite.start() creates it.

    Returns True when the job has the lock, None if the suite goes on without it (an old server, a server that does not
    answer, or the lock belongs to a job that this suite is a part of), and False if timeout_sec has passed
    """
    assert scope in SCOPES, "the scope of a lock must be one of: %s" % ', '.join(SCOPES)
    key, name = _target(suite, scope)
    url = "%s/%d/job/%s/lock" % (suite.pt_server.api_url, suite.project_id, suite.uuid)
    begin, failures, told = time.monotonic(), 0, None
    try:
        while True:
            try:
                response = requests.post(url, json={'scope': scope, 'key': key, 'name': name}, timeout=TIMEOUT_SEC)
                try:
                    answer = response.json()
                except ValueError:
                    answer = None
                if not isinstance(answer, dict):
                    answer = {}
                if response.status_code == HTTP_NOT_FOUND and 'message' not in answer:
                    logging.info("the perftracker server has no locks of runs, the %s is not locked" % scope)
                    return None
                response.raise_for_status()
                failures = 0
            except Exception as e:
                failures += 1
                if failures >= ATTEMPTS:
                    logging.warning("can't lock the %s %s in perftracker, the suite goes on without the lock: %s" %
                                    (scope, name, e))
                    return None
                sleep(POLL_SEC)
                continue
            if answer.get('acquired'):
                if str(suite.uuid) not in _ownJobs():
                    os.environ[ENV_JOBS] = ' '.join(_ownJobs() + [str(suite.uuid)])
                if told:
                    logging.info("got the lock of the %s %s after %d seconds" % (scope, name, time.monotonic() - begin))
                    # The time in the queue is not the time of the tests
                    suite.begin = datetime.datetime.now(suite.begin.tzinfo)
                return True
            if (answer.get('holder') or {}).get('job_uuid') in _ownJobs():
                logging.info("the %s %s is locked by a job that this suite is a part of, so it does not wait" %
                             (scope, name))
                return None
            message = answer.get('message') or "Waiting for the %s %s" % (scope, name)
            if message != told:
                logging.info(message[0].lower() + message[1:])
                told = message
            suite._setLockWait(message)
            if timeout_sec is not None and time.monotonic() - begin >= timeout_sec:
                release(suite)
                return False
            sleep(POLL_SEC)
    finally:
        suite._setLockWait(None)


def release(suite):
    """Releases all locks of the job. The end of the job does it too, so a suite rarely needs it"""
    try:
        url = "%s/%d/job/%s/lock" % (suite.pt_server.api_url, suite.project_id, suite.uuid)
        requests.delete(url, timeout=TIMEOUT_SEC)
    except Exception as e:
        logging.debug("can't release the locks of the job in perftracker: %s" % e)
