// Each worker repeats one GET request
import http from 'k6/http';
import { Counter, Trend } from 'k6/metrics';
import { repeat, TREND_STATS } from './pt.js';

export { handleSummary } from './pt.js';

const WORKERS = Number(__ENV.WORKERS || 1);
const SECONDS = Number(__ENV.SECONDS || 5);

const duration = new Trend('get_duration', true);
const failed = new Counter('get_failed');

export const options = {
  scenarios: {
    get: { executor: 'per-vu-iterations', vus: WORKERS, iterations: 1, maxDuration: `${SECONDS + 60}s` },
  },
  summaryTrendStats: TREND_STATS,
};

export default function () {
  repeat((measure) => {
    const response = http.get(__ENV.URL);
    if (response.status !== 200) failed.add(1);
    if (measure) duration.add(response.timings.duration);
  }, { seconds: SECONDS, workers: WORKERS, warmup: 3 });
}
