#!/usr/bin/env python

"""Shows how SQLite gets slower when a table grows. Try it: ./pt_suite_example_growth.py --quick --pause 0"""

import functools
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from perftrackerlib.growth import ptGrowthSuite, ptResult, ptStep

suite = ptGrowthSuite("SQLite growth example", unit="rows", batch=20000, target=200000,
                      quick={"batch": 2000, "target": 6000}, project_name="Default project")
database = sqlite3.connect(":memory:")


class Insert:
    """Adds a batch of rows"""

    def grows(self, options):
        return options.batch

    def steps(self, options, size):
        yield ptStep("Insert", functools.partial(self.measure, options.batch, size), charts=[("Insert", "Insert rows")])

    def measure(self, batch, size):
        begin = time.time()
        with database:
            database.executemany("INSERT INTO goods (name) VALUES (?)",
                                 (("name %d" % number,) for number in range(size, size + batch)))
        end = time.time()
        yield ptResult("Insert", "Insert rows", batch / (end - begin), "rows/sec", loops=batch, begin=begin, end=end,
                       description="Inserts all rows of the batch in one transaction")


class Search:
    """Repeats a search. The first one uses an index, the second one reads the whole table"""

    LOOPS = 20

    def grows(self, options):
        return 0

    def steps(self, options, size):
        for title, where in (("by id", "id = 100"), ("by a part of the name", "name LIKE '%99%'")):
            tag = "Search %s" % title
            # The index makes the first one independent of the size, the other one reads more and more rows
            yield ptStep(tag, functools.partial(self.measure, tag, where), charts=[("Search", tag)],
                         expected="flat" if "id =" in where else "linear-growing")

    def measure(self, tag, where):
        query = "SELECT count(*) FROM goods WHERE %s" % where
        begin = time.time()
        for _ in range(self.LOOPS):
            database.execute(query).fetchone()
        end = time.time()
        yield ptResult("Search", tag, (end - begin) / self.LOOPS * 1e6, "usec", less_better=True, loops=self.LOOPS,
                       begin=begin, end=end, description="Repeats this query: %s" % query)


def volume():
    """How much data there is now, for the details of the job. The suite decides what to show"""
    pages, page_size = (database.execute("PRAGMA %s" % name).fetchone()[0] for name in ("page_count", "page_size"))
    return {"Database size": (round(pages * page_size / 1024 / 1024, 3), "MB"),
            "Goods": database.execute("SELECT count(*) FROM goods").fetchone()[0]}


if __name__ == "__main__":
    suite.parse()
    database.execute("CREATE TABLE goods (id INTEGER PRIMARY KEY, name TEXT)")
    suite.describe("SQLite", sqlite3.sqlite_version)
    sys.exit(suite.run([Insert(), Search()], volume=volume))
