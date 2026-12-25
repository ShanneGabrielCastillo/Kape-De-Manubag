/**
 * Tests for the Stage 2 polling engine and order-feed client.
 *
 * Run with:  node --test static/js/tests/polling.test.js
 * No npm dependencies: node:test + node:assert only. Timers, randomness,
 * visibility, connectivity, fetch and the poller itself are injected, so
 * every timing/ordering assertion is deterministic.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');

const KDMPoll = require('../polling.js');
const KDMOrderFeed = require('../order_feed.js');

// ── Harness ─────────────────────────────────────────────────────────────────

function flush(times = 6) {
  let p = Promise.resolve();
  for (let i = 0; i < times; i += 1) {
    p = p.then(() => new Promise((resolve) => setImmediate(resolve)));
  }
  return p;
}

function fakeClock() {
  let now = 0;
  let seq = 0;
  const timers = new Map();
  return {
    setTimeout(fn, ms) {
      seq += 1;
      timers.set(seq, { at: now + ms, fn });
      return seq;
    },
    clearTimeout(id) { timers.delete(id); },
    async advance(ms) {
      now += ms;
      for (const [id, timer] of Array.from(timers.entries())) {
        if (timer.at <= now) {
          timers.delete(id);
          timer.fn();
        }
      }
      await flush(10);
    },
    pending() {
      return Array.from(timers.values()).map((t) => t.at - now);
    },
  };
}

function response(status, body, headers) {
  return {
    status,
    ok: status >= 200 && status < 300,
    redirected: false,
    url: 'http://testserver/',
    headers: {
      get(name) {
        const key = String(name).toLowerCase();
        const map = headers || {};
        return map[key] !== undefined ? map[key] : null;
      },
    },
    json: async () => body,
  };
}

function engine(overrides) {
  const clock = fakeClock();
  const opts = Object.assign({
    url: '/poll/',
    interval: 1000,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    random: () => 0.5,
    isHidden: () => false,
    isOnline: () => true,
    fetch: async () => response(200, { ok: true }),
  }, overrides || {});
  const poller = KDMPoll.create(opts);
  return { poller, clock };
}

function fakeDocument() {
  const listeners = {};
  return {
    hidden: false,
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener(type, fn) {
      const list = listeners[type] || [];
      const index = list.indexOf(fn);
      if (index >= 0) list.splice(index, 1);
    },
    fire(type) { (listeners[type] || []).slice().forEach((fn) => fn()); },
  };
}

// ── Engine ──────────────────────────────────────────────────────────────────

test('engine: exactly one in-flight request per task', async () => {
  let calls = 0;
  let resolveFetch = null;
  const { poller } = engine({
    fetch: () => {
      calls += 1;
      return new Promise((resolve) => { resolveFetch = resolve; });
    },
  });

  poller.start();
  await flush();
  assert.strictEqual(calls, 1);
  assert.strictEqual(poller.isBusy(), true);

  poller.runNow();
  poller.runNow();
  await flush();
  assert.strictEqual(calls, 1, 'overlapping ticks must not start a second request');

  resolveFetch(response(200, { ok: true }));
  await flush();
  assert.strictEqual(poller.isBusy(), false);
  poller.stop();
});

test('engine: success schedules the next visible interval', async () => {
  const { poller, clock } = engine();
  poller.start();
  await flush();

  assert.deepStrictEqual(clock.pending(), [1000]);
  poller.stop();
  assert.deepStrictEqual(clock.pending(), []);
});

test('engine: failures back off and stop at the bounded failure count', async () => {
  let lastFailures = 0;
  const gaveUp = [];
  const { poller, clock } = engine({
    backoff: [5000, 10000, 20000],
    maxFailures: 4,
    fetch: async () => { throw new Error('network down'); },
    onError: (err, count) => { lastFailures = count; },
    onGiveUp: () => gaveUp.push('gave_up'),
  });

  poller.start();
  await flush();
  assert.strictEqual(lastFailures, 1);
  assert.deepStrictEqual(clock.pending(), [5000]);

  await clock.advance(5000);
  assert.deepStrictEqual(clock.pending(), [10000]);

  await clock.advance(10000);
  assert.deepStrictEqual(clock.pending(), [20000]);

  await clock.advance(20000);
  assert.strictEqual(poller.isRunning(), false, 'must stop after maxFailures');
  assert.deepStrictEqual(gaveUp, ['gave_up']);
  assert.deepStrictEqual(clock.pending(), [], 'no unbounded retry loop');
});

test('engine: 401 stops the poller and reports auth expiry', async () => {
  let expired = 0;
  const { poller, clock } = engine({
    fetch: async () => response(401, { error: 'auth_required' }),
    onAuthExpired: () => { expired += 1; },
  });

  poller.start();
  await flush();

  assert.strictEqual(expired, 1);
  assert.strictEqual(poller.isRunning(), false);
  assert.deepStrictEqual(clock.pending(), []);
});

test('engine: MFA 403 navigates to the supplied safe redirect', async () => {
  const assigned = [];
  globalThis.location = { assign: (url) => assigned.push(url) };

  const { poller } = engine({
    fetch: async () => response(403, {
      error: 'mfa_required',
      redirect: '/accounts/mfa/challenge/?next=/',
    }),
  });

  poller.start();
  await flush();

  assert.deepStrictEqual(assigned, ['/accounts/mfa/challenge/?next=/']);
  assert.strictEqual(poller.isRunning(), false);
  delete globalThis.location;
});

test('engine: a permission 403 stops polling without navigation', async () => {
  let forbidden = null;
  const assigned = [];
  globalThis.location = { assign: (url) => assigned.push(url) };

  const { poller } = engine({
    fetch: async () => response(403, { error: 'forbidden' }),
    onForbidden: (data) => { forbidden = data; },
  });

  poller.start();
  await flush();

  assert.deepStrictEqual(forbidden, { error: 'forbidden' });
  assert.deepStrictEqual(assigned, []);
  assert.strictEqual(poller.isRunning(), false);
  delete globalThis.location;
});

test('engine: 400 invalid_cursor stops and signals resynchronisation', async () => {
  let invalid = 0;
  const { poller, clock } = engine({
    fetch: async () => response(400, { error: 'invalid_cursor' }),
    onInvalidCursor: () => { invalid += 1; },
  });

  poller.start();
  await flush();

  assert.strictEqual(invalid, 1);
  assert.strictEqual(poller.isRunning(), false);
  assert.deepStrictEqual(clock.pending(), []);
});

test('engine: an HTML response is never parsed as JSON and retries', async () => {
  let parsed = 0;
  const errors = [];
  const { poller } = engine({
    fetch: async () => ({
      status: 200,
      ok: true,
      redirected: false,
      url: 'http://testserver/accounts/login/',
      headers: { get: () => 'text/html; charset=utf-8' },
      json: async () => { parsed += 1; return {}; },
    }),
    onError: (err) => errors.push(err.message),
  });

  poller.start();
  await flush();

  assert.strictEqual(parsed, 0);
  assert.strictEqual(errors.length, 1);
  assert.match(errors[0], /content type/i);
  assert.strictEqual(poller.isRunning(), true, 'a retryable failure keeps polling');
  poller.stop();
});

test('engine: hidden tab pauses, visible tab refreshes immediately', async () => {
  const doc = fakeDocument();
  globalThis.document = doc;
  let calls = 0;
  const { poller } = engine({
    hiddenInterval: null,
    isHidden: () => doc.hidden,
    fetch: async () => { calls += 1; return response(200, {}); },
  });
  poller.start();
  await flush();
  assert.strictEqual(calls, 1);

  doc.hidden = true;
  doc.fire('visibilitychange');
  await flush();
  assert.strictEqual(calls, 1, 'no request while paused/hidden');

  doc.hidden = false;
  doc.fire('visibilitychange');
  await flush();
  assert.strictEqual(calls, 2, 'becoming visible refreshes immediately');
  poller.stop();
  delete globalThis.document;
});

test('engine: hidden tab can use a slower interval instead of pausing', async () => {
  const doc = fakeDocument();
  globalThis.document = doc;
  const { poller, clock } = engine({
    hiddenInterval: 30000,
    isHidden: () => doc.hidden,
  });
  poller.start();
  await flush();
  assert.deepStrictEqual(clock.pending(), [1000]);

  doc.hidden = true;
  doc.fire('visibilitychange');
  await flush();
  assert.deepStrictEqual(clock.pending(), [30000]);

  poller.stop();
  delete globalThis.document;
});

test('engine: offline suspends polling and reconnecting resumes it', async () => {
  let online = true;
  let calls = 0;
  const { poller } = engine({
    isOnline: () => online,
    fetch: async () => { calls += 1; return response(200, {}); },
  });

  poller.start();
  await flush();
  assert.strictEqual(calls, 1);

  online = false;
  poller.runNow();
  await flush();
  assert.strictEqual(calls, 1, 'no request while offline');

  online = true;
  poller.runNow();
  await flush();
  assert.strictEqual(calls, 2);
  poller.stop();
});

test('engine: onRequestStart fires when a request actually begins, once per request', async () => {
  const first = deferred();
  const starts = [];
  let calls = 0;
  const { poller, clock } = engine({
    fetch: () => {
      calls += 1;
      return calls === 1 ? first.promise : Promise.resolve(response(200, {}));
    },
    onRequestStart: (info) => starts.push(info.url),
  });

  poller.start();
  await flush();
  assert.strictEqual(calls, 1);
  assert.deepStrictEqual(starts, ['/poll/'],
    'the hook fires before any response arrives');

  poller.runNow();
  await flush();
  assert.deepStrictEqual(starts, ['/poll/'],
    'a skipped tick (request already in flight) does not fire it');

  first.resolve(response(200, {}));
  await flush();
  assert.strictEqual(poller.isBusy(), false);

  poller.runNow();
  await flush();
  assert.deepStrictEqual(starts, ['/poll/', '/poll/'], 'one start per request');
  poller.stop();
});

test('engine: onRequestStart does not fire for a tick that never requests', async () => {
  let online = false;
  const starts = [];
  const { poller } = engine({
    isOnline: () => online,
    onRequestStart: () => starts.push('start'),
  });

  poller.start();
  await flush();
  assert.deepStrictEqual(starts, [], 'no request while offline');

  online = true;
  poller.runNow();
  await flush();
  assert.deepStrictEqual(starts, ['start']);
  poller.stop();
});

test('engine: a throwing onRequestStart hook never breaks polling', async () => {
  const { poller, clock } = engine({
    onRequestStart: () => { throw new Error('hook exploded'); },
  });

  poller.start();
  await flush();

  assert.strictEqual(poller.isRunning(), true);
  assert.strictEqual(poller.isBusy(), false);
  assert.deepStrictEqual(clock.pending(), [1000],
    'the response is still handled and the next tick scheduled');
  poller.stop();
});

// ── Order feed ──────────────────────────────────────────────────────────────
//
// The poller is injected: the engine is tested above, so here we drive the
// feed's baseline/pagination/watermark logic directly and synchronously.

function baselineBody(watermark, boundary) {
  return {
    watermark,
    baseline_ts: 1700000000,
    baseline_max_order_id: boundary,
    sections: { orders: { pending: 0, preparing: 0 } },
  };
}

function feedRow(id, overrides) {
  return Object.assign({
    order_id: id,
    order_number: 'KDM-' + id,
    customer_name: 'Customer ' + id,
    table_number: null,
    order_type: 'dine_in',
    status: 'awaiting_payment',
    is_paid: false,
    payment_method: 'cash',
    gcash_status: 'none',
    total: '100.00',
    created_at_ts: 1700000000,
    updated_at_ts: 1700000000,
  }, overrides || {});
}

function page(orders, watermark, nextCursor) {
  return {
    orders,
    has_more: !!nextCursor,
    next_cursor: nextCursor || null,
    watermark,
    batch: 1,
    resync_required: false,
  };
}

function makeFeed(opts) {
  const factory = {
    last: null,
    created: 0,
    create(options) {
      factory.created += 1;
      factory.last = {
        options,
        started: false,
        stopped: false,
        start() { this.started = true; },
        stop() { this.stopped = true; },
        runNow() {},
      };
      return factory.last;
    },
  };

  const calls = { baseline: 0, feed: [] };
  const rows = [];
  const scheduled = [];

  const feedOpts = Object.assign({
    baselineUrl: '/orders/api/live/baseline/',
    feedUrl: '/orders/api/live/',
    pageMaxOrderId: 5,
    pageRenderedAt: null,
    pollFactory: factory.create,
    setTimeout: (fn, ms) => { scheduled.push({ fn, ms }); return scheduled.length; },
    clearTimeout: () => {},
    onRow: (row, meta) => rows.push({ row, meta }),
    fetch: async (url) => {
      if (url.indexOf('/baseline/') !== -1) {
        calls.baseline += 1;
        if (feedOpts.baselineImpl) return feedOpts.baselineImpl(url, calls.baseline);
        return response(200, baselineBody('wm-1', 5));
      }
      calls.feed.push(url);
      if (feedOpts.feedImpl) return feedOpts.feedImpl(url, calls.feed.length);
      return response(200, page([], 'wm-2'));
    },
  }, opts || {});

  return { feed: KDMOrderFeed.create(feedOpts), factory, calls, rows, scheduled };
}

test('feed: no polling or notifications when the baseline fails', async () => {
  let baselineErrors = 0;
  const { feed, factory, calls, rows, scheduled } = makeFeed({
    baselineImpl: async () => { throw new Error('baseline down'); },
    onBaselineError: () => { baselineErrors += 1; },
  });

  feed.start();
  await flush();

  assert.strictEqual(baselineErrors, 1);
  assert.strictEqual(calls.feed.length, 0);
  assert.strictEqual(factory.created, 0, 'no poller without a valid baseline');
  assert.deepStrictEqual(rows, []);
  assert.strictEqual(feed.isReady(), false);
  assert.deepStrictEqual(scheduled.map((s) => s.ms), [5000]);
  feed.stop();
});

test('feed: an incomplete baseline is rejected rather than every order marked new', async () => {
  const { feed, factory, calls, rows } = makeFeed({
    baselineImpl: async () => response(200, { watermark: 'wm-1' }),
  });

  feed.start();
  await flush();

  assert.strictEqual(feed.isReady(), false);
  assert.strictEqual(factory.created, 0);
  assert.strictEqual(calls.feed.length, 0);
  assert.deepStrictEqual(rows, []);
  feed.stop();
});

test('feed: only ids above the boundary are new candidates, exactly once', async () => {
  const { feed, factory, rows } = makeFeed();
  feed.start();
  await flush();
  assert.ok(factory.last && factory.last.started);

  await factory.last.options.onData(page([feedRow(3), feedRow(6)], 'wm-2'));
  const candidateIds = rows.filter((r) => r.meta.isNewCandidate)
    .map((r) => r.row.order_id);
  assert.deepStrictEqual(candidateIds, [6], 'id 3 is below the boundary');
  assert.strictEqual(rows.length, 2);

  // The 60 s overlap re-reads the same rows: nothing is re-announced.
  await factory.last.options.onData(page([feedRow(3), feedRow(6)], 'wm-3'));
  assert.strictEqual(rows.length, 2, 'unchanged overlap rows are not re-delivered');
  assert.strictEqual(rows.filter((r) => r.meta.isNewCandidate).length, 1);
  feed.stop();
});

test('feed: a status change on a known order is reported without a new-candidate flag', async () => {
  const { feed, factory, rows } = makeFeed();
  feed.start();
  await flush();

  await factory.last.options.onData(page([feedRow(4)], 'wm-2'));
  await factory.last.options.onData(page([feedRow(4, { status: 'preparing' })], 'wm-3'));
  await factory.last.options.onData(page([feedRow(4, { status: 'preparing' })], 'wm-4'));

  const changed = rows.filter((r) => r.meta.statusChanged);
  assert.strictEqual(changed.length, 1);
  assert.strictEqual(changed[0].row.status, 'preparing');
  assert.strictEqual(changed[0].meta.isNewCandidate, false);
  assert.strictEqual(rows.filter((r) => r.meta.isNewCandidate).length, 0);
  feed.stop();
});

test('feed: pagination follows next_cursor and commits the watermark only at cycle end', async () => {
  const { feed, factory, calls } = makeFeed({
    feedImpl: async () => response(200, page([feedRow(7)], 'wm-final')),
  });
  feed.start();
  await flush();

  const pending = factory.last.options.onData(page([feedRow(6)], 'wm-uncommitted', 'cursor-1'));
  assert.strictEqual(feed.getWatermark(), 'wm-1', 'not committed mid-cycle');

  await pending;

  assert.strictEqual(calls.feed.length, 1);
  assert.match(calls.feed[0], /cursor=cursor-1/);
  assert.match(calls.feed[0], /watermark=wm-1/);
  assert.strictEqual(feed.getWatermark(), 'wm-final');
  feed.stop();
});

test('feed: a failed continuation keeps the previous watermark and can retry', async () => {
  let failNext = true;
  const { feed, factory, calls } = makeFeed({
    feedImpl: async () => {
      if (failNext) { failNext = false; throw new Error('connection dropped'); }
      return response(200, page([feedRow(7)], 'wm-final'));
    },
  });
  feed.start();
  await flush();

  await assert.rejects(
    factory.last.options.onData(page([feedRow(6)], 'wm-uncommitted', 'cursor-1')),
    /connection dropped/,
  );
  assert.strictEqual(feed.getWatermark(), 'wm-1',
    'a partial cycle must not advance the watermark');

  await factory.last.options.onData(page([feedRow(6)], 'wm-uncommitted', 'cursor-1'));
  assert.strictEqual(calls.feed[1].indexOf('watermark=wm-1') !== -1, true,
    'the retry resumes from the committed watermark');
  assert.strictEqual(feed.getWatermark(), 'wm-final');
  feed.stop();
});

test('feed: a continuation 401 reports auth expiry once and keeps the watermark', async () => {
  let expired = 0;
  const spy = resyncSpy();
  const { feed, factory, calls } = makeFeed({
    onResync: spy.onResync,
    onAuthExpired: () => { expired += 1; },
    feedImpl: async () => response(401, { error: 'auth_required' }),
  });
  feed.start();
  await flush();

  await factory.last.options.onData(page([feedRow(6)], 'wm-uncommitted', 'cursor-1'));

  assert.strictEqual(expired, 1, 'the continuation auth failure is reported');
  assert.deepStrictEqual(spy.reasons, [],
    'auth expiry is not a forced data-loss resync');
  assert.strictEqual(feed.getWatermark(), 'wm-1',
    'an unauthorized continuation must not advance the watermark');
  assert.strictEqual(calls.baseline, 1, 'no fresh baseline is requested');
  assert.strictEqual(factory.last.stopped, true,
    'polling stops because auth expiry cannot recover by polling');
  feed.stop();
});

test('feed: a continuation 403 reports forbidden once and keeps the watermark', async () => {
  let forbidden = null;
  const spy = resyncSpy();
  const { feed, factory, calls } = makeFeed({
    onResync: spy.onResync,
    onForbidden: (data) => { forbidden = data; },
    feedImpl: async () => response(403, { error: 'forbidden' }),
  });
  feed.start();
  await flush();

  await factory.last.options.onData(page([feedRow(6)], 'wm-uncommitted', 'cursor-1'));

  assert.deepStrictEqual(forbidden, { error: 'forbidden' });
  assert.deepStrictEqual(spy.reasons, []);
  assert.strictEqual(feed.getWatermark(), 'wm-1');
  assert.strictEqual(calls.baseline, 1);
  assert.strictEqual(factory.last.stopped, true);
  feed.stop();
});

test('feed: a continuation 401 does not fire a duplicate auth callback', async () => {
  let expired = 0;
  const { feed, factory } = makeFeed({
    onAuthExpired: () => { expired += 1; },
    feedImpl: async () => response(401, { error: 'auth_required' }),
  });
  feed.start();
  await flush();

  // Re-invoke the same captured onData (as a stray tick would): the poller is
  // stopped, but the callback must still not report a second expiry.
  await factory.last.options.onData(page([], 'wm-x', 'cursor-1'));
  await factory.last.options.onData(page([], 'wm-y', 'cursor-2'));

  assert.strictEqual(expired, 1, 'exactly one auth-expiry callback');
  assert.strictEqual(feed.getWatermark(), 'wm-1');
  feed.stop();
});

test('feed: invalid_cursor resynchronises with a fresh baseline', async () => {
  const { feed, factory, calls } = makeFeed();
  feed.start();
  await flush();

  factory.last.options.onInvalidCursor();
  await flush();

  assert.strictEqual(calls.baseline, 2, 'a new baseline was requested');
  assert.strictEqual(factory.created, 2, 'polling restarts from the new baseline');
  feed.stop();
});

test('feed: resync_required performs a controlled resynchronisation', async () => {
  const { feed, factory, calls } = makeFeed();
  feed.start();
  await flush();

  await factory.last.options.onData({
    orders: [], has_more: false, next_cursor: null,
    watermark: 'wm-1', batch: 20, resync_required: true,
  });

  assert.strictEqual(calls.baseline, 2);
  feed.stop();
});

test('feed: exhausting the batch budget resynchronises instead of skipping rows', async () => {
  const { feed, factory, calls } = makeFeed({ maxBatches: 1 });
  feed.start();
  await flush();

  await factory.last.options.onData(page([feedRow(6)], 'wm-x', 'cursor-1'));

  assert.strictEqual(calls.baseline, 2);
  assert.strictEqual(calls.feed.length, 0, 'no continuation beyond the budget');
  feed.stop();
});

test('feed: boundary 0 makes a first-seen order a new candidate', async () => {
  const { feed, factory, rows } = makeFeed({
    baselineImpl: async () => response(200, baselineBody('wm-1', 0)),
  });
  feed.start();
  await flush();

  await factory.last.options.onData(page([feedRow(12)], 'wm-2'));

  assert.strictEqual(rows.length, 1);
  assert.strictEqual(rows[0].meta.isNewCandidate, true);
  feed.stop();
});

// ── Seen-map eviction (audit C10) ───────────────────────────────────────────
//
// The seen map is capped (MAX_TRACKED = 1000), so an evicted order is
// re-processed as a first sighting. These tests prove the two C10
// guarantees: an order re-delivered while active is never the LRU eviction
// victim, and an order already announced as new can never be announced
// again during the page session.

test('C10: an actively re-delivered order is never evicted from seen', async () => {
  const { feed, factory, rows } = makeFeed();
  feed.start();
  await flush();

  // First sighting: order 10 is above the baseline boundary (5) — announced.
  await factory.last.options.onData(page([feedRow(10)], 'wm-2'));
  assert.strictEqual(
    rows.filter((r) => r.meta.isNewCandidate).length, 1,
  );

  // 500 distinct first sightings: below capacity, order 10 still tracked.
  const first = Array.from({ length: 500 }, (_, i) => feedRow(1000 + i));
  await factory.last.options.onData(page(first, 'wm-3'));

  // The active order changes status: a second sighting. Under LRU this
  // moves it to the newest position; under the old FIFO its eviction slot
  // stayed frozen at the very front of the queue.
  await factory.last.options.onData(
    page([feedRow(10, { status: 'preparing' })], 'wm-4'));

  // 500 more distinct first sightings push the map past capacity. Under
  // FIFO the order-10 slot was the first evicted; under LRU only the 500
  // least-recently-delivered others go.
  const second = Array.from({ length: 500 }, (_, i) => feedRow(2000 + i));
  await factory.last.options.onData(page(second, 'wm-5'));

  // The same order changes again: still a second sighting with a correct
  // diff — never a new order, never a first sighting.
  await factory.last.options.onData(
    page([feedRow(10, { status: 'ready' })], 'wm-6'));

  const delivered = rows.filter((r) => r.row.order_id === 10);
  const last = delivered[delivered.length - 1];
  assert.strictEqual(last.meta.isNewCandidate, false,
    'an LRU-refreshed order must not be re-announced as new');
  assert.strictEqual(last.meta.firstSighting, false,
    'an actively re-delivered order must never be evicted from seen');
  assert.strictEqual(last.meta.statusChanged, true,
    'the status diff still works after 1000 other orders passed through');
  assert.strictEqual(last.row.status, 'ready');
  feed.stop();
});

test('C10: an announced order is never re-announced after seen eviction', async () => {
  const rendered = {};   // id -> rendered snapshot (the page's DOM state)
  const { feed, factory, rows } = makeFeed({
    initialSnapshot: (id) => rendered[id] || null,
  });
  feed.start();
  await flush();

  // Order 10 is announced as new; the page renders it.
  await factory.last.options.onData(page([feedRow(10)], 'wm-2'));
  rendered[10] = {
    status: 'awaiting_payment', is_paid: false, gcash_status: 'none',
  };
  assert.strictEqual(
    rows.filter((r) => r.meta.isNewCandidate).length, 1,
  );

  // 1000 distinct first sightings: order 10 is idle, so it is legitimately
  // the LRU eviction victim — its diff snapshot is gone.
  const others = Array.from({ length: 1000 }, (_, i) => feedRow(1000 + i));
  await factory.last.options.onData(page(others, 'wm-3'));

  // The idle order is updated again and re-delivered: a first sighting
  // (seen forgot it), but it must NOT be announced as new a second time —
  // notified holds the id for the whole page session.
  await factory.last.options.onData(
    page([feedRow(10, { status: 'ready' })], 'wm-4'));

  const delivered = rows.filter((r) => r.row.order_id === 10);
  const last = delivered[delivered.length - 1];
  assert.strictEqual(last.meta.isNewCandidate, false,
    'the at-most-once notification guarantee must hold for the whole session');
  assert.strictEqual(last.meta.firstSighting, true,
    'seen legitimately evicted the idle order');
  assert.strictEqual(last.meta.statusChanged, true,
    'the DOM-snapshot fallback still detects the status change');
  assert.strictEqual(
    rows.filter((r) => r.meta.isNewCandidate && r.row.order_id === 10).length,
    1,
    'exactly one new-order announcement for this id',
  );
  feed.stop();
});

test('C10: an evicted below-boundary order is never a new-order candidate', async () => {
  const rendered = {};
  const { feed, factory, rows } = makeFeed({
    initialSnapshot: (id) => rendered[id] || null,
  });
  feed.start();
  await flush();

  // Order 3 is below the baseline boundary (5): an existing order.
  await factory.last.options.onData(page([feedRow(3)], 'wm-2'));
  rendered[3] = {
    status: 'awaiting_payment', is_paid: false, gcash_status: 'none',
  };
  assert.strictEqual(
    rows.filter((r) => r.meta.isNewCandidate).length, 0,
  );

  // 1000 distinct first sightings evict the idle order from seen.
  const others = Array.from({ length: 1000 }, (_, i) => feedRow(1000 + i));
  await factory.last.options.onData(page(others, 'wm-3'));

  // Re-delivery after eviction: a first sighting, but never a new-order
  // candidate (the id is below the boundary), and the fallback comparison
  // against the rendered DOM state correctly reports the status change.
  await factory.last.options.onData(
    page([feedRow(3, { status: 'preparing' })], 'wm-4'));

  const delivered = rows.filter((r) => r.row.order_id === 3);
  const last = delivered[delivered.length - 1];
  assert.strictEqual(last.meta.isNewCandidate, false,
    'a below-boundary order can never be a new-order candidate');
  assert.strictEqual(last.meta.firstSighting, true,
    'the idle order was evicted from seen as expected');
  assert.strictEqual(last.meta.statusChanged, true,
    'the fallback diff against the rendered DOM state is correct');
  feed.stop();
});

test('C10: unchanged re-delivery still refreshes the LRU position', async () => {
  // The overlap window re-reads every recent order on every cycle. Without
  // refreshing on unchanged deliveries, an order that never changes status
  // keeps its original first-sight queue position and is evicted after
  // 1000 other distinct orders, even though it was delivered unchanged on
  // every cycle in between.
  const { feed, factory, rows } = makeFeed();
  feed.start();
  await flush();

  // First sighting: order 10 is a new candidate above the boundary.
  await factory.last.options.onData(page([feedRow(10)], 'wm-2'));
  assert.strictEqual(
    rows.filter((r) => r.meta.isNewCandidate).length, 1,
  );

  // 500 distinct first sightings.
  const first500 = Array.from({ length: 500 }, (_, i) => feedRow(1000 + i));
  await factory.last.options.onData(page(first500, 'wm-3'));

  // Re-deliver order 10 UNCHANGED — no status change, no onRow callback.
  // This must still refresh its LRU position.
  await factory.last.options.onData(page([feedRow(10)], 'wm-4'));
  const beforeUnchanged = rows.filter((r) => r.row.order_id === 10).length;

  // 500 more distinct first sightings. Under the corrected implementation
  // the unchanged re-delivery moved order 10 to the newest LRU slot, so it
  // survives. Under the old code (early return before rememberSeen) the
  // first-sight position was never refreshed, and order 10 would be the
  // first victim once the 1000-entry limit is passed.
  const second500 = Array.from({ length: 500 }, (_, i) => feedRow(2000 + i));
  await factory.last.options.onData(page(second500, 'wm-5'));

  // Re-deliver with a status change — this must arrive as a second sighting.
  await factory.last.options.onData(
    page([feedRow(10, { status: 'preparing' })], 'wm-6'));

  const delivered = rows.filter((r) => r.row.order_id === 10);
  const last = delivered[delivered.length - 1];
  assert.strictEqual(last.meta.firstSighting, false,
    'the unchanged re-delivery must have kept order 10 in seen');
  assert.strictEqual(last.meta.statusChanged, true,
    'the status diff is correct');
  assert.strictEqual(last.meta.isNewCandidate, false,
    'no duplicate new-order notification');
  // onRow was not called for the unchanged re-delivery itself.
  assert.strictEqual(beforeUnchanged,
    rows.filter((r) => r.row.order_id === 10).length - 1,
    'unchanged re-delivery must emit no onRow callback');
  feed.stop();
});

// ── First-cycle page-render floor (baseline timing gap fix) ─────────────────
//
// The first request of a cycle carries page_rendered_at alongside the
// watermark so the server can widen the scan floor to page-render time.
// Continuation requests carry the cursor instead and must NOT re-apply the
// page timestamp (that would re-read the tail of every batch).

test('feed: first-cycle request carries page_rendered_at, continuations do not', async () => {
  const { feed, factory, calls } = makeFeed({
    pageRenderedAt: '2026-12-04T12:00:00Z',
  });
  feed.start();
  await flush();
  assert.ok(factory.last, 'polling started from the baseline');

  // The poller's request URL (first request of a cycle) includes the
  // page-render timestamp so the server can extend the scan floor.
  const firstUrl = factory.last.options.url();
  assert.match(firstUrl, /page_rendered_at=/,
    'the first cycle request carries the page-render timestamp');
  assert.match(firstUrl, /watermark=/);

  // A continuation request carries the cursor and NOT the page timestamp.
  await factory.last.options.onData(page([feedRow(3)], 'wm-x', 'cursor-1'));
  assert.strictEqual(calls.feed.length, 1);
  assert.match(calls.feed[0], /cursor=cursor-1/);
  assert.doesNotMatch(calls.feed[0], /page_rendered_at=/,
    'continuations must not re-apply the page-render floor');
  feed.stop();
});

// ── One-time catch-up boundary lifecycle ────────────────────────────────────
//
// The page-render floor is armed when a baseline loads and consumed only
// when a cycle completes successfully.  A failed, incomplete or abandoned
// cycle leaves it armed so the retry re-scans the gap.

test('feed: an empty successful cycle consumes the catch-up boundary', async () => {
  const { feed, factory } = makeFeed({
    pageRenderedAt: '2026-12-04T12:00:00Z',
  });
  feed.start();
  await flush();

  // Armed at baseline: the initial request carries the timestamp.
  assert.match(factory.last.options.url(), /page_rendered_at=/);

  // The cycle completes with no orders — still a successful cycle, so the
  // boundary is consumed together with the committed watermark.
  await factory.last.options.onData(page([], 'wm-next'));

  assert.doesNotMatch(factory.last.options.url(), /page_rendered_at=/,
    'an empty successful cycle must consume the one-time boundary');
  assert.strictEqual(feed.getWatermark(), 'wm-next');
  feed.stop();
});

test('feed: a multi-page catch-up consumes the boundary only at cycle end', async () => {
  const { feed, factory, calls } = makeFeed({
    pageRenderedAt: '2026-12-04T12:00:00Z',
  });
  feed.start();
  await flush();

  assert.match(factory.last.options.url(), /page_rendered_at=/);

  // Page 1: more to fetch — the continuation request carries the cursor,
  // never the page timestamp.
  await factory.last.options.onData(page([feedRow(3)], 'wm-x', 'cursor-1'));
  assert.strictEqual(calls.feed.length, 1);
  assert.match(calls.feed[0], /cursor=cursor-1/);
  assert.doesNotMatch(calls.feed[0], /page_rendered_at=/);

  // The continuation response (fetched automatically) completes the cycle:
  // the boundary is consumed.
  assert.doesNotMatch(factory.last.options.url(), /page_rendered_at=/,
    'the boundary must be consumed once the catch-up cycle completes');
  feed.stop();
});

test('feed: an abandoned catch-up cycle leaves the boundary armed', async () => {
  const { feed, factory } = makeFeed({
    pageRenderedAt: '2026-12-04T12:00:00Z',
    feedImpl: async () => { throw new Error('connection dropped'); },
  });
  feed.start();
  await flush();

  // The cycle begins: the first page says there is more, but the
  // continuation request fails — the cycle is abandoned.
  await assert.rejects(
    factory.last.options.onData(page([feedRow(3)], 'wm-x', 'cursor-1')),
    /connection dropped/,
  );

  // The boundary is still armed: the next cycle's first request re-sends
  // the page-render timestamp so the retry re-scans the same gap.
  assert.match(factory.last.options.url(), /page_rendered_at=/,
    'a failed cycle must not consume the one-time boundary');
  feed.stop();
});

// ── Event-driven refreshes: latest request wins ─────────────────────────────
//
// The dashboard summary/chart are fetched on an event or a period switch, not
// on a timer. These tests cover the guard that makes the newest response
// authoritative and keeps a failed/aborted request from blocking the next.

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function fakeController() {
  return {
    aborted: false,
    abort() { this.aborted = true; },
  };
}

test('latest: an older response is discarded when a newer request wins', async () => {
  const first = deferred();
  const second = deferred();
  const controllers = [];
  const fetcher = KDMPoll.latest({
    fetch: (url) => (url === '/one/' ? first.promise : second.promise),
    controller: () => {
      const controller = fakeController();
      controllers.push(controller);
      return controller;
    },
  });

  const p1 = fetcher.run('/one/', {});
  const p2 = fetcher.run('/two/', {});

  assert.strictEqual(controllers[0].aborted, true, 'the older request is aborted');
  assert.strictEqual(fetcher.isBusy(), true);

  first.resolve(response(200, { period: 'week' },
    { 'content-type': 'application/json' }));
  const r1 = await p1;
  assert.strictEqual(r1, null, 'a superseded response is never applied');

  second.resolve(response(200, { period: 'month' },
    { 'content-type': 'application/json' }));
  const r2 = await p2;
  assert.strictEqual(r2.status, 200);
  assert.strictEqual(r2.data.period, 'month');
  assert.strictEqual(fetcher.isBusy(), false, 'the slot is free again');
});

test('latest: a failed request frees the slot so the next refresh runs', async () => {
  let calls = 0;
  const fetcher = KDMPoll.latest({
    fetch: async () => {
      calls += 1;
      if (calls === 1) throw new Error('network down');
      return response(200, { ok: true }, { 'content-type': 'application/json' });
    },
    controller: () => null,
  });

  await assert.rejects(fetcher.run('/x/', {}), /network down/);
  assert.strictEqual(fetcher.isBusy(), false, 'a failure does not block the next run');

  const result = await fetcher.run('/x/', {});
  assert.strictEqual(result.status, 200);
  assert.strictEqual(result.data.ok, true);
});

test('latest: a non-OK response is returned, not thrown (auth stop)', async () => {
  const fetcher = KDMPoll.latest({
    fetch: async () => response(401, { error: 'auth_required' },
      { 'content-type': 'application/json' }),
    controller: () => null,
  });

  const result = await fetcher.run('/x/', {});
  assert.strictEqual(result.status, 401);
  assert.strictEqual(result.ok, false);
  assert.strictEqual(result.data.error, 'auth_required');
  assert.strictEqual(fetcher.isBusy(), false);
});

test('latest: abort() cancels the in-flight request and frees the slot', async () => {
  const pending = deferred();
  const controller = fakeController();
  const fetcher = KDMPoll.latest({
    fetch: () => pending.promise,
    controller: () => controller,
  });

  const p = fetcher.run('/x/', {});
  fetcher.abort();
  assert.strictEqual(controller.aborted, true, 'the in-flight request is aborted');
  assert.strictEqual(fetcher.isBusy(), false);

  pending.reject(Object.assign(new Error('aborted'), { name: 'AbortError' }));
  await assert.rejects(p, /aborted/);
});

// ── Low-stock snapshot diff ─────────────────────────────────────────────────

test('addedIds: the first snapshot seeds silently, repeats are not re-added', () => {
  assert.deepStrictEqual(
    KDMPoll.addedIds(null, [{ pk: 1 }, { pk: 2 }]), [],
    'the first payload is a silent seed (no notifications on page load)',
  );

  const previous = new Set(['1', '2']);
  assert.deepStrictEqual(
    KDMPoll.addedIds(previous, [{ pk: 1 }, { pk: 2 }]), [],
    'an unchanged low-stock list is never re-announced',
  );
  assert.deepStrictEqual(
    KDMPoll.addedIds(previous, [{ pk: 1 }, { pk: 2 }, { pk: 3 }]).map((i) => i.pk),
    [3],
    'only the newly low item is returned',
  );
  assert.deepStrictEqual(
    KDMPoll.addedIds(previous, null), [],
    'a failed dataset never announces',
  );
  assert.deepStrictEqual(
    KDMPoll.addedIds(previous, [{ pk: null }, {}]), [],
    'rows without a pk are ignored',
  );
});

// ── Hidden-tab feed pause ───────────────────────────────────────────────────

test('feed: hiddenInterval null is passed through so the feed pauses while hidden', async () => {
  const { feed, factory } = makeFeed({ hiddenInterval: null });
  feed.start();
  await flush();
  assert.ok(factory.last, 'polling started from the baseline');
  assert.strictEqual(factory.last.options.hiddenInterval, null);
  feed.stop();
});

// ── Forced resynchronisation (audit C3) ─────────────────────────────────────
//
// A forced resync replaces the client's position with a newer baseline, so
// rows changed since the last delivered position are never emitted. Only
// those three cases are reported through onResync, once each, so an opted-in
// page can rebuild itself. Ordinary failures keep the old watermark and must
// never report.

function resyncSpy() {
  const reasons = [];
  return { reasons, onResync: (reason) => reasons.push(reason) };
}

test('feed: invalid_cursor reports one forced resync', async () => {
  const spy = resyncSpy();
  const { feed, factory, calls } = makeFeed({ onResync: spy.onResync });
  feed.start();
  await flush();

  factory.last.options.onInvalidCursor();
  // A second trigger while the same resync is still running is not a new one.
  factory.last.options.onInvalidCursor();
  await flush();

  assert.deepStrictEqual(spy.reasons, ['invalid_cursor']);
  assert.strictEqual(calls.baseline, 2, 'one fresh baseline');
  assert.strictEqual(factory.created, 2, 'polling restarted once');
  assert.strictEqual(feed.isReady(), true);
  feed.stop();
});

test('feed: resync_required reports a forced resync', async () => {
  const spy = resyncSpy();
  const { feed, factory, calls } = makeFeed({ onResync: spy.onResync });
  feed.start();
  await flush();

  await factory.last.options.onData({
    orders: [], has_more: false, next_cursor: null,
    watermark: 'wm-1', batch: 20, resync_required: true,
  });

  assert.deepStrictEqual(spy.reasons, ['resync_required']);
  assert.strictEqual(calls.baseline, 2);
  feed.stop();
});

test('feed: batch-budget exhaustion reports a forced resync', async () => {
  const spy = resyncSpy();
  const { feed, factory, calls } = makeFeed({
    maxBatches: 1, onResync: spy.onResync,
  });
  feed.start();
  await flush();

  await factory.last.options.onData(page([feedRow(6)], 'wm-x', 'cursor-1'));

  assert.deepStrictEqual(spy.reasons, ['batch_budget']);
  assert.strictEqual(calls.feed.length, 0, 'no continuation beyond the budget');
  assert.strictEqual(calls.baseline, 2);
  feed.stop();
});

test('feed: an ordinary network failure is not a forced resync', async () => {
  const spy = resyncSpy();
  let failNext = true;
  const { feed, factory } = makeFeed({
    onResync: spy.onResync,
    feedImpl: async () => {
      if (failNext) { failNext = false; throw new Error('connection dropped'); }
      return response(200, page([], 'wm-2'));
    },
  });
  feed.start();
  await flush();

  await assert.rejects(
    factory.last.options.onData(page([feedRow(6)], 'wm-uncommitted', 'cursor-1')),
    /connection dropped/,
  );

  assert.deepStrictEqual(spy.reasons, []);
  assert.strictEqual(feed.getWatermark(), 'wm-1',
    'a failed cycle keeps its position and must not be reported as a loss');
  feed.stop();
});

test('feed: an initial baseline retry is not a forced resync', async () => {
  const spy = resyncSpy();
  const { feed, factory, calls, scheduled } = makeFeed({
    onResync: spy.onResync,
    baselineImpl: async (url, attempt) => {
      if (attempt === 1) throw new Error('baseline down');
      return response(200, baselineBody('wm-1', 5));
    },
  });

  feed.start();
  await flush();
  assert.strictEqual(calls.baseline, 1);
  assert.strictEqual(factory.created, 0, 'no poller without a baseline');

  scheduled[0].fn();          // the backoff retry runs the baseline again
  await flush();

  assert.deepStrictEqual(spy.reasons, []);
  assert.strictEqual(calls.baseline, 2);
  assert.strictEqual(factory.created, 1);
  feed.stop();
});

test('feed: an authentication failure is not a forced resync', async () => {
  const spy = resyncSpy();
  let expired = 0;
  const { feed, factory } = makeFeed({
    onResync: spy.onResync,
    onAuthExpired: () => { expired += 1; },
    baselineImpl: async () => response(401, { error: 'auth_required' }),
  });

  feed.start();
  await flush();

  assert.strictEqual(expired, 1, 'the auth failure is reported as auth, not resync');
  assert.deepStrictEqual(spy.reasons, []);
  assert.strictEqual(factory.created, 0);
  feed.stop();
});

test('feed: a forced resync keeps the boundary and resumes from the new watermark', async () => {
  const spy = resyncSpy();
  const { feed, factory } = makeFeed({
    onResync: spy.onResync,
    baselineImpl: async (url, attempt) => response(
      200, baselineBody(attempt === 1 ? 'wm-1' : 'wm-fresh', 5),
    ),
  });
  feed.start();
  await flush();
  assert.strictEqual(feed.getWatermark(), 'wm-1');
  assert.strictEqual(feed.getBoundary(), 5);

  factory.last.options.onInvalidCursor();
  await flush();

  assert.strictEqual(feed.getWatermark(), 'wm-fresh', 'polling resumes from the baseline');
  assert.strictEqual(feed.getBoundary(), 5, 'the page boundary is not corrupted');

  // Normal cycles still commit their watermark exactly as before.
  await factory.last.options.onData(page([feedRow(6)], 'wm-next'));
  assert.strictEqual(feed.getWatermark(), 'wm-next');
  assert.strictEqual(spy.reasons.length, 1, 'no further reports without a new resync');
  feed.stop();
});

// ── Malformed pagination pages ──────────────────────────────────────────────
//
// `has_more === true` without a usable `next_cursor` means the rest of the
// cycle can never be fetched. Such a page must not be treated as a completed
// cycle: committing its watermark (or consuming the one-time catch-up
// boundary, or reporting onCycle) would advance the client's position past
// rows it never received. It resynchronises from a fresh baseline instead.

function malformedPage(overrides) {
  return Object.assign({
    orders: [],
    has_more: true,
    next_cursor: null,
    watermark: 'wm-malformed',
    batch: 1,
    resync_required: false,
  }, overrides || {});
}

test('feed: has_more with a null next_cursor resynchronises', async () => {
  const spy = resyncSpy();
  const { feed, factory, calls } = makeFeed({ onResync: spy.onResync });
  feed.start();
  await flush();

  await factory.last.options.onData(malformedPage({ next_cursor: null }));

  assert.deepStrictEqual(spy.reasons, ['malformed_page']);
  assert.strictEqual(calls.baseline, 2, 'a fresh baseline is requested');
  assert.strictEqual(calls.feed.length, 0, 'no continuation is attempted');
  feed.stop();
});

test('feed: has_more with an unusable cursor resynchronises', async () => {
  // Empty, whitespace-only, absent and non-string cursors are all unusable.
  const cursors = ['', '   ', undefined, 0, {}, false];

  for (const cursor of cursors) {
    const spy = resyncSpy();
    const { feed, factory, calls } = makeFeed({ onResync: spy.onResync });
    feed.start();
    await flush();

    await factory.last.options.onData(malformedPage({ next_cursor: cursor }));

    assert.deepStrictEqual(spy.reasons, ['malformed_page'],
      `no resync for next_cursor=${JSON.stringify(cursor)}`);
    assert.strictEqual(calls.baseline, 2);
    assert.strictEqual(calls.feed.length, 0);
    feed.stop();
  }
});

test('feed: a malformed page commits no watermark and keeps the catch-up boundary armed', async () => {
  const held = deferred();
  const { feed, factory, calls } = makeFeed({
    pageRenderedAt: '2026-12-04T12:00:00Z',
    baselineImpl: async (url, attempt) => (
      attempt === 1
        ? response(200, baselineBody('wm-1', 5))
        : held.promise),   // keep the resync baseline in flight for inspection
  });
  feed.start();
  await flush();

  const pollerBefore = factory.last;
  assert.match(pollerBefore.options.url(), /page_rendered_at=/,
    'the catch-up boundary is armed after the baseline');

  const cycling = pollerBefore.options.onData(
    malformedPage({ orders: [feedRow(6)] }));
  await flush();

  assert.strictEqual(calls.baseline, 2, 'the resync baseline was requested');
  assert.strictEqual(feed.getWatermark(), 'wm-1',
    'the malformed page must not commit its supplied watermark');
  assert.match(pollerBefore.options.url(), /watermark=wm-1/,
    'the position is still the committed one');
  assert.match(pollerBefore.options.url(), /page_rendered_at=/,
    'a malformed page must not consume the one-time catch-up boundary');

  held.resolve(response(200, baselineBody('wm-fresh', 5)));
  await cycling;
  await flush();

  assert.strictEqual(feed.getWatermark(), 'wm-fresh',
    'polling resumes from the resynchronised baseline');
  feed.stop();
});

test('feed: a malformed page never reports onCycle and is not retried', async () => {
  const spy = resyncSpy();
  const cycles = [];
  const { feed, factory, calls } = makeFeed({
    onResync: spy.onResync,
    onCycle: (info) => cycles.push(info),
  });
  feed.start();
  await flush();

  await factory.last.options.onData(
    malformedPage({ orders: [feedRow(6)], watermark: 'wm-malformed' }));

  assert.deepStrictEqual(cycles, [], 'onCycle must not run for a malformed page');
  assert.deepStrictEqual(spy.reasons, ['malformed_page'],
    'one report for one malformed page, never repeated');
  assert.strictEqual(calls.feed.length, 0, 'the malformed page is not re-requested');
  assert.strictEqual(factory.created, 2, 'polling restarts from the new baseline');
  feed.stop();
});

test('feed: a cancelled order gets late GCash proof and rejection diffs', async () => {
  const { feed, factory, rows } = makeFeed();
  feed.start();
  await flush();

  const cancelled = (gcashStatus) => feedRow(3, {
    status: 'cancelled',
    gcash_status: gcashStatus,
  });
  await factory.last.options.onData(page([cancelled('none')], 'wm-2'));
  await factory.last.options.onData(page([cancelled('pending')], 'wm-3'));
  let last = rows.filter((r) => r.row.order_id === 3).pop();
  assert.strictEqual(last.meta.gcashSubmitted, true,
    'late proof on a cancelled order is delivered as gcash_submitted');
  assert.strictEqual(last.meta.gcashRejected, false);

  await factory.last.options.onData(page([cancelled('rejected')], 'wm-4'));
  last = rows.filter((r) => r.row.order_id === 3).pop();
  assert.strictEqual(last.meta.gcashRejected, true,
    'rejection on a cancelled order is delivered as gcash_rejected');
  assert.strictEqual(last.meta.gcashSubmitted, false);
  feed.stop();
});

test('feed: valid multi-page pagination still completes normally', async () => {
  const cycles = [];
  const pages = [
    {
      orders: [feedRow(6)], has_more: true, next_cursor: 'cursor-1',
      watermark: 'wm-1', batch: 1, resync_required: false,
    },
    {
      orders: [feedRow(7)], has_more: true, next_cursor: 'cursor-2',
      watermark: 'wm-2', batch: 2, resync_required: false,
    },
    {
      orders: [feedRow(8)], has_more: false, next_cursor: null,
      watermark: 'wm-final', batch: 3, resync_required: false,
    },
  ];
  // The first page is delivered directly; only the later pages are fetched.
  const continuations = pages.slice(1);
  const { feed, factory, calls } = makeFeed({
    feedImpl: async (url, count) => response(200, continuations[count - 1]),
    onCycle: (info) => cycles.push(info),
  });
  feed.start();
  await flush();

  const pending = factory.last.options.onData(pages[0]);
  assert.strictEqual(feed.getWatermark(), 'wm-1', 'not committed mid-cycle');
  await pending;

  assert.strictEqual(calls.feed.length, 2, 'both continuations were fetched');
  assert.match(calls.feed[0], /cursor=cursor-1/);
  assert.match(calls.feed[1], /cursor=cursor-2/);
  assert.strictEqual(feed.getWatermark(), 'wm-final',
    'the final page watermark is committed once the cycle completes');
  assert.deepStrictEqual(cycles, [{ watermark: 'wm-final' }],
    'exactly one cycle completion');
  feed.stop();
});
