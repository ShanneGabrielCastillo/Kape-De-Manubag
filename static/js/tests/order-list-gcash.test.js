/**
 * Tests for live GCash row actions on the staff order list.
 *
 * These drive the narrow production helper `static/js/order_list_gcash.js`
 * inside a node:vm context with a minimal fake DOM, matching the existing
 * realtime/order-feed test architecture (node:test + node:assert, no npm).
 *
 * Run with:  node --test static/js/tests/order-list-gcash.test.js
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'order_list_gcash.js'), 'utf8',
);
const REALTIME_SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'realtime.js'), 'utf8',
);

function loadModule() {
  const sandbox = {
    document: {},
  };
  vm.createContext(sandbox);
  vm.runInContext('globalThis.window = globalThis;', sandbox);
  vm.runInContext(SOURCE, sandbox, { filename: 'order_list_gcash.js' });
  return sandbox.OrderListGcash;
}

function fakeDocument() {
  return {
    createElement(tag) {
      return {
        tagName: tag.toUpperCase(),
        className: '',
        type: '',
        dataset: {},
        attributes: {},
        children: [],
        appendChild(child) {
          this.children.push(child);
          return child;
        },
        setAttribute(name, value) {
          this.attributes[name] = String(value);
        },
      };
    },
    createTextNode(text) {
      return { nodeType: 3, textContent: String(text) };
    },
  };
}

function fakeRow(overrides) {
  const cells = Array.from({ length: 9 }, () => {
    let html = '';
    return {
      children: [],
      get innerHTML() { return html; },
      set innerHTML(value) {
        html = String(value);
        this.children = [];
      },
      replaceChildren(...nodes) {
        html = '';
        this.children = nodes;
      },
    };
  });
  return {
    dataset: Object.assign({
      orderId: '7',
      status: 'awaiting_payment',
      isPaid: 'false',
      paymentMethod: 'gcash',
      gcashStatus: 'none',
      gcashDetailUrl: '/orders/7/gcash/',
      gcashVerifyUrl: '/orders/7/gcash/verify/',
      gcashRejectUrl: '/orders/7/gcash/reject/',
    }, overrides || {}),
    cells,
  };
}

function cellClasses(cell) {
  return cell.children.map((child) => child.className || '');
}

function cellText(cell) {
  return cell.children
    .map((child) => child.children
      .map((node) => node.textContent || '')
      .join(''))
    .join('');
}

test('awaiting_payment with a GCash submission shows Verify GCash', () => {
  const mod = loadModule();
  const doc = fakeDocument();
  const row = fakeRow({ status: 'awaiting_payment', gcashStatus: 'none' });

  const state = mod.handleGcashSubmitted(row, { gcash_status: 'pending' }, doc);

  assert.strictEqual(state, 'awaiting');
  assert.strictEqual(row.dataset.status, 'awaiting_payment');
  assert.strictEqual(row.dataset.gcashStatus, 'pending');
  const payCell = row.cells[6];
  assert.strictEqual(payCell.children.length, 1);
  assert.match(payCell.children[0].className, /\bjs-gcash-verify\b/);
  assert.doesNotMatch(payCell.children[0].className, /\bjs-gcash-review\b/);
  assert.doesNotMatch(payCell.children[0].className, /\bjs-pay\b/);
  assert.match(cellText(payCell), /Verify GCash/);
});

test('cancelled order receiving a late gcash_submitted stays cancelled with Review only', () => {
  const mod = loadModule();
  const doc = fakeDocument();
  const row = fakeRow({
    status: 'cancelled',
    gcashStatus: 'none',
    isPaid: 'false',
    paymentMethod: 'gcash',
  });
  const statusHtml = row.cells[5].innerHTML;

  const state = mod.handleGcashSubmitted(row, { gcash_status: 'pending' }, doc);

  assert.strictEqual(state, 'cancelled');
  assert.strictEqual(row.dataset.status, 'cancelled');
  assert.strictEqual(row.dataset.gcashStatus, 'pending');
  assert.strictEqual(row.cells[5].innerHTML, statusHtml,
    'the cancelled status badge must not be overwritten');
  const payCell = row.cells[6];
  assert.strictEqual(payCell.children.length, 1);
  assert.match(payCell.children[0].className, /\bjs-gcash-review\b/);
  assert.doesNotMatch(payCell.children[0].className, /\bjs-gcash-verify\b/);
  assert.doesNotMatch(payCell.children[0].className, /\bjs-pay\b/);
  assert.match(cellText(payCell), /Review GCash/);
});

test('status_changed to cancelled with pending proof shows Review only', () => {
  const mod = loadModule();
  const doc = fakeDocument();
  const row = fakeRow({
    status: 'awaiting_payment',
    gcashStatus: 'pending',
    isPaid: 'false',
    paymentMethod: 'gcash',
  });
  // The template sets the cancelled status badge before calling the helper.
  row.cells[5].innerHTML = '<span class="badge badge-cancelled">Cancelled</span>';
  const statusHtml = row.cells[5].innerHTML;

  const shown = mod.applyCancelledStatus(row, {
    isPaid: false,
    gcashStatus: 'pending',
    paymentMethod: 'gcash',
  }, doc);

  assert.strictEqual(shown, true);
  assert.strictEqual(row.dataset.status, 'cancelled');
  assert.strictEqual(row.dataset.gcashStatus, 'pending');
  assert.strictEqual(row.dataset.isPaid, 'false');
  assert.strictEqual(row.cells[5].innerHTML, statusHtml);
  assert.deepStrictEqual(cellClasses(row.cells[6]), [
    'btn btn-sm btn-outline js-gcash-review',
  ]);
});

test('rejecting pending proof on a cancelled order removes Review and keeps it cancelled', () => {
  const mod = loadModule();
  const doc = fakeDocument();
  const row = fakeRow({
    status: 'awaiting_payment',
    gcashStatus: 'pending',
    isPaid: 'false',
    paymentMethod: 'gcash',
  });
  row.cells[5].innerHTML = '<span class="badge badge-cancelled">Cancelled</span>';
  const statusHtml = row.cells[5].innerHTML;
  mod.applyCancelledStatus(row, {
    isPaid: false,
    gcashStatus: 'pending',
    paymentMethod: 'gcash',
  }, doc);
  assert.match(row.cells[6].children[0].className, /\bjs-gcash-review\b/);

  mod.applyCancelledRejected(row);

  assert.strictEqual(row.dataset.status, 'cancelled');
  assert.strictEqual(row.dataset.gcashStatus, 'rejected');
  assert.strictEqual(row.cells[5].innerHTML, statusHtml,
    'rejection must not change the cancelled status badge');
  const payCell = row.cells[6];
  assert.strictEqual(payCell.children.length, 0,
    'Review GCash action is removed');
  assert.match(payCell.innerHTML, /GCash Rejected/);
  assert.doesNotMatch(payCell.innerHTML, /js-gcash-review|js-gcash-verify|js-pay/);
});

test('cancelled orders never show Verify, Pay or preparation actions', () => {
  const mod = loadModule();
  const doc = fakeDocument();

  const cashCancelled = fakeRow({
    status: 'awaiting_payment',
    paymentMethod: 'cash',
    gcashStatus: 'none',
  });
  cashCancelled.cells[5].innerHTML = '<span class="badge badge-cancelled">Cancelled</span>';
  assert.strictEqual(mod.applyCancelledStatus(cashCancelled, {
    isPaid: false,
    gcashStatus: 'none',
    paymentMethod: 'cash',
  }, doc), false);
  assert.strictEqual(cashCancelled.cells[6].innerHTML, '');
  assert.deepStrictEqual(cellClasses(cashCancelled.cells[6]), []);

  const rejectedCancelled = fakeRow({
    status: 'cancelled',
    paymentMethod: 'gcash',
    gcashStatus: 'pending',
  });
  rejectedCancelled.cells[5].innerHTML = '<span class="badge badge-cancelled">Cancelled</span>';
  mod.handleGcashSubmitted(rejectedCancelled, { gcash_status: 'rejected' }, doc);
  assert.strictEqual(rejectedCancelled.dataset.status, 'cancelled');
  assert.strictEqual(rejectedCancelled.cells[6].children.length, 0);
  assert.doesNotMatch(
    rejectedCancelled.cells[5].innerHTML,
    /js-pay|js-gcash-verify|js-gcash-review|js-advance/,
  );
  assert.doesNotMatch(
    rejectedCancelled.cells[6].innerHTML,
    /js-pay|js-gcash-verify|js-gcash-review|js-advance/,
  );
});

test('realtime dispatches gcash_rejected and includes GCash fields in status_changed', () => {
  let created = null;
  const sandbox = {
    console,
    document: {
      body: { dataset: {} },
      getElementById: () => null,
      querySelector: () => null,
      addEventListener() {},
      removeEventListener() {},
    },
    setTimeout: () => 1,
    clearTimeout: () => {},
    addEventListener() {},
    removeEventListener() {},
  };
  sandbox.KDM_URLS = {
    orderLiveBaseline: '/orders/api/live/baseline/',
    orderLiveFeed: '/orders/api/live/',
    awaitingCount: '/orders/api/awaiting-count/',
  };
  sandbox.KDMPoll = {
    create: () => ({ start() {}, stop() {}, runNow() {} }),
  };
  sandbox.KDMOrderFeed = {
    create(options) {
      created = options;
      return {
        start() {},
        stop() {},
        runNow() {},
        statusLabel: (status) => status || '',
        orderTypeLabel: (raw) => raw || '',
      };
    },
  };

  vm.createContext(sandbox);
  vm.runInContext('globalThis.window = globalThis;', sandbox);
  vm.runInContext(REALTIME_SOURCE, sandbox, { filename: 'realtime.js' });

  const events = { rejected: [], status: [] };
  sandbox.RealtimeConnection.on('gcash_rejected', (data) => events.rejected.push(data));
  sandbox.RealtimeConnection.on('status_changed', (data) => events.status.push(data));
  sandbox.RealtimeConnection.connect();
  assert.ok(created, 'the order feed was never created');

  created.onRow({
    order_id: 7,
    order_number: 'KDM-7',
    status: 'cancelled',
    is_paid: false,
    payment_method: 'gcash',
    gcash_status: 'rejected',
  }, { statusChanged: true, gcashRejected: true });

  assert.strictEqual(events.rejected.length, 1);
  assert.strictEqual(events.rejected[0].order_id, 7);
  assert.strictEqual(events.rejected[0].order_number, 'KDM-7');
  assert.strictEqual(events.rejected[0].gcash_status, 'rejected');
  assert.strictEqual(events.rejected[0].status, 'cancelled');
  assert.strictEqual(events.status.length, 1);
  assert.strictEqual(events.status[0].gcash_status, 'rejected');
  assert.strictEqual(events.status[0].payment_method, 'gcash');
});
