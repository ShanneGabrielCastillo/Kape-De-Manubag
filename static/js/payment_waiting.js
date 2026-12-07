/* =============================================================
   PAYMENT WAITING PAGE — Kape De Manubag
   Short-lived HTTP polling (Stage 2 — replaces SSE).

   States:
     PENDING + is_paid=false  → "Payment Required" / cashier banner visible
     PENDING + is_paid=true   → "Payment Confirmed" / waiting for acceptance
     Order accepted (status → preparing/ready/completed) → show overlay → redirect

   The server is authoritative. Every poll applies the full API payload;
   no state is inferred from a partial push event. Polling runs every 5 s
   while the tab is visible, every 30 s while hidden, pauses while offline,
   and backs off (5 → 10 → 20 → 30 s) after failures. One request is in
   flight at a time, so a slow response can never stack up requests.
   ============================================================= */
(function () {
  const config = window.WAITING_CONFIG;
  if (!config) return;

  let isPaid         = config.initialIsPaid;
  let currentStatus  = config.initialStatus;
  let redirecting    = false;
  let poller         = null;

  const POLL_VISIBLE_MS = config.pollInterval || 5000;
  const POLL_HIDDEN_MS  = 30000;

  // ── DOM refs ────────────────────────────────────────────────
  const heroEl         = document.getElementById('waiting-hero');
  const iconEl         = document.getElementById('waiting-icon');
  const titleEl        = document.getElementById('waiting-title');
  const subtitleEl     = document.getElementById('waiting-subtitle');
  const cashierBanner  = document.getElementById('cashier-banner');
  const payPillEl      = document.getElementById('pay-status-pill');
  const payDotEl       = document.getElementById('pay-dot');
  const payTextEl      = document.getElementById('pay-status-text');
  const payHintEl      = document.getElementById('pay-status-hint');
  const overlayEl      = document.getElementById('accepted-overlay');
  const trackerLinkEl  = document.getElementById('accepted-tracker-link');
  const hintEl         = document.getElementById('waiting-connection-hint');

  // ── Transition helpers ───────────────────────────────────────

  function setHint(text) {
    if (hintEl) hintEl.textContent = text;
  }

  function applyPaymentConfirmed() {
    if (isPaid) return; // already applied
    isPaid = true;

    if (heroEl) {
      heroEl.classList.remove('state-awaiting');
      heroEl.classList.add('state-paid');
    }
    if (iconEl)     iconEl.textContent    = '💳✅';
    if (titleEl)    titleEl.textContent   = 'Payment Confirmed';
    if (subtitleEl) subtitleEl.textContent = 'Your payment has been verified. Please wait while our staff confirms your order.';

    if (cashierBanner) cashierBanner.style.display = 'none';

    if (payPillEl) {
      payPillEl.classList.remove('pay-status-unpaid');
      payPillEl.classList.add('pay-status-paid');
    }
    if (payDotEl) {
      payDotEl.classList.remove('pay-dot-unpaid');
      payDotEl.classList.add('pay-dot-paid');
    }
    if (payTextEl)  payTextEl.textContent  = 'Payment Confirmed ✓';
    if (payHintEl)  payHintEl.textContent  = 'Waiting for staff to confirm your order…';
  }

  function applyOrderAccepted(trackerUrl) {
    if (redirecting) return;
    redirecting = true;

    applyPaymentConfirmed();
    if (heroEl) {
      heroEl.classList.remove('state-awaiting', 'state-paid');
      heroEl.classList.add('state-accepted');
    }
    if (iconEl)     iconEl.textContent    = '🎉';
    if (titleEl)    titleEl.textContent   = 'Order Received!';
    if (subtitleEl) subtitleEl.textContent = 'Your order has been confirmed by our staff.';

    if (overlayEl) overlayEl.style.display = 'flex';
    if (trackerLinkEl && trackerUrl) trackerLinkEl.href = trackerUrl;

    stopAll();

    setTimeout(function () {
      window.location.href = trackerUrl || config.trackerUrl;
    }, 4000);
  }

  function applyOrderCancelled() {
    stopAll();
    if (heroEl) {
      heroEl.classList.remove('state-awaiting', 'state-paid', 'state-accepted');
      heroEl.classList.add('state-cancelled');
    }
    if (iconEl)     iconEl.textContent    = '❌';
    if (titleEl)    titleEl.textContent   = 'Order Cancelled';
    if (subtitleEl) subtitleEl.textContent = 'This order has been cancelled. Please place a new order if you wish.';
    if (cashierBanner) cashierBanner.style.display = 'none';

    // A cancelled order can never accept a GCash payment. Hide the payment
    // instructions and the submission form, and disable the submit button so
    // a stale click cannot post against the cancelled order.
    ['gcash-form-card', 'gcash-info-card', 'gcash-pending-card'].forEach(function (id) {
      const card = document.getElementById(id);
      if (card) card.style.display = 'none';
    });
    const submitBtn = document.getElementById('gcash-submit-btn');
    if (submitBtn) submitBtn.disabled = true;

    setHint('✓ This order is cancelled.');
  }

  // ── Apply full server payload ────────────────────────────────
  function applyData(data) {
    if (!data) return;

    if (data.is_cancelled) {
      applyOrderCancelled();
      return;
    }

    if (data.gcash_status === 'rejected' && currentStatus === 'awaiting_payment' && !data.is_paid) {
      applyGcashRejected(data.gcash_notes || '');
    }

    if (data.is_paid && !isPaid) {
      applyPaymentConfirmed();
    }

    if (data.order_accepted && !redirecting) {
      applyOrderAccepted(data.tracker_url || config.trackerUrl);
    }

    currentStatus = data.status;
  }

  // ── Stop polling ─────────────────────────────────────────────
  function stopAll() {
    if (poller) { poller.stop(); poller = null; }
    if (!redirecting) setHint('✓ Order confirmed — redirecting…');
  }

  // ── GCash rejected ────────────────────────────────────────────
  function applyGcashRejected(note) {
    const hero    = document.getElementById('waiting-hero');
    const icon    = document.getElementById('waiting-icon');
    const title   = document.getElementById('waiting-title');
    const subEl   = document.getElementById('waiting-subtitle');

    if (hero)  { hero.className = 'waiting-hero state-rejected'; }
    if (icon)  icon.textContent  = '❌';
    if (title) title.textContent = 'Payment Not Verified';
    if (subEl) subEl.textContent = 'Your payment could not be verified. Please check the details and re-submit.';

    const pendingCard = document.getElementById('gcash-pending-card');
    if (pendingCard) pendingCard.style.display = 'none';
    const formCard = document.getElementById('gcash-form-card');
    if (formCard) {
      formCard.style.display = 'block';
      if (note) {
        let rejNote = formCard.querySelector('.gcash-reject-runtime-note');
        if (!rejNote) {
          rejNote = document.createElement('div');
          rejNote.className = 'gcash-reject-runtime-note';
          rejNote.style.cssText = 'background:#fee2e2;border:1px solid #fca5a5;border-radius:8px;padding:10px 14px;margin-bottom:12px;font-size:0.85rem;color:#991b1b';
          formCard.insertBefore(rejNote, formCard.firstChild);
        }
        rejNote.textContent = '❌ Rejected: ' + note;
      }
      const btn = document.getElementById('gcash-submit-btn');
      if (btn) { btn.disabled = false; btn.textContent = '📨 Submit Payment for Verification'; }
    }
  }

  // ── Bootstrap ─────────────────────────────────────────────────
  document.addEventListener('DOMContentLoaded', function () {
    if (currentStatus === 'cancelled') {
      applyOrderCancelled();
      return;
    }
    if (currentStatus !== 'awaiting_payment') {
      applyOrderAccepted(config.trackerUrl);
      return;
    }

    if (!window.KDMPoll) {
      setHint('⚠️ Live updates are unavailable — refresh the page for the latest status.');
      return;
    }

    setHint('🔄 Checks for updates every 5 seconds');

    poller = window.KDMPoll.create({
      url: config.apiUrl,
      interval: POLL_VISIBLE_MS,
      hiddenInterval: POLL_HIDDEN_MS,
      onData: function (data) { applyData(data); },
      onStateChange: function (state) {
        if (redirecting) return;
        if (state === 'offline') {
          setHint('📴 You are offline — updates resume when the connection returns.');
        } else if (state === 'hidden') {
          setHint('⏸ Paused while this tab is in the background.');
        } else if (state === 'online') {
          setHint('🔄 Checks for updates every 5 seconds');
        } else if (state === 'error') {
          setHint('⚠️ Connection issue — retrying…');
        } else if (state === 'gave_up') {
          setHint('⚠️ Updates stopped. Refresh the page for the latest status.');
        } else if (state === 'auth_expired') {
          setHint('⚠️ Your session ended. Refresh the page to continue.');
        }
      },
    });
    poller.start();
  });

  window.addEventListener('beforeunload', function () {
    if (poller) poller.stop();
  });
})();
