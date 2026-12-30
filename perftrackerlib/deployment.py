#!/usr/bin/env python

"""
How the tested product is laid out: its parts, how many instances of each run, in which mode, and on which nodes of
the environment. One server with one database and a cluster of them give other results, so PerfTracker keeps the
deployment of each job, shows it on the page of the job, and tells what differs in a comparison. On the page
'Suites', the runs of another deployment are another suite.

    deployment = ptDeployment("3 servers, database with replicas", about="2 availability zones")
    deployment.add("balancer", "nginx", "1.27", uses=["server"])
    deployment.add("server", "Shop", instances=3, mode=ptDeployment.REPLICATED, nodes=servers,
                   uses=["database", "cache"])
    deployment.add("database", "PostgreSQL", "16.4", instances=3, mode=ptDeployment.PRIMARY_REPLICA, nodes=databases,
                   about="synchronous replication")
    deployment.add("cache", "Redis", managed=True)        # a service of the cloud, nobody here knows its limits
    suite.setDeployment(deployment)                       # suite is a ptSuite

`nodes` are ptEnvNode of the job. A component without a name and a version takes them from the `software` of its first
node. ptGrowthSuite.describe() makes the deployment of a suite with profiles by itself: each container is a component.

The three things that PerfTracker keeps about where a job ran:

    the environment     ptHost, ptVM and the profile of the limits: what the computers and the containers have
    the deployment      this file: the parts of the product on them
    the configuration   perftrackerlib.configs: the settings of each part
"""

__author__ = "perfguru87@gmail.com"
__copyright__ = "Copyright 2026, The PerfTracker project"
__license__ = "MIT"

MAX_COMPONENTS = 64
MAX_NAME_LEN = 64
MAX_SOFTWARE_LEN = 128
MAX_ABOUT_LEN = 512


class ptDeployment:
    # One instance
    SINGLE = 'single'
    # Equal instances that do not know each other, behind a balancer
    REPLICATED = 'replicated'
    # One instance takes the writes, the others copy it and can answer reads
    PRIMARY_REPLICA = 'primary_replica'
    # The instances agree with each other, and each of them takes writes
    CLUSTER = 'cluster'
    # Each instance, or each group of them, has a part of the data
    SHARDED = 'sharded'
    MODES = (SINGLE, REPLICATED, PRIMARY_REPLICA, CLUSTER, SHARDED)

    def __init__(self, name=None, about=''):
        """
        name  - 'single-node', '3 servers and a database cluster'. By default it is made from the components
        about - more in words
        """
        self.name = name
        self.about = about
        self._components = []

    def add(self, role, name='', version='', mode=SINGLE, instances=None, nodes=(), uses=(), managed=False, about=''):
        """
        Adds a part of the product, or the load client. Returns the deployment, so the calls can follow each other.

        role      - what it does: 'server', 'database', 'cache', 'balancer', 'client'. Each role is there once
        name      - the software: 'PostgreSQL'
        version   - its version
        mode      - how the instances work together, one of MODES
        instances - how many run, with the replicas and the shards. By default the number of the nodes, at least 1
        nodes     - the ptEnvNode that it runs on
        uses      - the roles that it sends its requests to
        managed   - True if somebody else runs it, a service of a cloud for example
        about     - more in words: 'synchronous replication'
        """
        nodes = list(nodes)
        instances = max(len(nodes), 1) if instances is None else instances
        if not isinstance(role, str) or not role.strip() or len(role) > MAX_NAME_LEN:
            raise ValueError("the role of a component must be a text of at most %d characters: %r" %
                             (MAX_NAME_LEN, role))
        if any(component['role'] == role for component in self._components):
            raise ValueError("the deployment has the role '%s' already" % role)
        if mode not in self.MODES:
            raise ValueError("the mode of '%s' must be one of %s: %r" % (role, ', '.join(self.MODES), mode))
        if type(instances) is not int or instances < 1:
            raise ValueError("the instances of '%s' must be a number from 1: %r" % (role, instances))
        if len(self._components) >= MAX_COMPONENTS:
            raise ValueError("a deployment has at most %d components" % MAX_COMPONENTS)
        self._components.append({'role': role, 'name': name, 'version': version, 'mode': mode, 'instances': instances,
                                 'nodes': nodes, 'uses': list(uses), 'managed': bool(managed), 'about': about})
        return self

    @property
    def roles(self):
        return [component['role'] for component in self._components]

    def _describe(self):
        """A name from the components: 'single-node', or '3 server, database primary_replica x3'"""
        many = [c for c in self._components if c['instances'] > 1 or c['mode'] != self.SINGLE]
        if not many:
            return 'single-node'
        parts = []
        for c in many:
            mode = '' if c['mode'] in (self.SINGLE, self.REPLICATED) else ' %s' % c['mode'].replace('_', ' ')
            parts.append('%d %s%s' % (c['instances'], c['role'], mode))
        return ', '.join(parts)[:MAX_NAME_LEN]

    def toDict(self):
        """What the job sends. Raises ValueError if a component uses a role that is not there"""
        roles = set(self.roles)
        components = []
        for c in self._components:
            unknown = [role for role in c['uses'] if role not in roles]
            if unknown:
                raise ValueError("'%s' uses '%s', but the deployment has no component with this role" %
                                 (c['role'], unknown[0]))
            name, version = c['name'], c['version']
            # The suite sets the software of a node when it knows it, often after the deployment is described
            software = getattr(c['nodes'][0], 'software', None) if c['nodes'] else None
            if not name and software:
                name, found = next(iter(software.items()))
                version = version or found
            elif name and not version and software:
                version = software.get(name, '')
            component = {'role': c['role'], 'name': str(name or '')[:MAX_SOFTWARE_LEN],
                         'version': str(version or '')[:MAX_SOFTWARE_LEN], 'mode': c['mode'],
                         'instances': c['instances'],
                         'nodes': [str(node.uuid) for node in c['nodes']], 'uses': c['uses'], 'managed': c['managed'],
                         'about': c['about'][:MAX_ABOUT_LEN]}
            components.append({key: value for key, value in component.items() if value or key in ('role', 'mode')})
        return {'name': (self.name or self._describe())[:MAX_NAME_LEN], 'about': self.about[:MAX_ABOUT_LEN],
                'components': components}
