/**
 * static/js/packaging-rule-form.js
 * ================================
 * Add/Edit Packaging Rule form — Size and Order Type availability.
 *
 * The server renders one JSON blob (#packaging-rule-size-data) with, for every
 * selectable product:
 *   - the sizes that product actually sells (priced Small/Medium/Large for a
 *     beverage, only Regular for a food product without size variations);
 *   - the status of every (size, order type) combination: 'has_rule' when an
 *     active rule covers it, 'pending' when a proposal waits for approval.
 *
 * This script reflects that data in the form:
 *   - the Size dropdown is rebuilt for the selected product (no stale sizes);
 *   - a size is disabled when every order type of that size is already
 *     occupied, and is labelled "Fully Configured";
 *   - the Order Type dropdown is rebuilt for the selected product and size;
 *     a taken combination is disabled and labelled "Has Rule" or "Pending";
 *   - the first available size and the first available order type are chosen
 *     automatically, so the form never starts on a taken combination;
 *   - a short note explains why a combination is already taken.
 *
 * The value that is already selected is never disabled, so the user can keep
 * or change their own choice.  Changing the product clears the size, and
 * changing the size clears an order type that no longer applies.
 *
 * It never blocks a submission. The form, the services and the database
 * constraints stay the only authority on duplicates.
 */
(function () {
  'use strict';

  var FULLY_CONFIGURED_LABEL = 'Fully Configured';
  var SIZE_PLACEHOLDER = '— Select a size —';
  var ORDER_TYPE_PLACEHOLDER = '— Select an order type —';

  function boot() {
    var dataEl = document.getElementById('packaging-rule-size-data');
    var productSelect = document.getElementById('id_product_id');
    var sizeSelect = document.getElementById('id_size');
    var orderTypeSelect = document.getElementById('id_order_type');
    var noteEl = document.getElementById('packaging-rule-combination-note');
    var hintEl = document.getElementById('packaging-rule-size-hint');
    var modeEl = document.getElementById('packaging-rule-mode');
    if (!dataEl || !productSelect || !sizeSelect || !orderTypeSelect) return;

    // The Add form has no saved selection: a value the browser shows on load
    // is only the first option, not a choice.  The Edit form does have one.
    var isCreate = !!(modeEl && modeEl.value === 'create');

    var data = {};
    try {
      data = JSON.parse(dataEl.textContent) || {};
    } catch (e) {
      data = {};
    }

    // Order types come from the server-rendered <select>, so a new order type
    // is picked up without a change here.  Their labels are read once, before
    // any status suffix is added.
    var orderTypeBase = [];
    Array.prototype.forEach.call(orderTypeSelect.options, function (option) {
      if (!option.value) return;
      orderTypeBase.push({ value: option.value, label: option.textContent });
    });

    // Selections the server rendered (Edit form, or a form shown again after a
    // validation error) are kept, even when their combination is taken.
    var initialSize = sizeSelect.value;
    var initialOrderType = orderTypeSelect.value;

    function productInfo(pk) {
      return data[String(pk)] || null;
    }

    function statusFor(productPk, size, orderType) {
      var product = productInfo(productPk);
      if (!product || !size || !orderType) return '';
      return product.combos[size + ':' + orderType] || '';
    }

    function statusLabel(status) {
      if (status === 'has_rule') return 'Has Rule';
      if (status === 'pending') return 'Pending';
      return 'No Rule';
    }

    // A size is occupied only when every order type of it is taken.  One
    // existing rule is never enough to close a size.
    function sizeIsOccupied(productPk, size) {
      if (!orderTypeBase.length) return false;
      var index;
      for (index = 0; index < orderTypeBase.length; index += 1) {
        if (!statusFor(productPk, size, orderTypeBase[index].value)) {
          return false;
        }
      }
      return true;
    }

    function addOption(select, value, label, disabled) {
      var option = document.createElement('option');
      option.value = value;
      option.textContent = label;
      if (disabled) option.disabled = true;
      select.appendChild(option);
      return option;
    }

    function addBlankOption(select, label) {
      var blank = document.createElement('option');
      blank.value = '';
      blank.textContent = label;
      select.insertBefore(blank, select.options[0] || null);
      return blank;
    }

    function updateIndicator() {
      var product = productInfo(productSelect.value);
      var status = statusFor(productSelect.value, sizeSelect.value,
                             orderTypeSelect.value);
      var message = '';
      if (product && product.fullyConfigured) {
        // Only reachable when the server re-rendered a posted value: the
        // dropdown entry is disabled, so it cannot be picked normally.
        message = 'This product already has an active packaging rule for every '
          + 'size and every order type, so no new rule can be added. Edit an '
          + 'existing rule instead.';
      } else if (product && (!sizeSelect.value || !orderTypeSelect.value)) {
        message = 'No available size and order type is left for this product. '
          + 'Every combination already has a rule or a proposal waiting for '
          + 'approval.';
      } else if (status === 'has_rule') {
        message = 'This product, size and order type already have an active '
          + 'packaging rule. Choose another size or order type, or edit the '
          + 'existing rule instead.';
      } else if (status === 'pending') {
        message = 'A proposal for this product, size and order type is '
          + 'already waiting for Owner/Admin approval.';
      }
      if (noteEl) {
        noteEl.textContent = message;
        noteEl.hidden = !message;
      }
      if (hintEl) {
        var unsized = !!(product && product.sizes.length
                         && !product.hasSizes);
        hintEl.textContent = unsized
          ? 'This product has no size variations, so it always uses Regular.'
          : '';
        hintEl.hidden = !unsized;
      }
    }

    function renderSizes(keepValue, autoSelect) {
      var product = productInfo(productSelect.value);
      var previous = keepValue || '';
      sizeSelect.innerHTML = '';

      if (!product) {
        // No product chosen yet: keep the Size placeholder without choosing
        // a size.  The user must pick a Product first.
        sizeSelect.disabled = false;
        addOption(sizeSelect, '', SIZE_PLACEHOLDER, false);
        sizeSelect.value = '';
        return;
      }

      sizeSelect.disabled = false;
      if (!product.sizes.length) {
        addOption(sizeSelect, '', 'No size available for this product', true);
        return;
      }

      var values = [];
      var disabledValues = {};
      product.sizes.forEach(function (size) {
        var occupied = sizeIsOccupied(productSelect.value, size.value);
        var label = occupied
          ? size.label + ' — ' + FULLY_CONFIGURED_LABEL
          : size.label;
        // The size already chosen is never disabled, so the user can keep it.
        var disabled = occupied && size.value !== previous;
        addOption(sizeSelect, size.value, label, disabled);
        if (disabled) disabledValues[size.value] = true;
        values.push(size.value);
      });

      if (previous && values.indexOf(previous) !== -1) {
        // Editing an existing rule: keep its own size.
        sizeSelect.value = previous;
        return;
      }

      if (autoSelect) {
        // Take the first size, in the server's order, that is not complete.
        var index;
        for (index = 0; index < values.length; index += 1) {
          if (!disabledValues[values[index]]) {
            sizeSelect.value = values[index];
            return;
          }
        }
      }

      if (!product.hasSizes && values.indexOf('none') !== -1
          && !disabledValues.none) {
        // Meals and other products without size variations use Regular.
        sizeSelect.value = 'none';
        return;
      }

      addBlankOption(sizeSelect, SIZE_PLACEHOLDER);
      sizeSelect.value = '';
    }

    function renderOrderTypes(keepValue) {
      var productPk = productSelect.value;
      var size = sizeSelect.value;
      var previous = keepValue || '';
      orderTypeSelect.innerHTML = '';

      if (!productPk || !size) {
        // No product or no size chosen yet: keep the Order Type placeholder
        // and do not choose an order type automatically.
        orderTypeSelect.disabled = false;
        addOption(orderTypeSelect, '', ORDER_TYPE_PLACEHOLDER, false);
        orderTypeSelect.value = '';
        return false;
      }

      var rendered = [];
      orderTypeBase.forEach(function (base) {
        var status = statusFor(productPk, size, base.value);
        var label = status
          ? base.label + ' — ' + statusLabel(status)
          : base.label;
        // The order type already chosen is never disabled.
        rendered.push(addOption(orderTypeSelect, base.value, label,
                                !!status && base.value !== previous));
      });

      var keep = null;
      var firstFree = null;
      rendered.forEach(function (option) {
        if (option.value === previous) keep = option;
        if (!option.disabled && firstFree === null) firstFree = option;
      });

      var target = keep || firstFree;
      if (target) {
        orderTypeSelect.value = target.value;
        return true;
      }

      // Every order type is taken for this size.
      addBlankOption(orderTypeSelect, '— No order type available —');
      orderTypeSelect.value = '';
      return false;
    }

    /**
     * Choose the first size, in the server's order, that still has a free
     * order type, then choose that free order type.
     *
     * Returns false when every size is already complete.
     */
    function selectFirstAvailable(skipCurrent) {
      var product = productInfo(productSelect.value);
      if (!product || !product.sizes.length) return false;

      var values = product.sizes.map(function (entry) { return entry.value; });
      var start = values.indexOf(sizeSelect.value);
      if (start < 0) start = 0;
      else if (skipCurrent) start += 1;

      var step;
      for (step = 0; step < values.length; step += 1) {
        var candidate = values[(start + step) % values.length];
        if (sizeIsOccupied(productSelect.value, candidate)) continue;
        sizeSelect.value = candidate;
        if (renderOrderTypes('')) return true;
      }
      return false;
    }

    productSelect.addEventListener('change', function () {
      // Nothing chosen for the previous product may stay submitted.
      renderSizes('', true);
      if (!selectFirstAvailable(false)) {
        // No product chosen, or every combination is taken: clear the
        // dependent Order Type as well.
        renderOrderTypes('');
      }
      updateIndicator();
    });

    sizeSelect.addEventListener('change', function () {
      // Refresh the Order Type options for the new size at once.
      if (!renderOrderTypes('') && !selectFirstAvailable(true)) {
        // Nothing is left anywhere: clear the choice.
        renderOrderTypes('');
      }
      updateIndicator();
    });

    orderTypeSelect.addEventListener('change', updateIndicator);

    // Initial render.
    //   Add form  — choose the first available size and order type.
    //   Edit form — keep the selection the server rendered, so the rule keeps
    //               its own combination; fall back only when it is gone.
    if (isCreate) {
      if (productSelect.value) {
        // A product is already chosen (for example from a GET parameter or
        // after a validation error): fill Size and Order Type as before.
        renderSizes('', true);
        if (!selectFirstAvailable(false)) renderOrderTypes('');
      } else {
        // Empty Product field on first load: do not pick the first product.
        // Keep Size and Order Type on their placeholders.
        renderSizes('', false);
        renderOrderTypes('');
      }
    } else {
      renderSizes(initialSize, false);
      if (initialSize && sizeSelect.value === initialSize) {
        renderOrderTypes(initialOrderType);
      } else if (!selectFirstAvailable(false)) {
        renderOrderTypes('');
      }
    }
    updateIndicator();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }

  // Exposed for node:test, which loads this file without a DOM.
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = { boot: boot };
  }
})();
