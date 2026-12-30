#!/usr/bin/env python

"""Checks the names and the attributes of the kinds of tests. A change of a name begins the charts of all suites anew"""

import unittest
from types import SimpleNamespace

from perftrackerlib.growth import ptResult, ptStep
from perftrackerlib.load.kinds import ptFiller, ptFixedLoad, ptProbe, ptProgressiveLoad, parsePercents

OPTIONS = SimpleNamespace(workers=[1, 8], load_percents=[0.5, 5.0], batch=100)


def step(test, load, name, whats=("rate", "latency"), **result):
    charts = [test.chart(load, name, what) for what in whats]
    return ptStep(test.stepName(load, name), lambda: [ptResult(*chart, 1, "s", **result) for chart in charts], charts,
                  description="More.")


class Create(ptFiller):
    def fill(self, options, size, load):
        yield step(self, load, "create a task")


class Get(ptProbe):
    scope = "large tenant"

    def probe(self, options, size, load):
        yield step(self, load, "get a task, large tenant", description="Own.", attribs={"requests": 5})


class Connect(ptProbe):
    load = ptProgressiveLoad("tenants", count=lambda size: size // 10)

    def probe(self, options, size, load):
        yield step(self, load, "connect", whats=("",))


class KindsTest(unittest.TestCase):
    def test_names(self):
        steps = list(Create().steps(OPTIONS, 0))
        self.assertEqual([s.name for s in steps], ["Filler, fixed load: create a task, 1 worker",
                                                   "Filler, fixed load: create a task, 8 workers"])
        self.assertEqual(steps[1].charts, [
            ("Filler, fixed load: create a task, rate", "Filler, fixed load: create a task, rate, 8 workers"),
            ("Filler, fixed load: create a task, latency", "Filler, fixed load: create a task, latency, 8 workers")])
        self.assertEqual([s.charts for s in Connect().steps(OPTIONS, 10000)], [
            [("Probe, progressive load: connect", "Probe, progressive load: connect, 0.5% of all tenants")],
            [("Probe, progressive load: connect", "Probe, progressive load: connect, 5% of all tenants")]])

    def test_names_do_not_depend_on_the_volume(self):
        for test in (Create(), Get(), Connect()):
            self.assertEqual(*[[s.charts for s in test.steps(OPTIONS, size)] for size in (0, 10 ** 6)])

    def test_attributes(self):
        rate, latency = list(Get().steps(OPTIONS, 0))[1].run()
        self.assertEqual(rate.attribs, {
            "requests": 5, "operation": "get a task", "measure": "rate", "scope": "large tenant", "role": "Probe",
            "load": "fixed", "load_clients": 8, "workers": 8})
        self.assertEqual(latency.attribs["measure"], "latency")
        self.assertTrue(rate.description.startswith("Probe: this test does not change the amount of data. Fixed load"))
        self.assertTrue(rate.description.endswith(" Own."))

    def test_progressive_load(self):
        few, many = Connect().steps(OPTIONS, 10000)
        self.assertEqual((few.dimension, many.dimension), ("connections", "connections"))
        result, = many.run()
        self.assertEqual((result.attribs["workers"], result.attribs["load_percent"]), (50, 5.0))
        self.assertIn("50 of 1,000", many.description)
        # An empty database has one client too
        self.assertEqual([r.attribs["workers"] for s in Connect().steps(OPTIONS, 0) for r in s.run()], [1, 1])

    def test_the_plan_of_later_rounds_does_not_change_the_clients(self):
        test = Connect()
        rounds = [list(test.steps(OPTIONS, size)) for size in (10000, 20000)]
        workers = [[r.attribs["workers"] for s in steps for r in s.run()] for steps in rounds]
        self.assertEqual(workers, [[5, 50], [10, 100]])

    def test_own_number_of_workers_of_a_chart(self):
        class First(ptProbe):
            load = ptFixedLoad(8)

            def probe(self, options, size, load):
                first = next(ptFixedLoad(1).at(options, size))
                charts = [self.chart(load, "read"), self.chart(first, "read first")]
                yield ptStep("x", lambda: [ptResult(*chart, 1, "s") for chart in charts], charts)

        only, = First().steps(OPTIONS, 0)
        self.assertEqual([r.attribs["workers"] for r in only.run()], [8, 1])

    def test_loads_of_a_suite(self):
        class Few(Get):
            def loads(self, options, size):
                return (load for load in super().loads(options, size) if load.clients <= 1)

        self.assertEqual(len(list(Few().steps(OPTIONS, 0))), 1)

    def test_grows(self):
        self.assertEqual((Create().grows(OPTIONS), Get().grows(OPTIONS)), (100, 0))

    def test_percents(self):
        self.assertEqual(parsePercents("5,1,5"), [1.0, 5.0])
        for wrong in ("", "a", "0", "101", "1,,2"):
            with self.assertRaisesRegex(ValueError, "--load-percents must be"):
                parsePercents(wrong)


if __name__ == "__main__":
    unittest.main()
