/**
 * Tests for dashboard low-stock initial seeding (audit finding C6).
 *
 * Run with:  node --test static/js/tests/dashboard-low-stock.test.js
 *
 * C6: The first low-stock change may be swallowed because the initial
 * low-stock IDs are not seeded.
 *
 * These tests verify that lastLowStockIds is correctly initialized from
 * server-rendered data using Django's json_script filter, distinguishing
 * between three states: widget failure (null), empty list (empty Set),
 * and populated list (Set with IDs).
 *
 * No npm dependencies: node:test + node:assert only. The seeding logic is
 * extracted as a pure function so it can be tested without rendering the full
 * dashboard template.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');

// ── Test Harness ────────────────────────────────────────────────────────────

/**
 * Create a minimal fake DOM with a script tag containing JSON data.
 * @param {string} jsonContent - The JSON string to place in the script tag
 * @param {boolean} includeScript - Whether to include the script tag at all
 * @returns {Object} - Fake document object
 */
function createDOM(jsonContent, includeScript = true) {
  const elements = {};

  if (includeScript) {
    elements['initial-low-stock-data'] = {
      textContent: jsonContent,
    };
  }

  return {
    getElementById(id) {
      return elements[id] || null;
    },
  };
}

/**
 * Extract the seeding logic from templates/dashboard/index.html as a testable function.
 * This mirrors the actual IIFE that runs at page load.
 *
 * @param {Object} document - The fake DOM document
 * @param {boolean} widgetFailed - Simulates {% if 'ingredient_low_stock' in widget_errors %}
 * @returns {Set|null} - The initialized lastLowStockIds (Set or null)
 */
function initializeLastLowStockIds(document, widgetFailed = false) {
  // If widget failed, return null immediately (server couldn't retrieve data)
  if (widgetFailed) {
    return null;
  }

  // Try to parse the JSON data from the script tag
  const scriptEl = document.getElementById('initial-low-stock-data');
  if (!scriptEl) {
    console.warn('initial-low-stock-data script element not found');
    return null;
  }

  try {
    const initial = JSON.parse(scriptEl.textContent);

    // If initial is not an array, something went wrong
    if (!Array.isArray(initial)) {
      console.warn('initial-low-stock-data is not an array:', initial);
      return null;
    }

    // Filter out entries with null/missing/undefined pk, then convert valid IDs to strings
    return new Set(
      initial
        .filter(function(i) {
          return i && i.pk !== null && i.pk !== undefined;
        })
        .map(function(i) {
          return String(i.pk);
        })
    );
  } catch (err) {
    console.warn('Failed to parse initial-low-stock-data:', err);
    return null;
  }
}

// ── C6 Regression Tests ─────────────────────────────────────────────────────

test('C6: initial seed with items creates a populated Set', () => {
  const jsonData = JSON.stringify([
    { pk: 1, name: 'Flour', current: 50, low_threshold: 100 },
    { pk: 2, name: 'Sugar', current: 20, low_threshold: 50 },
    { pk: 3, name: 'Butter', current: 10, low_threshold: 25 }
  ]);

  const document = createDOM(jsonData);
  const result = initializeLastLowStockIds(document, false);

  assert.ok(result instanceof Set, 'result should be a Set');
  assert.strictEqual(result.size, 3, 'Set should contain 3 IDs');
  assert.ok(result.has('1'), 'Set should contain ID "1"');
  assert.ok(result.has('2'), 'Set should contain ID "2"');
  assert.ok(result.has('3'), 'Set should contain ID "3"');
});

test('C6: empty list baseline creates an empty Set (not null)', () => {
  const jsonData = JSON.stringify([]);

  const document = createDOM(jsonData);
  const result = initializeLastLowStockIds(document, false);

  assert.ok(result instanceof Set, 'result should be a Set, not null');
  assert.strictEqual(result.size, 0, 'Set should be empty');

  // An empty Set is NOT the same as null - null means "failed", empty Set means "no low stock items"
  assert.notStrictEqual(result, null, 'empty list should produce empty Set, not null');
});

test('C6: widget failure defers to polling (returns null)', () => {
  const jsonData = JSON.stringify([
    { pk: 1, name: 'Flour', current: 50, low_threshold: 100 }
  ]);

  const document = createDOM(jsonData);
  const result = initializeLastLowStockIds(document, true); // widgetFailed=true

  assert.strictEqual(result, null, 'widget failure should return null');
});

test('C6: missing script element returns null with warning', () => {
  const document = createDOM('', false); // no script tag

  const warnings = [];
  const originalWarn = console.warn;
  console.warn = (...args) => warnings.push(args.join(' '));

  const result = initializeLastLowStockIds(document, false);

  console.warn = originalWarn;

  assert.strictEqual(result, null, 'missing script element should return null');
  assert.strictEqual(warnings.length, 1, 'should log one warning');
  assert.match(warnings[0], /not found/, 'warning should mention "not found"');
});

test('C6: malformed JSON returns null with warning', () => {
  const document = createDOM('{ this is not valid JSON }');

  const warnings = [];
  const originalWarn = console.warn;
  console.warn = (...args) => warnings.push(args.join(' '));

  const result = initializeLastLowStockIds(document, false);

  console.warn = originalWarn;

  assert.strictEqual(result, null, 'malformed JSON should return null');
  assert.strictEqual(warnings.length, 1, 'should log one warning');
  assert.match(warnings[0], /Failed to parse/, 'warning should mention parse failure');
});

test('C6: non-array JSON returns null with warning', () => {
  const jsonData = JSON.stringify({ error: 'unexpected format' });
  const document = createDOM(jsonData);

  const warnings = [];
  const originalWarn = console.warn;
  console.warn = (...args) => warnings.push(args.join(' '));

  const result = initializeLastLowStockIds(document, false);

  console.warn = originalWarn;

  assert.strictEqual(result, null, 'non-array JSON should return null');
  assert.strictEqual(warnings.length, 1, 'should log one warning');
  assert.match(warnings[0], /not an array/, 'warning should mention "not an array"');
});

test('C6: items without pk are ignored', () => {
  const jsonData = JSON.stringify([
    { pk: 1, name: 'Flour' },
    { name: 'Sugar' },            // missing pk
    { pk: null, name: 'Butter' }, // null pk
    { pk: 2, name: 'Eggs' }
  ]);

  const document = createDOM(jsonData);
  const result = initializeLastLowStockIds(document, false);

  assert.ok(result instanceof Set, 'result should be a Set');
  assert.strictEqual(result.size, 2, 'Set should contain only entries with valid pk');
  assert.ok(result.has('1'), 'Set should contain ID "1"');
  assert.ok(result.has('2'), 'Set should contain ID "2"');
  assert.ok(!result.has('null'), 'Set should not contain the string "null"');
  assert.ok(!result.has('undefined'), 'Set should not contain the string "undefined"');

  // KDMPoll.addedIds also filters null/undefined pk on incoming polling items,
  // so a poll arriving with pk:null is not treated as a new item.
  const KDMPoll = require('../polling.js');
  const pollingItems = [
    { pk: null, name: 'Butter' }, // filtered by addedIds
    { pk: 3, name: 'Oil' }        // new valid item
  ];
  const added = KDMPoll.addedIds(result, pollingItems);
  assert.strictEqual(added.length, 1, 'Only the item with a valid pk is detected as new');
  assert.strictEqual(added[0].pk, 3, 'The new item is Oil with pk=3');
});

test('C6: numeric IDs are converted to strings', () => {
  const jsonData = JSON.stringify([
    { pk: 42, name: 'Flour' }
  ]);

  const document = createDOM(jsonData);
  const result = initializeLastLowStockIds(document, false);

  assert.ok(result instanceof Set, 'result should be a Set');
  assert.strictEqual(result.size, 1, 'Set should contain 1 ID');
  assert.ok(result.has('42'), 'Set should contain ID "42" as a string');
  assert.ok(!result.has(42), 'Set should NOT contain numeric 42');
});

// ── Integration with KDMPoll.addedIds ───────────────────────────────────────

const KDMPoll = require('../polling.js');

test('C6: seeded Set with items → first poll returns empty array (silent seed)', () => {
  const jsonData = JSON.stringify([
    { pk: 1, name: 'Flour', current: 50, low_threshold: 100 },
    { pk: 2, name: 'Sugar', current: 20, low_threshold: 50 }
  ]);

  const document = createDOM(jsonData);
  const lastLowStockIds = initializeLastLowStockIds(document, false);

  // First poll returns the same items
  const firstPollItems = [
    { pk: 1, name: 'Flour', current: 50, low_threshold: 100 },
    { pk: 2, name: 'Sugar', current: 20, low_threshold: 50 }
  ];

  const added = KDMPoll.addedIds(lastLowStockIds, firstPollItems);

  assert.deepStrictEqual(added, [], 'no items should be announced on first poll');
});

test('C6: seeded Set → second poll with new item announces only the new item', () => {
  const jsonData = JSON.stringify([
    { pk: 1, name: 'Flour', current: 50, low_threshold: 100 }
  ]);

  const document = createDOM(jsonData);
  let lastLowStockIds = initializeLastLowStockIds(document, false);

  // First poll (same items, silent)
  const firstPollItems = [
    { pk: 1, name: 'Flour', current: 50, low_threshold: 100 }
  ];

  let added = KDMPoll.addedIds(lastLowStockIds, firstPollItems);
  assert.deepStrictEqual(added, [], 'first poll should be silent');

  // Update lastLowStockIds (simulating what announceNewLowStock does)
  lastLowStockIds = new Set(firstPollItems.map(i => String(i.pk)));

  // Second poll with a new low-stock item
  const secondPollItems = [
    { pk: 1, name: 'Flour', current: 50, low_threshold: 100 },
    { pk: 2, name: 'Sugar', current: 15, low_threshold: 50 } // newly low
  ];

  added = KDMPoll.addedIds(lastLowStockIds, secondPollItems);

  assert.strictEqual(added.length, 1, 'should announce exactly one new item');
  assert.strictEqual(added[0].pk, 2, 'should announce item with pk=2');
  assert.strictEqual(added[0].name, 'Sugar', 'should announce Sugar');
});

test('C6: empty Set baseline → first poll with new item announces it', () => {
  const jsonData = JSON.stringify([]); // no low-stock items initially

  const document = createDOM(jsonData);
  const lastLowStockIds = initializeLastLowStockIds(document, false);

  assert.ok(lastLowStockIds instanceof Set, 'should be a Set');
  assert.strictEqual(lastLowStockIds.size, 0, 'should be empty');

  // First poll with a newly low item
  const firstPollItems = [
    { pk: 1, name: 'Flour', current: 50, low_threshold: 100 }
  ];

  const added = KDMPoll.addedIds(lastLowStockIds, firstPollItems);

  assert.strictEqual(added.length, 1, 'should announce the newly low item');
  assert.strictEqual(added[0].pk, 1, 'should announce item with pk=1');
});

test('C6: null seed (widget failure) → first poll acts as silent seed', () => {
  const document = createDOM('[]');
  const lastLowStockIds = initializeLastLowStockIds(document, true); // widgetFailed=true

  assert.strictEqual(lastLowStockIds, null, 'widget failure should return null');

  // First poll with low-stock items
  const firstPollItems = [
    { pk: 1, name: 'Flour', current: 50, low_threshold: 100 },
    { pk: 2, name: 'Sugar', current: 20, low_threshold: 50 }
  ];

  const added = KDMPoll.addedIds(lastLowStockIds, firstPollItems);

  assert.deepStrictEqual(added, [],
    'when lastLowStockIds is null, first poll should be silent seed (audit finding C6 original behavior)');
});

// ── Edge Cases ──────────────────────────────────────────────────────────────

test('C6: whitespace-only script element returns null', () => {
  const document = createDOM('   \n\t  ');

  const warnings = [];
  const originalWarn = console.warn;
  console.warn = (...args) => warnings.push(args.join(' '));

  const result = initializeLastLowStockIds(document, false);

  console.warn = originalWarn;

  assert.strictEqual(result, null, 'whitespace-only JSON should return null');
  assert.strictEqual(warnings.length, 1, 'should log parse failure warning');
});

test('C6: script tag textContent is read directly (json_script does not HTML-encode pks)', () => {
  // Django's json_script filter encodes unsafe HTML characters in string values,
  // but numeric pk values are never encoded — they are stored verbatim in textContent.
  // This test verifies the happy path for the common case.
  const items = [
    { pk: 1, name: 'Flour', current: 50, low_threshold: 100 }
  ];
  const document = createDOM(JSON.stringify(items));

  const result = initializeLastLowStockIds(document, false);

  assert.ok(result instanceof Set, 'result should be a Set');
  assert.strictEqual(result.size, 1, 'Set should contain 1 ID');
  assert.ok(result.has('1'), 'Set should contain ID "1"');
});

test('C6: duplicate pks in initial data result in unique Set entries', () => {
  const jsonData = JSON.stringify([
    { pk: 1, name: 'Flour' },
    { pk: 2, name: 'Sugar' },
    { pk: 1, name: 'Flour (duplicate)' } // duplicate pk
  ]);

  const document = createDOM(jsonData);
  const result = initializeLastLowStockIds(document, false);

  assert.ok(result instanceof Set, 'result should be a Set');
  assert.strictEqual(result.size, 2, 'Set should contain only unique IDs');
  assert.ok(result.has('1'), 'Set should contain ID "1"');
  assert.ok(result.has('2'), 'Set should contain ID "2"');
});

test('C6: very large initial dataset is handled correctly', () => {
  const largeDataset = Array.from({ length: 1000 }, (_, i) => ({
    pk: i + 1,
    name: `Ingredient ${i + 1}`,
    current: 50,
    low_threshold: 100
  }));

  const jsonData = JSON.stringify(largeDataset);
  const document = createDOM(jsonData);
  const result = initializeLastLowStockIds(document, false);

  assert.ok(result instanceof Set, 'result should be a Set');
  assert.strictEqual(result.size, 1000, 'Set should contain 1000 IDs');
  assert.ok(result.has('1'), 'Set should contain first ID');
  assert.ok(result.has('500'), 'Set should contain middle ID');
  assert.ok(result.has('1000'), 'Set should contain last ID');
});
