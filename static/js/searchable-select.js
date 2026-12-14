/**
 * static/js/searchable-select.js
 * ===============================
 * Lightweight searchable dropdown for long <select> lists.
 *
 * The original <select> stays in the form (hidden) and remains the source of
 * truth, so the submitted field name/value, server-side validation and any
 * existing `change` listeners are unchanged. Selecting a result sets the
 * select's value and dispatches a bubbling `change` event, which keeps the
 * recipe form's beverage size behaviour working.
 *
 * Markup contract:
 *   <select data-searchable-select="product"> ... </select>
 * Each option may carry `data-name` (searched text), `data-price` (price
 * shown beside the name) or `data-meta` (other detail such as a base unit).
 * Optional select attributes: data-placeholder, data-noun ("ingredients"),
 * data-empty-label. Without these the option text / product defaults are used.
 *
 * Dynamically added rows can call SearchableSelect.init(select); removed rows
 * should call SearchableSelect.destroy(select) to undo the DOM surgery and
 * remove the document-level listener.
 *
 * No dependencies; no innerHTML for item content.
 */
(function () {
  'use strict';

  var instanceCounter = 0;

  function normalize(value) {
    return String(value == null ? '' : value).toLowerCase().trim();
  }

  function optionName(option) {
    var name = option.getAttribute('data-name');
    return name || option.textContent || '';
  }

  function optionPrice(option) {
    return option.getAttribute('data-price') || '';
  }

  function optionMeta(option) {
    return option.getAttribute('data-meta') || optionPrice(option) || '';
  }

  function optionStatus(option) {
    return option.getAttribute('data-status') || '';
  }

  function filterOptions(options, query) {
    var q = normalize(query);
    return options.filter(function (option) {
      if (!option.value) return q === '';
      return normalize(optionName(option)).indexOf(q) !== -1;
    });
  }

  function init(select) {
    if (!select) return null;
    if (select._searchableApi) return select._searchableApi;
    select.dataset.searchableReady = '1';

    var options = Array.prototype.slice.call(select.options);
    var noun = select.getAttribute('data-noun') || 'products';
    var emptyLabel = select.getAttribute('data-empty-label') || 'No product selected';
    var wrapper = document.createElement('div');
    wrapper.className = 'searchable-select';

    var inputId = (select.id || 'searchable-' + (++instanceCounter)) + '-search';
    var listId = inputId + '-list';

    var input = document.createElement('input');
    input.type = 'text';
    input.id = inputId;
    input.className = 'form-control searchable-select__input';
    input.setAttribute('role', 'combobox');
    input.setAttribute('autocomplete', 'off');
    input.setAttribute('aria-autocomplete', 'list');
    input.setAttribute('aria-haspopup', 'listbox');
    input.setAttribute('aria-expanded', 'false');
    input.setAttribute('aria-controls', listId);
    input.setAttribute(
      'placeholder',
      select.getAttribute('data-placeholder') || 'Search products…'
    );
    if (select.required || select.getAttribute('aria-required') === 'true') {
      input.setAttribute('aria-required', 'true');
    }
    if (select.disabled) input.disabled = true;

    var list = document.createElement('ul');
    list.className = 'searchable-select__list';
    list.id = listId;
    list.setAttribute('role', 'listbox');
    list.hidden = true;

    // Keep the label working: point it at the visible combobox input.
    var labels = [];
    if (document.querySelectorAll && select.id) {
      labels = document.querySelectorAll('label[for="' + select.id + '"]');
    }
    for (var l = 0; l < labels.length; l++) {
      labels[l].setAttribute('for', inputId);
    }

    var parent = select.parentNode;
    parent.insertBefore(wrapper, select);
    wrapper.appendChild(select);
    wrapper.appendChild(input);
    wrapper.appendChild(list);
    select.hidden = true;
    select.classList.add('searchable-select__native');

    var visible = [];
    var activeIndex = -1;
    var isOpen = false;

    function selectedOption() {
      return select.options[select.selectedIndex] || null;
    }

    function selectedText() {
      var option = selectedOption();
      if (!option || !option.value) return '';
      var name = optionName(option);
      var meta = optionMeta(option);
      return meta ? name + ' — ' + meta : name;
    }

    function dispatchChange() {
      var evt;
      if (typeof Event === 'function') {
        evt = new Event('change', { bubbles: true });
      } else if (document.createEvent) {
        evt = document.createEvent('HTMLEvents');
        evt.initEvent('change', true, false);
      }
      if (select.dispatchEvent && evt) select.dispatchEvent(evt);
    }

    function choose(option) {
      if (!option || option.disabled) return;
      select.value = option.value;
      dispatchChange();
      input.value = selectedText();
      close();
      if (input.setSelectionRange) {
        try {
          input.setSelectionRange(input.value.length, input.value.length);
        } catch (e) { /* no caret support (e.g. some mobile browsers) */ }
      }
    }

    function matchingOptions(query) {
      return filterOptions(options, query);
    }

    function setActive(index) {
      activeIndex = index;
      for (var i = 0; i < visible.length; i++) {
        var item = list.children[i];
        if (!item) continue;
        if (i === index) item.classList.add('is-active');
        else item.classList.remove('is-active');
        item.setAttribute('aria-selected', i === index ? 'true' : 'false');
      }
      var active = index >= 0 ? list.children[index] : null;
      if (active) input.setAttribute('aria-activedescendant', active.id);
      else input.removeAttribute('aria-activedescendant');
    }

    function buildItem(option, index) {
      var item = document.createElement('li');
      item.className = 'searchable-select__option';
      if (!option.value) item.classList.add('searchable-select__option--empty');
      if (option.disabled) {
        // Shown (so the reason is visible) but not selectable.
        item.classList.add('searchable-select__option--disabled');
        item.setAttribute('aria-disabled', 'true');
      }
      item.id = listId + '-option-' + index;
      item.setAttribute('role', 'option');
      item.setAttribute('aria-selected', 'false');

      var name = document.createElement('span');
      name.className = 'searchable-select__name';
      name.textContent = option.value ? optionName(option) : emptyLabel;
      item.appendChild(name);

      var meta = optionMeta(option);
      if (option.value && meta) {
        var metaEl = document.createElement('span');
        metaEl.className = optionPrice(option)
          ? 'searchable-select__price'
          : 'searchable-select__meta';
        metaEl.textContent = meta;
        item.appendChild(metaEl);
      }

      // "Already has recipe": a state badge, not part of the search text.
      var status = optionStatus(option);
      if (option.value && status) {
        var statusEl = document.createElement('span');
        statusEl.className = 'searchable-select__status';
        statusEl.textContent = status;
        item.appendChild(statusEl);
      }

      // Keep focus in the input so the click selects instead of only blurring.
      item.addEventListener('mousedown', function (evt) {
        if (evt && evt.preventDefault) evt.preventDefault();
      });
      item.addEventListener('click', function () {
        choose(option);
      });
      return item;
    }

    function render(query) {
      visible = matchingOptions(query);
      list.textContent = '';

      if (!visible.length) {
        var empty = document.createElement('li');
        empty.className = 'searchable-select__empty';
        empty.setAttribute('role', 'status');
        empty.textContent = query
          ? 'No ' + noun + ' match “' + query + '”.'
          : 'No ' + noun + ' available.';
        list.appendChild(empty);
        activeIndex = -1;
        input.removeAttribute('aria-activedescendant');
        return;
      }

      for (var i = 0; i < visible.length; i++) {
        list.appendChild(buildItem(visible[i], i));
      }

      // Prefer the selected product; otherwise skip the empty row and start
      // on the first real result so Enter does not clear the field.
      var preferred = -1;
      var selected = selectedOption();
      for (var j = 0; j < visible.length; j++) {
        if (selected && selected.value && visible[j] === selected) {
          preferred = j;
          break;
        }
      }
      if (preferred < 0) {
        for (var k = 0; k < visible.length; k++) {
          if (visible[k].value && !visible[k].disabled) { preferred = k; break; }
        }
      }
      if (preferred < 0) {
        for (var n = 0; n < visible.length; n++) {
          if (visible[n].value) { preferred = n; break; }
        }
      }
      if (preferred < 0) preferred = 0;
      setActive(preferred);
    }

    function scrollActiveIntoView() {
      var active = activeIndex >= 0 ? list.children[activeIndex] : null;
      if (active && typeof active.scrollIntoView === 'function') {
        active.scrollIntoView({ block: 'nearest' });
      }
    }

    function open(query) {
      list.hidden = false;
      isOpen = true;
      input.setAttribute('aria-expanded', 'true');
      render(query);
    }

    function close() {
      list.hidden = true;
      isOpen = false;
      input.setAttribute('aria-expanded', 'false');
      input.removeAttribute('aria-activedescendant');
    }

    input.addEventListener('focus', function () {
      // Select the current text so typing replaces it instead of appending.
      if (input.value && input.select) input.select();
      open('');
    });

    input.addEventListener('input', function () {
      open(input.value);
    });

    input.addEventListener('keydown', function (evt) {
      var key = evt.key;
      if (key === 'ArrowDown' || key === 'ArrowUp') {
        if (evt.preventDefault) evt.preventDefault();
        if (!isOpen) { open(input.value); return; }
        if (!visible.length) return;
        var delta = key === 'ArrowDown' ? 1 : -1;
        var next = activeIndex;
        // Skip disabled results (e.g. "Already has recipe") when moving.
        for (var step = 0; step < visible.length; step++) {
          next += delta;
          if (next < 0) next = visible.length - 1;
          if (next >= visible.length) next = 0;
          if (!visible[next].disabled) break;
        }
        setActive(next);
        scrollActiveIntoView();
      } else if (key === 'Enter') {
        if (isOpen && activeIndex >= 0 && visible[activeIndex]) {
          if (evt.preventDefault) evt.preventDefault();
          choose(visible[activeIndex]);
        }
      } else if (key === 'Escape') {
        if (isOpen) {
          if (evt.preventDefault) evt.preventDefault();
          input.value = selectedText();
          close();
        }
      } else if (key === 'Tab') {
        close();
      }
    });

    input.addEventListener('blur', function () {
      close();
      input.value = selectedText();
    });

    function onDocumentClick(evt) {
      if (!isOpen) return;
      if (wrapper.contains && !wrapper.contains(evt.target)) close();
    }
    if (document.addEventListener) {
      document.addEventListener('click', onDocumentClick);
    }

    function destroy() {
      if (!wrapper.parentNode) return;
      if (document.removeEventListener) {
        document.removeEventListener('click', onDocumentClick);
      }
      // Restore the label and move the original select back into place.
      for (var i = 0; i < labels.length; i++) {
        labels[i].setAttribute('for', select.id);
      }
      var parent = wrapper.parentNode;
      parent.insertBefore(select, wrapper);
      parent.removeChild(wrapper);
      select.hidden = false;
      select.classList.remove('searchable-select__native');
      delete select.dataset.searchableReady;
      delete select._searchableApi;
    }

    input.value = selectedText();

    var api = {
      select: select,
      input: input,
      list: list,
      wrapper: wrapper,
      open: open,
      close: close,
      focus: function () { if (input.focus) input.focus(); },
      // Re-read the selected option's text.  Callers that change an option's
      // data-price (for example the Recipe form when Size changes) use this
      // so the input shows the new price immediately.
      refresh: function () {
        if (!isOpen) input.value = selectedText();
      },
      destroy: destroy,
      filter: function (query) {
        return matchingOptions(query).map(function (option) {
          return option.value;
        });
      },
      visibleValues: function () {
        return visible.map(function (option) { return option.value; });
      },
      activeIndex: function () { return activeIndex; },
      choose: choose,
    };
    select._searchableApi = api;
    return api;
  }

  function destroy(select) {
    if (select && select._searchableApi) select._searchableApi.destroy();
  }

  function initWithin(root) {
    if (!root || !root.querySelectorAll) return [];
    var selects = root.querySelectorAll('select[data-searchable-select]');
    var apis = [];
    for (var i = 0; i < selects.length; i++) {
      var api = init(selects[i]);
      if (api) apis.push(api);
    }
    return apis;
  }

  function boot() {
    initWithin(document);
  }

  if (typeof window !== 'undefined') {
    window.SearchableSelect = {
      init: init,
      initWithin: initWithin,
      destroy: destroy,
      normalize: normalize,
      filterOptions: filterOptions,
    };
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
