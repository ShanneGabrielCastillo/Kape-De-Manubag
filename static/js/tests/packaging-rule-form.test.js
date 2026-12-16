/**
 * Tests for static/js/packaging-rule-form.js.
 *
 * The script only reflects the server data: which sizes and order types of the
 * selected product are already taken, and which ones are still free.
 *
 * Run with:  node --test static/js/tests/packaging-rule-form.test.js
 * No npm dependencies: node:test + node:assert only.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'packaging-rule-form.js'), 'utf8',
);

function makeElement(tag) {
  const listeners = {};
  const el = {
    tagName: String(tag).toUpperCase(),
    id: '',
    hidden: false,
    disabled: false,
    children: [],
    parentNode: null,
    selectedIndex: 0,
    _text: '',
    _html: '',
    setAttribute() {},
    getAttribute() { return null; },
    removeAttribute() {},
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
    dispatchEvent(evt) {
      evt.target = el;
      evt.currentTarget = el;
      (listeners[evt.type] || []).slice().forEach((fn) => fn(evt));
      return true;
    },
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    insertBefore(child, reference) {
      if (child.parentNode) child.parentNode.removeChild(child);
      const index = reference ? el.children.indexOf(reference) : -1;
      child.parentNode = el;
      if (index < 0) el.children.push(child);
      else el.children.splice(index, 0, child);
      return child;
    },
    removeChild(child) {
      const index = el.children.indexOf(child);
      if (index >= 0) el.children.splice(index, 1);
      child.parentNode = null;
      return child;
    },
    _listeners: listeners,
  };

  Object.defineProperty(el, 'textContent', {
    get() { return el._text; },
    set(value) {
      el._text = String(value);
      el.children.length = 0;
    },
  });

  Object.defineProperty(el, 'innerHTML', {
    get() { return el._html; },
    set(value) {
      el._html = String(value);
      if (value === '') el.children.length = 0;
    },
  });

  if (String(tag).toLowerCase() === 'select') {
    Object.defineProperty(el, 'options', {
      get() { return el.children.filter((c) => c.tagName === 'OPTION'); },
    });
    Object.defineProperty(el, 'value', {
      get() {
        const option = el.options[el.selectedIndex];
        return option ? option.value : '';
      },
      set(value) {
        const index = el.options.findIndex((o) => o.value === String(value));
        if (index >= 0) el.selectedIndex = index;
      },
    });
  }

  return el;
}

function makeOption(value, label) {
  const option = makeElement('option');
  option.value = value;
  option.textContent = label;
  return option;
}

function makeSelect(id, options, selected) {
  const select = makeElement('select');
  select.id = id;
  options.forEach(([value, label]) => select.appendChild(makeOption(value, label)));
  if (selected) select.value = selected;
  return select;
}

function jsonScript(id, value) {
  const el = makeElement('script');
  el.id = id;
  el.textContent = JSON.stringify(value);
  return el;
}

const PRODUCT_OPTIONS = [
  ['', 'No product selected'],
  ['1', 'Rice Meal'],
  ['2', 'Soda'],
  ['3', 'Open Product'],
];

const ORDER_TYPE_OPTIONS = [
  ['dine_in', 'Dine-in'],
  ['takeout', 'Takeout'],
];

function size(value, label) {
  return { value, label, price: '' };
}

function product(overrides) {
  return Object.assign({
    name: 'Product',
    hasSizes: false,
    fullyConfigured: false,
    sizes: [size('none', 'Regular')],
    combos: {},
  }, overrides);
}

/**
 * Boot the script against a fake page.
 *
 * `options.size` / `options.orderType` seed the selection the way the server
 * would (Edit form), and `options.data` is the #packaging-rule-size-data JSON.
 */
function loadForm(options) {
  const opts = options || {};
  const productSelect = makeSelect('id_product_id', PRODUCT_OPTIONS,
                                   opts.product || '');
  (opts.disabledProducts || []).forEach((value) => {
    const entry = option(productSelect, value);
    if (entry) entry.disabled = true;
  });
  // The server renders the sizes of the selected product (Edit form).
  const chosen = (opts.data || {})[opts.product || ''];
  const sizeOptions = chosen
    ? chosen.sizes.map((entry) => [entry.value, entry.label])
    : [];
  const sizeSelect = makeSelect('id_size', sizeOptions, opts.size || '');
  const orderTypeSelect = makeSelect('id_order_type', ORDER_TYPE_OPTIONS,
                                     opts.orderType || '');
  const note = makeElement('div');
  note.id = 'packaging-rule-combination-note';
  note.hidden = true;
  const hint = makeElement('div');
  hint.id = 'packaging-rule-size-hint';
  hint.hidden = true;
  // The template marks the create form; the edit form sends "edit".
  const mode = makeElement('input');
  mode.id = 'packaging-rule-mode';
  mode.value = opts.mode === 'edit' ? 'edit' : 'create';

  const byId = {
    'id_product_id': productSelect,
    'id_size': sizeSelect,
    'id_order_type': orderTypeSelect,
    'packaging-rule-combination-note': note,
    'packaging-rule-size-hint': hint,
    'packaging-rule-mode': mode,
    'packaging-rule-size-data': jsonScript(
      'packaging-rule-size-data', opts.data || {},
    ),
  };

  const document = {
    readyState: 'complete',
    getElementById(id) { return byId[id] || null; },
    createElement: makeElement,
    addEventListener() {},
  };

  vm.runInNewContext(SOURCE, { document, console, JSON, Array, String });

  return { productSelect, sizeSelect, orderTypeSelect, note, hint };
}

function change(el) {
  el.dispatchEvent({ type: 'change' });
}

function option(select, value) {
  return select.options.find((o) => o.value === value);
}

function labels(select) {
  return select.options.map((o) => ({
    value: o.value,
    label: o.textContent,
    disabled: !!o.disabled,
  }));
}

// Soda: Small is fully taken, Medium has only dine-in, Large is free.
const SODA = product({
  name: 'Soda',
  hasSizes: true,
  sizes: [size('small', 'Small'), size('medium', 'Medium'),
    size('large', 'Large')],
  combos: {
    'small:dine_in': 'has_rule',
    'small:takeout': 'has_rule',
    'medium:dine_in': 'has_rule',
    'large:dine_in': 'pending',
  },
});

const MEAL = product({ name: 'Rice Meal' });

const DATA = { '1': MEAL, '2': SODA };

// ── Size dropdown ───────────────────────────────────────────────────────────

test('a size with every order type taken is disabled and labelled', () => {
  const { productSelect, sizeSelect } = loadForm({ data: DATA });
  productSelect.value = '2';
  change(productSelect);

  const small = option(sizeSelect, 'small');
  assert.strictEqual(small.disabled, true);
  assert.strictEqual(small.textContent, 'Small — Fully Configured');
});

test('a size with only one order type taken stays selectable', () => {
  const { productSelect, sizeSelect } = loadForm({ data: DATA });
  productSelect.value = '2';
  change(productSelect);

  const medium = option(sizeSelect, 'medium');
  assert.strictEqual(medium.disabled, false);
  assert.strictEqual(medium.textContent, 'Medium');

  const large = option(sizeSelect, 'large');
  assert.strictEqual(large.disabled, false, 'a pending order type is no rule');
});

test('a product without size variations offers Regular only', () => {
  const { productSelect, sizeSelect } = loadForm({ data: DATA });
  productSelect.value = '1';
  change(productSelect);

  assert.deepStrictEqual(labels(sizeSelect), [
    { value: 'none', label: 'Regular', disabled: false },
  ]);
  assert.strictEqual(sizeSelect.value, 'none');
});

// ── Order Type dropdown ─────────────────────────────────────────────────────

test('an order type with an active rule is disabled for the chosen size', () => {
  const { productSelect, sizeSelect, orderTypeSelect } = loadForm({ data: DATA });
  productSelect.value = '2';
  change(productSelect);
  sizeSelect.value = 'medium';
  change(sizeSelect);

  const dineIn = option(orderTypeSelect, 'dine_in');
  assert.strictEqual(dineIn.disabled, true);
  assert.strictEqual(dineIn.textContent, 'Dine-in — Has Rule');
  assert.strictEqual(orderTypeSelect.value, 'takeout',
    'the free order type is chosen');
});

test('an order type with a pending proposal is disabled and labelled', () => {
  const { productSelect, sizeSelect, orderTypeSelect } = loadForm({ data: DATA });
  productSelect.value = '2';
  change(productSelect);
  sizeSelect.value = 'large';
  change(sizeSelect);

  const dineIn = option(orderTypeSelect, 'dine_in');
  assert.strictEqual(dineIn.disabled, true);
  assert.strictEqual(dineIn.textContent, 'Dine-in — Pending');
});

test('a free order type stays selectable with no status label', () => {
  const { productSelect, sizeSelect, orderTypeSelect } = loadForm({ data: DATA });
  productSelect.value = '2';
  change(productSelect);
  sizeSelect.value = 'large';
  change(sizeSelect);

  const takeout = option(orderTypeSelect, 'takeout');
  assert.strictEqual(takeout.disabled, false);
  assert.strictEqual(takeout.textContent, 'Takeout');
});

test('changing the size refreshes the order type options', () => {
  const { productSelect, sizeSelect, orderTypeSelect } = loadForm({ data: DATA });
  productSelect.value = '2';
  change(productSelect);

  sizeSelect.value = 'medium';
  change(sizeSelect);
  assert.deepStrictEqual(
    labels(orderTypeSelect).map((o) => o.disabled), [true, false],
  );

  sizeSelect.value = 'large';
  change(sizeSelect);
  assert.deepStrictEqual(
    labels(orderTypeSelect).map((o) => o.disabled), [true, false],
  );
  assert.strictEqual(option(orderTypeSelect, 'dine_in').textContent,
    'Dine-in — Pending', 'the new size uses its own statuses');

  sizeSelect.value = 'small';
  change(sizeSelect);
  // Small is complete, so the next free size takes over.
  assert.strictEqual(sizeSelect.value, 'medium');
  assert.strictEqual(orderTypeSelect.value, 'takeout');
});

// ── Product changes ─────────────────────────────────────────────────────────

test('changing the product recalculates both dropdowns and clears values', () => {
  const { productSelect, sizeSelect, orderTypeSelect } = loadForm({ data: DATA });
  productSelect.value = '2';
  change(productSelect);
  sizeSelect.value = 'medium';
  change(sizeSelect);
  assert.strictEqual(orderTypeSelect.value, 'takeout');

  productSelect.value = '1';
  change(productSelect);

  assert.deepStrictEqual(labels(sizeSelect), [
    { value: 'none', label: 'Regular', disabled: false },
  ]);
  assert.deepStrictEqual(labels(orderTypeSelect), [
    { value: 'dine_in', label: 'Dine-in', disabled: false },
    { value: 'takeout', label: 'Takeout', disabled: false },
  ]);
  assert.strictEqual(orderTypeSelect.value, 'dine_in',
    'a leftover order type is not kept');
});

test('the Add form starts with no product and both dependent placeholders', () => {
  const { productSelect, sizeSelect, orderTypeSelect, note } = loadForm({
    data: DATA,
  });

  assert.strictEqual(productSelect.value, '',
    'the script never picks the first product');
  assert.deepStrictEqual(labels(sizeSelect), [
    { value: '', label: '— Select a size —', disabled: false },
  ]);
  assert.strictEqual(sizeSelect.value, '');
  assert.deepStrictEqual(labels(orderTypeSelect), [
    { value: '', label: '— Select an order type —', disabled: false },
  ]);
  assert.strictEqual(orderTypeSelect.value, '');
  assert.strictEqual(note.hidden, true);
});

test('with no product selected the size and order type stay on placeholders', () => {
  const { sizeSelect, orderTypeSelect } = loadForm({ data: DATA });

  assert.strictEqual(sizeSelect.disabled, false);
  assert.strictEqual(sizeSelect.value, '');
  assert.deepStrictEqual(
    labels(orderTypeSelect).map((o) => o.label),
    ['— Select an order type —'],
  );
});

test('selecting a product after load still fills Size and Order Type', () => {
  const { productSelect, sizeSelect, orderTypeSelect } = loadForm({
    data: DATA,
  });
  productSelect.value = '2';
  change(productSelect);

  assert.strictEqual(sizeSelect.value, 'medium');
  assert.strictEqual(orderTypeSelect.value, 'takeout');
});

// ── Edit form and server-rendered selections ────────────────────────────────

test('an edit form keeps its own combination selectable', () => {
  // The server leaves the rule being edited out of the data, so its own
  // combination has no status and stays free.
  const { sizeSelect, orderTypeSelect, note } = loadForm({
    mode: 'edit',
    product: '2',
    size: 'medium',
    orderType: 'dine_in',
    data: {
      '2': product({
        name: 'Soda',
        hasSizes: true,
        sizes: [size('small', 'Small'), size('medium', 'Medium')],
        combos: { 'small:dine_in': 'has_rule', 'small:takeout': 'has_rule' },
      }),
    },
  });

  assert.strictEqual(sizeSelect.value, 'medium');
  assert.strictEqual(option(sizeSelect, 'medium').disabled, false);
  assert.strictEqual(orderTypeSelect.value, 'dine_in');
  assert.strictEqual(option(orderTypeSelect, 'dine_in').disabled, false);
  assert.strictEqual(note.hidden, true);
});

test('a rendered selection is kept even when its combination is taken', () => {
  const { sizeSelect, orderTypeSelect, note } = loadForm({
    mode: 'edit',
    product: '2',
    size: 'medium',
    orderType: 'dine_in',
    data: DATA,
  });

  assert.strictEqual(sizeSelect.value, 'medium');
  assert.strictEqual(orderTypeSelect.value, 'dine_in');
  assert.strictEqual(option(orderTypeSelect, 'dine_in').disabled, false);
  assert.strictEqual(option(orderTypeSelect, 'dine_in').textContent,
    'Dine-in — Has Rule');
  assert.strictEqual(note.hidden, false);
});

test('a fully configured product shows the reason in the note', () => {
  const { note } = loadForm({
    product: '2',
    data: {
      '2': product({ name: 'Soda', hasSizes: true, fullyConfigured: true }),
    },
  });

  assert.strictEqual(note.hidden, false);
  assert.match(note.textContent, /every size and every order type/);
});

test('no note is shown for a free combination', () => {
  const { sizeSelect, orderTypeSelect, note, hint } = loadForm({
    product: '2', data: DATA,
  });
  sizeSelect.value = 'large';
  change(sizeSelect);
  orderTypeSelect.value = 'takeout';
  change(orderTypeSelect);

  assert.strictEqual(note.hidden, true);
  assert.strictEqual(note.textContent, '');
  assert.strictEqual(hint.hidden, true);
});

test('a product without size variations shows the Regular hint', () => {
  const { hint } = loadForm({ product: '1', data: DATA });
  assert.strictEqual(hint.hidden, false);
  assert.match(hint.textContent, /Regular/);
});

// ── Automatic selection ─────────────────────────────────────────────────────

test('a partly configured product picks the first free size and order type', () => {
  const { productSelect, sizeSelect, orderTypeSelect } = loadForm({ data: DATA });
  productSelect.value = '2';
  change(productSelect);

  assert.strictEqual(sizeSelect.value, 'medium',
    'Small is complete, so Medium is chosen');
  assert.strictEqual(orderTypeSelect.value, 'takeout',
    'Dine-in is taken for Medium, so Takeout is chosen');
  assert.notStrictEqual(sizeSelect.value, '',
    'the form never starts on a placeholder');
});

test('every complete size is skipped', () => {
  const data = {
    '2': product({
      name: 'Soda',
      hasSizes: true,
      sizes: [size('small', 'Small'), size('medium', 'Medium'),
        size('large', 'Large')],
      combos: {
        'small:dine_in': 'has_rule',
        'small:takeout': 'has_rule',
        'medium:dine_in': 'has_rule',
        'medium:takeout': 'has_rule',
      },
    }),
  };
  const { productSelect, sizeSelect, orderTypeSelect } = loadForm({ data });
  productSelect.value = '2';
  change(productSelect);

  assert.strictEqual(sizeSelect.value, 'large');
  assert.strictEqual(orderTypeSelect.value, 'dine_in');
});

test('a product with no rules picks its first size and first order type', () => {
  const open = product({
    name: 'Open',
    hasSizes: true,
    sizes: [size('small', 'Small'), size('medium', 'Medium')],
  });
  const { productSelect, sizeSelect, orderTypeSelect } = loadForm({
    data: { '3': open },
  });
  productSelect.value = '3';
  change(productSelect);

  assert.strictEqual(sizeSelect.value, 'small');
  assert.strictEqual(orderTypeSelect.value, 'dine_in');
});

test('a product without size variations picks Regular automatically', () => {
  const meal = product({
    name: 'Rice Meal',
    combos: { 'none:dine_in': 'has_rule' },
  });
  const { productSelect, sizeSelect, orderTypeSelect } = loadForm({
    data: { '1': meal },
  });
  productSelect.value = '1';
  change(productSelect);

  assert.strictEqual(sizeSelect.value, 'none');
  assert.strictEqual(orderTypeSelect.value, 'takeout',
    'Dine-in is taken, so Takeout is chosen');
});

test('a size with one free order type stays selectable and is chosen', () => {
  const { productSelect, sizeSelect } = loadForm({ data: DATA });
  productSelect.value = '2';
  change(productSelect);

  assert.strictEqual(option(sizeSelect, 'medium').disabled, false);
  assert.strictEqual(option(sizeSelect, 'large').disabled, false);
});

test('a complete chosen size moves to the next free size', () => {
  const data = {
    '2': product({
      name: 'Soda',
      hasSizes: true,
      sizes: [size('small', 'Small'), size('medium', 'Medium'),
        size('large', 'Large')],
      combos: {
        'small:dine_in': 'has_rule',
        'small:takeout': 'has_rule',
        'medium:dine_in': 'has_rule',
        'medium:takeout': 'has_rule',
        'large:dine_in': 'pending',
      },
    }),
  };
  const { productSelect, sizeSelect, orderTypeSelect } = loadForm({ data });
  productSelect.value = '2';
  change(productSelect);
  assert.strictEqual(sizeSelect.value, 'large',
    'Small and Medium are complete');

  // A complete size cannot offer an order type, so the next free size takes
  // over at once.
  sizeSelect.value = 'medium';
  change(sizeSelect);

  assert.strictEqual(sizeSelect.value, 'large');
  assert.strictEqual(orderTypeSelect.value, 'takeout');
});

test('a fully configured product stays disabled and explains it', () => {
  const data = {
    '2': product({
      name: 'Soda',
      hasSizes: true,
      fullyConfigured: true,
      sizes: [size('small', 'Small')],
      combos: {
        'small:dine_in': 'has_rule',
        'small:takeout': 'has_rule',
      },
    }),
  };
  const { productSelect, sizeSelect, orderTypeSelect, note } = loadForm({
    product: '2', data, disabledProducts: ['2'],
  });

  assert.strictEqual(option(productSelect, '2').disabled, true,
    'the script never enables a disabled product');
  assert.strictEqual(sizeSelect.value, '',
    'no complete size is selected');
  assert.strictEqual(note.hidden, false);
  assert.match(note.textContent, /every size and every order type/);
});

test('a product with no free combination shows a clear message', () => {
  const data = {
    '2': product({
      name: 'Soda',
      hasSizes: true,
      sizes: [size('small', 'Small')],
      combos: {
        'small:dine_in': 'pending',
        'small:takeout': 'pending',
      },
    }),
  };
  const { sizeSelect, orderTypeSelect, note } = loadForm({
    product: '2', data,
  });

  assert.strictEqual(sizeSelect.value, '',
    'no complete size is selected');
  assert.deepStrictEqual(
    labels(orderTypeSelect).map((o) => o.label),
    ['— Select an order type —'],
    'with no size chosen, no order type is selected',
  );
  assert.strictEqual(note.hidden, false);
  assert.match(note.textContent, /No available size and order type/);
});

test('the availability message clears when an available product is chosen', () => {
  const data = {
    '1': MEAL,
    '2': product({
      name: 'Soda',
      hasSizes: true,
      sizes: [size('small', 'Small')],
      combos: {
        'small:dine_in': 'has_rule',
        'small:takeout': 'pending',
      },
    }),
  };
  const { productSelect, sizeSelect, orderTypeSelect, note } = loadForm({
    product: '2', data,
  });
  assert.strictEqual(note.hidden, false);

  productSelect.value = '1';
  change(productSelect);

  assert.strictEqual(note.hidden, true);
  assert.strictEqual(note.textContent, '');
  assert.strictEqual(sizeSelect.value, 'none');
  assert.strictEqual(orderTypeSelect.value, 'dine_in');
});
