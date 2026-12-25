#!/usr/bin/env python

"""Sends samples to VictoriaMetrics, and reads them back."""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import json
import logging
import math

import requests

TIMEOUT_SEC = 10
QUERY_TIMEOUT_SEC = 20


class ptVictoriaMetrics:
    def __init__(self, url, labels=None):
        """
        url    - 'http://localhost:8428'
        labels - are added to every sample that this object sends: {'run': '5cc0b364'}
        """
        self.url = url.rstrip('/')
        self.labels = labels or {}
        self._session = requests.Session()

    def line(self, metric, value, labels=None, at=None):
        """One sample in the text format of Prometheus. at - datetime, by default VictoriaMetrics takes its own time"""
        all_labels = dict(self.labels)
        all_labels.update(labels or {})
        # The escapes of json are the same, except the ones of non-ASCII characters
        text = ','.join('%s=%s' % (name, json.dumps(str(label), ensure_ascii=False))
                        for name, label in all_labels.items())
        return '%s{%s} %s%s\n' % (metric, text, value, '' if at is None else ' %d' % (at.timestamp() * 1000))

    def load(self, lines, timeout=TIMEOUT_SEC):
        """Sends the lines from line(). Raises requests.RequestException"""
        self._session.post(self.url + '/api/v1/import/prometheus', data=lines.encode('utf-8'),
                           timeout=timeout).raise_for_status()

    def send(self, metric, value, labels=None, at=None):
        """Sends one sample. A failure is only a warning: the test is more important than its charts"""
        self.trySend(self.line(metric, value, labels, at))

    def trySend(self, lines):
        """The same as load(), but a failure is only a warning. Returns False then"""
        try:
            self.load(lines)
            return True
        except requests.exceptions.RequestException as e:
            logging.warning("some samples are missing in VictoriaMetrics: %s" % e)
            return False

    def query(self, expression, at):
        """
        The value of a MetricsQL expression at this time (datetime), None if there is none. If the expression gives
        several series, then it is the value of the first one. Can be called from many threads.
        Raises requests.RequestException
        """
        response = requests.get(self.url + '/api/v1/query', timeout=QUERY_TIMEOUT_SEC, params={
            'query': expression, 'time': '%.3f' % at.timestamp(),
            # The newest samples are hidden for 30 seconds without these two
            'latency_offset': '1ms', 'nocache': '1',
        })
        response.raise_for_status()
        result = response.json()['data']['result']
        value = float(result[0]['value'][1]) if result else math.nan
        return value if math.isfinite(value) else None
