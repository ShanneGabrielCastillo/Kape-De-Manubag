/**
 * Regression tests for the toast renderer (stored-XSS fix, audit C1).
 *
 * The new-order toast includes a customer-supplied name, which arrives from
 * the public checkout form through the polling feed. The renderer must treat
 * every message as text: a name containing markup must appear literally and
 * must never become an element or an event-handler attribute.
 *
 * Run with:  node --test static/js/tests/
 * No npm dependencies: node:test + node:assert only, plus a minimal fake DOM.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');

const KDMToast = require('../toast.js');

// ── Minimal fake DOM ────────────────────────────────────────────────────────
// Only what the toast renderer uses: createElement, appendChild, textContent,
// className, style, addEventListener/click, remove, setAttribute, and a
// document.querySelector for the shared container. Assigning innerHTML
// raises, so a future regression that goes back to HTML string rendering
// fails the suite loudly.

class FakeElement {
  constructor(tagName) {
    this.tagName = String(tagName).toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.className = '';
    this.style = {};
    this.attributes = {};
    this.listeners = {};
    this._text = '';
  }

  appendChild(child) {
    child.parentNode = this;
    this.children.push(child);
    return child;
  }

  removeChild(child) {
    const index = this.children.indexOf(child);
    if (index >= 0) this.children.splice(index, 1);
    child.parentNode = null;
    return child;
  }

  remove() {
    if (this.parentNode) this.parentNode.removeChild(this);
  }

  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, name)
      ? this.attributes[name] : null;
  }

  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }

  click() {
    (this.listeners.click || []).forEach((fn) => fn({ type: 'click' }));
  }

  get textContent() {
    if (this.children.length) {
      return this.children.map((child) => child.textContent).join('');
    }
    return this._text;
  }

  set textContent(value) {
    this.children = [];
    this._text = String(value);
  }

  set innerHTML(value) {
    throw new Error('toast rendering must not use innerHTML: ' + value);
  }
}

function fakeDocument() {
  const doc = {
    body: null,
    createElement(tag) { return new FakeElement(tag); },
    querySelector(selector) {
      if (selector !== '.toast-container') return null;
      return doc.body.children.find((el) =>
        el.className.split(' ').indexOf('toast-container') !== -1) || null;
    },
  };
  doc.body = new FakeElement('body');
  return doc;
}

function fakeTimers() {
  const scheduled = [];
  const setT = (fn, ms) => { scheduled.push({ fn, ms }); return scheduled.length; };
  return {
    setT,
    scheduled,
    runNext() {
      const timer = scheduled.shift();
      if (!timer) throw new Error('no scheduled timer');
      timer.fn();
      return timer.ms;
    },
  };
}

function allElements(root) {
  const found = [root];
  root.children.forEach((child) => { found.push(...allElements(child)); });
  return found;
}

function tagNames(root) {
  return allElements(root).map((el) => el.tagName);
}

// ── Tests ───────────────────────────────────────────────────────────────────

const MALICIOUS = '<img src=x onerror=alert(1)>';

test('toast: a malicious customer name is rendered as literal text', () => {
  const doc = fakeDocument();
  const toast = KDMToast.show(
    doc, '🔔 New Order #KDM-0001 — ' + MALICIOUS, 'success', 6000,
  );

  // The exact string is present in the toast's text, character for character.
  assert.ok(
    toast.textContent.indexOf(MALICIOUS) !== -1,
    'the markup appears literally in textContent',
  );
  assert.ok(
    toast.textContent.indexOf('🔔 New Order #KDM-0001 — ') !== -1,
    'the notification text is preserved around it',
  );

  // It was never parsed into an element...
  const tags = tagNames(toast);
  assert.strictEqual(tags.indexOf('IMG'), -1, 'no <img> element is created');
  assert.strictEqual(tags.indexOf('SCRIPT'), -1, 'no <script> element is created');

  // ...and no event-handler attribute exists anywhere in the toast.
  allElements(toast).forEach((el) => {
    Object.keys(el.attributes).forEach((name) => {
      assert.ok(
        name.toLowerCase().indexOf('on') !== 0,
        'no event-handler attribute (found ' + name + ')',
      );
    });
  });
});

test('toast: script and quote payloads stay inert text', () => {
  const doc = fakeDocument();
  const payload = '<script>alert("x")</script><b onmouseover="alert(1)">bold</b>';
  const toast = KDMToast.show(doc, 'New order — ' + payload, 'info');

  assert.ok(toast.textContent.indexOf(payload) !== -1);
  const tags = tagNames(toast);
  assert.strictEqual(tags.indexOf('SCRIPT'), -1);
  assert.strictEqual(tags.indexOf('B'), -1);
  assert.strictEqual(
    allElements(toast).filter((el) => el.attributes.onmouseover).length, 0,
  );
});

test('toast: a normal customer name still displays correctly', () => {
  const doc = fakeDocument();
  const toast = KDMToast.show(doc, '🔔 New Order #42 — Juan Dela Cruz', 'success');
  assert.strictEqual(toast.textContent, '✓🔔 New Order #42 — Juan Dela Cruz×');
});

test('toast: structure, classes and the close button are unchanged', () => {
  const doc = fakeDocument();
  const toast = KDMToast.show(doc, 'Saved', 'success', 3500);

  assert.strictEqual(toast.className, 'toast success');
  assert.strictEqual(toast.children.length, 3);
  assert.strictEqual(toast.children[0].tagName, 'SPAN');
  assert.strictEqual(toast.children[1].tagName, 'SPAN');
  assert.strictEqual(toast.children[1].textContent, 'Saved');
  const close = toast.children[2];
  assert.strictEqual(close.tagName, 'BUTTON');
  assert.strictEqual(close.className, 'toast-close');
  assert.strictEqual(close.textContent, '×');

  // The toast is mounted in the (single, shared) container.
  const container = doc.querySelector('.toast-container');
  assert.ok(container, 'a toast container exists');
  assert.strictEqual(container.children.length, 1);
  assert.strictEqual(container.children[0], toast);

  close.click();
  assert.strictEqual(container.children.length, 0, 'close removes the toast');
});

test('toast: auto-dismiss still happens after the duration', () => {
  const doc = fakeDocument();
  const timers = fakeTimers();
  const toast = KDMToast.show(doc, 'Hi', 'info', 5000, timers.setT);

  const container = doc.querySelector('.toast-container');
  assert.strictEqual(container.children.length, 1);
  assert.strictEqual(timers.scheduled.length, 1);

  const delay = timers.runNext();
  assert.strictEqual(delay, 5000, 'the caller-provided duration is used');
  assert.strictEqual(toast.style.opacity, '0', 'the toast fades out');
  assert.strictEqual(container.children.length, 1, 'still present during the fade');

  timers.runNext();
  assert.strictEqual(container.children.length, 0, 'removed after the fade');
});

test('toast: one shared container is reused across notifications', () => {
  const doc = fakeDocument();
  KDMToast.show(doc, 'first', 'info');
  KDMToast.show(doc, 'second', 'warning');

  const containers = doc.body.children.filter(
    (el) => el.className.indexOf('toast-container') !== -1,
  );
  assert.strictEqual(containers.length, 1, 'only one toast container is created');
  assert.strictEqual(containers[0].children.length, 2);
});
