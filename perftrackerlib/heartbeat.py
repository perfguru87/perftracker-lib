#!/usr/bin/env python

"""
Reports to the perftracker server that a job is running, its progress, and how it has ended.

- a background thread sends a heartbeat every 5 seconds, even if there are no new results
- the same thread sends new results, see live_results.py
- and what the process prints to its stdout and stderr, see output.py
- an unhandled exception ends the job as 'ABORTED'
- Ctrl+C, SIGTERM and SIGHUP end the job as 'CANCELLED'. If the suite handles the signal and starts another test
  (ptTest.execute() or ptSuite.setCurrentTest()), then it goes on, and the signal is forgotten
- a normal exit of the process, or ptSuite.complete(), ends the job as 'COMPLETED', or as 'ABORTED' if the suite has not
  uploaded any results

SIGKILL and a power loss can't be reported, the server shows such a job as stale in 15 seconds.

A failure to report never breaks the suite.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import atexit
import contextlib
import logging
import os
import signal
import sys
import threading
import time
import uuid
import weakref

import requests

from .live_results import ptLiveResults
from .output import ptOutput

INTERVAL_SEC = 5
# After a new result wait for more, a suite often adds several tests at once
RESULTS_DELAY_SEC = 0.5
# A lost heartbeat must not delay the next one, the server waits for 15 seconds only
TIMEOUT_SEC = 4
# Delays the exit of the suite if the server is down
FINAL_TIMEOUT_SEC = 3
# The requests with the output of the process in a row, the rest waits for the next turn
OUTPUT_REQUESTS = 4
FINAL_OUTPUT_REQUESTS = 40

RUNNING = 'RUNNING'
# The suite waits for the lock of its host or of its suite, see lock.py
WAITING = 'WAITING'
COMPLETED = 'COMPLETED'
ABORTED = 'ABORTED'
CANCELLED = 'CANCELLED'

HTTP_NOT_FOUND = 404

# Does not keep the suites alive: ptSuite uploads its logs when it is deleted
_heartbeats = weakref.WeakSet()
_hooks_installed = False
_signals_hooked = False
# Why this process is going to exit: (status, message), None if the suite just ends
_exit_reason = None
# The tests that run now inside executing(), the latest one last
_executing = []


@contextlib.contextmanager
def executing(test):
    """
    The test runs while the block works, the heartbeats tell the server about it.

    test - the 'current_test' of the heartbeat, None if there is nothing to tell
    """
    testStarts()
    if not test:
        yield
        return
    _executing.append(test)
    _wake_status_all()
    try:
        yield
    finally:
        _executing.remove(test)
        _wake_status_all()


def executingTest():
    """Returns the latest of the tests that run inside executing(), None if there are none"""
    return next(reversed(_executing), None)


def testStarts():
    """The suite starts a test, so a signal that it has got before has not stopped it"""
    global _exit_reason
    if _exit_reason and _exit_reason[0] == CANCELLED:
        _exit_reason = None


def _wake_status_all():
    for heartbeat in list(_heartbeats):
        heartbeat.wakeStatus()


class ptHeartbeat:
    def __init__(self, suite):
        self._suite = weakref.ref(suite)
        self._session = str(uuid.uuid4())
        self._pid = os.getpid()
        self.results = ptLiveResults()
        self._stopped = threading.Event()
        self._new_results = threading.Event()
        self._status_changed = False
        self._results_new = False
        self._output_new = False
        self.output = None  # ptOutput while the output of the process is caught
        self._finished = False
        self._warned = False

    def start(self):
        _install_hooks()
        _heartbeats.add(self)
        # In this thread, so the job exists when the suite goes on
        suite = self._suite()
        self._send(suite, RUNNING)
        if not self._stopped.is_set():
            if suite._live_output:
                output = ptOutput()
                output.on_output = self._wakeOutput
                if output.start():
                    self.output = output
            threading.Thread(target=self._work, name="pt-heartbeat", daemon=True).start()

    def wake(self):
        """The suite has new results"""
        self._results_new = True
        self._new_results.set()

    def _wakeOutput(self):
        """The process has printed something"""
        self._output_new = True
        self._new_results.set()

    def wakeStatus(self):
        """The status of the suite has changed, don't wait for the next heartbeat"""
        self._status_changed = True
        self.wake()

    def finish(self, status=None, message='', suite=None):
        """
        Sends the final status. By default it depends on how the process ends
        suite - needed in the destructor of the suite, the weak reference is already dead there
        """
        suite = suite or self._suite()
        # A forked child has a copy of this object, but the job belongs to its parent
        if suite is None or self._finished or os.getpid() != self._pid:
            return
        self._finished = True
        if self._stopped.is_set():
            return  # the server doesn't support heartbeats
        self._stopped.set()
        self.wake()
        # What the suite has not uploaded, e.g. because of an exception
        self.results.send(suite, FINAL_TIMEOUT_SEC, wait=1)
        if self.output:
            # The process prints as before from here. The traceback of an exception is already printed
            self.output.stop()
            self._send_output(suite, FINAL_TIMEOUT_SEC, FINAL_OUTPUT_REQUESTS)
        if status is None:
            if _exit_reason:
                status, message = _exit_reason
            elif suite._uploaded:
                status = COMPLETED
            else:
                status, message = ABORTED, 'the suite has exited without results'
        # The thread can be sending a heartbeat now. It is not a problem: the server ignores it after the final status
        self._send(suite, status, message, FINAL_TIMEOUT_SEC)

    def _work(self):
        due = time.monotonic()
        while True:
            # Skip what is missed, e.g. while the computer was sleeping
            due = max(due + INTERVAL_SEC, time.monotonic())
            while self._new_results.wait(max(0, due - time.monotonic())):
                if self._stopped.wait(min(RESULTS_DELAY_SEC, max(0, due - time.monotonic()))):
                    return
                self._new_results.clear()
                if self._status_changed:
                    self._status_changed = False
                    suite = self._suite()
                    if suite is None:
                        return
                    self._send_alive(suite)
                    del suite  # do not keep it alive
                    if self._stopped.is_set():
                        return
                if self._output_new:
                    self._output_new = False
                    if not self._send_output():
                        return
                if self._results_new:
                    self._results_new = False
                    if not self._send_results():
                        return
                if time.monotonic() >= due:
                    break
            if self._stopped.is_set():
                return
            suite = self._suite()
            if suite is None:
                return
            self._send_alive(suite)
            del suite  # do not keep it alive until the next heartbeat
            # Also finds the tests that have changed without addTest()
            if self._stopped.is_set() or not self._send_results() or not self._send_output():
                return

    def _send_results(self):
        """Returns False if the suite is deleted"""
        suite = self._suite()
        if suite is None:
            return False
        if self.results.send(suite, TIMEOUT_SEC):
            self.wake()
        return True

    def _send_output(self, suite=None, timeout=TIMEOUT_SEC, requests_max=OUTPUT_REQUESTS):
        """Sends what the process has printed. Returns False if the suite is deleted"""
        output = self.output
        if output is None:
            return True
        suite = suite or self._suite()
        if suite is None:
            return False
        try:
            for _ in range(requests_max):
                first, chunks = output.take()
                if not chunks:
                    return True
                response = requests.post(suite._outputUrl(), json={'first': first, 'chunks': chunks}, timeout=timeout)
                try:
                    answer = response.json()
                except ValueError:
                    answer = None
                if not isinstance(answer, dict):
                    answer = {}
                if response.status_code == HTTP_NOT_FOUND and 'message' not in answer:
                    # Not "the job is not found": the server is older than this feature
                    self._drop_output()
                    return True
                response.raise_for_status()
                more = output.sent(int(answer.get('next', first + len(chunks))))
                if answer.get('full'):
                    self._drop_output()
                    return True
                if not more:
                    return True
            self._output_new = True  # the rest goes in the next turn, the heartbeats must not wait
            self._new_results.set()
        except Exception:
            pass  # the chunks stay, and go with the next heartbeat. A warning here would be a part of the output
        return True

    def _drop_output(self):
        output, self.output = self.output, None
        if output:
            output.stop()

    def _send_alive(self, suite):
        """The job runs, or it waits for a lock and tells for which one"""
        waits = suite._lock_wait
        self._send(suite, WAITING if waits else RUNNING, waits or '')

    @property
    def supported(self):
        """False if the server has no heartbeats, or the job has ended"""
        return not self._stopped.is_set()

    def _send(self, suite, status, message='', timeout=TIMEOUT_SEC):
        try:
            url, data = suite._heartbeatRequest()
            data.update({'session': self._session, 'status': status, 'status_msg': message})
            response = requests.post(url, json=data, timeout=timeout)
            if response.status_code == HTTP_NOT_FOUND:
                logging.info("the perftracker server doesn't support heartbeats, the job status will not be reported")
                self._stopped.set()
                return
            response.raise_for_status()
            self._warned = False
        except Exception as e:
            if not self._warned:
                logging.warning("can't report the job status to perftracker: %s" % str(e))
            self._warned = True


def _finish_all():
    for heartbeat in list(_heartbeats):
        heartbeat.finish()


def _install_hooks():
    global _hooks_installed, _signals_hooked
    if not _hooks_installed:
        _hooks_installed = True
        atexit.register(_finish_all)
        _hook_exceptions()
    # Python allows to set the signal handlers in the main thread only. If the first suite starts in another one,
    # then the next start in the main thread sets them
    if not _signals_hooked and threading.current_thread() is threading.main_thread():
        _signals_hooked = True
        for name in ('SIGINT', 'SIGTERM', 'SIGHUP'):
            if hasattr(signal, name):
                _hook_signal(getattr(signal, name))


def _hook_exceptions():
    previous = sys.excepthook

    def _excepthook(exc_type, exc, traceback):
        global _exit_reason
        if _exit_reason is None:
            if issubclass(exc_type, KeyboardInterrupt):
                _exit_reason = (CANCELLED, 'KeyboardInterrupt')
            else:
                # Without the text of the exception, it can have secrets, e.g. a password in a URL
                _exit_reason = (ABORTED, exc_type.__name__)
        previous(exc_type, exc, traceback)

    sys.excepthook = _excepthook


def _hook_signal(signum):
    previous = signal.getsignal(signum)
    # SIG_IGN: e.g. the suite is started with nohup. None: the handler is not from Python
    if previous in (signal.SIG_IGN, None):
        return

    def _handler(num, frame):
        global _exit_reason
        _exit_reason = (CANCELLED, signal.Signals(num).name)
        if callable(previous):
            # The suite, or Python in case of Ctrl+C, decides what to do. If it exits, then the job is cancelled
            previous(num, frame)
            return
        _finish_all()
        # Die of the signal, as without this handler
        signal.signal(num, signal.SIG_DFL)
        os.kill(os.getpid(), num)

    signal.signal(signum, _handler)
