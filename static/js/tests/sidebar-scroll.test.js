/**
 * Tests for sidebar scroll-position persistence across page navigation.
 *
 * Covers the reported bug end to end at the module level: scrolling the
 * sidebar nav, navigating (pagehide / sidebar-link click), and having the
 * next page restore the saved offset — plus the safety rails: fresh
 * sessions restore nothing, values are clamped, storage failures are inert,
 * the mobile drawer's classes are never touched, and the main page's scroll
 * is never scripted.
 *
 * Run with:  node --test static/js/tests/
 * No npm dependencies: node:test + node:assert only, plus a minimal fake DOM.
 */
'use strict';

const test = require('node:test');
const assert = require('node:assert');

const createSidebarScroll = require('../sidebar-scroll.js');

// ── Minimal fake DOM ────────────────────────────────────────────────────────

function fakeScrollElement() {
  return {
    scrollTop: 0,
    scrollHeight: 0,
    clientHeight: 0,
    className: '',
    // The module must never touch a class list; recording access makes any
    // regression observable.
    get classList() {
      throw new Error('sidebar-scroll must not use classList');
    },
  };
}

function fakeDocument(wrapper, nav) {
  const listeners = [];
  const doc = {
    listeners,
    addEventListener(type, fn, options) {
      listeners.push({ type, fn, options });
    },
    querySelector(selector) {
      if (selector === '.sidebar-nav-wrapper') return wrapper;
      if (selector === '.sidebar-nav') return nav;
      return null;
    },
  };
  return doc;
}

function fakeWindow(overflowBySelector) {
  return {
    getComputedStyle(el) {
      return { overflowY: overflowBySelector.get(el) || 'visible' };
    },
    scrollTo() {
      throw new Error('sidebar-scroll must never scroll the main page');
    },
  };
}

function fakeStorage(backing) {
  return {
    getItem(key) { return Object.prototype.hasOwnProperty.call(backing, key) ? backing[key] : null; },
    setItem(key, value) { backing[key] = String(value); },
  };
}

function dispatch(listeners, type, ev) {
  listeners.filter((l) => l.type === type).forEach((l) => l.fn(ev));
}

function makePage({ navScrolls, wrapperScrolls, stored }) {
  const wrapper = fakeScrollElement();
  const nav = fakeScrollElement();
  const overflowBySelector = new Map();
  if (wrapperScrolls) {
    wrapper.scrollHeight = 480;
    wrapper.clientHeight = 200;
    overflowBySelector.set(wrapper, 'auto');
  }
  if (navScrolls) {
    nav.scrollHeight = 300;
    nav.clientHeight = 100;
    overflowBySelector.set(nav, 'auto');
  }
  const backing = Object.assign({}, stored);
  const doc = fakeDocument(wrapper, nav);
  const storage = fakeStorage(backing);
  const win = fakeWindow(overflowBySelector);
  const api = createSidebarScroll(doc, storage, win);
  return { api, doc, wrapper, nav, storage, backing, win };
}

// ── Save on navigation ───────────────────────────────────────────────────────

test('desktop: pagehide saves the scrolled wrapper offset only', () => {
  const page = makePage({ wrapperScrolls: true, navScrolls: false });
  page.wrapper.scrollTop = 137;

  dispatch(page.doc.listeners, 'pagehide');

  assert.strictEqual(page.backing.kdm_sidebar_scroll_wrapper, '137');
  assert.strictEqual(
    page.backing.kdm_sidebar_scroll_nav, undefined,
    'the non-scrolling mobile element writes nothing',
  );
});

test('mobile: pagehide saves the scrolled nav offset only', () => {
  const page = makePage({ wrapperScrolls: false, navScrolls: true });
  page.nav.scrollTop = 88;

  dispatch(page.doc.listeners, 'pagehide');

  assert.strictEqual(page.backing.kdm_sidebar_scroll_nav, '88');
  assert.strictEqual(
    page.backing.kdm_sidebar_scroll_wrapper, undefined,
    'the non-scrolling desktop element writes nothing',
  );
});

test('a sidebar-link click saves before navigation begins (capture phase)', () => {
  const page = makePage({ wrapperScrolls: true, navScrolls: false });
  page.wrapper.scrollTop = 210;

  const clickListener = page.doc.listeners.find(
    (l) => l.type === 'click' && l.options && l.options.capture === true);
  assert.ok(clickListener, 'the click save listener is registered with capture');

  const link = { closest(sel) { return sel === '.sidebar-link' ? {} : null; } };
  clickListener.fn({ target: link });
  assert.strictEqual(page.backing.kdm_sidebar_scroll_wrapper, '210');

  // A click outside the sidebar navigation saves nothing new.
  page.wrapper.scrollTop = 5;
  clickListener.fn({ target: { closest() { return null; } } });
  assert.strictEqual(page.backing.kdm_sidebar_scroll_wrapper, '210');
});

// ── Restore on the next page ─────────────────────────────────────────────────

test('desktop: next page restores the saved wrapper offset', () => {
  const page = makePage({
    wrapperScrolls: true,
    navScrolls: false,
    stored: { kdm_sidebar_scroll_wrapper: '137' },
  });
  assert.strictEqual(page.wrapper.scrollTop, 137);
  assert.strictEqual(page.nav.scrollTop, 0, 'mobile element untouched on desktop');
});

test('mobile: next page restores the saved nav offset', () => {
  const page = makePage({
    wrapperScrolls: false,
    navScrolls: true,
    stored: { kdm_sidebar_scroll_nav: '88' },
  });
  assert.strictEqual(page.nav.scrollTop, 88);
  assert.strictEqual(page.wrapper.scrollTop, 0, 'desktop element untouched on mobile');
});

test('restore clamps to the new page scrollable range', () => {
  const page = makePage({
    wrapperScrolls: true,
    stored: { kdm_sidebar_scroll_wrapper: '999' },
  });
  // scrollHeight 480 − clientHeight 200 → max offset 280.
  assert.strictEqual(page.wrapper.scrollTop, 280);
});

test('restore applies to either element when both can scroll', () => {
  const page = makePage({
    wrapperScrolls: true,
    navScrolls: true,
    stored: {
      kdm_sidebar_scroll_wrapper: '120',
      kdm_sidebar_scroll_nav: '40',
    },
  });
  assert.strictEqual(page.wrapper.scrollTop, 120);
  assert.strictEqual(page.nav.scrollTop, 40);
});

// ── Fresh sessions and no-scroll cases ───────────────────────────────────────

test('no saved value leaves the sidebar at the top (fresh session)', () => {
  const page = makePage({ wrapperScrolls: true, navScrolls: true });
  assert.strictEqual(page.wrapper.scrollTop, 0);
  assert.strictEqual(page.nav.scrollTop, 0);
});

test('a saved zero offset restores nothing (user scrolled back to top)', () => {
  const page = makePage({
    wrapperScrolls: true,
    stored: { kdm_sidebar_scroll_wrapper: '0' },
  });
  assert.strictEqual(page.wrapper.scrollTop, 0);
});

test('when no scroll is possible nothing is saved or restored', () => {
  const page = makePage({ wrapperScrolls: false, navScrolls: false });
  page.wrapper.scrollTop = 0;
  dispatch(page.doc.listeners, 'pagehide');
  assert.strictEqual(Object.keys(page.backing).length, 0);
});

// ── Safety rails ─────────────────────────────────────────────────────────────

test('storage failures are inert (private-browsing style errors)', () => {
  const wrapper = fakeScrollElement();
  const nav = fakeScrollElement();
  wrapper.scrollHeight = 480;
  wrapper.clientHeight = 200;
  const throwingStorage = {
    getItem() { throw new Error('blocked'); },
    setItem() { throw new Error('blocked'); },
  };
  const win = fakeWindow(new Map([[wrapper, 'auto']]));
  const api = createSidebarScroll(fakeDocument(wrapper, nav), throwingStorage, win);
  assert.doesNotThrow(() => api.save());
  assert.strictEqual(api.restore(), false);
});

test('missing sessionStorage restores nothing and never throws', () => {
  const wrapper = fakeScrollElement();
  wrapper.scrollHeight = 480;
  wrapper.clientHeight = 200;
  const win = fakeWindow(new Map([[wrapper, 'auto']]));
  const api = createSidebarScroll(fakeDocument(wrapper, null), null, win);
  assert.strictEqual(api.restore(), false);
});

test('drawer state and main-page scroll are never manipulated', () => {
  const page = makePage({
    wrapperScrolls: true,
    stored: { kdm_sidebar_scroll_wrapper: '137' },
  });
  // Only scrollTop changed; the sidebar's open/closed representation
  // (className/classList) and body behaviour are untouched by this module,
  // so a saved position cannot force a mobile drawer open.
  assert.strictEqual(page.wrapper.className, '');
  assert.strictEqual(page.nav.className, '');
  // Restore/refresh again: still no class mutation, no page scrolling.
  assert.strictEqual(page.api.restore(), true);
  assert.strictEqual(page.wrapper.className, '');
  assert.strictEqual(page.nav.className, '');
});
