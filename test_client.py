#!/usr/bin/env python

"""Checks what ptSuite sends to a fake server: attached files, hosts, and long texts"""

import bz2
import json
import os
import platform
import subprocess
import tempfile
import threading
import unittest
import uuid
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from perftrackerlib.client import MAX_TEXT_LEN, ptHost, ptRuntimeException, ptSuite, ptTest, ptVM
from perftrackerlib.helpers.ptshell import Hw


class Handler(BaseHTTPRequestHandler):
    def _answer(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._answer(200, [{'id': 7, 'name': 'Test'}])

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        self.server.requests.append((self.path, self.headers['Content-Type'], body))
        self._answer(*self.server.answer)

    def log_message(self, *args):
        pass


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.requests, self.server.answer = [], (200, {'id': 5})
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.suite = self.new_suite()

    def new_suite(self, **kwargs):
        return ptSuite(**{'project_name': 'Test', 'heartbeat': False,
                          'pt_server_url': 'http://127.0.0.1:%d' % self.server.server_port, **kwargs})

    def file(self, name, text):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, name)
        with open(path, 'w') as f:
            f.write(text)
        return path

    def uploaded_files(self):
        """Returns [(path, the fields of the form)]"""
        ret = []
        for path, content_type, body in self.server.requests:
            form = BytesParser().parsebytes(b'Content-Type: ' + content_type.encode() + b'\r\n\r\n' + body)
            ret.append((path, {part.get_param('name', header='content-disposition'): part.get_payload(decode=True)
                               for part in form.get_payload()}))
        return ret

    # attachFile()

    def test_attach_file(self):
        artifact = self.suite.attachFile(self.file('server.log', 'line 1'), 'Log of the server')
        (path, form), = self.uploaded_files()
        self.assertEqual(path, '/api/v1.0/0/artifact/%s' % artifact.uuid)
        self.assertEqual(bz2.decompress(form['file']), b'line 1')
        self.assertEqual((form['filename'], form['description'], form['mime'], form['inline'], form['compression']),
                         (b'server.log', b'Log of the server', b'text/plain', b'True', b'True'))
        self.assertEqual(json.loads(form['linked_uuids']), [str(self.suite.uuid)])

    def test_attach_the_same_name_again(self):
        self.suite.attachFile(self.file('server.log', 'line 1'))
        self.suite.attachFile(self.file('server.log', 'line 1, line 2'))
        self.suite.attachFile(self.file('client.log', ''))
        files = self.uploaded_files()
        self.assertEqual(bz2.decompress(files[1][1]['file']), b'line 1, line 2')
        self.assertEqual(files[0][0], files[1][0])
        self.assertNotEqual(files[0][0], files[2][0])

    def test_attach_long_names(self):
        self.suite.attachFile(self.file('a.txt', ''), 'd' * 300, filename='f' * 200 + '.txt')
        (_, form), = self.uploaded_files()
        self.assertEqual((len(form['filename']), len(form['description'])), (128, 256))
        self.assertTrue(form['filename'].endswith(b'.txt'))

    def test_attach_error(self):
        self.server.answer = (400, {'message': 'no'})
        with self.assertRaises(ptRuntimeException):
            self.suite.attachFile(self.file('a.txt', ''))

    def test_attach_to_a_server_without_artifacts(self):
        self.server.answer = (501, {'message': 'not configured'})
        with self.assertLogs(level='WARNING') as logs:
            self.assertIsNone(self.suite.attachFile(self.file('a.txt', '')))
        self.assertIn('is not attached', logs.output[-1])

    def test_nothing_is_sent_without_a_job_on_the_server(self):
        for suite in (self.new_suite(save_to_file='-'), self.new_suite(project_name=None)):
            self.assertIsNone(suite.attachFile(self.file('a.txt', '')))
            self.assertIsNone(suite.registerHost(ptHost('s1')))
        self.assertEqual(self.server.requests, [])

    # Hosts

    def test_register_host(self):
        host = ptHost('s' * 70, hostname='s1.domain', hw_uuid='11111111-2222-11e8-85cb-8c85907924aa', version='Linux',
                      vendor='HP', cpus=8, cpu_info='c' * 70, ram_gb=16, disk_gb=500)
        self.assertEqual(self.suite.registerHost(host), 5)
        (path, _, body), = self.server.requests
        self.assertEqual(path, '/api/v1.0/7/hw_farm/')
        self.assertEqual(json.loads(body), {
            'hw_uuid': host.hw_uuid, 'name': 's' * 64, 'hostname': 's1.domain', 'os': 'Linux', 'vendor': 'HP',
            'cpus_count': 8, 'cpu_info': 'c' * 64, 'ram_gb': 16.0, 'storage_tb': 0.5})

    def test_register_host_never_breaks_the_suite(self):
        for answer in ((200, []), (200, {'data': []}), (400, {'message': 'no'}), (500, 'oops')):
            self.server.answer = answer
            with self.assertLogs(level='WARNING') as logs:
                self.assertIsNone(self.suite.registerHost(ptHost('s1')))
            self.assertIn('is not registered', logs.output[-1])
        offline = self.new_suite(pt_server_url='http://127.0.0.1:1')
        with self.assertLogs(level='WARNING'):
            self.assertIsNone(offline.registerHost(ptHost('s1')))

    def test_local_host(self):
        host = ptHost.local()
        uuid.UUID(host.hw_uuid)
        self.assertEqual(host.hw_uuid, ptHost.local().hw_uuid)
        self.assertTrue(host.name and host.hostname and host.version)
        self.assertTrue(host.cpus > 0 and host.ram_mb > 0 and host.disk_gb > 0)
        self.assertIsNone(host.serial_num)

    def test_local_host_arguments_are_stronger(self):
        host = ptHost.local('My host', cpus=1, ram_gb=2, params='turbo off')
        self.assertEqual((host.name, host.cpus, host.ram_mb, host.params), ('My host', 1, 2048, 'turbo off'))

    def test_scan_of_apple_silicon(self):
        profile = """
      Model Identifier: Mac17,8
      Chip: Apple M5 Pro
      Total Number of Cores: 18 (6 Super and 12 Performance)
      Memory: 64 GB
      Hardware UUID: 11111111-2222-3333-4444-555555555555"""
        shell = mock.Mock()
        shell.execute.return_value = (0, profile, '')
        shell.execute_fetch_one.return_value = 18
        with mock.patch('perftrackerlib.helpers.ptshell.ptShell', mock.Mock):
            hw = Hw(shell, mock.Mock(family='Darwin'))
        self.assertEqual((hw.cpu_info, hw.cpu_topology, hw.ram_kb), ('Apple M5 Pro', '1S x 18C x 1T', 64 * 2 ** 20))
        self.assertEqual(hw.machine_id, '11111111-2222-3333-4444-555555555555')

    def local_docker(self, info, **kwargs):
        host = ptHost('mac', hw_uuid='11111111-2222-11e8-85cb-8c85907924aa', cpu_info='Apple M5')
        done = subprocess.CompletedProcess([], 0, stdout=info if isinstance(info, bytes) else json.dumps(info).encode())
        with mock.patch('subprocess.run', return_value=done):
            return ptVM.localDocker(host, **kwargs)

    def test_docker_vm(self):
        info = {'Name': 'colima', 'OperatingSystem': 'Ubuntu 24.04', 'NCPU': 8, 'MemTotal': 16 * 2 ** 30}
        vm = self.local_docker(info, params='batch=10')
        self.assertEqual((vm.name, vm.node_type, vm.version, vm.cpus, vm.ram_mb, vm.cpu_info, vm.params),
                         ('colima on mac', 'Docker VM', 'Ubuntu 24.04', 8, 16384, 'Apple M5', 'batch=10'))
        self.assertEqual(vm.hw_uuid, '11111111-2222-11e8-85cb-8c85907924aa')
        vm = self.local_docker(info, name='My VM', ram_gb=1)
        self.assertEqual((vm.name, vm.ram_mb), ('My VM', 1024))

    def test_docker_without_a_vm(self):
        for info in ({'Name': platform.node(), 'NCPU': 8}, {'Name': '', 'ServerErrors': ['no daemon']}, b''):
            self.assertIsNone(self.local_docker(info))
        with mock.patch('subprocess.run', side_effect=FileNotFoundError):
            self.assertIsNone(ptVM.localDocker(ptHost('mac')))

    # upload(must_succeed=False)

    def test_upload_while_the_server_is_down(self):
        self.suite.upload()
        self.server.answer = (502, 'oops')
        with self.assertLogs(level='WARNING') as logs:
            self.assertFalse(self.suite.upload(must_succeed=False))
        self.assertIn('are not uploaded', logs.output[-1])
        with self.assertRaises(ptRuntimeException):
            self.suite.upload()
        self.server.answer = (200, 'OK')
        self.assertTrue(self.suite.upload(must_succeed=False))
        self.assertFalse(self.new_suite(pt_server_url='http://127.0.0.1:1').upload(must_succeed=False))

    # Long texts

    def test_long_texts(self):
        suite = self.new_suite(cmdline='j' * 2000)
        test = ptTest('t' * 1100, cmdline='c' * 2000, description='d' * 2000)
        suite.addTest(test)
        job = json.loads(suite.toJson())
        sent = job['tests'][0]
        self.assertEqual([len(job['cmdline']), len(sent['cmdline']), len(sent['description'])], [MAX_TEXT_LEN] * 3)
        self.assertEqual(len(sent['tag']), 1100)  # a cut tag could be equal to another one
        self.assertEqual(len(test.cmdline), 2000)  # execute() needs all of it


if __name__ == '__main__':
    unittest.main()
