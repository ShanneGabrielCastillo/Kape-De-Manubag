/**
 * Tests for static/js/packaging-rule-no-packaging.js.
 *
 * The script hides the Packaging Profile form group and clears its value
 * when "No packaging required" is checked, and shows it again when unchecked.
 * The initial state on page load follows the server-rendered checkbox state.
 *
 * Run with:  node --test static/js/tests/packaging-rule-no-packaging.test.js
 * No npm dependencies: node:test + node:assert only.
 */
'use strict';

const test   = require('node:test');
const assert = require('node:assert');
const fs     = require('node:fs');
const path   = require('node:path');
const vm     = require('node:vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'packaging-rule-no-packaging.js'), 'utf8',
);

// ── Minimal fake DOM ─────────────────────────────────────────────────────────

function makeElement(tag) {
  const listeners = {};
  const el = {
    tagName: String(tag).toUpperCase(),
    id: '',
    hidden: false,
    checked: false,
    value: '',
    style: {},
    _searchableApi: null,
    setAttribute() {},
    getAttribute() { return null; },
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
    dispatchEvent(evt) {
      evt.target = el;
      (listeners[evt.type] || []).slice().forEach((fn) => fn(evt));
      return true;
    },
    _listeners: listeners,
  };
  return el;
}

function makeCheckbox(checked) {
  const el = makeElement('input');
  el.id    = 'id_no_packaging';
  el.type  = 'checkbox';
  el.checked = !!checked;
  return el;
}

function makeSelect(value) {
  const el = makeElement('select');
  el.id    = 'id_profile_id';
  el.value = value || '';
  return el;
}

function makeGroup() {
  const el = makeElement('div');
  el.id = 'packaging-rule-profile-group';
  return el;
}

/**
 * Boot the script against a fake page.
 *
 * Returns the three elements the script acts on plus the refreshCount
 * recorded by a fake SearchableSelect API attached to the select.
 */
function loadPage(opts) {
  const o          = opts || {};
  const checkbox   = makeCheckbox(o.checked);
  const profileSel = makeSelect(o.profileValue);
  const group      = makeGroup();

  // Attach a fake SearchableSelect API to the select when requested.
  let refreshCount = 0;
  if (o.withSearchableApi) {
    profileSel._searchableApi = {
      refresh() { refreshCount += 1; },
    };
  }

  const byId = {
    'id_no_packaging':             checkbox,
    'id_profile_id':               profileSel,
    'packaging-rule-profile-group': group,
  };

  if (o.missingCheckbox)  delete byId['id_no_packaging'];
  if (o.missingSelect)    delete byId['id_profile_id'];
  if (o.missingGroup)     delete byId['packaging-rule-profile-group'];

  const document = {
    readyState: 'complete',
    getElementById(id) { return byId[id] || null; },
    addEventListener() {},
  };

  vm.runInNewContext(SOURCE, { document, console, module: {} });

  return { checkbox, profileSel, group, refreshCount: () => refreshCount };
}

function change(el) {
  el.dispatchEvent({ type: 'change' });
}

// ── Initial page-load state ───────────────────────────────────────────────

test('checked on initial load hides the profile group', () => {
  const { group } = loadPage({ checked: true });
  assert.strictEqual(group.hidden, true);
  assert.strictEqual(group.style.display, 'none');
});

test('unchecked on initial load shows the profile group', () => {
  const { group } = loadPage({ checked: false });
  assert.strictEqual(group.hidden, false);
  assert.strictEqual(group.style.display, '');
});

test('checked on initial load clears the profile value', () => {
  const { profileSel } = loadPage({ checked: true, profileValue: '7' });
  assert.strictEqual(profileSel.value, '');
});

test('unchecked on initial load keeps the profile value', () => {
  const { profileSel } = loadPage({ checked: false, profileValue: '7' });
  assert.strictEqual(profileSel.value, '7');
});

// ── Checkbox change events ────────────────────────────────────────────────

test('checking the box hides the profile group immediately', () => {
  const { checkbox, group } = loadPage({ checked: false });
  checkbox.checked = true;
  change(checkbox);
  assert.strictEqual(group.hidden, true);
  assert.strictEqual(group.style.display, 'none');
});

test('checking the box clears the selected profile', () => {
  const { checkbox, profileSel } = loadPage({ checked: false, profileValue: '5' });
  checkbox.checked = true;
  change(checkbox);
  assert.strictEqual(profileSel.value, '');
});

test('unchecking the box shows the profile group again', () => {
  const { checkbox, group } = loadPage({ checked: true });
  checkbox.checked = false;
  change(checkbox);
  assert.strictEqual(group.hidden, false);
  assert.strictEqual(group.style.display, '');
});

test('unchecking the box does not clear the profile value', () => {
  const { checkbox, profileSel } = loadPage({ checked: true, profileValue: '3' });
  // On initial load with checked=true the value is cleared; simulate restoring.
  profileSel.value = '3';
  checkbox.checked = false;
  change(checkbox);
  assert.strictEqual(profileSel.value, '3');
});

// ── Repeated toggles ──────────────────────────────────────────────────────

test('repeated toggles work correctly', () => {
  const { checkbox, group, profileSel } = loadPage({ checked: false, profileValue: '2' });

  // Check → group hidden, value cleared.
  checkbox.checked = true;
  change(checkbox);
  assert.strictEqual(group.hidden, true);
  assert.strictEqual(profileSel.value, '');

  // Restore and uncheck → group visible.
  profileSel.value = '2';
  checkbox.checked = false;
  change(checkbox);
  assert.strictEqual(group.hidden, false);
  assert.strictEqual(profileSel.value, '2');

  // Check again.
  checkbox.checked = true;
  change(checkbox);
  assert.strictEqual(group.hidden, true);
  assert.strictEqual(profileSel.value, '');
});

// ── SearchableSelect integration ──────────────────────────────────────────

test('checking the box refreshes an attached SearchableSelect API', () => {
  const { checkbox, refreshCount } = loadPage({
    checked: false,
    profileValue: '4',
    withSearchableApi: true,
  });
  checkbox.checked = true;
  change(checkbox);
  assert.strictEqual(refreshCount(), 1, 'refresh() is called once after clearing');
});

test('unchecking the box does not call refresh', () => {
  const { checkbox, refreshCount } = loadPage({
    checked: false,
    withSearchableApi: true,
  });
  // Tick, then untick.
  checkbox.checked = true;
  change(checkbox);
  const countAfterCheck = refreshCount();
  checkbox.checked = false;
  change(checkbox);
  assert.strictEqual(refreshCount(), countAfterCheck,
    'refresh() is only called when clearing, not when showing');
});

test('checking the box works without a SearchableSelect API attached', () => {
  const { checkbox, group, profileSel } = loadPage({
    checked: false,
    profileValue: '6',
    withSearchableApi: false,
  });
  checkbox.checked = true;
  // No _searchableApi on the element; must not throw.
  assert.doesNotThrow(() => change(checkbox));
  assert.strictEqual(group.hidden, true);
  assert.strictEqual(profileSel.value, '');
});

// ── Missing elements ──────────────────────────────────────────────────────

test('missing checkbox does not throw', () => {
  assert.doesNotThrow(() => loadPage({ missingCheckbox: true }));
});

test('missing profile select does not throw', () => {
  assert.doesNotThrow(() => loadPage({ missingSelect: true }));
});

test('missing profile group does not throw', () => {
  assert.doesNotThrow(() => loadPage({ missingGroup: true }));
});

test('all elements missing does not throw', () => {
  assert.doesNotThrow(() =>
    loadPage({ missingCheckbox: true, missingSelect: true, missingGroup: true }));
});
