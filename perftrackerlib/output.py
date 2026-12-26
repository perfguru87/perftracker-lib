#!/usr/bin/env python

"""
Catches everything that the process of a suite prints to its stdout and stderr, so that the perftracker server shows it
on the page of the job while the job runs.

It works on the level of the file descriptors 1 and 2, so it catches the output of Python, of the C libraries, and of
the child processes that the suite starts, e.g. docker or a load tool. The output still goes where it went before: to
the terminal, a file or a pipe. If it went to a terminal, then the programs still see a terminal, and keep their colors
and progress bars.

ptHeartbeat sends the new output together with its heartbeats, see heartbeat.py. A failure to catch or to send the
output never breaks the suite.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import codecs
import datetime
import os
import select
import sys
import threading

STREAMS = {1: 'stdout', 2: 'stderr'}
# The next piece of a stream goes to the same chunk while it is smaller than this
CHUNK_CHARS = 8 * 1024
# One request has not more than this, see take()
REQUEST_CHARS = 512 * 1024
REQUEST_CHUNKS = 500
# If the server does not answer for a long time, then the oldest output is dropped
MAX_KEPT_CHARS = 16 * 1024 * 1024
READ_BYTES = 64 * 1024
POLL_SEC = 0.2

# Only one capture in a process: the descriptors are the same for all suites
_active = None


class ptOutput:
    """
    output = ptOutput()
    if output.start():
        ...
        first, chunks = output.take()   # [{'stream': 'stdout', 'time': '...', 'text': '...'}]
        output.sent(first + len(chunks))
        ...
        output.stop()
    """

    def __init__(self, redact=None):
        """redact - a ptRedact: the chunks have no full paths of this computer, the terminal still has them"""
        self._redact = redact
        self._streams = {}      # {descriptor of the stream: ptRedactStream}
        self._pid = os.getpid()
        self._lock = threading.Lock()
        self._chunks = []       # not sent yet
        self._first = 0         # number of self._chunks[0]
        self._taken = 0         # the chunks below this number are in a request, they must not change
        self._kept = 0          # characters in self._chunks
        self._saved = {}        # {descriptor: its copy before the capture}
        self._readers = {}      # {descriptor that is read: (descriptor of the stream, decoder)}
        self._thread = None
        self._stop = threading.Event()
        self.on_output = None   # is called from the reader thread when there is something new

    def start(self):
        """Returns False if the output is not caught: another capture works, or the system does not allow it"""
        global _active
        if _active is not None or self._saved:
            return False
        try:
            for stream in (sys.stdout, sys.stderr):
                if stream is not None:
                    stream.flush()
            for fd in STREAMS:
                self._redirect(fd)
        except (OSError, ValueError, AttributeError):
            self._restore()
            return False
        _active = self
        self._thread = threading.Thread(target=self._work, name="pt-output", daemon=True)
        self._thread.start()
        return True

    def _redirect(self, fd):
        saved = os.dup(fd)
        self._saved[fd] = saved
        read = write = None
        if os.isatty(saved):
            try:
                read, write = self._terminal(saved)
            except Exception:
                read = write = None
        if read is None:
            read, write = os.pipe()
        os.set_inheritable(read, False)
        os.set_inheritable(saved, False)
        os.dup2(write, fd)  # the copy is inherited by the child processes, as the descriptor was
        os.close(write)
        self._readers[read] = (fd, codecs.getincrementaldecoder('utf-8')('replace'))

    @staticmethod
    def _terminal(saved):
        """A pseudo terminal of the same size, so the programs print as they do to the real one"""
        import fcntl
        import pty
        import termios
        read, write = pty.openpty()
        try:
            fcntl.ioctl(write, termios.TIOCSWINSZ, fcntl.ioctl(saved, termios.TIOCGWINSZ, b'\0' * 8))
            # The real terminal turns "\n" into "\r\n" on its own, twice would be wrong
            attrs = termios.tcgetattr(write)
            attrs[1] &= ~termios.OPOST
            termios.tcsetattr(write, termios.TCSANOW, attrs)
        except Exception:
            os.close(read)
            os.close(write)
            raise
        return read, write

    def _work(self):
        while True:
            stopping = self._stop.is_set()
            try:
                ready = select.select(list(self._readers), [], [], 0 if stopping else POLL_SEC)[0]
            except (OSError, ValueError):
                return
            if not ready:
                # Nothing more comes now, so the kept end of the output is not the beginning of a path
                for fd, stream in list(self._streams.items()):
                    self._add(STREAMS[fd], stream.flush())
            for read in ready:
                try:
                    data = os.read(read, READ_BYTES)
                except OSError:
                    data = b''
                if not data:
                    # All copies of the descriptor are closed. It can't happen before stop(), but must not spin
                    self._readers.pop(read, None)
                    continue
                fd, decoder = self._readers[read]
                self._pass(self._saved[fd], data)
                self._add(STREAMS[fd], self._clean(fd, decoder.decode(data)))
            if stopping and not ready or not self._readers:
                return

    def _clean(self, fd, text):
        if not self._redact:
            return text
        if fd not in self._streams:
            self._streams[fd] = self._redact.stream()
        return self._streams[fd].feed(text)

    @staticmethod
    def _pass(fd, data):
        """To where the output went before the capture"""
        try:
            while data:
                data = data[os.write(fd, data):]
        except OSError:
            pass  # e.g. the terminal is closed, the suite must go on as it would without the capture

    def _add(self, stream, text):
        if not text:
            return
        with self._lock:
            last = self._chunks[-1] if self._chunks else None
            number = self._first + len(self._chunks) - 1
            if last and last['stream'] == stream and number >= self._taken and len(last['text']) < CHUNK_CHARS:
                last['text'] += text
            else:
                now = datetime.datetime.now(datetime.timezone.utc).isoformat()
                self._chunks.append({'stream': stream, 'time': now, 'text': text})
            self._kept += len(text)
            while self._kept > MAX_KEPT_CHARS and len(self._chunks) > 1:
                self._kept -= len(self._chunks.pop(0)['text'])
                self._first += 1
        if self.on_output:
            self.on_output()

    def take(self):
        """Returns (number of the first chunk, chunks) for one request. Call sent() when the server has got them"""
        with self._lock:
            chunks, chars = [], 0
            for chunk in self._chunks[:REQUEST_CHUNKS]:
                if chunks and chars + len(chunk['text']) > REQUEST_CHARS:
                    break
                chunks.append(dict(chunk))
                chars += len(chunk['text'])
            self._taken = max(self._taken, self._first + len(chunks))
            return self._first, chunks

    def sent(self, next_number):
        """The server has the chunks below this number. Returns True if there is more to send"""
        with self._lock:
            count = max(0, min(next_number - self._first, len(self._chunks)))
            self._kept -= sum(len(chunk['text']) for chunk in self._chunks[:count])
            del self._chunks[:count]
            self._first += count
            if not self._chunks:
                self._first = max(self._first, next_number)
            return bool(self._chunks)

    def stop(self):
        """Gives the descriptors back, and reads what is still on the way. take() works after it"""
        global _active
        if not self._saved or os.getpid() != self._pid:
            return
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
        saved = dict(self._saved)
        for fd, copy in saved.items():
            try:
                os.dup2(copy, fd)
            except OSError:
                pass
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(5)
        self._restore()
        if _active is self:
            _active = None

    def _restore(self):
        for fd, copy in self._saved.items():
            try:
                os.dup2(copy, fd)
                os.close(copy)
            except OSError:
                pass
        for read in self._readers:
            try:
                os.close(read)
            except OSError:
                pass
        self._saved, self._readers = {}, {}
