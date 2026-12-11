/**
 * category-form.js
 * Scoped behaviour for the Add / Edit Category page.
 *
 * Responsibilities:
 *   1. Icon preview — update the emoji badge live as the user types.
 *   2. Form submission guard — prevent accidental double-POSTs.
 *
 * Element ID mapping:
 *   form          →  #category-form
 *   submit btn    →  #cf-submit-btn
 *   submit label  →  #cf-submit-label
 *   spinner       →  #cf-submit-spinner
 *   icon input    →  #id_icon
 *   icon preview  →  #cf-icon-preview
 */
(function () {
  'use strict';

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  function init () {
    initIconPreview();
    initSubmitGuard();
    if (window.lucide && typeof window.lucide.createIcons === 'function') {
      window.lucide.createIcons();
    }
  }

  /* ══════════════════════════════════════════════════════════════════════
     1. ICON PREVIEW
     Mirrors the typed emoji into the circular badge in real time.
     The badge is initialised server-side with the current icon value
     (defaulting to 🍽️ for the create page), so there is no flash.
     ══════════════════════════════════════════════════════════════════════ */
  function initIconPreview () {
    var input   = document.getElementById('id_icon');
    var preview = document.getElementById('cf-icon-preview');

    if (!input || !preview) return;

    function updatePreview () {
      var val = input.value.trim();
      // Show whatever the user typed; fall back to the default icon
      preview.textContent = val || '🍽️';
    }

    input.addEventListener('input', updatePreview);
    // Apply immediately so the badge reflects a pre-filled edit value
    updatePreview();
  }

  /* ══════════════════════════════════════════════════════════════════════
     2. SUBMIT GUARD
     Disables the submit button after the first valid submission to prevent
     accidental duplicate POSTs. Re-enables after 15 s as a safety net.
     ══════════════════════════════════════════════════════════════════════ */
  function initSubmitGuard () {
    var form      = document.getElementById('category-form');
    var submitBtn = document.getElementById('cf-submit-btn');
    var label     = document.getElementById('cf-submit-label');
    var spinner   = document.getElementById('cf-submit-spinner');

    if (!form || !submitBtn) return;

    form.addEventListener('submit', function () {
      if (!form.checkValidity()) return;

      submitBtn.disabled = true;
      if (label)   label.textContent = 'Saving…';
      if (spinner) spinner.hidden    = false;

      setTimeout(function () {
        submitBtn.disabled = false;
        if (label)   label.textContent = 'Save Category';
        if (spinner) spinner.hidden    = true;
      }, 15000);
    });
  }

})();
