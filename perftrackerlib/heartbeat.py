#!/usr/bin/env python

"""
Reports to the perftracker server that a job is running, its progress, and how it has ended.

- a background thread sends a heartbeat every 5 seconds, even if there are no new results
- the same thread sends new results, see live_results.py
- and what the process prints to its stdout and stderr, see output.py
- an unhandled exception ends the job as 'ABORTED'
- Ctrl+C, SIGTERM and SIGHUP end the job as 'CANCELLED'. If the suite handles the signal and starts another test
  (ptTest.execute() or ptSuite.setCurrentTest()), then it goes on, and the signal is forgotten
- a user can stop the job in PerfTracker: the answer to a heartbeat says it, and the process ends, see _stop_process()
- a normal exit of the process, or ptSuite.complete(), ends the job as 'COMPLETED', or as 'ABORTED' if the suite has not
  uploaded any results

SIGKILL and a power loss can't be reported, the server shows such a job as stale in 15 seconds.

A failure to report never breaks the suite.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import _thread
import atexit
import contextlib
import glob
import logging
import os
import signal
import subprocess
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
# The suite that a user stops in PerfTracker has this time to clean up, then the process is ended by force
STOP_GRACE_SEC = 60
STOP_EXIT_CODE = 130  # the same as after Ctrl+C in a shell
# While the job is paused, the library asks the server this often if it can go on
PAUSE_POLL_SEC = 3
# The requests with the output of the process in a row, the rest waits for the next turn
OUTPUT_REQUESTS = 4
FINAL_OUTPUT_REQUESTS = 40

RUNNING = 'RUNNING'
# The suite waits for the lock of its host or of its suite, see lock.py
WAITING = 'WAITING'
# A user has paused the job in PerfTracker, the suite waits before its next test
PAUSED = 'PAUSED'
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
# A user has stopped a job of this process in PerfTracker. It can't be undone, unlike a signal
_is_stopping = False
# The threads that wait in waitIfPaused(), when the first of them began to wait, and the time of the previous pauses
_paused_threads = set()
_paused_since = None
_paused_sec = 0
# Not empty after the suite was interrupted with SIGTERM because of the stop
_exit_interrupted = []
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
    if _exit_reason and _exit_reason[0] == CANCELLED and not _is_stopping:
        _exit_reason = None


def testMayStart():
    """Like waitIfPaused(), but does nothing inside of a test of setCurrentTest(): a pause there spoils its results"""
    suites = [heartbeat._suite() for heartbeat in list(_heartbeats)]
    if not any(suite is not None and suite._current_test for suite in suites):
        waitIfPaused()


def waitIfPaused():
    """
    If a user has paused a job of this process in PerfTracker, waits until it is resumed.

    The heartbeats go on in their thread, and their answers tell when it is resumed. Ctrl+C and the stop work here too
    """
    global _paused_since, _paused_sec
    reason = _pause_reason()
    if not reason:
        return
    logging.info("%s: the suite waits before the next test" % reason)
    begin = time.monotonic()
    if not _paused_threads:
        _paused_since = begin
    _paused_threads.add(threading.get_ident())
    _wake_status_all()
    try:
        while _pause_reason() and not _is_stopping:
            time.sleep(0.2)
    finally:
        _paused_threads.discard(threading.get_ident())
        if not _paused_threads and _paused_since is not None:
            paused, _paused_since = time.monotonic() - _paused_since, None
            _paused_sec += paused
            for heartbeat in list(_heartbeats):
                suite = heartbeat._suite()
                if suite is not None:
                    suite._skipPause(paused)
        _wake_status_all()
    logging.info("the job is resumed after %d seconds" % (time.monotonic() - begin))


def pausedSec():
    """For how long the jobs of this process were paused"""
    since = _paused_since
    return _paused_sec + (time.monotonic() - since if since is not None else 0)


def _pause_reason():
    # A forked child has copies of the heartbeats, and nobody would resume them
    return next((h._pause for h in list(_heartbeats) if h._pause and not h._finished and h._pid == os.getpid()), None)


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
        self._pause = None  # the reason if a user has paused the job

    def start(self):
        _install_hooks()
        _heartbeats.add(self)
        # In this thread, so the job exists when the suite goes on
        suite = self._suite()
        self._send(suite, RUNNING)
        if not self._stopped.is_set():
            if suite._live_output:
                output = ptOutput(redact=suite.redact)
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
            interval = min(INTERVAL_SEC, PAUSE_POLL_SEC) if self._pause else INTERVAL_SEC
            due = max(due + interval, time.monotonic())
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
        """The job runs, waits for a lock and tells for which one, or is paused and tells by whom"""
        waits, pause = suite._lock_wait, self._pause
        if waits:
            self._send(suite, WAITING, waits)
        elif pause and _paused_threads:
            self._send(suite, PAUSED, pause)
        else:
            self._send(suite, RUNNING)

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
                self._pause = None
                return
            response.raise_for_status()
            self._warned = False
            stop = self._get_request(response, 'stop', 'Stopped')
            # After a failed heartbeat the job stays as it was: paused or not
            self._pause = None if stop else self._get_request(response, 'pause', 'Paused')
        except Exception as e:
            if not self._warned:
                logging.warning("can't report the job status to perftracker: %s" % str(e))
            self._warned = True
            return
        if stop and not self._stopped.is_set():
            _stop_process(self, stop)

    @staticmethod
    def _get_request(response, key, done):
        """Returns the reason if a user has stopped or paused the job in PerfTracker, or None"""
        try:
            request = response.json().get(key)
        except (ValueError, AttributeError):
            return None
        if not request:
            return None
        by = request.get('by') if isinstance(request, dict) else None
        return '%s by %s in PerfTracker' % (done, by) if by else '%s in PerfTracker' % done


def _finish_all():
    for heartbeat in list(_heartbeats):
        heartbeat.finish()


def _stop_process(heartbeat, reason):
    """
    Ends this process, because a user has stopped its job in PerfTracker.

    The main thread gets KeyboardInterrupt as after Ctrl+C, so the suite can clean up: stop its containers, remove its
    files. If the process is still there after STOP_GRACE_SEC, then it is ended by force
    """
    global _is_stopping, _exit_reason
    if _is_stopping:
        return  # the server repeats it in every answer
    _is_stopping = True
    _exit_reason = (CANCELLED, reason)
    logging.warning("%s: the suite ends" % reason)
    children = [pid for pid, group in _get_children() if group == os.getpgrp()] if hasattr(os, 'getpgrp') else []
    threading.Thread(target=_force_end, args=(heartbeat,), name="pt-stop", daemon=True).start()
    _interrupt(children)


def _interrupt(children):
    if not hasattr(signal, 'pthread_kill'):
        _thread.interrupt_main()
        return
    # A signal to the main thread, and not to the process: it also ends a sleep, or a wait for another process, there.
    # A shell starts its background jobs with SIGINT ignored, SIGTERM does the same there, see _hook_signal()
    signum = signal.SIGINT
    if signal.getsignal(signum) in (signal.SIG_IGN, None):
        signum = signal.SIGTERM
        if not _signals_hooked or signal.getsignal(signum) in (signal.SIG_IGN, None):
            return  # only the end by force is left
    # The commands that the suite runs get it too, as after Ctrl+C in a terminal: the load must not outlive the job
    _kill(children, signum)
    signal.pthread_kill(threading.main_thread().ident, signum)


def _get_children():
    """Returns [(pid, process group)] of all processes that this process has started, and of their children"""
    try:
        out = subprocess.run(['ps', '-A', '-o', 'pid=,ppid=,pgid='], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=5).stdout
        rows = [[int(n) for n in line.split()] for line in out.splitlines()]
    except (OSError, ValueError, subprocess.SubprocessError):
        rows = _read_proc()  # a small container has no ps
    found, parents = [], {os.getpid()}
    while parents:
        level = [(pid, group) for pid, parent, group in rows if parent in parents]
        found += level
        parents = {pid for pid, _ in level}
    return found


def _read_proc():
    rows = []
    for path in glob.glob('/proc/[0-9]*/stat'):
        try:
            with open(path, errors='replace') as f:
                # pid (name) state ppid pgrp ..., the name can have spaces and brackets
                pid, rest = f.read().split(' ', 1)
            _, parent, group = rest.rsplit(')', 1)[1].split()[:3]
            rows.append([int(pid), int(parent), int(group)])
        except (OSError, ValueError):
            pass  # it has just ended
    return rows


def _kill(pids, signum):
    for pid in pids:
        try:
            os.kill(pid, signum)
        except OSError:
            pass  # it has already ended, or it is of another user


def _force_end(heartbeat):
    time.sleep(STOP_GRACE_SEC)
    # A process that goes on with other work after the end of this job is not touched
    if heartbeat._finished:
        return
    logging.error("the suite has not ended in %s seconds after the stop, it is ended by force" % STOP_GRACE_SEC)
    try:
        if hasattr(signal, 'SIGKILL'):
            children = [pid for pid, _ in _get_children()]
            _kill(children, signal.SIGTERM)
            time.sleep(2)
            _kill(children, signal.SIGKILL)
        _finish_all()
    finally:
        os._exit(STOP_EXIT_CODE)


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
        if not _is_stopping:
            _exit_reason = (CANCELLED, signal.Signals(num).name)
        if callable(previous):
            # The suite, or Python in case of Ctrl+C, decides what to do. If it exits, then the job is cancelled
            previous(num, frame)
            return
        if _is_stopping and not _exit_interrupted:
            _exit_interrupted.append(True)
            raise KeyboardInterrupt  # see _interrupt(). The next signal ends the process at once
        _finish_all()
        # Die of the signal, as without this handler
        signal.signal(num, signal.SIG_DFL)
        os.kill(os.getpid(), num)

    signal.signal(signum, _handler)
