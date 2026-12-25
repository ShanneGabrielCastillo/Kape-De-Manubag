/**
 * Staff live updates — Stage 2 (HTTP polling).
 *
 * This module used to open one persistent EventSource per staff tab. It now
 * runs two short-lived polling tasks through the shared engine:
 *
 *   1. the signed order feed (KDMOrderFeed) every `data-live-interval`
 *      (10 s, dashboard 30 s) — visible; 30 s while the tab is hidden,
 *      or paused while hidden when the page sets data-live-hidden="pause"
 *      (the dashboard). A paused feed resumes from its committed
 *      watermark on the immediate visible refresh, so no row is skipped.
 *      Feed rows are diffed here into the same events the old stream
 *      produced, so page code keeps its existing handlers:
 *          new_order       a row whose id is above the baseline boundary
 *                          and that this tab has not reported yet
 *          status_changed  status / is_paid changed for a known order
 *          gcash_submitted gcash_status became "pending" while awaiting or cancelled
 *          gcash_rejected  gcash_status became "rejected"
 *
 *   2. the awaiting-payment count every 30 s (paused while hidden) for the
 *      notification badge. The badge also reacts immediately to the events
 *      above, and each response carries the complete set of awaiting
 *      order ids, so the badge reconciles membership instead of
 *      trusting an increment/decrement counter.
 *
 * Notification correctness: a new-order toast/sound is suppressed when the
 * order is already in the DOM (an order can commit between the page's
 * boundary aggregate and its row query) and when this terminal created it.
 */
window.RealtimeConnection = (function () {
  'use strict';

  const listeners = {};
  const selfOrderIds = new Set();
  const selfRequestTokens = new Set();
  const MAX_SELF_TRACKED = 200;

  let feed = null;
  let connected = false;
  // The reasons order_feed.js reports as a *forced* resynchronisation: the
  // feed's position is replaced by a newer baseline, so rows changed since
  // the last delivered position are skipped. Anything else (a network error,
  // a retry, a 401/403) must never reload the page.
  const FORCED_RESYNC_REASONS = new Set([
    'invalid_cursor', 'resync_required', 'batch_budget', 'malformed_page',
  ]);
  let resyncReloading = false;   // at most one reload per page lifecycle

  function on(eventType, callback) {
    if (!listeners[eventType]) listeners[eventType] = [];
    listeners[eventType].push(callback);
  }

  function dispatch(eventType, data) {
    (listeners[eventType] || []).forEach((cb) => {
      try { cb(data); } catch (err) { console.error('[Live] listener failed:', err); }
    });
  }

  function trim(set) {
    if (set.size <= MAX_SELF_TRACKED) return;
    const first = set.values().next().value;
    set.delete(first);
  }

  // Mark an order as created by this terminal so its echo is ignored.
  function ignoreOrder(orderId) {
    if (orderId === undefined || orderId === null) return;
    selfOrderIds.add(String(orderId));
    trim(selfOrderIds);
  }

  function isSelfOrder(orderId) {
    return orderId !== undefined && orderId !== null && selfOrderIds.has(String(orderId));
  }

  // Kept for main.js compatibility: the POS marks the token it is about to
  // submit. Polling has no broadcast echo, but the API is preserved so
  // callers do not need to know which transport is in use.
  function ignoreToken(token) {
    if (!token) return;
    selfRequestTokens.add(String(token));
    trim(selfRequestTokens);
  }

  function isSelfToken(token) {
    return !!token && selfRequestTokens.has(String(token));
  }

  function statusLabel(status) {
    if (window.STATUS_LABELS && window.STATUS_LABELS[status]) {
      return window.STATUS_LABELS[status];
    }
    if (feed) return feed.statusLabel(status);
    return status || '';
  }

  function orderTypeLabel(raw) {
    if (feed) return feed.orderTypeLabel(raw);
    return raw === 'dine_in' ? 'Dine-In' : (raw === 'take_out' ? 'Take-Out' : raw);
  }

  // Feed row → the payload shape the existing template handlers expect.
  function newOrderPayload(row) {
    return {
      order_id: row.order_id,
      order_number: row.order_number,
      queue_number: row.queue_number || null,
      customer_name: row.customer_name,
      // The old broadcast sent the display label here; keep that contract.
      order_type: orderTypeLabel(row.order_type),
      order_type_raw: row.order_type,
      item_count: row.item_count === undefined ? null : row.item_count,
      total: Number(row.total),
      status: row.status,
      status_display: statusLabel(row.status),
      is_paid: !!row.is_paid,
      payment_method: row.payment_method,
      gcash_status: row.gcash_status,
      created_at_ts: row.created_at_ts,
    };
  }

  function statusPayload(row) {
    return {
      order_id: row.order_id,
      order_number: row.order_number,
      new_status: row.status,
      new_status_display: statusLabel(row.status),
      is_paid: !!row.is_paid,
      payment_method: row.payment_method,
      gcash_status: row.gcash_status,
    };
  }

  function inDom(orderId) {
    try {
      return !!document.querySelector(`[data-order-id="${orderId}"]`);
    } catch (err) {
      return false;
    }
  }

  // The state the page rendered for an order, used by the feed to diff the
  // first poll against the DOM. A row without data-status (e.g. a table that
  // does not track live status) returns null, so it can never produce a
  // false status change.
  function renderedSnapshot(orderId) {
    try {
      const row = document.querySelector(`[data-order-id="${orderId}"]`);
      if (!row || !row.dataset || !row.dataset.status) return null;
      return {
        status: row.dataset.status,
        is_paid: row.dataset.isPaid === 'true',
        gcash_status: row.dataset.gcashStatus || 'none',
      };
    } catch (err) {
      return null;
    }
  }

  function handleRow(row, meta) {
    if (meta && meta.isNewCandidate) {
      dispatch('new_order', newOrderPayload(row));
    }
    if (meta && meta.statusChanged) {
      dispatch('status_changed', statusPayload(row));
    }
    if (meta && meta.gcashSubmitted) {
      dispatch('gcash_submitted', {
        order_id: row.order_id,
        order_number: row.order_number,
        gcash_status: row.gcash_status,
      });
    }
    if (meta && meta.gcashRejected) {
      dispatch('gcash_rejected', {
        order_id: row.order_id,
        order_number: row.order_number,
        gcash_status: row.gcash_status,
        status: row.status,
      });
    }
  }

  // ── Awaiting-payment badge polling ─────────────────────────────────────────
  let badgePoller = null;
  let badgeApply = null;

  function startBadgePolling(applyCount, requestStart) {
    badgeApply = applyCount;
    if (!window.KDMPoll) return;
    if (badgePoller) { badgePoller.stop(); badgePoller = null; }
    const url = window.KDM_URLS && window.KDM_URLS.awaitingCount;
    if (!url) return;
    badgePoller = window.KDMPoll.create({
      url: url,
      interval: 30000,          // visible
      hiddenInterval: null,     // paused while hidden
      onData: (data) => {
        if (!data || typeof data.count !== 'number') return;
        if (badgeApply) badgeApply(data);
      },
      // The badge has to know when the request that produced a response
      // actually started: local changes recorded before that instant are
      // already reflected in the response and must not be replayed over it.
      onRequestStart: () => {
        if (requestStart) requestStart();
      },
      onAuthExpired: () => {
        // Session ended: stop all polling; the page will redirect on the
        // next user navigation. No infinite retry loop. The badge drops its
        // pre-logout view instead of showing a count nothing will update.
        if (badgeApply) badgeApply(null);
      },
      // A lost role is terminal for this poller too (the engine has already
      // stopped it), so the badge must be reset the same way. MFA 403s
      // navigate away inside the engine and never reach this hook.
      onForbidden: () => {
        if (badgeApply) badgeApply(null);
      },
    });
    badgePoller.start();
  }

  function connect() {
    if (connected) return;
    connected = true;

    const urls = window.KDM_URLS || {};
    const body = (document.body && document.body.dataset) || {};
    const interval = Number(body.liveInterval) || 10000;
    // Pages that opt in (data-live-hidden="pause") stop the feed entirely
    // while the tab is hidden: becoming visible refreshes immediately and
    // the feed continues from its committed watermark, so no update is lost.
    const pauseHiddenFeed = body.liveHidden === 'pause';
    // Opt-in only (data-live-resync="reload"): a forced resync cannot recover
    // the rows it skipped, so only a page that can rebuild itself from the
    // server recovers automatically. The POS holds unsaved order state and
    // deliberately does not opt in.
    const reloadOnResync = body.liveResync === 'reload';

    if (window.KDMOrderFeed && urls.orderLiveBaseline && urls.orderLiveFeed) {
      feed = window.KDMOrderFeed.create({
        baselineUrl: urls.orderLiveBaseline,
        feedUrl: urls.orderLiveFeed,
        pageMaxOrderId: body.pageMaxOrderId !== undefined && body.pageMaxOrderId !== ''
          ? Number(body.pageMaxOrderId) : null,
        pageRenderedAt: body.pageRenderedAt || null,
        statusLabels: window.STATUS_LABELS || null,
        interval: interval,
        hiddenInterval: pauseHiddenFeed ? null : 30000,
        initialSnapshot: renderedSnapshot,
        onRow: handleRow,
        onBaseline: (info) => dispatch('_baseline', info),
        onBaselineError: () => dispatch('_baseline_error', {}),
        onStateChange: (state, detail) => dispatch('_state', { state, detail }),
        onAuthExpired: () => dispatch('_auth_expired', {}),
        onForbidden: () => dispatch('_forbidden', {}),
        onGiveUp: () => dispatch('_gave_up', {}),
        // Forced resynchronisation: the new baseline skipped every row changed
        // since the last delivered position. An opted-in page reloads once to
        // rebuild its rows and mint a fresh baseline; every other page keeps
        // its current behaviour (no reload, no notification).
        onResync: (reason) => {
          if (!reloadOnResync || resyncReloading) return;
          if (!FORCED_RESYNC_REASONS.has(reason)) return;
          if (!window.location || typeof window.location.reload !== 'function') return;
          resyncReloading = true;
          window.location.reload();
        },
      });
      feed.start();
    }
  }

  function disconnect() {
    connected = false;
    if (feed) { feed.stop(); feed = null; }
    if (badgePoller) { badgePoller.stop(); badgePoller = null; }
    badgeApply = null;
  }

  return {
    connect,
    on,
    disconnect,
    ignoreOrder,
    isSelfOrder,
    ignoreToken,
    isSelfToken,
    startBadgePolling,
  };
})();

document.addEventListener('DOMContentLoaded', () => {
  // Start the live feed when the page opts in (dashboard, order list, POS)
  // or when a notification badge is present (any staff page).
  const hasBadge = !!(
    document.getElementById('topbar-awaiting-badge') ||
    document.getElementById('sidebar-awaiting-badge')
  );
  if (document.body.dataset.realtime === 'true' || hasBadge) {
    RealtimeConnection.connect();
  }
});

window.addEventListener('beforeunload', () => {
  RealtimeConnection.disconnect();
});

// ── Notification helpers ─────────────────────────────────────────────────

function playNotificationSound() {
  const audio = document.getElementById('new-order-sound');
  if (audio) {
    audio.play().catch(() => {});
  }
}

function showNewOrderNotification(order) {
  if (!order) return;
  // Never notify a terminal about an order it just placed itself.
  if (RealtimeConnection.isSelfToken(order.request_token) ||
      RealtimeConnection.isSelfOrder(order.order_id)) return;
  // Never notify about a row the page already rendered: the baseline
  // boundary can lag the row query, so an id above the boundary may already
  // be in the DOM. Update-only for that row; no toast, no sound.
  if (document.querySelector(`[data-order-id="${order.order_id}"]`)) return;
  if (typeof showToast === 'function') {
    showToast(
      `🔔 New Order #${order.queue_number || order.order_number} — ${order.customer_name}`,
      'success',
      6000
    );
  }
  playNotificationSound();
  const badge = document.querySelector('.sidebar-link .badge-pending, .sidebar-link .badge-awaiting-payment');
  if (badge) {
    badge.classList.add('badge-pulse');
    setTimeout(() => badge.classList.remove('badge-pulse'), 1000);
  }
}

RealtimeConnection.on('new_order', showNewOrderNotification);


// ── Awaiting-payment badge ───────────────────────────────────────────────────
// One module drives the mobile top-bar badge and the desktop sidebar badge.
// The server's id snapshot (polled every 30 s, paused while hidden) is
// authoritative: it replaces the membership set, then only the local
// membership changes recorded after that request actually began are replayed
// on top. A change recorded earlier is older than the server read, so it is
// already reflected in the snapshot; replaying it could resurrect membership
// the server has moved past. Replaying set operations is idempotent, so a
// change made while a request was in flight survives an older snapshot and
// duplicate events are harmless.
window.TopbarOrderBadge = (function () {
  // Distinct local membership changes kept between two snapshots. Hitting this
  // bound means the local view can no longer be reconciled reliably, so the
  // badge is suspended until the next snapshot instead of silently dropping
  // operations and showing a drifted number (_suspend).
  const MAX_PENDING_OPS = 200;

  const _awaitingIds = new Set();
  // normalized id -> { op: 'add' | 'remove', seq } recorded after the current
  // snapshot request began. A Map keeps at most one operation per order, so
  // the log is bounded by the number of distinct orders touched, not by the
  // number of events.
  const _pendingOps = new Map();
  let _opSeq = 0;               // monotonic counter, bumped by every _record
  let _snapshotBoundary = 0;    // ops at or below this predate the in-flight request
  let _count = 0;
  let _authoritativeCount = 0;  // last count the server reported
  let _identityMode = false;    // true once a complete ids snapshot arrived
  let _suspended = false;       // op-log overflow: wait for a snapshot

  let _badge = null;
  let _link = null;
  let _sidebarBadge = null;
  let _sidebarLink = null;

  // Integer event ids and JSON-sourced ids are the same order: compare as
  // strings everywhere so 7 and "7" can never both be counted.
  function _normalizeId(raw) {
    // Event payloads may carry a string or a number while JSON snapshots
    // carry numbers, so both map to the same string key. Only a finite
    // number can be an order id: NaN and +-Infinity cannot, and neither can
    // an empty string, null, undefined or a non-primitive.
    if (typeof raw === 'string') return raw === '' ? null : raw;
    if (typeof raw === 'number') return Number.isFinite(raw) ? String(raw) : null;
    return null;
  }

  function _renderOne(badgeEl, linkEl, count) {
    if (!badgeEl) return;
    if (count > 0) {
      badgeEl.textContent = count > 99 ? '99+' : String(count);
      badgeEl.style.display = 'flex';
    } else {
      badgeEl.style.display = 'none';
    }
    if (linkEl) {
      if (count === 0) {
        linkEl.setAttribute('aria-label', 'Order Management — no orders awaiting payment');
      } else {
        const display = count > 99 ? '99+' : count;
        linkEl.setAttribute(
          'aria-label',
          `Order Management — ${display} order${count === 1 ? '' : 's'} awaiting payment`
        );
      }
    }
  }

  function _render() {
    _renderOne(_badge, _link, _count);
    _renderOne(_sidebarBadge, _sidebarLink, _count);
  }

  // _render() hides a zero count but leaves whatever number was last written
  // in the element. The template's hidden state is "0", so the authentication
  // reset also clears the text and no pre-logout number survives in the DOM.
  function _clearDisplayedCount() {
    [_badge, _sidebarBadge].forEach((el) => {
      if (el) el.textContent = '0';
    });
  }

  function _pulse() {
    [_badge, _sidebarBadge].forEach((el) => {
      if (!el || el.style.display === 'none') return;
      el.classList.add('badge-pulse');
      setTimeout(() => el.classList.remove('badge-pulse'), 1000);
    });
  }

  function _deriveCount() {
    // Identity mode derives the count from the reconciled set, so it can
    // never drift and can never go negative.
    _count = _awaitingIds.size;
  }

  // Record a local change so it survives an older response. Every entry keeps
  // the sequence number it was recorded at; only entries newer than the
  // request-start boundary are replayed over that request's snapshot.
  function _record(op, id) {
    _opSeq += 1;
    _pendingOps.set(id, { op: op, seq: _opSeq });
    if (_pendingOps.size > MAX_PENDING_OPS) _suspend();
  }

  // Safe recovery for an unusable operation log: forget local membership and
  // show exactly what the server last reported (never a drifted number) until
  // the next complete snapshot reseeds identity mode. Events are ignored
  // meanwhile, so nothing is silently half-applied.
  function _suspend() {
    _pendingOps.clear();
    _awaitingIds.clear();
    _identityMode = false;
    _suspended = true;
    _count = _authoritativeCount;
    _render();
  }

  // A snapshot request is about to read server state, so every operation
  // recorded up to this instant is older than that read and is already
  // reflected in the response: it must not be replayed over it. Those entries
  // are dropped (they can never be needed again) and the boundary advances,
  // so only changes observed from now until the response arrives are kept.
  // A failed, aborted or stopped request leaves nothing stale behind: the next
  // request start simply advances the boundary again.
  function _onRequestStart() {
    _snapshotBoundary = _opSeq;
    _pendingOps.forEach((entry, id) => {
      if (entry.seq <= _snapshotBoundary) _pendingOps.delete(id);
    });
  }

  // Server response: {count, ids} (Stage 2) or {count} from an older backend.
  // null = authentication ended (session expired or role lost).
  function applyCount(payload) {
    // C14: a failed authentication is terminal for this page — the poller has
    // already stopped, so no later snapshot will ever arrive. The pre-logout
    // number must not stay on screen, so the reconciled state is dropped and
    // the empty badge rendered. A later snapshot, if the page resumes, reseeds
    // identity mode and the count from the server. The caller (the poller's
    // onData gate) filters 304/not-modified and malformed payloads, so a null
    // here can only mean "authentication ended".
    if (payload === null || payload === undefined) {
      _awaitingIds.clear();
      _pendingOps.clear();
      _identityMode = false;
      _suspended = false;
      _authoritativeCount = 0;
      _count = 0;
      _clearDisplayedCount();
      _render();
      return;
    }
    const hasCount = !!payload && typeof payload.count === 'number';
    const ids = payload && Array.isArray(payload.ids) ? payload.ids : null;
    if (!hasCount && !ids) return;

    if (hasCount) _authoritativeCount = payload.count;

    if (!ids) {
      // Legacy count-only response during a rolling deploy: keep the numeric
      // behaviour and do not derive a count from an empty/incomplete set.
      // Identity state is discarded so a legacy response cannot corrupt it.
      _awaitingIds.clear();
      _pendingOps.clear();
      _identityMode = false;
      _suspended = false;
      if (hasCount) _count = payload.count;
      _render();
      return;
    }

    // Authoritative snapshot: seed from the server, then replay only the
    // changes recorded after this request began. Anything older was dropped
    // at the request-start boundary and is already in the snapshot.
    _awaitingIds.clear();
    ids.forEach((raw) => {
      const id = _normalizeId(raw);
      if (id !== null) _awaitingIds.add(id);
    });
    _pendingOps.forEach((entry, id) => {
      if (entry.seq <= _snapshotBoundary) return;
      if (entry.op === 'add') _awaitingIds.add(id);
      else _awaitingIds.delete(id);
    });
    _pendingOps.clear();
    _identityMode = true;
    _suspended = false;
    _deriveCount();
    _render();
  }

  function _onNewOrder(order) {
    if (!order || !order.order_id) return;
    if (_suspended) return;
    // C12: a new-order candidate is delivered as-of the poll, not as-of
    // creation — an order paid and advanced before its first delivery
    // arrives with a progressed status and would transiently inflate this
    // badge. Only genuinely unpaid awaiting-payment orders belong here;
    // GCash-pending orders (still awaiting_payment, unpaid) count. Both
    // fields are always present in the real payload, so a missing value
    // fails closed (strict `!== false` on is_paid).
    if (order.status !== 'awaiting_payment' || order.is_paid !== false) return;
    const id = _normalizeId(order.order_id);
    if (id === null || _awaitingIds.has(id)) return;

    _awaitingIds.add(id);
    if (_identityMode) {
      _record('add', id);
      // _suspend already rendered the last authoritative count.
      if (_suspended) return;
      _deriveCount();
    } else {
      _count += 1;
    }
    _render();
    _pulse();
  }

  function _onStatusChanged(data) {
    if (!data || !data.order_id) return;
    if (_suspended) return;
    const id = _normalizeId(data.order_id);
    if (id === null) return;
    const newStatus = data.new_status;

    if (newStatus === 'awaiting_payment') {
      if (_awaitingIds.has(id)) return;
      _awaitingIds.add(id);
      if (_identityMode) {
        _record('add', id);
        if (_suspended) return;
        _deriveCount();
      } else {
        _count += 1;
      }
      _render();
      return;
    }

    if (!_awaitingIds.has(id)) return;
    _awaitingIds.delete(id);
    if (_identityMode) {
      _record('remove', id);
      if (_suspended) return;
      _deriveCount();
    } else {
      _count = Math.max(0, _count - 1);
    }
    _render();
  }

  function init() {
    _badge = document.getElementById('topbar-awaiting-badge');
    _link = document.getElementById('topbar-orders-link');
    _sidebarBadge = document.getElementById('sidebar-awaiting-badge');
    _sidebarLink = document.getElementById('sidebar-orders-link');

    if (!_badge && !_sidebarBadge) return;

    RealtimeConnection.on('new_order', _onNewOrder);
    RealtimeConnection.on('status_changed', _onStatusChanged);
    RealtimeConnection.startBadgePolling(applyCount, _onRequestStart);
  }

  return { init };
})();

document.addEventListener('DOMContentLoaded', () => {
  TopbarOrderBadge.init();
});
