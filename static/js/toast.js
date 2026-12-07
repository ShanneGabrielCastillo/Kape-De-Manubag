/**
 * Toast notifications — safe DOM construction.
 *
 * The message is **always** rendered with ``textContent``. Toast messages
 * routinely contain values that originated outside the staff session
 * (a customer's name from public checkout, a product name typed in the
 * admin, a server error string), so the message must never be parsed as
 * markup: assigning it to ``innerHTML`` would make a crafted customer name
 * execute script in every staff browser that receives a notification.
 *
 * Appearance and behaviour are unchanged from the previous inline
 * ``innerHTML`` implementation: same ``toast <type>`` class, same icon,
 * same close button and auto-dismiss timing.
 *
 * Exposed as:
 *   - ``window.showToast(message, type, duration)`` — global used by
 *     templates and inline handlers.
 *   - ``window.KDMToast`` with ``show(doc, message, type, duration,
 *     setTimeoutFn)`` / ``create(doc, message, type)`` so the renderer can be
 *     unit-tested without a browser DOM.
 */
(function (global) {
  'use strict';

  var ICONS = { success: '✓', error: '✕', info: 'ℹ', warning: '⚠' };
  var DEFAULT_DURATION = 3500;
  var FADE_MS = 300;

  function makeElement(doc, tag, className, text) {
    var el = doc.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function removeNode(node) {
    if (!node) return;
    if (typeof node.remove === 'function') { node.remove(); return; }
    if (node.parentNode && typeof node.parentNode.removeChild === 'function') {
      node.parentNode.removeChild(node);
    }
  }

  /**
   * Build one toast element. ``message`` is written as text, never as HTML.
   */
  function create(doc, message, type) {
    var kind = type || 'info';
    var toast = makeElement(doc, 'div', 'toast ' + kind);

    // Icon glyph — a constant from the fixed map above, but still text.
    toast.appendChild(makeElement(doc, 'span', null, ICONS[kind] || ICONS.info));

    // The untrusted part: customer/product/server text.
    toast.appendChild(makeElement(
      doc, 'span', null,
      message === null || message === undefined ? '' : String(message)
    ));

    var close = makeElement(doc, 'button', 'toast-close', '×');
    close.type = 'button';
    if (typeof close.setAttribute === 'function') {
      close.setAttribute('aria-label', 'Dismiss notification');
    }
    close.addEventListener('click', function () { removeNode(toast); });
    toast.appendChild(close);

    return toast;
  }

  function containerFor(doc) {
    var existing = doc.querySelector ? doc.querySelector('.toast-container') : null;
    if (existing) return existing;
    var container = makeElement(doc, 'div', 'toast-container');
    if (doc.body && typeof doc.body.appendChild === 'function') {
      doc.body.appendChild(container);
    }
    return container;
  }

  /**
   * Render a toast into the page's toast container and schedule dismissal.
   * Returns the toast element (useful for tests and for callers that want it).
   */
  function show(doc, message, type, duration, setTimeoutFn) {
    if (!doc || typeof doc.createElement !== 'function') return null;
    var setT = setTimeoutFn || function (fn, ms) { return global.setTimeout(fn, ms); };
    var container = containerFor(doc);
    var toast = create(doc, message, type);
    container.appendChild(toast);

    var ms = (typeof duration === 'number' && isFinite(duration) && duration >= 0)
      ? duration
      : DEFAULT_DURATION;
    setT(function () {
      toast.style.opacity = '0';
      setT(function () { removeNode(toast); }, FADE_MS);
    }, ms);
    return toast;
  }

  function showToast(message, type, duration) {
    return show(global.document, message, type, duration);
  }

  var api = { create: create, show: show };

  global.KDMToast = api;
  // Kept as a global (not only on KDMToast) so templates and inline
  // ``onclick`` handlers can keep calling ``showToast(...)`` unchanged.
  global.showToast = showToast;

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
})(typeof window !== 'undefined' ? window : globalThis);
