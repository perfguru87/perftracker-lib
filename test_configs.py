#!/usr/bin/env python

"""Checks how a suite reads the configurations of the tested product, without a database and without Docker"""

import json
import os
import tempfile
import unittest

from perftrackerlib import configs as module
from perftrackerlib.client import ptRuntimeException, ptSuite, ptVM
from perftrackerlib.configs import HIDDEN, ptConfig, flatten, parseLines

PG_SETTINGS = [('block_size', '8192', None, 'override'), ('fsync', 'off', None, 'configuration file'),
               ('max_connections', '200', None, 'command line'), ('shared_buffers', '16384', '8kB', 'default'),
               ('ssl_key_file', 'server.key', None, 'default')]

INSPECT = {
    'Config': {'Image': 'shop:latest', 'Cmd': ['shop', '--port', '8000'], 'Entrypoint': None, 'User': '',
               'Env': ['PATH=/bin', 'HOSTNAME=abc', 'APP_POOL=20', 'APP_PASSWORD=qwerty', 'BUILD_ID=77',
                       'DATABASE_URL=postgres://shop:qwerty@database/shop', 'EMPTY=']},
    'HostConfig': {'NanoCpus': 1500000000, 'Memory': 2147483648, 'MemorySwap': 2147483648, 'ShmSize': 67108864,
                   'PidsLimit': None, 'NetworkMode': 'my_perf_default', 'Privileged': False, 'CpusetCpus': '0-1',
                   'Ulimits': [{'Name': 'nofile', 'Soft': 1024, 'Hard': 4096}], 'Tmpfs': {'/tmp': ''},
                   'Sysctls': {'net.core.somaxconn': '4096'},
                   'BlkioDeviceWriteIOps': [{'Path': '/dev/sda', 'Rate': 300}]},
    'Mounts': [{'Type': 'volume', 'Destination': '/var/lib/data'}, {'Type': 'bind', 'Destination': '/etc/shop'}],
    'NetworkSettings': {'Ports': {'8000/tcp': [{'HostPort': '53211'}]}},
}


class Cursor:
    def __init__(self, answers):
        self.answers, self.rows, self.closed = answers, None, False

    def execute(self, query):
        answer = next(answer for start, answer in self.answers.items() if start in query)
        if isinstance(answer, Exception):
            raise answer
        self.rows = answer

    def fetchall(self):
        return self.rows

    def close(self):
        self.closed = True


class Connection:
    def __init__(self, answers):
        self.answers, self.cursors = answers, []

    def cursor(self):
        self.cursors.append(Cursor(self.answers))
        return self.cursors[-1]


def values(config):
    return {setting['name']: setting['value'] for setting in config.settings}


class TextTest(unittest.TestCase):
    def test_flatten(self):
        self.assertEqual(flatten({'pool': {'size': 5, 'hosts': ['a', {'b': 1}], 'none': [], 'empty': {}}, 'on': True}),
                         {'pool.size': 5, 'pool.hosts.0': 'a', 'pool.hosts.1.b': 1, 'pool.none': '', 'pool.empty': '',
                          'on': True})

    def test_lines(self):
        self.assertEqual(parseLines("""
            # PostgreSQL
            shared_buffers = 128MB        # at least 128kB
            listen_addresses = '*'        # what to listen on
            log_line_prefix = '%m # %p '
            ; Redis
            maxmemory 2gb
            save 900 1
            appendonly
            // variables
            export APP_POOL="20"
            name: value;
            [server]
            port = 8000
        """), {'shared_buffers': '128MB', 'listen_addresses': '*', 'log_line_prefix': '%m # %p ', 'maxmemory': '2gb',
               'save': '900 1', 'appendonly': '', 'APP_POOL': '20', 'name': 'value', 'server.port': '8000'})


class ConfigTest(unittest.TestCase):
    def test_settings(self):
        config = ptConfig('server', 'Pool', {'size': 20, 'on': True, 'none': None, 'ratio': 0.5, 'raw': b'ab'})
        self.assertEqual(values(config), {'size': '20', 'on': 'true', 'none': '', 'ratio': '0.5', 'raw': 'ab'})
        config.set('size', 30, unit='connections', default=False, origin='command line')
        config.set('', 1)
        self.assertEqual(len(config), 5)
        self.assertIn('size', config)
        self.assertEqual(config.get('size'), '30')
        self.assertIsNone(config.get('other'))
        self.assertEqual(config.settings[0], {'name': 'size', 'value': '30', 'unit': 'connections', 'default': False,
                                              'origin': 'command line'})
        node = ptVM('server')
        config.node = node
        self.assertEqual(config.toDict('file-uuid'), {'component': 'server', 'name': 'Pool', 'source': '',
                                                      'settings': config.settings, 'node': str(node.uuid),
                                                      'file': 'file-uuid'})
        for component, name in (('', 'Pool'), ('server', ' '), (None, 'Pool')):
            with self.assertRaises(ValueError):
                ptConfig(component, name)

    def test_secrets_stay_here(self):
        config = ptConfig.fromDict({
            'db': {'password': 'qwerty', 'url': 'postgres://shop:qwerty@database:5432/shop', 'user': 'shop'},
            'API_KEY': 'abc', 'auth': {'tokens': ['t1', 't2'], 'secret': ''}, 'jwt.signing-key': 'k', 'key': 'k',
            'keyboard': 'us', 'monkey': 'yes', 'private_key': 'pem', 'address': 'http://host:8000/path',
            'redis': 'redis://:qwerty@cache/0'}, 'server', 'cfg')
        self.assertEqual(values(config), {
            'db.password': HIDDEN, 'db.url': 'postgres://shop:***@database:5432/shop', 'db.user': 'shop',
            'API_KEY': HIDDEN, 'auth.tokens.0': HIDDEN, 'auth.tokens.1': HIDDEN, 'auth.secret': '',
            'jwt.signing-key': HIDDEN, 'key': HIDDEN, 'keyboard': 'us', 'monkey': 'yes', 'private_key': HIDDEN,
            'address': 'http://host:8000/path', 'redis': 'redis://:***@cache/0'})
        self.assertNotIn('qwerty', json.dumps(config.toDict()))
        # The settings of a database are not secrets by their names
        open_ = ptConfig.fromDict({'password_encryption': 'scram'}, 'database', 'cfg', secrets=None)
        self.assertEqual(open_.get('password_encryption'), 'scram')

    def test_skip_and_limits(self):
        config = ptConfig.fromDict({'port': 53211, 'tokens': {'a': 1}, 'pool': 5, 'long': 'x' * 5000}, 'server', 'cfg',
                                   skip=['port', 'tokens.*'])
        self.assertEqual(sorted(values(config)), ['long', 'pool'])
        self.assertEqual(len(config.get('long')), module.MAX_VALUE_LEN)
        many = ptConfig('server', 'many', {'s%d' % number: number for number in range(module.MAX_SETTINGS + 5)})
        with self.assertLogs(level='WARNING'):
            self.assertEqual(len(many.toDict()['settings']), module.MAX_SETTINGS)

    def test_postgres(self):
        for rows in (PG_SETTINGS, [dict(zip(('name', 'setting', 'unit', 'source'), row)) for row in PG_SETTINGS]):
            connection = Connection({'pg_settings': rows})
            config = ptConfig.fromPostgres(connection, skip=['block_*'])
            self.assertTrue(connection.cursors[0].closed)
            self.assertEqual((config.component, config.name, config.source), ('database', 'PostgreSQL settings',
                                                                              'pg_settings'))
            self.assertEqual(config.settings, [
                {'name': 'fsync', 'value': 'off', 'default': False, 'origin': 'configuration file'},
                {'name': 'max_connections', 'value': '200', 'default': False, 'origin': 'command line'},
                {'name': 'shared_buffers', 'value': '16384', 'unit': '8kB', 'default': True},
                {'name': 'ssl_key_file', 'value': 'server.key', 'default': True}])
        # A function that runs the query
        self.assertEqual(len(ptConfig.fromPostgres(lambda query: PG_SETTINGS)), 5)
        self.assertTrue(ptConfig.fromPostgres(lambda query: PG_SETTINGS[:1]).settings[0]['default'])
        # The address of the primary has a password
        replica = ptConfig.fromPostgres(lambda query: [
            ('primary_conninfo', "host=db user=copy password=qwerty sslmode='require'", None, 'configuration file')])
        self.assertEqual(replica.get('primary_conninfo'), "host=db user=copy password=*** sslmode='require'")

    def test_mysql(self):
        config = ptConfig.fromMySQL(Connection({'performance_schema': [
            ('innodb_buffer_pool_size', '134217728', 'COMPILED'), ('max_connections', '500', 'GLOBAL'),
            ('sync_binlog', '0', 'PERSISTED'), ('new_variable', '1', None)]}))
        self.assertEqual(config.settings, [
            {'name': 'innodb_buffer_pool_size', 'value': '134217728', 'default': True},
            {'name': 'max_connections', 'value': '500', 'default': False, 'origin': 'global'},
            {'name': 'sync_binlog', 'value': '0', 'default': False, 'origin': 'persisted'},
            {'name': 'new_variable', 'value': '1'}])
        # MariaDB has no such tables
        connection = Connection({'performance_schema': RuntimeError('no such table'),
                                 'SHOW GLOBAL': [('max_connections', '151'), ('aria_block_size', '8192')]})
        self.assertEqual(ptConfig.fromMySQL(connection).settings, [{'name': 'aria_block_size', 'value': '8192'},
                                                                   {'name': 'max_connections', 'value': '151'}])
        self.assertTrue(all(cursor.closed for cursor in connection.cursors))

    def test_redis(self):
        class Client:
            def config_get(self, pattern):
                return {b'maxmemory': b'0', 'requirepass': 'qwerty', 'appendonly': 'no', 'masterauth': 'qwerty'}

        self.assertEqual(values(ptConfig.fromRedis(Client())), {'appendonly': 'no', 'masterauth': HIDDEN,
                                                                'maxmemory': '0', 'requirepass': HIDDEN})

    def test_files(self):
        with tempfile.TemporaryDirectory() as folder:
            def file(name, text):
                with open(os.path.join(folder, name), 'w') as out:
                    out.write(text)
                return os.path.join(folder, name)

            config = ptConfig.fromFile(file('server.json', '{"http": {"port": 8000}, "token": "abc"}'), 'server')
            self.assertEqual((config.name, config.file), ('server.json', None))
            self.assertEqual(values(config), {'http.port': '8000', 'token': HIDDEN})
            try:
                import yaml  # noqa: F401
            except ImportError:  # PyYAML is not a requirement of the library
                with self.assertRaisesRegex(ValueError, 's.yaml: install PyYAML'):
                    ptConfig.fromFile(file('s.yaml', 'http:\n  port: 8000\n'), 'server')
            else:
                path = file('s.yaml', 'http:\n  port: 8000\n  hosts: [a, b]\n')
                self.assertEqual(values(ptConfig.fromFile(path, 'server')),
                                 {'http.port': '8000', 'http.hosts.0': 'a', 'http.hosts.1': 'b'})
                self.assertEqual(len(ptConfig.fromFile(file('empty.yml', ''), 'server')), 0)
            self.assertEqual(values(ptConfig.fromFile(file('s.ini', '[DEFAULT]\nlevel = info\n[http]\nPort = 8000\n'),
                                                      'server')), {'level': 'info', 'http.Port': '8000'})
            postgres = file('postgresql.conf', "shared_buffers = 1GB  # a quarter of the memory\nfsync = off\n")
            config = ptConfig.fromFile(postgres, 'database', 'File', attach=True, skip=['fsync'])
            self.assertEqual((config.name, config.file, config.source), ('File', postgres, postgres))
            self.assertEqual(values(config), {'shared_buffers': '1GB'})
            other = file('settings', '{"a": 1}')
            self.assertEqual(values(ptConfig.fromFile(other, 'server', format='json')), {'a': '1'})
            with self.assertRaisesRegex(ValueError, 'broken.json'):
                ptConfig.fromFile(file('broken.json', '{'), 'server')
            try:
                import tomllib  # noqa: F401
            except ImportError:
                return
            self.assertEqual(values(ptConfig.fromFile(file('s.toml', '[http]\nport = 8000\n'), 'server')),
                             {'http.port': '8000'})

    def test_variables(self):
        environ = {'PATH': '/bin', 'LC_ALL': 'C', 'APP_POOL': '20', 'APP_PASSWORD': 'qwerty', 'JAVA_OPTS': '-Xmx1g'}
        config = ptConfig.fromEnv(environ, 'server')
        self.assertEqual(values(config), {'APP_PASSWORD': HIDDEN, 'APP_POOL': '20', 'JAVA_OPTS': '-Xmx1g'})
        self.assertEqual(config.settings[1]['origin'], 'environment variable')
        self.assertEqual(values(ptConfig.fromEnv(['APP_POOL=20', 'A=b=c', 'FLAG'], 'server', only=['A*'])),
                         {'A': 'b=c', 'APP_POOL': '20'})

    def test_container(self):
        asked = []
        config = ptConfig.fromDockerContainer('my_perf_server', 'server', skip=['env.BUILD_*'],
                                              inspect=lambda name: asked.append(name) or INSPECT)
        self.assertEqual(asked, ['my_perf_server'])
        self.assertEqual((config.name, config.source), ('Container', 'docker inspect'))
        # No port that Docker has chosen, no name of the network of this run, nothing empty
        self.assertEqual(values(config), {
            'image': 'shop:latest', 'cmd': 'shop --port 8000', 'cpus': '1.5', 'cpuset': '0-1', 'memory': '2147483648',
            'memory_and_swap': '2147483648', 'shm_size': '67108864', 'ulimit.nofile': '1024:4096',
            'disk.write_iops': '300', 'sysctl.net.core.somaxconn': '4096', 'mount./tmp': 'tmpfs',
            'mount./etc/shop': 'bind', 'mount./var/lib/data': 'volume', 'env.APP_POOL': '20',
            'env.APP_PASSWORD': HIDDEN, 'env.DATABASE_URL': 'postgres://shop:***@database/shop'})
        self.assertEqual(config.settings[4]['unit'], 'bytes')
        without = values(ptConfig.fromDockerContainer('c', 'server', inspect=lambda name: {}))
        self.assertEqual(without, {'cpus': 'unlimited', 'memory': 'unlimited'})

    def test_kernel(self):
        files = {'/proc/sys/vm/swappiness': '60\n', '/proc/sys/net/ipv4/ip_local_port_range': '32768\t60999\n',
                 '/sys/kernel/mm/transparent_hugepage/enabled': 'always [madvise] never\n'}

        def read(path):
            if path not in files:
                raise OSError(path)
            return files[path]

        config = ptConfig.fromKernel(read)
        self.assertEqual((config.component, config.name), ('kernel', 'Kernel settings'))
        self.assertEqual(values(config), {'vm.swappiness': '60', 'net.ipv4.ip_local_port_range': '32768 60999',
                                          'transparent_hugepage.enabled': 'madvise'})
        self.assertEqual(values(ptConfig.fromKernel(read, files={'swap': '/proc/sys/vm/swappiness', 'no': '/no'})),
                         {'swap': '60'})
        # On this computer: what can be read, a Mac has none of the files
        self.assertLessEqual(len(ptConfig.fromKernel()), len(module.KERNEL))


class JobTest(unittest.TestCase):
    def test_job(self):
        suite = ptSuite(suite_name='suite', project_name='Test')
        self.assertNotIn('configs', [key for key, value in json.loads(suite.toJson()).items() if value])
        node = ptVM('database')
        config = suite.addConfig(ptConfig.fromPostgres(lambda query: PG_SETTINGS, node=node))
        suite.addConfig(ptConfig('server', 'Pool', {'size': 1}))
        suite.addConfig(ptConfig('server', 'Pool', {'size': 2}))  # the same name: the last one stays
        config.set('added_later', 1)
        job = json.loads(suite.toJson())
        self.assertEqual([(c['component'], c['name'], len(c['settings'])) for c in job['configs']],
                         [('database', 'PostgreSQL settings', 6), ('server', 'Pool', 1)])
        self.assertEqual(job['configs'][0]['node'], str(node.uuid))
        self.assertEqual(job['configs'][1]['settings'], [{'name': 'size', 'value': '2'}])
        self.assertFalse([key for key in job if key.startswith('_')])

    def test_too_many(self):
        suite = ptSuite(suite_name='suite', project_name='Test')
        for number in range(64):
            suite.addConfig(ptConfig('server', 'c%d' % number))
        suite.addConfig(ptConfig('server', 'c5', {'a': 1}))
        with self.assertRaisesRegex(ptRuntimeException, 'at most 64'):
            suite.addConfig(ptConfig('server', 'one more'))


if __name__ == '__main__':
    unittest.main()
