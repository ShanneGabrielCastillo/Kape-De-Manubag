/**
 * static/js/sidebar-scroll.js
 * ==========================
 * Sidebar scroll-position persistence across full page navigations.
 *
 * Problem: the admin layout's sidebar nav is its own scroll container
 * (desktop: .sidebar-nav-wrapper, mobile: .sidebar-nav). Every sidebar link
 * is a normal full-page navigation, so the browser rebuilds the sidebar from
 * scratch on each page and the nav starts scrolled back at the top — staff
 * reaching lower entries (e.g. Purchases) had to scroll again on every page.
 *
 * Behaviour implemented here, with zero changes to the sidebar markup, CSS,
 * active-link rendering or drawer logic:
 *
 *   - On `pagehide` (fires for real navigations and refreshes, not for
 *     in-page work) the current scrollTop of whichever sidebar element is
 *     actually scrollable is written to sessionStorage.
 *   - A capture-phase document click listener saves the same value the
 *     moment a `.sidebar-link` navigation begins, covering browsers that
 *     run late pagehide work or strip state on bfcache restores.
 *   - On load the saved value is restored into the element that is
 *     scrollable for the CURRENT breakpoint, clamped to the new page's
 *     scrollable range. The non-scrollable twin is never touched, so
 *     desktop (wrapper) and mobile (nav) each restore only their own value.
 *   - sessionStorage (not localStorage) scopes the value to the tab's
 *     session: a deliberately fresh session or a new tab starts at the
 *     top, while ordinary navigation and refresh keep the position.
 *   - Mobile drawer safety: only scrollTop is written. No `open` class,
 *     overlay, body-scroll lock or aria attribute is ever touched, so a
 *     saved position can reopen nothing and cannot fight main.js's
 *     drawer/collapse logic. The main page's scroll is never scripted.
 *
 * Testability mirrors toast.js/polling.js: the persistence object is built
 * by an injectable factory (document/sessionStorage/window are parameters),
 * and the module auto-initialises only when a real browser DOM exists, so
 * `node --test` can drive it with a minimal fake DOM and storage.
 */
(function (root, factory) {
  'use strict';

  var create = factory();

  if (typeof module === 'object' && module.exports) {
    // Node (unit tests): export the factory only — no DOM auto-init.
    module.exports = create;
    return;
  }

  // Browser: auto-initialise with the page's real globals.
  var api = create(root.document, root.sessionStorage || null, root);
  root.KDM__SidebarScroll = api;
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var NAV_KEY = 'kdm_sidebar_scroll_nav';
  var WRAP_KEY = 'kdm_sidebar_scroll_wrapper';
  var LINK_SELECTOR = '.sidebar-link';

  function create(doc, storage, win) {
    win = win || {};

    function wrapperEl() {
      return doc ? doc.querySelector('.sidebar-nav-wrapper') : null;
    }

    function navEl() {
      return doc ? doc.querySelector('.sidebar-nav') : null;
    }

    function isScrollable(el) {
      if (!el) return false;
      try {
        var overflowY = '';
        if (typeof win.getComputedStyle === 'function') {
          overflowY = win.getComputedStyle(el).overflowY;
        }
        if (overflowY !== 'auto' && overflowY !== 'scroll') return false;
        return el.scrollHeight > el.clientHeight;
      } catch (err) {
        return false;
      }
    }

    function store(key, value) {
      if (!storage) return;
      try { storage.setItem(key, String(value)); } catch (err) { /* private mode */ }
    }

    function readPos(key) {
      if (!storage) return 0;
      try {
        var raw = storage.getItem(key);
        var pos = parseInt(raw, 10);
        return (raw === null || isNaN(pos) || pos < 0) ? 0 : pos;
      } catch (err) {
        return 0;
      }
    }

    function save() {
      var wrap = wrapperEl();
      var nav = navEl();
      // Only persist values from the element that truly scrolls at this
      // breakpoint; the other twin writes nothing, so a desktop value can
      // never leak into a mobile restore (and vice versa).
      if (wrap && isScrollable(wrap)) store(WRAP_KEY, wrap.scrollTop);
      if (nav && isScrollable(nav)) store(NAV_KEY, nav.scrollTop);
    }

    function applyTo(el, key) {
      if (!el || !isScrollable(el)) return false;
      var pos = readPos(key);
      if (pos <= 0) return false;
      var maxScroll = Math.max(0, el.scrollHeight - el.clientHeight);
      el.scrollTop = Math.min(pos, maxScroll);
      return true;
    }

    function restore() {
      var appliedWrapper = applyTo(wrapperEl(), WRAP_KEY);
      var appliedNav = applyTo(navEl(), NAV_KEY);
      return appliedWrapper || appliedNav;
    }

    function init() {
      if (!doc || typeof doc.addEventListener !== 'function') {
        return { save: save, restore: restore };
      }
      // Real navigations and refreshes.
      doc.addEventListener('pagehide', function () { save(); });
      // Sidebar-link navigations: capture phase so the value is recorded
      // before the browser tears the page down. Delegated on the document,
      // so dynamically present/absent links need no rebinding.
      doc.addEventListener('click', function (ev) {
        var target = ev && ev.target;
        if (target && typeof target.closest === 'function' &&
            target.closest(LINK_SELECTOR)) {
          save();
        }
      }, { capture: true });
      // Restore synchronously during initial script evaluation: the layout
      // is already available (script loads at the end of <body>), so there
      // is no visible jump from the default top position.
      restore();
      return { save: save, restore: restore };
    }

    var api = init();

    return {
      save: api.save,
      restore: api.restore,
      keys: { nav: NAV_KEY, wrapper: WRAP_KEY },
      linkSelector: LINK_SELECTOR,
    };
  }

  return create;
});
