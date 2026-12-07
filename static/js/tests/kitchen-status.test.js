/**
 * Tests for the kitchen board's visible connection state.
 *
 * The kitchen poller must never keep claiming the board is live after polling
 * stops: auth expiry, forbidden responses and the terminal gave-up state each
 * show a distinct indicator, and normal data restores the live state.
 *
 * The production template's inline script is loaded in a `node:vm` context
 * with a minimal fake DOM. Django template tags inside the script are reduced
 * to their rendered URL before evaluation.
 *
 * Run with:  node --test static/js/tests/kitchen-status.test.js
 */

'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const TEMPLATE = fs.readFileSync(
  path.join(__dirname, '..', '..', '..', 'templates', 'kitchen', 'orders.html'),
  'utf8',
);

function inlineScript() {
  const match = TEMPLATE.match(/<script>([\s\S]*?)<\/script>/);
  assert.ok(match, 'the kitchen template contains its board script');
  return match[1].replace(
    /\{%\s*url "kitchen:mark_ready" 0\s*%\}/g,
    '/kitchen/orders/0/mark-ready/',
  );
}

function makeElement(id) {
  return {
    id,
    textContent: '',
    className: '',
    style: {},
    href: '',
    display: '',
    listeners: {},
    addEventListener(type, fn) { this.listeners[type] = fn; },
    click() { if (this.listeners.click) this.listeners.click({ preventDefault() {} }); },
  };
}

function loadBoard() {
  const connection = makeElement('kitchen-connection');
  const recovery = makeElement('kitchen-recovery');
  const grid = null;
  const empty = null;
  const count = null;

  let options = null;
  let started = false;
  const window = {
    KDM_URLS: { kitchenOrdersApi: '/kitchen/api/orders/' },
    KDMPoll: {
      create(opts) {
        options = opts;
        return { start() { started = true; }, stop() {} };
      },
    },
    addEventListener() {},
    location: { reload() {} },
  };
  const doc = {
    getElementById(id) {
      if (id === 'kitchen-connection') return connection;
      if (id === 'kitchen-recovery') return recovery;
      if (id === 'kitchen-grid') return grid;
      if (id === 'kitchen-empty') return empty;
      if (id === 'order-count') return count;
      return null;
    },
    querySelectorAll() { return []; },
    addEventListener() {},
    cookie: '',
  };
  const sandbox = {
    window,
    document: doc,
    console,
    Set,
    showToast: () => {},
    setTimeout: () => 1,
  };
  sandbox.window.document = doc;
  vm.createContext(sandbox);
  vm.runInContext(inlineScript(), sandbox);

  assert.ok(options, 'the board registered its poller options');
  assert.strictEqual(started, true, 'polling started');
  return { options, connection, recovery };
}

test('auth expiry is shown with a login recovery action', () => {
  const { options, connection, recovery } = loadBoard();
  options.onStateChange('auth_expired');

  assert.strictEqual(connection.textContent, 'Session expired');
  assert.strictEqual(recovery.textContent, 'Log in');
  assert.strictEqual(recovery.style.display, '');
  assert.strictEqual(recovery.href, '/accounts/login/');
});

test('forbidden and gave-up states show a reload recovery action', () => {
  for (const state of ['forbidden', 'gave_up']) {
    const { options, connection, recovery } = loadBoard();
    options.onStateChange(state);

    assert.strictEqual(
      connection.textContent,
      state === 'forbidden' ? 'Access denied' : 'Disconnected',
      `visible ${state} state`,
    );
    assert.strictEqual(recovery.textContent, 'Reload');
    assert.strictEqual(recovery.style.display, '');
  }
});

test('normal poll data restores the live state', () => {
  const { options, connection, recovery } = loadBoard();
  options.onStateChange('auth_expired');
  assert.notStrictEqual(connection.textContent, '● Live');

  options.onData({ preparing: [], ready: [] });

  assert.strictEqual(connection.textContent, '● Live');
  assert.strictEqual(connection.style.background, '#198754');
  assert.strictEqual(recovery.style.display, 'none');
});

test('temporary failures show retrying, not live', () => {
  const { options, connection } = loadBoard();

  options.onStateChange('offline');
  assert.strictEqual(connection.textContent, 'Offline — retrying');

  options.onStateChange('error');
  assert.strictEqual(connection.textContent, 'Connection issue — retrying');
  assert.notStrictEqual(connection.textContent, '● Live');
});
