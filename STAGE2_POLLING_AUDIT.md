# KDM Stage 2 Polling — Post-Fix Audit Report

Audit update date: 2026-12-04
Original audit date: 2026-12-03
Repository: `/home/shanne13/projects/kape_de_manubag_system`
Branch recorded during the original audit: `main`
Scope: Stage 2 migration from SSE to HTTP polling; review of fixes C1–C14 and targeted regression results.

## 1. Executive summary

The original 2026-12-03 audit identified 14 findings (C1–C14), ranging from a stored-XSS issue and awaiting-payment badge drift to feed payload omissions and UI correctness defects.

**Post-fix status:** all 14 findings have received implementation approval and have been addressed in the current working tree. Source review and targeted automated regression suites have been run. The latest reported results are:

- JavaScript tests: **111 passed, 0 failed, 0 skipped**.
- Django polling/UI regression batch: **96 passed, 0 failed, 1 skipped** (97 tests discovered).
- Additional order-list/status regression batch: **39 passed, 0 failed, 0 skipped**.
- Combined Django executions: **135 passed, 0 failed, 1 skipped**.
- `git diff --check`: no remaining whitespace errors; Git reports only a CRLF-to-LF warning for `static/js/realtime.js`.

These results are strong targeted regression evidence, but they do **not** establish full-project correctness or production readiness. Real-browser validation has not been completed. The PostgreSQL-only MVCC test was skipped because these test runs used SQLite. The full project test suite was not run.

The original findings are retained below as historical context, with their current disposition recorded in §3. The report does not claim that every original design limitation has been eliminated.

## 2. Scope, constraints, and evidence

This update is based on the implementation details and terminal outputs reported during the follow-up work. The following boundaries remain in effect:

- No production/office server was accessed.
- No production database was accessed or modified.
- No deployment, commit, push, pull, branch switch, reset, or staging operation was performed as part of the reported validation.
- The Django test runs used the project's test settings and an in-process `StaticFilesStorage` override to avoid the checkout's missing WhiteNoise static manifest. The test database was SQLite in-memory.
- The PostgreSQL-only MVCC test was discovered but skipped on SQLite.
- No browser/DOM/end-to-end validation was performed.
- Existing modified and untracked project files must be preserved. Do not assume any untracked directory or file is disposable.

### 2.1 Latest validation commands and results

**JavaScript suite**
```bash
node --test static/js/tests/
```
Result: **111 tests, 111 passed, 0 failed, 0 skipped**. Reported duration: approximately 7.9 seconds.

The suite covers toast safety, badge state/reconciliation, forced resync behavior, chart request sequencing, low-stock initialization helpers, LRU behavior, polling engine/feed behavior, pagination, and related state transitions.

**Django polling and Stage 2 UI suites**
```bash
.venv/bin/python - <<'PY'
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "test_settings")

import django
django.setup()

from django.test.utils import override_settings
from django.core.management import call_command

test_storages = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

suites = [
    "apps.orders.tests_polling",
    "apps.orders.tests_polling_pg",
    "apps.orders.tests_stage2_polling_ui",
    "apps.dashboard.tests_polling_ui",
]

with override_settings(STORAGES=test_storages):
    call_command("test", *suites, keepdb=True, verbosity=2)
PY
```
Result: **97 tests discovered; 96 passed, 0 failed, 1 skipped**. Reported duration: approximately 59.8 seconds.

The skipped test is `apps.orders.tests_polling_pg.BaselineCommitRaceTests.test_uncommitted_insert_is_new_by_pk_after_it_commits`. It requires PostgreSQL MVCC behavior and is skipped on SQLite. The test run also reported the existing `MFA_ENCRYPTION_KEY` development/test fallback warning and a missing staticfiles-directory warning; neither caused a test failure.

**Related order-list/status regression suites**
```bash
.venv/bin/python - <<'PY'
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "test_settings")

import django
django.setup()

from django.test.utils import override_settings
from django.core.management import call_command

test_storages = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

suites = [
    "apps.orders.tests.OrderListC13SelectTests",
    "apps.orders.tests.OrderListFilterTests",
    "apps.orders.tests.OrderListAjaxTests",
    "apps.orders.tests_phase6a.OrderListNoCancelButtonTests",
    "apps.dashboard.tests.DashboardStatusBadgeCSSTests",
]

with override_settings(STORAGES=test_storages):
    call_command("test", *suites, keepdb=True, verbosity=2)
PY
```
Result: **39 tests, 39 passed, 0 failed, 0 skipped**. Reported duration: approximately 20.0 seconds.

**Whitespace check**
```bash
git diff --check
```
Result: no remaining trailing-whitespace errors after the four approved blank-line cleanup changes in `templates/dashboard/index.html`. Git still prints a warning that the working copy of `static/js/realtime.js` has CRLF line endings that Git may normalize to LF on a future write. No line-ending conversion was performed.

### 2.2 Test interpretation

The 135 passing Django test executions are the sum of the two reported Django commands; one additional PostgreSQL-only test was skipped. The JavaScript suite is a separate 111-test run. These results are targeted regression evidence, not a full-project test result.

Some page-level Django tests are source/rendered-string assertions. They do not execute the browser JavaScript. The JavaScript unit tests exercise state machines and helpers, but do not replace end-to-end browser checks.

## 3. C1–C14 disposition

| Finding | Original issue | Current disposition |
|---|---|---|
| C1 | Stored XSS through customer name in new-order toast | **Fixed.** Toast content is built safely with DOM nodes/text content rather than interpolating customer-controlled text into `innerHTML`. Covered by the JavaScript suite. |
| C2 | Awaiting-payment badge loses ID knowledge after authoritative count refresh | **Fixed.** The count response supplies IDs and the client reconciles authoritative snapshots with pending events using request-boundary sequencing. Overflow suspends incremental assumptions until a full snapshot. Covered by JavaScript tests. |
| C3 | Forced resync could silently absorb changes between the old cursor and new baseline | **Mitigated/fixed at page-state level.** Resync reasons are allowlisted; dashboard and order-list pages reload once per page lifecycle on forced resync. POS opts out to avoid discarding unsaved work. This refreshes visible page state rather than replaying each missed event as an individual notification. Covered by JavaScript tests. |
| C4 | Superseded chart request could clear a newer request's loading state | **Fixed.** Monotonic request sequencing prevents stale requests from controlling the current chart loading/data state. Covered by JavaScript and dashboard polling tests. |
| C5 | Dashboard inserted every new order with an Awaiting Payment label | **Fixed.** Dynamically inserted rows use the actual order status and corresponding display label. Covered by dashboard polling regression tests. |
| C6 | First low-stock change after page load could be swallowed by silent seeding | **Fixed.** Initial low-stock IDs are seeded from server-rendered data, with a tri-state initialization that distinguishes a valid empty result from unavailable/malformed data. Covered by JavaScript and dashboard polling tests. |
| C7 | Awaiting-count endpoint did not return poll-aware authorization errors | **Fixed.** The endpoint uses `poll_staff_required`; marked poll requests receive the intended JSON 401/403 behavior while normal browser requests retain normal redirect behavior. Covered by Django polling tests. |
| C8 | Baseline watermark paired independent `MAX(updated_at)` and `MAX(pk)` values | **Fixed with a concurrency qualification.** The cursor anchor now comes from one actual row ordered by `-updated_at, -pk`; the aggregate maximum PK remains separately available for the page boundary. This prevents a synthetic timestamp/PK pair. The anchor and aggregate are still obtained by separate queries, so under READ COMMITTED they are not guaranteed to represent one database snapshot. The PostgreSQL MVCC race test was skipped on SQLite. |
| C9 | Feed omitted `queue_number` and `item_count` | **Fixed.** The feed query/serializer includes these values, allowing the toast and inserted order-list row to display them. Covered by Django polling tests. |
| C10 | Seen-map eviction could cause stale first-sighting re-diffs | **Fixed for the identified eviction path.** The seen map uses LRU refresh semantics; the separate notified-ID set is retained for the page lifetime so an evicted seen entry does not re-announce an already-notified new order. Covered by JavaScript tests. The notified set is page-lifetime state, not a bounded persistent store. |
| C11 | Dynamic status values were concatenated into CSS classes without a status map | **Fixed.** Dashboard and order-list status rendering use explicit status-to-class mappings and neutral fallback behavior. Covered by JavaScript/Django regression tests. |
| C12 | New-order badge increment ignored paid/non-awaiting status | **Fixed.** New-order badge handling requires `status === 'awaiting_payment'` and `is_paid === false`; missing values fail closed. Covered by JavaScript tests. |
| C13 | Inserted order-list row offered obsolete `pending` status option | **Fixed.** The inserted row uses the actual current order status and valid status options; unknown statuses fall back safely rather than generating an invalid `pending` option. Covered by the 39-test order-list/status batch. |
| C14 | Auth expiry left stale awaiting-payment count visible | **Fixed.** Auth-expired/forbidden handling clears the badge count, IDs, pending operations, and related display state. Covered by JavaScript tests. |

### 3.1 Important implementation qualifications

- **C3:** A forced resync now refreshes opted-in pages. POS intentionally opts out because a reload could discard unsaved state. Browser validation should confirm the real page lifecycle and user-visible behavior.
- **C8:** The actual-row anchor fixes the invalid mixed-pair construction. It does not make the two baseline queries transactionally consistent. PostgreSQL concurrency validation remains outstanding.
- **C10:** The notified-ID set is retained for the page lifetime. Do not describe all feed memory as strictly bounded solely because the seen map is LRU-capped.
- **C1:** The toast rendering sink is fixed. This report does not claim that every possible HTML sink elsewhere in the application has been audited or eliminated.
- **C11/C13:** Automated source/render tests and unit tests are not a substitute for checking the actual dynamic rows and select controls in a browser.

## 4. Feed and cursor design: remaining considerations

The original audit's feed/cursor analysis remains useful, but its statements about C3 and C8 should be read together with their updated dispositions in §3.

### 4.1 Baseline and cursor

- The client requires a valid baseline before creating the poller; malformed or incomplete baselines fail closed.
- The feed uses a signed `(updated_at, pk)` cursor and a strict lexicographic continuation condition.
- The server does not advance the watermark mid-cycle.
- The client commits the watermark only after a complete cycle, with no pending continuation or resync.
- Continuation failures retry from the last committed watermark.
- The baseline cursor anchor is now an actual row pair, rather than a synthetic pair assembled from independent maxima.

### 4.2 Overlap and concurrent writes

The implementation uses an overlap rescan to absorb writes that commit while a polling cycle is in progress and to reduce risk from timestamp/commit ordering. The original audit identified a theoretical risk if a cycle or transaction outlasts the configured overlap window.

That concern remains a design limitation unless separately disproven with production-like load and database concurrency tests. The current SQLite test run does not validate PostgreSQL MVCC visibility or long-running transaction behavior.

### 4.3 Resync behavior

Forced resync is now handled by page-level policy:
- Dashboard and order-list pages opt into one reload per page lifecycle.
- POS opts out to protect unsaved state.
- Resync reasons are allowlisted.

This is a visible-state recovery mechanism. It should not be described as replaying every skipped event or guaranteeing that each skipped event generates its original toast.

### 4.4 Feed payload and deduplication

The feed now includes `queue_number` and `item_count`. The seen map refreshes entries using LRU behavior, while the notified-ID set is separate and persists for the page lifetime. The first-sighting comparison still relies on server-rendered DOM data attributes on pages that use rendered order rows; future staff pages must preserve that contract.

## 5. Backend update detection and authorization

The original audit reviewed runtime order mutation paths and found that feed-relevant updates rely on `updated_at` moving. The targeted Django polling suites include update-path tests for GCash submission/verification/rejection and admin cancellation, and those tests passed in the reported run.

Two partial-save paths were noted as latent maintenance hazards:
- `_apply_inventory_for_order` can save fields without `updated_at`, though the audited callers that change feed-visible status subsequently save the order.
- `Order.calculate_total()` saves `total` without `updated_at`; the audit found it used during order creation, not as a post-creation update path.

These are worth retaining as maintenance notes. They should not be reported as currently demonstrated missed-update bugs based on the reviewed call paths.

The awaiting-count endpoint's poll-aware authorization finding C7 is fixed. The original audit's broader authorization and no-store observations remain relevant, subject to future changes to decorators, middleware, and endpoint routing.

## 6. Browser validation still required

No browser/DOM/end-to-end validation has been performed in this audit cycle. Before calling the Stage 2 migration fully validated, test at least:

1. Staff receives a new-order toast containing markup-like customer text; it must render as text and must not execute.
2. Awaiting-payment badge behavior across authoritative count refreshes, payment transitions, new-order events, request-in-flight races, overflow/full-snapshot recovery, and 401/403.
3. Forced resync on dashboard and order-list pages, including the one-reload guard; confirm POS does not reload and unsaved work remains intact.
4. Dashboard chart period switching under slow network responses; the current request alone should control loading UI and displayed data.
5. First low-stock change after page load, including a valid empty initial list and a failed/malformed initial widget response.
6. Dashboard and order-list dynamically inserted rows: status label/class, queue number, item count, and valid status select options.
7. Auth expiry/forbidden behavior: stale badge state should clear and polling should stop according to the intended policy.
8. Hidden-tab and offline/reconnect behavior in a real browser.

These are validation tasks, not claims that the current implementation is failing.

## 7. PostgreSQL and deployment validation still required

- Run the PostgreSQL-only MVCC test against a supported PostgreSQL test database. It was skipped in the SQLite run.
- Verify migration `0026_order_updated_id_index` is present/applied in the intended deployment environment through the normal deployment process. It was not applied as part of this audit, and its later application to the local SQLite development database (§7.1) does not verify the deployed environment.
- Validate query plans and polling behavior under representative data volume if performance assurance is required.
- Do not infer production migration state, server state, or live browser behavior from local test results.

No production server or production database was accessed for this report.

### 7.1 Local database migration status

Observed with:

```bash
.venv/bin/python manage.py showmigrations orders accounts
```

**Update 2026-12-04:** the three migrations previously recorded as pending in this section have since been applied to the local SQLite development database. A subsequent `showmigrations accounts orders` records all three as `[X]`. The table below reflects the post-application state.

Result — **local development database only**:

| App | Migration | Local state (2026-12-04) |
|---|---|---|
| `orders` | `0025_phase5b_ingredient_reservation` | applied |
| `orders` | `0026_order_updated_id_index` | **applied** |
| `accounts` | `0005_customuser_kitchen_staff_role` | applied |
| `accounts` | `0006_passwordresetattempt` | **applied** |
| `accounts` | `0007_staff_mfa` | **applied** |

Every earlier migration in both apps is also recorded as applied locally, so no migration in either app is pending in the local development database.

These are **local development database records only**. The office production database was not accessed, queried, or checked for this report, so nothing in this section describes any deployed environment.

**Office production migration status: UNKNOWN / NOT VERIFIED.** This includes `0026_order_updated_id_index`. The local database is a SQLite file; applying a migration there says nothing about whether the same migration has been applied to the PostgreSQL database the office server uses. §8 item 8 therefore remains open: the deployment-environment application of `0026_order_updated_id_index` has still not been verified.

### 7.2 Migration-state drift (`makemigrations --check`)

`makemigrations --check --dry-run` reports unrecorded changes (non-zero exit) and proposes two migrations:

- `accounts.0008_alter_customuser_role` — `Alter field role on customuser`.
- `orders.0027_alter_orderingredientreservation_order_and_more` — eight `AlterField` operations: `orderingredientreservation.order`, `orderingredientreservation.settled_at`, and on `orderingredientreservationitem`: `consumed_quantity`, `quantity_per_unit`, `released_quantity`, `reserved_quantity`, `source_packaging_profile`, `source_revision`.

The historical migration `apps/orders/migrations/0025_phase5b_ingredient_reservation.py` was compared with the current definitions in `apps/orders/models.py`. All eight orders operations are help_text/metadata differences: field class and arguments, defaults, `null`/`blank` settings, `on_delete`, `related_name`, and target model match. In particular, `order` was already a `OneToOneField` in migration 0025, so no relationship change is proposed.

The accounts proposal is a choices-metadata difference (the model's `role` choices include `kitchen_staff`, which the recorded migration state does not). The column itself is unchanged.

**No migration was generated for either proposal and no migration file was modified.**

When this section was first recorded, `.venv/bin/python manage.py migrate --plan` listed exactly the three migrations then pending in §7.1: `accounts.0006_passwordresetattempt`, `accounts.0007_staff_mfa`, and `orders.0026_order_updated_id_index`.

Those three were applied to the local development database on 2026-12-04, so the plan no longer lists a pending operation for either app — every migration recorded on disk in `accounts` and `orders` is marked applied in `showmigrations` (§7.1). `migrate --plan` was not re-run for this correction, since the task that produced it forbids running migration commands.

Neither proposed migration could appear in that plan in any case: **no migration file exists on disk for `accounts.0008_alter_customuser_role` or `orders.0027_alter_orderingredientreservation_order_and_more`** (verified by listing both migrations directories, which contain no `0008`/`0027` file). The autodetector proposes them; nothing implements them. The drift described above is therefore unaffected by the three applications and remains a separate, unrecorded-changes condition.

This is **separate migration-state drift**, not a Stage 2 polling defect. It does not indicate a fault in the polling code reviewed in this report, and no migration was applied or created while recording it.

## 8. Remaining risks and design limitations

The following items from the original report remain relevant as design/maintenance considerations rather than confirmed unresolved C1–C14 defects:

1. **Overlap-window assumption:** very long polling cycles or transactions that commit with an `updated_at` older than the overlap boundary may challenge the no-missed-update guarantee.
2. **Deletes:** the feed detects inserts and updates, not deletions. If order deletion becomes possible, live pages may retain deleted rows until refresh.
3. **Unused baseline fields:** `baseline_ts` and `sections` were identified as unused by current client code. Remove or use them only in a separately reviewed change.
4. **Server batch parameter:** the original audit found the server `batch` parameter path was not sent by the current client. Reassess if the client/server protocol changes.
5. **Page-local state:** cursor and seen/notified state are page-session state and are not persisted across reloads. Reload behavior should remain idempotent and should be tested against the page's rendered snapshot.
6. **DOM snapshot contract:** first-sighting diffing relies on relevant `data-*` attributes on server-rendered rows. Any new staff page using the feed must supply the fields expected by the snapshot builder.
7. **Partial-save discipline:** future changes to `total` or other feed-visible fields must ensure `updated_at` is updated.
8. **Migration/index:** migration `0026_order_updated_id_index` exists in the working tree and was applied to the local SQLite development database on 2026-12-04 (§7.1). Its application in the office PostgreSQL deployment remains **UNKNOWN / NOT VERIFIED**; local application is not evidence of deployed state.
9. **Baseline query snapshot:** the actual-row cursor anchor and aggregate values come from separate queries; PostgreSQL concurrency testing is still needed to assess the snapshot boundary.

## 9. Final assessment

**Implementation and targeted regression status:** C1–C14 are addressed in the current working tree, and the latest reported targeted JavaScript and Django test batches passed, with one PostgreSQL-only test skipped.

**Not yet established:** real-browser behavior, PostgreSQL MVCC behavior, full-project test-suite status, deployment migration state, and production performance.

Therefore, the appropriate conclusion is:

> Stage 2 polling has completed its implementation-focused regression pass for the 14 tracked findings. It is not yet fully validated end-to-end. Browser checks and PostgreSQL-specific concurrency validation remain outstanding before making a broader production-readiness claim.

---

## Appendix A. Historical finding list

The original audit recorded the following 14 findings. Their current disposition is in §3.

| ID | Original severity | Original area |
|---|---|---|
| C1 | Critical | Stored XSS in new-order toast |
| C2 | High | Awaiting-payment badge reconciliation |
| C3 | Medium | Resync gap |
| C4 | Medium | Chart loading-state race |
| C5 | Medium | Dashboard inserted-row status |
| C6 | Medium | First low-stock notification |
| C7 | Medium | Poll-aware awaiting-count authorization |
| C8 | Medium | Baseline watermark pair construction |
| C9 | Low | Missing queue number/item count in feed |
| C10 | Low | Seen-map eviction and stale snapshot |
| C11 | Low/Medium | Dynamic status CSS mapping |
| C12 | Low | New-order badge state validation |
| C13 | Low | Obsolete `pending` select option |
| C14 | Low | Stale badge on auth expiry |

## Appendix B. Working-tree caution

The project had numerous modified and untracked files during the implementation and audit. Preserve all of them unless the user explicitly approves a specific cleanup. This report does not authorize staging, committing, discarding, renaming, or deleting any project changes.
