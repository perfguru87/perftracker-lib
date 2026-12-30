#!/usr/bin/env python

"""Checks the containers of a performance test and their collectors, without Docker"""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from perftrackerlib import stack as module
from perftrackerlib.containers import ptDockerException, ptLimits, ptProfile
from perftrackerlib.guards import logErrorTimes
from perftrackerlib.metrics.collectors import composeFile
from perftrackerlib.stack import ptDockerStack, ptNotReady

BEGIN = datetime(2026, 12, 26, 8, 0, 0, tzinfo=timezone.utc)


class Stack(ptDockerStack):
    """Remembers the commands. `answers` are the outputs by the first words of a command, an exception is raised"""

    def __init__(self, work, has_data=False, **kwargs):
        profile = ptProfile("small", containers={"server": ptLimits(cpus=1), "database": ptLimits(cpus=2)})
        super().__init__("my-perf", "my_perf_%s", ["compose.yaml"], work, profile, volume="database", **kwargs)
        self.commands, self.answers, self.has_data = [], {}, has_data

    def docker(self, *args):
        command = " ".join(str(arg) for arg in args)
        self.commands.append(command)
        for start, answer in self.answers.items():
            if start in command:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return ""

    def hasData(self):
        return self.has_data


class StackTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = folder.name
        docker = mock.patch.object(module, "ptDocker")
        docker.start()
        self.addCleanup(docker.stop)

    def stack(self, **kwargs):
        stack = Stack(self.work, **kwargs)
        self.addCleanup(stack._lock.close)
        return stack

    def test_only_one_run(self):
        self.stack()
        with self.assertRaisesRegex(ptDockerException, "another performance test is running"):
            self.stack()

    def test_data_of_an_earlier_run_is_never_lost_by_accident(self):
        stack = self.stack(has_data=True)
        with self.assertRaisesRegex(ptDockerException, "--existing-db continues with it"):
            stack.prepare()
        stack.prepare(existing_db=True)
        self.assertNotIn("volume rm", " ".join(stack.commands))
        stack.prepare(new_db=True)
        self.assertIn("volume rm my-perf_database", stack.commands)

    def test_no_data_to_continue_with(self):
        with self.assertRaisesRegex(ptDockerException, "there is no database of an earlier run"):
            self.stack().prepare(existing_db=True)

    def test_limits(self):
        stack = self.stack()
        stack.prepare()
        stack.compose("up", "-d")
        limits = os.path.join(os.path.abspath(self.work), "compose.limits.json")
        self.assertIn("-f %s up -d" % limits, stack.commands[-1])
        with open(limits) as f:
            self.assertEqual(set(json.load(f)["services"]), {"server", "database"})

    def test_configs(self):
        stack = self.stack()
        about = {"Config": {"Image": "shop", "Env": ["APP_POOL=20", "APP_TOKEN=abc", "BUILD=7"]},
                 "HostConfig": {"NanoCpus": 2000000000}}
        stack.answers = {"inspect my_perf_server": json.dumps([about]),
                         "inspect my_perf_database": ptDockerException("No such container"),
                         "cat /proc/sys/vm/swappiness": "60", "cat ": ptDockerException("No such file")}
        node = mock.Mock()
        with self.assertLogs(level="WARNING") as logs:
            server, kernel = stack.configs({"server": node}, skip=["env.BUILD"])
        self.assertIn("no configuration of the container of the database", logs.output[0])
        self.assertEqual((server.component, server.name, server.node), ("server", "Container", node))
        self.assertEqual({setting["name"]: setting["value"] for setting in server.settings},
                         {"image": "shop", "cpus": "2", "memory": "unlimited", "env.APP_POOL": "20",
                          "env.APP_TOKEN": "***"})
        self.assertEqual((kernel.component, kernel.settings), ("kernel", [{"name": "vm.swappiness", "value": "60"}]))
        self.assertIn("exec my_perf_server cat /proc/sys/vm/swappiness", stack.commands)
        self.assertEqual([config.component for config in stack.configs(kernel=False)], ["server"])
        # No container runs: no kernel to read
        stack.answers = {"inspect": ptDockerException("No such container")}
        self.assertEqual(stack.configs(), [])

    def test_port_is_asked_again_after_a_restart(self):
        stack = self.stack()
        stack.answers = {"port server": "0.0.0.0:5001"}
        self.assertEqual((stack.port("server", 80), stack.port("server", 80)), ("5001", "5001"))
        self.assertEqual(len(stack.commands), 1)
        stack.answers = {"port server": "0.0.0.0:5002"}
        stack.restart("server")
        self.assertEqual(stack.port("server", 80), "5002")
        self.assertNotIn("restart my_perf_sockets", stack.commands)
        stack.otlp_url = "http://x"
        stack.restart("server")
        self.assertIn("restart my_perf_sockets", stack.commands)

    def test_stop_removes_also_the_containers_with_the_label(self):
        stack = self.stack()
        stack.answers = {"ps -aq": "a1\nb2"}
        stack.stop()
        self.assertIn("rm -f a1 b2", stack.commands)
        self.assertIn("down --remove-orphans", stack.commands[-1])

    def test_metrics(self):
        stack = self.stack()
        stack.answers = {"inspect": ptDockerException("no such container")}
        self.assertFalse(stack.collectMetrics("run1"))
        self.assertIsNone(stack.otlp_url)
        stack.answers = {"inspect": '{"net1": {}}'}
        self.assertTrue(stack.collectMetrics("run1"))
        stack.compose("up")
        self.assertIn("compose.metrics.json up", stack.commands[-1])
        self.assertTrue(stack.collectMetrics("run1", host="my_metrics"))
        self.assertTrue(stack.commands[-1].endswith(" my_metrics"))
        with open(os.path.join(stack.work, "metrics", "compose.metrics.json")) as f:
            self.assertIn("-remoteWrite.url=http://my_metrics:8428/api/v1/write", f.read())
        self.assertTrue(stack.otlp_url)

    def wait(self, stack, log="", running="true", timeout=60, clock=10, status=None):
        """Without real time: every look at the clock is `clock` seconds later"""
        stack.answers = {"inspect -f {{.State.Running}}": running}
        now = iter(range(0, 10 ** 6, clock))
        answer = mock.Mock(status_code=status)
        with mock.patch.object(module.requests, "get", return_value=answer), \
                mock.patch.object(module.time, "sleep"), \
                mock.patch.object(module.time, "monotonic", side_effect=lambda: next(now)), \
                mock.patch.object(module.subprocess, "run", return_value=mock.Mock(stdout=log.encode())):
            stack.waitUntilReady("http://x", timeout)

    def test_ready(self):
        self.wait(self.stack(), status=200)

    def test_not_ready(self):
        log = "1 INFO fine\n2 WARN slow disk\n3 WARN /readyz said no\n"
        with self.assertRaisesRegex(ptNotReady, "not ready after 60 s") as caught:
            self.wait(self.stack(noise=["/readyz"]), log)
        self.assertIn("slow disk", str(caught.exception))
        self.assertNotIn("/readyz", str(caught.exception))

    def test_stopped_container(self):
        with self.assertRaisesRegex(ptNotReady, "the container of the server stopped"):
            self.wait(self.stack(), running="false")

    def test_a_server_that_can_not_start_ends_the_wait_early(self):
        with self.assertRaisesRegex(ptNotReady, "says that it can't start"):
            self.wait(self.stack(stuck=["panicked at"]), "thread main panicked at x.rs\n", timeout=10 ** 5)

    def test_the_status_is_reported(self):
        stack, seen = self.stack(), []
        stack.on_status = lambda name, text="": seen.append(name)
        with self.assertRaises(ptNotReady):
            self.wait(stack)
        self.assertIn("Starting the server", seen)


class TailTest(unittest.TestCase):
    """The last lines of a log that are enough: one line each second until BEGIN + 5 s"""

    def tail(self, count, begin):
        times = [BEGIN + timedelta(seconds=5 - number) for number in range(count)]

        def first(container, lines):
            index = min(lines, count) - 1
            return b"" if index < 0 else times[index].strftime("%Y-%m-%dT%H:%M:%S.104049613Z line\n").encode()

        with mock.patch.object(module, "_firstOfTail", side_effect=first) as looks:
            return module._tailSince("x", begin), looks.call_count

    def test_tail(self):
        self.assertEqual(self.tail(0, BEGIN), (2000, 1))
        self.assertEqual(self.tail(100000, BEGIN), (2000, 1))
        lines, looks = self.tail(100000, BEGIN - timedelta(seconds=20000))
        self.assertGreaterEqual(lines, 20005)
        self.assertEqual(looks, 3)
        lines, _ = self.tail(3000, BEGIN - timedelta(days=9))  # the whole log
        self.assertGreaterEqual(lines, 3000)

    def test_error_of_docker(self):
        with mock.patch.object(module, "_firstOfTail", return_value=b"Error: no such container\n"):
            self.assertEqual(module._tailSince("x", BEGIN), 2000)


class CollectorsTest(unittest.TestCase):
    def compose(self, **kwargs):
        with tempfile.TemporaryDirectory() as folder:
            with open(composeFile(folder, "my_perf_%s", "run1", "net1", **kwargs)) as f:
                compose = json.load(f)
            files = {}
            for name in os.listdir(folder):
                with open(os.path.join(folder, name)) as f:
                    files[name] = json.load(f)
        return compose["services"], files

    def test_all(self):
        own = {"job_name": "own"}
        services, files = self.compose(database_url="postgresql://u:a$b@database/x", scrape=[own])
        self.assertEqual({s["container_name"] for s in services.values()},
                         {"my_perf_" + role for role in ("vmagent", "cadvisor", "node_exporter", "sockets",
                                                         "postgres_exporter")})
        self.assertIn("-remoteWrite.label=run=run1", services["vmagent"]["command"])
        self.assertEqual(services["postgres-exporter"]["environment"]["DATA_SOURCE_NAME"],
                         "postgresql://u:a$$b@database/x?sslmode=disable")
        jobs = {job["job_name"]: job for job in files["scrape.json"]["scrape_configs"]}
        self.assertEqual(set(jobs), {"containers", "host", "sockets", "database", "own"})
        self.assertEqual(jobs["containers"]["metric_relabel_configs"][0]["regex"], "my_perf_.+|perftracker_.+")
        # PostgreSQL 17 has no such columns, and an unknown name would be an error in its log every second
        self.assertNotRegex(files["postgres-queries.json"]["pg_stat_checkpointer"]["query"], "(?<!')checkpoints_")

    def test_without_a_database(self):
        services, files = self.compose()
        self.assertNotIn("postgres-exporter", services)
        self.assertNotIn("postgres-queries.json", files)


class LogErrorTimesTest(unittest.TestCase):
    def test_errors_by_second(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "log")
            with open(path, "w") as f:
                f.write("2026-12-26T08:00:00.1Z ERROR a\n"
                        "\x1b[2m2026-12-26T08:00:00.9Z\x1b[0m \x1b[31mERROR\x1b[0m b\n"
                        "2026-12-26 08:00:02 UTC [1] FATAL:  c\n"
                        "2026-12-26T08:00:03Z INFO no ERROR here\nERROR no time\n")
            self.assertEqual(logErrorTimes(path), {BEGIN: 2, BEGIN + timedelta(seconds=2): 1})


if __name__ == "__main__":
    unittest.main()
