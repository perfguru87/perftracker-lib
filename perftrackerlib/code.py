#!/usr/bin/env python

"""
The source code of a suite, for PerfTracker: people see how a rule is configured, and what a command of a test runs.

ptSuite sends it with the first upload, and again if there is more of it: one file for the whole job. It has

    files   - the Python files of the suite that are loaded, and the scripts of the load tool with what they import
    charts  - for each line of a chart, the places in the files where its rules are written: 'slower', 'scaling' and
              so on, 'expect: CPU: client: throttled' for a ptExpect, and 'test' for the ptStep and ptResult themselves
    scripts - the paths of the scripts as the commands of the tests have them: /scripts/get.js in the container client

Only the files of the git checkout of the suite are sent, or of the folder of its main file if it is in no checkout.
Installed packages are not. The full paths of this computer are hidden, see perftrackerlib.redact. The option
--pt-no-code sends nothing. A text in quotes that is assigned to a name like `password` or `token` becomes ***.

A suite needs to do nothing for it. If its load tool is not ptK6, then it can tell about the script:

    suite.code.addScript("clients/main.py", seen="/app/main.py", container="perf_client")
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import ast
import hashlib
import importlib.util
import itertools
import json
import logging
import os
import re
import subprocess
import sys
import sysconfig
import tempfile
import time
import weakref

from perftrackerlib.redact import ptRedact

VERSION = 1
FILENAME = 'code.json'
KIND = 'source'
# As long as the results: nobody can read the rules of an old job without it
TTL_DAYS = 3650
MAX_FILE_SIZE = 512 * 1024
MAX_TOTAL_SIZE = 4 * 1024 * 1024
MAX_FILES = 200
# The functions between the suite and this library
MAX_FRAMES = 4

LANGUAGES = {'.py': 'python', '.js': 'javascript', '.mjs': 'javascript', '.cjs': 'javascript', '.ts': 'javascript',
             '.sh': 'shell', '.yaml': 'yaml', '.yml': 'yaml', '.json': 'json', '.rs': 'rust', '.go': 'go'}

_LIBRARY = os.path.dirname(os.path.abspath(__file__)) + os.sep
_INSTALLED = ('site-packages', 'dist-packages')
_STANDARD = tuple(os.path.realpath(sysconfig.get_path(name)) + os.sep for name in ('stdlib', 'platstdlib'))
# password = "abc", "token": "abc". A name of a variable and a template have no quotes or have braces
_SECRET = re.compile(r"""((?:token|password|passwd|secret|api_?key|credential)s?['"]?\s*[:=]\s*(['"]))"""
                     r"""(?!\2)[^'"\n{}$]+(?=\2)""", re.IGNORECASE)
_JS_IMPORT = re.compile(r"""(?:\bfrom|\bimport|\brequire)\s*\(?\s*['"](\.{1,2}/[^'"]+)['"]""")

# The arguments of ptStep and ptResult that a rule comes from
ARGUMENTS = {
    'expected': ('expected', 'threshold', 'strict', 'tolerance'),
    'slower': ('slower', 'because'),
    'errors_allowed': ('errors_allowed', 'because'),
    'variation': ('variation', 'because'),
    'speedup': ('speedup',),
    'limit': ('limit',),
    'scaling': ('scaling',),
    'connections': ('connections',),
}

# {(container, path as the load tool sees it): path on this computer}, of all load tools of this process
_scripts = {}


def here():
    """
    Where the suite has called this library: [(file, line, column, module)], the innermost function first. It is only
    remembered now, ptCode reads the files later
    """
    found, frame = [], sys._getframe(1)
    while frame is not None and len(found) < MAX_FRAMES:
        name = frame.f_code.co_filename
        # The __init__() of a dataclass has no file
        if not name.startswith((_LIBRARY, '<')) and os.path.basename(name) != 'dataclasses.py':
            line, column = frame.f_lineno, None
            if hasattr(frame.f_code, 'co_positions'):  # Python 3.11
                place = next(itertools.islice(frame.f_code.co_positions(), frame.f_lasti // 2, None), None)
                if place and place[0]:
                    line, column = place[0], place[2]
            found.append((name, line, column, frame.f_globals.get('__name__')))
        frame = frame.f_back
    return found


def usedScript(path, seen=None, container=None):
    """A load tool runs this script. path - on this computer, seen - in the command of the test"""
    _scripts.setdefault((container or '', str(seen or path)), os.path.abspath(path))


def mountedPath(container, path):
    """The path on this computer of a file in a container, or None if it is not in a mounted folder"""
    try:
        done = subprocess.run(['docker', 'inspect', '-f', '{{json .Mounts}}', container], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=10, check=True)
        mounts = json.loads(done.stdout.decode()) or []
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    for mount in sorted(mounts, key=lambda m: -len(m.get('Destination') or '')):
        inside, source = (mount.get('Destination') or '').rstrip('/'), mount.get('Source') or ''
        if inside and (path + '/').startswith(inside + '/'):
            for prefix in ('', '/host_mnt'):  # Docker Desktop shows the folders of the computer there
                if source.startswith(prefix):
                    found = source[len(prefix):] + path[len(inside):]
                    if os.path.isfile(found):
                        return found
            return None
    return None


class _Source:
    """A file as it was when it was read for the first time: a long run must not mix its lines with later changes"""

    def __init__(self, path):
        self.path = path
        with open(path, encoding='utf-8', errors='replace') as f:
            self.text = f.read()
        self._tree = None

    @property
    def tree(self):
        if self._tree is None:
            try:
                self._tree = ast.parse(self.text)
            except (SyntaxError, ValueError):
                self._tree = ast.Module(body=[], type_ignores=[])
            for node in ast.walk(self._tree):
                for child in ast.iter_child_nodes(node):
                    child.parent = node
        return self._tree

    def call(self, line, column):
        """The call that begins there"""
        calls = [n for n in ast.walk(self.tree) if isinstance(n, ast.Call) and n.lineno <= line <= n.end_lineno]
        exact = [n for n in calls if n.lineno == line and (column is None or n.col_offset == column)]
        # Of get().first(), both begin at the same place, and the whole one is meant. Else the smallest one around
        if exact and column is not None:
            return max(exact, key=lambda n: (n.end_lineno, n.end_col_offset))
        return min(exact or calls, key=lambda n: n.end_lineno - n.lineno, default=None)


def _around(node, *kinds):
    while node is not None and not isinstance(node, kinds):
        node = getattr(node, 'parent', None)
    return node


def _isForwarded(call):
    """def _expect(*args, **kwargs): return ptExpect(*args, **kwargs). The rule is written where _expect() is used"""
    function = _around(call, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
    if function is None:
        return False
    a = function.args
    names = {arg.arg for arg in a.args + a.kwonlyargs + getattr(a, 'posonlyargs', []) + [a.vararg, a.kwarg] if arg}
    values = [v.value if isinstance(v, ast.Starred) else v for v in call.args] + [k.value for k in call.keywords]
    return bool(values) and all(isinstance(v, ast.Name) and v.id in names for v in values)


class ptCode:
    def __init__(self, suite):
        # The suite has this object. With a cycle, `del suite` would not end the job at once
        self._suite = weakref.ref(suite)
        self._sources = {}   # {path: _Source or None}
        self._charts = {}    # {(group, tag): {rule: [(path, line, end, name)]}}
        self._scripts = {}   # like the one of the module
        self._sent = None    # hash of what the server has
        self._off = False
        self._tried = float('-inf')

    def __getstate__(self):
        # The job belongs to the process that has made the suite, see ptSuite
        return {**self.__dict__, '_sources': {}, '_suite': None, '_off': True}

    # What the suite tells

    def off(self):
        self._off = True

    def addScript(self, path, seen=None, container=None):
        """
        The code of a program that makes the load, with what it imports if it is JavaScript.

        path      - the file on this computer
        seen      - its path in the command line of the tests (ptTest.cmdline), by default the same
        container - the name of the container in the command line, if the program runs in one
        """
        self._scripts[(container or '', str(seen or path))] = os.path.abspath(path)

    def hasChart(self, group, tag):
        return self._off or (group, tag) in self._charts

    def addRules(self, group, tag, places, values=None):
        """
        places - {rule: [here(), ...]}: where the rule itself is written, then where the test uses it
        values - {argument: value}, to choose from several constants in one call
        """
        if self._off:
            return
        try:
            found = self._charts.setdefault((group, tag), {})
            for rule, calls in places.items():
                all_places = []
                for frames in calls:
                    all_places += self._resolve(frames, rule, values or {})
                if all_places:
                    # Where the rule is written goes first, where the test uses it is the last
                    found[rule] = list(dict.fromkeys(all_places))
        except Exception as e:  # nobody needs the code more than the results
            logging.debug("the code of the test '%s' is not known: %s" % (tag, e))

    # Places

    def _source(self, path):
        path = os.path.abspath(path)
        if path not in self._sources:
            try:
                self._sources[path] = _Source(path) if os.path.getsize(path) <= MAX_FILE_SIZE else None
            except OSError:
                self._sources[path] = None
        return self._sources[path]

    def _resolve(self, frames, rule, values):
        """The places of a call: the constants with the numbers, then the call itself"""
        for number, (path, line, column, module) in enumerate(frames or ()):
            source = self._source(path)
            if source is None:
                continue
            call = source.call(line, column)
            if call is None:
                return [(source.path, line, line, '')]
            if _isForwarded(call) and number + 1 < len(frames):
                continue
            names = self._constants(call, ARGUMENTS[rule]) if rule in ARGUMENTS else []
            found = [self._definition(module, source, name, values) for name in names]
            return [place for place in found if place] + [self._place(source, call)]
        return []

    @staticmethod
    def _place(source, node):
        """The whole statement of X = f(...), and the name X"""
        parent = getattr(node, 'parent', None)
        while isinstance(parent, ast.IfExp):  # X = f(...) if f else None
            node, parent = parent, getattr(parent, 'parent', None)
        if isinstance(parent, (ast.Assign, ast.AnnAssign)) and parent.value is node:
            node = parent
        targets = getattr(node, 'targets', None) or [getattr(node, 'target', None)]
        name = targets[0].id if isinstance(targets[0], ast.Name) else ''
        return source.path, node.lineno, node.end_lineno, name

    def _constants(self, call, arguments):
        """The names in the arguments of the rule, also in **expecting(slower=SLOWER)"""
        names = []
        for keyword in call.keywords:
            value = keyword.value
            if keyword.arg is None and isinstance(value, ast.Call):
                names += self._constants(value, arguments)
            elif keyword.arg is None or keyword.arg in arguments:
                names += [n.id for n in ast.walk(value) if isinstance(n, ast.Name)]
        return list(dict.fromkeys(names))

    def _definition(self, module, source, name, values, depth=0):
        """Where a constant of a module is written, also if the module has imported it"""
        value = getattr(sys.modules.get(module), name, None)
        if isinstance(value, dict) and any(key in value and value[key] != values[key] for key in values):
            return None  # GROWING if it grows else STEADY: this result has the other one
        for node in ast.walk(source.tree):
            if _around(getattr(node, 'parent', None), ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda):
                continue
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(target, ast.Name) and target.id == name for target in targets):
                    return source.path, node.lineno, node.end_lineno, name
            elif isinstance(node, ast.ImportFrom) and depth < 5:
                for alias in node.names:
                    if (alias.asname or alias.name) == name:
                        return self._imported(module, node, alias.name, values, depth)
        return None

    def _imported(self, module, node, name, values, depth):
        package = getattr(sys.modules.get(module), '__package__', None)
        target = importlib.util.resolve_name('.' * node.level + (node.module or ''), package) if node.level \
            else node.module
        path = getattr(sys.modules.get(target), '__file__', None)
        source = self._source(path) if path and path.endswith('.py') and not self._isInstalled(path) else None
        return self._definition(target, source, name, values, depth + 1) if source else None

    # Files

    @staticmethod
    def _isInstalled(path):
        if any(part in _INSTALLED for part in path.split(os.sep)):
            return True
        return os.path.realpath(path).startswith((os.path.realpath(_LIBRARY) + os.sep,) + _STANDARD)

    @staticmethod
    def _root():
        """The checkout of the main file of the process, or its folder"""
        main = getattr(sys.modules.get('__main__'), '__file__', None)
        folder = os.path.dirname(os.path.realpath(main)) if main else os.path.realpath(os.getcwd())
        return ptRedact._checkout(folder) or folder

    def _collect(self, root):
        """All files, the most important ones first: {path: _Source}"""
        def isOwn(path):
            return os.path.realpath(path).startswith(root.rstrip(os.sep) + os.sep) and not self._isInstalled(path)

        paths = [place[0] for rules in self._charts.values() for places in rules.values() for place in places]
        scripts = list({**_scripts, **self._scripts}.values())
        for path in scripts:  # the list grows while it goes
            source = self._source(path) if path.endswith(('.js', '.mjs', '.cjs', '.ts')) else None
            for name in _JS_IMPORT.findall(source.text) if source else ():
                imported = os.path.normpath(os.path.join(os.path.dirname(path), name))
                if imported not in scripts:
                    scripts.append(imported)
        modules = [getattr(module, '__file__', None) for module in list(sys.modules.values())]
        paths += scripts + sorted(p for p in modules if isinstance(p, str) and p.endswith('.py') and isOwn(p))
        found, size = {}, 0
        for path in dict.fromkeys(map(os.path.abspath, paths)):
            source = self._source(path)
            if source is None or self._isInstalled(path) or not source.text.strip():
                continue
            size += len(source.text)
            if len(found) >= MAX_FILES or size > MAX_TOTAL_SIZE:
                logging.debug("the code of the suite is too big, some files are not sent")
                break
            found[path] = source
        return found

    def data(self):
        """What the server gets, None if there is nothing to show"""
        root = self._root()
        redact = self._suite().redact or ptRedact()
        files = self._collect(root)
        numbers = {path: number for number, path in enumerate(files)}

        def shown(path):
            real = os.path.realpath(path)
            inside = real.startswith(root.rstrip(os.sep) + os.sep)
            return os.path.relpath(real, root).replace(os.sep, '/') if inside else redact.text(path)

        def places(found):
            return [[numbers[path], line, end, name] for path, line, end, name in found if path in numbers]

        charts = [{'group': group or '', 'tag': tag or '',
                   'rules': {rule: places(found) for rule, found in rules.items() if places(found)}}
                  for (group, tag), rules in self._charts.items()]
        scripts = [{'container': container, 'seen': redact.text(seen), 'file': numbers[path]}
                   for (container, seen), path in {**_scripts, **self._scripts}.items() if path in numbers]
        charts = [chart for chart in charts if chart['rules']]
        if not charts and not scripts:
            return None
        return {'version': VERSION, 'charts': charts, 'scripts': scripts, 'files': [
            {'path': shown(path), 'language': LANGUAGES.get(os.path.splitext(path)[1].lower(), ''),
             'text': _SECRET.sub(r'\1***', redact.text(source.text))} for path, source in files.items()]}

    def upload(self, every=0):
        """Sends the code if the server does not have it, at most once in so many seconds. Never breaks a run"""
        if self._off or (every and time.monotonic() < self._tried + every):
            return
        self._tried = time.monotonic()
        path = None
        try:
            data = self.data()
            text = json.dumps(data, ensure_ascii=False)
            digest = hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()
            if data is None or digest == self._sent:
                return
            with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8',
                                             errors='replace') as f:
                path = f.name
                f.write(text)
            sent = self._suite().attachFile(path, "Source code of the suite", filename=FILENAME, inline=False,
                                            kind=KIND, mime='application/json', ttl_days=TTL_DAYS)
            if sent is None:
                self._off = True  # there is no server, or it stores no files
            self._sent = digest
        except Exception as e:
            self._off = True
            logging.info("the code of the suite is not in perftracker, it needs a server since 1.0.0-alpha.21: %s" % e)
        finally:
            if path:
                os.unlink(path)
