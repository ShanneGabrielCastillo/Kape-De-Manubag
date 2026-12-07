/**
 * Tests for forced-resynchronisation recovery (audit C3).
 *
 * A forced resync (`invalid_cursor`, `resync_required`, client batch-budget
 * exhaustion) replaces the feed's position with a newer baseline. That
 * baseline carries counts, not rows, so every order changed since the last
 * delivered position is skipped and nothing in the page recovers it.
 *
 * The fix is a page reload, and it is opt-in only (`data-live-resync="reload"`):
 * only a page that can rebuild itself from the server may reload. The POS
 * holds unsaved order state and stays opted out.
 *
 * These tests drive the real module out of `realtime.js` inside a `node:vm`
 * context with a minimal fake DOM, so the production file needs no test-only
 * exports and no new testing framework.
 *
 * Run with:  node --test static/js/tests/resync.test.js
 * No npm dependencies: node:test + node:assert only.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'realtime.js'), 'utf8',
);

// ── Harness ─────────────────────────────────────────────────────────────────

// Renders realtime.js with the given <body> data attributes and returns the
// page's reload counter plus the feed options the page registered.
function loadPage(dataset) {
  const reloads = [];
  let created = null;

  const sandbox = {
    console,
    document: {
      body: { dataset: Object.assign({}, dataset) },
      getElementById: () => null,
      querySelector: () => null,
      addEventListener() {},
      removeEventListener() {},
    },
    setTimeout: () => 1,
    clearTimeout: () => {},
    addEventListener() {},
    removeEventListener() {},
    location: { reload() { reloads.push(true); } },
  };

  sandbox.KDM_URLS = {
    orderLiveBaseline: '/orders/api/live/baseline/',
    orderLiveFeed: '/orders/api/live/',
    awaitingCount: '/orders/api/awaiting-count/',
  };
  // The badge poller is irrelevant here; it must simply not be affected.
  sandbox.KDMPoll = {
    create: () => ({ start() {}, stop() {}, runNow() {} }),
  };
  sandbox.KDMOrderFeed = {
    create(options) {
      created = options;
      return { start() {}, stop() {}, runNow() {} };
    },
  };

  vm.createContext(sandbox);
  vm.runInContext('globalThis.window = globalThis;', sandbox);
  vm.runInContext(SOURCE, sandbox, { filename: 'realtime.js' });
  sandbox.RealtimeConnection.connect();

  assert.ok(created, 'the order feed was never created');
  assert.strictEqual(
    typeof created.onResync, 'function', 'the feed never received an onResync hook',
  );

  return {
    reloads,
    options: created,
    resync(reason) { created.onResync(reason); },
  };
}

// The three attributes actually rendered by the templates.
const DASHBOARD = { realtime: 'true', liveInterval: '30000', liveResync: 'reload' };
const ORDER_LIST = { realtime: 'true', liveResync: 'reload' };
const POS = { realtime: 'true' };   // holds unsaved order state: opted out

const FORCED = ['invalid_cursor', 'resync_required', 'batch_budget', 'malformed_page'];

// ── Opted-in pages ──────────────────────────────────────────────────────────

test('resync: an opted-in page reloads once for each forced reason', () => {
  FORCED.forEach((reason) => {
    const page = loadPage(DASHBOARD);
    page.resync(reason);
    assert.deepStrictEqual(page.reloads, [true], `no reload for ${reason}`);
  });

  const orderList = loadPage(ORDER_LIST);
  orderList.resync('invalid_cursor');
  assert.strictEqual(orderList.reloads.length, 1,
    'the order list opts in too');
});

test('resync: repeated forced resyncs reload only once per page lifecycle', () => {
  const page = loadPage(DASHBOARD);

  page.resync('invalid_cursor');
  page.resync('invalid_cursor');
  page.resync('resync_required');
  page.resync('batch_budget');

  assert.deepStrictEqual(page.reloads, [true],
    'a single reload is enough: the page is being rebuilt anyway');
});

// ── Opted-out pages ─────────────────────────────────────────────────────────

test('resync: the POS does not reload (no opt-in attribute)', () => {
  const page = loadPage(POS);

  FORCED.forEach((reason) => page.resync(reason));

  assert.deepStrictEqual(page.reloads, [],
    'the POS keeps unsaved order state and must never auto-reload');
});

test('resync: an unexpected attribute value is not an opt-in', () => {
  const page = loadPage({ realtime: 'true', liveResync: 'notify' });

  FORCED.forEach((reason) => page.resync(reason));

  assert.deepStrictEqual(page.reloads, []);
});

// ── Reasons that must never reload ──────────────────────────────────────────

test('resync: an unrecognised reason never reloads', () => {
  const page = loadPage(DASHBOARD);

  page.resync('network_error');
  page.resync('timeout');
  page.resync(undefined);

  assert.deepStrictEqual(page.reloads, []);
});

test('resync: auth expiry, failures and state changes never reload', () => {
  const page = loadPage(DASHBOARD);

  page.options.onAuthExpired();
  page.options.onForbidden();
  page.options.onBaselineError();
  page.options.onGiveUp();
  if (typeof page.options.onError === 'function') page.options.onError(new Error('x'), 1);
  page.options.onStateChange('error', { failures: 1 });

  assert.deepStrictEqual(page.reloads, []);
});
