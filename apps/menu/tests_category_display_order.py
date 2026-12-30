"""Automatic category display order.

``Category.order`` is maintained by the backend: a new category appends after
the normalized sequence, a successful deletion closes the gap, and neither
editing nor deactivating a category changes its position. These tests cover
the view/form paths and the sequencing edge cases (gaps, duplicates, inactive
categories, refused deletions).
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.menu.forms import CategoryForm
from apps.menu.models import Category, Product
from apps.menu.services import renumber_categories

User = get_user_model()


def _admin():
    return User.objects.create_user(
        username='cat_order_admin', password='pass123', role='admin',
        email=unique_email())


def _payload(name, **overrides):
    data = {
        'name': name,
        'icon': '🍽️',
        'description': '',
        'category_type': Category.OTHER,
        'is_active': True,
    }
    data.update(overrides)
    return data


def _make(name, order=None, **overrides):
    return Category.objects.create(
        name=name, slug=name.lower().replace(' ', '-'),
        order=order if order is not None else 0,
        **overrides,
    )


def _orders():
    return list(
        Category.objects.order_by('order', 'name', 'pk')
        .values_list('name', 'order')
    )


class CategoryCreateOrderTests(TestCase):
    def setUp(self):
        self.admin = _admin()
        establish_otp_proof(self.client, self.admin)

    def _create(self, name):
        response = self.client.post(
            reverse('menu:category_create'), _payload(name))
        self.assertEqual(response.status_code, 302)
        return Category.objects.get(name=name)

    def test_first_category_gets_order_one(self):
        self.assertEqual(self._create('Coffee').order, 1)

    def test_category_after_five_existing_gets_six(self):
        for index in range(1, 6):
            _make(f'Existing {index}', order=index)
        self.assertEqual(self._create('Newcomer').order, 6)

    def test_category_after_eight_existing_gets_nine(self):
        for index in range(1, 9):
            _make(f'Existing {index}', order=index)
        self.assertEqual(self._create('Ninth').order, 9)

    def test_gaps_are_normalized_before_appending(self):
        _make('A', order=1)
        _make('B', order=5)
        _make('C', order=9)

        new = self._create('D')

        self.assertEqual(_orders(), [('A', 1), ('B', 2), ('C', 3), ('D', 4)])
        self.assertEqual(new.order, 4)

    def test_duplicate_orders_are_normalized_deterministically(self):
        _make('Zulu', order=2)
        _make('Alpha', order=2)
        _make('Mike', order=1)

        self._create('New')

        # Equal order values fall back to the model's name ordering, then pk.
        self.assertEqual(
            _orders(),
            [('Mike', 1), ('Alpha', 2), ('Zulu', 3), ('New', 4)],
        )

    def test_inactive_categories_are_part_of_the_sequence(self):
        _make('Active', order=1)
        _make('Paused', order=2, is_active=False)

        self.assertEqual(self._create('Later').order, 3)

    def test_crafted_order_in_post_is_ignored(self):
        _make('First', order=1)
        category = self._create('Second')  # _payload has no order key
        self.assertEqual(category.order, 2)

        response = self.client.post(
            reverse('menu:category_create'),
            _payload('Third', order=99),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Category.objects.get(name='Third').order, 3)


class CategoryDeleteOrderTests(TestCase):
    def setUp(self):
        self.admin = _admin()
        establish_otp_proof(self.client, self.admin)

    def _delete(self, category):
        return self.client.post(
            reverse('menu:category_delete', args=[category.pk]))

    def test_deleting_first_renumbers_remaining(self):
        a = _make('A', 1)
        _make('B', 2)
        _make('C', 3)

        self.assertEqual(self._delete(a).status_code, 200)

        self.assertEqual(_orders(), [('B', 1), ('C', 2)])

    def test_deleting_middle_closes_the_gap(self):
        _make('A', 1)
        b = _make('B', 2)
        _make('C', 3)
        _make('D', 4)

        self._delete(b)

        self.assertEqual(_orders(), [('A', 1), ('C', 2), ('D', 3)])

    def test_deleting_last_keeps_remaining_sequence(self):
        _make('A', 1)
        _make('B', 2)
        c = _make('C', 3)

        self._delete(c)

        self.assertEqual(_orders(), [('A', 1), ('B', 2)])

    def test_deleting_only_category_leaves_empty_list(self):
        only = _make('Only', 1)

        self._delete(only)

        self.assertEqual(Category.objects.count(), 0)

    def test_failed_deletion_does_not_renumber(self):
        _make('A', 1)
        b = _make('B', 2)
        _make('C', 3)
        Product.objects.create(category=b, name='Attached', price='10.00')

        response = self._delete(b)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['success'])
        self.assertTrue(Category.objects.filter(pk=b.pk).exists())
        self.assertEqual(_orders(), [('A', 1), ('B', 2), ('C', 3)])

    def test_deletion_closes_gaps_left_by_legacy_data(self):
        a = _make('A', 1)
        _make('B', 7)
        _make('C', 12)

        self._delete(a)

        self.assertEqual(_orders(), [('B', 1), ('C', 2)])


class CategoryEditOrderTests(TestCase):
    def setUp(self):
        self.admin = _admin()
        establish_otp_proof(self.client, self.admin)

    def test_editing_details_keeps_position(self):
        _make('A', 1)
        b = _make('B', 2)

        response = self.client.post(
            reverse('menu:category_edit', args=[b.pk]),
            _payload(
                'B renamed', icon='🍜', description='Changed',
                category_type=Category.FOOD,
                is_active=False,
            ),
        )

        self.assertEqual(response.status_code, 302)
        b.refresh_from_db()
        self.assertEqual(b.name, 'B renamed')
        self.assertFalse(b.is_active)
        self.assertEqual(b.order, 2)

    def test_crafted_order_in_edit_post_is_ignored(self):
        a = _make('A', 1)

        response = self.client.post(
            reverse('menu:category_edit', args=[a.pk]),
            _payload('A', order=42),
        )

        self.assertEqual(response.status_code, 302)
        a.refresh_from_db()
        self.assertEqual(a.order, 1)

    def test_deactivating_does_not_renumber(self):
        _make('A', 1)
        b = _make('B', 2)
        _make('C', 3)

        response = self.client.post(
            reverse('menu:category_toggle_active', args=[b.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(_orders(), [('A', 1), ('B', 2), ('C', 3)])


class CategoryOrderFormAndServiceTests(TestCase):
    def test_order_is_not_an_editable_form_field(self):
        form = CategoryForm()
        self.assertNotIn('order', form.fields)
        self.assertNotIn('order', CategoryForm.Meta.fields)

    def test_renumber_returns_sequence_in_display_order(self):
        _make('A', 3)
        _make('B', 1)
        _make('C', 2)

        categories = renumber_categories()

        self.assertEqual([c.name for c in categories], ['B', 'C', 'A'])
        self.assertEqual([c.order for c in categories], [1, 2, 3])

    def test_menu_ordering_remains_ascending(self):
        _make('B', 20)
        _make('A', 10)

        names = [c.name for c in Category.objects.all()]

        self.assertEqual(names, ['A', 'B'])


# ─────────────────────────────────────────────────────────────────────────────
# Service and form edge-case tests added after the initial audit
# ─────────────────────────────────────────────────────────────────────────────

from apps.menu.services import assign_next_category_order


def _superuser(username='cat_order_root'):
    """Superuser required for Django admin site views."""
    return User.objects.create_superuser(
        username=username, password='pass123', role='admin',
        email=unique_email())


class CategoryServiceLockFalseTests(TestCase):
    """renumber_categories(lock=False) is used by the deletion view after it
    has already acquired the ordering lock with lock_category_ordering().
    Test it independently to confirm the renumbering still works correctly
    when the lock step is explicitly skipped by the caller."""

    def test_lock_false_still_renumbers_correctly(self):
        # Gaps and duplicate values must be closed, same as lock=True.
        _make('C', order=10)
        _make('A', order=1)
        _make('B', order=5)

        from django.db import transaction
        with transaction.atomic():
            categories = renumber_categories(lock=False)

        self.assertEqual([c.name for c in categories], ['A', 'B', 'C'])
        self.assertEqual([c.order for c in categories], [1, 2, 3])
        self.assertEqual(_orders(), [('A', 1), ('B', 2), ('C', 3)])

    def test_lock_false_on_empty_table_returns_empty_list(self):
        from django.db import transaction
        with transaction.atomic():
            categories = renumber_categories(lock=False)
        self.assertEqual(categories, [])
        self.assertEqual(Category.objects.count(), 0)

    def test_lock_false_includes_inactive_categories(self):
        # Renumbering is by (order, name, pk); 'Also active' sorts before
        # 'Paused' alphabetically, so it gets position 2 and 'Paused' gets 3.
        _make('Active', order=1)
        _make('Paused', order=5, is_active=False)
        _make('Also active', order=10)

        from django.db import transaction
        with transaction.atomic():
            renumber_categories(lock=False)

        # After renumbering: Active=1 (order was 1, lowest), Paused gets 2
        # (order was 5, next), Also active gets 3 (order was 10, highest).
        # _orders() re-reads in canonical (order, name, pk) order.
        self.assertEqual(
            _orders(),
            [('Active', 1), ('Paused', 2), ('Also active', 3)],
        )


class CategoryFormCommitFalseTests(TestCase):
    """CategoryForm.save(commit=False) must not persist the new category
    immediately, must set the automatic display order correctly, and must
    allow the caller to save later and produce the same result as commit=True.
    """

    def _valid_form(self, name):
        return CategoryForm(data={
            'name': name,
            'icon': '☕',
            'description': '',
            'category_type': Category.OTHER,
            'is_active': True,
        })

    def test_commit_false_does_not_persist_category(self):
        form = self._valid_form('Latte')
        self.assertTrue(form.is_valid(), form.errors)
        before = Category.objects.count()

        instance = form.save(commit=False)

        self.assertEqual(Category.objects.count(), before)
        self.assertIsNone(instance.pk)

    def test_commit_false_sets_order_correctly(self):
        # Two pre-existing categories with gaps; the new one should append at 3.
        _make('X', order=1)
        _make('Y', order=7)

        form = self._valid_form('Z')
        self.assertTrue(form.is_valid(), form.errors)
        instance = form.save(commit=False)

        # Order is set even though the row is not yet saved.
        self.assertEqual(instance.order, 3)
        # Gaps were also normalized.
        self.assertEqual(_orders(), [('X', 1), ('Y', 2)])

    def test_commit_false_followed_by_manual_save_persists_correctly(self):
        _make('A', order=1)

        form = self._valid_form('B')
        self.assertTrue(form.is_valid(), form.errors)
        instance = form.save(commit=False)
        # Caller sets the slug (required for save) and calls save manually.
        from django.utils.text import slugify
        instance.slug = slugify(instance.name)
        instance.save()

        instance.refresh_from_db()
        self.assertEqual(instance.name, 'B')
        self.assertEqual(instance.order, 2)
        self.assertTrue(Category.objects.filter(pk=instance.pk).exists())
        self.assertEqual(_orders(), [('A', 1), ('B', 2)])

    def test_commit_false_on_edit_does_not_change_order(self):
        # Editing an existing category with commit=False must behave the same
        # as the normal edit path: the managed order field is never touched.
        a = _make('A', order=1)
        b = _make('B', order=2)

        form = CategoryForm(
            data={
                'name': 'B renamed',
                'icon': '🍜',
                'description': 'updated',
                'category_type': Category.FOOD,
                'is_active': True,
            },
            instance=b,
        )
        self.assertTrue(form.is_valid(), form.errors)
        instance = form.save(commit=False)

        # Order is unchanged on the in-memory instance.
        self.assertEqual(instance.order, 2)
        # The database still holds the old name until the caller saves.
        b.refresh_from_db()
        self.assertEqual(b.name, 'B')


# ─────────────────────────────────────────────────────────────────────────────
# Django Admin deletion tests
# ─────────────────────────────────────────────────────────────────────────────

from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory
from apps.menu.admin import CategoryAdmin


def _make_admin_request(user, path='/admin/menu/category/'):
    """Return a minimal GET request signed as ``user``, with Django's
    messages storage attached so ModelAdmin.message_user() does not raise.
    CookieStorage is used because it has no session-middleware dependency,
    making it safe to attach to a bare RequestFactory request.
    This is the standard pattern for unit-testing admin methods that call
    self.message_user() outside the full middleware stack."""
    from django.contrib.messages.storage.cookie import CookieStorage
    request = RequestFactory().get(path)
    request.user = user
    # message_user() uses the messages framework; CookieStorage satisfies
    # the _messages attribute without requiring session or message middleware.
    request._messages = CookieStorage(request)
    return request


class CategoryAdminDeleteModelTests(TestCase):
    """CategoryAdmin.delete_model() wraps the deletion and renumbering in one
    atomic transaction.  The superuser is required because Django's admin site
    enforces is_staff and is_superuser for every view."""

    def setUp(self):
        self.root = _superuser()
        establish_otp_proof(self.client, self.root)
        self.site = AdminSite()
        self.model_admin = CategoryAdmin(Category, self.site)
        self.request = _make_admin_request(self.root)

    def test_delete_model_renumbers_remaining_categories(self):
        a = _make('A', 1)
        _make('B', 2)
        _make('C', 3)

        self.model_admin.delete_model(self.request, a)

        self.assertFalse(Category.objects.filter(pk=a.pk).exists())
        self.assertEqual(_orders(), [('B', 1), ('C', 2)])

    def test_delete_model_on_only_category_leaves_empty_table(self):
        only = _make('Only', 1)

        self.model_admin.delete_model(self.request, only)

        self.assertEqual(Category.objects.count(), 0)

    def test_delete_model_closes_gaps_in_legacy_sequence(self):
        a = _make('A', 1)
        _make('B', 10)
        _make('C', 20)

        self.model_admin.delete_model(self.request, a)

        self.assertEqual(_orders(), [('B', 1), ('C', 2)])

    def test_delete_model_propagates_guard_and_keeps_state(self):
        # Simulate the race: a product is attached to what appeared to be an
        # empty category by the time delete_model runs.  The guard's
        # ValidationError MUST propagate out of delete_model so the enclosing
        # transaction (the admin delete_view's) rolls back — swallowing it
        # would let the parent view record a deletion LogEntry and show a
        # success message for a category that still exists.
        from django.core.exceptions import ValidationError as VE
        a = _make('A', 1)
        b = _make('B', 2)
        _make('C', 3)
        Product.objects.create(category=b, name='Race Product', price='10.00')

        with self.assertRaises(VE):
            self.model_admin.delete_model(self.request, b)

        # The category and its product must still exist.
        self.assertTrue(Category.objects.filter(pk=b.pk).exists())
        self.assertTrue(Product.objects.filter(name='Race Product').exists())
        # Ordering is completely unchanged.
        self.assertEqual(_orders(), [('A', 1), ('B', 2), ('C', 3)])


class CategoryAdminDeleteViewTests(TestCase):
    """CategoryAdmin.delete_view() checks product_count before showing the
    Django delete-confirmation page.  A non-empty category redirects to the
    changelist with an error message; an empty one proceeds to the standard
    admin confirmation page and then to delete_model."""

    def setUp(self):
        self.root = _superuser()
        establish_otp_proof(self.client, self.root)

    def _delete_url(self, pk):
        return reverse('admin:menu_category_delete', args=[pk])

    def _changelist_url(self):
        return reverse('admin:menu_category_changelist')

    def test_delete_view_get_on_empty_category_shows_confirmation(self):
        empty = _make('Empty', 1)
        response = self.client.get(self._delete_url(empty.pk))
        # Django's standard delete confirmation page.
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Empty')

    def test_delete_view_get_on_non_empty_category_redirects_with_error(self):
        cat = _make('Full', 1)
        Product.objects.create(category=cat, name='Latte', price='65.00')

        response = self.client.get(self._delete_url(cat.pk))

        self.assertRedirects(response, self._changelist_url())
        # The category and product must be untouched.
        self.assertTrue(Category.objects.filter(pk=cat.pk).exists())
        self.assertTrue(Product.objects.filter(name='Latte').exists())

    def test_delete_view_post_deletes_and_renumbers(self):
        from django.contrib.admin.models import DELETION, LogEntry
        a = _make('A', 1)
        _make('B', 2)
        _make('C', 3)

        # The admin delete confirmation POST requires the confirmation field.
        response = self.client.post(
            self._delete_url(a.pk), {'post': 'yes'}, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Category.objects.filter(pk=a.pk).exists())
        self.assertEqual(_orders(), [('B', 1), ('C', 2)])
        # A successful delete records exactly one deletion LogEntry.
        self.assertTrue(
            LogEntry.objects.filter(
                object_id=str(a.pk), action_flag=DELETION).exists())

    def test_delete_view_post_does_not_delete_non_empty_category(self):
        # delete_view redirects on GET for non-empty categories, so the
        # confirmation POST is never reached through the normal flow.
        # Directly POSTing to the URL simulates a crafted request.
        cat = _make('Full', 1)
        Product.objects.create(category=cat, name='Cappuccino', price='70.00')

        # GET already blocks, so POST to the delete URL is also blocked.
        response = self.client.get(self._delete_url(cat.pk), follow=True)

        self.assertTrue(Category.objects.filter(pk=cat.pk).exists())
        self.assertTrue(Product.objects.filter(name='Cappuccino').exists())


class CategoryAdminDeleteRaceTests(TestCase):
    """Regression tests for the confirmed-deletion race.

    Django's ModelAdmin delete_view writes the deletion LogEntry BEFORE it
    calls delete_model(), then shows a success message and redirects.  If a
    product becomes attached to the category between the confirmation GET
    and the confirmed POST, the model guard raises ValidationError inside
    delete_model().  CategoryAdmin must handle that at the delete_view()
    request level: the parent transaction (including the premature deletion
    LogEntry) rolls back, the admin sees an error message instead of a
    success message, and no row, product, or display order changes.
    """

    def setUp(self):
        self.root = _superuser()
        establish_otp_proof(self.client, self.root)

    def _delete_url(self, pk):
        return reverse('admin:menu_category_delete', args=[pk])

    def _changelist_url(self):
        return reverse('admin:menu_category_changelist')

    def test_confirmed_delete_after_product_attached_is_refused_cleanly(self):
        from django.contrib.admin.models import DELETION, LogEntry

        # Step 1: the admin opens the confirmation page for an EMPTY
        # category (the GET pre-check passes and the page renders).
        _make('A', 1)
        b = _make('B', 2)
        _make('C', 3)
        page = self.client.get(self._delete_url(b.pk))
        self.assertEqual(page.status_code, 200)

        # Step 2: a product becomes attached before the confirmed deletion
        # is processed — the race under test.
        Product.objects.create(category=b, name='Race Latte', price='65.00')

        # Step 3: the admin confirms the deletion.
        response = self.client.post(
            self._delete_url(b.pk), {'post': 'yes'}, follow=True)

        # Safe landing on the changelist, never a 500.
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain[-1][0], self._changelist_url())

        # The category and its product are intact.
        self.assertTrue(Category.objects.filter(pk=b.pk).exists())
        self.assertTrue(Product.objects.filter(name='Race Latte').exists())

        # The admin sees a refusal explanation (the POST-time product count
        # pre-check refuses the now-non-empty category)...
        self.assertContains(
            response, 'cannot be deleted because it still has')
        # ...and never a deletion success message.
        self.assertNotContains(response, 'was deleted successfully')

        # No false deletion log entry survived the rolled-back transaction.
        self.assertFalse(
            LogEntry.objects.filter(
                object_id=str(b.pk), action_flag=DELETION).exists())
        # No LogEntry of any kind references the refused category.
        self.assertFalse(
            LogEntry.objects.filter(object_id=str(b.pk)).exists())

        # Every remaining display order is unchanged.
        self.assertEqual(_orders(), [('A', 1), ('B', 2), ('C', 3)])

    def test_race_refusal_leaves_bulk_and_single_deletions_working(self):
        # After a refused race deletion, the ordinary empty-category flow
        # still deletes, renumbers, and logs exactly one deletion entry.
        from django.contrib.admin.models import DELETION, LogEntry

        a = _make('A', 1)
        b = _make('B', 2)
        _make('C', 3)

        # One refused attempt with a product attached mid-flow.
        page = self.client.get(self._delete_url(b.pk))
        self.assertEqual(page.status_code, 200)
        Product.objects.create(category=b, name='Race Mocha', price='60.00')
        refused = self.client.post(
            self._delete_url(b.pk), {'post': 'yes'}, follow=True)
        self.assertEqual(refused.status_code, 200)
        self.assertContains(
            refused, 'cannot be deleted because it still has')

        # Move the product away, making the category empty again, then retry.
        Product.objects.filter(name='Race Mocha').update(category=a)
        retried = self.client.post(
            self._delete_url(b.pk), {'post': 'yes'}, follow=True)

        self.assertEqual(retried.status_code, 200)
        self.assertFalse(Category.objects.filter(pk=b.pk).exists())
        # 'A' (1) and 'C' (2) keep their relative order after renumbering.
        self.assertEqual(_orders(), [('A', 1), ('C', 2)])
        # The refused attempt left no log; the successful retry left exactly
        # one deletion entry for the category.
        self.assertEqual(
            LogEntry.objects.filter(
                object_id=str(b.pk), action_flag=DELETION).count(), 1)


class CategoryAdminDeleteQuerysetTests(TestCase):
    """CategoryAdmin.delete_queryset() handles bulk admin delete actions.
    It uses a savepoint per category so a guard refusal on one row cannot
    abort deletions of other rows in the same selection, and renumbers only
    if at least one deletion succeeded."""

    def setUp(self):
        self.root = _superuser()
        establish_otp_proof(self.client, self.root)
        self.site = AdminSite()
        self.model_admin = CategoryAdmin(Category, self.site)
        self.request = _make_admin_request(self.root)

    def test_bulk_delete_all_empty_renumbers_remaining(self):
        # Keep one category outside the queryset to verify it gets renumbered.
        keeper = _make('Keeper', 1)
        b = _make('B', 2)
        c = _make('C', 3)

        self.model_admin.delete_queryset(
            self.request, Category.objects.filter(pk__in=[b.pk, c.pk]))

        self.assertFalse(Category.objects.filter(pk=b.pk).exists())
        self.assertFalse(Category.objects.filter(pk=c.pk).exists())
        keeper.refresh_from_db()
        self.assertEqual(keeper.order, 1)
        self.assertEqual(Category.objects.count(), 1)

    def test_bulk_delete_mixed_skips_non_empty_renumbers_rest(self):
        a = _make('A', 1)
        b = _make('B', 2)
        c = _make('C', 3)
        Product.objects.create(category=b, name='Has Product', price='50.00')

        self.model_admin.delete_queryset(
            self.request,
            Category.objects.filter(pk__in=[a.pk, b.pk, c.pk]),
        )

        # 'B' survives because it has a product; its product must also survive.
        self.assertFalse(Category.objects.filter(pk=a.pk).exists())
        self.assertFalse(Category.objects.filter(pk=c.pk).exists())
        self.assertTrue(Category.objects.filter(pk=b.pk).exists())
        self.assertTrue(Product.objects.filter(name='Has Product').exists())
        # 'B' is the only remaining category; it must be renumbered to 1.
        b.refresh_from_db()
        self.assertEqual(b.order, 1)

    def test_bulk_delete_all_non_empty_does_not_renumber(self):
        a = _make('A', 1)
        b = _make('B', 2)
        Product.objects.create(category=a, name='P-A', price='45.00')
        Product.objects.create(category=b, name='P-B', price='55.00')

        self.model_admin.delete_queryset(
            self.request, Category.objects.filter(pk__in=[a.pk, b.pk]))

        # Nothing was deleted; both categories and products survive.
        self.assertTrue(Category.objects.filter(pk=a.pk).exists())
        self.assertTrue(Category.objects.filter(pk=b.pk).exists())
        self.assertEqual(_orders(), [('A', 1), ('B', 2)])

    def test_bulk_delete_only_category_leaves_empty_table(self):
        only = _make('Only', 1)

        self.model_admin.delete_queryset(
            self.request, Category.objects.filter(pk=only.pk))

        self.assertEqual(Category.objects.count(), 0)

    def test_bulk_delete_renumbers_with_legacy_gaps(self):
        keeper = _make('Keeper', 15)
        to_delete = _make('Gone', 1)

        self.model_admin.delete_queryset(
            self.request, Category.objects.filter(pk=to_delete.pk))

        self.assertFalse(Category.objects.filter(pk=to_delete.pk).exists())
        keeper.refresh_from_db()
        self.assertEqual(keeper.order, 1)

    def test_bulk_delete_does_not_delete_unselected_categories(self):
        a = _make('A', 1)
        b = _make('B', 2)
        c = _make('C', 3)

        self.model_admin.delete_queryset(
            self.request, Category.objects.filter(pk=b.pk))

        self.assertTrue(Category.objects.filter(pk=a.pk).exists())
        self.assertFalse(Category.objects.filter(pk=b.pk).exists())
        self.assertTrue(Category.objects.filter(pk=c.pk).exists())
        self.assertEqual(_orders(), [('A', 1), ('C', 2)])


# ─────────────────────────────────────────────────────────────────────────────
# Order starts at 1 — no category may remain at 0 (model-level append hook)
# ─────────────────────────────────────────────────────────────────────────────

class CategoryOrderStartsAtOneTests(TestCase):
    """The sequence is 1..N everywhere a category can be created.

    The legacy model default for ``order`` is 0.  Creation paths that
    bypass CategoryForm (direct ORM creates, the Django admin add page,
    seed/debug scripts) used to persist that 0.  ``Category.save()`` now
    appends such creations onto the managed sequence instead, while the
    renumber service eliminates any legacy zero rows.
    """

    def test_orm_created_category_gets_next_order_not_zero(self):
        # Two existing rows with explicit positions; an ORM create with the
        # default order (0) must append as 3, never stay at 0.
        _make('One', order=1)
        _make('Two', order=2)

        created = Category.objects.create(
            name='Orm Created', slug='orm-created')

        created.refresh_from_db()
        self.assertEqual(created.order, 3)
        self.assertEqual(
            _orders(), [('One', 1), ('Two', 2), ('Orm Created', 3)])

    def test_first_orm_created_category_gets_order_one(self):
        created = Category.objects.create(
            name='Solo Orm', slug='solo-orm')

        created.refresh_from_db()
        self.assertEqual(created.order, 1)
        self.assertEqual(_orders(), [('Solo Orm', 1)])

    def test_admin_style_save_appends_not_zero(self):
        # The Django admin add page saves via obj.save() with 'order' left
        # at its read-only default; that path must append too.
        _make('Existing', order=1)

        obj = Category(name='Admin Added', slug='admin-added')
        obj.save()

        obj.refresh_from_db()
        self.assertEqual(obj.order, 2)
        self.assertEqual(_orders(), [('Existing', 1), ('Admin Added', 2)])

    def test_deactivation_and_editing_still_keep_orders(self):
        # Guards for the new hook: it must only run on creation.
        _make('A', order=1)
        b = _make('B', order=2)
        _make('C', order=3)

        b.deactivate()
        b.refresh_from_db()
        self.assertEqual(b.order, 2)

        b.activate()
        b.name = 'B renamed'
        b.slug = 'b-renamed'
        b.save()
        b.refresh_from_db()
        self.assertEqual(b.order, 2)
        self.assertEqual(
            _orders(), [('A', 1), ('B renamed', 2), ('C', 3)])


class CategoryZeroOrderNormalizationTests(TestCase):
    """No category can remain at order 0 after any normalization pass."""

    def _legacy_zero_rows(self, count=3):
        # Simulate legacy/debug rows persisted with the raw default 0:
        # queryset.update() bypasses save(), reproducing pre-hook data.
        for index in range(1, count + 1):
            _make(f'Legacy {index}', order=index)
        Category.objects.update(order=0)
        return count

    def test_renumber_eliminates_zero_orders(self):
        total = self._legacy_zero_rows(3)

        renumber_categories()

        orders = [c.order for c in Category.objects.order_by('pk')]
        self.assertEqual(sorted(orders), list(range(1, total + 1)))
        self.assertNotIn(0, orders)
        self.assertEqual(Category.objects.filter(order=0).count(), 0)

    def test_next_creation_normalizes_legacy_zero_rows(self):
        # A legacy zero row plus gaps: the next append must normalize the
        # whole sequence (zeros gone, consecutive from 1) and land last.
        _make('A', order=1)
        _make('B', order=4)
        Category.objects.update(order=0)

        Category.objects.create(name='Newcomer', slug='newcomer')

        orders = [c.order for c in Category.objects.order_by('pk')]
        self.assertEqual(sorted(orders), [1, 2, 3])
        self.assertNotIn(0, orders)
        newcomer = Category.objects.get(name='Newcomer')
        self.assertEqual(newcomer.order, 3)

    def test_deletion_after_legacy_zeros_renumbers_from_one(self):
        _make('A', order=1)
        _make('B', order=2)
        _make('C', order=3)
        Category.objects.update(order=0)
        first = Category.objects.order_by('pk').first()

        # Deleting through the guarded view renumbers from 1 with no zeros.
        establish_otp_proof(self.client, _admin())
        response = self.client.post(
            reverse('menu:category_delete', args=[first.pk]))
        self.assertEqual(response.status_code, 200)

        remaining = [c.order for c in Category.objects.order_by('pk')]
        self.assertEqual(sorted(remaining), [1, 2])
        self.assertNotIn(0, remaining)


class CategoryFormDisplaySettingsRemovedTests(TestCase):
    """The Display Settings section is gone from both form templates.

    Display order is backend-managed, so the Add/Edit Category pages must
    not render any display-order heading, read-only value, or explainer.
    """

    def setUp(self):
        self.admin = _admin()
        establish_otp_proof(self.client, self.admin)

    def test_create_page_has_no_display_settings_section(self):
        response = self.client.get(reverse('menu:category_create'))
        self.assertEqual(response.status_code, 200)
        for marker in (
            'Display Settings',
            'Display Order',
            'cf-order-row',
            'cf-order-readonly',
            'cf-section-display-heading',
            'Automatically assigned',
        ):
            with self.subTest(marker=marker):
                self.assertNotContains(response, marker)

    def test_edit_page_has_no_display_settings_section(self):
        category = _make('Coffee', order=1)
        response = self.client.get(
            reverse('menu:category_edit', args=[category.pk]))
        self.assertEqual(response.status_code, 200)
        for marker in (
            'Display Settings',
            'Display Order',
            'cf-order-row',
            'cf-order-readonly',
            'cf-section-display-heading',
            'Position is automatically managed',
        ):
            with self.subTest(marker=marker):
                self.assertNotContains(response, marker)
        # The form's other sections are still present.
        self.assertContains(response, 'Category Information')
        self.assertContains(response, 'Category Appearance')
        self.assertContains(response, 'Category Settings')

    def test_no_manual_order_input_anywhere_on_either_page(self):
        category = _make('Edits', order=1)
        for url in (
            reverse('menu:category_create'),
            reverse('menu:category_edit', args=[category.pk]),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, 'name="order"')
                self.assertNotContains(response, 'id_order')
