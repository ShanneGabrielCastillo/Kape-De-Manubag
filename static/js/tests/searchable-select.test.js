/**
 * Tests for the searchable product dropdown (static/js/searchable-select.js).
 *
 * The real module is loaded in a `node:vm` context with a minimal fake DOM.
 * The tests cover case-insensitive filtering, the no-results message, mouse
 * and keyboard selection, and preservation of the empty default.
 *
 * Run with:  node --test static/js/tests/searchable-select.test.js
 * No npm dependencies: node:test + node:assert only.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'searchable-select.js'), 'utf8',
);

function makeElement(tag) {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  const el = {
    tagName: String(tag).toUpperCase(),
    id: '',
    className: '',
    value: '',
    type: '',
    hidden: false,
    disabled: false,
    required: false,
    dataset: {},
    style: {},
    options: [],
    children: [],
    parentNode: null,
    classList: {
      add(name) { classes.add(name); },
      remove(name) { classes.delete(name); },
      contains(name) { return classes.has(name); },
    },
    setAttribute(name, value) {
      attrs[name] = String(value);
      if (name === 'id') el.id = String(value);
      if (name === 'class') el.className = String(value);
    },
    getAttribute(name) {
      return Object.prototype.hasOwnProperty.call(attrs, name)
        ? attrs[name] : null;
    },
    removeAttribute(name) { delete attrs[name]; },
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
    dispatchEvent(evt) {
      evt.target = el;
      (listeners[evt.type] || []).slice().forEach((fn) => fn(evt));
      return true;
    },
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    insertBefore(node, ref) {
      if (node.parentNode) node.parentNode.removeChild(node);
      node.parentNode = el;
      const index = el.children.indexOf(ref);
      if (index < 0) el.children.push(node);
      else el.children.splice(index, 0, node);
      return node;
    },
    removeChild(child) {
      const index = el.children.indexOf(child);
      if (index >= 0) el.children.splice(index, 1);
      child.parentNode = null;
      return child;
    },
    contains(node) {
      if (node === el) return true;
      return el.children.some((child) => (
        child.contains ? child.contains(node) : child === node
      ));
    },
    select() { el.wasSelected = true; },
    setSelectionRange() {},
    scrollIntoView() {},
    querySelectorAll(selector) {
      const found = [];
      const walk = (node) => {
        node.children.forEach((child) => {
          if (selector === 'select[data-searchable-select]'
              && child.dataset && child.dataset.searchableSelect) {
            found.push(child);
          }
          walk(child);
        });
      };
      walk(el);
      return found;
    },
  };

  // Setting textContent replaces the element's children, as in the browser.
  Object.defineProperty(el, 'textContent', {
    get() { return el._text || ''; },
    set(value) {
      el._text = String(value);
      el.children.length = 0;
    },
  });

  el._listeners = listeners;
  return el;
}

const PRODUCTS = [
  { value: '', name: '---------' },
  { value: '1', name: 'Iced Tea', price: '₱40.00' },
  { value: '2', name: 'Mango Shake', price: '₱55.00 (Medium)' },
  { value: '3', name: 'Latte', price: '₱80.00' },
];

function makeSelect(products) {
  const select = makeElement('select');
  select.id = 'id_product';
  select.required = true;
  select.options = products.map((product) => {
    const option = makeElement('option');
    option.value = product.value;
    option.textContent = product.name;
    option.disabled = !!product.disabled;
    if (product.name !== '---------') {
      option.setAttribute('data-name', product.name);
      if (product.price) option.setAttribute('data-price', product.price);
      if (product.meta) option.setAttribute('data-meta', product.meta);
      if (product.status) option.setAttribute('data-status', product.status);
    }
    return option;
  });
  select.selectedIndex = 0;

  Object.defineProperty(select, 'value', {
    get() {
      const option = select.options[select.selectedIndex];
      return option ? option.value : '';
    },
    set(value) {
      const index = select.options.findIndex((o) => o.value === String(value));
      if (index >= 0) select.selectedIndex = index;
    },
  });

  let changes = 0;
  select.addEventListener('change', () => { changes += 1; });
  select.changeCount = () => changes;
  return select;
}

function loadComponent(products, configure) {
  const group = makeElement('div');
  const select = makeSelect(products || PRODUCTS);
  if (configure) configure(select);
  group.appendChild(select);

  const label = makeElement('label');
  label.setAttribute('for', 'id_product');

  const docListeners = {};
  const doc = {
    readyState: 'complete',
    createElement: makeElement,
    _listeners: docListeners,
    querySelectorAll(selector) {
      if (selector.indexOf('label[for=') === 0) return [label];
      // Prevent the auto-boot from creating a second instance; the tests
      // initialise the select explicitly and inspect the returned API.
      return [];
    },
    addEventListener(type, fn) {
      (docListeners[type] = docListeners[type] || []).push(fn);
    },
    removeEventListener(type, fn) {
      docListeners[type] = (docListeners[type] || []).filter((f) => f !== fn);
    },
  };

  function FakeEvent(type) { this.type = type; }
  const sandbox = { document: doc, window: {}, Event: FakeEvent, console };
  sandbox.window.document = doc;
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox);

  const api = sandbox.window.SearchableSelect.init(select);
  return {
    api, select, group, label, doc,
    SS: sandbox.window.SearchableSelect,
  };
}

function type(api, value) {
  api.input.value = value;
  api.input.dispatchEvent({ type: 'input' });
}

function key(api, name) {
  api.input.dispatchEvent({ type: 'keydown', key: name, preventDefault() {} });
}

test('empty default is preserved and the label follows the visible input', () => {
  const { api, select, label } = loadComponent();
  assert.strictEqual(select.value, '', 'no product is preselected');
  assert.strictEqual(api.input.value, '', 'the search box starts empty');
  assert.strictEqual(api.list.hidden, true, 'the list starts closed');
  assert.strictEqual(label.getAttribute('for'), 'id_product-search');
  assert.strictEqual(select.hidden, true, 'the native select remains in the form');
});

test('typing filters product names case-insensitively', () => {
  const { api } = loadComponent();
  type(api, 'MANGO');
  assert.deepStrictEqual(Array.from(api.visibleValues()), ['2']);
  assert.strictEqual(api.list.children.length, 1);
  assert.strictEqual(api.list.children[0].children[0].textContent, 'Mango Shake');
  assert.strictEqual(api.list.children[0].children[1].textContent, '₱55.00 (Medium)');
});

test('a partial lowercase match still finds the product', () => {
  const { api } = loadComponent();
  type(api, 'sha');
  assert.deepStrictEqual(Array.from(api.visibleValues()), ['2']);
});

test('no matching products shows a clear message', () => {
  const { api } = loadComponent();
  type(api, 'zzz');
  assert.strictEqual(api.list.children.length, 1);
  assert.strictEqual(api.list.children[0].className, 'searchable-select__empty');
  assert.match(api.list.children[0].textContent, /No products match/);
  assert.match(api.list.children[0].textContent, /zzz/);
});

test('keyboard selection sets the native select and fires change', () => {
  const { api, select } = loadComponent();
  type(api, 'mango');
  assert.strictEqual(api.activeIndex(), 0);
  key(api, 'Enter');

  assert.strictEqual(select.value, '2', 'the existing form field carries the id');
  assert.strictEqual(select.changeCount(), 1, 'change listeners (size control) run');
  assert.strictEqual(api.input.value, 'Mango Shake — ₱55.00 (Medium)');
  assert.strictEqual(api.list.hidden, true, 'the list closes after selection');
});

test('arrow keys move the active result and Enter selects it', () => {
  const { api, select } = loadComponent();
  type(api, '');
  // With no query the empty row is first and the first product is active.
  assert.strictEqual(api.activeIndex(), 1);
  key(api, 'ArrowDown');
  assert.strictEqual(api.activeIndex(), 2);
  key(api, 'Enter');
  assert.strictEqual(select.value, '2');
});

test('clicking a result selects it', () => {
  const { api, select } = loadComponent();
  type(api, 'latte');
  const option = api.list.children[0];
  option.dispatchEvent({ type: 'mousedown', preventDefault() {} });
  option.dispatchEvent({ type: 'click' });

  assert.strictEqual(select.value, '3');
  assert.strictEqual(select.changeCount(), 1);
  assert.strictEqual(api.input.value, 'Latte — ₱80.00');
});

test('choosing the empty row clears back to the default selection', () => {
  const { api, select } = loadComponent();
  type(api, 'mango');
  key(api, 'Enter');
  assert.strictEqual(select.value, '2');

  api.input.dispatchEvent({ type: 'focus' });
  // The empty response is always the first row when no query is active.
  api.list.children[0].dispatchEvent({ type: 'click' });
  assert.strictEqual(select.value, '');
  assert.strictEqual(api.input.value, '');
});

test('Escape restores the last selection without changing it', () => {
  const { api, select } = loadComponent();
  type(api, 'mango');
  key(api, 'Enter');

  type(api, 'lat');
  key(api, 'Escape');
  assert.strictEqual(select.value, '2', 'the selection is unchanged');
  assert.strictEqual(api.input.value, 'Mango Shake — ₱55.00 (Medium)');
  assert.strictEqual(api.list.hidden, true);
});

test('refresh re-reads an option price changed after selection', () => {
  const { api, select } = loadComponent();
  type(api, 'mango');
  key(api, 'Enter');
  assert.strictEqual(api.input.value, 'Mango Shake — ₱55.00 (Medium)');

  // The Recipe form updates data-price when Size changes, then refreshes.
  select.options[2].setAttribute('data-price', '₱65.00');
  api.refresh();
  assert.strictEqual(api.input.value, 'Mango Shake — ₱65.00',
    'the new price is shown without a size label');
});

// ── Ingredient rows ────────────────────────────────────────

// Ingredient options carry the name only; the unit belongs to the UNIT
// column of the row, not to the dropdown label.
const INGREDIENTS = [
  { value: '', name: '---------' },
  { value: '11', name: 'Coffee Beans' },
  { value: '12', name: 'Whole Milk' },
  { value: '13', name: 'Medium Cup' },
];

function ingredientSelect(products) {
  return (select) => {
    select.setAttribute('data-noun', 'ingredients');
    select.setAttribute('data-empty-label', 'No ingredient selected');
    select.setAttribute('data-placeholder', 'Search ingredients…');
  };
}

test('ingredient results show the name only, without a unit', () => {
  const { api } = loadComponent(INGREDIENTS, ingredientSelect(INGREDIENTS));
  type(api, 'COFFEE');

  assert.deepStrictEqual(Array.from(api.visibleValues()), ['11']);
  assert.strictEqual(api.list.children[0].children[0].textContent, 'Coffee Beans');
  assert.strictEqual(api.list.children[0].children.length, 1,
    'no unit metadata is shown beside the ingredient name');

  type(api, 'zzz');
  assert.match(api.list.children[0].textContent, /No ingredients match/);
});

test('a newly added ingredient row can initialise its own dropdown', () => {
  const { SS, group } = loadComponent();
  const row = makeElement('div');
  const added = makeSelect(INGREDIENTS);
  added.id = 'id_items-1-inventory_item';
  added.setAttribute('data-searchable-select', 'ingredient');
  added.setAttribute('data-noun', 'ingredients');
  row.appendChild(added);
  group.appendChild(row);

  const api = SS.init(added);
  assert.ok(api, 'init returns the new instance');
  assert.strictEqual(added.hidden, true);

  type(api, 'milk');
  key(api, 'Enter');
  assert.strictEqual(added.value, '12');
  assert.strictEqual(added.changeCount(), 1);
});

test('destroy restores the original select and removes the document listener', () => {
  const { api, select, group, label, doc, SS } = loadComponent();
  assert.strictEqual(label.getAttribute('for'), 'id_product-search');
  assert.strictEqual(doc._listeners.click.length, 1);
  const wrapper = api.wrapper;

  api.destroy();

  assert.strictEqual(select.hidden, false, 'the native select is visible again');
  assert.strictEqual(select.parentNode, group);
  assert.strictEqual(wrapper.parentNode, null, 'the wrapper is removed');
  assert.strictEqual(label.getAttribute('for'), 'id_product');
  assert.strictEqual(doc._listeners.click.length, 0, 'outside-click listener removed');

  // The select can be upgraded again (e.g. a row added back in).
  const again = SS.init(select);
  assert.ok(again, 're-initialisation succeeds after destroy');
  assert.strictEqual(label.getAttribute('for'), 'id_product-search');
});

// ── Options that already own the configuration ("Already has recipe") ──────

const WITH_DISABLED = [
  { value: '', name: '---------' },
  { value: '1', name: 'Iced Tea', price: '₱40.00', disabled: true, status: 'Already has recipe' },
  { value: '2', name: 'Mango Shake', price: '₱55.00', status: 'Partially configured' },
  { value: '3', name: 'Latte', price: '₱80.00' },
];

test('a disabled result is shown with its status and cannot be clicked', () => {
  const { api, select } = loadComponent(WITH_DISABLED);
  type(api, 'tea');

  assert.deepStrictEqual(Array.from(api.visibleValues()), ['1']);
  const item = api.list.children[0];
  assert.ok(item.classList.contains('searchable-select__option--disabled'));
  assert.strictEqual(item.getAttribute('aria-disabled'), 'true');
  assert.strictEqual(item.children[2].textContent, 'Already has recipe');
  assert.strictEqual(item.children[2].className, 'searchable-select__status');

  item.dispatchEvent({ type: 'click' });
  assert.strictEqual(select.value, '', 'the disabled option is not selected');
  assert.strictEqual(select.changeCount(), 0);
});

test('searching keeps the status badge on a matching disabled result', () => {
  const { api } = loadComponent(WITH_DISABLED);

  type(api, 'iced');
  assert.deepStrictEqual(Array.from(api.visibleValues()), ['1']);
  const item = api.list.children[0];
  assert.strictEqual(item.children[0].textContent, 'Iced Tea', 'the name survives');
  assert.strictEqual(item.children[1].textContent, '₱40.00', 'the price survives');
  assert.strictEqual(item.children[2].textContent, 'Already has recipe');
  assert.ok(item.classList.contains('searchable-select__option--disabled'));
});

test('searching keeps a selectable product\'s history label', () => {
  const { api } = loadComponent(WITH_DISABLED);

  type(api, 'mango');
  assert.deepStrictEqual(Array.from(api.visibleValues()), ['2']);
  const item = api.list.children[0];
  assert.strictEqual(item.children[0].textContent, 'Mango Shake');
  assert.strictEqual(item.children[2].textContent, 'Partially configured');
  assert.ok(!item.classList.contains('searchable-select__option--disabled'),
    'a partially configured product stays selectable');
});

test('a disabled configured item with a suffix stays searchable by original name', () => {
  const { api, select } = loadComponent([
    { value: '', name: 'No item selected' },
    {
      value: '1',
      name: 'Coffee Bean (g) (Already configured)',
      disabled: true,
    },
    { value: '2', name: 'Milk Powder (g)' },
  ], (nativeSelect) => {
    nativeSelect.options.forEach((option) => {
      option.removeAttribute('data-name');
    });
  });

  type(api, 'coffee bean');
  assert.deepStrictEqual(Array.from(api.visibleValues()), ['1']);
  const item = api.list.children[0];
  assert.strictEqual(
    item.children[0].textContent,
    'Coffee Bean (g) (Already configured)',
  );
  assert.ok(item.classList.contains('searchable-select__option--disabled'));
  item.dispatchEvent({ type: 'click' });
  assert.strictEqual(select.value, '', 'the configured item is not selected');
  assert.strictEqual(select.changeCount(), 0);
});

test('keyboard navigation skips disabled results', () => {
  const { api, select } = loadComponent(WITH_DISABLED);
  type(api, '');
  // The empty row is first, then the disabled Iced Tea; the first
  // selectable product is Mango Shake.
  assert.strictEqual(api.activeIndex(), 2);
  key(api, 'ArrowUp');
  assert.notStrictEqual(
    api.visibleValues()[api.activeIndex()], '1',
    'the disabled Iced Tea is skipped',
  );
  key(api, 'ArrowDown');
  assert.strictEqual(api.visibleValues()[api.activeIndex()], '2');
  key(api, 'Enter');
  assert.strictEqual(select.value, '2');
});
