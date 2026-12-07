/**
 * Tests for the awaiting-payment badge (audit C2).
 *
 * The badge reconciles an authoritative order-id snapshot with the local
 * membership changes it sees around that snapshot, instead of incrementing and
 * decrementing a counter. Reconciliation is request scoped: changes recorded
 * before a snapshot request began are already reflected in that snapshot and
 * are never replayed over it; only changes observed between the request start
 * and its response are replayed on top.
 *
 * These tests drive the real module out of `realtime.js` inside a `node:vm`
 * context with a minimal fake DOM, so the production file needs no test-only
 * exports.
 *
 * Run with:  node --test static/js/tests/badge.test.js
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

function fakeElement() {
  const classes = new Set();
  return {
    textContent: '',
    style: {},
    attributes: {},
    classList: {
      add(name) { classes.add(name); },
      remove(name) { classes.delete(name); },
      contains(name) { return classes.has(name); },
    },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(this.attributes, name)
        ? this.attributes[name] : null;
    },
  };
}

const ELEMENT_IDS = [
  'topbar-awaiting-badge',
  'topbar-orders-link',
  'sidebar-awaiting-badge',
  'sidebar-orders-link',
];

// Loads realtime.js in a fresh context (no shared module state between tests)
// and returns the badge module plus the poller options the badge registered.
function loadBadge() {
  const elements = {};
  ELEMENT_IDS.forEach((id) => { elements[id] = fakeElement(); });

  const sandbox = {
    console,
    document: {
      body: { dataset: {} },
      getElementById: (id) => elements[id] || null,
      querySelector: () => null,
      addEventListener() {},
    },
    // Pulses are irrelevant here; never fire their removal timer.
    setTimeout: () => 1,
    clearTimeout: () => {},
    // realtime.js registers a beforeunload listener on window.
    addEventListener() {},
    removeEventListener() {},
  };

  const pollers = [];
  sandbox.KDMPoll = {
    create(options) {
      pollers.push(options);
      return { start() {}, stop() {}, runNow() {} };
    },
  };
  sandbox.KDM_URLS = { awaitingCount: '/orders/api/awaiting-count/' };

  vm.createContext(sandbox);
  vm.runInContext('globalThis.window = globalThis;', sandbox);
  vm.runInContext(SOURCE, sandbox, { filename: 'realtime.js' });

  const handlers = {};
  const connection = sandbox.RealtimeConnection;
  const originalOn = connection.on;
  connection.on = (type, callback) => {
    (handlers[type] = handlers[type] || []).push(callback);
    originalOn(type, callback);
  };

  sandbox.TopbarOrderBadge.init();

  function pollerOption(name) {
    assert.ok(pollers.length, 'the badge poller was never created');
    const value = pollers[0][name];
    assert.strictEqual(typeof value, 'function', `poller has no ${name} hook`);
    return value;
  }

  return {
    elements,
    pollers,
    // A snapshot request has actually begun (the engine calls this before it
    // issues the fetch).
    requestStart() {
      pollerOption('onRequestStart')();
    },
    // The response for the most recently started request has arrived.
    push(payload) {
      pollerOption('onData')(payload);
    },
    // A 304 Not Modified: the engine calls onData(null, {notModified:true}).
    notModified() {
      pollerOption('onData')(null, { notModified: true });
    },
    // The engine reported that the session ended (HTTP 401) and stopped.
    authExpired() {
      pollerOption('onAuthExpired')({});
    },
    // The engine reported a lost role (HTTP 403, non-MFA) and stopped.
    forbidden() {
      pollerOption('onForbidden')({ error: 'forbidden' });
    },
    // The options the badge registered with the polling engine.
    options() {
      assert.ok(pollers.length, 'the badge poller was never created');
      return pollers[0];
    },
    emit(type, data) {
      (handlers[type] || []).forEach((callback) => callback(data));
    },
    text() {
      return elements['topbar-awaiting-badge'].textContent;
    },
    display() {
      return elements['topbar-awaiting-badge'].style.display;
    },
    sidebarText() {
      return elements['sidebar-awaiting-badge'].textContent;
    },
    sidebarDisplay() {
      return elements['sidebar-awaiting-badge'].style.display;
    },
  };
}

function snapshot(ids) {
  return { count: ids.length, ids };
}

function status(orderId, newStatus) {
  return { order_id: orderId, new_status: newStatus };
}

// ── Authoritative snapshots and local events ────────────────────────────────

test('badge: payment confirmation decrements an authoritative snapshot', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));
  assert.strictEqual(badge.text(), '2');

  badge.emit('status_changed', status(1, 'preparing'));

  assert.strictEqual(badge.text(), '1');
  assert.strictEqual(badge.display(), 'flex');
  assert.strictEqual(
    badge.elements['sidebar-awaiting-badge'].textContent, '1',
    'the sidebar badge stays in sync',
  );
});

test('badge: new order already in the snapshot does not increment', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));

  badge.emit('new_order', { order_id: 2, status: 'awaiting_payment', is_paid: false });

  assert.strictEqual(badge.text(), '2');
  assert.strictEqual(
    badge.elements['topbar-awaiting-badge'].classList.contains('badge-pulse'),
    false,
    'no pulse without an actual addition',
  );
});

test('badge: new order absent from the snapshot increments once', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));

  badge.emit('new_order', { order_id: 3, status: 'awaiting_payment', is_paid: false });

  assert.strictEqual(badge.text(), '3');
  assert.strictEqual(
    badge.elements['topbar-awaiting-badge'].classList.contains('badge-pulse'),
    true,
  );
});

test('badge: duplicate new-order events do not double count', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));

  badge.emit('new_order', { order_id: 3, status: 'awaiting_payment', is_paid: false });
  badge.emit('new_order', { order_id: 3, status: 'awaiting_payment', is_paid: false });

  assert.strictEqual(badge.text(), '3');
});

test('badge: duplicate status events decrement only once', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));

  badge.emit('status_changed', status(1, 'preparing'));
  badge.emit('status_changed', status(1, 'completed'));

  assert.strictEqual(badge.text(), '1');
});

test('badge: the count never becomes negative', () => {
  const badge = loadBadge();
  badge.push(snapshot([5]));

  badge.emit('status_changed', status(5, 'preparing'));
  badge.emit('status_changed', status(5, 'preparing'));
  badge.emit('status_changed', status(99, 'preparing'));

  // Hidden at zero; the stale label is never shown because the element is.
  assert.strictEqual(badge.display(), 'none');
  assert.strictEqual(
    badge.elements['topbar-orders-link'].attributes['aria-label'],
    'Order Management — no orders awaiting payment',
  );
});

// ── Request-scoped reconciliation ───────────────────────────────────────────
//
// The engine calls `onRequestStart` when the fetch actually begins, so the
// badge can tell "older than this read" apart from "happened after it".

test('badge: an event from before a request must not override a newer snapshot', () => {
  const badge = loadBadge();
  badge.push(snapshot([1]));
  assert.strictEqual(badge.text(), '1');

  // A new order arrives from the feed: the badge adds it locally.
  badge.emit('new_order', { order_id: 2, status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '2');

  // By the time the next count request is *sent* the order is already gone
  // server-side, so that snapshot is newer than the local addition.
  badge.requestStart();
  badge.push(snapshot([1]));

  assert.strictEqual(badge.text(), '1',
    'an operation older than the request is already in the snapshot');
});

test('badge: an event during a request survives that older snapshot', () => {
  const badge = loadBadge();
  badge.push(snapshot([1]));

  // The order commits while the count request is already in flight.
  badge.requestStart();
  badge.emit('new_order', { order_id: 2, status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '2');

  // That request's snapshot predates the commit; replay must restore it.
  badge.push(snapshot([1]));

  assert.strictEqual(badge.text(), '2');
});

test('badge: a removal during a request survives an older snapshot', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));

  badge.requestStart();
  badge.emit('status_changed', status(1, 'preparing'));
  assert.strictEqual(badge.text(), '1');

  badge.push(snapshot([1, 2]));

  assert.strictEqual(badge.text(), '1');
});

test('badge: multiple events during a request all replay', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));

  badge.requestStart();
  badge.emit('new_order', { order_id: 3, status: 'awaiting_payment', is_paid: false });
  badge.emit('new_order', { order_id: 4, status: 'awaiting_payment', is_paid: false });
  badge.emit('status_changed', status(1, 'preparing'));
  badge.emit('status_changed', status(2, 'completed'));
  assert.strictEqual(badge.text(), '2');

  // The snapshot knows nothing of the four changes made during the request.
  badge.push(snapshot([1, 2]));
  assert.strictEqual(badge.text(), '2');

  // Membership, not just the number: 3 and 4 are in, 1 and 2 are out.
  badge.emit('status_changed', status(3, 'preparing'));
  assert.strictEqual(badge.text(), '1');
  badge.emit('status_changed', status(4, 'preparing'));
  assert.strictEqual(badge.display(), 'none');
});

test('badge: add then remove for the same id during a request resolves to removal', () => {
  const badge = loadBadge();
  badge.push(snapshot([1]));

  badge.requestStart();
  badge.emit('new_order', { order_id: 9, status: 'awaiting_payment', is_paid: false });
  badge.emit('status_changed', status(9, 'preparing'));
  assert.strictEqual(badge.text(), '1');

  badge.push(snapshot([1]));
  assert.strictEqual(badge.text(), '1');

  // Order 9 must not be in the reconciled set at all.
  badge.emit('status_changed', status(1, 'preparing'));
  assert.strictEqual(badge.display(), 'none');
});

test('badge: remove then add for the same id during a request resolves to addition', () => {
  const badge = loadBadge();
  badge.push(snapshot([1]));

  badge.requestStart();
  badge.emit('status_changed', status(1, 'preparing'));         // removed
  badge.emit('status_changed', status(1, 'awaiting_payment'));  // added back
  assert.strictEqual(badge.text(), '1');

  // The snapshot was read before both changes, so it has no idea about them.
  badge.push(snapshot([]));
  assert.strictEqual(badge.text(), '1', 'the later add wins over the older snapshot');
  assert.strictEqual(badge.display(), 'flex');

  // The id is genuinely in the reconciled set, so a duplicate is a no-op.
  badge.emit('new_order', { order_id: 1, status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '1');
});

test('badge: a failed or aborted request leaves no stale reconciliation state', () => {
  const badge = loadBadge();
  badge.push(snapshot([1]));

  // A request starts, an order arrives locally, then the request fails: no
  // response ever reaches the badge, so nothing is applied.
  badge.requestStart();
  badge.emit('new_order', { order_id: 2, status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '2', 'the local change is shown immediately');

  // The next request starts after that change, so its snapshot is newer.
  badge.requestStart();
  badge.push(snapshot([3]));

  assert.strictEqual(badge.text(), '1',
    'the change from the failed request is not replayed over a newer snapshot');
  assert.strictEqual(
    badge.elements['sidebar-awaiting-badge'].textContent, '1',
    'both badges stay in sync',
  );

  // Normal reconciliation still works after the failure.
  badge.emit('new_order', { order_id: 4, status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '2');
  badge.requestStart();
  badge.push(snapshot([3, 4]));
  assert.strictEqual(badge.text(), '2');
});

// ── Identity normalization ──────────────────────────────────────────────────

test('badge: integer and string ids are the same order', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));

  // JSON ids are numbers, but event payloads may carry strings.
  badge.emit('new_order', { order_id: '1', status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '2');

  badge.emit('status_changed', status('2', 'preparing'));
  assert.strictEqual(badge.text(), '1');

  // String ids in the snapshot match integer event ids too.
  badge.push(snapshot(['3', '4']));
  badge.emit('status_changed', status(3, 'ready'));
  assert.strictEqual(badge.text(), '1');
});

test('badge: valid integer and string ids stay equivalent', () => {
  const badge = loadBadge();
  badge.push(snapshot(['4', 5]));
  assert.strictEqual(badge.text(), '2');

  badge.emit('status_changed', status(4, 'preparing'));
  assert.strictEqual(badge.text(), '1');

  badge.emit('new_order', { order_id: '5', status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '1', 'the string form matches the numeric id');

  badge.emit('status_changed', status('5', 'preparing'));
  assert.strictEqual(badge.display(), 'none');
});

test('badge: non-finite numeric ids are rejected', () => {
  const badge = loadBadge();

  // A NaN / ±Infinity id is not an order and must never inflate the badge.
  badge.push(snapshot([1, NaN, Infinity, -Infinity]));
  assert.strictEqual(badge.text(), '1');

  // Nor may an event carrying one add or remove anything.
  badge.emit('new_order', { order_id: NaN, status: 'awaiting_payment', is_paid: false });
  badge.emit('new_order', { order_id: Infinity, status: 'awaiting_payment', is_paid: false });
  badge.emit('status_changed', status(-Infinity, 'preparing'));
  assert.strictEqual(badge.text(), '1');

  // Events for a pending request with a non-finite id are not recorded either.
  badge.requestStart();
  badge.emit('new_order', { order_id: NaN, status: 'awaiting_payment', is_paid: false });
  badge.push(snapshot([1]));
  assert.strictEqual(badge.text(), '1');
});

test('badge: events with a missing id are ignored', () => {
  const badge = loadBadge();
  badge.push(snapshot([1]));

  badge.emit('new_order', { status: 'awaiting_payment', is_paid: false });
  badge.emit('new_order', { order_id: null, status: 'awaiting_payment', is_paid: false });
  badge.emit('status_changed', { new_status: 'preparing' });

  assert.strictEqual(badge.text(), '1');
});

// ── Backward compatibility ──────────────────────────────────────────────────

test('badge: a legacy count-only response keeps the numeric behaviour', () => {
  const badge = loadBadge();

  badge.push({ count: 7 });
  assert.strictEqual(badge.text(), '7');

  badge.emit('new_order', { order_id: 8, status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '8');

  // A complete snapshot then switches to identity mode without corruption.
  badge.push(snapshot([3, 4]));
  assert.strictEqual(badge.text(), '2');

  badge.emit('new_order', { order_id: 4, status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '2');
});

test('badge: a legacy response does not derive a count from an empty set', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2, 3]));
  assert.strictEqual(badge.text(), '3');

  // An older backend (or a proxy-stripped body) sends no ids.
  badge.push({ count: 3 });

  assert.strictEqual(badge.text(), '3', 'the legacy count is used as-is');
  // A count-only response has no identity, so a status event cannot prove the
  // order was counted; this matches the pre-C2 behaviour (no blind decrement).
  badge.emit('status_changed', status(1, 'preparing'));
  assert.strictEqual(badge.text(), '3');
});

// ── Rendering ───────────────────────────────────────────────────────────────

test('badge: rendering, 99+ cap and aria-labels are unchanged', () => {
  const badge = loadBadge();
  const topbar = badge.elements['topbar-awaiting-badge'];
  const sidebar = badge.elements['sidebar-awaiting-badge'];
  const topbarLink = badge.elements['topbar-orders-link'];
  const sidebarLink = badge.elements['sidebar-orders-link'];

  const ids = Array.from({ length: 120 }, (_, index) => index + 1);
  badge.push(snapshot(ids));

  assert.strictEqual(topbar.textContent, '99+');
  assert.strictEqual(sidebar.textContent, '99+');
  assert.strictEqual(topbar.style.display, 'flex');
  assert.strictEqual(sidebar.style.display, 'flex');
  assert.strictEqual(
    topbarLink.attributes['aria-label'],
    'Order Management — 99+ orders awaiting payment',
  );
  assert.strictEqual(
    sidebarLink.attributes['aria-label'],
    'Order Management — 99+ orders awaiting payment',
  );

  badge.push(snapshot([1, 2, 3, 4, 5, 6, 7]));
  assert.strictEqual(topbar.textContent, '7');
  assert.strictEqual(topbarLink.attributes['aria-label'],
    'Order Management — 7 orders awaiting payment');

  badge.push(snapshot([7]));
  assert.strictEqual(topbar.textContent, '1');
  assert.strictEqual(topbarLink.attributes['aria-label'],
    'Order Management — 1 order awaiting payment');

  badge.push(snapshot([]));
  assert.strictEqual(topbar.style.display, 'none');
  assert.strictEqual(sidebar.style.display, 'none');
  assert.strictEqual(topbarLink.attributes['aria-label'],
    'Order Management — no orders awaiting payment');
  assert.strictEqual(sidebarLink.attributes['aria-label'],
    'Order Management — no orders awaiting payment');
});

// ── Operation-log overflow ──────────────────────────────────────────────────

test('badge: overflowing the operation log suspends until the next snapshot', () => {
  const badge = loadBadge();
  badge.push(snapshot([]));
  assert.strictEqual(badge.display(), 'none');

  // MAX_PENDING_OPS is 200: one more distinct change cannot be reconciled.
  badge.requestStart();
  for (let index = 0; index < 201; index += 1) {
    badge.emit('new_order', { order_id: index + 1, status: 'awaiting_payment', is_paid: false });
  }

  // Safe recovery: show the last authoritative count (0), never a drifted
  // one, and ignore events until a complete snapshot arrives.
  assert.strictEqual(badge.display(), 'none');
  assert.strictEqual(
    badge.elements['topbar-orders-link'].attributes['aria-label'],
    'Order Management — no orders awaiting payment',
  );

  badge.emit('new_order', { order_id: 500, status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.display(), 'none', 'events stay ignored while suspended');

  badge.push(snapshot([999]));
  assert.strictEqual(badge.text(), '1', 'a snapshot restores identity mode');

  badge.emit('new_order', { order_id: 1000, status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '2');
});

test('badge: overflow recovery still honours the request boundary', () => {
  const badge = loadBadge();
  badge.push(snapshot([]));

  badge.requestStart();
  for (let index = 0; index < 201; index += 1) {
    badge.emit('new_order', { order_id: index + 1, status: 'awaiting_payment', is_paid: false });
  }
  assert.strictEqual(badge.display(), 'none');

  // The next request starts after the suspended changes, so its snapshot is
  // authoritative and nothing from the abandoned log is replayed.
  badge.requestStart();
  badge.push(snapshot([999]));
  assert.strictEqual(badge.text(), '1');

  // From here the boundary behaves normally again.
  badge.requestStart();
  badge.emit('new_order', { order_id: 1000, status: 'awaiting_payment', is_paid: false });
  badge.push(snapshot([999]));
  assert.strictEqual(badge.text(), '2', 'an in-flight addition is replayed');
});

// ── C12: _onNewOrder status and payment guard ───────────────────────────────
//
// A new-order candidate is delivered as-of the poll, not as-of creation: an
// order that was paid and advanced before the first delivery arrives with a
// progressed status. Only unpaid awaiting-payment orders may enter the badge;
// all other combinations must be ignored.

test('C12: preparing + is_paid:true does not increment the badge', () => {
  const badge = loadBadge();
  badge.push(snapshot([1]));

  badge.emit('new_order', { order_id: 2, status: 'preparing', is_paid: true });

  assert.strictEqual(badge.text(), '1', 'a progressed paid order must not inflate the badge');
  assert.strictEqual(badge.display(), 'flex');
});

test('C12: completed + is_paid:true does not increment the badge', () => {
  const badge = loadBadge();
  badge.push(snapshot([1]));

  badge.emit('new_order', { order_id: 2, status: 'completed', is_paid: true });

  assert.strictEqual(badge.text(), '1');
});

test('C12: awaiting_payment + is_paid:false increments and records correctly', () => {
  const badge = loadBadge();
  badge.push(snapshot([1]));

  badge.requestStart();
  badge.emit('new_order', { order_id: 2, status: 'awaiting_payment', is_paid: false });

  assert.strictEqual(badge.text(), '2');
  assert.strictEqual(
    badge.elements['topbar-awaiting-badge'].classList.contains('badge-pulse'),
    true,
    'a genuine new awaiting-payment order must pulse the badge',
  );

  // The pending op must survive an older snapshot (C2 replay).
  badge.push(snapshot([1]));
  assert.strictEqual(badge.text(), '2',
    'the in-flight add is replayed over the older snapshot');
});

test('C12: awaiting_payment + is_paid:true does not increment the badge', () => {
  // A paid order whose status has not yet been advanced: should not count.
  const badge = loadBadge();
  badge.push(snapshot([1]));

  badge.emit('new_order', { order_id: 2, status: 'awaiting_payment', is_paid: true });

  assert.strictEqual(badge.text(), '1');
});

test('C12: GCash-pending order (awaiting_payment, is_paid:false) is counted', () => {
  // GCash orders awaiting verification are still awaiting_payment and unpaid.
  const badge = loadBadge();
  badge.push(snapshot([1]));

  badge.emit('new_order', {
    order_id: 3,
    status: 'awaiting_payment',
    is_paid: false,
    payment_method: 'gcash',
    gcash_status: 'pending',
  });

  assert.strictEqual(badge.text(), '2', 'GCash-pending order must count toward the badge');
});

test('C12: missing status fails closed', () => {
  const badge = loadBadge();
  badge.push(snapshot([1]));

  // is_paid present but status absent
  badge.emit('new_order', { order_id: 2, is_paid: false });

  assert.strictEqual(badge.text(), '1', 'missing status must not add to the badge');
});

test('C12: missing is_paid fails closed', () => {
  const badge = loadBadge();
  badge.push(snapshot([1]));

  // status present but is_paid absent
  badge.emit('new_order', { order_id: 2, status: 'awaiting_payment' });

  assert.strictEqual(badge.text(), '1', 'missing is_paid must not add to the badge');
});

test('C12: snapshot corrects a pre-guard transient overshoot (C2 self-heal)', () => {
  // Documents that if a stale event somehow bypasses the guard (e.g. in a
  // forward-compat scenario where a future status is unknown), the C2
  // authoritative snapshot still corrects the count within one interval.
  const badge = loadBadge();
  badge.push(snapshot([1]));
  assert.strictEqual(badge.text(), '1');

  // The add happens before the next snapshot request begins, so the
  // server snapshot is newer and already accounts for it.
  badge.requestStart();
  badge.emit('new_order', { order_id: 2, status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '2');

  // A snapshot request starts AFTER the add was already recorded; that add
  // is older than the new request, so the server snapshot supersedes it.
  badge.requestStart();
  badge.push(snapshot([1]));
  assert.strictEqual(badge.text(), '1', 'the authoritative snapshot reseeds the count');
});

// ── C14: authentication expiry clears the badge ──────────────────────────────
//
// A 401 (session ended) or a non-MFA 403 (role lost) is terminal for the badge
// poller: the engine stops it, so no later snapshot will arrive. The badge must
// drop its pre-logout view instead of showing a number nothing updates.

test('C14: 401 auth expiry hides both badges and clears their counts', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));
  assert.strictEqual(badge.text(), '2');
  assert.strictEqual(badge.display(), 'flex');
  assert.strictEqual(badge.sidebarText(), '2');
  assert.strictEqual(badge.sidebarDisplay(), 'flex');

  badge.authExpired();

  assert.strictEqual(badge.display(), 'none', 'the topbar badge is hidden');
  assert.strictEqual(badge.sidebarDisplay(), 'none', 'the sidebar badge is hidden');
  assert.strictEqual(badge.text(), '0', 'no stale number survives in the topbar');
  assert.strictEqual(badge.sidebarText(), '0', 'no stale number survives in the sidebar');
  assert.strictEqual(
    badge.elements['topbar-orders-link'].attributes['aria-label'],
    'Order Management — no orders awaiting payment',
  );
  assert.strictEqual(
    badge.elements['sidebar-orders-link'].attributes['aria-label'],
    'Order Management — no orders awaiting payment',
  );
});

test('C14: 403 permission loss performs the same cleanup', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2, 3]));
  assert.strictEqual(badge.text(), '3');

  badge.forbidden();

  assert.strictEqual(badge.display(), 'none');
  assert.strictEqual(badge.sidebarDisplay(), 'none');
  assert.strictEqual(badge.text(), '0');
  assert.strictEqual(badge.sidebarText(), '0');
  assert.strictEqual(
    badge.elements['topbar-orders-link'].attributes['aria-label'],
    'Order Management — no orders awaiting payment',
  );
});

test('C14: events after expiry cannot resurrect the stale count', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));
  assert.strictEqual(badge.text(), '2');

  badge.authExpired();

  // The badge no longer knows about order 1, so a late status event for it
  // must neither decrement the (zero) count nor bring the old view back.
  badge.emit('status_changed', status(1, 'preparing'));
  assert.strictEqual(badge.display(), 'none');
  assert.strictEqual(badge.text(), '0');

  badge.emit('status_changed', status(2, 'completed'));
  assert.strictEqual(badge.display(), 'none');
  assert.strictEqual(badge.text(), '0', 'nothing can go stale or negative');

  // A genuinely new order counts up from the clean state (1, not 3).
  badge.emit('new_order', { order_id: 3, status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '1');
  assert.strictEqual(badge.display(), 'flex');
});

test('C14: pending C2 operations do not replay after expiry', () => {
  const badge = loadBadge();
  badge.push(snapshot([1]));

  // An add is recorded while a snapshot request is in flight (C2 replay).
  badge.requestStart();
  badge.emit('new_order', { order_id: 2, status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '2');

  badge.authExpired();

  // A later authoritative snapshot must be seeded purely from the server: the
  // pre-logout operation may not be replayed on top of it.
  badge.push(snapshot([1]));
  assert.strictEqual(badge.text(), '1');
  assert.strictEqual(badge.display(), 'flex');
});

test('C14: a snapshot after the reset repopulates the badge', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));
  badge.authExpired();
  assert.strictEqual(badge.display(), 'none');

  badge.push(snapshot([3, 4]));
  assert.strictEqual(badge.text(), '2');
  assert.strictEqual(badge.display(), 'flex');
  assert.strictEqual(
    badge.elements['topbar-orders-link'].attributes['aria-label'],
    'Order Management — 2 orders awaiting payment',
  );

  // Identity mode is restored, so later events reconcile again.
  badge.emit('new_order', { order_id: 5, status: 'awaiting_payment', is_paid: false });
  assert.strictEqual(badge.text(), '3');
  badge.emit('status_changed', status(3, 'preparing'));
  assert.strictEqual(badge.text(), '2');
});

test('C14: the legacy count-only path still works after a reset', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));
  badge.authExpired();

  badge.push({ count: 5 });

  assert.strictEqual(badge.text(), '5');
  assert.strictEqual(badge.display(), 'flex');
});

test('C14: 304 not-modified and invalid payloads never clear a valid badge', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));
  assert.strictEqual(badge.text(), '2');

  // The engine routes 304 through onData as null; the badge's own validation
  // gate must keep that away from the authentication reset.
  badge.notModified();
  assert.strictEqual(badge.text(), '2');
  assert.strictEqual(badge.display(), 'flex');

  // Nor may any malformed response reset it.
  badge.push(null);
  badge.push(undefined);
  badge.push({});
  badge.push({ count: '2', ids: [1, 2] });
  badge.push('2');

  assert.strictEqual(badge.text(), '2');
  assert.strictEqual(badge.display(), 'flex');
  assert.strictEqual(badge.sidebarDisplay(), 'flex');
});

test('C14: a transient network failure preserves the last good badge', () => {
  const badge = loadBadge();
  badge.push(snapshot([1, 2]));

  // polling.js never routes a failed request through onData: it emits 'error'
  // and retries. The badge registers no error hook, so only an explicit auth
  // signal can reset it.
  const options = badge.options();
  assert.strictEqual(options.onError, undefined,
    'the badge must not reset itself on a transient network error');
  assert.strictEqual(typeof options.onAuthExpired, 'function');
  assert.strictEqual(typeof options.onForbidden, 'function');

  assert.strictEqual(badge.text(), '2');
  assert.strictEqual(badge.display(), 'flex');

  // The next successful snapshot still applies normally afterwards.
  badge.requestStart();
  badge.push(snapshot([1, 2, 3]));
  assert.strictEqual(badge.text(), '3');
  assert.strictEqual(badge.display(), 'flex');
});
