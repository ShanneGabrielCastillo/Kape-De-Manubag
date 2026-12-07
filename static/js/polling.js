/**
 * Stage 2 — short-lived HTTP polling engine.
 *
 * Every browser-facing live-update feature (staff order feed, dashboard,
 * POS stock, kitchen board, customer waiting/tracker) uses this engine
 * instead of a persistent EventSource. Each request is a normal, promptly
 * finished HTTP request, so it releases its Gunicorn worker thread as soon
 * as the response is written.
 *
 * Guarantees provided here (so consumers do not re-implement them):
 *   - exactly one in-flight request per task; ticks never overlap
 *   - an optional onRequestStart hook fires synchronously when a request
 *     actually begins, for consumers that need a request-scoped boundary
 *   - AbortController cancellation on stop / page teardown
 *   - hidden-tab pause (hiddenInterval: null) or a slower interval
 *   - immediate refresh when the tab becomes visible again
 *   - exponential backoff (5 → 10 → 20 → 30 s) with ±jitter
 *   - pause while offline, resume when connectivity returns
 *   - bounded failure count: gives up instead of retrying forever
 *   - 401/403/400 are handled as terminal for the affected poller:
 *       401            → stop, report auth expiry
 *       403 mfa_*      → navigate to the server-supplied safe redirect
 *       403 otherwise  → stop, report permission failure
 *       400 invalid_cursor → stop, report so the caller can resynchronise
 *   - an HTML response (e.g. a login page) is never parsed as JSON
 *
 * Event-driven refreshes (the dashboard summary and chart) do not run on a
 * timer, but two of them can still overlap — a burst of events, or a user
 * switching the chart period twice. ``KDMPoll.latest()`` provides the same
 * guarantees for those one-off fetches:
 *   - at most one request in flight; starting a new one aborts the previous
 *   - only the NEWEST response is returned; a superseded response resolves
 *     to null, so it can never overwrite newer data
 *   - a failed/aborted/non-2xx request always frees the slot, so the next
 *     refresh still runs
 *
 * Testable: timers, randomness, visibility, connectivity and fetch can be
 * injected through the options object (see static/js/tests/polling.test.js).
 */
(function (global) {
  'use strict';

  var DEFAULT_BACKOFF = [5000, 10000, 20000, 30000];
  var DEFAULT_MAX_FAILURES = 10;
  var DEFAULT_INTERVAL = 10000;

  function defaultSetTimeout(fn, ms) { return global.setTimeout(fn, ms); }
  function defaultClearTimeout(id) { global.clearTimeout(id); }
  function defaultFetch(url, init) { return global.fetch(url, init); }

  function create(options) {
    var opts = options || {};
    var setT = opts.setTimeout || defaultSetTimeout;
    var clearT = opts.clearTimeout || defaultClearTimeout;
    var fetchFn = opts.fetch || defaultFetch;
    var random = opts.random || Math.random;
    var isHidden = opts.isHidden || function () {
      return !!(global.document && global.document.hidden);
    };
    var isOnline = opts.isOnline || function () {
      return !global.navigator || global.navigator.onLine !== false;
    };
    var backoff = (opts.backoff && opts.backoff.length) ? opts.backoff : DEFAULT_BACKOFF;
    var maxFailures = Number(opts.maxFailures) > 0 ? Number(opts.maxFailures) : DEFAULT_MAX_FAILURES;
    var jitterRatio = typeof opts.jitter === 'number' ? opts.jitter : 0.2;

    var timer = null;
    var inFlight = null;
    var failures = 0;
    var running = false;
    var listenersBound = false;

    function emit(state, detail) {
      if (typeof opts.onStateChange !== 'function') return;
      try { opts.onStateChange(state, detail || {}); } catch (e) { /* never break polling */ }
    }

    function withJitter(ms) {
      if (ms <= 0) return 0;
      var spread = ms * jitterRatio;
      return Math.max(1000, Math.round(ms - spread + random() * spread * 2));
    }

    function hiddenDelay() {
      if (!isHidden()) return undefined;
      // undefined = caller did not opt in to slower hidden polling → pause.
      return opts.hiddenInterval === undefined ? null : opts.hiddenInterval;
    }

    function nextDelay() {
      if (failures > 0) {
        return backoff[Math.min(failures - 1, backoff.length - 1)];
      }
      if (isHidden()) {
        var hid = hiddenDelay();
        return hid === undefined ? (opts.interval || DEFAULT_INTERVAL) : hid;
      }
      return opts.interval || DEFAULT_INTERVAL;
    }

    function clearTimer() {
      if (timer !== null) { clearT(timer); timer = null; }
    }

    function schedule(delay) {
      clearTimer();
      if (!running || delay === null || delay === undefined) return;
      timer = setT(tick, withJitter(delay));
    }

    function abortInFlight() {
      if (!inFlight) return;
      var controller = inFlight;
      inFlight = null;
      if (controller && typeof controller.abort === 'function') {
        try { controller.abort(); } catch (e) { /* ignore */ }
      }
    }

    function detach() {
      if (!listenersBound) return;
      listenersBound = false;
      if (global.document && global.document.removeEventListener) {
        global.document.removeEventListener('visibilitychange', onVisibility);
      }
      if (global.removeEventListener) {
        global.removeEventListener('online', onOnline);
        global.removeEventListener('offline', onOffline);
      }
    }

    function stop() {
      if (!running) { clearTimer(); abortInFlight(); return; }
      running = false;
      clearTimer();
      abortInFlight();
      detach();
      emit('stopped');
    }

    function onVisibility() {
      if (!running) return;
      clearTimer();
      if (!isHidden()) {
        failures = 0;          // a visible tab deserves one immediate try
        emit('visible');
        tick();
      } else {
        emit('hidden');
        var hid = hiddenDelay();
        if (hid !== null && hid !== undefined) schedule(hid);
      }
    }

    function onOnline() {
      if (!running) return;
      failures = 0;
      emit('online');
      tick();
    }

    function onOffline() {
      clearTimer();
      emit('offline');
    }

    function headersFor() {
      var base = { 'Accept': 'application/json', 'X-KDM-Poll': '1' };
      var extra = typeof opts.headers === 'function' ? opts.headers() : (opts.headers || {});
      if (extra) {
        Object.keys(extra).forEach(function (key) { base[key] = extra[key]; });
      }
      return base;
    }

    function navigate(url) {
      if (!url || typeof url !== 'string') return;
      if (url.charAt(0) !== '/' || url.charAt(1) === '/') return;   // same-origin paths only
      if (global.location && typeof global.location.assign === 'function') {
        global.location.assign(url);
      }
    }

    function handleAuth() {
      failures = 0;
      emit('auth_expired');
      stop();
      if (typeof opts.onAuthExpired === 'function') opts.onAuthExpired({});
    }

    function readJson(response) {
      return response.json().catch(function () { return null; });
    }

    function handleForbidden(response) {
      return readJson(response).then(function (data) {
        emit('forbidden', { data: data });
        if (data && (data.error === 'mfa_required' || data.error === 'mfa_setup_required') && data.redirect) {
          stop();
          navigate(data.redirect);
          return;
        }
        stop();
        if (typeof opts.onForbidden === 'function') opts.onForbidden(data || {});
      });
    }

    function handleBadRequest(response) {
      return readJson(response).then(function (data) {
        if (data && data.error === 'invalid_cursor') {
          failures = 0;
          stop();
          emit('invalid_cursor');
          if (typeof opts.onInvalidCursor === 'function') opts.onInvalidCursor(data);
          return;
        }
        stop();
        emit('bad_request', { data: data });
        if (typeof opts.onBadRequest === 'function') opts.onBadRequest(data || {});
      });
    }

    async function tick() {
      timer = null;
      if (!running || inFlight) return;
      if (!isOnline()) { emit('offline'); return; }
      if (typeof opts.shouldRun === 'function' && !opts.shouldRun()) {
        schedule(nextDelay());
        return;
      }
      var url = typeof opts.url === 'function' ? opts.url() : opts.url;
      if (!url) return;

      var controller = (typeof global.AbortController !== 'undefined')
        ? new global.AbortController() : null;
      inFlight = controller || true;

      // The request has actually begun: tell the consumer before any response
      // can arrive, so it can pin a request-scoped boundary (e.g. the badge's
      // operation log). A hook failure must never break polling.
      if (typeof opts.onRequestStart === 'function') {
        try { opts.onRequestStart({ url: url }); } catch (e) { /* ignore */ }
      }

      try {
        var response = await fetchFn(url, {
          method: 'GET',
          headers: headersFor(),
          credentials: opts.credentials || 'same-origin',
          cache: 'no-store',
          signal: controller ? controller.signal : undefined,
        });
        if (!running) return;

        if (response.status === 401) { handleAuth(); return; }
        if (response.status === 403) { await handleForbidden(response); return; }
        if (response.status === 400) { await handleBadRequest(response); return; }

        // A followed redirect to the login page is an auth failure, not data.
        if (response.redirected && /\/accounts\/login\//.test(response.url || '')) {
          handleAuth();
          return;
        }

        if (response.status === 304) {
          failures = 0;
          if (typeof opts.onData === 'function') {
            await opts.onData(null, { notModified: true, response: response });
          }
          if (running) { emit('online'); schedule(nextDelay()); }
          return;
        }

        if (!response.ok) throw new Error('HTTP ' + response.status);

        var contentType = (response.headers && response.headers.get('content-type')) || '';
        if (contentType && contentType.indexOf('json') === -1) {
          throw new Error('Unexpected content type: ' + contentType);
        }

        var data = await response.json();
        failures = 0;
        if (typeof opts.onData === 'function') {
          await opts.onData(data, { response: response });
        }
        if (running) { emit('online'); schedule(nextDelay()); }
      } catch (err) {
        if (!running || (err && err.name === 'AbortError')) return;
        failures += 1;
        emit('error', { error: err, failures: failures });
        if (typeof opts.onError === 'function') {
          try { opts.onError(err, failures); } catch (e) { /* ignore */ }
        }
        if (failures >= maxFailures) {
          stop();
          emit('gave_up', { error: err });
          if (typeof opts.onGiveUp === 'function') opts.onGiveUp(err);
          return;
        }
        schedule(nextDelay());
      } finally {
        if (inFlight === controller || inFlight === true) inFlight = null;
      }
    }

    function start() {
      if (running) return;
      running = true;
      failures = 0;
      if (!listenersBound) {
        listenersBound = true;
        if (global.document && global.document.addEventListener) {
          global.document.addEventListener('visibilitychange', onVisibility);
        }
        if (global.addEventListener) {
          global.addEventListener('online', onOnline);
          global.addEventListener('offline', onOffline);
        }
      }
      emit('started');
      var delay = Number(opts.initialDelay) || 0;
      if (delay > 0) schedule(delay);
      else tick();
    }

    function runNow() {
      if (!running || inFlight) return;
      clearTimer();
      tick();
    }

    return {
      start: start,
      stop: stop,
      runNow: runNow,
      isRunning: function () { return running; },
      isBusy: function () { return !!inFlight; },
      getFailures: function () { return failures; },
    };
  }

  // ── Latest-request-wins fetcher ───────────────────────────────────────────
  // For refreshes triggered by an event or a user action rather than a timer.
  // Returns ``null`` from run() when a newer run() has superseded this one;
  // otherwise ``{ token, status, ok, data }``. A non-OK status is returned
  // (not thrown) so the caller can distinguish auth expiry (stop refreshing)
  // from a transient failure (retry on the next event).
  function latest(options) {
    var opts = options || {};
    var fetchFn = opts.fetch || defaultFetch;
    var makeController = opts.controller || function () {
      return typeof global.AbortController !== 'undefined'
        ? new global.AbortController() : null;
    };
    var seq = 0;
    var inFlight = null;

    function abort() {
      if (!inFlight) return;
      var controller = inFlight.controller;
      inFlight = null;
      if (controller) {
        try { controller.abort(); } catch (e) { /* ignore */ }
      }
    }

    async function run(url, init) {
      var token = ++seq;
      // The previous request is already superseded: cancel it so it cannot
      // apply stale data and cannot hold a worker thread.
      abort();

      var controller = makeController();
      var entry = { token: token, controller: controller };
      inFlight = entry;

      var requestInit = {};
      if (init) {
        Object.keys(init).forEach(function (key) { requestInit[key] = init[key]; });
      }
      if (controller) requestInit.signal = controller.signal;

      try {
        var response = await fetchFn(url, requestInit);
        if (token !== seq) return null;      // a newer request already won

        var contentType =
          (response.headers && response.headers.get('content-type')) || '';
        var data = null;
        if (contentType.indexOf('json') !== -1) {
          data = await response.json().catch(function () { return null; });
        }
        return {
          token: token,
          status: response.status,
          ok: !!response.ok,
          data: data,
        };
      } finally {
        // Never leave the slot occupied: a failure, an abort, or a superseded
        // request must not block the next refresh.
        if (inFlight === entry) inFlight = null;
      }
    }

    return {
      run: run,
      abort: abort,
      isBusy: function () { return !!inFlight; },
    };
  }

  // ── Newly-appeared ids ─────────────────────────────────────────────────
  // Diff a list of rows (each with a ``pk``) against the previous snapshot.
  // ``previous`` null/undefined is the first snapshot after page load: it
  // seeds silently and returns nothing, so existing rows are never announced.
  // A null/undefined ``items`` means the dataset failed and also returns
  // nothing — an announcement is never made from incomplete data.
  function addedIds(previous, items) {
    if (!previous || !Array.isArray(items)) return [];
    var added = [];
    items.forEach(function (item) {
      if (!item || item.pk === undefined || item.pk === null) return;
      var id = String(item.pk);
      if (previous.has(id)) return;
      added.push(item);
    });
    return added;
  }

  var api = { create: create, latest: latest, addedIds: addedIds };
  global.KDMPoll = api;

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
})(typeof window !== 'undefined' ? window : globalThis);
