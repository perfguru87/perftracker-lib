#!/usr/bin/env python

"""Checks what ptSuite sends to a fake server: attached files, hosts, and long texts, and how it loads a job"""

import bz2
import datetime
import json
import os
import platform
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs

from perftrackerlib.client import MAX_TEXT_LEN, ptArtifact, ptComponent, ptHost, ptJsonEncoder, ptProduct
from perftrackerlib.client import ptRuntimeException, ptServer
from perftrackerlib.client import ptStyle, ptSuite, ptTest, ptVM, get_timestamp_from_datetime, pt_float
from perftrackerlib.helpers.ptshell import Hw
from perftrackerlib.redact import ptRedact


class Handler(BaseHTTPRequestHandler):
    def _answer(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        code, data = getattr(self.server, 'get_answer', (200, [{'id': 7, 'name': 'Test'}]))
        if data is None:  # not a json
            self.send_response(code)
            self.send_header('Content-Length', '24')
            self.end_headers()
            self.wfile.write(b'<html>Bad gateway</html>')
        else:
            self._answer(code, data)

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

    def test_paths_of_this_computer_are_hidden(self):
        root = ptRedact._checkout(os.getcwd()) or os.getcwd()
        name, home = os.path.basename(root), os.path.expanduser('~')
        text = 'open %s/k6/a.js\nsaved %s/.cache/b.log\n' % (root, home)
        for suite, expected in ((self.suite, 'open %s/k6/a.js\nsaved ~/.cache/b.log\n' % name),
                                (self.new_suite(redact_paths=False), text)):
            del self.server.requests[:]
            suite.cmdline = 'run.py --work %s/target' % root
            suite.addTest(ptTest('read', scores=[1], cmdline='k6 run %s/k6/a.js' % root, description='in ' + home))
            job = json.loads(suite.toJson())
            got = (job['cmdline'], job['tests'][0]['cmdline'], job['tests'][0]['description'])
            suite.attachFile(self.file('server.log', text), 'from %s/logs' % root)
            suite.attachFile(self.file('data.bin', text), mime='application/octet-stream')
            (_, log), (_, binary) = self.uploaded_files()
            self.assertEqual(bz2.decompress(log['file']).decode(), expected)
            self.assertEqual(bz2.decompress(binary['file']).decode(), text)  # not a text: as it is
            if suite is self.suite:
                self.assertEqual(got, ('run.py --work %s/target' % name, 'k6 run %s/k6/a.js' % name, 'in ~'))
                self.assertEqual(log['description'].decode(), 'from %s/logs' % name)
                # More paths
                suite.redact.add('/mnt/data/john', 'data')
                suite.job_title = 'on /mnt/data/john/disk'
                self.assertEqual(json.loads(suite.toJson())['job_title'], 'on data/disk')
            else:
                self.assertIn(root, got[0] + got[1])
                self.assertIsNone(suite.redact)

    def test_attach_the_same_name_again(self):
        self.suite.attachFile(self.file('server.log', 'line 1'))
        self.suite.attachFile(self.file('server.log', 'line 1, line 2'))
        self.suite.attachFile(self.file('client.log', ''))
        files = self.uploaded_files()
        self.assertEqual(bz2.decompress(files[1][1]['file']), b'line 1, line 2')
        self.assertEqual(files[0][0], files[1][0])
        self.assertNotEqual(files[0][0], files[2][0])

    def test_attach_file_of_a_node(self):
        database = ptVM('database', virt_type='Docker container', software={'PostgreSQL': '18.7'})
        self.suite.addNode(ptHost('mac')).addNode(database)
        self.suite.attachFile(self.file('postgresql.conf', 'a = 1'), 'Settings', node=database)
        self.suite.attachFile(self.file('postgresql.conf', 'job'))  # the same name, but of the job: another file
        self.suite.attachFile(self.file('postgresql.conf', 'a = 2'), 'Settings', node=database)
        files = self.uploaded_files()
        self.assertEqual([json.loads(form['linked_uuids']) for _, form in files],
                         [[str(database.uuid)], [str(self.suite.uuid)], [str(database.uuid)]])
        self.assertEqual(files[0][0], files[2][0])
        self.assertNotEqual(files[0][0], files[1][0])

    def test_attach_log_of_tests(self):
        rate, latency = ptTest('rate', scores=[1]), ptTest('latency', scores=[1])
        first = self.suite.attachTestLog([rate, latency], self.file('server.log', 'line 1'), description='Server')
        second = self.suite.attachTestLog(rate, self.file('server.log', 'line 2'), 'client')
        (path, form), (path2, form2) = self.uploaded_files()
        self.assertNotEqual(path, path2)  # the logs of a test are never replaced
        self.assertEqual((first.kind, second.kind), ('server_log', 'client_log'))
        self.assertEqual((form['kind'], form['ttl_days'], form['mime'], form['description']),
                         (b'server_log', b'90', b'text/plain', b'Server'))
        self.assertEqual(sorted(json.loads(form['linked_uuids'])), sorted([str(rate.uuid), str(latency.uuid)]))
        self.assertEqual((form2['kind'], json.loads(form2['linked_uuids'])), (b'client_log', [str(rate.uuid)]))
        for tests, kind in (([], 'server'), (rate, 'other')):
            self.assertRaises(AssertionError, self.suite.attachTestLog, tests, self.file('a.log', ''), kind)
        self.suite.attachFile(self.file('a.txt', ''))
        self.assertNotIn('kind', self.uploaded_files()[-1][1])  # an old server gets what it knows

    def test_software_of_a_node(self):
        node = json.loads(json.dumps(ptVM('db', software={'PostgreSQL': '18.7'}), cls=ptJsonEncoder))
        self.assertEqual(node['software'], {'PostgreSQL': '18.7'})
        self.assertNotIn('software', json.loads(json.dumps(ptVM('db'), cls=ptJsonEncoder)))  # for the old servers
        for bad in ({'PostgreSQL': 18}, {1: '2'}):
            self.assertRaises(AssertionError, ptVM, 'db', software=bad)

    def test_number_of_a_test(self):
        """The server shows the charts in the order of these numbers, so a suite can choose the order."""
        suite = ptSuite(suite_name='s')
        first, chosen, next_one = ptTest('a', scores=[1]), ptTest('b', scores=[1]), ptTest('c', scores=[1])
        chosen.seq_num = 500
        for test in (first, chosen, next_one):
            suite.addTest(test)
        self.assertEqual([test.seq_num for test in suite.tests], [1, 500, 501])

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
        # Inside of the host it does not repeat the host
        vm = self.local_docker(info, nested=True)
        self.assertEqual((vm.name, vm.cpus, vm.ram_mb, vm.cpu_info, hasattr(vm, 'hw_uuid')),
                         ('colima', 8, 16384, None, False))

    def test_docker_vm_program(self):
        """Which program runs the machine, and with which hypervisor"""
        def machine(answers, nested=True, **info):
            def run(command, **kwargs):
                if command[:2] == ['docker', 'info']:
                    return subprocess.CompletedProcess([], 0, stdout=json.dumps(dict({'NCPU': 8}, **info)).encode())
                if ' '.join(command) not in answers:
                    raise FileNotFoundError(command[0])
                return subprocess.CompletedProcess([], 0, stdout=answers[' '.join(command)].encode())
            with mock.patch('subprocess.run', side_effect=lambda command, **kwargs: run(list(command), **kwargs)):
                vm = ptVM.localDocker(ptHost('mac', hw_uuid='11111111-2222-11e8-85cb-8c85907924aa'), nested=nested)
            return vm.software, vm.version, vm.params

        colima = {'colima version': 'colima version 0.10.3\ngit commit: 00f\n',
                  'colima status -p default --json': '{"driver": "QEMU"}',
                  'colima status -p x --json': '{"driver": "vz"}'}
        ubuntu = 'Ubuntu 24.04.4 LTS'
        self.assertEqual(machine(colima, Name='colima', OperatingSystem=ubuntu),
                         ({'Colima': '0.10.3'}, ubuntu, 'driver=QEMU'))
        self.assertEqual(machine(colima, Name='colima-x', OperatingSystem=ubuntu)[2], 'driver=vz')
        self.assertEqual(machine(colima, nested=False, Name='colima', OperatingSystem=ubuntu)[2], None)
        self.assertEqual(machine({}, Name='colima', OperatingSystem=ubuntu), ({'Colima': ''}, ubuntu, None))
        self.assertEqual(machine({'colima version': 'x', 'colima status -p default --json': '[]'}, Name='colima'),
                         ({'Colima': ''}, None, None))
        # Its own name is not an OS
        desktop = {'docker version --format {{.Server.Platform.Name}}': 'Docker Desktop 4.37.1 (178610)\n'}
        self.assertEqual(machine(desktop, Name='docker-desktop', OperatingSystem='Docker Desktop',
                                 KernelVersion='6.10.14-linuxkit'),
                         ({'Docker Desktop': '4.37.1'}, 'Linux 6.10.14-linuxkit', None))
        self.assertEqual(machine({}, Name='build-vm', OperatingSystem=ubuntu), ({}, ubuntu, None))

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

    # Tests and nodes

    def test_the_same_test(self):
        test = ptTest('t', group='g', scores=[1])
        self.assertEqual(test, ptTest('t', group='g', scores=[2]))
        self.assertNotEqual(test, ptTest('t', group='other'))
        self.assertNotEqual(test, None)
        self.assertEqual(len({test, test, ptTest('t', group='g')}), 2)

    def test_tests_with_a_dash_in_the_names(self):
        self.suite.addTest(ptTest('a-b', group='c', scores=[1]))
        self.suite.addTest(ptTest('a', group='b-c', scores=[2]))
        self.assertEqual([t.scores for t in self.suite.tests], [[1.0], [2.0]])
        self.assertIs(self.suite.getTest('a', group='b-c'), self.suite.tests[1])

    def test_more_results_of_the_same_test(self):
        self.suite.addTest(ptTest('t', scores=[1], deviations=[0.1]))
        self.suite.addTest(ptTest('t', scores=[2], deviations=[0.2]))
        self.suite.addTest(ptTest('next', scores=[5], deviations=[0.5]))
        self.suite.addTest(ptTest('next', scores=[6]))
        self.assertEqual([(t.seq_num, t.scores, t.deviations) for t in self.suite.tests],
                         [(1, [1.0, 2.0], [0.1, 0.2]), (2, [5.0, 6.0], [])])
        for test in self.suite.tests:
            test.validate()

    def test_arguments_of_the_nodes(self):
        component = ptComponent('db', version='1.2', links={'docs': 'http://docs'})
        self.assertEqual((component.version, component.links, component.node_type),
                         ('1.2', {'docs': 'http://docs'}, 'service'))
        self.assertEqual(ptHost('h', numa_nodes=2).numa_nodes, 2)
        self.assertEqual((ptProduct('p').version, ptProduct('p', 1.5).version), (None, '1.5'))

    def test_grafana_links(self):
        self.suite.addGrafanaLink('http://grafana.domain/d/abc/my-dashboard?orgId=1')
        self.suite.addGrafanaLink('http://grafana.domain')
        self.assertEqual(sorted(self.suite.links), ['Grafana metrics', 'Grafana metrics my-dashboard'])
        self.assertRegex(self.suite.links['Grafana metrics my-dashboard'], r'\?orgId=1&from=\d+&to=\d+$')
        self.assertRegex(self.suite.links['Grafana metrics'], r'^http://grafana.domain\?from=\d+&to=\d+$')

    def _dashboard(self, content):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as f:
            f.write(content if isinstance(content, str) else json.dumps(content))
        self.addCleanup(os.remove, f.name)
        return f.name

    def test_dashboard(self):
        self.server.answer = 200, {'uid': 'my', 'changed': True, 'in_grafana': True, 'message': ''}
        board = {'uid': 'my', 'title': 'Мой', 'panels': []}
        self.assertEqual(self.suite.addDashboard(self._dashboard(board)), 'my')
        self.assertEqual(self.suite.addDashboard(board), 'my')
        for path, content_type, body in self.server.requests:
            self.assertEqual((path, content_type), ('/api/v1.0/0/dashboard/', 'application/json'))
            self.assertEqual(json.loads(body), {'dashboard': board})
        self.assertEqual(json.loads(self.suite.toJson())['dashboards'], ['my'])

    def test_dashboard_while_grafana_is_down(self):
        """The server brings it to Grafana later, so the job has it"""
        self.server.answer = 200, {'uid': 'my', 'changed': True, 'in_grafana': False, 'message': 'no answer'}
        with self.assertLogs(level='WARNING') as logs:
            self.assertEqual(self.suite.addDashboard({'uid': 'my', 'title': 'My'}), 'my')
        self.assertIn('no answer', logs.output[-1])
        self.assertEqual(self.suite.dashboards, ['my'])

    def test_dashboard_never_breaks_the_suite(self):
        good = {'uid': 'my', 'title': 'My'}
        for board in ('/nonexistent.json', self._dashboard('{'), self._dashboard([]), {}, {'uid': 'a b'}, {'uid': 5},
                      dict(good, panels={1, 2}), None):
            with self.assertLogs(level='WARNING'):
                self.assertIsNone(self.suite.addDashboard(board), board)
        self.assertEqual(self.server.requests, [])
        answers = ((400, {'message': 'too large'}), 'too large'), ((404, {}), 'too old'), ((500, []), '500')
        for answer, reason in answers:
            self.server.answer = answer
            with self.assertLogs(level='WARNING') as logs:
                self.assertIsNone(self.suite.addDashboard(good))
            self.assertIn(reason, logs.output[-1])
        self.suite.pt_server.setUrl('http://127.0.0.1:1')
        with self.assertLogs(level='WARNING'):
            self.assertIsNone(self.suite.addDashboard(good))
        self.assertNotIn('dashboards', json.loads(self.suite.toJson()))
        self.assertIsNone(ptSuite(save_to_file=os.devnull, project_name='Test').addDashboard(good))

    def test_validation_with_optimization(self):
        code = "from perftrackerlib.client import ptTest\nptTest('t', status='DONE')"
        result = subprocess.run([sys.executable, '-O', '-c', code], stderr=subprocess.PIPE, text=True,
                                cwd=os.path.dirname(os.path.abspath(__file__)))
        self.assertIn('AssertionError: status must be one of', result.stderr)

    # Scores

    def test_negative_scores(self):
        self.assertEqual([pt_float(v) for v in (-150.4, -99.94, -3.2, -0.5, -1e-9, 0, 1e-9, 0.5, 3.2, 150.4)],
                         [-150, -99.9, -3.2, -0.5, 0, 0, 0, 0.5, 3.2, 150])
        self.assertEqual(ptTest('t', scores=[-3.2, 4]).scores, [-3.2, 4.0])

    # Secrets

    def test_ssh_password_is_not_sent(self):
        node = self.suite.addNode(ptHost('h1', ip='10.0.0.1', ssh_user='root', ssh_password='S3cret'))
        self.assertEqual(node.ssh_password, 'S3cret')
        self.assertNotIn('S3cret', self.suite.toJson())
        self.assertNotIn('password', self.suite.toJson())
        node.ssh_password = 'An0ther'
        self.assertNotIn('An0ther', self.suite.toJson())

    # Artifacts

    def posted_fields(self):
        return [{key: values[0] for key, values in parse_qs(body.decode()).items()}
                for _, _, body in self.server.requests]

    def test_link_and_unlink(self):
        artifact = self.suite.addArtifact()
        artifact.link(['u1', 'u2'])
        artifact.unlink(['u1'])
        self.assertEqual(self.posted_fields()[-1], {'unlinked_uuids': '["u1"]'})
        self.assertEqual((artifact.linked_uuids, artifact.unlinked_uuids), ({'u2'}, {'u1'}))
        artifact.link(['u1'])
        self.assertEqual((artifact.linked_uuids, artifact.unlinked_uuids), ({'u1', 'u2'}, set()))

    def test_artifact_update_keeps_what_is_not_given(self):
        artifact = self.suite.addArtifact()
        artifact.description = 'new text'
        artifact.update()
        self.assertEqual(self.posted_fields()[-1],
                         {'description': 'new text', 'linked_uuids': '[]', 'unlinked_uuids': '[]'})
        artifact.inline, artifact.ttl_days = False, 0
        artifact.update()
        self.assertEqual({key: self.posted_fields()[-1].get(key) for key in ('inline', 'ttl_days')},
                         {'inline': 'False', 'ttl_days': '0'})

    def test_list_of_artifacts(self):
        item = {'ttl_days': 1, 'description': '', 'uploaded_dt': '2026-01-01', 'expires_dt': '2026-01-02',
                'mime': 'text/plain', 'filename': 'f', 'size': 1, 'inline': True, 'compression': False}
        self.server.get_answer = (200, [dict(item, uuid=str(n)) for n in range(5)])
        artifact = ptArtifact(self.suite.pt_server)
        self.assertEqual([a.uuid for a in artifact.list(limit=2, offset=1)[1]], ['1', '2'])
        self.assertEqual(len(artifact.list()[1]), 5)

    def test_compressed_upload(self):
        path = self.file('big.txt', 'line\n' * 500000)
        artifact = ptArtifact(self.suite.pt_server, compression=True)
        artifact.upload(path)
        fields = self.uploaded_files()[-1][1]
        self.assertEqual(bz2.decompress(fields['file']), b'line\n' * 500000)
        self.assertEqual(fields['compression'], b'True')

    def test_logs_that_can_not_be_uploaded_do_not_break_the_end(self):
        suite = self.new_suite(pt_server_url='http://127.0.0.1:1')
        suite._stdout_filename = self.file('stdout.txt', 'output')
        suite._stdout_artifact = ptArtifact(suite.pt_server, filename='stdout.txt')
        with self.assertLogs(level='WARNING') as logs:
            suite.fini()
        self.assertIn('stdout of the suite is not uploaded', logs.output[-1])
        self.assertIsNone(suite._stdout_artifact)

    # The server

    def test_error_that_is_not_a_json(self):
        self.server.get_answer = (502, None)
        with self.assertLogs(level='ERROR'):
            response = self.suite.pt_server.get('/0/artifact/')
        self.assertEqual((response.status_code, response.json), (502, {'message': '<html>Bad gateway</html>'}))
        self.server.get_answer = (200, None)
        with self.assertRaises(ptRuntimeException):
            self.suite.pt_server.get('/0/artifact/')

    def test_server_that_does_not_answer(self):
        silent = socket.socket()
        self.addCleanup(silent.close)
        silent.bind(('127.0.0.1', 0))
        silent.listen(1)
        server = ptServer('http://127.0.0.1:%d' % silent.getsockname()[1], timeout=0.3)
        with self.assertRaises(ptRuntimeException):
            server.get('/0/project/')
        self.assertNotIn('timeout', self.suite.toJson())

    def test_failed_list_of_projects(self):
        self.server.get_answer = (500, {'message': 'oops'})
        with self.assertLogs(level='ERROR'), self.assertRaisesRegex(ptRuntimeException, '500.*oops'):
            self.suite.validateProjectName()

    # Times

    def test_time_zones(self):
        utc = datetime.datetime(2026, 7, 1, 12, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(json.loads(json.dumps({'t': utc}, cls=ptJsonEncoder))['t'], '2026-07-01T12:00:00+00:00')
        self.assertEqual(get_timestamp_from_datetime(utc), int(utc.timestamp() * 1000))
        for month in (1, 7):  # with and without the daylight saving time
            local = datetime.datetime(2026, month, 1, 12, 0)
            sent = json.loads(json.dumps({'t': local}, cls=ptJsonEncoder))['t']
            self.assertEqual(datetime.datetime.fromisoformat(sent).timestamp(), local.timestamp())
            self.assertEqual(get_timestamp_from_datetime(local), int(local.timestamp() * 1000))

    # --pt-to-file

    def test_to_file_without_a_project(self):
        path = self.file('job.json', '')
        suite = ptSuite(save_to_file=path)
        suite.addTest(ptTest('t', scores=[1]))
        self.assertTrue(suite.upload())
        with open(path) as f:
            self.assertEqual([t['tag'] for t in json.load(f)['tests']], ['t'])
        self.assertEqual(self.server.requests, [])

    # initFromJson()

    def test_init_from_json(self):
        begin, end = datetime.datetime(2026, 1, 1, 10, 0), datetime.datetime(2026, 1, 1, 11, 0)
        saved = self.new_suite(job_title='Saved job', begin=begin, end=end)
        host = saved.addNode(ptHost('h1', model='M1', cpus=8, ram_gb=2))
        vm = host.addNode(ptVM('vm1', virt_type='KVM VM', disk_iops=6000, disk_mbps=145))
        vm.addNode(ptComponent('db', version='1.2'))
        saved_vm = json.loads(saved.toJson())['env_nodes'][0]['children'][0]
        self.assertEqual((saved_vm['disk_iops'], saved_vm['disk_mbps']), (6000, 145))
        self.assertNotIn('disk_iops', saved_vm['children'][0])  # no limit is not sent
        with self.assertRaisesRegex(AssertionError, 'disk_iops'):
            ptVM('vm2', disk_iops='fast')
        with self.assertRaisesRegex(AssertionError, 'use disk_iops, or'):
            ptVM('vm2', disk_iops=100, disk_read_iops=200)
        self.assertEqual(ptVM('vm2', disk_read_iops=200).disk_read_iops, 200)
        saved.addTest(ptTest('t1', group='g', category='c', scores=[1.5, 2.5], begin=begin, end=end, duration_sec=5))
        saved.addTest(ptTest('t2', group='g', scores=[3], less_better=True, status='FAILED'))
        saved.planTests('t1', ['c', 'd'], group='g')

        suite = self.new_suite()
        suite.initFromJson(json.loads(saved.toJson()))
        self.assertEqual((suite.job_title, suite.begin, suite.end, str(suite.uuid)),
                         ('Saved job', begin, end, str(saved.uuid)))
        self.assertEqual([(type(t), t.tag, t.scores, t.status, t.seq_num) for t in suite.tests],
                         [(ptTest, 't1', [1.5, 2.5], 'SUCCESS', 1), (ptTest, 't2', [3.0], 'FAILED', 2)])
        self.assertEqual((suite.tests[0].begin, suite.tests[0].end, suite.tests[0].duration_sec), (begin, end, 5))
        self.assertIs(suite.getTest('t1', group='g', category='c'), suite.tests[0])
        self.assertEqual(suite.planned_tests, saved.planned_tests)
        loaded_host = suite.env_nodes[0]
        self.assertEqual((type(loaded_host), loaded_host.name, loaded_host.model, loaded_host.cpus, loaded_host.ram_mb),
                         (ptHost, 'h1', 'M1', 8, 2048))
        self.assertEqual([(n.name, n.node_type, n.disk_iops, n.disk_mbps) for n in loaded_host.children],
                         [('vm1', 'KVM VM', 6000, 145)])
        self.assertEqual([(n.name, n.version) for n in loaded_host.children[0].children], [('db', '1.2')])
        # The server is the one of this suite
        self.assertEqual(suite.pt_server.url, 'http://127.0.0.1:%d' % self.server.server_port)

        # The loaded job is the same job, with the same times
        self.assertEqual(json.loads(suite.toJson()), json.loads(saved.toJson()))
        suite.project_id = 7
        self.assertEqual(suite._heartbeatRequest()[1]['progress_done'], None)
        suite.upload()
        self.assertEqual(suite.end, end)
        suite.addTest(ptTest('t3', scores=[1]))
        self.assertEqual(suite.tests[-1].seq_num, 3)

    def test_expected_growth(self):
        suite = self.new_suite()
        expected = [('flat', None), ('linear-growing', 10), ('linear-stick', 7.5), ('zero', None), ('below-100', 0),
                    ('above--0.5', 5), (None, None)]
        for n, (growth, threshold) in enumerate(expected):
            suite.addTest(ptTest('t%d' % n, scores=[1], expected=growth, threshold=threshold))
        sent = [t.get('expected') for t in json.loads(suite.toJson())['tests']]
        self.assertEqual(sent, [{'growth': 'flat'}, {'growth': 'linear-growing', 'threshold': 10},
                                {'growth': 'linear-stick', 'threshold': 7.5}, {'growth': 'zero'},
                                {'growth': 'below-100', 'threshold': 0}, {'growth': 'above--0.5', 'threshold': 5},
                                None])
        loaded = self.new_suite()
        loaded.initFromJson(json.loads(suite.toJson()))
        self.assertEqual([t.expected for t in loaded.tests], sent)

        test = ptTest('t', expected='flat', threshold=5, strict=True)
        self.assertEqual(test.expected, {'growth': 'flat', 'threshold': 5, 'strict': True})
        self.assertEqual(ptTest('t', expected='flat', strict=False).expected, {'growth': 'flat'})
        self.assertEqual(ptTest('t', expected='flat', tolerance=0).expected, {'growth': 'flat', 'tolerance': 0})
        suite.addTest(ptTest('t', scores=[1], expected='zero', tolerance=2.5))
        self.assertEqual(json.loads(suite.toJson())['tests'][-1]['expected'], {'growth': 'zero', 'tolerance': 2.5})
        for fields, message in (({'strict': True}, 'strict needs'),
                                ({'expected': 'flat', 'strict': 1}, 'strict must be'),
                                ({'tolerance': 5}, 'tolerance needs'),
                                ({'expected': 'flat', 'tolerance': 101}, 'tolerance must be'),
                                ({'expected': 'flat', 'tolerance': True}, 'tolerance must be')):
            with self.assertRaisesRegex(AssertionError, message):
                ptTest('t', **fields)

        for growth, threshold, message in (
                ('linear', None, 'expected must be'), ('below', None, 'expected must be'), ('below-x', 1, 'must be'),
                ('flat ', None, 'expected must be'), (100, None, 'expected must be'), ('flat', -1, 'threshold must be'),
                ('flat', '10', 'threshold must be'), ('flat', True, 'must be'), ('flat', float('nan'), 'must be'),
                (None, 10, 'needs the expected growth')):
            with self.assertRaisesRegex(AssertionError, message):
                ptTest('t', expected=growth, threshold=threshold)

    def test_style(self):
        suite = self.new_suite()
        full = dict(line='dotted', shading=False, shading_color='#1767ab', shading_transparency=0, background='#FFF4D6',
                    background_transparency=100)
        styles = [None, ptStyle(), ptStyle(line='dashed'), ptStyle(shading=False), ptStyle(**full)]
        expected = [None, None, {'line': 'dashed'}, {'shading': False}, full]
        for n, style in enumerate(styles):
            suite.addTest(ptTest('t%d' % n, scores=[1], style=style))
        sent = json.loads(suite.toJson())
        self.assertEqual([t.get('style') for t in sent['tests']], expected)
        loaded = self.new_suite()
        loaded.initFromJson(sent)
        self.assertEqual([t.get('style') for t in json.loads(loaded.toJson())['tests']], expected)

    def test_speedup(self):
        suite = self.new_suite()
        suite.addTest(ptTest('t, 8 workers', scores=[1], speedup={8: 4, 64: 12.5}))
        suite.addTest(ptTest('t', scores=[1]))
        sent = json.loads(suite.toJson())
        self.assertEqual([t.get('speedup') for t in sent['tests']], [{'8': 4, '64': 12.5}, None])
        loaded = self.new_suite()
        loaded.initFromJson(sent)
        self.assertEqual(json.loads(loaded.toJson())['tests'][0]['speedup'], {'8': 4, '64': 12.5})
        for speedup in ({}, 4, {1: 2}, {'8': 4}, {8: 0}, {8: True}, {8: '4'}):
            with self.assertRaisesRegex(AssertionError, 'speedup must be like'):
                ptTest('t', speedup=speedup)

    def test_wrong_style(self):
        for name, values in (('line', ('spanned', '', 1)), ('shading', (1, 'yes')),
                             ('shading_color', ('red', '#fff', '#1767ab\n')),
                             ('background', ('', 5)), ('shading_transparency', (101, -1, 1.5, '5%', True)),
                             ('background_transparency', (101,))):
            for value in values:
                with self.assertRaisesRegex(AssertionError, name + ' must be'):
                    ptStyle(**{name: value})
        with self.assertRaisesRegex(AssertionError, 'style must be a ptStyle'):
            ptTest('t', style='dashed')

    def test_init_from_json_with_a_time_zone(self):
        suite = self.new_suite()
        suite.initFromJson({'begin': '2026-07-01T12:00:00+00:00', 'tests': [{'tag': 't', 'scores': [1]}]})
        self.assertIsNone(suite.begin.tzinfo)
        utc = datetime.datetime(2026, 7, 1, 12, tzinfo=datetime.timezone.utc)
        self.assertEqual(suite.begin.timestamp(), utc.timestamp())
        with self.assertRaises(ptRuntimeException):
            suite.initFromJson({'end': 'yesterday evening'})


if __name__ == '__main__':
    unittest.main()
