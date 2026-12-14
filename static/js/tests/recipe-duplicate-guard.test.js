/**
 * Tests for the duplicate-recipe guard in static/js/recipe-form.js.
 *
 * The guard now owns one Product + Size configuration. Dine-in and takeout
 * share the recipe, so there is no order-type control.
 *
 * These reproduce the browser path that broke: the script runs on page load
 * while the Size field is still blank, so the guard must fall back to a
 * product's only possible size (the same rule the server uses when rendering
 * the disabled options) instead of stripping every "Already has recipe" badge.
 *
 * Run with:  node --test static/js/tests/recipe-duplicate-guard.test.js
 * No npm dependencies: node:test + node:assert only.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'recipe-form.js'), 'utf8',
);

const STATUS = 'Already has recipe';

function makeElement(tag) {
  const attrs = {};
  const classes = new Set();
  const listeners = {};
  const el = {
    tagName: String(tag).toUpperCase(),
    id: '',
    className: '',
    hidden: false,
    disabled: false,
    required: false,
    children: [],
    parentNode: null,
    selectedIndex: 0,
    dataset: {},
    classList: {
      add(name) { classes.add(name); },
      remove(name) { classes.delete(name); },
      contains(name) { return classes.has(name); },
    },
    setAttribute(name, value) {
      attrs[name] = String(value);
      if (name === 'id') el.id = String(value);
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
    removeChild(child) {
      const index = el.children.indexOf(child);
      if (index >= 0) el.children.splice(index, 1);
      child.parentNode = null;
      return child;
    },
    select() {},
    _listeners: listeners,
  };

  Object.defineProperty(el, 'textContent', {
    get() { return el._text || ''; },
    set(value) {
      el._text = String(value);
      el.children.length = 0;
    },
  });

  // `sizeSelect.innerHTML = ''` in the size-control code.
  Object.defineProperty(el, 'innerHTML', {
    get() { return el._html || ''; },
    set(value) {
      el._html = String(value);
      if (value === '') el.children.length = 0;
    },
  });

  if (String(tag).toLowerCase() === 'select') {
    Object.defineProperty(el, 'options', {
      get() {
        return el.children.filter((child) => child.tagName === 'OPTION');
      },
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

/** Size select seeded with the server-rendered choices (blank selected). */
function makeSizeSelect() {
  const select = makeElement('select');
  select.id = 'id_size';
  select.appendChild(makeOption('', '---------'));
  [['none', 'Regular'], ['small', 'Small'], ['medium', 'Medium'],
    ['large', 'Large'], ['hot', 'Hot']].forEach(([value, label]) => {
    select.appendChild(makeOption(value, label));
  });
  select.selectedIndex = 0;
  return select;
}

function makeProductSelect(products, selectedValue) {
  const select = makeElement('select');
  select.id = 'id_product';
  select.appendChild(makeOption('', '---------'));
  products.forEach(({ value, label }) => select.appendChild(makeOption(value, label)));
  select.value = selectedValue || '';
  return select;
}

function jsonScript(id, value) {
  const el = makeElement('script');
  el.id = id;
  el.textContent = JSON.stringify(value);
  return el;
}

/**
 * Boot recipe-form.js against a fake page.
 *
 * `options.size` / `options.product` seed the form the way the server would,
 * and `options.guard` is the duplicate_guard_data JSON.
 */
function loadForm(options) {
  const opts = options || {};
  const products = opts.products || [
    { value: '1', label: 'Single Size' },
    { value: '2', label: 'Sized Food' },
    { value: '3', label: 'Free Product' },
  ];

  const productSelect = makeProductSelect(products, opts.product);
  const sizeSelect = makeSizeSelect();
  if (opts.size) sizeSelect.value = opts.size;

  const sizeWrap = makeElement('div');
  sizeWrap.id = 'recipe-size-select-wrap';
  const sizeFixed = makeElement('div');
  sizeFixed.id = 'recipe-size-fixed';
  const sizeHint = makeElement('div');
  sizeHint.id = 'recipe-size-fixed-hint';
  const note = makeElement('div');
  note.id = 'recipe-duplicate-note';
  note.hidden = true;
  const sizeNote = makeElement('div');
  sizeNote.id = 'recipe-size-note';
  sizeNote.hidden = true;
  const submit = makeElement('button');
  submit.id = 'recipe-submit';
  const submitDisabled = [];
  Object.defineProperty(submit, 'disabled', {
    get() { return submitDisabled[0] || false; },
    set(value) { submitDisabled[0] = !!value; },
  });

  const byId = {
    'id_product': productSelect,
    'id_size': sizeSelect,
    'recipe-size-select-wrap': sizeWrap,
    'recipe-size-fixed': sizeFixed,
    'recipe-size-fixed-hint': sizeHint,
    'recipe-duplicate-note': note,
    'recipe-size-note': sizeNote,
    'recipe-submit': submit,
    'recipe-product-size-flags': jsonScript(
      'recipe-product-size-flags',
      opts.flags || { '1': false, '2': true, '3': false },
    ),
    'recipe-size-options': jsonScript(
      'recipe-size-options',
      opts.sizeOptions || {},
    ),
    'recipe-duplicate-guard': jsonScript(
      'recipe-duplicate-guard', opts.guard,
    ),
  };

  const document = {
    getElementById(id) { return byId[id] || null; },
    createElement: makeElement,
  };

  vm.runInNewContext(SOURCE, { document, console, JSON, Array, String });

  const byValue = {};
  productSelect.options.forEach((option) => {
    if (option.value) byValue[option.value] = option;
  });

  return { productSelect, sizeSelect, note, sizeNote, submit, byValue };
}

function change(el) {
  el.dispatchEvent({ type: 'change' });
}

function guardData(overrides) {
  return Object.assign({
    enabled: true,
    configs: {},
    sizes: {
      '1': ['none'],
      '2': ['none', 'small', 'medium', 'large', 'hot'],
      '3': ['none'],
    },
    sizeLabels: {
      none: 'Regular', small: 'Small', medium: 'Medium', large: 'Large',
      hot: 'Hot',
    },
    statusLabel: STATUS,
    partialLabel: 'Partially configured',
    availableLabel: 'Available',
    activeStatuses: ['draft', 'pending', 'approved'],
  }, overrides || {});
}

function optionByValue(select, value) {
  return select.options.find((option) => option.value === value);
}

// ── Initial render ─────────────────────────────────────────────────────────

test('on load a single-size product with a live recipe is disabled and labelled', () => {
  const { byValue } = loadForm({
    guard: guardData({
      configs: {
        '1': [{ size: 'none', revision: 2, status: 'approved' }],
      },
    }),
  });

  assert.strictEqual(byValue['1'].disabled, true);
  assert.strictEqual(byValue['1'].getAttribute('data-status'), STATUS);
  assert.match(byValue['1'].textContent, /Already has recipe$/);
});

test('one occupied size labels a sized product Partially configured', () => {
  const { byValue } = loadForm({
    guard: guardData({
      configs: {
        '2': [{ size: 'medium', revision: 1, status: 'approved' }],
      },
    }),
  });

  assert.strictEqual(byValue['2'].disabled, false,
    'other sizes remain available');
  assert.strictEqual(byValue['2'].getAttribute('data-status'),
    'Partially configured');
  assert.strictEqual(byValue['2'].textContent,
    'Sized Food — Partially configured');
});

test('products with no recipe are labelled Available', () => {
  const { byValue } = loadForm({
    guard: guardData({
      configs: {
        '1': [{ size: 'none', revision: 1, status: 'approved' }],
      },
    }),
  });

  assert.strictEqual(byValue['3'].disabled, false);
  assert.strictEqual(byValue['3'].getAttribute('data-status'), 'Available');
  assert.strictEqual(byValue['3'].textContent, 'Free Product — Available');
});

// ── Reacting to Size changes ───────────────────────────────────────────────

test('the product label stays consistent when Size changes', () => {
  const { sizeSelect, byValue } = loadForm({
    guard: guardData({
      configs: {
        '2': [{ size: 'medium', revision: 1, status: 'approved' }],
      },
    }),
  });
  assert.strictEqual(byValue['2'].getAttribute('data-status'),
    'Partially configured');

  sizeSelect.value = 'medium';
  change(sizeSelect);
  assert.strictEqual(byValue['2'].disabled, false,
    'Small/Large are still free, so the product must stay selectable');
  assert.strictEqual(byValue['2'].getAttribute('data-status'),
    'Partially configured',
    'a current exact conflict must not change the product-wide status');

  sizeSelect.value = 'large';
  change(sizeSelect);
  assert.strictEqual(byValue['2'].disabled, false);
  assert.strictEqual(byValue['2'].textContent,
    'Sized Food — Partially configured',
    'the original label is restored, not duplicated');
});

// ── Size dropdown availability ─────────────────────────────────────────────

test('the taken size is blocked and the free sizes are available', () => {
  const { sizeSelect } = loadForm({
    product: '2',
    guard: guardData({
      configs: {
        '2': [{ size: 'medium', revision: 1, status: 'approved' }],
      },
    }),
  });

  const small = optionByValue(sizeSelect, 'small');
  const medium = optionByValue(sizeSelect, 'medium');
  const large = optionByValue(sizeSelect, 'large');

  assert.strictEqual(small.getAttribute('data-status'), 'Available');
  assert.strictEqual(small.disabled, false);
  assert.strictEqual(medium.getAttribute('data-status'), STATUS);
  assert.strictEqual(medium.disabled, true);
  assert.match(medium.textContent, /Already has recipe$/);
  assert.strictEqual(large.getAttribute('data-status'), 'Available');
  assert.strictEqual(large.disabled, false);
});

test('the currently selected size is never disabled and shows a note', () => {
  const { sizeSelect, sizeNote, submit } = loadForm({
    product: '2',
    size: 'medium',
    guard: guardData({
      configs: {
        '2': [{ size: 'medium', revision: 2, status: 'approved' }],
      },
    }),
  });

  const medium = optionByValue(sizeSelect, 'medium');
  assert.strictEqual(medium.disabled, false,
    'the user must be able to move away from the selected size');
  assert.strictEqual(medium.getAttribute('data-status'), STATUS);
  assert.strictEqual(sizeNote.hidden, false);
  assert.match(sizeNote.textContent, /Medium/);
  assert.match(sizeNote.textContent, /Choose another size/);
  assert.strictEqual(submit.disabled, true);
});

test('the selected product is not disabled but blocks submit with a note', () => {
  const { byValue, note, submit } = loadForm({
    product: '1',
    guard: guardData({
      configs: {
        '1': [{ size: 'none', revision: 2, status: 'approved' }],
      },
    }),
  });

  assert.strictEqual(byValue['1'].disabled, false,
    'the user must be able to move away from it');
  assert.strictEqual(byValue['1'].getAttribute('data-status'), STATUS);
  assert.strictEqual(note.hidden, false);
  assert.match(note.textContent, /every size/);
  assert.match(note.textContent, /New Revision/);
  assert.strictEqual(submit.disabled, true);
});

test('clearing the conflict re-enables submit and hides the note', () => {
  const { sizeSelect, note, submit } = loadForm({
    product: '2',
    size: 'medium',
    guard: guardData({
      configs: {
        '2': [{ size: 'medium', revision: 1, status: 'approved' }],
      },
    }),
  });
  assert.strictEqual(submit.disabled, true);
  assert.strictEqual(note.hidden, false);

  sizeSelect.value = 'large';
  change(sizeSelect);
  assert.strictEqual(submit.disabled, false);
  assert.strictEqual(note.hidden, true);
  assert.strictEqual(note.textContent, '');
});

test('sizes stay available when the product has no live recipe', () => {
  const { sizeSelect, submit } = loadForm({ product: '2', guard: guardData() });

  ['none', 'small', 'medium', 'large', 'hot'].forEach((value) => {
    const option = optionByValue(sizeSelect, value);
    assert.strictEqual(option.getAttribute('data-status'), 'Available');
    assert.strictEqual(option.disabled, false);
  });
  assert.strictEqual(submit.disabled, false);
});

// ── Status filtering ───────────────────────────────────────────────────────

test('retired configurations never block a size', () => {
  const { sizeSelect, submit } = loadForm({
    product: '2',
    size: 'medium',
    guard: guardData({
      configs: {
        '2': [{ size: 'medium', revision: 3, status: 'retired' }],
      },
    }),
  });

  assert.strictEqual(optionByValue(sizeSelect, 'medium').disabled, false);
  assert.strictEqual(
    optionByValue(sizeSelect, 'medium').getAttribute('data-status'), 'Available',
  );
  assert.strictEqual(submit.disabled, false);
});

test('draft, pending and approved configurations all block', () => {
  ['draft', 'pending', 'approved'].forEach((status) => {
    const { sizeSelect } = loadForm({
      product: '2',
      size: 'medium',
      guard: guardData({
        configs: {
          '2': [{ size: 'medium', revision: 1, status }],
        },
      }),
    });

    assert.strictEqual(optionByValue(sizeSelect, 'medium').disabled, false);
    assert.strictEqual(
      optionByValue(sizeSelect, 'medium').getAttribute('data-status'), STATUS,
      status + ' must count as an existing configuration',
    );
  });
});

test('occupancy distinguishes a full product from a partially configured one', () => {
  const { byValue } = loadForm({
    guard: guardData({
      configs: {
        '1': [{ size: 'none', revision: 1, status: 'approved' }],
        '2': [{ size: 'medium', revision: 1, status: 'approved' }],
      },
    }),
  });

  assert.strictEqual(byValue['1'].getAttribute('data-status'),
    'Already has recipe',
    'the only size is occupied');
  assert.strictEqual(byValue['1'].disabled, true);
  assert.strictEqual(byValue['2'].getAttribute('data-status'),
    'Partially configured',
    'only Medium is occupied; other sizes remain');
  assert.strictEqual(byValue['2'].disabled, false,
    'the other sizes remain valid configurations');
});

test('a product is disabled only when every size is taken', () => {
  const taken = ['none', 'small', 'medium', 'large', 'hot'].map((size) => (
    { size, revision: 1, status: 'approved' }
  ));
  const { byValue } = loadForm({
    guard: guardData({ configs: { '2': taken } }),
  });

  assert.strictEqual(byValue['2'].getAttribute('data-status'), STATUS);
  assert.strictEqual(byValue['2'].disabled, true,
    'no size can hold a recipe');
});

test('status labels survive choosing another product', () => {
  const { productSelect, byValue } = loadForm({
    guard: guardData({
      configs: {
        '1': [{ size: 'none', revision: 1, status: 'approved' }],
      },
    }),
  });

  productSelect.value = '3';
  change(productSelect);

  assert.strictEqual(byValue['1'].getAttribute('data-status'), STATUS,
    'switching selection must not clear other products\' labels');
  assert.strictEqual(byValue['1'].textContent, 'Single Size — Already has recipe');
  assert.strictEqual(byValue['2'].getAttribute('data-status'), 'Available');
  assert.strictEqual(byValue['3'].getAttribute('data-status'), 'Available');
});

test('a beverage uses only its priced Medium and Large sizes', () => {
  const products = [{ value: '4', label: 'Priced Drink' }];
  const mediumOnly = loadForm({
    products,
    guard: guardData({
      sizes: { '4': ['medium', 'large'] },
      configs: {
        '4': [{ size: 'medium', revision: 1, status: 'approved' }],
      },
    }),
  });
  assert.strictEqual(mediumOnly.byValue['4'].getAttribute('data-status'),
    'Partially configured');
  assert.strictEqual(mediumOnly.byValue['4'].disabled, false,
    'Large is still free; Regular and Hot are not valid beverage sizes');

  const both = loadForm({
    products,
    guard: guardData({
      sizes: { '4': ['medium', 'large'] },
      configs: {
        '4': [
          { size: 'medium', revision: 1, status: 'approved' },
          { size: 'large', revision: 1, status: 'approved' },
        ],
      },
    }),
  });
  assert.strictEqual(both.byValue['4'].getAttribute('data-status'), STATUS);
  assert.strictEqual(both.byValue['4'].disabled, true);
});

test('an unsized food product uses its Regular size', () => {
  const { byValue } = loadForm({
    guard: guardData({
      configs: {
        '3': [{ size: 'none', revision: 1, status: 'approved' }],
      },
    }),
  });
  assert.strictEqual(byValue['3'].getAttribute('data-status'), STATUS);
  assert.strictEqual(byValue['3'].disabled, true);
});

test('a retired-only history is Available, not Partially configured', () => {
  const { byValue } = loadForm({
    guard: guardData({
      configs: {
        '1': [{ size: 'none', revision: 2, status: 'retired' }],
      },
    }),
  });

  assert.strictEqual(byValue['1'].getAttribute('data-status'), 'Available');
  assert.strictEqual(byValue['1'].disabled, false);
});

test('with no product selected the size dropdown claims no availability', () => {
  const { sizeSelect } = loadForm({
    guard: guardData({
      configs: {
        '1': [{ size: 'none', revision: 1, status: 'approved' }],
      },
    }),
  });

  sizeSelect.options.forEach((option) => {
    assert.strictEqual(option.disabled, false);
    assert.strictEqual(option.getAttribute('data-status'), null);
  });
});

// ── Automatic Size selection on product change ────────────────────────────
//
// Picking a product must not leave a taken default (for example Medium)
// selected. The guard keeps a valid choice and otherwise moves to the first
// free size.

const DRINK_PRICES = {
  small: '₱45.00', medium: '₱55.00', large: '₱65.00',
};

function drinkSizes(values) {
  const options = {};
  options['2'] = {
    beverage: true,
    sizes: values.map((value) => ({
      value,
      label: value.charAt(0).toUpperCase() + value.slice(1),
      price: DRINK_PRICES[value] || '',
    })),
  };
  return options;
}

test('a product with a free default size keeps it', () => {
  const { productSelect, sizeSelect, submit, note } = loadForm({
    sizeOptions: drinkSizes(['medium', 'large']),
    guard: guardData(),
  });

  productSelect.value = '2';
  change(productSelect);

  assert.strictEqual(sizeSelect.value, 'medium');
  assert.strictEqual(note.hidden, true);
  assert.strictEqual(submit.disabled, false);
});

test('a taken default size moves to the first available size', () => {
  const { productSelect, sizeSelect, submit, note } = loadForm({
    sizeOptions: drinkSizes(['medium', 'large']),
    guard: guardData({
      configs: {
        '2': [{ size: 'medium', revision: 1, status: 'approved' }],
      },
    }),
  });

  productSelect.value = '2';
  change(productSelect);

  assert.strictEqual(sizeSelect.value, 'large',
    'Medium is taken, so the next size is chosen');
  assert.strictEqual(optionByValue(sizeSelect, 'large').getAttribute('data-status'),
    'Available');
  assert.strictEqual(note.hidden, true);
  assert.strictEqual(submit.disabled, false);
});

test('a product with no free size keeps the selection and explains it', () => {
  const { productSelect, sizeSelect, note, submit } = loadForm({
    product: '',
    guard: guardData({
      configs: {
        '3': [{ size: 'none', revision: 1, status: 'approved' }],
      },
    }),
  });

  productSelect.value = '3';
  change(productSelect);

  assert.strictEqual(sizeSelect.value, 'none');
  assert.strictEqual(note.hidden, false);
  assert.match(note.textContent, /every size/);
  assert.match(note.textContent, /New Revision/);
  assert.strictEqual(submit.disabled, true);
});

test('a valid manual size choice is kept', () => {
  const { productSelect, sizeSelect, submit } = loadForm({
    sizeOptions: drinkSizes(['medium', 'large', 'small']),
    guard: guardData({
      configs: {
        '2': [{ size: 'medium', revision: 1, status: 'approved' }],
      },
    }),
  });

  productSelect.value = '2';
  change(productSelect);
  assert.strictEqual(sizeSelect.value, 'large');

  sizeSelect.value = 'small';
  change(sizeSelect);
  assert.strictEqual(sizeSelect.value, 'small');
  assert.strictEqual(submit.disabled, false);
});

// ── Price shown in the Product field ──────────────────────────────────────

test('the product field shows the price of the selected size', () => {
  const { byValue } = loadForm({
    product: '2',
    size: 'medium',
    sizeOptions: drinkSizes(['small', 'medium', 'large']),
    guard: guardData(),
  });

  assert.strictEqual(byValue['2'].getAttribute('data-price'), '₱55.00');
  assert.strictEqual(byValue['2'].getAttribute('data-price').includes('('),
    false, 'the size label is not part of the price');
});

test('changing the size updates the displayed price and refreshes the input', () => {
  const { sizeSelect, productSelect, byValue } = loadForm({
    product: '2',
    size: 'medium',
    sizeOptions: drinkSizes(['small', 'medium', 'large']),
    guard: guardData(),
  });

  let refreshes = 0;
  productSelect._searchableApi = { refresh() { refreshes += 1; } };

  sizeSelect.value = 'large';
  change(sizeSelect);
  assert.strictEqual(byValue['2'].getAttribute('data-price'), '₱65.00');
  assert.strictEqual(refreshes, 1);

  sizeSelect.value = 'small';
  change(sizeSelect);
  assert.strictEqual(byValue['2'].getAttribute('data-price'), '₱45.00');
  assert.strictEqual(refreshes, 2);
});

test('the automatic size choice also updates the displayed price', () => {
  const { productSelect, sizeSelect, byValue } = loadForm({
    sizeOptions: drinkSizes(['medium', 'large']),
    guard: guardData({
      configs: {
        '2': [{ size: 'medium', revision: 1, status: 'approved' }],
      },
    }),
  });

  productSelect.value = '2';
  change(productSelect);

  assert.strictEqual(sizeSelect.value, 'large');
  assert.strictEqual(byValue['2'].getAttribute('data-price'), '₱65.00');
});
