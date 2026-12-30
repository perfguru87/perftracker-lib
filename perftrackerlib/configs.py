#!/usr/bin/env python

"""
The settings that the parts of the tested product ran with. One changed setting of a database can change every result,
so PerfTracker keeps the configurations of each job, shows them on the page of the job, and tells which settings differ
in a comparison.

A suite reads a configuration where it is true: from the running software, not from the file that somebody meant to
use.

    from perftrackerlib.configs import ptConfig

    suite.addConfig(ptConfig.fromPostgres(connection, node=database))         # all of pg_settings, with the defaults
    suite.addConfig(ptConfig.fromMySQL(connection))
    suite.addConfig(ptConfig.fromRedis(client))
    suite.addConfig(ptConfig.fromFile("server.yaml", "server", skip=["tokens.*"]))
    suite.addConfig(ptConfig.fromDict({"pool": {"size": 20}}, "server", "Connection pool"))
    suite.addConfig(ptConfig.fromEnv(os.environ, "server", only=["APP_*"]))
    suite.addConfig(ptConfig.fromDockerContainer("perf_server", "server"))    # image, command, variables, limits
    suite.addConfig(ptConfig.fromKernel(read))                                # the kernel: memory, files, network

`suite` is a ptSuite. A component is the role of a part in the deployment, see perftrackerlib.deployment. A component
can have several configurations, each with a name of its own. ptDockerStack.configs() reads the ones of its containers.

Secrets never leave the computer. In the configurations that anybody can write, a file or the variables of a process,
the value of a setting with a name like 'password', 'secret', 'token' or 'api_key' is sent as '***'. In every
configuration, the password in an address like postgres://user:password@host or in a text like 'user=shop password=...'
is sent as '***' too. `skip` leaves settings out: the ones that are different in
every run, as a port that Docker has chosen, or that are too many.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import configparser
import fnmatch
import json
import logging
import os
import re
import subprocess

MAX_CONFIGS = 64
MAX_SETTINGS = 5000
MAX_NAME_LEN = 256
MAX_VALUE_LEN = 4096
MAX_UNIT_LEN = 32
MAX_TEXT_LEN = 128
MAX_SOURCE_LEN = 256
HIDDEN = '***'

# The names of the settings that are secrets
SECRETS = r'(?i)(passw|passphrase|secret|token|credential|private[_.-]?key|api[_.-]?key|access[_.-]?key|' \
          r'signing[_.-]?key|(^|[_.-])key$|(^|[_.-])auth$|[_.-]pass$|requirepass|masterauth)'
# The password in an address
_URL_PASSWORD = re.compile(r'(?<=://)([^/@:\s]*):[^/@\s]+@')
# The password in a text like 'host=db user=shop password=qwerty', the primary_conninfo of PostgreSQL for example
_TEXT_PASSWORD = re.compile(r'(?i)\b(password|passwd|pwd)\s*=\s*(\'[^\']*\'|"[^"]*"|[^\s;&]+)')

# The variables that every process has, they say nothing about the product
ENV_NOISE = ('PATH', 'HOME', 'HOSTNAME', 'PWD', 'OLDPWD', 'SHLVL', 'TERM', 'USER', 'LOGNAME', 'SHELL', 'LANG', 'LC_*',
             '_')

# What the kernel does with memory, files and connections: {name: file}
KERNEL = {
    'kernel.osrelease': '/proc/sys/kernel/osrelease',
    'vm.swappiness': '/proc/sys/vm/swappiness',
    'vm.overcommit_memory': '/proc/sys/vm/overcommit_memory',
    'vm.dirty_ratio': '/proc/sys/vm/dirty_ratio',
    'vm.dirty_background_ratio': '/proc/sys/vm/dirty_background_ratio',
    'vm.max_map_count': '/proc/sys/vm/max_map_count',
    'vm.nr_hugepages': '/proc/sys/vm/nr_hugepages',
    'fs.file-max': '/proc/sys/fs/file-max',
    'fs.aio-max-nr': '/proc/sys/fs/aio-max-nr',
    'net.core.somaxconn': '/proc/sys/net/core/somaxconn',
    'net.ipv4.tcp_max_syn_backlog': '/proc/sys/net/ipv4/tcp_max_syn_backlog',
    'net.ipv4.ip_local_port_range': '/proc/sys/net/ipv4/ip_local_port_range',
    'net.ipv4.tcp_tw_reuse': '/proc/sys/net/ipv4/tcp_tw_reuse',
    'net.ipv4.tcp_congestion_control': '/proc/sys/net/ipv4/tcp_congestion_control',
    'transparent_hugepage.enabled': '/sys/kernel/mm/transparent_hugepage/enabled',
    'transparent_hugepage.defrag': '/sys/kernel/mm/transparent_hugepage/defrag',
}


def _fits(name, patterns):
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def _text(value):
    """As the software would print it"""
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, bytes):
        return value.decode('utf-8', 'replace')
    return str(value)


def flatten(data, prefix=''):
    """{'pool': {'size': 5, 'hosts': ['a', 'b']}} is {'pool.size': 5, 'pool.hosts.0': 'a', 'pool.hosts.1': 'b'}"""
    found = {}
    if isinstance(data, dict):
        items = data.items()
    elif isinstance(data, (list, tuple)):
        items = enumerate(data)
    else:
        return {prefix: data}
    for key, value in items:
        name = '%s.%s' % (prefix, key) if prefix else str(key)
        if isinstance(value, (dict, list, tuple)) and value:
            found.update(flatten(value, name))
        else:
            # An empty list is a value too
            found[name] = '' if isinstance(value, (dict, list, tuple)) else value
    return found


def _unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in '\'"':
        return value[1:-1]
    return value


def parseLines(text):
    """
    The files with a setting in a line: 'name = value', 'name: value', 'name value', 'export NAME=value'. As the
    configurations of PostgreSQL, Redis and nginx, the files of variables, and the properties of Java. A line of an INI
    file with a section, [server], puts its name before the next settings: 'server.port'.
    """
    found, section = {}, ''
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] in '#;!' or line.startswith('//'):
            continue
        if line.startswith('[') and line.endswith(']'):
            section = line[1:-1].strip()
            continue
        if line.startswith('export '):
            line = line[len('export '):]
        match = re.match(r'([^\s=:]+)\s*[=:]\s*(.*)$', line) or re.match(r'(\S+)\s+(.*)$', line) or \
            re.match(r'(\S+)()$', line)
        name, value = match.group(1), match.group(2)
        if value[:1] in ('\'', '"'):
            # The comment after a text in quotes
            end = value.find(value[0], 1)
            value = value[:end + 1] if end > 0 else value
        else:
            value = re.split(r'\s+[#;]', value, maxsplit=1)[0]
        found['%s.%s' % (section, name) if section else name] = _unquote(value.rstrip(';'))
    return found


def _parse(text, kind):
    if kind == 'json':
        return flatten(json.loads(text))
    if kind in ('yaml', 'yml'):
        try:
            import yaml
        except ImportError:
            raise ValueError("install PyYAML to read a YAML file")
        return flatten(yaml.safe_load(text) or {})
    if kind == 'toml':
        try:
            import tomllib
        except ImportError:  # before Python 3.11
            raise ValueError("a TOML file needs Python 3.11, read it yourself and use ptConfig.fromDict()")
        return flatten(tomllib.loads(text))
    if kind in ('ini', 'cfg'):
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.optionxform = str
        parser.read_string(text)
        found = {name: value for name, value in parser.defaults().items()}
        for section in parser.sections():
            for name, value in parser.items(section):
                if name not in parser.defaults() or parser.defaults()[name] != value:
                    found['%s.%s' % (section, name)] = value
        return found
    return parseLines(text)


def hideSecrets(name, value, secrets=re.compile(SECRETS)):
    """The value of a setting without its passwords. secrets - which names are secrets, None for no names"""
    if value and secrets and secrets.search(name):
        return HIDDEN
    value = _URL_PASSWORD.sub(r'\1:%s@' % HIDDEN, value)
    return _TEXT_PASSWORD.sub(r'\1=%s' % HIDDEN, value)


class ptConfig:
    """
    A configuration of a component. See the readers: fromPostgres(), fromFile() and the others.

    component - the role of the component in the deployment: 'database'. Or what else it is about: 'kernel'
    name      - 'PostgreSQL settings', 'server.yaml'. A component has each name once
    source    - how it was read: 'pg_settings', the path of a file
    node      - the ptEnvNode that it was read from
    file      - the path of the whole file. ptSuite.addConfig() attaches it to the job, so do not give a file with
                secrets
    settings  - see set()
    """

    def __init__(self, component, name, settings=None, source='', node=None, file=None, skip=(), secrets=SECRETS):
        if not isinstance(component, str) or not component.strip():
            raise ValueError("a configuration needs the role of its component: %r" % (component,))
        if not isinstance(name, str) or not name.strip():
            raise ValueError("a configuration needs a name: %r" % (name,))
        self.component = component[:64]
        self.name = name[:MAX_TEXT_LEN]
        self.source = source
        self.node = node
        self.file = file
        self._skip = tuple(skip)
        self._secrets = re.compile(secrets) if secrets else None
        self._settings = {}
        for key, value in (settings or {}).items():
            self.set(key, value)

    def set(self, name, value, unit='', default=None, origin=''):
        """
        name    - 'shared_buffers', 'server.http.port'
        value   - a text, a number or a flag
        unit    - 'MB', '8kB'
        default - True if it is the value that the software has without any configuration, False if somebody has set
                  it, None if nobody knows. The page shows the ones that are set first
        origin  - where the value comes from: 'configuration file', 'command line'
        """
        name = str(name)
        if not name.strip() or _fits(name, self._skip):
            return
        value = hideSecrets(name, _text(value).strip(), self._secrets)
        setting = {'name': name[:MAX_NAME_LEN], 'value': value[:MAX_VALUE_LEN]}
        if unit:
            setting['unit'] = str(unit)[:MAX_UNIT_LEN]
        if default is not None:
            setting['default'] = bool(default)
        if origin:
            setting['origin'] = str(origin)[:MAX_TEXT_LEN]
        self._settings[setting['name']] = setting

    def __len__(self):
        return len(self._settings)

    def __contains__(self, name):
        return name in self._settings

    def get(self, name):
        """The value as it is sent, None if there is no such setting"""
        return self._settings[name]['value'] if name in self._settings else None

    @property
    def settings(self):
        return list(self._settings.values())

    def toDict(self, file=None):
        """What the job sends. file - the uuid of the attached file"""
        settings = self.settings
        if len(settings) > MAX_SETTINGS:
            logging.warning("the configuration '%s' of '%s' has %d settings, only the first %d are sent",
                            self.name, self.component, len(settings), MAX_SETTINGS)
            settings = settings[:MAX_SETTINGS]
        found = {'component': self.component, 'name': self.name, 'source': str(self.source)[-MAX_SOURCE_LEN:],
                 'settings': settings}
        if self.node is not None:
            found['node'] = str(self.node.uuid)
        if file:
            found['file'] = str(file)
        return found

    # The readers

    @staticmethod
    def _rows(connection, query):
        """connection - of the database (psycopg, psycopg2, mysqlclient, PyMySQL), or query(sql) that returns rows"""
        if callable(connection):
            return list(connection(query))
        cursor = connection.cursor()
        try:
            cursor.execute(query)
            return list(cursor.fetchall())
        finally:
            cursor.close()

    @classmethod
    def fromPostgres(cls, connection, component='database', name='PostgreSQL settings', node=None, skip=()):
        """
        All settings of a running PostgreSQL, from pg_settings: what it really uses, with the file, the command line
        and ALTER SYSTEM together. The server tells which ones are its defaults.

        connection - of psycopg or psycopg2, or query(sql) that returns the rows
        """
        config = cls(component, name, source='pg_settings', node=node, skip=skip, secrets=None)
        for row in cls._rows(connection, "SELECT name, setting, unit, source FROM pg_settings ORDER BY name"):
            setting, value, unit, source = (row[key] for key in ('name', 'setting', 'unit', 'source')) \
                if isinstance(row, dict) else row[:4]
            # 'override' is what the server has computed itself, the block size for example
            is_default = source in ('default', 'override')
            config.set(setting, value, unit or '', is_default, '' if is_default else source)
        return config

    @classmethod
    def fromMySQL(cls, connection, component='database', name='MySQL settings', node=None, skip=()):
        """
        The global variables of a running MySQL or MariaDB. MySQL 8 tells which ones are its defaults.

        connection - of mysqlclient, PyMySQL or mysql-connector, or query(sql) that returns the rows
        """
        config = cls(component, name, source='global variables', node=node, skip=skip, secrets=None)
        try:
            rows = cls._rows(connection, "SELECT g.VARIABLE_NAME, g.VARIABLE_VALUE, i.VARIABLE_SOURCE "
                                         "FROM performance_schema.global_variables g "
                                         "LEFT JOIN performance_schema.variables_info i USING (VARIABLE_NAME) "
                                         "ORDER BY g.VARIABLE_NAME")
        except Exception as e:  # MariaDB, or no access to the schema
            logging.debug("no performance_schema, the defaults of the settings are not known: %s", e)
            rows = sorted(cls._rows(connection, "SHOW GLOBAL VARIABLES"))
        for row in rows:
            row = list(row.values()) if isinstance(row, dict) else list(row)
            source = _text(row[2]).upper() if len(row) > 2 and row[2] is not None else None
            is_default = None if source is None else source == 'COMPILED'
            origin = '' if is_default is not False else source.lower()
            config.set(_text(row[0]), row[1], default=is_default, origin=origin)
        return config

    @classmethod
    def fromRedis(cls, client, component='cache', name='Redis settings', node=None, skip=()):
        """
        client - of redis-py, or anything with config_get('*') that returns {name: value}
        """
        config = cls(component, name, source='CONFIG GET *', node=node, skip=skip)
        found = {_text(setting): value for setting, value in client.config_get('*').items()}
        for setting in sorted(found):
            config.set(setting, found[setting])
        return config

    @classmethod
    def fromDict(cls, data, component, name, source='', node=None, skip=(), secrets=SECRETS):
        """
        data - the settings, the ones inside of others get the names of all levels: 'pool.size'
        """
        config = cls(component, name, source=source, node=node, skip=skip, secrets=secrets)
        for setting, value in flatten(data).items():
            config.set(setting, value)
        return config

    @classmethod
    def fromFile(cls, path, component, name=None, format=None, node=None, skip=(), secrets=SECRETS, attach=False):
        """
        A file of settings: JSON, YAML, TOML, INI, or lines like 'name = value' (the configurations of PostgreSQL,
        Redis, nginx, the files of variables).

        name   - by default the name of the file
        format - 'json', 'yaml', 'toml', 'ini' or 'lines', by default by the end of the name of the file
        attach - True also sends the whole file to PerfTracker. Not for a file with secrets: only the settings have
                 them hidden
        """
        path = str(path)
        kind = (format or os.path.splitext(path)[1].lstrip('.')).lower()
        with open(path, encoding='utf-8', errors='replace') as file:
            text = file.read()
        try:
            data = _parse(text, kind)
        except ValueError as e:
            raise ValueError("%s: %s" % (path, e))
        config = cls(component, name or os.path.basename(path), source=path, node=node, file=path if attach else None,
                     skip=skip, secrets=secrets)
        for setting, value in data.items():
            config.set(setting, value)
        return config

    @classmethod
    def fromEnv(cls, environ, component, name='Environment variables', only=None, node=None, skip=ENV_NOISE,
                secrets=SECRETS, origin='environment variable'):
        """
        environ - {name: value}, os.environ for example, or a list of 'NAME=value'
        only    - only the variables with such names: ['APP_*', 'JAVA_OPTS']
        """
        if not isinstance(environ, dict):
            environ = dict(item.split('=', 1) if '=' in item else (item, '') for item in environ)
        config = cls(component, name, source='the variables of the process', node=node, skip=skip, secrets=secrets)
        for variable in sorted(environ):
            if only is None or _fits(variable, only):
                config.set(variable, environ[variable], origin=origin)
        return config

    @classmethod
    def fromDockerContainer(cls, container, component, name='Container', node=None, skip=(), secrets=SECRETS,
                            inspect=None):
        """
        How Docker runs a container: its image, command, variables, limits, and what its files are on. They are the
        configuration that a file for Docker Compose has.

        container - its name
        inspect   - inspect(container) returns what `docker inspect` prints, as an object. By default it runs docker
        """
        data = inspect(container) if inspect else cls._inspect(container)
        config = cls(component, name, source='docker inspect', node=node, skip=tuple(skip), secrets=secrets)
        about, host = data.get('Config') or {}, data.get('HostConfig') or {}
        # The id of the image is the build of the product, it is another one in every run. The job has the version
        config.set('image', about.get('Image'))
        for key in ('Entrypoint', 'Cmd'):
            value = about.get(key)
            if value:
                config.set(key.lower(), ' '.join(value) if isinstance(value, list) else value)
        config.set('user', about.get('User'))
        config.set('cpus', '%g' % (host['NanoCpus'] / 1e9) if host.get('NanoCpus') else 'unlimited')
        config.set('cpuset', host.get('CpusetCpus'))
        config.set('memory', host.get('Memory') or 'unlimited', 'bytes' if host.get('Memory') else '')
        if host.get('MemorySwap') and host.get('MemorySwap') > 0:
            config.set('memory_and_swap', host['MemorySwap'], 'bytes')
        config.set('shm_size', host.get('ShmSize'), 'bytes')
        config.set('pids_limit', host.get('PidsLimit'))
        # Another name is the network of this run
        network = host.get('NetworkMode')
        config.set('network_mode', network if network in ('host', 'none', 'bridge') else '')
        config.set('privileged', True if host.get('Privileged') else '')
        config.set('init', True if host.get('Init') else '')
        config.set('oom_kill_disable', True if host.get('OomKillDisable') else '')
        for limit in host.get('Ulimits') or []:
            config.set('ulimit.%s' % limit.get('Name'), '%s:%s' % (limit.get('Soft'), limit.get('Hard')))
        for key, title in (('BlkioDeviceReadIOps', 'read_iops'), ('BlkioDeviceWriteIOps', 'write_iops'),
                           ('BlkioDeviceReadBps', 'read_bps'), ('BlkioDeviceWriteBps', 'write_bps')):
            for device in host.get(key) or []:
                config.set('disk.%s' % title, device.get('Rate'))
        for sysctl, value in sorted((host.get('Sysctls') or {}).items()):
            config.set('sysctl.%s' % sysctl, value)
        for path in sorted(host.get('Tmpfs') or {}):
            config.set('mount.%s' % path, 'tmpfs')
        for mount in sorted(data.get('Mounts') or [], key=lambda mount: mount.get('Destination', '')):
            # A volume, a folder of the computer and the memory are not the same disk
            config.set('mount.%s' % mount.get('Destination'), mount.get('Type'))
        variables = cls.fromEnv(about.get('Env') or [], component, skip=ENV_NOISE + tuple(skip), secrets=secrets)
        for setting in variables.settings:
            config.set('env.%s' % setting['name'], setting['value'], origin=setting.get('origin', ''))
        # The settings that are empty say nothing
        config._settings = {key: setting for key, setting in config._settings.items() if setting['value']}
        return config

    @staticmethod
    def _inspect(container):
        done = subprocess.run(['docker', 'inspect', container], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if done.returncode:
            error = done.stderr.decode('utf-8', 'replace').strip()[-500:]
            raise ValueError("docker inspect %s: %s" % (container, error))
        return json.loads(done.stdout.decode('utf-8', 'replace'))[0]

    @classmethod
    def fromKernel(cls, read=None, component='kernel', name='Kernel settings', node=None, files=None):
        """
        What the kernel of Linux does with memory, files and connections. The containers of a computer have the kernel
        of the computer, or of the virtual machine of Docker.

        read  - read(file) returns the text of a file, or raises OSError if there is none. By default it reads the
                files of this computer. For the kernel of Docker: lambda file: stack.docker('exec', name, 'cat', file)
        files - {name of the setting: file}, by default KERNEL
        """
        def local(path):
            with open(path) as file:
                return file.read()

        config = cls(component, name, source='/proc/sys', node=node, secrets=None)
        for setting, path in (files or KERNEL).items():
            try:
                value = (read or local)(path).strip()
            except Exception:  # another kernel, or no rights. A setting that nobody can read is not there
                continue
            # 'always [madvise] never' has the chosen one in brackets
            chosen = re.search(r'\[([^\]]+)\]', value)
            config.set(setting, chosen.group(1) if chosen else ' '.join(value.split()))
        return config
