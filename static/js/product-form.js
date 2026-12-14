/**
 * product-form.js
 * Scoped behaviour for the Add / Edit Product page.
 *
 * Responsibilities:
 *   1. Has-Sizes toggle — show/hide the medium and large price field groups.
 *   2. Hot-Price visibility — show the hot price field only when the
 *      selected category is classified as Drink / Beverage (the category
 *      type map is rendered on the category <select> by ProductForm).
 *   3. Beverage price labels and requirements — Small/Medium/Large for
 *      Drink categories, Regular/Medium/Large for everything else. For a
 *      beverage the base (Small) price is optional and Medium is required
 *      while sizes are enabled, following the category/has-sizes selection.
 *   4. Product image upload — custom drag-and-drop area with live preview,
 *      image replacement, and removal of a saved image (POST).
 *   5. Form submission guard — disable the submit button on first submit to
 *      prevent duplicate POSTs; show a spinner; re-enable on validation fail.
 *
 * None of these touch server-side validation, model fields, or POS logic.
 * The real <input type="checkbox"> and <input type="file"> elements remain
 * fully functional — this code only enhances their visual presentation.
 */
(function () {
  'use strict';

  /* ── Wait for DOM ready ─────────────────────────────────────────────── */
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  function init () {
    initHasSizesToggle();
    initHotPriceVisibility();
    initBeveragePriceLabels();
    initImageUpload();
    initSavedImageRemoval();
    initSubmitGuard();
    // Re-initialise Lucide icons if the library is already loaded
    // (base.html loads lucide after DOMContentLoaded, so this may be a no-op
    // on first load — that's fine, lucide.createIcons() runs globally too).
    if (window.lucide && typeof window.lucide.createIcons === 'function') {
      window.lucide.createIcons();
    }
  }

  /* ══════════════════════════════════════════════════════════════════════
     1. HAS-SIZES TOGGLE
     Shows/hides #pf-price-medium-group and #pf-price-large-group based on
     the state of the has_sizes checkbox. The hidden attribute keeps the
     elements out of both visual rendering AND the accessibility tree while
     not visible, matching the server-rendered initial state (hidden when
     has_sizes is False on page load).
     ══════════════════════════════════════════════════════════════════════ */
  function initHasSizesToggle () {
    var cbx = document.getElementById('id_has_sizes');
    var medGroup = document.getElementById('pf-price-medium-group');
    var lrgGroup = document.getElementById('pf-price-large-group');

    if (!cbx || !medGroup || !lrgGroup) return;

    function applyVisibility () {
      var on = cbx.checked;
      // hidden attribute hides from layout AND screen readers
      medGroup.hidden = !on;
      medGroup.setAttribute('aria-hidden', String(!on));
      lrgGroup.hidden = !on;
      lrgGroup.setAttribute('aria-hidden', String(!on));
    }

    // Apply immediately in case JS ran after the checkbox was rendered checked
    applyVisibility();
    cbx.addEventListener('change', applyVisibility);
  }

  /* ══════════════════════════════════════════════════════════════════════
     2. HOT-PRICE VISIBILITY
     Hot Price applies to drinks only. The category <select> carries a
     JSON map of category id → category type (from the Category model's
     category_type), so this needs no extra request and no hardcoded IDs.
     Changing the category updates the field immediately; switching to a
     non-drink category also clears the input so an old hot price cannot be
     retained. The server enforces the same rule in ProductForm.clean().
     ══════════════════════════════════════════════════════════════════════ */
  function initHotPriceVisibility () {
    var select = document.getElementById('id_category');
    var group  = document.getElementById('pf-price-hot-group');
    var input  = document.getElementById('id_price_hot');

    if (!select || !group) return;

    var typeMap = {};
    try {
      typeMap = JSON.parse(select.dataset.categoryTypes || '{}');
    } catch (_) {
      typeMap = {};
    }

    function applyVisibility () {
      var isDrink = typeMap[select.value] === 'drink';
      group.hidden = !isDrink;
      group.setAttribute('aria-hidden', String(!isDrink));
      if (!isDrink && input) {
        input.value = '';
      }
    }

    // Apply immediately so the rendered state always matches the selection
    // (edit pages, failed POSTs, and a restored browser selection).
    applyVisibility();
    select.addEventListener('change', applyVisibility);
  }

  /* ══════════════════════════════════════════════════════════════════════
     3. BEVERAGE PRICE LABELS AND REQUIREMENTS
     Beverages are priced by size: the base price field is the Small size
     (``Product.price``), followed by Medium and Large. Food/meal products
     keep the existing "Regular Price" labels. The category <select> carries
     the same id → category type map the hot-price logic uses, so the labels
     follow a category change immediately.

     For a beverage with sizes on, the Small price is optional and Medium is
     required; Large stays optional. With sizes off, the Small price is the
     only sellable price, so it is required. The asterisk indicators (and the
     required attributes) follow the same rules, keeping the visible
     indicators aligned with the server-side validation. They are only a
     convenience — ProductForm enforces the rules server-side, so a crafted
     POST cannot bypass them. The database fields and price mapping are
     unchanged.
     ══════════════════════════════════════════════════════════════════════ */
  function initBeveragePriceLabels () {
    var select = document.getElementById('id_category');
    var baseLabel = document.getElementById('pf-base-price-label');
    var baseHelp = document.getElementById('pf-base-price-help');
    var mediumHelp = document.getElementById('pf-medium-price-help');
    var largeHelp = document.getElementById('pf-large-price-help');
    var priceInput = document.getElementById('id_price');
    var mediumInput = document.getElementById('id_price_medium');
    var hasSizes = document.getElementById('id_has_sizes');
    var baseRequired = document.getElementById('pf-base-price-required');
    var mediumRequired = document.getElementById('pf-price-medium-required');

    if (!select || !baseLabel) return;

    var typeMap = {};
    try {
      typeMap = JSON.parse(select.dataset.categoryTypes || '{}');
    } catch (_) {
      typeMap = {};
    }

    var BEVERAGE = {
      baseLabel: 'Small Price',
      baseHelp: 'Base selling price for the Small size.',
      mediumHelp: 'Required when sizes are enabled — the price for the Medium size.',
      largeHelp: 'Leave blank if this beverage is not available in Large.'
    };
    var OTHER = {
      baseLabel: 'Regular Price',
      baseHelp: 'Base selling price. Used when sizes are disabled.',
      mediumHelp: 'Leave blank to use the regular price.',
      largeHelp: 'Leave blank to use the regular price.'
    };

    function applyLabels () {
      var texts = typeMap[select.value] === 'drink' ? BEVERAGE : OTHER;
      baseLabel.textContent = texts.baseLabel;
      if (baseHelp) baseHelp.textContent = texts.baseHelp;
      if (mediumHelp) mediumHelp.textContent = texts.mediumHelp;
      if (largeHelp) largeHelp.textContent = texts.largeHelp;
    }

    function setIndicator (el, needed) {
      if (!el) return;
      el.hidden = !needed;
    }

    function applyRequirements () {
      var isDrink = typeMap[select.value] === 'drink';
      var sizesOn = !!(hasSizes && hasSizes.checked);
      // Beverage with sizes on: Small optional, Medium required.
      // Beverage with sizes off: Small is the only price, so it is required.
      // Food/meal products keep the existing behaviour.
      var baseNeeded = !isDrink || !sizesOn;
      var mediumNeeded = isDrink && sizesOn;
      if (priceInput) priceInput.required = !isDrink;
      if (mediumInput) mediumInput.required = mediumNeeded;
      setIndicator(baseRequired, baseNeeded);
      setIndicator(mediumRequired, mediumNeeded);
    }

    function applyAll () {
      applyLabels();
      applyRequirements();
    }

    // Apply immediately so the rendered state always matches the selection.
    applyAll();
    select.addEventListener('change', applyAll);
    // The Medium requirement also depends on the has-sizes toggle.
    if (hasSizes) hasSizes.addEventListener('change', applyRequirements);
  }

  /* ══════════════════════════════════════════════════════════════════════
     4. IMAGE UPLOAD / PREVIEW
     Clicking or pressing Enter/Space on the upload area opens the native
     file picker. Drag-and-drop is supported. After a file is selected a
     preview is shown inside the upload area. A "Remove image" button clears
     the selection (revokes the object URL to avoid memory leaks).
     ══════════════════════════════════════════════════════════════════════ */
  function initImageUpload () {
    var fileInput    = document.getElementById('id_image');
    var uploadArea   = document.getElementById('pf-upload-area');
    var placeholder  = document.getElementById('pf-upload-empty');    // right-panel placeholder
    var previewState = document.getElementById('pf-upload-preview');  // right-panel preview
    var previewImg   = document.getElementById('pf-preview-img');
    var removeBtn    = document.getElementById('pf-upload-remove-btn');

    if (!fileInput || !uploadArea) return;

    // If an existing image is already set (edit page) we don't auto-preview
    // it from the server — the "Current image:" note below the upload area
    // handles that case. We only show the live preview for newly-selected files.

    var currentObjectURL = null;

    /* ── Open file picker ─────────────────────────────────────────────── */
    function openPicker () {
      fileInput.click();
    }

    uploadArea.addEventListener('click', openPicker);

    // Keyboard: Enter or Space activate the upload area like a button
    uploadArea.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        openPicker();
      }
    });

    /* ── Drag and drop ────────────────────────────────────────────────── */
    uploadArea.addEventListener('dragover', function (e) {
      e.preventDefault();
      uploadArea.classList.add('is-dragging');
    });

    uploadArea.addEventListener('dragleave', function (e) {
      // Only remove if we're truly leaving the upload area (not a child)
      if (!uploadArea.contains(e.relatedTarget)) {
        uploadArea.classList.remove('is-dragging');
      }
    });

    uploadArea.addEventListener('drop', function (e) {
      e.preventDefault();
      uploadArea.classList.remove('is-dragging');
      var files = e.dataTransfer && e.dataTransfer.files;
      if (files && files.length > 0) {
        // Assign to the real input so the form POSTs it correctly
        // (DataTransfer is not directly assignable; use a new DataTransfer)
        try {
          var dt = new DataTransfer();
          dt.items.add(files[0]);
          fileInput.files = dt.files;
          handleFileSelected(files[0]);
        } catch (_) {
          // DataTransfer assignment not supported (rare); degrade silently —
          // the user can still click to select the file.
        }
      }
    });

    /* ── File input change ────────────────────────────────────────────── */
    fileInput.addEventListener('change', function () {
      if (fileInput.files && fileInput.files.length > 0) {
        handleFileSelected(fileInput.files[0]);
      }
    });

    /* ── Show preview ─────────────────────────────────────────────────── */
    function handleFileSelected (file) {
      if (!file.type.startsWith('image/')) {
        // Not an image — let server validation catch the error; just reset UI
        showEmpty();
        return;
      }

      // Revoke previous object URL to free memory
      if (currentObjectURL) {
        URL.revokeObjectURL(currentObjectURL);
      }

      currentObjectURL = URL.createObjectURL(file);
      // Set src and clear alt BEFORE showing the preview so the browser
      // never renders a broken-image icon for even a single frame.
      previewImg.src = currentObjectURL;
      previewImg.alt = 'Preview of ' + file.name;

      showPreview();

      // Re-run Lucide so the refresh-cw icon inside the overlay renders
      if (window.lucide && typeof window.lucide.createIcons === 'function') {
        window.lucide.createIcons();
      }
    }

    /* ── Remove / clear ───────────────────────────────────────────────── */
    if (removeBtn) {
      removeBtn.addEventListener('click', function (e) {
        e.stopPropagation(); // don't re-open the file picker
        clearImage();
      });
    }

    function clearImage () {
      // Clear the file input
      fileInput.value = '';

      // Revoke object URL to free memory
      if (currentObjectURL) {
        URL.revokeObjectURL(currentObjectURL);
        currentObjectURL = null;
      }

      // Clear src immediately before hiding so no broken-image flash occurs
      previewImg.src = '';
      previewImg.alt = '';

      showEmpty();
    }

    /* ── State helpers ────────────────────────────────────────────────── */
    function showPreview () {
      // Hide placeholder, show preview
      if (placeholder) {
        placeholder.hidden = true;
        placeholder.setAttribute('aria-hidden', 'true');
      }
      previewState.hidden = false;
      previewState.removeAttribute('aria-hidden');
      if (removeBtn) {
        removeBtn.hidden = false;
      }
    }

    function showEmpty () {
      // Hide preview, show placeholder
      previewState.hidden = true;
      previewState.setAttribute('aria-hidden', 'true');
      if (placeholder) {
        placeholder.hidden = false;
        placeholder.removeAttribute('aria-hidden');
      }
      if (removeBtn) {
        removeBtn.hidden = true;
      }
    }
  }

  /* ══════════════════════════════════════════════════════════════════════
     5. SAVED IMAGE REMOVAL
     The "Remove saved image" button submits a standalone POST form outside
     the edit form. Confirm first (using the shared KDM modal when present),
     then submit. Without JS the form still posts normally.
     ══════════════════════════════════════════════════════════════════════ */
  function initSavedImageRemoval () {
    var form = document.getElementById('pf-remove-image-form');
    if (!form) return;

    form.addEventListener('submit', function (e) {
      if (form.dataset.confirmed === '1') return;
      e.preventDefault();

      var message = form.dataset.confirmMessage ||
        'Remove this saved image? The item itself will not be deleted.';

      function submitNow () {
        form.dataset.confirmed = '1';
        form.submit();
      }

      if (typeof window.kdmConfirm === 'function') {
        window.kdmConfirm(message, {
          variant: 'danger',
          title: 'Remove image',
          confirmLabel: 'Remove'
        }).then(function (ok) {
          if (ok) submitNow();
        });
      } else if (window.confirm(message)) {
        submitNow();
      }
    });
  }

  /* ══════════════════════════════════════════════════════════════════════
     6. SUBMIT GUARD
     Disables the submit button after the first click to prevent accidental
     double-submission. If HTML5 constraint validation catches an error the
     form is not submitted and we immediately re-enable the button. Server-
     side Django validation handles the rest — on a failed POST the page
     reloads with errors and the button is naturally re-enabled.
     ══════════════════════════════════════════════════════════════════════ */
  function initSubmitGuard () {
    var form      = document.getElementById('product-form');
    var submitBtn = document.getElementById('pf-submit-btn');
    var label     = document.getElementById('pf-submit-label');
    var spinner   = document.getElementById('pf-submit-spinner');

    if (!form || !submitBtn) return;

    form.addEventListener('submit', function (e) {
      // checkValidity() is a native API that returns false if any required
      // field is empty or a pattern/min/max/type constraint is violated.
      // When it returns false the browser shows its own validation popups and
      // the submit event fires but navigation doesn't happen, so we must NOT
      // disable the button in that case.
      if (!form.checkValidity()) {
        // Let the browser handle constraint validation UI; do nothing.
        return;
      }

      // All client-side checks passed — disable to prevent duplicate POST.
      submitBtn.disabled = true;
      if (label) label.textContent = 'Saving…';
      if (spinner) spinner.hidden = false;

      // Safety net: re-enable after 15 s in case something goes wrong (e.g.
      // network error before the page unloads). This avoids a permanently
      // stuck button on client-only errors while not interfering with normal
      // server responses.
      setTimeout(function () {
        submitBtn.disabled = false;
        if (label) label.textContent = 'Save Product';
        if (spinner) spinner.hidden = true;
      }, 15000);
    });
  }

})();
