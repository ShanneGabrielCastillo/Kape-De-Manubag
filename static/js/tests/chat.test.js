/**
 * Phase 5 chat polling client tests.
 *
 * Drives static/js/chat_polling.js inside a node:vm context with a minimal
 * fake DOM and a fake KDMPoll. Covers cadence, cursor purposes, plain-text
 * rendering, immediate refresh after send, auth expiry, and staff inbox
 * insertion of newly created conversations.
 *
 * Run with: node --test static/js/tests/chat.test.js
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'chat_polling.js'), 'utf8',
);

function flush(times = 8) {
  let p = Promise.resolve();
  for (let i = 0; i < times; i += 1) {
    p = p.then(() => new Promise((resolve) => setImmediate(resolve)));
  }
  return p;
}

function matchesPart(el, part) {
  part = String(part).trim();
  if (part === 'button[type="submit"]') {
    return el.tagName === 'BUTTON' && el.getAttribute('type') === 'submit';
  }
  const match = part.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
  if (!match) return false;
  const name = match[1];
  if (match[2] === undefined) return el.getAttribute(name) !== null;
  return el.getAttribute(name) === match[2];
}

function collectDescendants(root, out) {
  (root.children || []).forEach((child) => {
    out.push(child);
    collectDescendants(child, out);
  });
  return out;
}

function findDesc(root, selector) {
  const parts = String(selector).trim().split(/\s+/);
  if (parts.length === 1) {
    return collectDescendants(root, []).filter(
      (child) => matchesPart(child, parts[0]),
    );
  }
  const first = collectDescendants(root, []).filter(
    (child) => matchesPart(child, parts[0]),
  );
  const lastPart = parts.slice(1).join(' ');
  const results = [];
  first.forEach((base) => {
    collectDescendants(base, []).forEach((child) => {
      if (matchesPart(child, lastPart) && !results.includes(child)) {
        results.push(child);
      }
    });
  });
  return results;
}

function makeElement(doc, tagName) {
  const attrs = {};
  const listeners = {};
  return {
    tagName: (tagName || 'DIV').toUpperCase(),
    ownerDocument: doc,
    children: [],
    style: {},
    className: '',
    textContent: '',
    value: '',
    hidden: false,
    disabled: false,
    parentNode: null,
    setAttribute(name, value) { attrs[name] = String(value); },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null;
    },
    appendChild(child) {
      if (child.parentNode && child.parentNode.children) {
        const index = child.parentNode.children.indexOf(child);
        if (index !== -1) child.parentNode.children.splice(index, 1);
      }
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    dispatch(type, event) {
      (listeners[type] || []).forEach((fn) => fn(event || {}));
    },
    querySelector(selector) { return findDesc(this, selector)[0] || null; },
    querySelectorAll(selector) { return findDesc(this, selector); },
  };
}

function loadChat() {
  const doc = {
    readyState: 'complete',
    cookie: 'csrftoken=test-token',
    createElement(tag) { return makeElement(doc, tag); },
    querySelector(selector) { return findDesc(doc.documentElement, selector)[0] || null; },
    querySelectorAll(selector) { return findDesc(doc.documentElement, selector); },
    addEventListener() {},
  };
  doc.documentElement = makeElement(doc, 'HTML');

  const sandbox = {
    console,
    Set,
    Promise,
    encodeURIComponent,
    decodeURIComponent,
    setTimeout: () => 1,
    clearTimeout: () => {},
    document: doc,
    fetch() { throw new Error('fetch should be injected'); },
  };
  vm.createContext(sandbox);
  vm.runInContext('globalThis.window = globalThis;', sandbox);
  vm.runInContext(SOURCE, sandbox, { filename: 'chat_polling.js' });
  return sandbox;
}

function makeChatHarness(options = {}) {
  const sandbox = loadChat();
  const doc = sandbox.document;
  const root = makeElement(doc, 'div');
  const list = makeElement(doc, 'div');
  const empty = makeElement(doc, 'div');
  const form = makeElement(doc, 'form');
  const textarea = makeElement(doc, 'textarea');
  const errorEl = makeElement(doc, 'p');
  const unreadEl = makeElement(doc, 'span');
  const statusEl = makeElement(doc, 'span');
  const closedBanner = makeElement(doc, 'div');
  const statusActionBtn = makeElement(doc, 'button');
  const statusFeedbackEl = makeElement(doc, 'p');
  const submitBtn = makeElement(doc, 'button');
  submitBtn.setAttribute('type', 'submit');

  list.setAttribute('data-chat-messages', '');
  empty.setAttribute('data-chat-empty', '');
  form.setAttribute('data-chat-form', '');
  textarea.setAttribute('data-chat-input', '');
  errorEl.setAttribute('data-chat-error', '');
  errorEl.hidden = true;
  unreadEl.setAttribute('data-chat-unread', '');
  unreadEl.hidden = true;
  statusEl.setAttribute('data-chat-status', '');
  closedBanner.setAttribute('data-chat-closed-banner', '');
  closedBanner.hidden = true;
  closedBanner.style.display = 'none';
  statusActionBtn.setAttribute('data-chat-status-action', '');
  statusFeedbackEl.setAttribute('data-chat-status-feedback', '');
  statusFeedbackEl.hidden = true;
  form.appendChild(textarea);
  form.appendChild(submitBtn);
  form.appendChild(errorEl);
  root.appendChild(list);
  root.appendChild(empty);
  root.appendChild(unreadEl);
  root.appendChild(statusEl);
  root.appendChild(closedBanner);
  root.appendChild(statusActionBtn);
  root.appendChild(statusFeedbackEl);
  root.appendChild(form);

  root.setAttribute('data-chat-view', options.view || 'customer');
  root.setAttribute('data-api-url', '/customers/messages/api/');
  root.setAttribute('data-send-url', '/customers/messages/send/');
  root.setAttribute('data-read-url', '/customers/messages/read/');
  root.setAttribute('data-close-url', '/messages/manage/1/close/');
  root.setAttribute('data-reopen-url', '/messages/manage/1/reopen/');
  root.setAttribute('data-poll-cursor', options.pollCursor || '');
  root.setAttribute('data-read-cursor', options.readCursor || '');
  root.setAttribute('data-status-version', String(options.statusVersion || 0));
  root.setAttribute('data-chat-is-closed', options.closed ? '1' : '0');
  if (options.customerName) {
    root.setAttribute('data-customer-name', options.customerName);
  }

  const pollers = [];
  sandbox.KDMPoll = {
    create(pollerOptions) {
      pollers.push(pollerOptions);
      return {
        started: false,
        runNowCalls: 0,
        busy: false,
        start() { this.started = true; },
        stop() { this.started = false; },
        runNow() { this.runNowCalls += 1; },
        isBusy() { return this.busy; },
      };
    },
  };

  const fetchCalls = [];
  let sendResponse = {
    ok: true,
    status: 200,
    json: async () => ({
      success: true,
      message: {
        id: 99,
        sender_role: options.view === 'staff' ? 'cashier' : 'customer',
        body: 'Sent body',
        created_at_display: 'just now',
      },
      cursor: 'new-cursor',
      unread_count: 0,
    }),
  };
  const readResponse = {
    ok: true,
    status: 200,
    json: async () => ({ success: true, unread_count: 0 }),
  };
  const fetchFn = async (url, init) => {
    fetchCalls.push({ url, init });
    if (String(url).indexOf('/read/') !== -1) return readResponse;
    return sendResponse;
  };

  const controller = sandbox.KDMChat.createChat(root, {
    poll: sandbox.KDMPoll,
    fetch: fetchFn,
    document: doc,
    setTimeout: () => 1,
  });

  return {
    sandbox, doc, root, list, empty, form, textarea, errorEl,
    unreadEl, statusEl, closedBanner, statusActionBtn, statusFeedbackEl,
    submitBtn, pollers, fetchCalls, controller,
    setSendResponse(value) { sendResponse = value; },
  };
}

function makeInboxFixtureRow(doc, row) {
  const link = doc.createElement('a');
  link.setAttribute('href', row.url || '');
  link.setAttribute('data-conversation-id', String(row.id));
  if (typeof row.status_version === 'number' && !isNaN(row.status_version)) {
    link.setAttribute('data-status-version', String(row.status_version));
  }
  link.className = 'msg-inbox-row';
  const top = doc.createElement('div');
  const identity = doc.createElement('div');
  identity.className = 'msg-inbox-identity';
  const name = doc.createElement('span');
  name.setAttribute('data-conversation-name', '');
  name.textContent = row.display_name || '';
  identity.appendChild(name);
  const status = doc.createElement('span');
  status.setAttribute('data-conversation-status', '');
  status.textContent = row.is_closed ? 'Closed' : 'Open';
  identity.appendChild(status);
  top.appendChild(identity);
  const unread = doc.createElement('span');
  unread.setAttribute('data-unread-count', '');
  unread.textContent = row.unread_count ? String(row.unread_count) : '';
  unread.hidden = !row.unread_count;
  top.appendChild(unread);
  const preview = doc.createElement('p');
  preview.setAttribute('data-preview', '');
  preview.textContent = row.preview || '';
  const time = doc.createElement('span');
  time.setAttribute('data-last-activity', '');
  time.textContent = row.last_activity_display || '';
  link.appendChild(top);
  link.appendChild(preview);
  link.appendChild(time);
  return link;
}

function makeInboxHarness(initialRows, { emptyInitial = false } = {}) {
  const sandbox = loadChat();
  const doc = sandbox.document;
  const badge = makeElement(doc, 'span');
  badge.setAttribute('data-messages-badge', '');
  badge.setAttribute('data-unread-url', '/messages/manage/api/unread/');
  const badgeLink = makeElement(doc, 'a');
  badgeLink.appendChild(badge);
  doc.documentElement.appendChild(badgeLink);

  const list = makeElement(doc, 'div');
  list.setAttribute('data-inbox-list', '');
  list.hidden = emptyInitial;
  const empty = makeElement(doc, 'div');
  empty.setAttribute('data-inbox-empty', '');
  empty.hidden = !emptyInitial;
  doc.documentElement.appendChild(list);
  doc.documentElement.appendChild(empty);

  (initialRows || []).forEach((row) => {
    list.appendChild(makeInboxFixtureRow(doc, row));
  });

  const pollers = [];
  sandbox.KDMPoll = {
    create(options) {
      pollers.push(options);
      return { start() {}, stop() {}, runNow() {} };
    },
  };
  sandbox.KDMChat.initBadge(badge, {
    poll: sandbox.KDMPoll,
    document: doc,
  });

  return {
    sandbox, doc, badge, badgeLink, list, empty, pollers,
    push(data) { pollers[0].onData(data); },
    row(id) {
      return doc.querySelector('[data-conversation-id="' + id + '"]');
    },
  };
}

// ── Chat ────────────────────────────────────────────────────────────────────

test('chat: overview poller runs every 5 seconds and pauses when hidden', () => {
  const h = makeChatHarness();
  const options = h.pollers[0];
  assert.strictEqual(options.interval, 5000);
  assert.strictEqual(options.hiddenInterval, undefined);
  assert.strictEqual(h.controller.poller.started, true);
});

test('chat: badge poller runs every 30 seconds and pauses when hidden', () => {
  const h = makeInboxHarness([]);
  assert.strictEqual(h.pollers[0].interval, 30000);
  assert.strictEqual(h.pollers[0].hiddenInterval, undefined);
});

test('chat: messages render as plain text and duplicate ids are ignored', () => {
  const h = makeChatHarness();
  const message = {
    id: 1,
    sender_role: 'cashier',
    body: '<script>alert("xss")</script>',
    created_at_display: '10:00 AM',
  };
  h.controller.handleData({ messages: [message, { ...message }], cursor: null });
  assert.strictEqual(h.list.children.length, 1);
  const article = h.list.children[0];
  const body = article.children.find((child) => child.className === 'chat-msg-body');
  const label = article.children.find((child) => child.className === 'chat-msg-label');
  assert.strictEqual(body.textContent, '<script>alert("xss")</script>');
  assert.strictEqual(label.textContent, 'Kape De Manubag Staff');

  h.controller.handleData({ messages: [message], cursor: null });
  assert.strictEqual(h.list.children.length, 1, 'duplicate message is ignored');
  assert.strictEqual(h.empty.hidden, true);
});

test('chat: poll URL advances with the delivered poll cursor', () => {
  const h = makeChatHarness();
  h.controller.handleData({
    messages: [{
      id: 5, sender_role: 'customer', body: 'hello', created_at_display: 'now',
    }],
    cursor: 'poll-token',
  });
  const url = h.pollers[0].url();
  assert.strictEqual(url, '/customers/messages/api/?after=poll-token');
  assert.strictEqual(h.controller.getLastCursor(), 'poll-token');
});

test('chat: read_cursor triggers read acknowledgement, poll cursor does not poll-read', async () => {
  const h = makeChatHarness();
  h.controller.handleData({
    messages: [{
      id: 5, sender_role: 'cashier', body: 'Delivered', created_at_display: 'now',
    }],
    cursor: 'poll-token',
    read_cursor: 'read-token',
  });
  await flush();
  const readCall = h.fetchCalls.find(
    (call) => String(call.url).indexOf('/read/') !== -1,
  );
  assert.ok(readCall, 'read endpoint was called');
  assert.deepStrictEqual(JSON.parse(readCall.init.body), { cursor: 'read-token' });
  assert.strictEqual(h.controller.getLastCursor(), 'poll-token');
  assert.strictEqual(h.fetchCalls.length, 1);
});

test('chat: initial read cursor is acknowledged on page load', async () => {
  const h = makeChatHarness({ readCursor: 'page-read-token' });
  await flush();
  const readCall = h.fetchCalls.find(
    (call) => String(call.url).indexOf('/read/') !== -1,
  );
  assert.ok(readCall);
  assert.deepStrictEqual(JSON.parse(readCall.init.body), { cursor: 'page-read-token' });
});

test('chat: successful send clears input and refreshes immediately', async () => {
  const h = makeChatHarness();
  h.textarea.value = '  Hello team  ';
  h.form.dispatch('submit', { preventDefault() {} });
  await flush();

  assert.strictEqual(h.fetchCalls.length, 1, 'one send POST');
  const postCall = h.fetchCalls.find((call) => call.init.method === 'POST');
  assert.ok(postCall);
  assert.strictEqual(postCall.url, '/customers/messages/send/');
  assert.strictEqual(postCall.init.headers['X-CSRFToken'], 'test-token');
  assert.deepStrictEqual(JSON.parse(postCall.init.body), { body: 'Hello team' });
  assert.strictEqual(h.textarea.value, '');
  assert.strictEqual(h.controller.poller.runNowCalls, 1);
  assert.strictEqual(h.list.children.length, 1);
  assert.strictEqual(h.empty.hidden, true);
});

test('chat: validation errors keep the typed message', async () => {
  const h = makeChatHarness();
  h.textarea.value = '   ';
  h.form.dispatch('submit', { preventDefault() {} });
  await flush();
  assert.strictEqual(h.errorEl.textContent, 'Message cannot be empty.');
  assert.strictEqual(h.textarea.value, '   ');
  assert.strictEqual(h.fetchCalls.length, 0);
});

test('chat: auth expiry shows a message and disables the form', () => {
  const h = makeChatHarness();
  h.pollers[0].onAuthExpired();
  assert.strictEqual(
    h.errorEl.textContent,
    'Your session has ended. Sign in again to continue.',
  );
  assert.strictEqual(h.textarea.disabled, true);
  assert.strictEqual(h.submitBtn.disabled, true);
});

test('chat: customer auth expiry notifies session warning UI', () => {
  const h = makeChatHarness({ view: 'customer' });
  let notified = 0;
  h.sandbox.KDMCustomerSessionWarning = {
    notifyExpired() { notified += 1; },
  };
  h.pollers[0].onAuthExpired();
  assert.strictEqual(notified, 1);
  assert.strictEqual(
    h.errorEl.textContent,
    'Your session has ended. Sign in again to continue.',
  );
  assert.strictEqual(h.textarea.disabled, true);
  assert.strictEqual(h.submitBtn.disabled, true);
});

test('chat: staff auth expiry does not notify customer warning UI', () => {
  const h = makeChatHarness({ view: 'staff' });
  let notified = 0;
  h.sandbox.KDMCustomerSessionWarning = {
    notifyExpired() { notified += 1; },
  };
  h.pollers[0].onAuthExpired();
  assert.strictEqual(notified, 0);
  assert.strictEqual(
    h.errorEl.textContent,
    'Your session has ended. Sign in again to continue.',
  );
  assert.strictEqual(h.textarea.disabled, true);
});

test('chat: customer send 401 notifies warning UI and keeps composer disabled', async () => {
  const h = makeChatHarness({ view: 'customer' });
  let notified = 0;
  h.sandbox.KDMCustomerSessionWarning = {
    notifyExpired() { notified += 1; },
  };
  h.setSendResponse({
    ok: false,
    status: 401,
    json: async () => ({
      error: 'auth_required',
      message: 'Your session has ended. Sign in again to continue.',
    }),
  });
  h.textarea.value = 'Hello';
  h.form.dispatch('submit', { preventDefault() {} });
  await flush();
  assert.strictEqual(notified, 1);
  assert.strictEqual(
    h.errorEl.textContent,
    'Your session has ended. Sign in again to continue.',
  );
  assert.strictEqual(h.textarea.disabled, true);
  assert.strictEqual(h.submitBtn.disabled, true);
});

test('chat: staff view labels customer messages with the customer name', () => {
  const h = makeChatHarness({ view: 'staff' });
  assert.strictEqual(h.sandbox.KDMChat.roleLabel('customer', 'staff', 'Maria Santos'), 'Maria Santos');
  assert.strictEqual(h.sandbox.KDMChat.roleLabel('admin', 'staff', 'Maria Santos'), 'Admin');
  assert.strictEqual(h.sandbox.KDMChat.roleLabel('cashier', 'customer', 'Maria'), 'Kape De Manubag Staff');
  assert.strictEqual(h.sandbox.KDMChat.roleLabel('customer', 'customer', 'Maria'), 'You');
});

// ── Staff inbox insertion ────────────────────────────────────────────────────

test('inbox: new conversation is inserted and empty state is removed', () => {
  const h = makeInboxHarness([], { emptyInitial: true });
  h.push({
    unread_total: 2,
    conversations: [{
      id: 5,
      display_name: 'Maria Santos',
      url: '/messages/manage/5/',
      unread_count: 2,
      preview: 'Hello cashier',
      last_activity_display: 'Jan 1, 10:00 AM',
    }],
  });
  assert.strictEqual(h.list.children.length, 1);
  const link = h.row(5);
  assert.ok(link);
  assert.strictEqual(link.getAttribute('href'), '/messages/manage/5/');
  assert.strictEqual(
    link.querySelector('[data-conversation-name]').textContent,
    'Maria Santos',
  );
  assert.strictEqual(
    link.querySelector('[data-unread-count]').textContent, '2',
  );
  assert.strictEqual(
    link.querySelector('[data-preview]').textContent, 'Hello cashier',
  );
  assert.strictEqual(
    link.querySelector('[data-last-activity]').textContent, 'Jan 1, 10:00 AM',
  );
  assert.strictEqual(h.list.hidden, false);
  assert.strictEqual(h.empty.hidden, true);
  assert.strictEqual(h.badge.textContent, '2');
});

test('inbox: repeated polling does not create duplicate rows', () => {
  const h = makeInboxHarness([]);
  const payload = {
    unread_total: 1,
    conversations: [{
      id: 5,
      display_name: 'Maria Santos',
      url: '/messages/manage/5/',
      unread_count: 1,
      preview: 'Hello',
      last_activity_display: 'now',
    }],
  };
  h.push(payload);
  h.push(payload);
  h.push(payload);
  assert.strictEqual(h.list.children.length, 1);
});

test('inbox: preview, unread, and last activity update for existing rows', () => {
  const h = makeInboxHarness([{
    id: 7,
    display_name: 'Juan',
    url: '/messages/manage/7/',
    unread_count: 2,
    preview: 'Old preview',
    last_activity_display: 'old time',
  }]);
  h.push({
    unread_total: 0,
    conversations: [{
      id: 7,
      display_name: 'Juan',
      url: '/messages/manage/7/',
      unread_count: 0,
      preview: 'New preview',
      last_activity_display: 'new time',
    }],
  });
  const row = h.row(7);
  assert.strictEqual(row.querySelector('[data-preview]').textContent, 'New preview');
  assert.strictEqual(row.querySelector('[data-last-activity]').textContent, 'new time');
  const unread = row.querySelector('[data-unread-count]');
  assert.strictEqual(unread.textContent, '');
  assert.strictEqual(unread.hidden, true);
  assert.strictEqual(h.badge.textContent, '0');
});

test('inbox: server ordering is preserved and new rows are sorted', () => {
  const h = makeInboxHarness([{
    id: 1,
    display_name: 'One',
    url: '/messages/manage/1/',
    unread_count: 0,
    preview: 'one',
    last_activity_display: 't1',
  }]);
  h.push({
    unread_total: 2,
    conversations: [
      {
        id: 3,
        display_name: 'Three',
        url: '/messages/manage/3/',
        unread_count: 1,
        preview: 'three',
        last_activity_display: 't3',
      },
      {
        id: 1,
        display_name: 'One',
        url: '/messages/manage/1/',
        unread_count: 0,
        preview: 'one',
        last_activity_display: 't1',
      },
      {
        id: 2,
        display_name: 'Two',
        url: '/messages/manage/2/',
        unread_count: 1,
        preview: 'two',
        last_activity_display: 't2',
      },
    ],
  });
  assert.deepStrictEqual(
    h.list.children.map((child) => child.getAttribute('data-conversation-id')),
    ['3', '1', '2'],
  );
});

// ── Read-acknowledgement guard ───────────────────────────────────────────────

test('chat: missing message-list element prevents read acknowledgement', async () => {
  // Build a root with no [data-chat-messages] child so that list is null.
  const sandbox = loadChat();
  const doc = sandbox.document;
  const root = makeElement(doc, 'div');
  root.setAttribute('data-chat-view', 'customer');
  root.setAttribute('data-api-url', '/customers/messages/api/');
  root.setAttribute('data-send-url', '/customers/messages/send/');
  root.setAttribute('data-read-url', '/customers/messages/read/');
  root.setAttribute('data-poll-cursor', '');
  root.setAttribute('data-read-cursor', '');

  const pollers = [];
  sandbox.KDMPoll = {
    create(opts) {
      pollers.push(opts);
      return { start() {}, stop() {}, runNow() {}, isBusy() { return false; } };
    },
  };
  const fetchCalls = [];
  const controller = sandbox.KDMChat.createChat(root, {
    poll: sandbox.KDMPoll,
    fetch: async (url, init) => {
      fetchCalls.push({ url, init });
      return { ok: true, status: 200, json: async () => ({ unread_count: 0 }) };
    },
    document: doc,
    setTimeout: () => 1,
  });

  controller.handleData({
    messages: [{ id: 10, sender_role: 'cashier', body: 'Hi', created_at_display: 'now' }],
    cursor: 'c1',
    read_cursor: 'r1',
  });
  await flush();

  const readCall = fetchCalls.find((c) => String(c.url).indexOf('/read/') !== -1);
  assert.strictEqual(readCall, undefined, 'read endpoint must NOT be called when list is missing');
});

test('chat: all-duplicate batch still triggers read acknowledgement', async () => {
  // All messages in the payload are already in the DOM.  Duplicates must not
  // block the acknowledgement.
  const h = makeChatHarness();

  // Pre-seed the DOM with message id 7 so it is a duplicate.
  const preExisting = h.doc.createElement('article');
  preExisting.setAttribute('data-message-id', '7');
  h.list.appendChild(preExisting);
  h.controller.seen.add('7');

  h.controller.handleData({
    messages: [{ id: 7, sender_role: 'cashier', body: 'Already there', created_at_display: 'now' }],
    cursor: 'c2',
    read_cursor: 'r2',
  });
  await flush();

  const readCall = h.fetchCalls.find((c) => String(c.url).indexOf('/read/') !== -1);
  assert.ok(readCall, 'read endpoint MUST be called for an all-duplicate batch');
  assert.deepStrictEqual(JSON.parse(readCall.init.body), { cursor: 'r2' });
});

test('chat: normal rendering triggers read acknowledgement', async () => {
  const h = makeChatHarness();
  h.controller.handleData({
    messages: [{ id: 20, sender_role: 'cashier', body: 'Hello', created_at_display: 'now' }],
    cursor: 'c3',
    read_cursor: 'r3',
  });
  await flush();

  const readCall = h.fetchCalls.find((c) => String(c.url).indexOf('/read/') !== -1);
  assert.ok(readCall, 'read endpoint MUST be called after successful render');
  assert.deepStrictEqual(JSON.parse(readCall.init.body), { cursor: 'r3' });
  assert.strictEqual(h.list.children.length, 1);
});

// Helper: build a minimal chat harness where list.appendChild throws once for
// a specific message id, then succeeds on subsequent calls.
function makeBrokenAppendHarness(throwOnId) {
  const sandbox = loadChat();
  const doc = sandbox.document;
  const root = makeElement(doc, 'div');
  const list = makeElement(doc, 'div');
  list.setAttribute('data-chat-messages', '');
  root.appendChild(list);
  root.setAttribute('data-chat-view', 'customer');
  root.setAttribute('data-api-url', '/customers/messages/api/');
  root.setAttribute('data-send-url', '/customers/messages/send/');
  root.setAttribute('data-read-url', '/customers/messages/read/');
  root.setAttribute('data-poll-cursor', '');
  root.setAttribute('data-read-cursor', '');

  // Intercept list.appendChild: throw once for the target id, succeed after.
  const realAppendChild = list.appendChild.bind(list);
  const thrownFor = new Set();
  list.appendChild = function (child) {
    const msgId = child && child.getAttribute ? child.getAttribute('data-message-id') : null;
    if (msgId === String(throwOnId) && !thrownFor.has(msgId)) {
      thrownFor.add(msgId);
      throw new Error('simulated DOM failure for id ' + msgId);
    }
    return realAppendChild(child);
  };

  const pollers = [];
  sandbox.KDMPoll = {
    create(opts) {
      pollers.push(opts);
      return { start() {}, stop() {}, runNow() {}, isBusy() { return false; } };
    },
  };
  const fetchCalls = [];
  const controller = sandbox.KDMChat.createChat(root, {
    poll: sandbox.KDMPoll,
    fetch: async (url, init) => {
      fetchCalls.push({ url, init });
      return { ok: true, status: 200, json: async () => ({ unread_count: 0 }) };
    },
    document: doc,
    setTimeout: () => 1,
  });

  return { sandbox, doc, root, list, pollers, fetchCalls, controller };
}

test('chat: appendChild throws → no read acknowledgement and id not added to seen', async () => {
  const h = makeBrokenAppendHarness(30);

  // handleData must not throw even though appendChild will throw internally.
  h.controller.handleData({
    messages: [{ id: 30, sender_role: 'cashier', body: 'Boom', created_at_display: 'now' }],
    cursor: 'c4',
    read_cursor: 'r4',
  });
  await flush();

  // The read endpoint must not be called because rendering failed.
  const readCall = h.fetchCalls.find((c) => String(c.url).indexOf('/read/') !== -1);
  assert.strictEqual(readCall, undefined, 'read endpoint must NOT be called when appendChild throws');

  // The id must NOT be in seen so the next poll can retry.
  assert.strictEqual(h.controller.seen.has('30'), false, 'id must not be poisoned in seen');

  // No partial element should be left in the list.
  assert.strictEqual(h.list.children.length, 0, 'list must remain empty after failed append');
});

test('chat: message retried after failed append renders and is acknowledged', async () => {
  const h = makeBrokenAppendHarness(30);
  const msg = { id: 30, sender_role: 'cashier', body: 'Retry me', created_at_display: 'now' };

  // First attempt — appendChild throws, nothing rendered, no acknowledgement.
  h.controller.handleData({ messages: [msg], cursor: 'c4a', read_cursor: 'r4a' });
  await flush();
  assert.strictEqual(h.list.children.length, 0, 'nothing rendered on first (failing) attempt');
  assert.strictEqual(
    h.fetchCalls.find((c) => String(c.url).indexOf('/read/') !== -1),
    undefined,
    'no acknowledgement on first attempt',
  );

  // Second attempt — appendChild succeeds (the broken harness only throws once).
  h.controller.handleData({ messages: [msg], cursor: 'c4b', read_cursor: 'r4b' });
  await flush();
  assert.strictEqual(h.list.children.length, 1, 'message rendered on retry');
  assert.strictEqual(h.controller.seen.has('30'), true, 'id added to seen after successful retry');
  const readCall = h.fetchCalls.find((c) => String(c.url).indexOf('/read/') !== -1);
  assert.ok(readCall, 'read endpoint MUST be called after successful retry');
  assert.deepStrictEqual(JSON.parse(readCall.init.body), { cursor: 'r4b' });
});

// ── Inbox (HTML safety) ──────────────────────────────────────────────────────

test('inbox: HTML-like customer text is inserted as text, not HTML', () => {
  const h = makeInboxHarness([]);
  const evilName = '<img src=x onerror="evil()">';
  const evilPreview = '<script>alert("xss")</script>';
  h.push({
    unread_total: 1,
    conversations: [{
      id: 9,
      display_name: evilName,
      url: '/messages/manage/9/',
      unread_count: 1,
      preview: evilPreview,
      last_activity_display: '<b>time</b>',
    }],
  });
  const row = h.row(9);
  assert.strictEqual(
    row.querySelector('[data-conversation-name]').textContent, evilName,
  );
  assert.strictEqual(
    row.querySelector('[data-preview]').textContent, evilPreview,
  );
  assert.strictEqual(
    row.querySelector('[data-last-activity]').textContent, '<b>time</b>',
  );
  // The fake elements have no innerHTML property; textContent is the only
  // content path used by createInboxRow.
  assert.strictEqual(row.children.length, 3);
});

// ── Phase 7 conversation status UI ──────────────────────────────────────────

test('chat: closed initial state shows banner and disables composer', () => {
  const h = makeChatHarness({ closed: true, statusVersion: 1 });
  assert.strictEqual(h.controller.getIsClosed(), true);
  assert.strictEqual(h.statusEl.textContent, 'Closed');
  assert.strictEqual(h.closedBanner.hidden, false);
  assert.strictEqual(h.textarea.disabled, true);
  assert.strictEqual(h.submitBtn.disabled, true);
});

test('chat: newer open poll re-enables composer after reopen', () => {
  const h = makeChatHarness({ closed: true, statusVersion: 1 });
  h.controller.handleData({
    messages: [], cursor: null, is_closed: false, status_version: 2,
  });
  assert.strictEqual(h.controller.getIsClosed(), false);
  assert.strictEqual(h.statusEl.textContent, 'Open');
  assert.strictEqual(h.closedBanner.hidden, true);
  assert.strictEqual(h.textarea.disabled, false);
  assert.strictEqual(h.submitBtn.disabled, false);
});

test('chat: stale poll response cannot overwrite newer status', () => {
  const h = makeChatHarness({ closed: true, statusVersion: 2 });
  h.controller.handleData({
    messages: [], cursor: null, is_closed: false, status_version: 1,
  });
  assert.strictEqual(h.controller.getIsClosed(), true);
  assert.strictEqual(h.controller.getStatusVersion(), 2);
  assert.strictEqual(h.statusEl.textContent, 'Closed');
  assert.strictEqual(h.textarea.disabled, true);
});

test('chat: 409 conversation_closed updates UI to closed', async () => {
  const h = makeChatHarness();
  h.textarea.value = 'Message while closing';
  h.setSendResponse({
    ok: false,
    status: 409,
    json: async () => ({
      success: false,
      error: 'conversation_closed',
      message: 'This conversation has been closed.',
      is_closed: true,
      closed_at: '2026-12-24T00:00:00+00:00',
      status_version: 1,
    }),
  });
  h.form.dispatch('submit', { preventDefault() {} });
  await flush();
  assert.strictEqual(h.controller.getIsClosed(), true);
  assert.strictEqual(h.statusEl.textContent, 'Closed');
  assert.strictEqual(h.closedBanner.hidden, false);
  assert.strictEqual(h.textarea.disabled, true);
  assert.strictEqual(h.submitBtn.disabled, true);
  assert.strictEqual(h.list.children.length, 0);
  assert.strictEqual(h.errorEl.textContent, 'This conversation has been closed.');
});

test('chat: close and reopen controls update state from response', async () => {
  const h = makeChatHarness();
  h.setSendResponse({
    ok: true,
    status: 200,
    json: async () => ({
      success: true, changed: true, is_closed: true,
      closed_at: '2026-12-24T00:00:00+00:00', status_version: 1,
    }),
  });
  h.statusActionBtn.dispatch('click', {});
  await flush();
  assert.strictEqual(h.fetchCalls.length, 1);
  assert.strictEqual(h.fetchCalls[0].url, '/messages/manage/1/close/');
  assert.strictEqual(h.fetchCalls[0].init.method, 'POST');
  assert.deepStrictEqual(JSON.parse(h.fetchCalls[0].init.body), {});
  assert.strictEqual(h.controller.getIsClosed(), true);
  assert.strictEqual(h.statusActionBtn.textContent, 'Reopen Conversation');
  assert.strictEqual(h.statusFeedbackEl.textContent, 'Conversation closed.');
  assert.strictEqual(h.list.children.length, 0);

  h.setSendResponse({
    ok: true,
    status: 200,
    json: async () => ({
      success: true, changed: true, is_closed: false,
      closed_at: null, status_version: 2,
    }),
  });
  h.statusActionBtn.dispatch('click', {});
  await flush();
  assert.strictEqual(h.fetchCalls.length, 2);
  assert.strictEqual(h.fetchCalls[1].url, '/messages/manage/1/reopen/');
  assert.strictEqual(h.controller.getIsClosed(), false);
  assert.strictEqual(h.statusActionBtn.textContent, 'Close Conversation');
  assert.strictEqual(h.textarea.disabled, false);
  assert.strictEqual(h.submitBtn.disabled, false);
  assert.strictEqual(h.statusFeedbackEl.textContent, 'Conversation reopened.');
});

test('chat: repeated status action clicks while in flight send one request', async () => {
  const h = makeChatHarness();
  let resolveResponse;
  const pending = new Promise((resolve) => { resolveResponse = resolve; });
  h.setSendResponse(pending);
  h.statusActionBtn.dispatch('click', {});
  assert.strictEqual(h.fetchCalls.length, 1);
  assert.strictEqual(h.statusActionBtn.disabled, true);
  h.statusActionBtn.dispatch('click', {});
  h.statusActionBtn.dispatch('click', {});
  assert.strictEqual(h.fetchCalls.length, 1, 'in-flight clicks are ignored');
  assert.strictEqual(h.statusActionBtn.disabled, true);
  resolveResponse({
    ok: true,
    status: 200,
    json: async () => ({
      success: true, changed: true, is_closed: true,
      closed_at: '2026-12-24T00:00:00+00:00', status_version: 1,
    }),
  });
  await flush();
  assert.strictEqual(h.controller.getIsClosed(), true);
  assert.strictEqual(h.statusActionBtn.disabled, false);
  assert.strictEqual(h.statusActionBtn.textContent, 'Reopen Conversation');
  assert.strictEqual(h.statusFeedbackEl.textContent, 'Conversation closed.');
});

test('chat: failed close does not change status or composer', async () => {
  const h = makeChatHarness({ closed: false, statusVersion: 0 });
  h.setSendResponse({
    ok: false,
    status: 500,
    json: async () => ({
      success: false,
      error: 'server_error',
      message: 'Could not close.',
      is_closed: true,
      status_version: 99,
    }),
  });
  h.statusActionBtn.dispatch('click', {});
  await flush();
  assert.strictEqual(h.controller.getIsClosed(), false);
  assert.strictEqual(h.controller.getStatusVersion(), 0);
  assert.strictEqual(h.statusEl.textContent, 'Open');
  assert.strictEqual(h.statusActionBtn.textContent, 'Close Conversation');
  assert.strictEqual(h.textarea.disabled, false);
  assert.strictEqual(h.submitBtn.disabled, false);
  assert.strictEqual(h.closedBanner.hidden, true);
  assert.strictEqual(h.statusFeedbackEl.textContent, 'Could not close.');
  assert.strictEqual(h.statusActionBtn.disabled, false);
});

test('chat: failed reopen leaves closed state and composer disabled', async () => {
  const h = makeChatHarness({ closed: true, statusVersion: 1 });
  h.setSendResponse({
    ok: false,
    status: 500,
    json: async () => ({
      success: false,
      error: 'server_error',
      message: 'Could not reopen.',
      is_closed: false,
      status_version: 2,
    }),
  });
  h.statusActionBtn.dispatch('click', {});
  await flush();
  assert.strictEqual(h.controller.getIsClosed(), true);
  assert.strictEqual(h.controller.getStatusVersion(), 1);
  assert.strictEqual(h.statusEl.textContent, 'Closed');
  assert.strictEqual(h.statusActionBtn.textContent, 'Reopen Conversation');
  assert.strictEqual(h.textarea.disabled, true);
  assert.strictEqual(h.submitBtn.disabled, true);
  assert.strictEqual(h.closedBanner.hidden, false);
  assert.strictEqual(h.statusFeedbackEl.textContent, 'Could not reopen.');
  assert.strictEqual(h.statusActionBtn.disabled, false);
});

test('chat: failed close is reconciled by a later closed poll', async () => {
  const h = makeChatHarness({ closed: false, statusVersion: 0 });
  h.setSendResponse({
    ok: false,
    status: 500,
    json: async () => ({ success: false, message: 'Could not close.' }),
  });
  h.statusActionBtn.dispatch('click', {});
  await flush();
  assert.strictEqual(h.controller.getIsClosed(), false);

  h.pollers[0].onData({
    messages: [], cursor: null, is_closed: true,
    closed_at: '2026-12-24T00:00:00+00:00', status_version: 1,
  });
  assert.strictEqual(h.controller.getIsClosed(), true);
  assert.strictEqual(h.controller.getStatusVersion(), 1);
  assert.strictEqual(h.statusEl.textContent, 'Closed');
  assert.strictEqual(h.closedBanner.hidden, false);
  assert.strictEqual(h.statusActionBtn.textContent, 'Reopen Conversation');
  assert.strictEqual(h.textarea.disabled, true);
  assert.strictEqual(h.submitBtn.disabled, true);

  h.pollers[0].onData({
    messages: [], cursor: null, is_closed: false,
    closed_at: null, status_version: 0,
  });
  assert.strictEqual(h.controller.getIsClosed(), true);
  assert.strictEqual(h.controller.getStatusVersion(), 1);
});

test('chat: failed reopen is reconciled by a later open poll', async () => {
  const h = makeChatHarness({ closed: true, statusVersion: 1 });
  h.setSendResponse({
    ok: false,
    status: 500,
    json: async () => ({ success: false, message: 'Could not reopen.' }),
  });
  h.statusActionBtn.dispatch('click', {});
  await flush();
  assert.strictEqual(h.controller.getIsClosed(), true);

  h.pollers[0].onData({
    messages: [], cursor: null, is_closed: false,
    closed_at: null, status_version: 2,
  });
  assert.strictEqual(h.controller.getIsClosed(), false);
  assert.strictEqual(h.controller.getStatusVersion(), 2);
  assert.strictEqual(h.statusEl.textContent, 'Open');
  assert.strictEqual(h.closedBanner.hidden, true);
  assert.strictEqual(h.statusActionBtn.textContent, 'Close Conversation');
  assert.strictEqual(h.textarea.disabled, false);
  assert.strictEqual(h.submitBtn.disabled, false);

  h.pollers[0].onData({
    messages: [], cursor: null, is_closed: true,
    closed_at: '2026-12-24T00:00:00+00:00', status_version: 1,
  });
  assert.strictEqual(h.controller.getIsClosed(), false);
  assert.strictEqual(h.controller.getStatusVersion(), 2);
});

test('chat: auth expiry does not get re-enabled by an open status', () => {
  const h = makeChatHarness();
  h.pollers[0].onAuthExpired();
  h.controller.handleData({
    messages: [], cursor: null, is_closed: false, status_version: 1,
  });
  assert.strictEqual(h.textarea.disabled, true);
  assert.strictEqual(h.submitBtn.disabled, true);
});

test('inbox: open and closed status labels render and update', () => {
  const h = makeInboxHarness([
    { id: 1, display_name: 'Open Customer', url: '/messages/manage/1/', is_closed: false },
    { id: 2, display_name: 'Closed Customer', url: '/messages/manage/2/', is_closed: true },
  ]);
  assert.strictEqual(
    h.row(1).querySelector('[data-conversation-status]').textContent, 'Open',
  );
  assert.strictEqual(
    h.row(2).querySelector('[data-conversation-status]').textContent, 'Closed',
  );
  h.push({
    unread_total: 0,
    conversations: [{
      id: 1, display_name: 'Open Customer', url: '/messages/manage/1/',
      is_closed: true, status_version: 1, unread_count: 0,
      preview: '', last_activity_display: '',
    }],
  });
  assert.strictEqual(
    h.row(1).querySelector('[data-conversation-status]').textContent, 'Closed',
  );
});

test('inbox: new closed conversation row includes Closed status', () => {
  const h = makeInboxHarness([], { emptyInitial: true });
  h.push({
    unread_total: 0,
    conversations: [{
      id: 8, display_name: 'Closed New', url: '/messages/manage/8/',
      is_closed: true, status_version: 1, unread_count: 0,
      preview: 'old', last_activity_display: 'now',
    }],
  });
  assert.strictEqual(
    h.row(8).querySelector('[data-conversation-status]').textContent, 'Closed',
  );
});

test('inbox: stale status_version cannot overwrite newer status', () => {
  const h = makeInboxHarness([{
    id: 1, display_name: 'Customer', url: '/messages/manage/1/',
    is_closed: false, status_version: 0,
  }]);
  h.push({
    unread_total: 0,
    conversations: [{
      id: 1, display_name: 'Customer', url: '/messages/manage/1/',
      is_closed: true, status_version: 2, unread_count: 0,
      preview: '', last_activity_display: '',
    }],
  });
  assert.strictEqual(
    h.row(1).querySelector('[data-conversation-status]').textContent, 'Closed',
  );
  h.push({
    unread_total: 0,
    conversations: [{
      id: 1, display_name: 'Customer', url: '/messages/manage/1/',
      is_closed: false, status_version: 1, unread_count: 0,
      preview: '', last_activity_display: '',
    }],
  });
  assert.strictEqual(
    h.row(1).querySelector('[data-conversation-status]').textContent, 'Closed',
  );
  h.push({
    unread_total: 0,
    conversations: [{
      id: 1, display_name: 'Customer', url: '/messages/manage/1/',
      is_closed: false, status_version: 3, unread_count: 0,
      preview: '', last_activity_display: '',
    }],
  });
  assert.strictEqual(
    h.row(1).querySelector('[data-conversation-status]').textContent, 'Open',
  );
});

test('inbox: row without stored status_version accepts first payload', () => {
  const h = makeInboxHarness([{
    id: 1, display_name: 'Customer', url: '/messages/manage/1/',
    is_closed: false,
  }]);
  assert.strictEqual(
    h.row(1).querySelector('[data-conversation-status]').textContent, 'Open',
  );
  h.push({
    unread_total: 0,
    conversations: [{
      id: 1, display_name: 'Customer', url: '/messages/manage/1/',
      is_closed: true, status_version: 5, unread_count: 0,
      preview: '', last_activity_display: '',
    }],
  });
  assert.strictEqual(
    h.row(1).querySelector('[data-conversation-status]').textContent, 'Closed',
  );
  h.push({
    unread_total: 0,
    conversations: [{
      id: 1, display_name: 'Customer', url: '/messages/manage/1/',
      is_closed: false, status_version: 4, unread_count: 0,
      preview: '', last_activity_display: '',
    }],
  });
  assert.strictEqual(
    h.row(1).querySelector('[data-conversation-status]').textContent, 'Closed',
  );
});

test('inbox: new row initializes status_version and ignores older payload', () => {
  const h = makeInboxHarness([], { emptyInitial: true });
  h.push({
    unread_total: 0,
    conversations: [{
      id: 8, display_name: 'New', url: '/messages/manage/8/',
      is_closed: true, status_version: 2, unread_count: 0,
      preview: '', last_activity_display: '',
    }],
  });
  assert.strictEqual(
    h.row(8).querySelector('[data-conversation-status]').textContent, 'Closed',
  );
  h.push({
    unread_total: 0,
    conversations: [{
      id: 8, display_name: 'New', url: '/messages/manage/8/',
      is_closed: false, status_version: 1, unread_count: 0,
      preview: '', last_activity_display: '',
    }],
  });
  assert.strictEqual(
    h.row(8).querySelector('[data-conversation-status]').textContent, 'Closed',
  );
  h.push({
    unread_total: 0,
    conversations: [{
      id: 8, display_name: 'New', url: '/messages/manage/8/',
      is_closed: false, status_version: 3, unread_count: 0,
      preview: '', last_activity_display: '',
    }],
  });
  assert.strictEqual(
    h.row(8).querySelector('[data-conversation-status]').textContent, 'Open',
  );
});

test('inbox: missing status_version cannot overwrite established status', () => {
  const h = makeInboxHarness([{
    id: 1, display_name: 'Customer', url: '/messages/manage/1/',
    is_closed: true, status_version: 2,
  }]);
  h.push({
    unread_total: 0,
    conversations: [{
      id: 1, display_name: 'Customer', url: '/messages/manage/1/',
      is_closed: false, unread_count: 0,
      preview: 'new preview', last_activity_display: 'now',
    }],
  });
  const row = h.row(1);
  assert.strictEqual(
    row.querySelector('[data-conversation-status]').textContent, 'Closed',
  );
  assert.strictEqual(
    row.querySelector('[data-preview]').textContent, 'new preview',
  );
});

test('inbox: string status_version cannot overwrite established status', () => {
  const h = makeInboxHarness([{
    id: 1, display_name: 'Customer', url: '/messages/manage/1/',
    is_closed: true, status_version: 2,
  }]);
  h.push({
    unread_total: 0,
    conversations: [{
      id: 1, display_name: 'Customer', url: '/messages/manage/1/',
      is_closed: false, status_version: '3', unread_count: 0,
      preview: '', last_activity_display: '',
    }],
  });
  const row = h.row(1);
  assert.strictEqual(
    row.querySelector('[data-conversation-status]').textContent, 'Closed',
  );
  assert.strictEqual(row.getAttribute('data-status-version'), '2');
});

test('inbox: non-integer or NaN status_version cannot overwrite established status', () => {
  const h = makeInboxHarness([{
    id: 1, display_name: 'Customer', url: '/messages/manage/1/',
    is_closed: true, status_version: 2,
  }]);
  for (const badVersion of [NaN, 3.5, -1, Infinity]) {
    h.push({
      unread_total: 0,
      conversations: [{
        id: 1, display_name: 'Customer', url: '/messages/manage/1/',
        is_closed: false, status_version: badVersion, unread_count: 0,
        preview: '', last_activity_display: '',
      }],
    });
    assert.strictEqual(
      h.row(1).querySelector('[data-conversation-status]').textContent,
      'Closed',
      `bad version ${String(badVersion)} must be ignored`,
    );
  }
});

test('inbox: uninitialized row ignores invalid versions then accepts first valid', () => {
  const h = makeInboxHarness([{
    id: 1, display_name: 'Customer', url: '/messages/manage/1/',
    is_closed: false,
  }]);
  h.push({
    unread_total: 0,
    conversations: [{
      id: 1, display_name: 'Customer', url: '/messages/manage/1/',
      is_closed: true, status_version: '1', unread_count: 0,
      preview: '', last_activity_display: '',
    }],
  });
  assert.strictEqual(
    h.row(1).querySelector('[data-conversation-status]').textContent, 'Open',
  );
  h.push({
    unread_total: 0,
    conversations: [{
      id: 1, display_name: 'Customer', url: '/messages/manage/1/',
      is_closed: true, unread_count: 0,
      preview: '', last_activity_display: '',
    }],
  });
  assert.strictEqual(
    h.row(1).querySelector('[data-conversation-status]').textContent, 'Open',
  );
  h.push({
    unread_total: 0,
    conversations: [{
      id: 1, display_name: 'Customer', url: '/messages/manage/1/',
      is_closed: true, status_version: 1, unread_count: 0,
      preview: '', last_activity_display: '',
    }],
  });
  const row = h.row(1);
  assert.strictEqual(
    row.querySelector('[data-conversation-status]').textContent, 'Closed',
  );
  assert.strictEqual(row.getAttribute('data-status-version'), '1');
});
