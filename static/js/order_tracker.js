/* =====================================================
   ORDER TRACKER — Kape De Manubag
   Short-lived HTTP polling (Stage 2 — replaces SSE).

   Visible tab: every 10 s. Hidden tab: every 60 s. Offline: paused.
   Failures back off 5 → 10 → 20 → 30 s. One request in flight at a time.
   The server payload is authoritative for status, queue position, wait
   time, payment state and receipt availability.
   ===================================================== */

(function () {
  const config = window.TRACKER_CONFIG;
  if (!config) return;

  // Steps: Preparing (index 0) → Ready (index 1) → Complete (index 2)
  const STATUS_ORDER = ['preparing', 'ready', 'completed'];

  const POLL_VISIBLE_MS = config.pollInterval || 10000;
  const POLL_HIDDEN_MS  = 60000;

  let previousStatus = config.initialStatus;
  let poller         = null;
  let consecutivePollFailures = 0;
  const POLL_FAILURE_HINT_THRESHOLD = 3;

  // ── DOM refs ──────────────────────────────────────────────────────────────
  const heroEl        = document.getElementById('tracker-hero');
  const emojiEl       = document.getElementById('tracker-status-emoji');
  const labelEl       = document.getElementById('tracker-status-label');
  const posNumEl      = document.getElementById('queue-position-display');
  const posSubEl      = document.getElementById('queue-position-sub');
  const waitEl        = document.getElementById('wait-display');
  const overlayEl     = document.getElementById('ready-overlay');
  const soundEl       = document.getElementById('ready-sound');
  const posCardEl     = document.getElementById('queue-position-card');
  const hintEl        = document.getElementById('tracker-connection-hint');

  // ── Hero class helper ────────────────────────────────────────────────────
  function updateHeroClass(status) {
    const classes = ['hero-awaiting_payment','hero-preparing','hero-ready','hero-completed','hero-cancelled','hero-pending'];
    classes.forEach(c => heroEl && heroEl.classList.remove(c));
    if (heroEl) heroEl.classList.add('hero-' + status);
  }

  // ── Progress steps ───────────────────────────────────────────────────────
  function updateProgressSteps(status) {
    const steps = document.querySelectorAll('.tracker-step');
    const idx   = STATUS_ORDER.indexOf(status);
    steps.forEach((step, i) => {
      step.classList.remove('step-done', 'step-active');
      if (i < idx)        step.classList.add('step-done');
      else if (i === idx) step.classList.add('step-active');
    });
  }

  // ── Ready transition (fires only once) ───────────────────────────────────
  function handleReadyTransition() {
    if (overlayEl) overlayEl.style.display = 'flex';
    if (soundEl) soundEl.play().catch(() => {});
    if (heroEl) {
      heroEl.classList.add('hero-ready-flash');
      setTimeout(() => heroEl.classList.remove('hero-ready-flash'), 3500);
    }
  }

  // ── Wait-time text ────────────────────────────────────────────────────────
  function formatWait(status, minutes) {
    if (status === 'ready')     return '✅ Ready now!';
    if (status === 'completed') return '🎉 Completed';
    if (status === 'cancelled') return '❌ Cancelled';
    if (minutes === null || minutes === undefined) return '—';
    if (minutes <= 1) return 'Less than 1 min';
    return `~${minutes} min`;
  }

  // ── Queue-position sub-text ───────────────────────────────────────────────
  function formatPositionSub(pos, status) {
    if (status === 'ready')     return '✅ Ready for pickup!';
    if (status === 'completed') return '🎉 Order completed';
    if (status === 'cancelled') return '❌ Order cancelled';
    if (pos === 0) return '—';
    if (pos === 1) return "You're next!";
    return `${pos - 1} order${pos - 1 !== 1 ? 's' : ''} ahead of you`;
  }

  // ── Connection-hint text ──────────────────────────────────────────────────
  function setHint(text) {
    if (hintEl) hintEl.textContent = text;
  }

  // ── Apply a full data payload from the poll API ───────────────────────────
  function applyData(data) {
    if (!data) return;

    if (emojiEl) emojiEl.textContent = data.status_emoji;
    if (labelEl) labelEl.textContent = data.status_display;
    updateHeroClass(data.status);
    updateProgressSteps(data.status);
    if (posNumEl) posNumEl.textContent = data.queue_position || '—';
    if (posSubEl) posSubEl.textContent = formatPositionSub(data.queue_position, data.status);
    if (posCardEl) posCardEl.style.display = data.is_final ? 'none' : '';
    if (waitEl) waitEl.textContent = formatWait(data.status, data.estimated_minutes);

    if (data.status === 'ready' && previousStatus !== 'ready') {
      handleReadyTransition();
    }
    previousStatus = data.status;

    updateReceiptSection(data.is_paid);

    if (data.is_final) stopAll();
  }

  // ── Receipt section visibility ─────────────────────────────────────────────
  function updateReceiptSection(isPaid) {
    const unavailableMsg = document.getElementById('receipt-unavailable-msg');
    const btnView        = document.getElementById('btn-view-receipt');
    const btnDownload    = document.getElementById('btn-download-receipt');

    if (!unavailableMsg && !btnView) return;

    if (isPaid) {
      if (unavailableMsg) unavailableMsg.style.display = 'none';
      if (btnView)     { btnView.style.display = 'flex'; }
      if (btnDownload) { btnDownload.style.display = 'flex'; }
    }
    // Never hide the buttons once shown — a stale intermediate poll must not
    // remove access to a receipt the server has already rendered.
  }

  function stopAll() {
    if (poller) { poller.stop(); poller = null; }
    setHint('✓ Live updates stopped — order is complete.');
  }

  // ── Bootstrap ─────────────────────────────────────────────────────────────
  document.addEventListener('DOMContentLoaded', function () {
    const isFinal = config.initialStatus === 'completed' ||
                    config.initialStatus === 'cancelled';

    updateHeroClass(config.initialStatus);
    updateProgressSteps(config.initialStatus);

    if (config.initialIsPaid) {
      updateReceiptSection(true);
    }

    if (isFinal) {
      setHint('✓ This order is complete.');
      return;
    }

    if (!window.KDMPoll) {
      setHint('⚠️ Live updates are unavailable — refresh the page for the latest status.');
      return;
    }

    setHint('🔄 Checks for updates every 10 seconds');

    poller = window.KDMPoll.create({
      url: config.apiUrl,
      interval: POLL_VISIBLE_MS,
      hiddenInterval: POLL_HIDDEN_MS,
      onData: function (data) {
        consecutivePollFailures = 0;
        applyData(data);
      },
      onStateChange: function (state) {
        if (state === 'offline') {
          setHint('📴 You are offline — updates resume when the connection returns.');
        } else if (state === 'hidden') {
          setHint('⏸ Paused while this tab is in the background.');
        } else if (state === 'online') {
          setHint('🔄 Checks for updates every 10 seconds');
        } else if (state === 'error') {
          consecutivePollFailures += 1;
          if (consecutivePollFailures >= POLL_FAILURE_HINT_THRESHOLD) {
            setHint('Connection issue — retrying… your order status may be delayed');
          }
        } else if (state === 'gave_up') {
          setHint('⚠️ Updates stopped. Refresh the page for the latest status.');
        }
      },
    });
    poller.start();
  });

  window.addEventListener('beforeunload', function () {
    if (poller) poller.stop();
  });
})();
