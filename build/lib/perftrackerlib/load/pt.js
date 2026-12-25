// Helper of perftrackerlib for k6 scripts, see ptK6 in perftrackerlib/load/k6.py. ptK6.copyHelper() copies it to
// your scripts. Do not change the copy.
import exec from 'k6/execution';
import { Trend } from 'k6/metrics';

// Unix time in ms
const started = new Trend('pt_started');
const finished = new Trend('pt_finished');

/** For `summaryTrendStats` in the options of a script. */
export const TREND_STATS = ['avg', 'min', 'med', 'p(50)', 'p(90)', 'p(95)', 'p(99)', 'max', 'count'];

/** Number of this worker, from 0. */
export const worker = () => exec.vu.idInTest - 1;

/** The part of `total` that this worker has to do. The sum over all workers is exactly `total`. */
export function share(total, workers) {
  return Math.floor(total / workers) + (worker() < total % workers ? 1 : 0);
}

/** Calls `run()`. The time of the test is from the first start to the last end of all workers. */
export function measured(run) {
  started.add(Date.now());
  try {
    return run();
  } finally {
    finished.add(Date.now());
  }
}

/**
 * Calls `run(true)` again and again for `seconds`, or until all workers together have done it `loops` times.
 * Before that, calls `run(false)` `warmup` times: the first requests open the connection, do not measure them.
 */
export function repeat(run, { seconds = Infinity, loops = 0, workers = 1, warmup = 0 }) {
  if (!loops && seconds === Infinity) throw new Error('repeat() needs seconds or loops');
  for (let i = 0; i < warmup; i++) run(false);
  const count = loops ? share(loops, workers) : Infinity;
  measured(() => {
    const end = Date.now() + seconds * 1000;
    for (let i = 0; i < count && Date.now() < end; i++) run(true);
  });
}

/** Export it from the script: `export { handleSummary } from './pt.js';` */
export function handleSummary(data) {
  const text = JSON.stringify(data, null, 2);
  // Without perftrackerlib, k6 shows the results
  return { [__ENV.PT_SUMMARY || 'stdout']: text };
}
