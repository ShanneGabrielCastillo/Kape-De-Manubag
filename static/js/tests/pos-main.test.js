/**
 * Tests for the POS cart renderer and the shared payment modal.
 *
 * The production `static/js/main.js` is loaded in a `node:vm` context with a
 * minimal fake DOM, so the real POS object and payment submit listener are
 * exercised without test-only exports or a browser.
 *
 * Run with:  node --test static/js/tests/pos-main.test.js
 */

'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(path.join(__dirname, '..', 'main.js'), 'utf8');

function flush(times = 10) {
  let p = Promise.resolve();
  for (let i = 0; i < times; i += 1) {
    p = p.then(() => new Promise((resolve) => setImmediate(resolve)));
  }
  return p;
}

function descendants(root) {
  const found = [];
  root.children.forEach((child) => {
    found.push(child);
    found.push(...descendants(child));
  });
  return found;
}

function makeElement(tagName) {
  return {
    tagName: String(tagName).toUpperCase(),
    className: '',
    style: {},
    dataset: {},
    children: [],
    textContent: '',
    disabled: false,
    attributes: {},
    listeners: {},
    appendChild(child) { this.children.push(child); return child; },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    removeAttribute(name) { delete this.attributes[name]; },
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
}

function loadMain(extraIds) {
  const ids = Object.assign({}, extraIds || {});
  const listeners = {};
  const doc = {
    cookie: '',
    _listeners: listeners,
    getElementById(id) { return ids[id] || null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    createElement(tag) { return makeElement(tag); },
    createDocumentFragment() { return makeElement('#fragment'); },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
  };
  const window = {
    document: doc,
    // main.js registers a cross-tab storage listener on window at load
    // time; the harness window must accept it like the real one.
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
  };
  const sandbox = {
    window,
    document: doc,
    console,
    location: { reload() {} },
    setTimeout: () => 1,
    clearTimeout: () => {},
    showToast: () => {},
    fetch: async () => { throw new Error('unexpected fetch'); },
    FormData: function FormData() { this.get = () => null; },
    Event: function Event(type) { this.type = type; },
  };
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox);
  return { window, doc, ids, sandbox };
}

test('POS cart renders HTML-like product names as literal text', () => {
  const container = makeElement('div');
  const { window } = loadMain({ 'pos-order-items': container });
  const POS = window.POS;

  POS.items = [{
    key: '1-none',
    id: 1,
    name: '<img src=x onerror=alert(1)>',
    price: 10,
    size: 'none',
    qty: 2,
  }];
  POS.render();

  const row = container.children[0];
  assert.ok(row, 'a cart row was appended');
  const nameEl = row.children[0].children[0];
  assert.strictEqual(nameEl.textContent, '<img src=x onerror=alert(1)>');
  assert.strictEqual(nameEl.children.length, 0,
    'textContent is used, not parsed elements');
  assert.strictEqual(row.children[0].children.length, 1,
    'a name with markup creates no extra elements');
  assert.strictEqual(row.children[2].textContent, '₱20.00');
  // No inline handler carrying the product name is built.
  const all = descendants(row);
  assert.strictEqual(all.filter((el) => el.attributes && el.attributes.onclick).length, 0);
});

test('POS cart keeps a normal name and quantity controls working', () => {
  const container = makeElement('div');
  const { window } = loadMain({ 'pos-order-items': container });
  const POS = window.POS;

  POS.items = [{
    key: '2-none', id: 2, name: "Juan's Coffee", price: 50, size: 'none', qty: 1,
  }];
  // Seed the live stock snapshot: in the browser the POS grid's data-stock
  // attributes populate it; the harness has no grid, so getStock() would
  // otherwise treat the product as out of stock and block the increment.
  POS._stock[2] = 10;
  POS.render();

  const row = container.children[0];
  const nameEl = row.children[0].children[0];
  assert.strictEqual(nameEl.textContent, "Juan's Coffee");

  const dec = row.children[1].children[0];
  const inc = row.children[1].children[2];
  assert.strictEqual(row.children[1].children[1].textContent, 1);
  inc.listeners.click.forEach((fn) => fn());
  assert.strictEqual(POS.items[0].qty, 2, 'the increment listener still works');
  dec.listeners.click.forEach((fn) => fn());
  assert.strictEqual(POS.items[0].qty, 1, 'the decrement listener still works');
});

test('payment modal allows only one in-flight submission and restores on failure', async () => {
  const form = makeElement('form');
  form.dataset.url = '/orders/manage/1/payment/';
  const confirmBtn = makeElement('button');
  confirmBtn.innerHTML = 'Confirm Payment';
  const modal = makeElement('div');
  const orderId = makeElement('input');
  orderId.value = '1';

  let fetchCalls = 0;
  let resolveFetch;
  const pending = new Promise((resolve) => { resolveFetch = resolve; });

  const { sandbox } = loadMain({
    'payment-form': form,
    'payment-confirm-btn': confirmBtn,
    'payment-modal': modal,
    'payment-order-id': orderId,
    'amount-paid': makeElement('input'),
    'gcash-amount-paid': makeElement('input'),
    'payment-total': makeElement('div'),
  });
  sandbox.fetch = () => { fetchCalls += 1; return pending; };

  const submit = (ev) => form.listeners.submit[0].call(form, ev || { preventDefault() {} });
  assert.ok(form.listeners.submit[0], 'the payment form has a submit listener');

  const first = submit();
  const second = submit();
  assert.strictEqual(fetchCalls, 1, 'a repeated submission is swallowed');
  assert.strictEqual(confirmBtn.disabled, true, 'the confirm button is disabled');

  resolveFetch({
    ok: true,
    status: 200,
    json: async () => ({ success: false, error: 'Payment rejected' }),
  });
  await first;
  await second;
  await flush();

  assert.strictEqual(fetchCalls, 1);
  assert.strictEqual(confirmBtn.disabled, false,
    'a definitive failure restores the retry button');
  assert.strictEqual(confirmBtn.innerHTML, 'Confirm Payment');

  // A retry after a definitive failure is a new, allowed request.
  const retryPending = new Promise((resolve) => { resolveFetch = resolve; });
  sandbox.fetch = () => { fetchCalls += 1; return retryPending; };
  const retry = submit();
  assert.strictEqual(fetchCalls, 2, 'the cashier can retry after failure');
  resolveFetch({ ok: true, status: 200, json: async () => ({ success: false, error: 'x' }) });
  await retry;
  await flush();
});

test('payment modal stays disabled after a successful payment', async () => {
  const form = makeElement('form');
  form.dataset.url = '/orders/manage/2/payment/';
  const confirmBtn = makeElement('button');
  confirmBtn.innerHTML = 'Confirm Payment';
  const modal = makeElement('div');
  const orderId = makeElement('input');
  orderId.value = '2';

  const { sandbox } = loadMain({
    'payment-form': form,
    'payment-confirm-btn': confirmBtn,
    'payment-modal': modal,
    'payment-order-id': orderId,
    'amount-paid': makeElement('input'),
    'gcash-amount-paid': makeElement('input'),
    'payment-total': makeElement('div'),
  });
  sandbox.fetch = async () => ({
    ok: true,
    status: 200,
    json: async () => ({ success: true, change: '0.00' }),
  });

  await form.listeners.submit[0].call(form, { preventDefault() {} });
  await flush();

  assert.strictEqual(confirmBtn.disabled, true,
    'success must not leave the modal able to submit again');
  assert.strictEqual(modal.style.display, 'none');
});

// ── POS submission timeout and recovery (correction #10) ────────────────────
//
// Whenever the submission outcome is uncertain (timeout, network error) the
// idempotency token and the draft must survive so a retry replays the SAME
// logical order; only definitive outcomes (server success or an explicit
// success:false rejection) may reset that state.

function loadPos() {
  const container = makeElement('div');
  const customer = makeElement('input');
  customer.value = 'Juan Dela Cruz';
  const submitBtn = makeElement('button');

  const { window, sandbox } = loadMain({
    'pos-order-items': container,
    'pos-customer-name': customer,
    'pos-submit-btn': submitBtn,
    'pos-notes': makeElement('textarea'),
  });
  const POS = window.POS;

  const world = {
    toasts: [],
    calls: [],
    timerMs: null,
    timerFn: null,
    store: {},
  };

  sandbox.showToast = (msg, kind, ms) => world.toasts.push({ msg, kind, ms });
  // saveDraft()/clearDraft() write through sessionStorage — absent in the
  // default harness, so provide a recording stub.
  sandbox.sessionStorage = {
    setItem(k, v) { world.store[k] = v; },
    getItem(k) { return world.store[k] !== undefined ? world.store[k] : null; },
    removeItem(k) { delete world.store[k]; },
  };
  // Capture the abort timer so the test can fire the 30-second timeout on
  // demand instead of waiting for it.
  sandbox.setTimeout = (fn, ms) => { world.timerFn = fn; world.timerMs = ms; return 1; };

  // A fetch whose rejection the test controls (the timeout's abort calls
  // reject with { name: 'AbortError' } exactly like a real aborted request).
  let rejectCurrent = null;
  world.useRejectableFetch = () => {
    sandbox.fetch = (url, opts) => {
      world.calls.push({ url, body: JSON.parse(opts.body) });
      return new Promise((resolve, reject) => { rejectCurrent = reject; });
    };
  };
  world.setFetch = (impl) => { sandbox.fetch = impl; };
  world.rejectFetch = (err) => { if (rejectCurrent) rejectCurrent(err); };

  // Fake AbortController: abort() rejects the in-flight fetch.
  function FakeAbortController() {
    this.signal = { aborted: false };
    const sig = this.signal;
    this.abort = () => {
      sig.aborted = true;
      if (rejectCurrent) rejectCurrent({ name: 'AbortError' });
    };
  }
  sandbox.AbortController = FakeAbortController;

  POS.items = [{ key: '1-none', id: 1, name: 'Latte', price: 40, size: 'none', qty: 1 }];
  POS._stock[1] = 10;

  return { POS, sandbox, world };
}

test('POS timeout keeps the token, the draft and gives recovery guidance', async () => {
  const { POS, world } = loadPos();
  world.useRejectableFetch();

  const token = POS._getRequestToken();
  const submitPromise = POS.submitOrder();

  assert.strictEqual(world.calls.length, 1, 'exactly one request went out');
  assert.strictEqual(world.calls[0].body.request_token, token);
  assert.strictEqual(world.timerMs, 30000,
    'the request is bounded by a 30-second abort timer');

  // Fire the timeout: the controller aborts, the fetch rejects AbortError.
  world.timerFn();
  await submitPromise;
  await flush();

  // The outcome is uncertain, so the token must survive untouched.
  assert.strictEqual(POS._requestToken, token,
    'a timeout must never reset or re-mint the idempotency token');
  // The draft still holds the exact order and the same token.
  const draft = JSON.parse(world.store[POS._DRAFT_KEY]);
  assert.strictEqual(draft.requestToken, token,
    'the draft keeps the token so a refresh can ask the server about it');
  assert.strictEqual(draft.items.length, 1);
  assert.strictEqual(draft.items[0].name, 'Latte');
  // The cashier sees an understandable recovery message.
  const timeoutToast = world.toasts.find((t) => /timed out/i.test(t.msg));
  assert.ok(timeoutToast, 'a timeout toast is shown');
  assert.match(timeoutToast.msg, /kept/i,
    'the message tells the cashier the order was kept');
  // Nothing was auto-submitted and the UI is interactive again.
  assert.strictEqual(world.calls.length, 1,
    'no automatic retry may fire after a timeout');
  assert.strictEqual(POS.submitting, false);
});

test('a retry after the timeout replays the same token; success then resets', async () => {
  const { POS, world } = loadPos();
  world.useRejectableFetch();

  const token = POS._getRequestToken();
  const first = POS.submitOrder();
  world.timerFn();          // first request times out
  await first;
  await flush();
  assert.strictEqual(POS._requestToken, token);

  // The cashier explicitly retries: the second request must carry the SAME
  // token so the server's idempotency check returns the original order
  // instead of creating a duplicate.
  let resolveRetry;
  world.setFetch((url, opts) => {
    world.calls.push({ url, body: JSON.parse(opts.body) });
    return new Promise((resolve) => { resolveRetry = resolve; });
  });
  const second = POS.submitOrder();

  assert.strictEqual(world.calls.length, 2,
    'the retry is the second request — never an automatic third one');
  assert.strictEqual(world.calls[1].body.request_token, token,
    'the retry replays the identical idempotency token');
  assert.deepStrictEqual(
    world.calls[1].body.items, world.calls[0].body.items,
    'the retry submits the identical order');

  // The retry succeeds — the definitive outcome.
  resolveRetry({
    ok: true, status: 200,
    json: async () => ({ success: true, order_id: 9, order_number: 'KDM-1' }),
  });
  await second;
  await flush();

  // Success is definitive: token reset, draft cleared, cart emptied.
  assert.strictEqual(POS._requestToken, null,
    'only a definitive success may reset the token');
  assert.strictEqual(world.store[POS._DRAFT_KEY], undefined,
    'the draft is cleared after the order is placed');
  assert.strictEqual(POS.items.length, 0);
  assert.strictEqual(world.calls.length, 2,
    'no further request fired after success');
});

test('a network error preserves the token and draft for recovery', async () => {
  const { POS, world } = loadPos();

  const token = POS._getRequestToken();
  let rejectFetch;
  world.setFetch((url, opts) => {
    world.calls.push({ url, body: JSON.parse(opts.body) });
    return new Promise((resolve, reject) => { rejectFetch = reject; });
  });

  const submitPromise = POS.submitOrder();
  rejectFetch(new Error('fetch failed'));
  await submitPromise;
  await flush();

  assert.strictEqual(POS._requestToken, token,
    'a network error must keep the token (the request may have landed)');
  const draft = JSON.parse(world.store[POS._DRAFT_KEY]);
  assert.strictEqual(draft.requestToken, token);
  assert.strictEqual(draft.items.length, 1);
  const networkToast = world.toasts.find((t) => /network error/i.test(t.msg));
  assert.ok(networkToast, 'a network error toast is shown');
  assert.match(networkToast.msg, /kept/i);
  assert.strictEqual(world.calls.length, 1);
  assert.strictEqual(POS.submitting, false);
});

test('a definitive rejection resets the token but keeps the cart', async () => {
  const { POS, world } = loadPos();

  const token = POS._getRequestToken();
  let resolveFetch;
  world.setFetch((url, opts) => {
    world.calls.push({ url, body: JSON.parse(opts.body) });
    return new Promise((resolve) => { resolveFetch = resolve; });
  });

  const submitPromise = POS.submitOrder();
  resolveFetch({
    ok: true, status: 200,
    json: async () => ({ success: false, error: 'Insufficient stock for Latte' }),
  });
  await submitPromise;
  await flush();

  // The server rolled the submission back, so the next attempt is a fresh
  // logical order: the token is reset (existing definitive-rejection
  // semantics, unchanged).
  assert.strictEqual(POS._requestToken, null,
    'a definitive success:false rejection resets the token');
  // The cart and draft stay so the cashier can correct and retry.
  assert.strictEqual(POS.items.length, 1);
  const draft = JSON.parse(world.store[POS._DRAFT_KEY]);
  assert.strictEqual(draft.items.length, 1);
  assert.strictEqual(draft.requestToken, null);
  const rejection = world.toasts.find((t) => /Insufficient stock/.test(t.msg));
  assert.ok(rejection, 'the server rejection reason is shown to the cashier');
  assert.strictEqual(POS.submitting, false);
});
