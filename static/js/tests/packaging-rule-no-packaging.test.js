/**
 * Tests for static/js/packaging-rule-no-packaging.js.
 *
 * The script shows the Packaging Profile form group when "Use packaging
 * profile" is on, and hides it and clears its value when the toggle is off.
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
  el.id    = 'id_use_packaging_profile';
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
    'id_use_packaging_profile':      checkbox,
    'id_profile_id':                 profileSel,
    'packaging-rule-profile-group': group,
  };

  if (o.missingCheckbox)  delete byId['id_use_packaging_profile'];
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

test('checked on initial load shows the profile group', () => {
  const { group } = loadPage({ checked: true });
  assert.strictEqual(group.hidden, false);
  assert.strictEqual(group.style.display, '');
});

test('unchecked on initial load hides the profile group', () => {
  const { group } = loadPage({ checked: false });
  assert.strictEqual(group.hidden, true);
  assert.strictEqual(group.style.display, 'none');
});

test('checked on initial load keeps the profile value', () => {
  const { profileSel } = loadPage({ checked: true, profileValue: '7' });
  assert.strictEqual(profileSel.value, '7');
});

test('unchecked on initial load clears the profile value', () => {
  const { profileSel } = loadPage({ checked: false, profileValue: '7' });
  assert.strictEqual(profileSel.value, '');
});

// ── Checkbox change events ────────────────────────────────────────────────

test('unchecking the box hides the profile group immediately', () => {
  const { checkbox, group } = loadPage({ checked: true });
  checkbox.checked = false;
  change(checkbox);
  assert.strictEqual(group.hidden, true);
  assert.strictEqual(group.style.display, 'none');
});

test('unchecking the box clears the selected profile', () => {
  const { checkbox, profileSel } = loadPage({
    checked: true, profileValue: '5',
  });
  checkbox.checked = false;
  change(checkbox);
  assert.strictEqual(profileSel.value, '');
});

test('checking the box shows the profile group again', () => {
  const { checkbox, group } = loadPage({ checked: false });
  checkbox.checked = true;
  change(checkbox);
  assert.strictEqual(group.hidden, false);
  assert.strictEqual(group.style.display, '');
});

test('checking the box does not clear the profile value', () => {
  const { checkbox, profileSel } = loadPage({ checked: false });
  // The initial OFF sync clears the value. Set it again, then turn ON.
  profileSel.value = '3';
  checkbox.checked = true;
  change(checkbox);
  assert.strictEqual(profileSel.value, '3');
});

// ── Repeated toggles ──────────────────────────────────────────────────────

test('repeated toggles work correctly', () => {
  const { checkbox, group, profileSel } = loadPage({
    checked: true, profileValue: '2',
  });

  // Turn OFF → group hidden, value cleared.
  checkbox.checked = false;
  change(checkbox);
  assert.strictEqual(group.hidden, true);
  assert.strictEqual(profileSel.value, '');

  // Restore and turn ON → group visible, value kept.
  profileSel.value = '2';
  checkbox.checked = true;
  change(checkbox);
  assert.strictEqual(group.hidden, false);
  assert.strictEqual(profileSel.value, '2');

  // Turn OFF again.
  checkbox.checked = false;
  change(checkbox);
  assert.strictEqual(group.hidden, true);
  assert.strictEqual(profileSel.value, '');
});

// ── SearchableSelect integration ──────────────────────────────────────────

test('unchecking the box refreshes an attached SearchableSelect API', () => {
  const { checkbox, refreshCount } = loadPage({
    checked: true,
    profileValue: '4',
    withSearchableApi: true,
  });
  checkbox.checked = false;
  change(checkbox);
  assert.strictEqual(refreshCount(), 1, 'refresh() is called once after clearing');
});

test('checking the box does not call refresh', () => {
  const { checkbox, refreshCount } = loadPage({
    checked: true,
    withSearchableApi: true,
  });
  checkbox.checked = false;
  change(checkbox);
  const countAfterUncheck = refreshCount();
  checkbox.checked = true;
  change(checkbox);
  assert.strictEqual(refreshCount(), countAfterUncheck,
    'refresh() is only called when clearing, not when showing');
});

test('unchecking the box works without a SearchableSelect API attached', () => {
  const { checkbox, group, profileSel } = loadPage({
    checked: true,
    profileValue: '6',
    withSearchableApi: false,
  });
  checkbox.checked = false;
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
