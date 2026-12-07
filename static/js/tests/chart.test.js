/**
 * Regression tests for dashboard chart request ownership (audit C4).
 *
 * A chart-period request may settle after a newer click has started. The
 * loading skeleton, the period buttons, the chart data and the period labels
 * belong to the newest request only. The period name alone is not enough:
 * Month -> Week -> Month reuses "month", so each request carries a monotonic id.
 *
 * These tests extract the real chart-period block from the dashboard template
 * and run it in a `node:vm` context with a controlled latest-request-wins
 * fetcher and a minimal fake DOM, so the production template needs no
 * test-only exports.
 *
 * Run with:  node --test static/js/tests/chart.test.js
 * No npm dependencies: node:test + node:assert only.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const TEMPLATE = fs.readFileSync(
  path.join(__dirname, '..', '..', '..', 'templates', 'dashboard', 'index.html'),
  'utf8',
);

const START_MARKER = 'const chartFetcher = (window.KDMPoll';
const END_MARKER = '// \u2500\u2500 Real-time: dashboard statistics refresh';
const START = TEMPLATE.indexOf(START_MARKER);
const END = TEMPLATE.indexOf(END_MARKER, START);
if (START === -1 || END === -1) {
  throw new Error('could not locate the dashboard chart-period script');
}
const LOAD_CHART_SOURCE = TEMPLATE.slice(START, END);

// ── Harness ─────────────────────────────────────────────────────────────────

function abortError() {
  const err = new Error('Aborted');
  err.name = 'AbortError';
  return err;
}

function createClassList() {
  const names = new Set();
  return {
    add() { for (let i = 0; i < arguments.length; i += 1) names.add(arguments[i]); },
    remove() { for (let i = 0; i < arguments.length; i += 1) names.delete(arguments[i]); },
    contains(name) { return names.has(name); },
  };
}

function makeButton(period, label) {
  return {
    dataset: { period },
    textContent: label,
    disabled: false,
    classList: createClassList(),
  };
}

// A controllable implementation of KDMPoll.latest(). It mirrors the real
// module's latest-wins contract: each run supersedes the previous one (and
// aborts it by default), but a test can let responses settle out of order.
function createLatest(options) {
  const opts = options || {};
  let seq = 0;
  let inFlight = null;
  const entries = [];

  function abort() {
    if (!inFlight) return;
    const entry = inFlight;
    inFlight = null;
    entry.reject(abortError());
  }

  function run(url, init) {
    const token = ++seq;
    if (opts.abortOnSupersede !== false) abort();

    let resolve;
    let reject;
    const promise = new Promise(function (res, rej) {
      resolve = res;
      reject = rej;
    });
    const entry = { token, url, init, promise, resolve, reject };
    inFlight = entry;
    entries.push(entry);
    promise.then(
      function () { if (inFlight === entry) inFlight = null; },
      function () { if (inFlight === entry) inFlight = null; },
    );
    return promise;
  }

  return {
    entries,
    run,
    abort,
    isBusy() { return !!inFlight; },
    resolve(entry, data, status) {
      const code = status || 200;
      entry.resolve({
        token: entry.token,
        status: code,
        ok: code >= 200 && code < 300,
        data,
      });
    },
    reject(entry, err) { entry.reject(err); },
  };
}

function makeResponse(body, status) {
  const code = status || 200;
  return {
    status: code,
    ok: code >= 200 && code < 300,
    headers: { get() { return 'application/json'; } },
    async json() { return body; },
  };
}

// Values recorded inside the vm belong to another realm, so compare a plain
// JSON snapshot rather than relying on cross-realm prototype identity.
function snapshot(value) {
  return JSON.parse(JSON.stringify(value));
}

function createHarness(options) {
  const opts = options || {};
  const calls = { chart: [], empty: [], error: [], top: [], movement: [], summary: [] };
  const buttons = [makeButton('week', 'Week'), makeButton('month', 'Month')];
  buttons[0].classList.add('active');

  const chartLoading = { classList: createClassList() };
  const document = {
    querySelectorAll(selector) {
      return selector === '.period-btn' ? buttons.slice() : [];
    },
    querySelector(selector) {
      if (selector === '.period-btn.active') {
        return buttons.find(function (b) {
          return b.classList.contains('active');
        }) || null;
      }
      return null;
    },
    getElementById(id) {
      return id === 'chart-loading' ? chartLoading : null;
    },
  };

  const sandbox = {
    console: { log() {}, warn() {}, error() {} },
    document,
    fetch: opts.fetch,
    setTimeout,
    clearTimeout,
    __chartCalls: calls.chart,
    __emptyCalls: calls.empty,
    __errorCalls: calls.error,
    __topLabels: calls.top,
    __movementLabels: calls.movement,
    __summaryCalls: calls.summary,
  };
  if (opts.latest) sandbox.KDMPoll = { latest: () => opts.latest };

  const wrapper = `
(function () {
  'use strict';
  const chartDataUrl = '/dashboard/chart-data/';
  const summaryUrl = '/dashboard/summary/';
  let currentChartData = null;
  function initSalesChart(labels, data) {
    globalThis.__chartCalls.push({ labels: labels, data: data });
  }
  function updateChartEmptyState(values) {
    globalThis.__emptyCalls.push(values);
  }
  function showChartError() {
    globalThis.__errorCalls.push(true);
  }
  function updateTopProductsPeriodLabel(period) {
    globalThis.__topLabels.push(period);
  }
  function updateMovementSummaryPeriodLabel(period) {
    globalThis.__movementLabels.push(period);
  }
  function fetchDashboardSummary(options) {
    globalThis.__summaryCalls.push(options || {});
  }
${LOAD_CHART_SOURCE}
  globalThis.__loadChart = loadChart;
  globalThis.__getCurrentData = function () { return currentChartData; };
})();
`;

  vm.createContext(sandbox);
  vm.runInContext('globalThis.window = globalThis;', sandbox);
  vm.runInContext(wrapper, sandbox, { filename: 'dashboard-chart.js' });

  return {
    calls,
    buttons,
    weekBtn: buttons[0],
    monthBtn: buttons[1],
    chartLoading,
    latest: opts.latest,
    loadChart: sandbox.__loadChart,
    getCurrentData: sandbox.__getCurrentData,
  };
}

// ── Tests ───────────────────────────────────────────────────────────────────

test('chart: a superseded request cannot clear the loading state', async () => {
  const latest = createLatest();
  const h = createHarness({ latest });

  const pMonth = h.loadChart('month', h.monthBtn);
  const pWeek = h.loadChart('week', h.weekBtn);

  // Week superseded Month, so Month's abort rejects and settles first.
  await pMonth;

  assert.strictEqual(h.chartLoading.classList.contains('show'), true,
    'the skeleton must stay visible for the request that now owns it');
  assert.strictEqual(h.weekBtn.disabled, true,
    'the newest button must stay disabled while its request is pending');
  assert.strictEqual(h.weekBtn.textContent, '...',
    'the newest button must keep its loading text');
  assert.deepStrictEqual(snapshot(h.calls.chart), [],
    'a superseded request must not apply chart data');
  assert.deepStrictEqual(h.calls.error, [],
    'an abort must not be reported as a chart error');
  assert.deepStrictEqual(h.calls.top, []);
  assert.deepStrictEqual(snapshot(h.calls.summary), []);

  latest.resolve(latest.entries[1], { labels: ['Mon'], data: [10] });
  await pWeek;

  assert.strictEqual(h.chartLoading.classList.contains('show'), false,
    'the owning request clears the skeleton');
  assert.strictEqual(h.weekBtn.disabled, false,
    'the owning request restores its button');
  assert.strictEqual(h.weekBtn.textContent, 'Week');
  assert.deepStrictEqual(snapshot(h.calls.chart), [{ labels: ['Mon'], data: [10] }]);
  assert.deepStrictEqual(h.calls.top, ['week']);
  assert.deepStrictEqual(snapshot(h.calls.summary), [{ skipChart: true }]);
});

test('chart: Month -> Week -> Month applies only the newest Month request', async () => {
  // Responses are allowed to settle out of order: this exercises the request
  // id directly rather than relying solely on the fetcher aborting an older
  // request.
  const latest = createLatest({ abortOnSupersede: false });
  const h = createHarness({ latest });

  const pMonthA = h.loadChart('month', h.monthBtn);
  const pWeekB = h.loadChart('week', h.weekBtn);
  const pMonthC = h.loadChart('month', h.monthBtn);

  // The first Month request settles while the newest Month is still pending.
  latest.resolve(latest.entries[0], { labels: ['A'], data: [1] });
  await pMonthA;

  assert.deepStrictEqual(snapshot(h.calls.chart), [],
    'Month A must not overwrite the chart');
  assert.strictEqual(h.getCurrentData(), null,
    'Month A must not update currentChartData');
  assert.strictEqual(h.chartLoading.classList.contains('show'), true,
    'Month C still owns the loading skeleton');
  assert.strictEqual(h.monthBtn.disabled, true,
    'Month A must not re-enable the button Month C is loading');
  assert.strictEqual(h.monthBtn.textContent, '...');
  assert.strictEqual(h.monthBtn.classList.contains('active'), true,
    'Month C keeps the active button state');
  assert.deepStrictEqual(h.calls.top, []);
  assert.deepStrictEqual(h.calls.movement, []);
  assert.deepStrictEqual(snapshot(h.calls.summary), []);

  latest.resolve(latest.entries[2], { labels: ['C'], data: [3] });
  await pMonthC;

  assert.deepStrictEqual(snapshot(h.calls.chart), [{ labels: ['C'], data: [3] }],
    'only Month C applies its data');
  assert.deepStrictEqual(snapshot(h.getCurrentData()), [3]);
  assert.strictEqual(h.chartLoading.classList.contains('show'), false);
  assert.strictEqual(h.monthBtn.disabled, false);
  assert.strictEqual(h.monthBtn.textContent, 'Month');
  assert.deepStrictEqual(h.calls.top, ['month']);
  assert.deepStrictEqual(h.calls.movement, ['month']);
  assert.deepStrictEqual(snapshot(h.calls.summary), [{ skipChart: true }]);

  // The middle Week request is stale too; settling it late changes nothing.
  latest.resolve(latest.entries[1], { labels: ['B'], data: [2] });
  await pWeekB;
  assert.deepStrictEqual(snapshot(h.calls.chart), [{ labels: ['C'], data: [3] }]);
  assert.strictEqual(h.monthBtn.textContent, 'Month');
  assert.strictEqual(h.monthBtn.disabled, false);
});

test('chart: a stale failure cannot show the chart error or steal loading', async () => {
  const latest = createLatest({ abortOnSupersede: false });
  const h = createHarness({ latest });

  const pOld = h.loadChart('month', h.monthBtn);
  const pNew = h.loadChart('week', h.weekBtn);

  latest.reject(latest.entries[0], new Error('boom'));
  await pOld;

  assert.deepStrictEqual(h.calls.error, [],
    'a stale failure must not call showChartError');
  assert.deepStrictEqual(snapshot(h.calls.chart), []);
  assert.deepStrictEqual(h.calls.empty, [],
    'a stale failure must not touch the empty state');
  assert.strictEqual(h.chartLoading.classList.contains('show'), true,
    'the newest request retains ownership of the loading UI');
  assert.strictEqual(h.weekBtn.disabled, true);
  assert.strictEqual(h.weekBtn.textContent, '...');
  assert.strictEqual(h.weekBtn.classList.contains('active'), true,
    'a stale failure must not clear the newest active button');
  assert.deepStrictEqual(h.calls.top, []);
  assert.deepStrictEqual(snapshot(h.calls.summary), []);

  latest.resolve(latest.entries[1], { labels: ['W'], data: [7] });
  await pNew;

  assert.deepStrictEqual(snapshot(h.calls.chart), [{ labels: ['W'], data: [7] }]);
  assert.strictEqual(h.chartLoading.classList.contains('show'), false);
  assert.strictEqual(h.weekBtn.disabled, false);
});

test('chart fallback fetch: a superseded response cannot clear loading', async () => {
  const deferred = [];
  function fakeFetch(url) {
    let resolve;
    let reject;
    const promise = new Promise(function (res, rej) {
      resolve = res;
      reject = rej;
    });
    deferred.push({
      url,
      resolve(body) { resolve(makeResponse(body)); },
      reject,
    });
    return promise;
  }

  const h = createHarness({ fetch: fakeFetch });
  const pMonth = h.loadChart('month', h.monthBtn);
  const pWeek = h.loadChart('week', h.weekBtn);

  // The older response lands first and must be discarded.
  deferred[0].resolve({ labels: ['M'], data: [4] });
  await pMonth;

  assert.deepStrictEqual(snapshot(h.calls.chart), [],
    'the fallback path must discard a superseded response');
  assert.strictEqual(h.chartLoading.classList.contains('show'), true);
  assert.strictEqual(h.weekBtn.disabled, true);
  assert.strictEqual(h.weekBtn.textContent, '...');

  deferred[1].resolve({ labels: ['W'], data: [8] });
  await pWeek;

  assert.deepStrictEqual(snapshot(h.calls.chart), [{ labels: ['W'], data: [8] }]);
  assert.deepStrictEqual(h.calls.top, ['week']);
  assert.deepStrictEqual(snapshot(h.calls.summary), [{ skipChart: true }]);
  assert.strictEqual(h.chartLoading.classList.contains('show'), false);
  assert.strictEqual(h.weekBtn.disabled, false);
  assert.strictEqual(h.weekBtn.textContent, 'Week');
});
