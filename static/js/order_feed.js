/**
 * Stage 2 — client for the signed order polling feed.
 *
 * Wraps the Stage 1 backend contract (apps/orders/views.py + polling.py):
 *
 *   GET baselineUrl?page_max_order_id=&page_rendered_at=
 *       → { watermark, baseline_ts, baseline_max_order_id, sections }
 *   GET feedUrl?watermark=[&cursor=]
 *       → { orders, has_more, next_cursor, watermark, batch, resync_required }
 *
 * Rules implemented here so every page shares them:
 *   - No feed request runs until a *valid* baseline has been received. If the
 *     baseline fails or is incomplete the feed is never started, so an order
 *     can never be classified as new from a missing boundary.
 *   - The watermark is committed only when a cycle finishes (has_more false).
 *     If a cycle dies halfway, the next attempt restarts from the last
 *     committed watermark — no row is skipped.
 *   - Each order id is reported as new at most once (bounded 0.6 s of
 *     overlap re-reads cannot repeat a toast or an insert).
 *   - An id is a new-order candidate only when it is strictly greater than
 *     the baseline boundary. The page must still check the DOM before
 *     inserting/announcing, because an order can commit between the page's
 *     boundary aggregate and its row query and therefore already be rendered
 *     with an id above the boundary.
 *   - On a first sighting the feed normally cannot know whether a rendered row
 *     is stale. The page can supply ``initialSnapshot(id)`` (the state it
 *     rendered); when it returns a snapshot, the first sighting is diffed
 *     against it exactly like a later sighting. This closes the window between
 *     the page render and the first poll, where a status/GCash change would
 *     otherwise be missed until the next change.
 *   - invalid_cursor, a cycle that exceeds the batch budget,
 *     resync_required, and a malformed page (has_more without a usable
 *     next_cursor, so the rest of the cycle can never be fetched) all
 *     resynchronise by fetching a fresh baseline. A
 *     baseline is a *position*, not a snapshot: rows changed since the last
 *     delivered position are skipped by the new one, so these forced
 *     reasons are reported through ``onResync(reason)`` and an opted-in page
 *     rebuilds itself from the server instead of showing stale rows.
 */
(function (global) {
  'use strict';

  var MAX_TRACKED = 1000;
  var DEFAULT_MAX_BATCHES = 20;
  var DEFAULT_BASELINE_BACKOFF = [5000, 10000, 20000, 30000];

  var STATUS_LABELS = {
    awaiting_payment: 'Awaiting Payment',
    preparing: 'Preparing',
    ready: 'Ready',
    completed: 'Completed',
    cancelled: 'Cancelled',
  };

  var ORDER_TYPE_LABELS = {
    dine_in: 'Dine-In',
    take_out: 'Take-Out',
    takeout: 'Take-Out',
  };

  function create(options) {
    var opts = options || {};
    var fetchFn = opts.fetch || function (url, init) { return global.fetch(url, init); };
    var setT = opts.setTimeout || function (fn, ms) { return global.setTimeout(fn, ms); };
    var clearT = opts.clearTimeout || function (id) { global.clearTimeout(id); };
    var maxBatches = opts.maxBatches || DEFAULT_MAX_BATCHES;
    var baselineBackoff = opts.baselineBackoff || DEFAULT_BASELINE_BACKOFF;

    var watermark = null;
    var boundary = null;
    var boundaryValid = false;
    var poller = null;
    var disposed = false;
    var baselineTimer = null;
    var baselineController = null;
    var baselineFailures = 0;
    var pagesThisCycle = 0;
    var resyncInFlight = false;    // one forced resynchronisation at a time
    var continuationAuthReported = false;  // one auth/forbidden callback per failure
    // Sentinel returned by a continuation request that must abandon the cycle
    // without touching the position (auth expiry / forbidden). Distinct from
    // `null`, which already means invalid_cursor -> forced resync.
    var PAGE_ABORT = {};

    var seen = new Map();          // id -> last snapshot (LRU, capped at MAX_TRACKED)
    // C10: seenOrder array removed — LRU recency is tracked by Map insertion order.
    var notified = new Set();      // ids already reported as new candidates
    // C10: notifiedOrder array removed — notified grows for the page session's
    // lifetime. This is intentional: the at-most-once notification guarantee
    // must hold even after seen evicts an id; bounding notified to 1,000 broke
    // that guarantee after 1,000+ new orders in a single session.

    // One-time catch-up boundary (baseline timing gap fix, refined): armed
    // when a baseline loads and the page supplied pageRenderedAt.  While
    // armed, the FIRST request of a cycle appends page_rendered_at so the
    // server widens the scan floor to page-render time.  It is consumed
    // only when a cycle completes successfully (a valid watermark is
    // committed); a failed, incomplete or abandoned cycle leaves it armed
    // so the retry re-scans the same gap.  Subsequent cycles use the
    // normal watermark - overlap position only.
    var catchupArmed = false;

    function emit(state, detail) {
      if (typeof opts.onStateChange !== 'function') return;
      try { opts.onStateChange(state, detail || {}); } catch (e) { /* ignore */ }
    }

    function statusLabel(status) {
      var labels = opts.statusLabels || STATUS_LABELS;
      return labels[status] || status || '';
    }

    function orderTypeLabel(raw) {
      return ORDER_TYPE_LABELS[raw] || raw || '';
    }

    // C10: LRU eviction — delete+set moves the id to the newest Map position,
    // so an actively delivered order is never the oldest entry. Only orders
    // that have been idle for a full MAX_TRACKED window of distinct first
    // sightings are evicted.
    function rememberSeen(id, snapshot) {
      seen.delete(id);
      seen.set(id, snapshot);
      if (seen.size > MAX_TRACKED) {
        seen.delete(seen.keys().next().value);
      }
    }

    // C10: no eviction — an id stays in notified for the page session so a
    // previously announced order can never be re-announced, even after seen
    // evicts its snapshot entry.
    function rememberNotified(id) {
      notified.add(id);
    }

    function initialSnapshotFor(id) {
      if (typeof opts.initialSnapshot !== 'function') return null;
      try {
        var snapshot = opts.initialSnapshot(id);
        return snapshot && typeof snapshot === 'object' ? snapshot : null;
      } catch (e) {
        return null;
      }
    }

    function clearBaselineTimer() {
      if (baselineTimer !== null) { clearT(baselineTimer); baselineTimer = null; }
    }

    function requestHeaders() {
      return { 'Accept': 'application/json', 'X-KDM-Poll': '1' };
    }

    function feedUrlFor(cursor) {
      var sep = opts.feedUrl.indexOf('?') === -1 ? '?' : '&';
      var url = opts.feedUrl + sep + 'watermark=' + encodeURIComponent(watermark);
      if (cursor) {
        url += '&cursor=' + encodeURIComponent(cursor);
      } else if (catchupArmed && opts.pageRenderedAt) {
        // One-time catch-up (gap fix, refined): only the initial cycle
        // after baseline initialization sends the page-render timestamp
        // so the server can widen the scan floor to page-render time.
        // Once a cycle completes successfully the boundary is consumed
        // and later cycles use the normal overlap position only.
        url += '&page_rendered_at=' + encodeURIComponent(opts.pageRenderedAt);
      }
      return url;
    }

    function baselineUrlFor() {
      var params = [];
      if (opts.pageMaxOrderId !== null && opts.pageMaxOrderId !== undefined) {
        params.push('page_max_order_id=' + encodeURIComponent(opts.pageMaxOrderId));
      }
      if (opts.pageRenderedAt) {
        params.push('page_rendered_at=' + encodeURIComponent(opts.pageRenderedAt));
      }
      var sep = opts.baselineUrl.indexOf('?') === -1 ? '?' : '&';
      return opts.baselineUrl + (params.length ? sep + params.join('&') : '');
    }

    function processRow(row) {
      if (!row || row.order_id === undefined || row.order_id === null) return;
      var id = Number(row.order_id);
      if (!isFinite(id) || id <= 0) return;

      var snapshot = {
        status: row.status || '',
        is_paid: !!row.is_paid,
        gcash_status: row.gcash_status || 'none',
        payment_method: row.payment_method || '',
      };
      var prev = seen.get(id);

      if (!prev) {
        rememberSeen(id, snapshot);
        var candidate = boundaryValid && id > boundary && !notified.has(id);
        if (candidate) rememberNotified(id);

        // The row may already be on screen (server-rendered at page load, or
        // rendered by an earlier page state). Diff the first sighting against
        // that rendered snapshot so a change that landed between the page
        // render and this poll is not silently swallowed.
        var rendered = initialSnapshotFor(id);
        var firstStatusChanged = false;
        var firstGcashSubmitted = false;
        var firstGcashRejected = false;
        if (rendered) {
          firstStatusChanged = (rendered.status || '') !== snapshot.status ||
                               !!rendered.is_paid !== snapshot.is_paid;
          firstGcashSubmitted = (rendered.gcash_status || 'none') !== 'pending' &&
                                snapshot.gcash_status === 'pending' &&
                                !snapshot.is_paid &&
                                (snapshot.status === 'awaiting_payment' ||
                                 snapshot.status === 'cancelled');
          firstGcashRejected = (rendered.gcash_status || 'none') !== 'rejected' &&
                               snapshot.gcash_status === 'rejected';
        }

        if (typeof opts.onRow === 'function') {
          opts.onRow(row, {
            isNewCandidate: candidate,
            firstSighting: true,
            statusChanged: firstStatusChanged,
            gcashSubmitted: firstGcashSubmitted,
            gcashRejected: firstGcashRejected,
          });
        }
        return;
      }

      var statusChanged = prev.status !== snapshot.status ||
                          prev.is_paid !== snapshot.is_paid;
      var gcashSubmitted = prev.gcash_status !== 'pending' &&
                           snapshot.gcash_status === 'pending' &&
                           !snapshot.is_paid &&
                           (snapshot.status === 'awaiting_payment' ||
                            snapshot.status === 'cancelled');
      var gcashRejected = prev.gcash_status !== 'rejected' &&
                          snapshot.gcash_status === 'rejected';

      // C10 follow-up: refresh the LRU position on EVERY delivered row,
      // even an unchanged one. rememberSeen's delete+set is a value no-op
      // for an identical snapshot, but it moves the id to the newest
      // position — so an order re-delivered unchanged (the overlap window
      // re-reads it on every cycle) can never become the oldest entry and
      // be evicted while it is still actively delivered.
      rememberSeen(id, snapshot);

      if (!statusChanged && !gcashSubmitted &&
          prev.gcash_status === snapshot.gcash_status &&
          prev.payment_method === snapshot.payment_method) {
        return;
      }

      if (typeof opts.onRow === 'function') {
        opts.onRow(row, {
          isNewCandidate: false,
          firstSighting: false,
          statusChanged: statusChanged,
          gcashSubmitted: gcashSubmitted,
          gcashRejected: gcashRejected,
        });
      }
    }

    // A continuation page is fetched outside the engine's poller, so it must
    // apply the same 401/403 rules as the baseline itself. On either status the
    // cycle is abandoned before the watermark is committed, so the next session
    // restarts from the last completed position. The callbacks fire once per
    // failure (not once per retry) and polling is stopped: neither condition
    // can recover by polling again.
    function reportContinuationAuthExpired() {
      if (continuationAuthReported) return;
      continuationAuthReported = true;
      if (poller) { poller.stop(); poller = null; }
      emit('auth_expired');
      if (typeof opts.onAuthExpired === 'function') opts.onAuthExpired({});
    }

    function reportContinuationForbidden(body) {
      if (continuationAuthReported) return;
      continuationAuthReported = true;
      if (poller) { poller.stop(); poller = null; }
      if (body &&
          (body.error === 'mfa_required' || body.error === 'mfa_setup_required') &&
          body.redirect &&
          body.redirect.charAt(0) === '/' &&
          body.redirect.charAt(1) !== '/' &&
          global.location) {
        global.location.assign(body.redirect);
        return;
      }
      emit('forbidden', { data: body });
      if (typeof opts.onForbidden === 'function') opts.onForbidden(body || {});
    }

    async function fetchPage(cursor) {
      var response = await fetchFn(feedUrlFor(cursor), {
        headers: requestHeaders(),
        credentials: 'same-origin',
        cache: 'no-store',
      });
      if (response.status === 401) {
        reportContinuationAuthExpired();
        return PAGE_ABORT;
      }
      if (response.status === 403) {
        var forbidden = await response.json().catch(function () { return null; });
        reportContinuationForbidden(forbidden);
        return PAGE_ABORT;
      }
      if (response.status === 400) {
        var body = await response.json().catch(function () { return null; });
        if (body && body.error === 'invalid_cursor') return null;
        throw new Error('feed HTTP 400');
      }
      if (!response.ok) throw new Error('feed HTTP ' + response.status);
      // A page was delivered: a later failure in this session is a new event.
      continuationAuthReported = false;
      return response.json();
    }

    // The only reasons a resynchronisation is *forced*: the position the
    // client holds can no longer be used, so it is replaced by a newer
    // baseline and the rows in between are never delivered. An ordinary
    // network failure, a retry, an auth failure or the initial baseline load
    // keeps (or simply has) no such gap and is never reported.
    var FORCED_RESYNC_REASONS = {
      'invalid_cursor': true,
      'resync_required': true,
      'batch_budget': true,
      'malformed_page': true,
    };

    async function resync(reason) {
      if (disposed || resyncInFlight) return;
      resyncInFlight = true;
      try {
        pagesThisCycle = 0;
        if (poller) { poller.stop(); poller = null; }
        // One report per resynchronisation: a refused, aborted or retried
        // baseline inside loadBaseline must not report the same loss again.
        if (reason && FORCED_RESYNC_REASONS[reason] &&
            typeof opts.onResync === 'function') {
          try { opts.onResync(reason); } catch (e) { /* ignore */ }
        }
        await loadBaseline();
      } finally {
        resyncInFlight = false;
      }
    }

    // A page that claims more rows must supply a usable cursor to reach them.
    // Anything else (absent, null, empty, non-string) is unusable, and the
    // remaining rows of the cycle are then unreachable.
    function usableCursor(page) {
      var cursor = page ? page.next_cursor : null;
      if (typeof cursor !== 'string') return null;
      return cursor.trim() ? cursor : null;
    }

    async function consumePage(page) {
      if (disposed || !page) return;
      pagesThisCycle += 1;
      (page.orders || []).forEach(processRow);

      if (page.has_more) {
        var cursor = usableCursor(page);
        if (!cursor) {
          // Malformed page: more rows exist but none can be fetched. Falling
          // through to the completion block would commit this page's
          // watermark, consume the one-time catch-up boundary and fire
          // onCycle, advancing the position past rows never delivered.
          // Re-baseline instead (resync stops the poller first, so the same
          // malformed page is never consumed twice).
          await resync('malformed_page');
          return;
        }
        if (pagesThisCycle >= maxBatches) {
          // The server will also signal this via resync_required at the
          // batch budget; stop chasing and re-baseline deliberately.
          await resync('batch_budget');
          return;
        }
        var next = await fetchPage(cursor);
        if (next === PAGE_ABORT) return;   // auth/forbidden: no watermark commit
        if (next === null) { await resync('invalid_cursor'); return; }
        await consumePage(next);
        return;
      }

      if (page.resync_required) {
        await resync('resync_required');
        return;
      }

      if (typeof page.watermark === 'string' && page.watermark) {
        watermark = page.watermark;
        // The cycle completed successfully with a committed watermark:
        // consume the one-time catch-up boundary.  An empty cycle (no
        // orders) that completes also consumes it.  A cycle that never
        // reaches here (continuation failure, batch-budget resync,
        // abandoned request) leaves the boundary armed for the retry.
        catchupArmed = false;
      }
      pagesThisCycle = 0;
      if (typeof opts.onCycle === 'function') {
        opts.onCycle({ watermark: watermark });
      }
    }

    function pollFactory() {
      if (opts.pollFactory) return opts.pollFactory;
      return global.KDMPoll && global.KDMPoll.create;
    }

    function startPolling() {
      var createPoller = pollFactory();
      if (disposed || !watermark || !createPoller) return;
      if (poller) poller.stop();
      poller = createPoller({
        url: function () { return feedUrlFor(null); },
        interval: opts.interval || 10000,
        hiddenInterval: opts.hiddenInterval === undefined ? 30000 : opts.hiddenInterval,
        initialDelay: 0,
        headers: { 'X-KDM-Poll': '1' },
        fetch: fetchFn,
        setTimeout: setT,
        clearTimeout: clearT,
        random: opts.random,
        isHidden: opts.isHidden,
        isOnline: opts.isOnline,
        onData: function (page) {
          if (!page) return undefined;         // 304: nothing to do
          return consumePage(page);
        },
        onError: opts.onError,
        onStateChange: opts.onStateChange,
        onAuthExpired: opts.onAuthExpired,
        onForbidden: opts.onForbidden,
        onInvalidCursor: function () { resync('invalid_cursor'); },
        onBadRequest: opts.onBadRequest,
        onGiveUp: opts.onGiveUp,
      });
      poller.start();
    }

    async function loadBaseline() {
      if (disposed) return;
      clearBaselineTimer();
      if (poller) { poller.stop(); poller = null; }
      if (baselineController) {
        try { baselineController.abort(); } catch (e) { /* ignore */ }
      }
      var controller = (typeof global.AbortController !== 'undefined')
        ? new global.AbortController() : null;
      baselineController = controller;

      try {
        var response = await fetchFn(baselineUrlFor(), {
          headers: requestHeaders(),
          credentials: 'same-origin',
          cache: 'no-store',
          signal: controller ? controller.signal : undefined,
        });
        if (disposed) return;
        if (response.status === 401) {
          boundaryValid = false;
          emit('auth_expired');
          if (typeof opts.onAuthExpired === 'function') opts.onAuthExpired({});
          return;
        }
        if (response.status === 403) {
          var forbidden = await response.json().catch(function () { return null; });
          boundaryValid = false;
          if (forbidden &&
              (forbidden.error === 'mfa_required' || forbidden.error === 'mfa_setup_required') &&
              forbidden.redirect &&
              forbidden.redirect.charAt(0) === '/' &&
              forbidden.redirect.charAt(1) !== '/' &&
              global.location) {
            global.location.assign(forbidden.redirect);
            return;
          }
          if (typeof opts.onForbidden === 'function') opts.onForbidden(forbidden || {});
          return;
        }
        if (!response.ok) throw new Error('baseline HTTP ' + response.status);

        var data = await response.json();
        var token = data && data.watermark;
        var maxId = data && data.baseline_max_order_id;
        // An incomplete baseline must not be used: with no boundary every
        // subsequent order would look "new".
        if (typeof token !== 'string' || !token ||
            typeof maxId !== 'number' || !isFinite(maxId) || maxId < 0) {
          throw new Error('incomplete baseline');
        }

        watermark = token;
        boundary = maxId;
        boundaryValid = true;
        baselineFailures = 0;
        pagesThisCycle = 0;
        continuationAuthReported = false;
        // Arm the one-time catch-up: the next completed cycle re-scans
        // from page-render time.  A failed baseline retry re-arms the same
        // value, so arming here is idempotent.
        catchupArmed = !!opts.pageRenderedAt;
        emit('baseline', { maxOrderId: maxId });
        if (typeof opts.onBaseline === 'function') {
          opts.onBaseline({ maxOrderId: maxId, sections: data.sections || null });
        }
        startPolling();
      } catch (err) {
        if (disposed || (err && err.name === 'AbortError')) return;
        boundaryValid = false;
        watermark = null;
        baselineFailures += 1;
        emit('baseline_error', { error: err, failures: baselineFailures });
        if (typeof opts.onBaselineError === 'function') {
          opts.onBaselineError(err, baselineFailures);
        }
        if (baselineFailures >= (opts.maxBaselineFailures || 8)) {
          emit('gave_up', { error: err });
          if (typeof opts.onGiveUp === 'function') opts.onGiveUp(err);
          return;
        }
        var delay = baselineBackoff[Math.min(baselineFailures - 1, baselineBackoff.length - 1)];
        baselineTimer = setT(loadBaseline, delay);
      } finally {
        if (baselineController === controller) baselineController = null;
      }
    }

    function start() {
      if (disposed) return;
      loadBaseline();
    }

    function stop() {
      disposed = true;
      clearBaselineTimer();
      if (baselineController) {
        try { baselineController.abort(); } catch (e) { /* ignore */ }
        baselineController = null;
      }
      if (poller) { poller.stop(); poller = null; }
    }

    return {
      start: start,
      stop: stop,
      resync: resync,
      runNow: function () { if (poller) poller.runNow(); else loadBaseline(); },
      isReady: function () { return boundaryValid; },
      getBoundary: function () { return boundary; },
      getWatermark: function () { return watermark; },
      statusLabel: statusLabel,
      orderTypeLabel: orderTypeLabel,
    };
  }

  var api = { create: create };
  global.KDMOrderFeed = api;

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
})(typeof window !== 'undefined' ? window : globalThis);
