#!/usr/bin/env python

"""Checks how a suite tells the deployment of the tested product"""

import json
import unittest

from perftrackerlib.client import ptHost, ptSuite, ptVM
from perftrackerlib.deployment import MAX_COMPONENTS, ptDeployment


class DeploymentTest(unittest.TestCase):
    def test_single_node(self):
        deployment = ptDeployment().add('server', 'Shop', '1.2', uses=['database']).add('database', 'PostgreSQL')
        self.assertEqual(deployment.roles, ['server', 'database'])
        self.assertEqual(deployment.toDict(), {'name': 'single-node', 'about': '', 'components': [
            {'role': 'server', 'name': 'Shop', 'version': '1.2', 'mode': 'single', 'instances': 1,
             'uses': ['database']},
            {'role': 'database', 'name': 'PostgreSQL', 'mode': 'single', 'instances': 1}]})

    def test_cluster(self):
        host = ptHost('host')
        servers = [host.addNode(ptVM('server-%d' % number, virt_type='docker')) for number in range(3)]
        deployment = ptDeployment(about='2 zones')
        deployment.add('server', 'Shop', nodes=servers, mode=ptDeployment.REPLICATED, uses=['database', 'cache'])
        deployment.add('database', 'PostgreSQL', '16.4', mode=ptDeployment.PRIMARY_REPLICA, instances=3, about='sync')
        deployment.add('cache', 'Redis', managed=True)
        found = deployment.toDict()
        self.assertEqual(found['name'], '3 server, 3 database primary replica')
        self.assertEqual(found['about'], '2 zones')
        server, database, cache = found['components']
        self.assertEqual((server['instances'], server['mode']), (3, 'replicated'))
        self.assertEqual(server['nodes'], [str(node.uuid) for node in servers])
        self.assertEqual(database, {'role': 'database', 'name': 'PostgreSQL', 'version': '16.4',
                                    'mode': 'primary_replica', 'instances': 3, 'about': 'sync'})
        self.assertEqual(cache, {'role': 'cache', 'name': 'Redis', 'mode': 'single', 'instances': 1, 'managed': True})
        self.assertEqual(ptDeployment('3 x 3').add('server', instances=3).toDict()['name'], '3 x 3')

    def test_software_of_the_node(self):
        # The suite learns the versions after it has described the deployment
        database, server = ptVM('database'), ptVM('server')
        deployment = ptDeployment().add('database', nodes=[database]).add('server', 'Shop', nodes=[server])
        deployment.add('cache', nodes=[ptVM('cache')])
        database.software = {'PostgreSQL': '16.4', 'pgbouncer': '1.2'}
        server.software = {'Go': '1.25', 'Shop': '7'}
        components = deployment.toDict()['components']
        self.assertEqual([(c.get('name'), c.get('version')) for c in components],
                         [('PostgreSQL', '16.4'), ('Shop', '7'), (None, None)])

    def test_mistakes(self):
        deployment = ptDeployment().add('server', uses=['database'])
        with self.assertRaisesRegex(ValueError, "'server' uses 'database'"):
            deployment.toDict()
        for message, kwargs in (("has the role 'server' already", {'role': 'server'}),
                                ("the role of a component", {'role': ''}),
                                ("the role of a component", {'role': 'x' * 65}),
                                ("the mode of 'database'", {'role': 'database', 'mode': 'ha'}),
                                ("the instances of 'database'", {'role': 'database', 'instances': 0}),
                                ("the instances of 'database'", {'role': 'database', 'instances': True})):
            with self.assertRaisesRegex(ValueError, message):
                deployment.add(**kwargs)
        for number in range(MAX_COMPONENTS - 1):
            deployment.add('role %d' % number)
        with self.assertRaisesRegex(ValueError, "at most 64 components"):
            deployment.add('one more')

    def test_job(self):
        suite = ptSuite(suite_name='suite', project_name='Test')
        self.assertIsNone(json.loads(suite.toJson()).get('deployment'))
        deployment = ptDeployment().add('server')
        suite.setDeployment(deployment)
        deployment.add('database')  # it is read when the job is sent
        job = json.loads(suite.toJson())
        self.assertEqual([c['role'] for c in job['deployment']['components']], ['server', 'database'])
        self.assertFalse([key for key in job if key.startswith('_')])
        suite.setDeployment(None)
        self.assertIsNone(json.loads(suite.toJson()).get('deployment'))


if __name__ == '__main__':
    unittest.main()
