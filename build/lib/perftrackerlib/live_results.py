#!/usr/bin/env python

"""
Sends new and changed tests to the perftracker server while the suite is running, so it needs no upload() after
every test.

ptHeartbeat calls it from its thread, soon after ptSuite.addTest() and together with every heartbeat. Only
ptSuite.upload() sends the whole job: its attributes, links and nodes. It also removes the tests that the suite doesn't
have.

A failure to send never breaks the suite, the results stay in the memory until upload().
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import json
import logging
import os
import threading

import requests

# A request must not delay the next heartbeat for long, so many tests are sent in parts
BATCH_SIZE = 100


class ptLiveResults:
    def __init__(self):
        self._pid = os.getpid()
        # Not reentrant on purpose: a signal handler can interrupt upload() in the same thread
        self._lock = threading.Lock()
        self._sent = {}  # {test uuid: its json on the server}
        self._refused = False
        self._warned = False

    def upload(self, suite, post):
        """
        Calls post(), which uploads the whole suite. Nothing else is sent at this time, otherwise the server could
        remove a test that is newer than the upload
        """
        if os.getpid() != self._pid:
            return post()  # a forked child, the lock can be locked there forever
        with self._lock:
            sent = dict(self._encode(suite))
            response = post()
            if response.ok:
                self._sent = sent
                self._refused = False
            return response

    def send(self, suite, timeout, wait=0):
        """
        Sends what has changed. Returns True if there is more to send
        wait - how long to wait (sec) for another request
        """
        if self._refused or not suite._canSendLiveResults():
            return False
        if not (self._lock.acquire(timeout=wait) if wait else self._lock.acquire(blocking=False)):
            return False  # upload() sends everything
        try:
            changed = [(u, data) for u, data in self._encode(suite) if self._sent.get(u) != data]
            batch = changed[:BATCH_SIZE]
            if batch:
                self._patch(suite, batch, timeout)
                self._sent.update(batch)
            self._warned = False
            return len(changed) > len(batch) and not self._refused
        except Exception as e:
            # E.g. the server is down, or the suite is changing a test right now. The next call tries again
            if not self._warned:
                logging.warning("can't send new results to perftracker, will try again: %s" % str(e))
            self._warned = True
            return False
        finally:
            self._lock.release()

    def _patch(self, suite, batch, timeout):
        url = "%s/%d/job/%s" % (suite.pt_server.api_url, suite.project_id, suite.uuid)
        body = '{"tests": [%s]}' % ", ".join(data for _, data in batch)
        response = requests.patch(url, data=body.encode('utf-8'), headers={'Content-Type': 'application/json'},
                                  timeout=timeout)
        if 400 <= response.status_code < 500 or response.status_code == 501:
            # The same request would fail again
            self._refused = True
            if response.status_code in (404, 405, 501):
                logging.info("the perftracker server doesn't accept single results, they will be sent by upload()")
            else:
                logging.warning("perftracker has refused new results, they will be sent by upload(): %s" %
                                response.text)
            return
        response.raise_for_status()

    @staticmethod
    def _encode(suite):
        """Yields (uuid, json) of the tests that have results"""
        for test in list(suite.tests):
            # initFromJson() creates dicts, and the server needs scores of all tests but the failed ones
            if getattr(test, 'scores', None) or getattr(test, 'status', None) == 'FAILED':
                yield str(test.uuid), suite._encodeTest(test)
