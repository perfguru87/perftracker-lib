#!/usr/bin/env python

"""Checks what a suite tells about itself, and that every job has the version of the library"""

import json
import os
import pickle
import subprocess
import tempfile
import unittest
from optparse import OptionGroup, OptionParser
from unittest import mock

import perftrackerlib
from perftrackerlib import suite_info
from perftrackerlib.client import ptSuite
from perftrackerlib.containers import ptProfiles
from perftrackerlib.deployment import ptDeployment
from perftrackerlib.growth import ptGrowthSuite
from perftrackerlib.suite_info import sourceUrl, webAddress


def sent(suite):
    return json.loads(suite.toJson())


class VersionTest(unittest.TestCase):
    def test_every_report_has_it(self):
        suite = ptSuite(suite_name='s')
        self.assertEqual(sent(suite)['lib_ver'], perftrackerlib.__version__)
        suite.project_id = 1
        self.assertEqual(ptSuite._heartbeatRequest(suite)[1]['lib_ver'], perftrackerlib.__version__)

    def test_saved_job_keeps_its_own(self):
        saved = {'lib_ver': '0.1.2', 'suite_info': {'description': 'Old'}}
        suite = ptSuite(description='The uploader')
        suite.initFromJson(saved)
        self.assertEqual({key: sent(suite)[key] for key in saved}, saved)
        # A file of a library that did not tell its version
        suite = ptSuite(description='The uploader')
        suite.initFromJson({'job_title': 'old'})
        self.assertEqual(sent(suite)['lib_ver'], perftrackerlib.__version__)
        self.assertNotIn('suite_info', sent(suite))


class SuiteInfoTest(unittest.TestCase):
    def test_options(self):
        parser = OptionParser()
        parser.add_option('-n', '--number', type=int, default=5, help='how many, default %default')
        parser.add_option('--db', default='postgres://pt:qwerty@host/db', help='default: %default')
        suite = ptSuite(description='Tests of the shop', source_url='https://user:qwerty@git.example.com/shop')
        suite.addOptions(parser)
        group = OptionGroup(parser, 'More')
        group.add_option('--mode', type='choice', choices=['a', 'b'])
        group.add_option('--password', default='qwerty', help='default %default')
        group.add_option('--fast', action='store_true')
        group.add_option('--slow', action='store_true', default=False)
        group.add_option('--hidden', help='SUPPRESSHELP')
        parser.add_option_group(group)
        info = sent(suite)['suite_info']
        self.assertEqual(info['description'], 'Tests of the shop')
        self.assertEqual(info['source_url'], 'https://user:***@git.example.com/shop')
        options = {option['flags']: option for option in info['options']}
        self.assertEqual(options['-n, --number'], {'flags': '-n, --number', 'value': 'NUMBER', 'default': '5',
                                                   'help': 'how many, default 5'})
        self.assertEqual(options['--db']['default'], 'postgres://pt:***@host/db')
        self.assertEqual(options['--mode'], {'flags': '--mode', 'value': 'MODE', 'choices': ['a', 'b'],
                                             'group': 'More'})
        self.assertEqual(options['--password'], {'flags': '--password', 'value': 'PASSWORD', 'default': '***',
                                                 'help': 'default ***', 'group': 'More'})
        self.assertEqual(options['--fast'], {'flags': '--fast', 'group': 'More'})
        self.assertEqual(options['--slow'], {'flags': '--slow', 'group': 'More'})
        self.assertNotIn('--hidden', options)
        self.assertEqual(options['--pt-url']['group'], 'PerfTracker options')
        self.assertNotIn('qwerty', json.dumps(info))

    def test_profiles_and_quick(self):
        profiles = ptProfiles({'common': {'client': {'cpus': 4}}, 'external': {'monitoring': {'memory_gb': 2}},
                               'profiles': {'small': {'about': '2 vCPU', 'server': {'cpus': 2, 'disk_iops': 100}},
                                            'split': {'server': {'disk_read_iops': 500, 'disk_write_iops': 200}},
                                            'unlimited': {'server': {}}}}, default='small')
        suite = ptGrowthSuite('growth', 'rows', 100, 1000, profiles=profiles, quick={'batch': 7}, heartbeat=False,
                              description='Grows')
        with mock.patch.object(ptSuite, 'validateProjectName'), mock.patch.object(ptSuite, 'start'):
            suite.parse(['--quick'])
        info = sent(suite.suite)['suite_info']
        self.assertEqual(suite.options.batch, 7)
        self.assertEqual([o['default'] for o in info['options'] if o['flags'] == '--batch'], ['100'])
        self.assertEqual(info['profiles'], [
            {'name': 'small', 'about': '2 vCPU', 'default': True, 'containers': [
                {'cpus': 4, 'name': 'client'}, {'cpus': 2, 'disk_iops': 100, 'name': 'server'},
                {'memory_gb': 2, 'name': 'monitoring', 'external': True}]},
            {'name': 'split', 'about': '', 'containers': [
                {'cpus': 4, 'name': 'client'}, {'disk_read_iops': 500, 'disk_write_iops': 200, 'name': 'server'},
                {'memory_gb': 2, 'name': 'monitoring', 'external': True}]},
            {'name': 'unlimited', 'about': '', 'containers': [
                {'cpus': 4, 'name': 'client'}, {'name': 'server'},
                {'memory_gb': 2, 'name': 'monitoring', 'external': True}]}])
        # The parser of ptGrowthSuite has a lambda
        self.assertEqual(pickle.loads(pickle.dumps(suite.suite))._info.readOptions(), info['options'])

    def test_deployments(self):
        single, cluster = ptDeployment().add('server'), ptDeployment('cluster').add('server', instances=3)
        suite = ptSuite(deployments=[single, cluster])
        suite.setDeployment(ptDeployment(about='this one').add('server', 'Shop'))
        found = sent(suite)['suite_info']['deployments']
        self.assertEqual([(d['name'], d['about']) for d in found], [('single-node', 'this one'), ('cluster', '')])

    def test_web_address(self):
        for remote, expected in (
                ('git@github.com:user/project.git', 'https://github.com/user/project'),
                ('https://user:token@github.com/user/project.git', 'https://github.com/user/project'),
                ('http://git.local:8080/a/b/', 'http://git.local:8080/a/b'),
                ('ssh://git@git.example.com:2222/a/b.git', 'https://git.example.com/a/b'),
                ('/home/me/project', None), ('C:/project', None), ('../project', None), ('', None)):
            self.assertEqual(webAddress(remote), expected, remote)

    def test_main_file(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = os.path.realpath(folder)
            path = os.path.join(folder, 'perf', 'suite.py')
            os.mkdir(os.path.dirname(path))
            with open(path, 'w') as f:
                f.write('"""First\n    paragraph\n\nSecond"""\n')
            self.assertIsNone(sourceUrl(path))
            self.assertIsNone(sourceUrl(None))

            def git(*args):
                subprocess.run(('git', '-C', folder) + args, check=True, stdout=subprocess.DEVNULL)
            git('init', '-q')
            self.assertIsNone(sourceUrl(path))  # no remote
            git('remote', 'add', 'origin', 'git@github.com:user/shop.git')
            self.assertEqual(sourceUrl(path), 'https://github.com/user/shop')  # the file is not in git
            git('add', 'perf/suite.py')
            self.assertEqual(sourceUrl(path), 'https://github.com/user/shop/blob/HEAD/perf/suite.py')

            main = mock.Mock(__file__=path, __doc__='First\n    paragraph\n\nSecond')
            with mock.patch.object(suite_info, 'sys', mock.Mock(modules={'__main__': main})):
                self.assertEqual(sent(ptSuite())['suite_info'], {
                    'description': 'First paragraph',
                    'source_url': 'https://github.com/user/shop/blob/HEAD/perf/suite.py'})
                parser, suite = OptionParser(), ptSuite(project_name=None, heartbeat=False)
                suite.addOptions(parser)
                suite.handleOptions(parser.parse_args(['--pt-no-code'])[0])
                self.assertNotIn('source_url', sent(suite)['suite_info'])

    def test_wrong_address(self):
        for bad in ('ftp://example.com/x', 'javascript:alert(1)', 'example.com'):
            with self.assertRaises(ValueError):
                ptSuite(source_url=bad)


if __name__ == '__main__':
    unittest.main()
