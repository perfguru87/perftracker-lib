# perftracker-lib
A client library for the [perftracker](https://github.com/perfguru87/perftracker) and a set of libraries for performance testing

## Supported python version

python3.9+

## Building and installing the perftracker-client python package

Installing from pypi.org:

```
pip install perftrackerlib
```

Installing from sources:

```
python3 -m pip install .
```

## Usage Examples

### Python-written Test Suites

Minimalistic test suite:
```
python3 ./examples/pt_suite_example_minimal.py --pt-title="Website suite run" --pt-url http://perftracker.localdomain:9000
```

Simulate a 'website' suite run and upload results:
```
python3 ./examples/pt_suite_example_fake.py -v --pt-title="Website suite run" --pt-project="Default project" --pt-url http://perftracker.localdomain:9000
```

Use code like `examples/pt_suite_example_populate.sh` to mass populate perftracker with fake data

### Job status and progress

While a suite is running, the library sends a heartbeat to the server every 5 seconds, even if there are no new results.
So the 'Jobs' page shows which jobs are running, their progress and the remaining time. It starts in
`suite.handleOptions()`, or in the first `suite.upload()`. Otherwise call `suite.start()`.

| Status | When |
|---|---|
| Running | the server gets heartbeats |
| Stale | no heartbeats for 15 seconds: the process is frozen or killed with SIGKILL, or the network is down |
| Completed | the process has exited, or `suite.complete()` |
| Aborted | an unhandled exception, an exit without uploaded results, or `suite.abort("reason")` |
| Cancelled | Ctrl+C, SIGTERM, SIGHUP, or a stop in PerfTracker, `suite.cancel("reason")`. A suite that handles the signal and starts another test goes on, and the signal is forgotten |

A user can stop a running job on its page in PerfTracker (from 1.0.0-alpha.7): `Actions`, `Stop`. The library gets it with the
answer to the next heartbeat, in 5 seconds or less, and ends the process:

- The main thread gets `KeyboardInterrupt`, and the commands that the suite runs get SIGINT, as after Ctrl+C in a terminal, so
  `finally` and `with` clean up. The job is Cancelled, with the
  name of the user
- If the process has not ended in 60 seconds, e.g. because the suite catches `KeyboardInterrupt` and goes on, it is ended by
  force with the exit code 130, together with the processes that it has started
- All suites of the process end, not only the one that was stopped

`Actions`, `Pause` (PerfTracker 1.0.0-alpha.8) pauses the job, and `Resume` continues it. The test that runs now finishes first,
because a frozen test has wrong results. Then the suite waits in the next `test.execute()`, `suite.setCurrentTest()`, or at the
end of `suite.upload()` if the suite uses none of them. Other suites can call `suite.waitIfPaused()` between their tests. The
library asks the server every 3 seconds if it can go on. A paused job has the lock of its computer, and the time of the pause
does not count in the remaining time and in `--time-limit` of a growth suite.

Tell the library the amount of work to see the progress and the remaining time. The units can be any:

```
for n, test in enumerate(tests):
    suite.setProgress(n, len(tests))
    suite.addTest(run(test))
    suite.upload()
suite.setProgress(len(tests), len(tests))
```

Or add all the tests in advance with `status='NOTTESTED'`, and change the status when a test is done.

The page of the job shows which test runs now, and for how long. Nothing is needed for that if the suite runs its tests
with `test.execute()`:

```
test = ptTest("Benchmark", group="My group", category="1 client", cmdline="bench -c 1")
test.execute()
suite.addTest(test)
```

The library can't see a test that runs in another way. Then call `suite.setCurrentTest(tag, ...)` before the test, and
`suite.setCurrentTest(None)` after it.

While a suite is running, its charts show the X axis of the whole run. The server takes it from the last completed run of the
same command, so nothing is needed for that. To have it in the first run too, tell the library which categories the tests of
a chart are going to have (an old server ignores it):

```
suite.planTests("Benchmark", ["%d clients" % n for n in range(1, 21)], group="My group")
```

If your suite handles an error itself and then calls `sys.exit()`, call `suite.abort()` before, because the library can't
see the exit code. To turn the heartbeats off use `--pt-no-heartbeat` or `ptSuite(heartbeat=False)`.
See `examples/pt_suite_example_progress.py`.

### Volume of the data

A suite can tell how much data the tested product has now. PerfTracker shows it in the details of the job:

```python
suite.setVolume({"Database size": (1.5, "GB"), "Tenants": 40000, "Tasks": 81200})
```

The suite decides what to send, up to 32 numbers or short texts, and measures it between its tests. The next heartbeat sends
the latest values. `ptGrowthSuite` knows when to measure: `suite.run(tests, volume=get_volume)` calls the function after each of
the first 10 steps, then about once a minute.

### Notes

A suite can leave notes for the people and the AI models that read its results, in Markdown:

```python
suite.addNote("The database was restored from the backup of Monday")
test = ptTest("Read, latency", category="1000 rows", scores=[12.5])
test.addNote("The cache was cold")
suite.addTest(test)
```

PerfTracker shows them on the page of the job and of the test, next to the notes of people. The next upload of the same job
replaces only the notes of the suite. It needs PerfTracker 1.0.0-alpha.25 or newer, an older server ignores them.

### Live results

The library sends every result to the server in about a second after `suite.addTest()`, so there is no need to call
`suite.upload()` after every test. Only new and changed tests are sent. Still call `suite.upload()` in the end: it sends the
whole job with its links and nodes, links it to its regression, and marks it as completed.

- It works together with the heartbeats, and needs a PerfTracker server that supports it. With an older one the results
  appear after `suite.upload()`
- If the suite rewrites an existing job (`--pt-replace` or `ptSuite(uuid1=...)`), the old results stay until the first
  `suite.upload()`, and only then the live results start
- To turn it off use `--pt-no-live-results` or `ptSuite(live_results=False)`

### Live output

The library catches everything that the process of the suite prints to its stdout and stderr, and sends it to the server
together with the heartbeats. The page of the job shows it in the tab "Test output" while the job runs, with a switch
between both streams and each of them.

- It is the real output of the process: of Python, of the C libraries, and of the child processes, e.g. docker or a load
  tool. The output still goes to the terminal or the file where it went before. If it went to a terminal, then the
  programs still see a terminal
- A Python program buffers its stdout if it is not a terminal, so `print()` can come later than a line of the log, as in
  a file. Use `print(..., flush=True)` or `python -u` if the order matters
- **The output can have secrets**, e.g. a password in a command line that the suite logs. Everyone who can open the job
  can read it
- It works together with the heartbeats, and needs a PerfTracker server that supports it. The server keeps up to 64 MB of
  the output of a job
- To turn it off use `--pt-no-live-output` or `ptSuite(live_output=False)`

### One job at a time on a computer

Two performance tests on one computer spoil the results of each other. So `ptSuite.start()` (and `handleOptions()`, which
calls it) takes the lock of this computer on the perftracker server. If another job runs there, the suite waits until
that job ends. The server shows the waiting job on the page of jobs as "Waiting for a lock", with the job that it waits
for.

```python
suite = ptSuite(...)             # lock='host' is the default
suite = ptSuite(..., lock='suite')   # only one run of this suite at a time, on any computers
suite = ptSuite(..., lock=None)      # no lock
suite.handleOptions(options)     # waits here, --pt-lock host|suite|none changes the choice of the suite
if suite.locked is None:         # the server has no locks, or does not answer: the suite goes on
    ...
```

- The lock belongs to the job. Every heartbeat renews it, and the end of the job releases it. A job that was killed
  stops to report, and the server frees its lock in a minute.
- A suite does not wait for another suite of the same process, or of a process that has started it. It goes on without
  the lock, because the other one has it.
- The lock needs the heartbeat, so `--pt-no-heartbeat` and `--pt-to-file` take no lock.
- `upload()` without `start()` before it takes no lock: the tests are over there.
- `perftrackerlib.lock.acquire(suite, 'suite', timeout_sec=600)` takes one more lock, or gives up after a time.

### The host that runs the suite

```
host = suite.addNode(ptHost.local())
suite.registerHost(host)
```

`ptHost.local()` finds the OS, the model, the CPUs, the memory, and the size of the disk of this computer. It does not send
the identifiers of the hardware, only a hash that is the same for all runs on this computer.

`suite.registerHost()` adds the host to the page 'Hosts' of the server, or updates it there. Call it before the first
`suite.upload()`, then the page of the host also lists the jobs that ran on it. If the host can't be registered, the suite
goes on with a warning.

On macOS, on Windows, and with Docker Desktop, containers run in a virtual machine, and can use only its CPUs and memory. If
the tests run in containers, add this machine to the host, and the containers to the machine. The server shows all layers
with their limits:

```
machine = ptVM.localDocker(host, nested=True)       # None if Docker has no virtual machine
docker = host.addNode(machine) if machine else host
database = docker.addNode(ptVM("my_suite_database", virt_type="Docker container", cpus=2, ram_gb=8,
                               software={"PostgreSQL": "18.7"}))
```

The machine has the OS inside of it, and the program that runs it as its `software`, for example Colima 0.10.3. So the page
of the job shows `Colima 0.10.3, Ubuntu 24.04.4 LTS`.

`software` is what is installed on a node, with the versions. A file can belong to a node, for example the configuration
of its database. The server offers to download it next to the node:

```
suite.attachFile("/tmp/postgresql.conf", "Settings of PostgreSQL", node=database)
```

Give the containers of a suite their own names, as `my_suite_database`: then the containers of two suites can exist
together.

### Attach a file to the job

```
suite.attachFile("/tmp/server.log", "Log of the tested server")
```

Another call with the same file name replaces the file, so a suite can attach a log many times while it grows. With
`--pt-to-file` it does nothing. If the server is configured to store no artifacts, the suite goes on with a warning.

### Attach the logs to a test

```
test = ptTest("GET", scores=[120])
suite.addTest(test)
suite.attachTestLog(test, "/tmp/server.log", "server")
suite.attachTestLog(test, "/tmp/k6.log", "client")
```

The file is what the tested server (`server`) or the load tool (`client`) wrote while the test ran. The page of the job
shows these files in the sidebar of the result, as "Server logs" and "Client logs". The server stores them for 90 days.
The first argument can be a list, if several tests are the results of one measurement.

`ptGrowthSuite` does it for every step. Give `run()` a function that returns the logs of the server for a time, and make
`addLog` the `on_log` of `ptK6`:

```
def logs(begin, end):
    with open("/tmp/server.log", "w") as f:
        subprocess.run(["docker", "logs", "--since", begin.isoformat(), "--until", end.isoformat(), "server"],
                       stdout=f, stderr=subprocess.STDOUT)
    return [ptLog("/tmp/server.log")]

k6 = ptK6("/tmp/results", scripts_dir="k6", on_start=suite.reportCommand, on_log=suite.addLog)
suite.run(tests, logs=logs)
```

### Full paths of your computer

A full path tells the name of the user and where they keep the sources, and a job can be exported and shown to other
people. So the library hides the full paths in everything that it sends to the server or writes with `--pt-to-file`:
the job and its tests, the heartbeats, the live output, and the attached text files such as logs.

- The folder of the git checkout that the suite runs in becomes its own name. Without a checkout it is the current
  folder
- The home folder becomes `~`

```
/home/john/src/product/tests/perf/k6/create.js  ->  product/tests/perf/k6/create.js
/home/john/.cache/tool/tool.log                 ->  ~/.cache/tool/tool.log
```

The terminal and the files on the disk keep the full paths. Attached files that are not texts are sent as they are.

```python
suite.redact.add('/mnt/data/john', 'data')    # one more path
suite = ptSuite(..., redact_paths=False)      # send the paths as they are, the same as --pt-keep-paths
```

Only paths are hidden. The name of the user in another place, for example in the output of `ls -l`, stays.

### Long texts

The server stores up to 1024 characters of a command line and of a test description. The library cuts longer ones, so
that the server does not refuse the job.

### Long suites

`suite.upload()` raises an exception if the server is down. Between the tests of a long suite, let it go on, the next upload
sends all the results again:

```
suite.upload(must_succeed=False)
```

### Create the load with k6

`ptK6` runs a [k6](https://k6.io) script on this computer, or in a running container with
`ptK6(..., container="client", container_results_dir="/results")`:

```
from perftrackerlib.load.k6 import ptK6

ptK6.copyHelper("k6")  # k6/pt.js
k6 = ptK6("/tmp/results", scripts_dir="k6")
run = k6.run("get.js", "get-8-workers", url="http://localhost/", workers=8, seconds=10)
suite.addTest(ptTest("GET", category="8 workers", metrics="ms, p95", less_better=True, cmdline=run.cmdline,
                     scores=[run.get("http_req_duration", "p(95)")], begin=run.begin, end=run.end))
```

The script gets the parameters in upper case, for example `__ENV.WORKERS`. The helper `pt.js` has what most scripts need:

| Function | What it does |
|---|---|
| `handleSummary` | Writes the results for `ptK6`. Every script has to export it: `export { handleSummary } from './pt.js';` |
| `measured(run)` | Calls `run()`. `run.begin` and `run.end` in Python are the first start and the last end of all workers |
| `repeat(run, {seconds, loops, workers, warmup})` | Calls `run(true)` for this time or number of loops, after a warm-up with `run(false)` |
| `share(total, workers)` | The part of the total work for this worker |
| `TREND_STATS` | For `summaryTrendStats` in the options of the script |

`run.cmdline` hides the parameters that look like secrets by their name, such as `token` or `password`.
See `examples/pt_suite_example_k6.py`.

### Show the results and the load of the computers in Grafana

The PerfTracker server comes with VictoriaMetrics, Grafana, and three dashboards for the tests: `perf-run` shows a whole run
over time, and at its top the used part of the limits of the client, the server and the database, so you see which of them
is saturated. `perf-results` has all charts of the results, and `perf-chart` one of them, with the CPU, memory, disk and
network during its tests. `ptRunMetrics` sends them the data, and adds the links to the job and to its tests. Add the nodes of the
job before `start()`: it sends their CPUs, memory and limits of the disk for `perf-run`.

```
from perftrackerlib.metrics.run import ptRunMetrics

metrics = ptRunMetrics(suite, "http://localhost:8031", "http://localhost:8032/grafana")  # after suite.handleOptions()
metrics.start()
for size in 1000, 2000, 3000:
    ...  # run the test
    test = ptTest("Search", category="%d rows" % size, scores=[score], begin=begin, end=end)
    metrics.addStep("Search", size, begin, end)
    metrics.addTest(test, "Search", size)  # the size is the X axis in Grafana
    suite.addTest(test)
metrics.sendUsage()
metrics.stop()
suite.upload()
```

- It measures the load of the computer that runs the suite, for that install `perftrackerlib[perf]`
- The load of containers and of PostgreSQL has to come from cAdvisor, node-exporter and postgres-exporter, with the label
  `run` that has the value of `metrics.run_id`. The charts are empty without them. The dashboards know the containers
  with the names that end with `perf_client`, `perf_server` and `perf_database`, for example `my_suite_perf_server`. If
  you have other ones, see `containers` in `perftrackerlib/metrics/usage.py`
- If VictoriaMetrics is down, the suite goes on with warnings

### Add your rows to the main dashboard

A suite can have its own version of `perf-run`, with more rows, and without the rows that it does not need. The saturation is
always at the top. Then come your rows, then the rows `server`, `database`, `client`, `perftracker`, `host` and
`postgresql`:

```
from perftrackerlib.metrics.dashboards import ptChart, ptRow, runDashboard

dashboard = runDashboard("perf-run-my-product", "Performance: my product", hide=["perftracker"], rows=[
    ptRow("My product", [
        ptChart("Requests per second", {"{{route}}": 'sum(rate(my_requests{run="$run"}[$__interval])) by (route)'}, "reqps"),
        ptChart("Open connections", {"connections": 'sum(my_connections{run="$run"})'}),
    ])], links={"My product": "my-product"})  # {text: uid} of the other dashboards of the suite

suite.setRunDashboard(dashboard)  # ptGrowthSuite, before run()
metrics = ptRunMetrics(..., run_dashboard=suite.addDashboard(dashboard))  # or without ptGrowthSuite
```

- `connectionsChart()` and `responseTimeChart()` are ready charts for the suites with `ptDockerStack` and k6
- The user can collapse every row. `ptRow(..., collapsed=True)` is collapsed from the beginning
- Without `rows`, there is one row with the requests of k6. `rows=[]` is no row
- The links of the job and of its tests lead to this version. If the server does not take it, they lead to `perf-run`
- The dashboard `perf-results`, the link `Results` at the top, needs a server since 1.0.0-alpha.13

### Bring the dashboard of your product

A suite can have its own dashboard of Grafana, with the metrics of the product that it tests. Keep the JSON of the dashboard
next to the suite, and send it at every start:

```
suite.addDashboard("grafana/my-product.json")  # after suite.handleOptions()
```

- The PerfTracker server puts the dashboard into its Grafana, and links the job and its comparisons to it. The suite needs
  no address and no password of Grafana
- The server updates the dashboard only when the file has changed, so the call costs nothing. Changes made in Grafana stay
  until then. To keep them, export the dashboard as JSON, and replace the file
- The dashboard needs its own `uid` and `title`. The link sets the variable `run`: give your metrics the label `run` with the
  value of `metrics.run_id`, and use `{run="$run"}` in the queries. With a variable `comparison` too, there is one link for all
  jobs of a comparison, see the README of the server
- It needs a server since 0.5.2 or 1.0.0-alpha.3. If the server is older, or something else is wrong, then the suite goes on
  with a warning

### Find out what gets slower when the data grows

`ptGrowthSuite` repeats all tests in rounds. Every round adds one batch of data and one point to every chart, until the
target size or the time limit. PerfTracker knows the X axis of all charts from the beginning, and shows the progress, the
running test and the remaining time. The suite has the options `--quick`, `--batch`, `--workers`, `--target`,
`--time-limit`, `--pause`, and sends its data to Grafana if you give it `--metrics-url`:

```
suite = ptGrowthSuite("My suite", unit="rows", batch=1000, target=10000, workers=[1, 8],
                      quick={"batch": 100, "target": 300})

class Search:
    def grows(self, options):         # how many rows it adds
        return 0

    def steps(self, options, size):   # the size is the planned number of rows before the test
        yield ptStep("Search", self.measure, charts=[("Search", "Search by name")])

    def measure(self):
        ...                           # the load
        yield ptResult("Search", "Search by name", latency, "ms", less_better=True)

options = suite.parse()
suite.describe("My product", gitVersion("."))
sys.exit(suite.run([Insert(), Search()]))
```

- **Start with data that is already there:** `suite.run(tests, start=500000)`. The first round has this size.
- **A shorter or longer pause before one step:** `ptStep(..., pause=0.5)`. The other steps wait `--pause` seconds, 2 by default,
  so that the tested system finishes its background work. A step after one that only reads can begin sooner.
- **Another X axis than the size of the data,** for example the number of clients: give the steps `x="8 clients"`, and put
  the size into the tag, so that each size is a line of the chart. `ptSizes(1000, 100000).reached(size)` says at which
  sizes such a test runs. The chart of Grafana has the same X axis and the same lines, with a PerfTracker server
  newer than 0.5.1. Without the growth model, give them to `metrics.addTest(test, step, size, x="8 clients", line="1000 rows")`.

- **Say how the values should grow:** `ptStep(..., expected="flat")`. PerfTracker then finds the bad charts itself, see below.
- **Say how much faster more workers must be:** `ptStep(..., speedup={8: 4, 64: 12})`, see below.
- **Say how much slower it may be with more data, and what more workers must give:** `ptStep(..., slower={500000: 60})` and
  `ptStep(..., scaling=ptScaling(until=8, efficiency=0.5))`, see below.
- **Wait for the work after a step, and not for a fixed time:** `suite.run(..., quiet=["perf_server", "perf_database"])`, see below.
- **Say what the load of the tested system should be, and why:** `ptStep(..., expect=[ptExpect(...)])`, and
  `suite.run(..., guards=[...])` for the test itself, see below.
- **Say how to draw a chart:** `ptStep(..., style=ptStyle(line="dashed"))`, see below.

See `perftrackerlib/growth.py`, and `examples/pt_suite_example_growth.py` that tests SQLite.

### Give the tests of all suites the same names

The tests of a growth suite either add data or only use it, and their load is either the same at every volume or it grows with
the data. `perftrackerlib/load/kinds.py` has classes for these kinds. They give the names and the attributes to the results, so
PerfTracker can group the results of all suites in the same way:

```
from perftrackerlib.load.kinds import ptFiller, ptFixedLoad, ptProbe, ptProgressiveLoad

class Search(ptProbe):                   # ptFiller adds --batch items in a round, and has fill() instead of probe()
    load = ptFixedLoad()                 # a step for each number of --workers
    # load = ptProgressiveLoad("tenants")  # or for each of options.load_percents: 5% of all tenants work at the same time

    def probe(self, options, size, load):
        charts = [self.chart(load, "search by customer", what) for what in ("rate", "latency")]
        yield ptStep(self.stepName(load, "search by customer"), partial(measure, load.clients, charts), charts)
```

The results are `Probe, fixed load: search by customer, rate, 8 workers` and so on, with the attributes `operation`, `measure`,
`workers`, `load` and `role`.

### Say how the values should grow, to find bad charts

A test can say which shape its chart should have. The page of the job then shows the allowed zone on the chart, marks the
points out of it, and lists such charts under the filter `To check`:

```
suite.addTest(ptTest("Search", category="%d rows" % rows, scores=[latency], metrics="ms", expected="flat", threshold=10))
```

| `expected` | The values of the chart | `threshold` by default |
|------------|-------------------------|------------------------|
| `flat` | Stay the same, for example with a fixed load | 20% |
| `linear-growing` | Follow a line, `Y = k * X + c` where `k` is not negative | 20% |
| `linear-stick` | Are flat in the beginning, then grow linearly, for example the latency when the load grows | 20% |
| `zero` | Are exactly 0, for example the failures | None, it is always exact |
| `below-100` | Are 100 or less. The number can be any | 0% |
| `above-100` | Are 100 or more. The number can be any | 0% |

- The server finds the level and the slope from the points, there is no need to know them. It uses medians, so some bad points
  do not move the zone.
- `threshold` is how far from the expected value a point can be, in percents of this value.
- A point that is better than expected is fine: above the zone if higher is better, below it with `less_better=True`. Set
  `strict=True` to mark the points on both sides, for example if a much faster search means that it has found nothing. `zero`,
  `below-X` and `above-X` are always checked as they are. It needs PerfTracker 1.0.0-alpha.11, an older server always marks both
  sides.
- **A few bad points are tolerated.** One slow moment of a long run is an accident if the line comes back to the zone. The points out
  of the zone are a problem only if one of these is true:

  | Problem | Why |
  |---------|-----|
  | They are 5% of the results of the line or more. `tolerance=10` changes this part, in percents | Too many to be an accident |
  | The 3 last results are out | The line does not come back |
  | One of them is 3 times worse than expected, or more | Too bad to be an accident. A result with errors is reported as an error instead |

  The last result alone is fine, the next one can be in the zone again. A point that is just out of the zone, by a tenth of the
  threshold or less, is not counted, unless there are 3 or more points out in a row: a small change that stays is real. With 20
  results or fewer, one other point is already 5%. `tolerance=0` marks every point out of the zone, for example for lost data. It
  needs PerfTracker 1.0.0-alpha.16, an older server marks every point.
- In a growth suite, `ptStep(..., expected="flat", threshold=10, strict=True, tolerance=10)` is for all results of the step, and
  `ptResult(..., expected="zero")` is for one of them. `ptStep(..., threshold=10)` alone changes only the threshold,
  and `strict=False` or `tolerance=0` of a result replaces the one of its step.
- The type of a chart is a decision about the tested system, so leave it out if you don't know what to expect.
- All tests of one line of a chart need the same values. The server uses the ones of the latest test.
- It does not change the status and the errors of the tests, and the exit code of the suite.
- An old server ignores it.

### Say which results are good enough, for each computer and profile

`expected` checks the shape of a chart, and a chart can be flat and too slow. `limit` is the worst result that is still fine:

```python
suite.addTest(ptTest("Get an order, latency", scores=[latency], metrics="ms", less_better=True, expected="flat", limit=50))
```

A good limit of a big server is a bad one of a laptop. So a growth suite can have a table of limits, by the environment and the
profile of the containers. It can be in a file, then `limits=ptResultLimits.load("limits.json")`:

```python
from perftrackerlib.limits import ptResultLimits

suite = ptGrowthSuite(..., profiles=profiles, limits=ptResultLimits({
    "common": {"Get an order, latency*": 200},                      # everywhere
    "profiles": {"small": {"Get an order, latency*": 100}},         # with this profile, on any computer
    "environments": {"lab-*": {                                     # on these computers
        "common": {"Get an order, latency*": 50},                   # with any profile
        "profiles": {"small": {"Get an order, latency*": 80, "Create an order, rate*": 4000}},
    }},
}))
```

- **All of it is optional.** Without a limit for this computer or profile the suite works as before, and PerfTracker checks the
  shape of the charts.
- **The stronger one** is the one that knows more about the place: environment and profile, then environment, profile, `common`.
- **An environment** is the name of the computer without its domain. For a computer with a random name, for example in a cloud, use
  `--environment lab-cloud`.
- **A chart** is the tag of its tests, or `group / tag`. `*` is any text. If several names of a section fit, the last one is used.
- **The limit** is in the units of the chart: the highest result with `less_better`, else the lowest one. `None` is no limit.
- One result over its limit is a problem, `tolerance` is not used for it.
- The log of the suite tells how many charts have a limit in this place, and which names of the table fit no chart.
- A limit without `expected` works with PerfTracker 1.0.0-alpha.16 or newer. Together they need 1.0.0-alpha.19, an older server
  checks only the shape then.
- Another suite can ask for a limit itself: `ptTest(..., limit=limits.of(tag, group, profile="small"))`.

### Say how much faster more workers must be

There is no good default for it, it depends on the test and on the machine, so PerfTracker checks it only if the suite says it:

```python
speedup = {8: 4, 64: 12}  # at least 4 times better with 8 workers than with one, and 12 times with 64
for workers in (1, 8, 64):
    suite.addTest(ptTest("Read, %d workers" % workers, category="%d rows" % rows, scores=[rate(workers)], speedup=speedup))
```

- PerfTracker compares the tests with the same tag but for the number of workers, threads, clients and so on, separately at each
  category. It marks the points that are not good enough, and counts them in the filter `To check`.
- The line of one worker must be there, otherwise there is nothing to compare with.
- In a growth suite, `ptStep(..., speedup=...)` is for the results of the step where higher is better, and
  `ptResult(..., speedup=...)` is for one result. Better is lower for a latency: `{8: 0.5}` allows it to be two times higher.
- It does not change the status of the tests and the exit code of the suite, like `expected`.
- It needs PerfTracker 1.0.0-alpha.15 or newer. An older server ignores it.

### Say in numbers what is fine: more data, workers, connections and errors

`expected` is about the shape of a chart. These are about its numbers, and PerfTracker shows each one in the table of the job:

```python
from perftrackerlib.rules import ptConnections, ptScaling

ptStep("Search orders, 8 workers", ...,
       slower={500000: 60, 1000000: 130}, because="the page has 50 rows, only the index gets deeper",
       scaling=ptScaling(until=8, efficiency=0.5, because="3 short queries, the database has 4 CPUs"))
ptStep("Connect a shop", ..., dimension="connections",
       connections=ptConnections(hold=50000, because="2 GB of the server / 40 KB of a connection"))
```

- **`slower`:** with 500,000 orders a request may be 60% slower than at the start, and with 1,000,000 orders 130%. It does not
  matter if it gets slower evenly, or fast in the beginning and slowly later. It works for a rate and for a latency: a rate that is
  two times lower is 100% slower. If only one of the results of a step needs it, give it to `ptResult`, or `slower={}` to the others.
- **`scaling`:** with N workers the rate must be at least `rate of one worker * min(N, until) * efficiency`, here 4 times higher with 8
  workers or more. The test must also run with one worker.
- **`connections`:** so many connections must be open without a failed one.
- **`errors_allowed`:** the part of the requests that may fail, in %. By default 0.01.
- **`variation`:** how far a typical result may be from the trend of its line, in %, for example 15. It is not about the growth: a
  test that only gets slower with more data has no variation, and `slower` is about it. Without this number PerfTracker checks each
  rate and latency by itself: up to 10% is fine, and more than 20% is a warning. With it, more than that is a fail. `ptResult` can
  have its own one. It needs a PerfTracker that has the check `Variation`: an older server refuses the job.
- **`dimension`** says what grows along the X axis, if its unit does not: `data`, `workers` or `connections`.
- Take the numbers from a requirement or from a model of your product. With the numbers of the last run, a test only says
  that nothing has changed.
- Without the growth model: `ptTest(..., rules=perftrackerlib.rules.expectedRules(slower={500000: 60}))`.
- They do not change the errors of the tests and the exit code of the suite. They need PerfTracker 1.0.0-alpha.21 or newer, an
  older server ignores them.

### Show the code of the rules and of the load in PerfTracker

The library sends the source code of the suite with the job. So the page of a job shows how each rule is configured (`View code` in
the details of an expectation), and the script that a command of a test runs (`View test code`):

- The files are the loaded Python files of the git checkout of the suite, the scripts of `ptK6`, and the files that these scripts
  import. Installed packages are not sent. A script in a container is found by the folder that is mounted there.
- The place of a rule is the constant that has it (`SCALING = ptScaling(...)`), and the `ptStep`, `ptResult` or `ptTest` that uses it.
- If another program makes the load, tell where its code is:
  `suite.code.addScript("clients/main.py", seen="/app/main.py", container="perf_client")`. With `ptGrowthSuite` it is
  `suite.suite.code`.
- Everybody who can open the job can read the code. Full paths of this computer are hidden, and a text in quotes that is assigned to a
  name like `password`, `token` or `secret` becomes `***`. Other secrets are not found: do not write them in the code.
- `--pt-no-code` or `suite.code.off()` sends nothing. It needs PerfTracker 1.0.0-alpha.21 or newer, an older server refuses the file and
  the run goes on.

### Do not let the work of one test go into the next one

After many writes, a database still writes its files and cleans up. A fixed pause is too long after most tests, and too short after
some of them. With the names of the containers, a growth suite waits until they are quiet:

```python
suite.run(tests, quiet=["perf_server", "perf_database"])
```

- Quiet means that the CPU and the disk of the containers are near their level before the first step, for half a second:
  at most 0.2 CPU cores and 5 MB/s more.
- The pause (`--pause`, `ptStep(..., pause=...)`) is the shortest wait. `--settle` is the longest one, 30 seconds by default, then the
  next step starts anyway. `ptStep(..., settle=ptSettle(most=120))` is for the wait after this step.
- PerfTracker shows which tests did not start in quiet (1.0.0-alpha.21 or newer).
- It asks Docker on this computer. Without it, there is only the pause.

### Say what the tested system should do during a test, and why

A result is a number. An expectation says what the tested system should do to give it. A run then proves it or
disproves it:

```python
from perftrackerlib.expect import ptExpect
from perftrackerlib.metrics.names import container, db
from perftrackerlib.units import KiB

yield ptStep("Get an order, 8 workers", ..., expected="flat", expect=[
    ptExpect(container("database").disk_reads < 500, because="the order is read from the cache"),
    ptExpect(db.cache_read.per_request <= 8 * KiB, because="it is one block at most"),
    ptExpect(db.rows_scanned.per_request < 10, because="it is found by its key"),
])
```

A guard is an expectation about the test itself. If it is disproved, then the results of the step say nothing about the
tested system, and PerfTracker shows them as not valid.

**A growth suite has these without a word, also without `--metrics-url`,** see `perftrackerlib/guards.py`:

| Column in PerfTracker | It expects of each step |
|-----------------------|-------------------------|
| Load client | The container `client` uses less than 80% of its CPU limit and 90% of its memory, and its limit stops it for less than 5% of the time. `perf_clients_01` and so on belong to it |
| Test env | Less than 90% of the CPUs of the Docker host and of this computer, and less than 95% of the memory of the Docker host, are in use |
| Test env, only unsure | No container of the tested system is above 80% of its CPU, memory or disk limit while more than 40% of the same resource is free in the Docker host. See below |
| Background load | The containers of the profile are quiet before the step, see `quiet` of `run()` |
| Errors | No line with ERROR or worse in the logs of the server (`logs` of `run()`) and of the load client (`addLog()`), and no container that stopped or had no memory (`problems`). PerfTracker 1.0.0-alpha.21 and older show these in "Own checks" |

The suite needs `profiles` and `container_names` for it: the role `client` is the load client, and the others are the tested
system. To change or to turn off a list, give your own one:

```python
from perftrackerlib.guards import COMPUTER, GUARDS
from perftrackerlib.metrics.names import load_client

suite.run(tests, guards=[g for g in GUARDS if g is not COMPUTER])  # without one of them
suite.run(tests, guards=GUARDS + [ptExpect(load_client.cpu_percent < 50, because="...")])
suite.run(tests, guards=[], errors=[], quiet=[])                   # nothing
```

**A limit that is too low.** The server has 1 CPU and uses all of it, and 80% of the 16 CPUs around it are free: the result is
about the limit, and the product can probably do more. Then the verdict of the test env is unsure, and it tells what to raise:

    perf_server uses 99% of its limit of 1 CPU, with 80% of the 16 CPUs of the Docker host free

- The result stays valid, and all other checks use it. It needs PerfTracker 1.0.0-alpha.24: an older server shows such a
  result as not valid
- The disk has the limits `disk_iops` (or `disk_read_iops` and `disk_write_iops`) and `disk_mbps`. Its free part is the share of the time when it had no requests
- On macOS and Windows, the virtual machine of Docker is compared with the computer in the same way
- A container without a limit is not checked, and the load client has its own guards
- If the limit is what you want to test, turn it off, or choose another part that may be free:

```python
from perftrackerlib.guards import GUARDS, LIMITS, UNUSED_MEMORY
from perftrackerlib.metrics.names import unused

suite.run(tests, guards=[g for g in GUARDS if g not in LIMITS])         # none of them
suite.run(tests, guards=[g for g in GUARDS if g is not UNUSED_MEMORY])  # without the one about the memory
suite.run(tests, guards=[g for g in GUARDS if g not in LIMITS] + [
    ptExpect(unused.cpu_percent <= 60, because="...", unsure=True)])
```

An own guard with `unsure=True` works the same: if it is disproved, the result is valid and the verdict is unsure.

`--no-guards` does the same as `guards=[], errors=[]` for one run. The values of the default guards are averages of
the whole step, and the memory of the client is its highest one. The pressure of the Docker host (PSI) is a bad guard: it is high when a container waits because of its own CPU limit, also if
most CPUs of the computer are free.

- **The metrics** are `container("server")`, `container("database")`, `container("client")`, `db` (PostgreSQL), `host` and
  `docker_host`. The guards have `load_client`, `docker_host`, `this_computer`, `unused` and `errors`, which need no `--metrics-url`.
  An editor completes their names. `python3 -m perftrackerlib.metrics` prints them all with their units, and
  `python3 -m perftrackerlib.metrics cache` the ones about the cache.
- **The names of Grafana work too:** `ptExpect("Rows read", "scanned", "<", 10, per_request=True, because="...")` has the
  title of a panel and the name of its series in the dashboard of a run.
- **A mistake stops the suite before its first step:** a name that nobody measures, a share over 100%, or two bounds that
  can't be both true. `ptGrowthSuite.run()` checks it, and tells the line of the suite and the name that you could mean.
- **The value** of all other metrics is the 95th percentile of the series during the load of the step. A share is in percents: 70 is 70%.
- **`.per_request`**, or `per_request=True`, divides the value by the rate of the step, so the bound is for one request. The rate is the
  highest `loops` of the results of the step, divided by its time. Without `loops` it is not measured.
- **The reason** is the model of the author. When the expectation is disproved, it says what to look at.
- **The verdicts** are `proved`, `disproved`, and `not_measured` if the run has no such series, for example without
  `--metrics-url`. They arrive after each round, because the metrics need some seconds. A disproved one is a warning
  in the log.
- All results of a step get the expectations of the step and the guards of the run.
- It does not change the errors of the tests and the exit code of the suite, like `expected`.
- Without the growth model: `ptTest(..., expectations=perftrackerlib.expect.judge(expect, guards, usage))`.
- It needs PerfTracker 1.0.0-alpha.17 or newer. An older server ignores it.

### Say how to draw a chart

You don't have to: a rate has a white background and a shaded area under the line, a latency has a tinted background and no
shading, so they are easy to tell apart. To choose something else for a test, give it a style:

```python
from perftrackerlib.client import ptStyle, ptTest

ptTest("Accepted requests", group="API", scores=[950], style=ptStyle(line="dashed", shading=False))
```

| Field | Values | Default, higher is better | Default, `less_better` |
|-------|--------|---------------------------|------------------------|
| `line` | `"solid"`, `"dashed"`, `"dotted"` | `"solid"` | `"solid"` |
| `shading` | `True`, `False` | `True` | `False` |
| `shading_color` | `"#rrggbb"` | The color of the line | The color of the line |
| `shading_transparency` | 0 (solid) to 100 (not visible) | 85 | 85 |
| `background` | `"#rrggbb"` | White | White |
| `background_transparency` | 0 to 100 | 0 | 80 |

- Choose only what you need, everything else keeps its default. A color or a transparency of the shading turns the shading on.
- In a growth suite, `ptStep(..., style=...)` is for all results of the step, and `ptResult(..., style=...)` is for one of
  them: its fields are stronger than the same fields of the step.
- A mistake in a style stops the suite before its first test.
- The users can change the charts in PerfTracker, for themselves, for a job or for everybody. That is stronger than a style.
- It needs PerfTracker 1.0.0-alpha.15 or newer. An older server ignores it.

### Give the containers the same limits in every run

`ptProfiles` is a list of profiles, each one has the limits of the CPU, memory and disk for any set of containers. With it,
`ptGrowthSuite` has the option `--profile`, and the job shows the profile and the limits. Any other suite can set the profile of
its job itself: `suite.env_profile = {"name": "small", "about": "2 vCPU and 8 GB"}`. PerfTracker shows it from 1.0.0-alpha.4.

```
profiles = ptProfiles({
    "common": {"client": {"cpus": 4, "memory_gb": 2}},           # in every profile
    "external": {"perftracker_backend": {"cpus": 1, "memory_gb": 2}},  # on the same Docker, but not started by the suite
    "profiles": {
        "small": {"about": "2 vCPU and 8 GB",
                  "server": {"cpus": 2, "memory_gb": 8},
                  "database": {"cpus": 2, "memory_gb": 8, "disk_iops": 3600, "disk_mbps": 80}},
        "medium": {...},
    },
}, overrides, default="small")  # overrides have the same format, and only the values that differ

suite = ptGrowthSuite(..., profiles=profiles)
options = suite.parse()
docker = ptDocker()
docker.check(suite.profile)     # stops if a container does not fit, warns if all of them together do not
with open("limits.json", "w") as file:
    json.dump(suite.profile.composeFile(docker.dataDisk("postgres:18")), file)
...                             # docker compose -f compose.yaml -f limits.json up
suite.run(tests, problems=ptContainersWatch(["server", "database"]).problems)  # finds containers without memory
```

`disk_iops` and `disk_mbps` are for the reads and for the writes each. If a disk has different limits for them, use
`disk_read_iops` and `disk_write_iops` instead of `disk_iops`. An older PerfTracker does not show these two.

`docker.resize(suite.profile)` gives the virtual machine of colima the size that all containers need together. It restarts
Docker with all its containers. See `perftrackerlib/containers.py`.

### Start the tested server and its database for a run

`ptDockerStack` does what every suite with containers needs. The suite has a file for Docker Compose, and a small class:

```
from perftrackerlib.stack import ptDockerStack

class Stack(ptDockerStack):
    def __init__(self, profile):
        super().__init__("my-perf", "my_suite_perf_%s", ["stack/compose.yaml"], ".work", profile, volume="database",
                         disk_image="postgres:18-alpine")

    def start(self, existing_db, new_db):
        self.prepare(existing_db, new_db)
        self.compose("up", "-d")
        self.waitUntilReady("http://127.0.0.1:%s/readyz" % self.port("server", 8000))
```

- `prepare()` stops the containers of an earlier run and writes the limits of the profile. If there is a database of an
  earlier run, it fails, unless it gets `existing_db` (go on with it) or `new_db` (remove it)
- `waitUntilReady()` ends early if the server has stopped, or if its log says that it can't start: `stuck=["panicked at"]`
- `saveStepLogs()` gives the logs of one step, for `logs` of `ptGrowthSuite.run()`, and `problems()` the containers that stopped
  or had no memory
- `collectMetrics(suite.run_id, database_url)` before `prepare()` starts cAdvisor, node-exporter, postgres-exporter and
  vmagent with the other containers. They send everything that the dashboards need to the VictoriaMetrics of the PerfTracker
  on this computer, or of another container with `host`. `scrape` adds the metrics of the server itself. See `perftrackerlib/metrics/collectors.py`
- Two suites with the same `lock` file can't run at the same time
- `stop()` removes the containers, and the data of the database stays

### Tell where the job ran: the environment, the deployment and the configuration

A result means little without three things, and one changed field in any of them can change every result. PerfTracker keeps
them apart, shows each of them on the page of the job, and tells what differs when you compare jobs (from 1.0.0-alpha.22,
an older server ignores them):

| What | It answers | How to send it |
|---|---|---|
| Environment | What do the computers and the containers have: CPU, memory, disk, their limits | `ptHost`, `ptVM`, `ptProfiles` |
| Deployment | Which parts does the product have, how many instances, in which mode, on which nodes | `ptDeployment` |
| Configuration | Which settings did each part run with | `ptConfig` |

```
from perftrackerlib.deployment import ptDeployment
from perftrackerlib.configs import ptConfig

deployment = ptDeployment("3 servers, database with replicas")
deployment.add("server", "Shop", instances=3, mode=ptDeployment.REPLICATED, nodes=servers, uses=["database", "cache"])
deployment.add("database", "PostgreSQL", "16.4", instances=3, mode=ptDeployment.PRIMARY_REPLICA, nodes=databases)
deployment.add("cache", "Redis", managed=True)                 # a service of the cloud
suite.setDeployment(deployment)

suite.addConfig(ptConfig.fromPostgres(connection, node=database))          # all of pg_settings, with the defaults
suite.addConfig(ptConfig.fromFile("server.yaml", "server", skip=["tokens.*"]))
suite.addConfig(ptConfig.fromDict({"pool": {"size": 20}}, "server", "Connection pool"))
for config in stack.configs(suite_with_profiles.nodes):        # ptDockerStack: how Docker runs each container, and the kernel
    suite.addConfig(config)
```

- The modes are `SINGLE`, `REPLICATED` (equal instances behind a balancer), `PRIMARY_REPLICA`, `CLUSTER` and `SHARDED`.
  Each role is in a deployment once, and `uses` tells which roles a component sends its requests to
- `ptGrowthSuite.describe()` with profiles makes the deployment itself: each container of the profile is a component with one
  instance, and its name and version come from the `software` of its node. Give it `deployment=` for another one
- On the page of a suite, the runs of another deployment have their own history, so their trends are not mixed
- The readers: `fromPostgres` (pg_settings), `fromMySQL` (the global variables), `fromRedis` (CONFIG GET), `fromFile` (JSON,
  YAML with PyYAML installed, TOML from Python 3.11, INI and lines like `name = value`), `fromDict`, `fromEnv`, `fromDockerContainer` (image, command, variables,
  limits, mounts) and `fromKernel` (swappiness, huge pages, the limits of connections and files). Read the running software,
  and not the file that somebody meant to use
- Secrets stay on your computer. The value of a setting with a name like `password`, `secret`, `token` or `api_key` is sent
  as `***`, and so is the password inside of an address or of a text like `user=shop password=...`. `skip` leaves out the
  settings that differ in every run, a port that Docker has chosen for example. `attach=True` of `fromFile` also sends the
  whole file, so do not use it for a file with secrets
- A job has at most 64 configurations, each with at most 5000 settings. Call `addConfig()` when the product runs, before
  the job is sent for the last time

### Tell what the suite is and what it can run with

Every job tells the version of perftracker-lib, and there is no option to hide it: another version can measure in another
way. PerfTracker shows it on the page of the job and in every comparison. The job also describes its suite, for the page of the
suite (from 1.0.0-alpha.23, an older server ignores it). Most of it needs no code:

| What | Where it comes from |
|---|---|
| Description | The first paragraph of the docstring of the main file |
| Link to the source code | The page of the main file in GitHub or GitLab, from the remote `origin` of the git checkout |
| Command line options | The parser that `suite.addOptions()` got, and all options of `ptGrowthSuite` |
| Infra profiles | `ptProfiles` of `ptGrowthSuite`, with the limits of each container |
| Deployments | The deployment of the job |

A suite can tell more, or something else:

```
suite = ptSuite(description="Load tests of the shop", source_url="https://git.example.com/shop/perf")
suite.setKnownProfiles(profiles)                      # ptProfiles, if the suite is not a ptGrowthSuite
suite.setKnownDeployments([single_node, cluster])     # all ptDeployment that the suite can run with
```

`ptGrowthSuite` has the arguments `description`, `source_url` and `deployments`. The default value of an option with a name
like `password` or `token` is sent as `***`. `--pt-no-code` sends no link that the library has found.

### Upload pre-generated files with tests results:

Sometimes you don't want to write a python suite and just grab some files and export results. In this case
you can use the pt-suite-uploader.py tool to parse test/json files (or even launch an external tool) and then
upload results:
```
python3 ./tools/pt-suite-uploader.py -f ./examples/data/sample.txt
python3 ./tools/pt-suite-uploader.py -f -j ./examples/data/sample.json
python3 ./tools/pt-suite-uploader.py -- /bin/echo "tag: my test; score: 2.3;"
...
```

### Manage artifacts (i.e. jobs and tests attachments)

The perftracker server supports [artifact management](https://github.com/perfguru87/perftracker)
An artifact is a file which can be stored as blob file and linked to test or job run, for example
it can be test or job log, dump or some test data. Many to many links are allowed

There are three ways how clients can managet the artifacts:
1. perftracker REST API
2. perftrackerlib/client.py - ptArfitact() class
3. the ./tools/pt-artifact-ctl.py tool (see --help)

Short introuduction to pt-artifact-ctl.py:

a) Help

```
pt-artifact-ctl.py --help
Usage: pt-artifact-ctl.py [options] command [command parameters]

Description:
    pt-artifact-ctl.py [options] upload ARTIFACT_FILE_TO_UPLOAD [ARTIFACT_UUID]
    pt-artifact-ctl.py [options] update ARTIFACT_UUID
    pt-artifact-ctl.py [options] delete ARTIFACT_UUID
    pt-artifact-ctl.py [options] info ARTIFACT_UUID
    pt-artifact-ctl.py [options] link ARTIFACT_UUID OBJECT_UUID
    pt-artifact-ctl.py [options] unlink ARTIFACT_UUID OBJECT_UUID
    pt-artifact-ctl.py [options] list [LIMIT]
    pt-artifact-ctl.py [options] download ARTIFACT_UUID ARTIFACT_FILE_TO_SAVE

Options:
  -h, --help                  show this help message and exit
  -v, --verbose               enable verbose mode
  -p PT_SERVER_URL, --pt-server-url=PT_SERVER_URL
                              perftracker url, default http://127.0.0.1:9000
  -d DESCRIPTION, --description=DESCRIPTION
                              artifact description
  -m MIME, --mime=MIME        artifact mime type, default is guessed or
                              'application/octet-stream'
  -f FILENAME, --filename=FILENAME
                              override artifact file name by given name
  -z, --compression           inline decompression on every file view or
                              download
  -i, --inline                inline view in browser (do not download on click)
  -t TTL, --ttl=TTL           time to live (days), default=180, 0 - infinite
```

b) Upload an artifact and link in to the test with uuid = $TEST_UUID

```
./pt-artifact-ctl.py upload ~/my_test.log
./pt-artifact-ctl.py link $ARTIFACT_UUID $TEST_UUID
```

c) Upload an artifact, set infinite time to live, enable dynamic compression and enable inline view in the browser

```
./pt-artifact-ctl.py upload ~/my_test.log -iz -t 0
```

## Contributing a patch

Make a change and test your code before commit:
```
python ./test.py
```

The tests need a perftracker server on http://127.0.0.1:9000 with a project named `Test`. GitHub Actions runs
them for every pull request on all the supported Python versions.

### The catalog of the metrics

`perftrackerlib/metrics/schemas/metrics.json` has everything that a suite can expect something from. Its entries are
instances of a type of the [Global Type System](https://github.com/GlobalTypeSystem/gts-spec), `metric.json` next to it.
After a new series in `perftrackerlib/metrics/usage.py`, add it to the catalog and write the Python names again:

```
python tools/generate-metric-names.py
```

The tests compare all three. One of them needs [gts-python](https://github.com/GlobalTypeSystem/gts-python) and is skipped
without it. GitHub Actions has it.

## Releasing a new version

1. Update the version in `perftrackerlib/__init__.py` and in the `*.spec` files, and merge it to `master`
2. Tag this commit and push the tag, e.g. `git tag v1.2.3 && git push origin v1.2.3`

GitHub Actions then runs the tests, checks that the tag matches the version, and publishes the package to PyPI.

## Release notes

See [http://www.perftracker.org/client/#Release_Notes](http://www.perftracker.org/client/#Release_Notes)
