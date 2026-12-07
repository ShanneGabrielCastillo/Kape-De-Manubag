/**
 * Tests for the payment-waiting page's cancelled-order state.
 *
 * A cancelled order is terminal: the GCash instructions and submission form
 * must not remain visible or submittable. The real production file is loaded
 * in a `node:vm` context with a minimal fake DOM; the polling engine is
 * injected so its onData callback can be driven directly.
 *
 * Run with:  node --test static/js/tests/payment-waiting-cancelled.test.js
 */

'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'payment_waiting.js'), 'utf8',
);

function makeElement(id) {
  const classes = new Set();
  const el = {
    id,
    textContent: '',
    style: {},
    disabled: false,
    className: '',
    children: [],
    classList: {
      add(name) { classes.add(name); el._sync(); },
      remove(name) { classes.delete(name); el._sync(); },
      contains(name) { return classes.has(name); },
    },
    appendChild(child) { el.children.push(child); return child; },
    insertBefore(child) { el.children.unshift(child); return child; },
    querySelector(selector) {
      if (selector !== '.gcash-reject-runtime-note') return null;
      return el.children.find((c) => c.className === 'gcash-reject-runtime-note') || null;
    },
    _sync() { el.className = Array.from(classes).join(' '); },
  };
  Object.defineProperty(el, 'className', {
    get() { return el._className || ''; },
    set(value) {
      el._className = String(value);
      classes.clear();
      el._className.split(/\s+/).filter(Boolean).forEach((name) => classes.add(name));
    },
  });
  return el;
}

function loadPage() {
  const ids = [
    'waiting-hero', 'waiting-icon', 'waiting-title', 'waiting-subtitle',
    'cashier-banner', 'pay-status-pill', 'pay-dot', 'pay-status-text',
    'pay-status-hint', 'accepted-overlay', 'accepted-tracker-link',
    'waiting-connection-hint', 'gcash-form-card', 'gcash-info-card',
    'gcash-pending-card', 'gcash-submit-btn',
  ];
  const elements = {};
  ids.forEach((id) => { elements[id] = makeElement(id); });

  let pollerOptions = null;
  const poller = { stopped: false, start() {}, stop() { this.stopped = true; } };
  const window = {
    WAITING_CONFIG: {
      initialIsPaid: false,
      initialStatus: 'awaiting_payment',
      pollInterval: 5000,
      apiUrl: '/orders/api/waiting/token/',
      trackerUrl: '/orders/track/token/',
    },
    KDMPoll: {
      create(options) { pollerOptions = options; return poller; },
    },
    addEventListener() {},
  };
  const doc = {
    _listeners: {},
    getElementById(id) { return elements[id] || null; },
    addEventListener(type, fn) {
      (doc._listeners[type] = doc._listeners[type] || []).push(fn);
    },
    fire(type) { (doc._listeners[type] || []).slice().forEach((fn) => fn()); },
  };
  const sandbox = { window, document: doc, console, setTimeout: () => 1 };
  sandbox.window.document = doc;
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox);

  doc.fire('DOMContentLoaded');
  assert.ok(pollerOptions, 'the page started its poller');
  return { elements, pollerOptions, poller };
}

test('cancelled order hides GCash instructions and submission form', () => {
  const { elements, pollerOptions, poller } = loadPage();

  pollerOptions.onData({
    status: 'cancelled',
    is_cancelled: true,
    is_paid: false,
    gcash_status: 'none',
  });

  assert.strictEqual(elements['gcash-form-card'].style.display, 'none',
    'the submission form is hidden');
  assert.strictEqual(elements['gcash-info-card'].style.display, 'none',
    'the payment instructions are hidden');
  assert.strictEqual(elements['gcash-pending-card'].style.display, 'none');
  assert.strictEqual(elements['gcash-submit-btn'].disabled, true,
    'the submit button cannot post against the cancelled order');
  assert.strictEqual(elements['waiting-title'].textContent, 'Order Cancelled');
  assert.strictEqual(poller.stopped, true, 'polling stops in the terminal state');
});

test('non-cancelled states leave the GCash card untouched', () => {
  const { elements, pollerOptions } = loadPage();

  pollerOptions.onData({
    status: 'awaiting_payment',
    is_cancelled: false,
    is_paid: false,
    gcash_status: 'none',
  });

  assert.strictEqual(elements['gcash-form-card'].style.display, undefined);
  assert.strictEqual(elements['gcash-info-card'].style.display, undefined);
  assert.strictEqual(elements['gcash-submit-btn'].disabled, false);
});
