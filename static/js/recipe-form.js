/**
 * static/js/recipe-form.js
 * =========================
 * Add/Edit Recipe form — size control behaviour.
 *
 * A product with size variations (Product.has_sizes=True) needs an explicit
 * recipe size. A food product without them always uses the canonical Regular
 * size ('none'), so the Size dropdown is replaced by a read-only "Regular
 * (Default)" label.
 *
 * Beverages (category_type 'drink') never use Regular. Their dropdown is
 * rebuilt from the sizes the product actually sells and prices (Small,
 * Medium, Large — never Regular or Hot), so a size with a blank price or a
 * size that is switched off on the product is not offered.
 *
 * The server form applies the same rules; this script only keeps the control
 * in sync with the selected product.
 */
(function () {
  'use strict';

  var flagsEl = document.getElementById('recipe-product-size-flags');
  if (!flagsEl) return;

  var flags = {};
  try {
    flags = JSON.parse(flagsEl.textContent) || {};
  } catch (e) {
    return;
  }

  var optionsEl = document.getElementById('recipe-size-options');
  var sizeOptions = {};
  if (optionsEl) {
    try {
      sizeOptions = JSON.parse(optionsEl.textContent) || {};
    } catch (e) {
      sizeOptions = {};
    }
  }

  var productSelect = document.getElementById('id_product');
  var sizeSelect = document.getElementById('id_size');
  var selectWrap = document.getElementById('recipe-size-select-wrap');
  var fixedEl = document.getElementById('recipe-size-fixed');
  var fixedHint = document.getElementById('recipe-size-fixed-hint');
  if (!productSelect || !sizeSelect || !selectWrap || !fixedEl) return;

  // Labels of the originally rendered options. They let a posted value that
  // is no longer offered (for example an unpriced size that the server has
  // already rejected) stay visible with its own label instead of vanishing.
  var originalLabels = {};
  Array.prototype.forEach.call(sizeSelect.options, function (option) {
    originalLabels[option.value] = option.textContent;
  });

  function rebuildSizeOptions(info, resetIfMissing) {
    if (!info) return;
    var sizes = info.sizes || [];
    var current = sizeSelect.value;
    var known = sizes.some(function (size) { return size.value === current; });

    sizeSelect.innerHTML = '';
    sizes.forEach(function (size) {
      var option = document.createElement('option');
      option.value = size.value;
      option.textContent = size.label;
      sizeSelect.appendChild(option);
    });

    if (sizes.length === 0) {
      var none = document.createElement('option');
      none.value = '';
      none.textContent = info.beverage
        ? 'No priced size for this product'
        : 'No size available';
      sizeSelect.appendChild(none);
      sizeSelect.value = '';
      return;
    }

    if (known) {
      sizeSelect.value = current;
    } else if (!resetIfMissing && current && originalLabels[current]) {
      // Keep the value the server is validating; its error is shown below.
      var keep = document.createElement('option');
      keep.value = current;
      keep.textContent = originalLabels[current];
      sizeSelect.appendChild(keep);
      sizeSelect.value = current;
    } else {
      sizeSelect.value = sizes[0].value;
    }
  }

  // Price text for the selected product + size.  The server sends one price
  // per offered size (a beverage uses its own Small/Medium/Large price; other
  // products keep their base price).  An unknown size returns '' so the
  // option keeps the price the server rendered.
  function priceForSelection(productValue, sizeValue) {
    var info = sizeOptions[productValue];
    var sizes = (info && info.sizes) || [];
    var match = null;
    for (var i = 0; i < sizes.length; i++) {
      if (sizes[i].value === sizeValue) {
        match = sizes[i];
        break;
      }
    }
    if (!match) return '';
    return match.price || '';
  }

  // Keep the Product field's price in step with the selected Size.  The
  // searchable input reads the option's data-price, so updating the attribute
  // and asking the dropdown to refresh shows the new price at once.
  function applyProductPrice() {
    var productValue = productSelect.value;
    if (!productValue) return;
    var option = productSelect.options[productSelect.selectedIndex];
    if (!option) return;
    var price = priceForSelection(productValue, sizeSelect.value);
    if (!price) return;
    option.setAttribute('data-price', price);
    var api = productSelect._searchableApi;
    if (api && typeof api.refresh === 'function') api.refresh();
  }

  function applyState(resetIfMissing) {
    var hasSizes = flags[productSelect.value];
    var info = sizeOptions[productSelect.value];
    // No product selected yet (or an unknown one): keep the dropdown available
    // so a normal size can still be chosen once a product is picked.
    var fixed = hasSizes === false && !(info && info.beverage);

    selectWrap.hidden = fixed;
    fixedEl.hidden = !fixed;
    if (fixedHint) fixedHint.hidden = !fixed;
    if (fixed) {
      // Rebuild as the single Regular option.  A previously selected sized
      // product may have left Small/Medium/Large here, and Regular ('none')
      // is the only size this product can submit.
      sizeSelect.innerHTML = '';
      var regular = document.createElement('option');
      regular.value = 'none';
      regular.textContent = originalLabels.none || 'Regular';
      sizeSelect.appendChild(regular);
      sizeSelect.value = 'none';
      return;
    }

    if (info) rebuildSizeOptions(info, resetIfMissing);
  }

  productSelect.addEventListener('change', function () {
    // A size that the newly selected product does not sell must not stay
    // selected: reset it to the first available size.
    applyState(true);
    applyProductPrice();
  });
  if (sizeSelect) sizeSelect.addEventListener('change', applyProductPrice);
  // The duplicate guard can move the Size on a product change; it calls this
  // so the displayed price follows the size it chose.
  productSelect.refreshRecipePrice = applyProductPrice;
  applyState(false);
  applyProductPrice();
})();

/**
 * Duplicate-recipe guard.
 * =======================
 * One live recipe (draft, waiting for approval, or approved) owns a
 * Product + Size configuration. The server enforces that rule; this block
 * keeps both dropdowns honest as they change:
 *
 *   - the Product dropdown disables products that already have a recipe for
 *     every size they sell;
 *   - the Size dropdown marks every size as "Available" or "Already has
 *     recipe" and disables the taken sizes.
 *
 * The current selection is never disabled (so the user can always move away,
 * and because a disabled option is not submitted); instead a note names the
 * blocking recipe and the submit button stays disabled until the conflict is
 * resolved.
 *
 * Only the New Recipe form gets this behaviour; editing an existing recipe
 * (including a pending revision) is never blocked.
 */
(function () {
  'use strict';

  var dataEl = document.getElementById('recipe-duplicate-guard');
  if (!dataEl) return;

  var data = {};
  try {
    data = JSON.parse(dataEl.textContent) || {};
  } catch (e) {
    return;
  }
  if (!data.enabled) return;

  var configs = data.configs || {};
  var productSizes = data.sizes || {};
  var sizeLabels = data.sizeLabels || {};
  var statusLabel = data.statusLabel || 'Already has recipe';
  var partialLabel = data.partialLabel || 'Partially configured';
  var availableLabel = data.availableLabel || 'Available';
  var activeStatuses = data.activeStatuses || ['draft', 'pending', 'approved'];

  var productSelect = document.getElementById('id_product');
  var sizeSelect = document.getElementById('id_size');
  var note = document.getElementById('recipe-duplicate-note');
  var sizeNote = document.getElementById('recipe-size-note');
  var submit = document.getElementById('recipe-submit');
  if (!productSelect) return;

  function isActive(entry) {
    for (var i = 0; i < activeStatuses.length; i++) {
      if (entry.status === activeStatuses[i]) return true;
    }
    return false;
  }

  // The newest live recipe owning the Product + Size, or null.
  function conflict(productValue, sizeValue) {
    if (!productValue || !sizeValue) return null;
    var list = configs[productValue] || [];
    var found = null;
    for (var i = 0; i < list.length; i++) {
      var entry = list[i];
      if (!isActive(entry)) continue;
      if (entry.size !== sizeValue) continue;
      if (!found || entry.revision > found.revision) found = entry;
    }
    return found;
  }

  // Sizes of this product that still have no live recipe.
  function availableSizes(productValue) {
    var sizes = productSizes[productValue] || [];
    var free = [];
    for (var i = 0; i < sizes.length; i++) {
      if (!conflict(productValue, sizes[i])) free.push(sizes[i]);
    }
    return free;
  }

  // True when at least one size is free.
  function hasFreeSize(productValue) {
    return availableSizes(productValue).length > 0;
  }

  // The sizes the Size control currently offers.  The server sends the same
  // list in both payloads; this keeps the choice within the visible options
  // when they differ (for example after a rebuilt beverage dropdown).
  function offeredSizes(productValue) {
    var sizes = productSizes[productValue] || [];
    if (!sizeSelect || !sizeSelect.options || !sizeSelect.options.length) {
      return sizes;
    }
    var offered = [];
    for (var i = 0; i < sizeSelect.options.length; i++) {
      if (sizeSelect.options[i].value) offered.push(sizeSelect.options[i].value);
    }
    if (!offered.length) return sizes;
    var filtered = offered.filter(function (size) {
      return sizes.indexOf(size) !== -1;
    });
    return filtered.length ? filtered : sizes;
  }

  // The first size of the product that is still free.  The preferred size
  // keeps its place at the front, so an available size is kept.
  function firstAvailableSize(productValue, preferredSize) {
    var sizes = offeredSizes(productValue).slice();
    if (preferredSize && sizes.indexOf(preferredSize) !== -1) {
      sizes.splice(sizes.indexOf(preferredSize), 1);
      sizes.unshift(preferredSize);
    }
    for (var i = 0; i < sizes.length; i++) {
      if (!conflict(productValue, sizes[i])) return sizes[i];
    }
    return '';
  }

  // Move the Size control to a free size after the product changes.  A valid
  // current value is kept, so the user's own choice is only replaced when it
  // is already taken.  When nothing is free the selection stays as it is and
  // the note explains the product is full.
  function chooseAvailableSize() {
    if (!sizeSelect) return;
    var productValue = productSelect.value || '';
    var sizes = offeredSizes(productValue);
    if (!productValue || !sizes.length) return;

    var sizeValue = sizeSelect.value;
    if (sizes.indexOf(sizeValue) === -1 || conflict(productValue, sizeValue)) {
      var nextSize = firstAvailableSize(productValue, sizeValue);
      if (nextSize) sizeSelect.value = nextSize;
    }
  }

  // An option's label without any status we previously appended.  Product
  // options come from the server; Size options are rebuilt on product change,
  // so data-base-label may be absent or stale.
  function baseLabel(option) {
    var stored = option.getAttribute('data-base-label');
    if (stored !== null) return stored;
    var label = option.textContent || '';
    [statusLabel, partialLabel, availableLabel].forEach(function (status) {
      var suffix = ' — ' + status;
      var index = label.indexOf(suffix);
      if (index !== -1) label = label.slice(0, index);
    });
    option.setAttribute('data-base-label', label);
    return label;
  }

  function markOption(option, status, disabled) {
    var label = baseLabel(option);
    option.disabled = !!disabled;
    if (status) {
      option.setAttribute('data-status', status);
      option.textContent = label + ' — ' + status;
    } else {
      option.removeAttribute('data-status');
      option.textContent = label;
    }
  }

  function selectedOption() {
    return productSelect.options[productSelect.selectedIndex] || null;
  }

  // Product-wide status.  It does not depend on the current selection, so it
  // stays the same when the dropdown opens, when the user searches, when
  // another product is chosen, or when Size changes.
  function productStatus(productValue) {
    var sizes = productSizes[productValue] || [];
    if (!sizes.length) return availableLabel;

    var occupied = 0;
    for (var i = 0; i < sizes.length; i++) {
      if (conflict(productValue, sizes[i])) occupied += 1;
    }
    if (occupied === 0) return availableLabel;
    if (occupied >= sizes.length) return statusLabel;
    return partialLabel;
  }

  function applySizes(productValue, chosenSize) {
    if (!sizeSelect) return;
    for (var i = 0; i < sizeSelect.options.length; i++) {
      var option = sizeSelect.options[i];
      if (!option.value || !productValue) {
        markOption(option, '', false);
        continue;
      }
      var clash = conflict(productValue, option.value);
      // The selected size stays enabled so the user can move away from it and
      // its value is still submitted; the note below and the disabled submit
      // button flag the conflict instead.
      markOption(
        option,
        clash ? statusLabel : availableLabel,
        !!clash && option.value !== chosenSize,
      );
    }
  }

  function sizeLabel(value) {
    return sizeLabels[value] || value;
  }

  function setNote(el, text) {
    if (!el) return;
    if (text) {
      el.textContent = text;
      el.hidden = false;
    } else {
      el.textContent = '';
      el.hidden = true;
    }
  }

  function apply() {
    var chosenSize = sizeSelect ? sizeSelect.value : '';
    var selected = selectedOption();
    var selectedValue = selected ? selected.value : '';

    for (var i = 0; i < productSelect.options.length; i++) {
      var option = productSelect.options[i];
      if (!option.value) continue;
      var status = productStatus(option.value);
      // Only a product with every valid size occupied is disabled; the
      // current selection stays enabled so its value still submits.
      markOption(
        option,
        status,
        status === statusLabel && option.value !== selectedValue,
      );
    }

    applySizes(selectedValue, chosenSize);

    var current = conflict(selectedValue, chosenSize);

    if (note) {
      if (selectedValue && productSizes[selectedValue]
          && productSizes[selectedValue].length
          && !hasFreeSize(selectedValue)) {
        note.textContent =
          'This product already has a recipe for every size. ' +
          'Use New Revision on an existing recipe to change it.';
        note.hidden = false;
      } else if (current) {
        note.textContent =
          'This product already has a recipe for ' + sizeLabel(current.size) +
          ' (revision ' + current.revision + '). Use New Revision on the ' +
          'existing recipe to change it.';
        note.hidden = false;
      } else {
        note.textContent = '';
        note.hidden = true;
      }
    }

    setNote(sizeNote, current
      ? 'The selected size (' + sizeLabel(chosenSize) + ') already has a ' +
        'recipe (revision ' + current.revision + '). Choose another size or ' +
        'use New Revision on the existing recipe.'
      : '');

    if (submit) submit.disabled = !!current;
  }

  // The size-control listener is registered first, so on a product change the
  // Size dropdown is already rebuilt when this runs.  The guard then moves to
  // an available Size instead of keeping a taken default.
  productSelect.addEventListener('change', function () {
    chooseAvailableSize();
    apply();
    // chooseAvailableSize() may have moved the Size without firing a change
    // event, so refresh the price shown in the Product field.
    if (typeof productSelect.refreshRecipePrice === 'function') {
      productSelect.refreshRecipePrice();
    }
  });
  if (sizeSelect) sizeSelect.addEventListener('change', apply);
  apply();
})();
