#!/usr/bin/env python

"""
What a suite is, for the page of the suite in PerfTracker: the description, a link to the source code, the options of
the command line, and all profiles of the limits and deployments that the suite can run with. A job tells which ones it
ran with, and this tells what else there is.

ptSuite sends it with every upload, and most of it is found without any help:

    description - by default the first paragraph of the docstring of the main file
    source_url  - by default the page of the main file in GitHub or GitLab, from the remote 'origin' of the git checkout
    options     - of the parser that ptSuite.addOptions() got
    profiles    - ptGrowthSuite sends its ptProfiles
    deployments - the one of the job, and the ones that the suite names

A suite can tell more:

    suite = ptSuite(..., description="Load tests of the shop", source_url="https://git.example.com/shop/perf")
    suite.setKnownProfiles(profiles)                       # ptProfiles
    suite.setKnownDeployments([single, cluster])           # ptDeployment

Secrets never leave the computer: the default value of an option like --password is sent as '***', the same as a
password in an address. The option --pt-no-code sends no link to the source code.
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

import inspect
import logging
import optparse
import os
import re
import subprocess
import sys

from perftrackerlib.code import ptCode
from perftrackerlib.configs import hideSecrets
from perftrackerlib.redact import ptRedact

# The server takes no more
MAX_OPTIONS = 300
MAX_CHOICES = 100
MAX_PROFILES = 64
MAX_CONTAINERS = 64
MAX_DEPLOYMENTS = 64
MAX_NAME_LEN = 64
MAX_FLAGS_LEN = 128
MAX_VALUE_LEN = 512
MAX_HELP_LEN = 2048
MAX_ABOUT_LEN = 512
MAX_DESCRIPTION_LEN = 4096
MAX_URL_LEN = 1024

LIMITS = ('cpus', 'memory_gb', 'disk_mbps')


def webAddress(remote):
    """The web page of a git remote, without a user and a password. None if it has none, a folder for example"""
    found = re.match(r'(?:https?|ssh|git)://(?:[^/@]*@)?([^/:]+)(:\d+)?/(.+)$', remote)
    if found:
        host, port, path = found.groups()
        # The port of ssh is not the one of the web site
        port = port if port and remote.startswith('http') else ''
        scheme = 'http' if remote.startswith('http://') else 'https'
    else:
        found = re.match(r'(?:[^/@:]+@)?([^/:@]{2,}):(?!/)(.+)$', remote)  # git@github.com:user/project.git
        if not found:
            return None
        (host, path), port, scheme = found.groups(), '', 'https'
    path = re.sub(r'\.git$', '', path.strip('/'))
    return '%s://%s%s/%s' % (scheme, host, port, path) if path else None


def _git(folder, *args):
    done = subprocess.run(('git', '-C', folder) + args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10,
                          check=True)
    return done.stdout.decode('utf-8', 'replace').strip()


def _mainFile():
    """The main file of the process, None for a console and for an installed program like pytest"""
    path = getattr(sys.modules.get('__main__'), '__file__', None)
    if not path or not os.path.isfile(path) or ptCode._isInstalled(os.path.abspath(path)):
        return None
    return os.path.realpath(path)


def sourceUrl(path):
    """The page of a file of a git checkout, or of its repository. None if there is no such page"""
    try:
        root = path and ptRedact._checkout(os.path.dirname(path))
        address = root and webAddress(_git(root, 'remote', 'get-url', 'origin'))
        if not address:
            return None
        name = _git(root, 'ls-files', '--full-name', '--', path)
    except (OSError, subprocess.SubprocessError):
        return None
    host = address.split('/')[2]
    # HEAD is the main branch. The current commit may be only on this computer
    middle = '/blob/HEAD/' if 'github' in host else '/-/blob/HEAD/' if 'gitlab' in host else None
    return address + middle + name if middle and name else address


class ptSuiteInfo:
    def __init__(self, description=None, source_url=None):
        # The server refuses a job with another one, so say it before the tests run
        if source_url and not re.match(r'https?://', source_url):
            raise ValueError("source_url must begin with http:// or https://, but it is %r" % source_url)
        self.description = description
        self.source_url = source_url
        self.no_source = False  # --pt-no-code
        self._parser = None
        self._options = None
        self._profiles = []
        self._deployments = []
        self._found = None  # (description, source_url) of the main file

    def __getstate__(self):
        self.readOptions()
        return {**self.__dict__, '_parser': None}  # a parser can have functions that can't be copied

    def setParser(self, parser):
        self._parser, self._options = parser, None

    def setProfiles(self, profiles):
        """profiles - ptProfiles, or a list of {'name': 'small', 'about': '2 vCPU', 'containers': [...]}"""
        found = []
        for profile in profiles or ():
            if isinstance(profile, dict):
                found.append(profile)
                continue
            profile = profiles[profile]
            containers = []
            for section, external in ((profile.containers, False), (profile.external, True)):
                for name, limits in section.items():
                    row = {key: getattr(limits, key) for key in LIMITS if getattr(limits, key)}
                    row.update(limits.diskIops())
                    row['name'] = name[:MAX_NAME_LEN]
                    if external:
                        row['external'] = True
                    containers.append(row)
            row = {'name': profile.name[:MAX_NAME_LEN], 'about': profile.about[:MAX_ABOUT_LEN],
                   'containers': containers[:MAX_CONTAINERS]}
            if profile.name == profiles.default:
                row['default'] = True
            found.append(row)
        self._profiles = found[:MAX_PROFILES]

    def setDeployments(self, deployments):
        self._deployments = list(deployments or ())

    # The command line

    def readOptions(self):
        """
        Reads the options once. The suite adds options after ptSuite.addOptions(), so it is done when the command line
        is parsed, or later. Changed defaults (--quick of ptGrowthSuite) must not be there yet
        """
        if self._options is None and self._parser is not None:
            try:
                self._options = self._describeOptions(self._parser)
            except Exception as e:  # nobody needs the options more than the results
                logging.debug("the options of the suite are not known: %s" % e)
                self._options = []
        return self._options or []

    @staticmethod
    def _describeOptions(parser):
        found = []
        groups = [('', parser.option_list)] + [(g.title or '', g.option_list) for g in parser.option_groups]
        for title, options in groups:
            for option in options:
                if option.action in ('help', 'version') or option.help == optparse.SUPPRESS_HELP:
                    continue
                names = list(option._short_opts) + list(option._long_opts)
                default = parser.defaults.get(option.dest) if option.dest else None
                text = '' if default is None else str(default)
                row = {'flags': ', '.join(names)[:MAX_FLAGS_LEN]}
                if option.takes_value():
                    row['value'] = (option.metavar or option.dest or '').upper()[:MAX_NAME_LEN]
                # A flag that is off by default needs no words
                text = hideSecrets(names[-1].lstrip('-'), text)
                if text and (option.takes_value() or default):
                    row['default'] = text[:MAX_VALUE_LEN]
                if option.choices:
                    row['choices'] = [str(choice)[:MAX_VALUE_LEN] for choice in option.choices][:MAX_CHOICES]
                if option.help:
                    row['help'] = option.help.replace('%default', text or 'none')[:MAX_HELP_LEN]
                if title:
                    row['group'] = title[:MAX_NAME_LEN]
                found.append(row)
        return found[:MAX_OPTIONS]

    # The main file

    def _ofMainFile(self):
        if self._found is None:
            path = _mainFile()
            doc = inspect.cleandoc(getattr(sys.modules.get('__main__'), '__doc__', None) or '') if path else ''
            paragraph = ' '.join(doc.strip().split('\n\n')[0].split())
            self._found = paragraph, None if self.no_source or self.source_url else sourceUrl(path)
        return self._found

    def toDict(self, deployment=None):
        """What the job sends. deployment - the one of the job, as a dict"""
        description, source_url = self._ofMainFile()
        description = self.description if self.description is not None else description
        source_url = self.source_url or (None if self.no_source else source_url)
        deployments = []
        for known in [deployment] + self._deployments:
            known = known.toDict() if hasattr(known, 'toDict') else known
            if known and known['name'] not in [d['name'] for d in deployments]:
                # The nodes belong to the job
                deployments.append({**known, 'components': [{k: v for k, v in c.items() if k != 'nodes'}
                                                            for c in known.get('components', ())]})
        info = {'description': description[:MAX_DESCRIPTION_LEN],
                'source_url': hideSecrets('', source_url or '')[:MAX_URL_LEN], 'options': self.readOptions(),
                'profiles': self._profiles, 'deployments': deployments[:MAX_DEPLOYMENTS]}
        return {key: value for key, value in info.items() if value}
