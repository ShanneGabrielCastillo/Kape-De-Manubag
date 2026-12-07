/**
 * Tests for public queue-board tile rendering.
 *
 * The board is intentionally public, and customer names are customer-supplied
 * text. Tiles must be built with DOM methods/textContent; assigning an HTML
 * string is a regression, so the fake DOM's innerHTML setter throws.
 *
 * The real production file is loaded in a `node:vm` context (no test-only
 * exports), with a minimal fake DOM and an injected fetch response.
 *
 * Run with:  node --test static/js/tests/queue-board.test.js
 */

'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'queue_board.js'), 'utf8',
);

function flush(times = 8) {
  let p = Promise.resolve();
  for (let i = 0; i < times; i += 1) {
    p = p.then(() => new Promise((resolve) => setImmediate(resolve)));
  }
  return p;
}

function matches(el, selector) {
  if (selector.charAt(0) !== '.') return false;
  return el.className.split(/\s+/).indexOf(selector.slice(1)) !== -1;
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
  const classes = new Set();
  const el = {
    tagName: String(tagName).toUpperCase(),
    className: '',
    style: {},
    dataset: {},
    children: [],
    parentNode: null,
    _text: '',
    classList: {
      add(name) { classes.add(name); this._sync(); },
      remove(name) { classes.delete(name); this._sync(); },
      contains(name) { return classes.has(name); },
      _sync() { el.className = Array.from(classes).join(' '); },
    },
    appendChild(child) {
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    remove() {
      if (!el.parentNode) return;
      const list = el.parentNode.children;
      const index = list.indexOf(el);
      if (index >= 0) list.splice(index, 1);
      el.parentNode = null;
    },
    setAttribute() {},
    querySelector(selector) {
      return descendants(el).find((child) => matches(child, selector)) || null;
    },
    querySelectorAll(selector) {
      return descendants(el).filter((child) => matches(child, selector));
    },
    get textContent() {
      if (el.children.length) return el.children.map((c) => c.textContent).join('');
      return el._text;
    },
    set textContent(value) {
      el.children = [];
      el._text = String(value);
    },
    set innerHTML(value) {
      throw new Error('queue tile rendering must not use innerHTML: ' + value);
    },
  };
  // Keep className and classList in sync when className is assigned directly.
  let classNameValue = '';
  Object.defineProperty(el, 'className', {
    get() { return classNameValue; },
    set(value) {
      classNameValue = String(value);
      classes.clear();
      classNameValue.split(/\s+/).filter(Boolean).forEach((name) => classes.add(name));
    },
  });
  return el;
}

function makeDocument(ids) {
  const elements = {};
  Object.keys(ids).forEach((id) => {
    elements[id] = ids[id];
  });
  return {
    hidden: false,
    _listeners: {},
    createElement(tag) { return makeElement(tag); },
    getElementById(id) { return elements[id] || null; },
    querySelectorAll() { return []; },
    addEventListener(type, fn) { (this._listeners[type] = this._listeners[type] || []).push(fn); },
    fire(type) { (this._listeners[type] || []).slice().forEach((fn) => fn()); },
  };
}

async function renderBoard(payload) {
  const preparingTiles = makeElement('div');
  const readyTiles = makeElement('div');
  const doc = makeDocument({
    'preparing-tiles': preparingTiles,
    'preparing-count': makeElement('span'),
    'ready-tiles': readyTiles,
    'ready-count': makeElement('span'),
  });
  const window = {
    BOARD_CONFIG: {
      apiUrl: '/orders/api/queue-board/',
      pollInterval: 1000000,
    },
  };
  const sandbox = {
    window,
    document: doc,
    fetch: async () => ({
      ok: true,
      status: 200,
      json: async () => payload,
    }),
    setTimeout: () => 1,
    setInterval: () => 1,
    console,
  };
  sandbox.window.document = doc;
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox);

  doc.fire('DOMContentLoaded');
  await flush();
  return { preparingTiles, readyTiles };
}

test('queue board: HTML-like names render as literal text, not elements', async () => {
  const malicious = '<img src=x>';
  const { preparingTiles, readyTiles } = await renderBoard({
    preparing: [{
      queue_number: 12,
      customer_name: malicious,
      order_type: 'takeout',
    }],
    ready: [{
      queue_number: 13,
      customer_name: 'Juan',
      order_type: 'dine_in',
    }],
    waiting_count: 1,
  });

  const tile = preparingTiles.children[0];
  assert.ok(tile, 'a preparing tile was appended');
  assert.strictEqual(tile.querySelector('.tile-name').textContent, malicious,
    'the markup appears literally in the name');
  assert.strictEqual(tile.querySelector('.tile-number').textContent, '#12');
  assert.strictEqual(tile.querySelector('.tile-type').textContent, 'Take-Out');
  // No element was parsed from the name.
  assert.deepStrictEqual(descendants(tile.querySelector('.tile-name')), []);

  assert.strictEqual(
    readyTiles.children[0].querySelector('.tile-name').textContent,
    'Juan',
    'normal names are unchanged',
  );
});

test('queue board: names longer than the display limit are shortened', async () => {
  const { preparingTiles } = await renderBoard({
    preparing: [{
      queue_number: 7,
      customer_name: 'Maria Alexandra Santos',
      order_type: 'dine_in',
    }],
    ready: [{
      queue_number: 8,
      customer_name: 'Ana',
      order_type: 'dine_in',
    }],
    waiting_count: 0,
  });

  assert.strictEqual(
    preparingTiles.children[0].querySelector('.tile-name').textContent,
    'Maria Alexan',
  );
});
