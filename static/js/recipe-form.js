/**
 * static/js/recipe-form.js
 * =========================
 * Add/Edit Recipe form — size control behaviour.
 *
 * A product with size variations (Product.has_sizes=True) needs an explicit
 * recipe size. A product without them always uses the canonical Regular size
 * ('none'), so the Size dropdown is replaced by a read-only "Regular (Default)"
 * label. The server form normalises the submitted size either way; this script
 * only keeps the control in sync with the selected product.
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

  var productSelect = document.getElementById('id_product');
  var sizeSelect = document.getElementById('id_size');
  var selectWrap = document.getElementById('recipe-size-select-wrap');
  var fixedEl = document.getElementById('recipe-size-fixed');
  var fixedHint = document.getElementById('recipe-size-fixed-hint');
  if (!productSelect || !sizeSelect || !selectWrap || !fixedEl) return;

  function applyState() {
    var hasSizes = flags[productSelect.value];
    // No product selected yet (or an unknown one): keep the dropdown available
    // so a normal size can still be chosen once a product is picked.
    var fixed = hasSizes === false;

    selectWrap.hidden = fixed;
    fixedEl.hidden = !fixed;
    if (fixedHint) fixedHint.hidden = !fixed;
    if (fixed) {
      sizeSelect.value = 'none';
    }
  }

  productSelect.addEventListener('change', applyState);
  applyState();
})();
