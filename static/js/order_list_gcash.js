/**
 * Narrow row helpers for live GCash actions on the staff order list.
 *
 * Cancelled orders must stay cancelled and must never expose Pay, Verify or
 * preparation actions.  A pending GCash proof on a cancelled order gets the
 * Review GCash action until it is rejected; then the row shows the rejected
 * badge and the action is removed.  The normal awaiting_payment Verify path is
 * kept intact in the same helper so the template has one tested code path.
 *
 * No dependencies: plain browser script, also loaded by node:vm tests.
 */
(function (global) {
  'use strict';

  function isCancelledPending(row) {
    if (!row || !row.dataset) return false;
    if ((row.dataset.status || '') !== 'cancelled') return false;
    if (row.dataset.isPaid === 'true') return false;
    if ((row.dataset.paymentMethod || 'cash') !== 'gcash') return false;
    return (row.dataset.gcashStatus || 'none') === 'pending';
  }

  function makeActionButton(doc, className, label, iconName) {
    var btn = doc.createElement('button');
    btn.type = 'button';
    btn.className = className;
    if (iconName) {
      var icon = doc.createElement('i');
      icon.className = 'btn-icon';
      icon.setAttribute('aria-hidden', 'true');
      icon.dataset.lucide = iconName;
      btn.appendChild(icon);
    }
    btn.appendChild(doc.createTextNode(label));
    return btn;
  }

  function createReviewButton(doc, row) {
    var btn = makeActionButton(
      doc,
      'btn btn-sm btn-outline js-gcash-review',
      'Review GCash',
      'clipboard-list'
    );
    btn.dataset.orderId = row.dataset.orderId || '';
    btn.dataset.detailUrl = row.dataset.gcashDetailUrl || '';
    btn.dataset.verifyUrl = '';
    btn.dataset.rejectUrl = row.dataset.gcashRejectUrl || '';
    return btn;
  }

  function createVerifyButton(doc, row) {
    var btn = makeActionButton(
      doc,
      'btn btn-sm btn-primary js-gcash-verify',
      'Verify GCash',
      'badge-check'
    );
    btn.dataset.orderId = row.dataset.orderId || '';
    btn.dataset.detailUrl = row.dataset.gcashDetailUrl || '';
    btn.dataset.verifyUrl = row.dataset.gcashVerifyUrl || '';
    btn.dataset.rejectUrl = row.dataset.gcashRejectUrl || '';
    return btn;
  }

  function showCancelledReview(row, doc) {
    if (!isCancelledPending(row)) return false;
    var payCell = row.cells && row.cells[6];
    if (!payCell) return false;
    payCell.replaceChildren(createReviewButton(doc || global.document, row));
    return true;
  }

  function showCancelledRejected(row) {
    row.dataset.gcashStatus = 'rejected';
    var payCell = row.cells && row.cells[6];
    if (payCell) {
      payCell.innerHTML =
        '<span class="badge" style="background:#fee2e2;color:#991b1b;' +
        'font-size:0.8rem;padding:5px 10px">' +
        '<i data-lucide="circle-x" class="status-icon" aria-hidden="true"></i>' +
        ' GCash Rejected</span>';
    }
  }

  function showAwaitingVerify(row, doc) {
    var payCell = row.cells && row.cells[6];
    if (!payCell) return false;
    payCell.replaceChildren(createVerifyButton(doc || global.document, row));
    return true;
  }

  // Apply the cancelled status_changed payload.  The caller has already
  // rendered the cancelled status badge; this only updates the payment cell
  // and row datasets, never the status badge.
  function applyCancelledStatus(row, data, doc) {
    var opts = data || {};
    row.dataset.status = 'cancelled';
    row.dataset.isPaid = opts.isPaid ? 'true' : 'false';
    if (opts.gcashStatus) row.dataset.gcashStatus = opts.gcashStatus;
    if (opts.paymentMethod) row.dataset.paymentMethod = opts.paymentMethod;
    if (isCancelledPending(row)) {
      return showCancelledReview(row, doc);
    }
    var payCell = row.cells && row.cells[6];
    if (payCell) payCell.innerHTML = '';
    return false;
  }

  // Handle a GCash submission event before the normal awaiting logic runs.
  // Returns 'cancelled' when the row is cancelled (caller must stop), or
  // 'awaiting'/'none' so the caller can continue its existing badge/toast
  // handling.  For awaiting_payment the Verify button is rendered here.
  function handleGcashSubmitted(row, data, doc) {
    var gcashStatus = (data && data.gcash_status) || 'pending';
    row.dataset.gcashStatus = gcashStatus;
    var status = row.dataset.status || '';
    var isPaid = row.dataset.isPaid === 'true';
    var paymentMethod = row.dataset.paymentMethod || 'cash';

    if (status === 'cancelled') {
      if (gcashStatus === 'rejected') {
        showCancelledRejected(row);
      } else if (isCancelledPending(row)) {
        showCancelledReview(row, doc);
      }
      return 'cancelled';
    }

    if (status === 'awaiting_payment' && gcashStatus === 'pending' &&
        !isPaid && paymentMethod === 'gcash') {
      showAwaitingVerify(row, doc);
      return 'awaiting';
    }
    return 'none';
  }

  function applyCancelledRejected(row) {
    showCancelledRejected(row);
  }

  global.OrderListGcash = {
    isCancelledPending: isCancelledPending,
    showCancelledReview: showCancelledReview,
    showAwaitingVerify: showAwaitingVerify,
    applyCancelledStatus: applyCancelledStatus,
    applyCancelledRejected: applyCancelledRejected,
    handleGcashSubmitted: handleGcashSubmitted,
  };
})(typeof window !== 'undefined' ? window : globalThis);
