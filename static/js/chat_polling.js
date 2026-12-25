/**
 * Phase 5 — customer-to-cashier chat polling client.
 *
 * Uses the shared KDMPoll engine (static/js/polling.js). All rendered text is
 * inserted with textContent; message bodies are never parsed as HTML.
 *
 * Polling cadence:
 *   - open conversation: every 5 seconds
 *   - staff unread badge / inbox: every 30 seconds
 *   - hidden-tab pause: hiddenInterval is left undefined
 */
(function (global) {
  'use strict';

  var CHAT_INTERVAL = 5000;
  var BADGE_INTERVAL = 30000;
  var MAX_MESSAGE_LENGTH = 2000;

  function getCookie(name) {
    if (!global.document || !global.document.cookie) return '';
    var parts = (global.document.cookie || '').split(';');
    for (var i = 0; i < parts.length; i += 1) {
      var part = parts[i].trim();
      if (part.indexOf(name + '=') === 0) {
        return decodeURIComponent(part.slice(name.length + 1));
      }
    }
    return '';
  }

  function defaultFetch(url, init) {
    return global.fetch(url, init);
  }

  /**
   * Tell the shared customer session warning UI that an existing customer
   * messaging request received an authentication-expired response.
   * Staff views are intentionally untouched.
   */
  function notifySessionExpired(view) {
    if (view !== 'customer') return;
    var api = global.KDMCustomerSessionWarning;
    if (api && typeof api.notifyExpired === 'function') {
      try {
        api.notifyExpired();
      } catch (e) { /* never break chat handling */ }
      return;
    }
    var doc = global.document;
    if (doc && typeof doc.dispatchEvent === 'function' &&
        typeof global.CustomEvent === 'function') {
      try {
        doc.dispatchEvent(new global.CustomEvent('kdm:session-expired'));
      } catch (e) { /* ignore */ }
    }
  }

  function roleLabel(role, view, customerName) {
    if (view === 'customer') {
      return role === 'customer' ? 'You' : 'Kape De Manubag Staff';
    }
    if (role === 'customer') return customerName || 'Customer';
    if (role === 'admin') return 'Admin';
    if (role === 'cashier') return 'Cashier';
    return 'Staff';
  }

  function formatTime(message) {
    if (!message) return '';
    return message.created_at_display || message.created_at || '';
  }

  function attr(el, name) {
    if (!el) return '';
    if (el.getAttribute) {
      var value = el.getAttribute(name);
      if (value !== null && value !== undefined) return value;
    }
    return '';
  }

  function isValidStatusVersion(value) {
    return typeof value === 'number' && isFinite(value) &&
      Math.floor(value) === value && value >= 0;
  }

  function statusVersionFromAttribute(value) {
    var text = typeof value === 'string' ? value.trim() : '';
    if (!/^\d+$/.test(text)) return null;
    var parsed = Number(text);
    return isValidStatusVersion(parsed) ? parsed : null;
  }

  /**
   * Append one message using only DOM APIs and textContent.
   * Returns true when the message was added, false when it was a duplicate
   * or when the DOM append failed.
   *
   * The message ID is only added to options.seen after the DOM append
   * succeeds.  If appendChild throws, seen is left unchanged so the next
   * poll can retry the message.
   */
  function appendMessage(container, message, options) {
    if (!container || !message || message.id === null || message.id === undefined) {
      return false;
    }
    var id = String(message.id);
    if (options && options.seen) {
      if (options.seen.has(id)) return false;
    }
    if (container.querySelector &&
        container.querySelector('[data-message-id="' + id + '"]')) {
      return false;
    }
    var doc = container.ownerDocument || global.document;
    var wrap = doc.createElement('article');
    var isCustomer = message.sender_role === 'customer';
    var isStaffView = options && options.view === 'staff';
    wrap.className = 'chat-msg ' + (
      isCustomer ? 'chat-msg-customer'
        : (isStaffView ? 'chat-msg-staff-self' : 'chat-msg-staff')
    );
    wrap.setAttribute('data-message-id', id);
    var label = doc.createElement('div');
    label.className = 'chat-msg-label';
    label.textContent = roleLabel(
      message.sender_role, options && options.view, options && options.customerName
    );
    var body = doc.createElement('div');
    body.className = 'chat-msg-body';
    body.textContent = message.body === null || message.body === undefined
      ? '' : String(message.body);
    var time = doc.createElement('div');
    time.className = 'chat-msg-time';
    time.textContent = formatTime(message);
    // Build the article on a detached node first; these calls cannot affect
    // the live DOM even if they somehow throw.
    wrap.appendChild(label);
    wrap.appendChild(body);
    wrap.appendChild(time);
    // Commit to the live DOM.  Only mark the id as seen when this succeeds
    // so that a failed append leaves seen clean and the next poll can retry.
    try {
      container.appendChild(wrap);
    } catch (_) {
      // Attempt to remove the node in case it was partially inserted before
      // the exception was raised, then signal failure without poisoning seen.
      try {
        if (wrap.parentNode === container) container.removeChild(wrap);
      } catch (_2) { /* best-effort cleanup */ }
      return false;
    }
    if (options && options.seen) options.seen.add(id);
    return true;
  }

  function createChat(root, options) {
    options = options || {};
    var pollApi = options.poll || global.KDMPoll;
    var fetchFn = options.fetch || defaultFetch;
    var doc = options.document || global.document;
    var schedule = options.setTimeout || function (fn, ms) {
      return global.setTimeout(fn, ms);
    };

    var view = attr(root, 'data-chat-view') || 'customer';
    var apiUrl = attr(root, 'data-api-url');
    var sendUrl = attr(root, 'data-send-url');
    var readUrl = attr(root, 'data-read-url');
    var closeUrl = attr(root, 'data-close-url');
    var reopenUrl = attr(root, 'data-reopen-url');
    var customerName = attr(root, 'data-customer-name') || '';
    var lastCursor = attr(root, 'data-poll-cursor') || '';
    var initialReadCursor = attr(root, 'data-read-cursor') || '';

    var list = root.querySelector ? root.querySelector('[data-chat-messages]') : null;
    var empty = root.querySelector ? root.querySelector('[data-chat-empty]') : null;
    var form = root.querySelector ? root.querySelector('[data-chat-form]') : null;
    var textarea = form && form.querySelector ? form.querySelector('[data-chat-input]') : null;
    var errorEl = root.querySelector ? root.querySelector('[data-chat-error]') : null;
    var unreadEl = root.querySelector ? root.querySelector('[data-chat-unread]') : null;
    var submitBtn = form && form.querySelector
      ? form.querySelector('button[type="submit"]') : null;
    var statusEl = root.querySelector ? root.querySelector('[data-chat-status]') : null;
    var closedBanner = root.querySelector
      ? root.querySelector('[data-chat-closed-banner]') : null;
    var statusActionBtn = root.querySelector
      ? root.querySelector('[data-chat-status-action]') : null;
    var statusFeedbackEl = root.querySelector
      ? root.querySelector('[data-chat-status-feedback]') : null;
    var statusVersion = parseInt(attr(root, 'data-status-version'), 10);
    if (isNaN(statusVersion)) statusVersion = 0;
    var isClosed = attr(root, 'data-chat-is-closed') === '1';
    var accessRevoked = false;
    var statusActionInFlight = false;

    var seen = new Set();
    if (list && list.querySelectorAll) {
      var existing = list.querySelectorAll('[data-message-id]');
      for (var i = 0; i < existing.length; i += 1) {
        seen.add(String(existing[i].getAttribute('data-message-id')));
      }
    }

    function setEmpty() {
      if (!empty) return;
      var has = !!(list && list.querySelector && list.querySelector('[data-message-id]'));
      empty.hidden = has;
      if (empty.style) empty.style.display = has ? 'none' : '';
    }

    function showError(message) {
      if (!errorEl) return;
      errorEl.textContent = message || '';
      errorEl.hidden = !message;
    }

    function setUnread(count) {
      if (!unreadEl || typeof count !== 'number') return;
      unreadEl.textContent = String(count);
      unreadEl.hidden = count === 0;
    }

    function setClosedClass(el, closed) {
      if (!el || !el.classList) return;
      if (closed) el.classList.add('is-closed');
      else el.classList.remove('is-closed');
    }

    function updateComposer() {
      var disabled = isClosed || accessRevoked;
      if (textarea) textarea.disabled = disabled;
      if (submitBtn) submitBtn.disabled = disabled;
    }

    function updateStatusActionButton() {
      if (!statusActionBtn) return;
      statusActionBtn.textContent = isClosed
        ? 'Reopen Conversation' : 'Close Conversation';
      statusActionBtn.disabled = statusActionInFlight || accessRevoked;
    }

    function updateStatusDom() {
      if (statusEl) {
        statusEl.textContent = isClosed ? 'Closed' : 'Open';
        setClosedClass(statusEl, isClosed);
      }
      if (closedBanner) {
        closedBanner.hidden = !isClosed;
        if (closedBanner.style) closedBanner.style.display = isClosed ? '' : 'none';
      }
      updateStatusActionButton();
      updateComposer();
    }

    function applyStatus(data) {
      if (!data || typeof data.is_closed !== 'boolean') return false;
      if (typeof data.status_version !== 'number' || isNaN(data.status_version)) {
        return false;
      }
      if (data.status_version < statusVersion) return false;
      isClosed = data.is_closed;
      statusVersion = data.status_version;
      updateStatusDom();
      return true;
    }

    function showStatusFeedback(message) {
      if (!statusFeedbackEl) return;
      statusFeedbackEl.textContent = message || '';
      statusFeedbackEl.hidden = !message;
      if (statusFeedbackEl.style) {
        statusFeedbackEl.style.display = message ? '' : 'none';
      }
    }

    function postJson(url, payload) {
      return fetchFn(url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Accept': 'application/json',
          'X-Requested-With': 'XMLHttpRequest',
          'X-CSRFToken': getCookie('csrftoken')
        },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify(payload || {})
      });
    }

    function markRead(cursor) {
      if (!cursor || !readUrl) return Promise.resolve(null);
      return postJson(readUrl, { cursor: cursor }).then(function (response) {
        if (!response || !response.ok) return null;
        return response.json().catch(function () { return null; });
      }).then(function (data) {
        if (data && typeof data.unread_count === 'number') {
          setUnread(data.unread_count);
        }
        return data;
      }).catch(function () { return null; });
    }

    function handleData(data) {
      if (!data) return null;
      applyStatus(data);
      if (!Array.isArray(data.messages)) return null;
      var renderFailed = false;
      data.messages.forEach(function (message) {
        var id = message && message.id !== null && message.id !== undefined
          ? String(message.id) : null;
        // Already-rendered duplicates do not count as a failure.
        if (!id || seen.has(id)) return;
        if (!list) {
          renderFailed = true;
          return;
        }
        var appended = appendMessage(list, message, {
          seen: seen, view: view, customerName: customerName
        });
        if (!appended) renderFailed = true;
      });
      setEmpty();
      if (typeof data.unread_count === 'number') setUnread(data.unread_count);
      if (data.cursor) lastCursor = data.cursor;
      // Only acknowledge the read cursor when the message-list element exists
      // and every delivered message was either already present or successfully
      // appended.  If any message could not be rendered, skip the acknowledgement
      // so the server keeps the cursor where it is.
      if (data.read_cursor && list && !renderFailed) markRead(data.read_cursor);
      return data;
    }

    var poller = pollApi.create({
      url: function () {
        if (!lastCursor) return apiUrl;
        return apiUrl + (apiUrl.indexOf('?') === -1 ? '?' : '&') +
          'after=' + encodeURIComponent(lastCursor);
      },
      interval: CHAT_INTERVAL,
      // hiddenInterval intentionally omitted: KDMPoll pauses while hidden.
      onData: handleData,
      onAuthExpired: function () {
        accessRevoked = true;
        showError('Your session has ended. Sign in again to continue.');
        updateStatusDom();
        notifySessionExpired(view);
      },
      onForbidden: function () {
        accessRevoked = true;
        showError('You no longer have access to this conversation.');
        updateStatusDom();
      }
    });

    function refreshNow() {
      if (!poller) return;
      if (poller.isBusy && poller.isBusy()) {
        schedule(refreshNow, 150);
        return;
      }
      poller.runNow();
    }

    if (form && form.addEventListener) {
      form.addEventListener('submit', function (event) {
        if (event && event.preventDefault) event.preventDefault();
        showError('');
        if (isClosed) {
          showError('This conversation has been closed. You cannot send new messages until staff reopens it.');
          return;
        }
        if (accessRevoked) {
          showError('Your session has ended. Sign in again to continue.');
          return;
        }
        var raw = textarea ? textarea.value : '';
        var body = String(raw || '').trim();
        if (!body) {
          showError('Message cannot be empty.');
          return;
        }
        if (body.length > MAX_MESSAGE_LENGTH) {
          showError('Message must be at most 2,000 characters.');
          return;
        }
        if (submitBtn) submitBtn.disabled = true;
        postJson(sendUrl, { body: body }).then(function (response) {
          return response.json().catch(function () { return null; }).then(function (data) {
            if (!response.ok || !data || !data.success) {
              if (response.status === 401 || response.status === 403) {
                accessRevoked = true;
                updateComposer();
                showError('Your session has ended. Sign in again to continue.');
                if (response.status === 401) notifySessionExpired(view);
              } else if (data && data.error === 'conversation_closed') {
                applyStatus(data);
                showError(data.message ||
                  'This conversation has been closed. You cannot send new messages.');
              } else {
                showError((data && data.message) ||
                  'Message could not be sent. Please try again.');
              }
              return null;
            }
            return data;
          });
        }).then(function (data) {
          if (!data) return;
          if (textarea) textarea.value = '';
          if (data.message) {
            var id = String(data.message.id);
            if (!seen.has(id)) {
              appendMessage(list, data.message, {
                seen: seen, view: view, customerName: customerName
              });
              setEmpty();
            }
          }
          if (data.cursor) lastCursor = data.cursor;
          if (typeof data.unread_count === 'number') {
            setUnread(data.unread_count);
          }
          refreshNow();
        }).catch(function () {
          showError('Network error. Please check your connection and try again.');
        }).then(function () {
          updateComposer();
        });
      });
    }

    if (statusActionBtn && statusActionBtn.addEventListener) {
      statusActionBtn.addEventListener('click', function () {
        if (statusActionInFlight || accessRevoked) return;
        var url = isClosed ? reopenUrl : closeUrl;
        if (!url) return;
        statusActionInFlight = true;
        showStatusFeedback('');
        updateStatusActionButton();
        postJson(url, {}).then(function (response) {
          return response.json().catch(function () { return null; }).then(function (data) {
            if (!response.ok || !data || !data.success) {
              if (response.status === 401 || response.status === 403) {
                accessRevoked = true;
                updateComposer();
                showStatusFeedback('Your session has ended. Sign in again to continue.');
                if (response.status === 401) notifySessionExpired(view);
              } else {
                showStatusFeedback((data && data.message) ||
                  'Conversation status could not be changed. Please try again.');
              }
              return false;
            }
            applyStatus(data);
            showStatusFeedback(data.changed
              ? (isClosed ? 'Conversation closed.' : 'Conversation reopened.')
              : (isClosed ? 'Conversation is already closed.' : 'Conversation is already open.'));
            refreshNow();
            return true;
          });
        }).catch(function () {
          showStatusFeedback('Network error. Please check your connection and try again.');
        }).then(function () {
          statusActionInFlight = false;
          updateStatusActionButton();
        });
      });
    }

    updateStatusDom();
    if (poller && poller.start) poller.start();
    if (initialReadCursor) markRead(initialReadCursor);
    setEmpty();

    return {
      poller: poller,
      handleData: handleData,
      refreshNow: refreshNow,
      markRead: markRead,
      seen: seen,
      getLastCursor: function () { return lastCursor; },
      applyStatus: applyStatus,
      getIsClosed: function () { return isClosed; },
      getStatusVersion: function () { return statusVersion; }
    };
  }

  function createInboxRow(doc, row) {
    var link = doc.createElement('a');
    var url = typeof row.url === 'string' ? row.url : '';
    if (url.charAt(0) === '/' && url.charAt(1) !== '/') {
      link.setAttribute('href', url);
    }
    link.className = 'msg-inbox-row';
    link.setAttribute('data-conversation-id', String(row.id));
    if (isValidStatusVersion(row.status_version)) {
      link.setAttribute('data-status-version', String(row.status_version));
    }

    var top = doc.createElement('div');
    top.className = 'msg-inbox-top';
    var identity = doc.createElement('div');
    identity.className = 'msg-inbox-identity';
    var name = doc.createElement('span');
    name.className = 'msg-inbox-name';
    name.setAttribute('data-conversation-name', '');
    name.textContent = row.display_name || 'Customer';
    identity.appendChild(name);
    var status = doc.createElement('span');
    status.className = 'msg-inbox-status' + (row.is_closed ? ' is-closed' : '');
    status.setAttribute('data-conversation-status', '');
    status.textContent = row.is_closed ? 'Closed' : 'Open';
    identity.appendChild(status);
    top.appendChild(identity);

    var unread = doc.createElement('span');
    unread.className = 'msg-inbox-unread';
    unread.setAttribute('data-unread-count', '');
    var count = Number(row.unread_count) || 0;
    unread.textContent = count > 0 ? String(count) : '';
    unread.hidden = !(count > 0);
    top.appendChild(unread);

    var preview = doc.createElement('p');
    preview.className = 'msg-inbox-preview';
    preview.setAttribute('data-preview', '');
    preview.textContent = typeof row.preview === 'string' ? row.preview : '';

    var time = doc.createElement('span');
    time.className = 'msg-inbox-time';
    time.setAttribute('data-last-activity', '');
    time.textContent = typeof row.last_activity_display === 'string'
      ? row.last_activity_display : '';

    link.appendChild(top);
    link.appendChild(preview);
    link.appendChild(time);
    return link;
  }

  function initBadge(badge, options) {
    if (!badge) return null;
    options = options || {};
    var pollApi = options.poll || global.KDMPoll;
    var doc = options.document || global.document;
    var url = options.url || attr(badge, 'data-unread-url');
    if (!url) return null;

    var statusVersions = {};
    var poller = pollApi.create({
      url: url,
      interval: BADGE_INTERVAL,
      // hiddenInterval intentionally omitted: KDMPoll pauses while hidden.
      onData: function (data) {
        if (!data) return;
        var total = Number(data.unread_total) || 0;
        badge.textContent = total > 99 ? '99+' : String(total);
        if (badge.style) badge.style.display = total > 0 ? 'flex' : 'none';
        badge.setAttribute('aria-hidden', total > 0 ? 'false' : 'true');
        if (badge.parentNode && badge.parentNode.setAttribute) {
          badge.parentNode.setAttribute(
            'aria-label',
            'Messages — ' + (total > 0 ? total + ' unread' : 'no unread messages')
          );
        }
        if (!Array.isArray(data.conversations) || !doc) return;
        var list = doc.querySelector ? doc.querySelector('[data-inbox-list]') : null;
        var empty = doc.querySelector ? doc.querySelector('[data-inbox-empty]') : null;

        data.conversations.forEach(function (row) {
          if (!row || row.id === null || row.id === undefined) return;
          var id = String(row.id);
          var rowEl = doc.querySelector
            ? doc.querySelector('[data-conversation-id="' + id + '"]')
            : null;
          if (!rowEl && list && doc.createElement) {
            rowEl = createInboxRow(doc, row);
          }
          if (!rowEl) return;

          var unreadEl = rowEl.querySelector
            ? rowEl.querySelector('[data-unread-count]') : null;
          if (unreadEl) {
            var count = Number(row.unread_count) || 0;
            unreadEl.textContent = count > 0 ? String(count) : '';
            unreadEl.hidden = !(count > 0);
          }
          var nameEl = rowEl.querySelector
            ? rowEl.querySelector('[data-conversation-name]') : null;
          if (nameEl && typeof row.display_name === 'string') {
            nameEl.textContent = row.display_name;
          }
          var statusEl = rowEl.querySelector
            ? rowEl.querySelector('[data-conversation-status]') : null;
          if (statusEl && typeof row.is_closed === 'boolean') {
            var incomingVersion = isValidStatusVersion(row.status_version)
              ? row.status_version : null;
            var knownVersion = statusVersions[id];
            if (knownVersion === undefined) {
              var attrVersion = statusVersionFromAttribute(
                attr(rowEl, 'data-status-version')
              );
              if (attrVersion !== null) knownVersion = attrVersion;
            }
            var acceptStatus = false;
            if (incomingVersion !== null) {
              if (
                knownVersion === undefined ||
                incomingVersion >= knownVersion
              ) {
                acceptStatus = true;
              }
            }
            if (acceptStatus) {
              statusEl.textContent = row.is_closed ? 'Closed' : 'Open';
              if (statusEl.classList) {
                if (row.is_closed) statusEl.classList.add('is-closed');
                else statusEl.classList.remove('is-closed');
              }
              statusVersions[id] = incomingVersion;
              if (rowEl.setAttribute) {
                rowEl.setAttribute(
                  'data-status-version', String(incomingVersion)
                );
              }
            }
          }
          var previewEl = rowEl.querySelector
            ? rowEl.querySelector('[data-preview]') : null;
          if (previewEl && typeof row.preview === 'string') {
            previewEl.textContent = row.preview;
          }
          var timeEl = rowEl.querySelector
            ? rowEl.querySelector('[data-last-activity]') : null;
          if (timeEl && typeof row.last_activity_display === 'string') {
            timeEl.textContent = row.last_activity_display;
          }
          if (list && doc.createElement) {
            // Keep DOM order identical to the server inbox order.
            list.appendChild(rowEl);
          }
        });

        var hasRows = data.conversations.length > 0;
        if (list) {
          list.hidden = !hasRows;
          if (list.style) list.style.display = hasRows ? '' : 'none';
        }
        if (empty) {
          empty.hidden = hasRows;
          if (empty.style) empty.style.display = hasRows ? 'none' : '';
        }
      },
      onAuthExpired: function () {
        if (badge.style) badge.style.display = 'none';
        badge.textContent = '0';
      },
      onForbidden: function () {
        if (badge.style) badge.style.display = 'none';
        badge.textContent = '0';
      }
    });
    if (poller && poller.start) poller.start();
    return poller;
  }

  function autoInit() {
    var doc = global.document;
    if (!doc || !doc.querySelectorAll) return;
    var badges = doc.querySelectorAll('[data-messages-badge]');
    for (var i = 0; i < badges.length; i += 1) initBadge(badges[i]);
    var roots = doc.querySelectorAll('[data-chat-root]');
    for (var j = 0; j < roots.length; j += 1) createChat(roots[j]);
  }

  global.KDMChat = {
    createChat: createChat,
    initBadge: initBadge,
    appendMessage: appendMessage,
    roleLabel: roleLabel,
    autoInit: autoInit
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = global.KDMChat;
  }

  if (global.document) {
    if (global.document.readyState === 'loading' && global.document.addEventListener) {
      global.document.addEventListener('DOMContentLoaded', autoInit);
    } else {
      autoInit();
    }
  }
})(typeof window !== 'undefined' ? window : globalThis);
