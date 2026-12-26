/**
 * Shared customer/staff session-expiry warning client (Phase 7 Step 4).
 *
 * The server renders only safe data (server_time, expires_at, warning_seconds)
 * and endpoint URLs.  This script uses performance.now() for elapsed time,
 * reconciles read-only with the status endpoint before showing the warning at
 * the threshold, and sends exactly one explicit CSRF-protected POST only when
 * the user clicks Continue Session.  Customer and staff pages share this
 * client; endpoint URLs and optional sync identifiers come from data
 * attributes, with the customer values as backward-compatible defaults.
 *
 * Exposed as window.KDMCustomerSessionWarning with create(), notifyExpired()
 * and the auto-init instance.  All browser APIs are injectable/guarded so the
 * behaviour is deterministic in node:test.
 */
(function (global) {
  'use strict';

  var DEFAULT_WARNING_SECONDS = 120;
  var DEFAULT_STATUS_THROTTLE_MS = 5000;
  var BROADCAST_CHANNEL = 'kdm-customer-session';
  var STORAGE_KEY = 'kdm_customer_session_event';
  var TICK_MS = 1000;

  function isFiniteNumber(value) {
    return typeof value === 'number' && isFinite(value);
  }

  function toNumber(value) {
    if (value === null || value === undefined || value === '') return NaN;
    return Number(value);
  }

  function formatCountdown(ms) {
    var seconds = Math.max(0, Math.ceil(ms / 1000));
    var minutes = Math.floor(seconds / 60);
    var secs = seconds % 60;
    return minutes + ':' + (secs < 10 ? '0' : '') + secs;
  }

  function attr(el, name) {
    if (!el || typeof el.getAttribute !== 'function') return '';
    var value = el.getAttribute(name);
    return value === null || value === undefined ? '' : String(value);
  }

  function find(root, selector) {
    if (!root || typeof root.querySelector !== 'function') return null;
    return root.querySelector(selector);
  }

  function isSafeSameOriginRedirect(url) {
    if (typeof url !== 'string' || url.length === 0) return false;
    // Reject control characters, whitespace (leading or embedded), and
    // backslashes anywhere: browsers may strip some of these or treat a
    // backslash like a slash, which can turn a path into an external URL.
    if (/[\x00-\x1F\x7F\s\\]/.test(url)) return false;
    if (url.charAt(0) !== '/') return false;
    if (url.charAt(1) === '/') return false;
    return true;
  }

  function getCookie(doc, name) {
    if (!doc || !doc.cookie) return '';
    var parts = String(doc.cookie).split(';');
    for (var i = 0; i < parts.length; i += 1) {
      var part = parts[i].trim();
      if (part.indexOf(name + '=') === 0) {
        try {
          return decodeURIComponent(part.slice(name.length + 1));
        } catch (e) {
          return part.slice(name.length + 1);
        }
      }
    }
    return '';
  }

  function parseServerDeadline(data) {
    if (!data || typeof data !== 'object') return null;
    var serverTime = toNumber(data.server_time);
    var expiresAt = toNumber(data.expires_at);
    var warning = toNumber(data.warning_seconds);
    if (!isFiniteNumber(serverTime) || !isFiniteNumber(expiresAt)) return null;
    if (!isFiniteNumber(warning) || warning < 0) {
      warning = DEFAULT_WARNING_SECONDS;
    }
    return {
      serverTime: serverTime,
      expiresAt: expiresAt,
      warningSeconds: warning,
    };
  }

  function safeLocalStorage(win) {
    try {
      return win && win.localStorage ? win.localStorage : null;
    } catch (e) {
      return null;
    }
  }

  var currentInstance = null;

  function create(options) {
    options = options || {};
    var doc = options.document || global.document;
    var win = options.window || global;
    var root = options.root || find(doc, '[data-session-warning]');
    if (!root) return null;

    var syncChannelName = attr(root, 'data-sync-channel') || BROADCAST_CHANNEL;
    var syncStorageKey = attr(root, 'data-sync-storage-key') || STORAGE_KEY;

    var statusUrl = options.statusUrl || attr(root, 'data-status-url');
    var continueUrl = options.continueUrl || attr(root, 'data-continue-url');
    var logoutLink = find(root, '[data-session-logout]');
    var warningBody = find(root, '[data-session-warning-body]');
    var expiredBody = find(root, '[data-session-expired-body]');
    var countdownEl = find(root, '[data-session-countdown]');
    var continueBtn = find(root, '[data-session-continue]');
    var errorEl = find(root, '[data-session-error]');

    var initial = parseServerDeadline({
      server_time: attr(root, 'data-server-time'),
      expires_at: attr(root, 'data-expires-at'),
      warning_seconds: attr(root, 'data-warning-seconds'),
    });
    if (!initial) {
      // Fail safe: without a reliable server deadline, never show a countdown.
      if (root.hidden === false) root.hidden = true;
      return null;
    }

    var fetchFn = options.fetch ||
      (typeof global.fetch === 'function'
        ? function (url, init) { return global.fetch(url, init); }
        : null);
    var now = options.now || function () {
      if (win && win.performance && typeof win.performance.now === 'function') {
        return win.performance.now();
      }
      return Date.now();
    };
    var setT = options.setTimeout || function (fn, ms) {
      return global.setTimeout(fn, ms);
    };
    var clearT = options.clearTimeout || function (id) {
      global.clearTimeout(id);
    };
    var showToast = options.showToast ||
      (typeof global.showToast === 'function' ? global.showToast : null);
    var statusThrottleMs = typeof options.statusThrottleMs === 'number'
      ? options.statusThrottleMs : DEFAULT_STATUS_THROTTLE_MS;

    var warningMs = initial.warningSeconds * 1000;
    var lastConfirmedServerTime = initial.serverTime;
    var lastConfirmedExpiresAt = initial.expiresAt;
    var lastConfirmedAtMono = now();
    var deadlineMono = lastConfirmedAtMono + (initial.expiresAt - initial.serverTime);

    var state = 'hidden';
    var timerId = null;
    var statusInFlight = false;
    var lastStatusAttemptAt = -Infinity;
    var continueInFlight = false;
    var lastCountdownText = null;
    var channel = null;
    var storage = options.storage !== undefined
      ? options.storage : safeLocalStorage(win);

    root.hidden = true;
    if (warningBody) warningBody.hidden = false;
    if (expiredBody) expiredBody.hidden = true;
    if (continueBtn) continueBtn.disabled = false;
    if (errorEl) {
      errorEl.hidden = true;
      errorEl.textContent = '';
    }

    function estimatedServerTime() {
      return lastConfirmedServerTime + (now() - lastConfirmedAtMono);
    }

    function clearTimer() {
      if (timerId !== null) {
        clearT(timerId);
        timerId = null;
      }
    }

    function hideError() {
      if (!errorEl) return;
      errorEl.textContent = '';
      errorEl.hidden = true;
    }

    function showError(message) {
      if (!errorEl) return;
      var text = message || '';
      if (errorEl.textContent !== text) errorEl.textContent = text;
      errorEl.hidden = !text;
    }

    function navigateTo(url) {
      if (!isSafeSameOriginRedirect(url)) return false;
      var loc = (win && win.location) || (global && global.location);
      if (loc && typeof loc.assign === 'function') {
        try {
          loc.assign(url);
          return true;
        } catch (e) {
          return false;
        }
      }
      return false;
    }

    function isMfaRedirect(data) {
      return !!(data &&
        (data.error === 'mfa_required' || data.error === 'mfa_setup_required') &&
        isSafeSameOriginRedirect(data.redirect));
    }

    function updateCountdown() {
      if (!countdownEl) return;
      var text = formatCountdown(deadlineMono - now());
      if (text !== lastCountdownText) {
        countdownEl.textContent = text;
        lastCountdownText = text;
      }
    }

    // ── Cross-tab non-secret UI hints ───────────────────────────────────────
    function broadcast(message) {
      if (channel && typeof channel.postMessage === 'function') {
        try {
          channel.postMessage(message);
          return;
        } catch (e) { /* fall through to storage */ }
      }
      if (storage && typeof storage.setItem === 'function') {
        try {
          storage.setItem(syncStorageKey, JSON.stringify(message));
          if (typeof storage.removeItem === 'function') {
            storage.removeItem(syncStorageKey);
          }
        } catch (e) { /* storage unavailable */ }
      }
    }

    function showStopped() {
      state = 'stopped';
      clearTimer();
      root.hidden = true;
    }

    function showExpired(broadcastIt) {
      if (state === 'stopped') return;
      var wasExpired = state === 'expired';
      state = 'expired';
      clearTimer();
      root.hidden = false;
      if (warningBody) warningBody.hidden = true;
      if (expiredBody) expiredBody.hidden = false;
      if (continueBtn) continueBtn.disabled = true;
      hideError();
      if (broadcastIt && !wasExpired) {
        broadcast({ type: 'expired', server_time: estimatedServerTime() });
      }
    }

    function showWarning() {
      if (state === 'expired' || state === 'stopped') return;
      state = 'warning';
      root.hidden = false;
      if (warningBody) warningBody.hidden = false;
      if (expiredBody) expiredBody.hidden = true;
      if (continueBtn) continueBtn.disabled = continueInFlight;
      updateCountdown();
      scheduleTick();
    }

    function hideWarningAndResume() {
      if (state === 'expired' || state === 'stopped') return;
      state = 'hidden';
      root.hidden = true;
      if (warningBody) warningBody.hidden = false;
      if (expiredBody) expiredBody.hidden = true;
      hideError();
      scheduleTick();
    }

    function updateConfirmed(parsed) {
      if (!parsed) return;
      lastConfirmedServerTime = parsed.serverTime;
      lastConfirmedExpiresAt = parsed.expiresAt;
      lastConfirmedAtMono = now();
      deadlineMono = lastConfirmedAtMono +
        (parsed.expiresAt - parsed.serverTime);
      warningMs = parsed.warningSeconds * 1000;
    }

    function applyConfirmedDeadline(parsed) {
      if (!parsed || state === 'stopped') return false;
      if (parsed.serverTime < lastConfirmedServerTime) return false;
      updateConfirmed(parsed);
      var remaining = deadlineMono - now();
      if (remaining <= 0) {
        showExpired(false);
        return true;
      }
      if (remaining <= warningMs) {
        showWarning();
      } else if (state === 'warning') {
        hideWarningAndResume();
      } else {
        scheduleTick();
      }
      return true;
    }

    function onBroadcastMessage(message) {
      if (!message || typeof message !== 'object') return;
      if (message.type === 'logout') {
        showStopped();
        return;
      }
      if (message.type === 'expired') {
        if (
          isFiniteNumber(message.server_time) &&
          message.server_time < lastConfirmedServerTime
        ) {
          return;
        }
        showExpired(false);
        return;
      }
      if (message.type !== 'continued') return;
      var parsed = parseServerDeadline(message);
      if (!parsed) return;
      if (parsed.serverTime < lastConfirmedServerTime) return;
      if (
        parsed.serverTime === lastConfirmedServerTime &&
        parsed.expiresAt <= lastConfirmedExpiresAt
      ) {
        return;
      }
      // A continuation hint must never revive an already-expired UI.
      if (state === 'expired' || state === 'stopped') return;
      updateConfirmed(parsed);
      var remaining = deadlineMono - now();
      if (remaining <= 0) {
        showExpired(false);
        return;
      }
      if (state === 'warning') {
        hideWarningAndResume();
      } else {
        scheduleTick();
      }
    }

    var bcCtor;
    if (Object.prototype.hasOwnProperty.call(options, 'BroadcastChannel')) {
      bcCtor = options.BroadcastChannel;
    } else {
      bcCtor = typeof global.BroadcastChannel !== 'undefined'
        ? global.BroadcastChannel : null;
    }
    if (bcCtor) {
      try {
        channel = new bcCtor(syncChannelName);
        if (channel && typeof channel.addEventListener === 'function') {
          channel.addEventListener('message', function (event) {
            onBroadcastMessage(event && event.data);
          });
        } else if (channel) {
          channel.onmessage = function (event) {
            onBroadcastMessage(event && event.data);
          };
        }
      } catch (e) {
        channel = null;
      }
    }
    if (win && typeof win.addEventListener === 'function') {
      win.addEventListener('storage', function (event) {
        if (!event || event.key !== syncStorageKey || !event.newValue) return;
        try {
          onBroadcastMessage(JSON.parse(event.newValue));
        } catch (e) { /* ignore malformed storage data */ }
      });
    }

    // ── Read-only status reconciliation ─────────────────────────────────────
    function reconcileStatus(force) {
      if (statusInFlight || state === 'expired' || state === 'stopped') return;
      if (!fetchFn || !statusUrl) return;
      var t = now();
      if (!force && t - lastStatusAttemptAt < statusThrottleMs) return;
      lastStatusAttemptAt = t;
      statusInFlight = true;

      var init = {
        method: 'GET',
        headers: {
          'Accept': 'application/json',
          'X-KDM-Poll': '1',
          'X-Requested-With': 'XMLHttpRequest',
        },
        credentials: 'same-origin',
        cache: 'no-store',
      };

      Promise.resolve()
        .then(function () { return fetchFn(statusUrl, init); })
        .then(function (response) {
          return Promise.resolve()
            .then(function () {
              return response && typeof response.json === 'function'
                ? response.json() : null;
            })
            .catch(function () { return null; })
            .then(function (data) {
              return { response: response, data: data };
            });
        })
        .then(function (result) {
          statusInFlight = false;
          if (!result || state === 'stopped') return;
          var response = result.response;
          if (!response) return;
          if (response.status === 401) {
            showExpired(true);
            return;
          }
          if (response.status === 403) {
            // A staff MFA challenge is not a session extension. Follow only a
            // safe same-origin redirect supplied by the server.
            if (isMfaRedirect(result.data) && navigateTo(result.data.redirect)) {
              showStopped();
            }
            return;
          }
          if (!response.ok) return;
          var parsed = parseServerDeadline(result.data);
          if (!parsed) return;
          applyConfirmedDeadline(parsed);
        })
        .catch(function () {
          // Network failure must not be treated as a successful extension.
          statusInFlight = false;
        });
    }

    // ── Timer and countdown ─────────────────────────────────────────────────
    function scheduleTick() {
      clearTimer();
      if (state === 'expired' || state === 'stopped') return;
      var remaining = deadlineMono - now();

      if (state === 'hidden') {
        if (remaining <= warningMs) {
          // Reconcile once before showing the warning (or expiring).
          reconcileStatus(true);
          return;
        }
        timerId = setT(onTick, remaining - warningMs);
        return;
      }

      if (state === 'warning') {
        if (remaining <= 0) {
          showExpired(true);
          return;
        }
        updateCountdown();
        timerId = setT(onTick, Math.min(TICK_MS, remaining));
      }
    }

    function onTick() {
      timerId = null;
      if (state === 'stopped' || state === 'expired') return;
      var remaining = deadlineMono - now();
      if (state === 'hidden') {
        if (remaining <= warningMs) {
          reconcileStatus(true);
        } else {
          scheduleTick();
        }
        return;
      }
      if (state === 'warning') {
        if (remaining <= 0) {
          showExpired(true);
          return;
        }
        updateCountdown();
        scheduleTick();
      }
    }

    function onActive() {
      if (state === 'expired' || state === 'stopped') return;
      reconcileStatus(false);
      if (state === 'warning') {
        if (deadlineMono - now() <= 0) {
          // Let reconciliation answer first when one is pending; otherwise
          // the confirmed deadline has passed.
          if (!statusInFlight) showExpired(true);
        } else {
          updateCountdown();
          scheduleTick();
        }
      } else if (
        state === 'hidden' &&
        !statusInFlight &&
        deadlineMono - now() > warningMs
      ) {
        scheduleTick();
      }
    }

    if (doc && typeof doc.addEventListener === 'function') {
      doc.addEventListener('visibilitychange', function () {
        if (!doc.hidden) onActive();
      });
    }
    if (win && typeof win.addEventListener === 'function') {
      win.addEventListener('focus', onActive);
      win.addEventListener('online', onActive);
    }

    // ── Explicit Continue Session POST ──────────────────────────────────────
    function finishContinue() {
      continueInFlight = false;
      if (state === 'warning' && continueBtn) continueBtn.disabled = false;
    }

    function handleContinueClick() {
      if (continueInFlight || state !== 'warning' || !continueUrl) return;
      if (!fetchFn) {
        showError('Network error. Please check your connection and try again.');
        return;
      }
      continueInFlight = true;
      if (continueBtn) continueBtn.disabled = true;
      hideError();

      var csrfToken = getCookie(doc, 'csrftoken');
      var init = {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Accept': 'application/json',
          'X-Requested-With': 'XMLHttpRequest',
          'X-CSRFToken': csrfToken,
        },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify({}),
      };

      Promise.resolve()
        .then(function () { return fetchFn(continueUrl, init); })
        .then(function (response) {
          return Promise.resolve()
            .then(function () {
              return response && typeof response.json === 'function'
                ? response.json() : null;
            })
            .catch(function () { return null; })
            .then(function (data) {
              return { response: response, data: data };
            });
        })
        .then(function (result) {
          if (!result || !result.response) {
            showError('Your session could not be continued. Please try again.');
            finishContinue();
            return;
          }
          var response = result.response;
          if (response.status === 401) {
            showExpired(true);
            finishContinue();
            return;
          }
          if (response.status === 403) {
            if (isMfaRedirect(result.data) && navigateTo(result.data.redirect)) {
              showStopped();
              finishContinue();
              return;
            }
            showError('You cannot continue this session. Please sign in again.');
            finishContinue();
            return;
          }
          if (!response.ok) {
            showError('Your session could not be continued. Please try again.');
            finishContinue();
            return;
          }
          var parsed = parseServerDeadline(result.data);
          if (!parsed) {
            showError('Your session could not be continued. Please try again.');
            finishContinue();
            return;
          }
          updateConfirmed(parsed);
          broadcast({
            type: 'continued',
            server_time: parsed.serverTime,
            expires_at: parsed.expiresAt,
          });
          clearTimer();
          state = 'hidden';
          root.hidden = true;
          if (warningBody) warningBody.hidden = false;
          if (expiredBody) expiredBody.hidden = true;
          hideError();
          finishContinue();
          if (typeof showToast === 'function') {
            try {
              showToast('Your session has been extended.', 'success', 2500);
            } catch (e) { /* toast failure must not break session UI */ }
          }
          var remaining = deadlineMono - now();
          if (remaining <= 0) {
            showExpired(false);
          } else {
            scheduleTick();
          }
        })
        .catch(function () {
          showError('Network error. Please check your connection and try again.');
          finishContinue();
        });
    }

    if (continueBtn && typeof continueBtn.addEventListener === 'function') {
      continueBtn.addEventListener('click', handleContinueClick);
    }

    if (logoutLink && typeof logoutLink.addEventListener === 'function') {
      logoutLink.addEventListener('click', function () {
        broadcast({ type: 'logout' });
        showStopped();
      });
    }

    function destroy() {
      clearTimer();
      state = 'stopped';
    }

    // Initial scheduling.  If the page opens inside the warning window (or
    // after it), reconcile with the server first before showing anything.
    var initialRemaining = deadlineMono - now();
    if (initialRemaining <= warningMs) {
      reconcileStatus(true);
    } else {
      scheduleTick();
    }

    return {
      showExpired: showExpired,
      handleContinueClick: handleContinueClick,
      onBroadcastMessage: onBroadcastMessage,
      reconcileStatus: reconcileStatus,
      getState: function () { return state; },
      getDeadlineMono: function () { return deadlineMono; },
      destroy: destroy,
    };
  }

  function notifyExpired() {
    if (currentInstance) currentInstance.showExpired(true);
  }

  var api = {
    create: create,
    notifyExpired: notifyExpired,
    formatCountdown: formatCountdown,
  };

  function autoInit() {
    if (!global.document || typeof global.document.querySelector !== 'function') return;
    var root = global.document.querySelector('[data-session-warning]');
    if (!root) return;
    currentInstance = create({ root: root });
  }

  global.KDMCustomerSessionWarning = api;

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }

  if (global.document) {
    if (typeof global.document.addEventListener === 'function') {
      global.document.addEventListener('kdm:session-expired', function () {
        notifyExpired();
      });
    }
    if (global.document.readyState === 'loading' &&
        typeof global.document.addEventListener === 'function') {
      global.document.addEventListener('DOMContentLoaded', autoInit);
    } else {
      autoInit();
    }
  }
})(typeof window !== 'undefined' ? window : globalThis);
