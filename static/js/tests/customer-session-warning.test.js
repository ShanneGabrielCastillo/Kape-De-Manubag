/**
 * Phase 7 Step 4 customer session-expiry warning tests.
 *
 * Run with: node --test static/js/tests/customer-session-warning.test.js
 * No npm dependencies: node:test + node:assert, with deterministic fake
 * clocks, DOM, fetch, timers and BroadcastChannel.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');

const KDMWarning = require('../customer_session_warning.js');

function flush(times = 12) {
  let p = Promise.resolve();
  for (let i = 0; i < times; i += 1) {
    p = p.then(() => new Promise((resolve) => setImmediate(resolve)));
  }
  return p;
}

function response(status, body) {
  return {
    status,
    ok: status >= 200 && status < 300,
    json: async () => body,
  };
}

function fakeClock() {
  let now = 0;
  let seq = 0;
  const timers = new Map();
  return {
    now: () => now,
    setTimeout(fn, ms) {
      seq += 1;
      timers.set(seq, { at: now + Math.max(0, ms), fn });
      return seq;
    },
    clearTimeout(id) { timers.delete(id); },
    setNow(value) { now = value; },
    advance(ms) {
      const target = now + ms;
      let progressed = true;
      while (progressed) {
        progressed = false;
        const due = Array.from(timers.entries())
          .filter(([, timer]) => timer.at <= target)
          .sort((a, b) => a[1].at - b[1].at);
        if (due.length) {
          const [id, timer] = due[0];
          timers.delete(id);
          now = timer.at;
          timer.fn();
          progressed = true;
        }
      }
      now = target;
    },
    pending() {
      return Array.from(timers.values()).map((t) => t.at - now);
    },
  };
}

class FakeElement {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.attributes = {};
    this.listeners = {};
    this.hidden = false;
    this.disabled = false;
    this.textContent = '';
    this.children = [];
    this.querySelectorMap = {};
  }

  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, name)
      ? this.attributes[name] : null;
  }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  dispatch(type, event) {
    (this.listeners[type] || []).slice().forEach((fn) => fn(event || {}));
  }
  click() {
    if (this.disabled) return;
    this.dispatch('click', { type: 'click' });
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  querySelector(selector) {
    return this.querySelectorMap[selector] || null;
  }
}

function fakeEventTarget() {
  const listeners = {};
  return {
    listeners,
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
    dispatch(type, event) {
      (listeners[type] || []).slice().forEach((fn) => fn(event || {}));
    },
  };
}

function makeBroadcastChannelFactory() {
  const channels = [];
  function FakeBroadcastChannel(name) {
    this.name = name;
    this.listeners = [];
    this.posted = [];
    channels.push(this);
  }
  FakeBroadcastChannel.prototype.addEventListener = function (type, fn) {
    if (type === 'message') this.listeners.push(fn);
  };
  FakeBroadcastChannel.prototype.postMessage = function (message) {
    this.posted.push(message);
    channels.forEach((channel) => {
      if (channel !== this && channel.name === this.name) {
        channel.deliver(message);
      }
    });
  };
  FakeBroadcastChannel.prototype.deliver = function (message) {
    this.listeners.forEach((fn) => fn({ data: message }));
    if (typeof this.onmessage === 'function') this.onmessage({ data: message });
  };
  return { Ctor: FakeBroadcastChannel, channels };
}

function makeHarness(options = {}) {
  const clock = fakeClock();
  const root = new FakeElement('div');
  const warningBody = new FakeElement('div');
  const expiredBody = new FakeElement('div');
  const errorEl = new FakeElement('p');
  const countdownEl = new FakeElement('strong');
  const continueBtn = new FakeElement('button');
  const logoutLink = new FakeElement('a');

  const serverTime = options.serverTime || 1000000;
  const remaining = options.remainingMs === undefined
    ? 1800000 : options.remainingMs;
  const warningSeconds = options.warningSeconds === undefined
    ? 120 : options.warningSeconds;
  const expiresAt = options.expiresAt !== undefined
    ? options.expiresAt : serverTime + remaining;
  const statusUrl = options.statusUrl || '/customers/session/status/';
  const continueUrl = options.continueUrl || '/customers/session/continue/';

  root.setAttribute('data-status-url', statusUrl);
  root.setAttribute('data-continue-url', continueUrl);
  root.setAttribute('data-logout-url', '/accounts/logout/');
  root.setAttribute('data-login-url', '/accounts/login/');
  if (options.syncChannel) {
    root.setAttribute('data-sync-channel', options.syncChannel);
  }
  if (options.syncStorageKey) {
    root.setAttribute('data-sync-storage-key', options.syncStorageKey);
  }
  root.setAttribute('data-server-time', String(serverTime));
  root.setAttribute('data-expires-at', String(expiresAt));
  root.setAttribute('data-warning-seconds', String(warningSeconds));
  root.hidden = true;

  root.querySelectorMap = {
    '[data-session-warning-body]': warningBody,
    '[data-session-expired-body]': expiredBody,
    '[data-session-countdown]': countdownEl,
    '[data-session-continue]': continueBtn,
    '[data-session-logout]': logoutLink,
    '[data-session-error]': errorEl,
  };
  warningBody.hidden = false;
  expiredBody.hidden = true;
  errorEl.hidden = true;
  countdownEl.textContent = '0:00';

  const docTarget = fakeEventTarget();
  const doc = {
    cookie: 'csrftoken=test-csrf',
    hidden: false,
    addEventListener: docTarget.addEventListener,
    dispatchEvent: docTarget.dispatch,
  };
  const winTarget = fakeEventTarget();
  const win = {
    addEventListener: winTarget.addEventListener,
    dispatch: winTarget.dispatch,
  };
  if (options.usePerformance) {
    win.performance = { now: clock.now };
  }
  if (options.location) {
    win.location = options.location;
  }

  const fetchCalls = [];
  let defaultStatusResponse = options.statusResponse;
  const fetchFn = options.fetch || function (url, init) {
    fetchCalls.push({ url, init });
    if (url.indexOf(statusUrl) !== -1) {
      if (typeof defaultStatusResponse === 'function') {
        return Promise.resolve(defaultStatusResponse(url, init, clock));
      }
      if (defaultStatusResponse !== undefined) {
        return Promise.resolve(defaultStatusResponse);
      }
      const serverNow = serverTime + clock.now();
      return Promise.resolve(response(200, {
        server_time: serverNow,
        expires_at: expiresAt,
        warning_seconds: warningSeconds,
      }));
    }
    return Promise.resolve(response(200, {
      server_time: serverTime + clock.now(),
      expires_at: serverTime + clock.now() + 1800000,
      warning_seconds: warningSeconds,
    }));
  };

  const toasts = [];
  const showToast = (message, type) => { toasts.push({ message, type }); };

  const bcFactory = options.broadcastChannelFactory;
  const createOptions = {
    root,
    document: doc,
    window: win,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    showToast,
    storage: options.storage === undefined ? null : options.storage,
  };
  if (!options.noFetch) createOptions.fetch = fetchFn;
  if (!options.usePerformance) createOptions.now = clock.now;
  // Never open Node's built-in BroadcastChannel in tests; it keeps the
  // event loop alive.  Pass the fake factory when channel behaviour is tested.
  createOptions.BroadcastChannel = bcFactory ? bcFactory.Ctor : null;
  if (options.statusThrottleMs !== undefined) {
    createOptions.statusThrottleMs = options.statusThrottleMs;
  }

  const instance = KDMWarning.create(createOptions);
  return {
    clock, root, warningBody, expiredBody, errorEl, countdownEl,
    continueBtn, logoutLink, doc, docTarget, win, winTarget,
    fetchCalls, instance, toasts,
    setStatusResponse(value) { defaultStatusResponse = value; },
    statusCalls() {
      return fetchCalls.filter((call) =>
        call.url.indexOf(statusUrl) !== -1);
    },
    continueCalls() {
      return fetchCalls.filter((call) =>
        call.url.indexOf(continueUrl) !== -1);
    },
  };
}

// ── Countdown/reconciliation ─────────────────────────────────────────────────

test('warning remains hidden above the threshold', () => {
  const h = makeHarness({ remainingMs: 300000 });
  assert.strictEqual(h.instance.getState(), 'hidden');
  assert.strictEqual(h.root.hidden, true);
  h.clock.advance(100000);
  assert.strictEqual(h.instance.getState(), 'hidden');
  assert.strictEqual(h.root.hidden, true);
  assert.strictEqual(h.statusCalls().length, 0);
});

test('server reconciliation happens before the warning is displayed', async () => {
  let resolveStatus;
  const h = makeHarness({
    remainingMs: 200000,
    fetch(url, init) {
      h.fetchCalls.push({ url, init });
      if (url.indexOf('/customers/session/status/') !== -1) {
        return new Promise((resolve) => { resolveStatus = resolve; });
      }
      return Promise.resolve(response(200, {}));
    },
  });
  h.clock.advance(80000); // reach 120-second threshold
  await flush();
  assert.strictEqual(h.statusCalls().length, 1);
  assert.strictEqual(h.instance.getState(), 'hidden');
  assert.strictEqual(h.root.hidden, true);

  const serverNow = 1000000 + 80000;
  resolveStatus(response(200, {
    server_time: serverNow,
    expires_at: serverNow + 120000,
    warning_seconds: 120,
  }));
  await flush();
  assert.strictEqual(h.instance.getState(), 'warning');
  assert.strictEqual(h.root.hidden, false);
  assert.strictEqual(h.warningBody.hidden, false);
  assert.strictEqual(h.countdownEl.textContent, '2:00');
});

test('refreshed server deadline prevents a false expiry warning', async () => {
  const h = makeHarness({
    remainingMs: 200000,
    statusResponse(url, init, clock) {
      const serverNow = 1000000 + clock.now();
      return response(200, {
        server_time: serverNow,
        expires_at: serverNow + 600000,
        warning_seconds: 120,
      });
    },
  });
  h.clock.advance(80000);
  await flush();
  const callsAfterThreshold = h.statusCalls().length;
  assert.ok(callsAfterThreshold >= 1);
  assert.strictEqual(h.instance.getState(), 'hidden');
  assert.strictEqual(h.root.hidden, true);

  // Old predicted deadline passes, but the timer now follows the refreshed one.
  h.clock.advance(120000);
  await flush();
  assert.strictEqual(h.instance.getState(), 'hidden');
  assert.strictEqual(h.root.hidden, true);
});

test('warning appears at the correct threshold', async () => {
  const h = makeHarness({ remainingMs: 200000 });
  h.clock.advance(79999);
  await flush();
  assert.strictEqual(h.statusCalls().length, 0);
  assert.strictEqual(h.root.hidden, true);

  h.clock.advance(1);
  await flush();
  assert.strictEqual(h.statusCalls().length, 1);
  assert.strictEqual(h.instance.getState(), 'warning');
  assert.strictEqual(h.root.hidden, false);
  assert.strictEqual(h.countdownEl.textContent, '2:00');
});

test('countdown reaches expired state and never calls Continue', async () => {
  const h = makeHarness({ remainingMs: 5000 });
  await flush(); // initial in-window reconciliation
  assert.strictEqual(h.instance.getState(), 'warning');
  assert.strictEqual(h.countdownEl.textContent, '0:05');

  h.clock.advance(1000);
  assert.strictEqual(h.countdownEl.textContent, '0:04');

  h.clock.advance(4000);
  await flush();
  assert.strictEqual(h.instance.getState(), 'expired');
  assert.strictEqual(h.root.hidden, false);
  assert.strictEqual(h.warningBody.hidden, true);
  assert.strictEqual(h.expiredBody.hidden, false);
  assert.strictEqual(h.continueBtn.disabled, true);
  assert.strictEqual(h.continueCalls().length, 0);
});

test('browser wall-clock changes do not corrupt the countdown', async () => {
  const realDateNow = Date.now;
  try {
    const h = makeHarness({ remainingMs: 5000, usePerformance: true });
    await flush();
    assert.strictEqual(h.countdownEl.textContent, '0:05');

    Date.now = () => 0; // wall clock jumps backwards
    h.clock.advance(1000);
    assert.strictEqual(h.countdownEl.textContent, '0:04');

    Date.now = () => 9999999999999; // wall clock jumps forwards
    h.clock.advance(1000);
    assert.strictEqual(h.countdownEl.textContent, '0:03');
    assert.strictEqual(h.instance.getState(), 'warning');
  } finally {
    Date.now = realDateNow;
  }
});

test('background-tab throttling reconciles and avoids a false countdown', async () => {
  const h = makeHarness({
    remainingMs: 500000,
    statusResponse(url, init, clock) {
      const serverNow = 1000000 + clock.now();
      return response(200, {
        server_time: serverNow,
        expires_at: serverNow + 900000,
        warning_seconds: 120,
      });
    },
  });
  // Simulate a sleeping/throttled tab: time advances without timers firing.
  h.clock.setNow(450000);
  h.doc.hidden = false;
  h.docTarget.dispatch('visibilitychange');
  await flush();
  assert.strictEqual(h.statusCalls().length, 1);
  assert.strictEqual(h.instance.getState(), 'hidden');
  assert.strictEqual(h.root.hidden, true);
});

// ── Continue Session ────────────────────────────────────────────────────────

test('Continue sends exactly one explicit POST and updates the deadline', async () => {
  const bc = makeBroadcastChannelFactory();
  const h = makeHarness({
    remainingMs: 5000,
    broadcastChannelFactory: bc,
  });
  await flush();
  assert.strictEqual(h.instance.getState(), 'warning');

  h.continueBtn.click();
  await flush();
  const calls = h.continueCalls();
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].init.method, 'POST');
  assert.strictEqual(calls[0].init.credentials, 'same-origin');
  assert.strictEqual(calls[0].init.headers['X-CSRFToken'], 'test-csrf');
  assert.strictEqual(calls[0].init.headers['Content-Type'], 'application/json');
  assert.strictEqual(calls[0].init.body, '{}');

  assert.strictEqual(h.instance.getState(), 'hidden');
  assert.strictEqual(h.root.hidden, true);
  assert.strictEqual(h.toasts.length, 1);
  assert.strictEqual(h.toasts[0].type, 'success');
  assert.ok(h.instance.getDeadlineMono() > 1700000);

  const messages = bc.channels[0].posted;
  assert.strictEqual(messages.length, 1);
  assert.deepStrictEqual(
    Object.keys(messages[0]).sort(),
    ['expires_at', 'server_time', 'type'],
  );
  assert.strictEqual(messages[0].type, 'continued');
});

test('double-click protection sends only one continuation POST', async () => {
  let resolveContinue;
  const h = makeHarness({
    remainingMs: 5000,
    fetch(url, init) {
      h.fetchCalls.push({ url, init });
      if (url.indexOf('/customers/session/status/') !== -1) {
        return Promise.resolve(response(200, {
          server_time: 1000000,
          expires_at: 1005000,
          warning_seconds: 120,
        }));
      }
      return new Promise((resolve) => { resolveContinue = resolve; });
    },
  });
  await flush();
  h.continueBtn.click();
  h.continueBtn.dispatch('click'); // even a forced duplicate event is ignored
  await flush();
  assert.strictEqual(h.continueCalls().length, 1);

  resolveContinue(response(200, {
    server_time: 1001000,
    expires_at: 2801000,
    warning_seconds: 120,
  }));
  await flush();
  assert.strictEqual(h.instance.getState(), 'hidden');
});

test('Continue 401 displays the expired state', async () => {
  const h = makeHarness({
    remainingMs: 5000,
    fetch(url, init) {
      h.fetchCalls.push({ url, init });
      if (url.indexOf('/customers/session/status/') !== -1) {
        return Promise.resolve(response(200, {
          server_time: 1000000,
          expires_at: 1005000,
          warning_seconds: 120,
        }));
      }
      return Promise.resolve(response(401, {
        error: 'session_expired',
        message: 'Your session expired.',
      }));
    },
  });
  await flush();
  h.continueBtn.click();
  await flush();
  assert.strictEqual(h.instance.getState(), 'expired');
  assert.strictEqual(h.warningBody.hidden, true);
  assert.strictEqual(h.expiredBody.hidden, false);
  assert.strictEqual(h.continueBtn.disabled, true);
  assert.strictEqual(h.toasts.length, 0);
});

test('network failure on Continue does not claim success', async () => {
  const h = makeHarness({
    remainingMs: 5000,
    fetch(url, init) {
      h.fetchCalls.push({ url, init });
      if (url.indexOf('/customers/session/status/') !== -1) {
        return Promise.resolve(response(200, {
          server_time: 1000000,
          expires_at: 1005000,
          warning_seconds: 120,
        }));
      }
      return Promise.reject(new Error('offline'));
    },
  });
  await flush();
  const deadlineBefore = h.instance.getDeadlineMono();
  h.continueBtn.click();
  await flush();
  assert.strictEqual(h.instance.getState(), 'warning');
  assert.strictEqual(h.root.hidden, false);
  assert.strictEqual(h.continueBtn.disabled, false);
  assert.match(h.errorEl.textContent, /Network error/i);
  assert.strictEqual(h.errorEl.hidden, false);
  assert.strictEqual(h.instance.getDeadlineMono(), deadlineBefore);
  assert.strictEqual(h.toasts.length, 0);
});

// ── Multiple tabs ───────────────────────────────────────────────────────────

test('multiple-tab events contain no secrets and synchronize state', async () => {
  const bc = makeBroadcastChannelFactory();
  const tabA = makeHarness({
    remainingMs: 5000,
    broadcastChannelFactory: bc,
  });
  const tabB = makeHarness({
    remainingMs: 5000,
    broadcastChannelFactory: bc,
  });
  await flush();
  assert.strictEqual(bc.channels.length, 2);

  tabA.continueBtn.click();
  await flush();
  assert.strictEqual(tabB.instance.getState(), 'hidden');
  assert.ok(tabB.instance.getDeadlineMono() > 1700000);

  // Expired and logout messages also stay non-secret.
  tabA.instance.showExpired(true);
  assert.strictEqual(tabB.instance.getState(), 'expired');
  tabA.logoutLink.click();
  await flush();
  assert.strictEqual(tabB.instance.getState(), 'stopped');
  assert.strictEqual(tabB.root.hidden, true);

  const allMessages = bc.channels.flatMap((channel) => channel.posted);
  assert.ok(allMessages.length >= 3);
  const serialized = JSON.stringify(allMessages);
  assert.ok(!/session_id|session_key|csrftoken|password|token/i.test(serialized));
  allMessages.forEach((message) => {
    if (message.type === 'continued') {
      assert.deepStrictEqual(
        Object.keys(message).sort(),
        ['expires_at', 'server_time', 'type'],
      );
    } else {
      assert.ok(Object.keys(message).every((key) =>
        key === 'type' || key === 'server_time'));
    }
  });
});

test('stale multi-tab events cannot overwrite a newer confirmed deadline', async () => {
  const bc = makeBroadcastChannelFactory();
  const h = makeHarness({
    remainingMs: 5000,
    broadcastChannelFactory: bc,
    statusResponse: response(200, {
      server_time: 1002000,
      expires_at: 1802000,
      warning_seconds: 120,
    }),
  });
  await flush();
  assert.strictEqual(h.instance.getState(), 'hidden');
  const confirmed = h.instance.getDeadlineMono();

  const channel = bc.channels[0];
  channel.deliver({
    type: 'continued',
    server_time: 1001000,
    expires_at: 1100000,
  });
  assert.strictEqual(h.instance.getDeadlineMono(), confirmed);
  assert.strictEqual(h.instance.getState(), 'hidden');

  channel.deliver({
    type: 'continued',
    server_time: 1002000,
    expires_at: 1700000,
  });
  assert.strictEqual(h.instance.getDeadlineMono(), confirmed);

  channel.deliver({ type: 'expired', server_time: 1001000 });
  assert.strictEqual(h.instance.getState(), 'hidden');

  channel.deliver({
    type: 'continued',
    server_time: 1003000,
    expires_at: 1903000,
  });
  assert.ok(h.instance.getDeadlineMono() > confirmed);
  assert.strictEqual(h.instance.getState(), 'hidden');
});

test('localStorage fallback delivers non-secret events when BroadcastChannel is absent', async () => {
  const writes = [];
  const storage = {
    setItem(key, value) { writes.push({ key, value }); },
    removeItem() {},
  };
  const h = makeHarness({ remainingMs: 5000, storage });
  await flush();
  h.continueBtn.click();
  await flush();
  assert.strictEqual(writes.length, 1);
  assert.strictEqual(writes[0].key, 'kdm_customer_session_event');
  const message = JSON.parse(writes[0].value);
  assert.deepStrictEqual(
    Object.keys(message).sort(),
    ['expires_at', 'server_time', 'type'],
  );
});

test('missing optional browser APIs do not break initialization', async () => {
  const realFetch = global.fetch;
  try {
    global.fetch = undefined;
    const h = makeHarness({
      remainingMs: 5000,
      storage: null,
      noFetch: true,
    });
    await flush();
    assert.ok(h.instance);
    assert.strictEqual(h.instance.getState(), 'hidden');
    assert.strictEqual(h.root.hidden, true);
  } finally {
    global.fetch = realFetch;
  }
});

// ── Staff warning reuse ─────────────────────────────────────────────────────

const STAFF_STATUS_URL = '/accounts/session/status/';
const STAFF_CONTINUE_URL = '/accounts/session/continue/';
const STAFF_OPTIONS = {
  statusUrl: STAFF_STATUS_URL,
  continueUrl: STAFF_CONTINUE_URL,
  syncChannel: 'kdm-staff-session',
  syncStorageKey: 'kdm_staff_session_event',
};

test('staff warning uses staff endpoints and appears at the threshold', async () => {
  const h = makeHarness({ remainingMs: 200000, ...STAFF_OPTIONS });
  h.clock.advance(79999);
  await flush();
  assert.strictEqual(h.instance.getState(), 'hidden');
  assert.strictEqual(h.root.hidden, true);
  assert.strictEqual(h.statusCalls().length, 0);

  h.clock.advance(1);
  await flush();
  assert.strictEqual(h.statusCalls().length, 1);
  assert.strictEqual(h.statusCalls()[0].url, STAFF_STATUS_URL);
  assert.strictEqual(h.statusCalls()[0].init.method, 'GET');
  assert.strictEqual(h.statusCalls()[0].init.headers['X-KDM-Poll'], '1');
  assert.strictEqual(h.instance.getState(), 'warning');
  assert.strictEqual(h.root.hidden, false);
  assert.strictEqual(h.countdownEl.textContent, '2:00');

  h.clock.advance(1000);
  assert.strictEqual(h.countdownEl.textContent, '1:59');
});

test('staff Continue Session posts to the staff endpoint and hides warning', async () => {
  const h = makeHarness({ remainingMs: 5000, ...STAFF_OPTIONS });
  await flush();
  assert.strictEqual(h.instance.getState(), 'warning');

  h.continueBtn.click();
  await flush();
  const calls = h.continueCalls();
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].url, STAFF_CONTINUE_URL);
  assert.strictEqual(calls[0].init.method, 'POST');
  assert.strictEqual(calls[0].init.headers['X-CSRFToken'], 'test-csrf');
  assert.strictEqual(h.instance.getState(), 'hidden');
  assert.strictEqual(h.root.hidden, true);
  assert.strictEqual(h.toasts.length, 1);
  assert.strictEqual(h.toasts[0].type, 'success');
});

test('staff countdown reaches expired state without calling Continue', async () => {
  const h = makeHarness({ remainingMs: 5000, ...STAFF_OPTIONS });
  await flush();
  assert.strictEqual(h.instance.getState(), 'warning');

  h.clock.advance(5000);
  await flush();
  assert.strictEqual(h.instance.getState(), 'expired');
  assert.strictEqual(h.root.hidden, false);
  assert.strictEqual(h.warningBody.hidden, true);
  assert.strictEqual(h.expiredBody.hidden, false);
  assert.strictEqual(h.continueCalls().length, 0);
});

test('MFA 403 on status follows a safe same-origin redirect', async () => {
  const assigned = [];
  const location = { assign(url) { assigned.push(url); } };
  const redirect = '/accounts/mfa/challenge/?next=%2Fdashboard%2F';
  const h = makeHarness({
    remainingMs: 5000,
    ...STAFF_OPTIONS,
    location,
    statusResponse: response(403, {
      error: 'mfa_required',
      message: 'Two-factor verification is required.',
      redirect,
    }),
  });
  await flush();
  assert.deepStrictEqual(assigned, [redirect]);
  assert.strictEqual(h.instance.getState(), 'stopped');
});

test('MFA 403 on Continue follows a safe same-origin redirect', async () => {
  const assigned = [];
  const location = { assign(url) { assigned.push(url); } };
  const redirect = '/accounts/mfa/setup/?next=%2Fdashboard%2F';
  const h = makeHarness({
    remainingMs: 5000,
    ...STAFF_OPTIONS,
    location,
    fetch(url, init) {
      h.fetchCalls.push({ url, init });
      if (url.indexOf(STAFF_STATUS_URL) !== -1) {
        return Promise.resolve(response(200, {
          server_time: 1000000,
          expires_at: 1005000,
          warning_seconds: 120,
        }));
      }
      return Promise.resolve(response(403, {
        error: 'mfa_setup_required',
        message: 'Two-factor authentication setup is required.',
        redirect,
      }));
    },
  });
  await flush();
  h.continueBtn.click();
  await flush();
  assert.deepStrictEqual(assigned, [redirect]);
  assert.strictEqual(h.instance.getState(), 'stopped');
});

test('MFA 403 with external or protocol-relative redirect is rejected', async () => {
  const badRedirects = [
    'https://evil.example/steal',
    'http://evil.example/steal',
    '//evil.example/steal',
    '/\\evil.example/steal',
    '\\evil.example/steal',
    'javascript:alert(1)',
    '',
    '/\t/evil.example',
    '/\n/evil.example',
    '/\r/evil.example',
    '/\x00/evil.example',
    '/\x1f/evil.example',
    '/\x7f/evil.example',
    ' /accounts/mfa/challenge/',
    '/accounts/mfa/challenge/ /extra',
    '/accounts/mfa/challenge/\tnext=/dashboard/',
  ];
  for (const redirect of badRedirects) {
    const assigned = [];
    const location = { assign(url) { assigned.push(url); } };
    const h = makeHarness({
      remainingMs: 5000,
      ...STAFF_OPTIONS,
      location,
      statusResponse: response(403, {
        error: 'mfa_required',
        message: 'Two-factor verification is required.',
        redirect,
      }),
    });
    await flush();
    assert.deepStrictEqual(assigned, [], `rejected ${redirect}`);
  }
});

test('403 without MFA error code does not trigger navigation', async () => {
  const assigned = [];
  const location = { assign(url) { assigned.push(url); } };
  const statusH = makeHarness({
    remainingMs: 5000,
    ...STAFF_OPTIONS,
    location,
    statusResponse: response(403, {
      error: 'forbidden',
      message: 'Staff privileges are required.',
      redirect: '/accounts/mfa/challenge/?next=%2Fdashboard%2F',
    }),
  });
  await flush();
  assert.deepStrictEqual(assigned, []);
  assert.notStrictEqual(statusH.instance.getState(), 'stopped');

  const continueH = makeHarness({
    remainingMs: 5000,
    ...STAFF_OPTIONS,
    location,
    fetch(url, init) {
      continueH.fetchCalls.push({ url, init });
      if (url.indexOf(STAFF_STATUS_URL) !== -1) {
        return Promise.resolve(response(200, {
          server_time: 1000000,
          expires_at: 1005000,
          warning_seconds: 120,
        }));
      }
      return Promise.resolve(response(403, {
        error: 'forbidden',
        message: 'Staff privileges are required.',
        redirect: '/accounts/mfa/challenge/?next=%2Fdashboard%2F',
      }));
    },
  });
  await flush();
  continueH.continueBtn.click();
  await flush();
  assert.deepStrictEqual(assigned, []);
  assert.strictEqual(continueH.instance.getState(), 'warning');
  assert.match(continueH.errorEl.textContent, /cannot continue this session/i);
});

test('staff cross-tab continuation syncs only staff tabs', async () => {
  const bc = makeBroadcastChannelFactory();
  const staffA = makeHarness({
    remainingMs: 5000,
    ...STAFF_OPTIONS,
    broadcastChannelFactory: bc,
  });
  const staffB = makeHarness({
    remainingMs: 5000,
    ...STAFF_OPTIONS,
    broadcastChannelFactory: bc,
  });
  const customer = makeHarness({
    remainingMs: 5000,
    broadcastChannelFactory: bc,
  });
  await flush();
  assert.strictEqual(bc.channels.length, 3);
  assert.strictEqual(bc.channels.filter(
    (channel) => channel.name === 'kdm-staff-session',
  ).length, 2);

  staffA.continueBtn.click();
  await flush();
  assert.strictEqual(staffB.instance.getState(), 'hidden');
  assert.strictEqual(customer.instance.getState(), 'warning');
});

test('staff storage fallback uses the staff sync key', async () => {
  const writes = [];
  const storage = {
    setItem(key, value) { writes.push({ key, value }); },
    removeItem() {},
  };
  const h = makeHarness({ remainingMs: 5000, ...STAFF_OPTIONS, storage });
  await flush();
  h.continueBtn.click();
  await flush();
  assert.strictEqual(writes.length, 1);
  assert.strictEqual(writes[0].key, 'kdm_staff_session_event');
});

test('staff expired state cannot be overridden by stale broadcasts', async () => {
  const bc = makeBroadcastChannelFactory();
  const h = makeHarness({
    remainingMs: 5000,
    ...STAFF_OPTIONS,
    broadcastChannelFactory: bc,
  });
  await flush();
  h.instance.showExpired(true);
  assert.strictEqual(h.instance.getState(), 'expired');
  bc.channels[0].deliver({
    type: 'continued',
    server_time: 9999999,
    expires_at: 9999999999,
  });
  assert.strictEqual(h.instance.getState(), 'expired');
  assert.strictEqual(h.expiredBody.hidden, false);
});
