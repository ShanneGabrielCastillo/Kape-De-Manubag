/**
 * Packaging Rule forms: "No packaging required" controls the Profile field.
 *
 * Ticking the box hides the entire Packaging Profile form group (label,
 * dropdown and help text) and clears the chosen value, so a profile can
 * never be submitted together with "No packaging required".  Unticking it
 * shows the group again.  The server keeps its own rule: exactly one of
 * the two fields must be provided.
 *
 * Used by the Add/Edit Packaging Rule page and by the Owner/Admin
 * Edit & Approve page.  The initial state comes from the checkbox the server
 * rendered, so a page shown again after a validation error keeps the right
 * state.
 *
 * If the Packaging Profile field has been enhanced by SearchableSelect, the
 * visible search input is also cleared (via api.refresh()) so it stays in
 * sync with the underlying <select>.
 */
(function () {
  'use strict';

  function boot() {
    var checkbox = document.getElementById('id_no_packaging');
    var profile  = document.getElementById('id_profile_id');
    var group    = document.getElementById('packaging-rule-profile-group');
    if (!checkbox || !profile || !group) return;

    function sync() {
      var noPackaging = !!checkbox.checked;
      group.hidden = noPackaging;
      if (group.style) group.style.display = noPackaging ? 'none' : '';

      if (noPackaging) {
        // Clear the underlying <select> value.
        profile.value = '';

        // If SearchableSelect has enhanced this element, refresh the visible
        // input so it shows the empty label instead of the previously chosen
        // profile name.
        if (profile._searchableApi && profile._searchableApi.refresh) {
          profile._searchableApi.refresh();
        }
      }
    }

    checkbox.addEventListener('change', sync);
    sync();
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
}());
