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
      sizeSelect.value = 'none';
      return;
    }

    if (info) rebuildSizeOptions(info, resetIfMissing);
  }

  productSelect.addEventListener('change', function () {
    // A size that the newly selected product does not sell must not stay
    // selected: reset it to the first available size.
    applyState(true);
  });
  applyState(false);
})();
