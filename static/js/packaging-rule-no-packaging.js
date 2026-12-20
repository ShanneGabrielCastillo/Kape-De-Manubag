/**
 * Packaging Rule forms: "Use packaging profile" controls the Profile field.
 *
 * Turning the toggle ON shows the entire Packaging Profile form group (label,
 * dropdown and help text).  Turning it OFF hides the group and clears the
 * chosen value, so a profile can never be submitted with the toggle off.
 * The form maps ON to no_packaging=False and OFF to no_packaging=True.
 *
 * Used by the Add/Edit Packaging Rule page, the Cashier proposal edit page,
 * and the Owner/Admin Edit & Approve page.  The initial state comes from the
 * checkbox the server rendered, so existing records and pages shown again
 * after a validation error keep the right state.
 *
 * If the Packaging Profile field has been enhanced by SearchableSelect, the
 * visible search input is also cleared (via api.refresh()) so it stays in
 * sync with the underlying <select>.
 */
(function () {
  'use strict';

  function boot() {
    var checkbox = document.getElementById('id_use_packaging_profile');
    var profile  = document.getElementById('id_profile_id');
    var group    = document.getElementById('packaging-rule-profile-group');
    if (!checkbox || !profile || !group) return;

    function sync() {
      var useProfile = !!checkbox.checked;
      group.hidden = !useProfile;
      if (group.style) group.style.display = useProfile ? '' : 'none';

      if (!useProfile) {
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
