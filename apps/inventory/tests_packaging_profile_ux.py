"""
tests_packaging_profile_ux.py
=============================
Tests for the two Packaging Profile creation UX improvements:

  1. Automatic revision numbers based on the profile name.
  2. Searchable packaging inventory item dropdown (reusing searchable-select).

All fixtures are synthetic. No existing profile or inventory data is changed.
"""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.inventory.forms import PackagingProfileForm
from apps.inventory.models import (
    InventoryItem,
    PackagingProfile,
    PackagingProfileItem,
)
from apps.inventory.services import next_packaging_profile_revision

User = get_user_model()
_PASSWORD = 'test-ppux-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='admin'):
    return User.objects.create_user(
        username=f'ppux_{_uid()}', password=_PASSWORD, role=role,
        email=unique_email(),
    )


def _packaging(name=None, is_active=True):
    return InventoryItem.objects.create(
        name=name or f'PPUxPkg_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_PACKAGING,
        base_unit=InventoryItem.BASE_UNIT_PCS,
        on_hand_quantity=Decimal('500.000'),
        is_active=is_active,
    )


def _profile(name, revision, status=PackagingProfile.STATUS_PENDING):
    return PackagingProfile.objects.create(
        name=name, revision=revision, status=status,
    )


def _formset(rows, initial=0, prefix='items'):
    data = {
        f'{prefix}-TOTAL_FORMS':   str(len(rows)),
        f'{prefix}-INITIAL_FORMS': str(initial),
        f'{prefix}-MIN_NUM_FORMS': '0',
        f'{prefix}-MAX_NUM_FORMS': '1000',
    }
    for index, row in enumerate(rows):
        if row.get('id'):
            data[f'{prefix}-{index}-id'] = str(row['id'])
        data[f'{prefix}-{index}-inventory_item'] = str(row['inventory_item'])
        data[f'{prefix}-{index}-quantity'] = str(row['quantity'])
        if row.get('DELETE'):
            data[f'{prefix}-{index}-DELETE'] = 'on'
    return data


def _create_payload(name, pkg, revision=None):
    data = {'name': name}
    if revision is not None:
        data['revision'] = str(revision)
    data.update(_formset([{'inventory_item': pkg.pk, 'quantity': '1.000'}]))
    return data


class PackagingProfileAutoRevisionTests(TestCase):

    def setUp(self):
        self.owner = _user('admin')
        self.cashier = _user('cashier')
        self.pkg = _packaging()

    def test_first_revision_of_new_name_is_one(self):
        establish_otp_proof(self.client, self.owner)
        name = f'New Auto Profile {_uid()}'
        response = self.client.post(
            reverse('inventory:packaging_profile_create'),
            _create_payload(name, self.pkg),
        )
        profile = PackagingProfile.objects.get(name=name)
        self.assertRedirects(
            response,
            reverse('inventory:packaging_profile_detail', args=[profile.pk]),
        )
        self.assertEqual(profile.revision, 1)

    def test_next_revision_uses_next_available_number(self):
        name = f'Existing Sequence {_uid()}'
        _profile(name, 1)
        _profile(name, 2, status=PackagingProfile.STATUS_PENDING)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_profile_create'),
            _create_payload(name, self.pkg, revision=1),
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            PackagingProfile.objects.filter(name=name, revision=3).exists()
        )

    def test_different_profile_names_have_independent_sequences(self):
        name_a = f'Auto Name A {_uid()}'
        name_b = f'Auto Name B {_uid()}'
        name_c = f'Auto Name C {_uid()}'
        _profile(name_a, 1)
        _profile(name_a, 2)
        _profile(name_b, 1)
        establish_otp_proof(self.client, self.cashier)
        url = reverse('inventory:packaging_profile_create')

        self.client.post(url, _create_payload(name_a, self.pkg))
        self.client.post(url, _create_payload(name_b, self.pkg))
        self.client.post(url, _create_payload(name_c, self.pkg))

        self.assertTrue(PackagingProfile.objects.filter(name=name_a, revision=3).exists())
        self.assertTrue(PackagingProfile.objects.filter(name=name_b, revision=2).exists())
        self.assertTrue(PackagingProfile.objects.filter(name=name_c, revision=1).exists())

    def test_retired_revision_is_not_reused(self):
        name = f'Retired Sequence {_uid()}'
        _profile(name, 1, status=PackagingProfile.STATUS_RETIRED)
        _profile(name, 2, status=PackagingProfile.STATUS_RETIRED)
        self.assertEqual(next_packaging_profile_revision(name), 3)
        establish_otp_proof(self.client, self.cashier)
        self.client.post(
            reverse('inventory:packaging_profile_create'),
            _create_payload(name, self.pkg),
        )
        self.assertTrue(
            PackagingProfile.objects.filter(name=name, revision=3).exists()
        )
        self.assertFalse(
            PackagingProfile.objects.filter(name=name, revision__gt=3).exists()
        )

    def test_changing_profile_name_recalculates_revision(self):
        old_name = f'Old Draft Name {_uid()}'
        new_name = f'New Name Sequence {_uid()}'
        draft = _profile(old_name, 1)
        line = PackagingProfileItem.objects.create(
            profile=draft, inventory_item=self.pkg, quantity=Decimal('1.000'),
        )
        _profile(new_name, 1)
        _profile(new_name, 2)

        establish_otp_proof(self.client, self.owner)
        data = {'name': new_name}
        data.update(_formset(
            [{'id': line.pk, 'inventory_item': self.pkg.pk, 'quantity': '1.000'}],
            initial=1,
        ))
        response = self.client.post(
            reverse('inventory:packaging_profile_edit', args=[draft.pk]), data,
        )
        self.assertRedirects(
            response,
            reverse('inventory:packaging_profile_detail', args=[draft.pk]),
        )
        draft.refresh_from_db()
        self.assertEqual(draft.name, new_name)
        self.assertEqual(draft.revision, 3)

    def test_changing_name_back_keeps_same_name_revision(self):
        name = f'Same Name Draft {_uid()}'
        profile = _profile(name, 4)
        form = PackagingProfileForm(data={'name': name}, instance=profile)
        form.is_valid()
        saved = form.save(commit=False)
        self.assertEqual(saved.revision, 4)

    def test_backend_ignores_posted_revision_and_prevents_duplicates(self):
        establish_otp_proof(self.client, self.cashier)
        name = f'Tampered Revision {_uid()}'
        _profile(name, 1)
        response = self.client.post(
            reverse('inventory:packaging_profile_create'),
            _create_payload(name, self.pkg, revision=1),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            PackagingProfile.objects.filter(name=name, revision=1).count(), 1,
        )
        self.assertTrue(
            PackagingProfile.objects.filter(name=name, revision=2).exists()
        )

    def test_db_unique_constraint_rejects_duplicate_revision(self):
        name = f'DB Duplicate {_uid()}'
        _profile(name, 1)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                _profile(name, 1)

    def test_repeated_stale_submissions_do_not_create_duplicates(self):
        name = f'Stale Submit {_uid()}'
        establish_otp_proof(self.client, self.cashier)
        url = reverse('inventory:packaging_profile_create')
        # Both requests post the same stale revision; the server recalculates.
        self.client.post(url, _create_payload(name, self.pkg, revision=1))
        self.client.post(url, _create_payload(name, self.pkg, revision=1))
        revisions = list(
            PackagingProfile.objects.filter(name=name)
            .order_by('revision')
            .values_list('revision', flat=True)
        )
        self.assertEqual(revisions, [1, 2])

    def test_revision_field_absent_from_create_form(self):
        establish_otp_proof(self.client, self.owner)
        response = self.client.get(reverse('inventory:packaging_profile_create'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Revision Number')
        self.assertNotContains(response, 'id="id_revision"')
        self.assertNotContains(response, 'name="revision"')
        self.assertNotContains(response, 'pp-revision-data')
        self.assertEqual(list(response.context['form'].fields), ['name'])

    def test_revision_field_absent_from_edit_form(self):
        profile = _profile(f'No Revision Field {_uid()}', 1)
        establish_otp_proof(self.client, self.owner)
        response = self.client.get(
            reverse('inventory:packaging_profile_edit', args=[profile.pk]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Revision Number')
        self.assertNotContains(response, 'id="id_revision"')

    def test_retired_profiles_hidden_from_default_list(self):
        active = _profile(f'Visible List {_uid()}', 1)
        retired = _profile(
            f'Retired List {_uid()}', 1,
            status=PackagingProfile.STATUS_RETIRED,
        )
        establish_otp_proof(self.client, self.owner)
        response = self.client.get(reverse('inventory:packaging_profile_list'))
        listed = list(response.context['profiles'])
        self.assertIn(active, listed)
        self.assertNotIn(retired, listed)
        self.assertNotContains(response, retired.name)

    def test_retired_profiles_shown_with_status_filter(self):
        active = _profile(f'Visible Filter {_uid()}', 1)
        retired = _profile(
            f'Retired Filter {_uid()}', 1,
            status=PackagingProfile.STATUS_RETIRED,
        )
        establish_otp_proof(self.client, self.owner)
        response = self.client.get(
            reverse('inventory:packaging_profile_list'), {'status': 'retired'},
        )
        listed = list(response.context['profiles'])
        self.assertIn(retired, listed)
        self.assertNotIn(active, listed)
        self.assertEqual(response.context['status_filter'], 'retired')

    def test_retired_profile_sequence_starts_after_retired_revisions(self):
        name = f'Soda Drink Set {_uid()}'
        _profile(name, 1, status=PackagingProfile.STATUS_RETIRED)
        _profile(name, 2, status=PackagingProfile.STATUS_RETIRED)
        self.assertEqual(next_packaging_profile_revision(name), 3)
        self.assertEqual(next_packaging_profile_revision(name.upper()), 3)
        establish_otp_proof(self.client, self.cashier)
        self.client.post(
            reverse('inventory:packaging_profile_create'),
            _create_payload(name, self.pkg),
        )
        self.assertTrue(
            PackagingProfile.objects.filter(name=name, revision=3).exists()
        )


class PackagingProfileSearchableItemTests(TestCase):

    def setUp(self):
        self.owner = _user('admin')
        establish_otp_proof(self.client, self.owner)
        self.pkg = _packaging(name=f'Searchable Cup {_uid()}')

    def test_item_dropdown_uses_existing_searchable_select(self):
        response = self.client.get(reverse('inventory:packaging_profile_create'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'css/searchable-select.css')
        self.assertContains(response, 'js/searchable-select.js')
        self.assertContains(response, 'data-searchable-select="packaging-item"')
        self.assertContains(response, 'data-noun="packaging items"')
        self.assertContains(response, 'data-placeholder="Search packaging items…"')
        self.assertContains(response, f'data-name="{self.pkg.name}"')

    def test_selecting_item_saves_correct_inventory_item_id(self):
        name = f'Searchable Select Save {_uid()}'
        response = self.client.post(
            reverse('inventory:packaging_profile_create'),
            _create_payload(name, self.pkg),
        )
        profile = PackagingProfile.objects.get(name=name)
        self.assertRedirects(
            response,
            reverse('inventory:packaging_profile_detail', args=[profile.pk]),
        )
        line = profile.items.get()
        self.assertEqual(line.inventory_item_id, self.pkg.pk)
        self.assertEqual(line.quantity, Decimal('1.000'))

    def test_template_has_add_remove_and_dynamic_searchable_hooks(self):
        response = self.client.get(reverse('inventory:packaging_profile_create'))
        self.assertContains(response, 'id="pp-empty-row"')
        self.assertContains(response, 'id="pp-add-row"')
        self.assertContains(response, 'pp-remove')
        self.assertContains(response, 'window.SearchableSelect.init(select)')
        self.assertContains(response, 'window.SearchableSelect.destroy(select)')

    def test_duplicate_item_and_quantity_validation_still_work(self):
        name = f'Duplicate Searchable {_uid()}'
        data = {'name': name}
        data.update(_formset([
            {'inventory_item': self.pkg.pk, 'quantity': '1.000'},
            {'inventory_item': self.pkg.pk, 'quantity': '2.000'},
        ]))
        response = self.client.post(
            reverse('inventory:packaging_profile_create'), data,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'appears more than once')
        self.assertFalse(PackagingProfile.objects.filter(name=name).exists())

        data = {'name': name}
        data.update(_formset([
            {'inventory_item': self.pkg.pk, 'quantity': '0'},
        ]))
        response = self.client.post(
            reverse('inventory:packaging_profile_create'), data,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Quantity must be greater than zero.')
        self.assertFalse(PackagingProfile.objects.filter(name=name).exists())

    def test_edit_add_and_remove_item_rows_still_work(self):
        name = f'Editable Searchable {_uid()}'
        profile = _profile(name, 1)
        keep = _packaging()
        drop = _packaging()
        add = _packaging()
        keep_line = PackagingProfileItem.objects.create(
            profile=profile, inventory_item=keep, quantity=Decimal('1.000'),
        )
        drop_line = PackagingProfileItem.objects.create(
            profile=profile, inventory_item=drop, quantity=Decimal('1.000'),
        )
        data = {'name': name}
        data.update(_formset(
            [
                {'id': keep_line.pk, 'inventory_item': keep.pk, 'quantity': '3.000'},
                {'id': drop_line.pk, 'inventory_item': drop.pk,
                 'quantity': '1.000', 'DELETE': True},
                {'inventory_item': add.pk, 'quantity': '2.000'},
            ],
            initial=2,
        ))
        response = self.client.post(
            reverse('inventory:packaging_profile_edit', args=[profile.pk]), data,
        )
        self.assertRedirects(
            response,
            reverse('inventory:packaging_profile_detail', args=[profile.pk]),
        )
        items = PackagingProfileItem.objects.filter(profile=profile)
        self.assertEqual(items.count(), 2)
        self.assertEqual(items.get(inventory_item=keep).quantity, Decimal('3.000'))
        self.assertEqual(items.get(inventory_item=add).quantity, Decimal('2.000'))
        self.assertFalse(items.filter(inventory_item=drop).exists())


class PackagingProfileDetailHistoryTests(TestCase):
    """Detail history and approval display match the Recipe detail page."""

    def setUp(self):
        self.owner = _user('admin')
        self.cashier = _user('cashier')
        self.kitchen = _user('kitchen_staff')
        self.name = f'History Profile {_uid()}'
        self.pkg = _packaging()

    def _profile(self, revision, status, approved_by=None, approved_at=None,
                 note='', name=None):
        return PackagingProfile.objects.create(
            name=name or self.name,
            revision=revision,
            status=status,
            approved_by=approved_by,
            approved_at=approved_at,
            approval_note=note,
        )

    def test_retired_siblings_are_listed_in_previous_revisions(self):
        first_at = timezone.now() - timedelta(days=2)
        second_at = timezone.now() - timedelta(days=1)
        retired1 = self._profile(
            1, PackagingProfile.STATUS_RETIRED,
            approved_by=self.owner, approved_at=first_at,
        )
        retired2 = self._profile(
            2, PackagingProfile.STATUS_RETIRED,
            approved_by=self.owner, approved_at=second_at,
        )
        current = self._profile(
            3, PackagingProfile.STATUS_APPROVED,
            approved_by=self.owner, approved_at=timezone.now(),
        )
        self._profile(
            1, PackagingProfile.STATUS_RETIRED,
            approved_by=self.owner, approved_at=first_at,
            name=f'Other Profile {_uid()}',
        )
        establish_otp_proof(self.client, self.cashier)

        response = self.client.get(
            reverse('inventory:packaging_profile_detail', args=[current.pk]),
        )
        self.assertEqual(response.status_code, 200)
        retired = list(response.context['retired_revisions'])
        self.assertEqual([p.pk for p in retired], [retired2.pk, retired1.pk])
        self.assertNotIn(current.pk, [p.pk for p in retired])
        html = response.content.decode()
        self.assertIn('Previous Revisions', html)
        self.assertIn('<details', html)
        self.assertIn('(2)', html)
        for retired_profile in (retired1, retired2):
            self.assertIn(
                reverse(
                    'inventory:packaging_profile_detail',
                    args=[retired_profile.pk],
                ),
                html,
            )
            self.assertIn(str(retired_profile.revision), html)
        self.assertIn('Retired', html)
        self.assertIn(self.owner.username, html)
        expected_date = timezone.localtime(first_at).strftime('%b %d, %Y')
        self.assertIn(expected_date, html)

    def test_previous_revisions_absent_when_no_history(self):
        current = self._profile(
            1, PackagingProfile.STATUS_APPROVED,
            approved_by=self.owner, approved_at=timezone.now(),
        )
        establish_otp_proof(self.client, self.owner)

        response = self.client.get(
            reverse('inventory:packaging_profile_detail', args=[current.pk]),
        )
        self.assertEqual(list(response.context['retired_revisions']), [])
        self.assertEqual(list(response.context['pending_revisions']), [])
        self.assertNotContains(response, 'Previous Revisions')
        self.assertNotContains(response, 'Other Open Revisions')

    def test_pending_sibling_appears_as_open_revision(self):
        current = self._profile(
            1, PackagingProfile.STATUS_APPROVED,
            approved_by=self.owner, approved_at=timezone.now(),
        )
        pending = self._profile(
            2, PackagingProfile.STATUS_PENDING, name=self.name.upper(),
        )
        establish_otp_proof(self.client, self.owner)

        response = self.client.get(
            reverse('inventory:packaging_profile_detail', args=[current.pk]),
        )
        self.assertEqual(
            [p.pk for p in response.context['pending_revisions']],
            [pending.pk],
        )
        self.assertContains(response, 'Other Open Revisions')

    def test_view_link_opens_historical_revision(self):
        retired = self._profile(
            1, PackagingProfile.STATUS_RETIRED,
            approved_by=self.owner, approved_at=timezone.now(),
        )
        current = self._profile(
            2, PackagingProfile.STATUS_APPROVED,
            approved_by=self.owner, approved_at=timezone.now(),
        )
        establish_otp_proof(self.client, self.owner)

        response = self.client.get(
            reverse('inventory:packaging_profile_detail', args=[retired.pk]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Retired')
        self.assertContains(
            response, f'Rev {retired.revision}',
        )
        self.assertNotContains(
            response,
            reverse('inventory:packaging_profile_detail', args=[current.pk])
            + '"',
        )

    def test_approval_note_is_not_displayed(self):
        approved_at = timezone.now()
        profile = self._profile(
            1, PackagingProfile.STATUS_APPROVED,
            approved_by=self.owner, approved_at=approved_at,
            note='Historical note that must stay hidden',
        )
        establish_otp_proof(self.client, self.owner)

        response = self.client.get(
            reverse('inventory:packaging_profile_detail', args=[profile.pk]),
        )
        html = response.content.decode()
        self.assertNotIn('Approval note', html)
        self.assertNotIn('Approval Note', html)
        self.assertNotIn('Historical note that must stay hidden', html)
        self.assertIn('Approved by', html)
        self.assertIn('Approved at', html)
        self.assertIn(self.owner.username, html)
        self.assertIn(
            timezone.localtime(approved_at).strftime('%b %d, %Y'), html,
        )
        # Stored metadata is not changed by hiding it on the page.
        profile.refresh_from_db()
        self.assertEqual(
            profile.approval_note, 'Historical note that must stay hidden',
        )

    def test_retired_detail_has_no_edit_or_approve_actions(self):
        retired = self._profile(
            1, PackagingProfile.STATUS_RETIRED,
            approved_by=self.owner, approved_at=timezone.now(),
        )
        establish_otp_proof(self.client, self.owner)

        response = self.client.get(
            reverse('inventory:packaging_profile_detail', args=[retired.pk]),
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(
            response,
            reverse('inventory:packaging_profile_edit', args=[retired.pk]),
        )
        self.assertNotContains(
            response,
            reverse('inventory:packaging_profile_approve', args=[retired.pk]),
        )

    def test_kitchen_staff_cannot_open_packaging_profile_detail(self):
        profile = self._profile(1, PackagingProfile.STATUS_PENDING)
        establish_otp_proof(self.client, self.kitchen)
        response = self.client.get(
            reverse('inventory:packaging_profile_detail', args=[profile.pk]),
        )
        self.assertEqual(response.status_code, 302)


class PackagingProfileRevisionDirectFormTests(TestCase):
    """New Revision opens the editable form directly, like Recipe Management."""

    def setUp(self):
        self.owner = _user('admin')
        self.cashier = _user('cashier')
        self.kitchen = _user('kitchen_staff')
        self.name = f'DirectRev Profile {_uid()}'
        self.pkg = _packaging()
        self.pkg2 = _packaging()
        self.pkg3 = _packaging()
        self.profile = PackagingProfile.objects.create(
            name=self.name,
            revision=1,
            status=PackagingProfile.STATUS_APPROVED,
            approved_by=self.owner,
            approved_at=timezone.now(),
            approval_note='',
        )
        PackagingProfileItem.objects.create(
            profile=self.profile, inventory_item=self.pkg,
            quantity=Decimal('1.500'),
        )
        PackagingProfileItem.objects.create(
            profile=self.profile, inventory_item=self.pkg2,
            quantity=Decimal('2.000'),
        )

    def _url(self):
        return reverse(
            'inventory:packaging_profile_revision_create',
            args=[self.profile.pk],
        )

    def test_get_opens_revision_form_not_confirmation_page(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(
            response, 'inventory/packaging_profile_revision_form.html',
        )
        self.assertTemplateNotUsed(
            response, 'inventory/packaging_profile_revision_confirm.html',
        )
        self.assertContains(response, 'New Revision')
        self.assertContains(response, self.name)
        # The old confirmation page is gone.
        self.assertNotContains(response, 'Create revision for approval')
        self.assertNotContains(response, 'Create and approve revision')
        # The form has packaging item rows and the searchable dropdown hook.
        self.assertContains(response, 'data-searchable-select="packaging-item"')
        self.assertContains(response, 'items-TOTAL_FORMS')

    def test_get_prefills_items_and_quantities_without_creating_record(self):
        establish_otp_proof(self.client, self.cashier)
        before_profiles = PackagingProfile.objects.count()
        before_items = PackagingProfileItem.objects.count()

        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 200)
        formset = response.context['formset']
        self.assertEqual(len(formset.forms), 3)
        self.assertEqual(
            [form.initial for form in formset.forms[:2]],
            [
                {'inventory_item': self.pkg.pk, 'quantity': Decimal('1.500')},
                {'inventory_item': self.pkg2.pk, 'quantity': Decimal('2.000')},
            ],
        )
        self.assertEqual(formset.forms[0]['inventory_item'].value(), self.pkg.pk)
        self.assertEqual(formset.forms[1]['inventory_item'].value(), self.pkg2.pk)
        self.assertEqual(formset.forms[0]['quantity'].value(), Decimal('1.500'))
        self.assertEqual(formset.forms[1]['quantity'].value(), Decimal('2.000'))
        self.assertEqual(formset.extra, 3)

        # Opening the form creates nothing.
        self.assertEqual(PackagingProfile.objects.count(), before_profiles)
        self.assertEqual(PackagingProfileItem.objects.count(), before_items)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.status, PackagingProfile.STATUS_APPROVED)

    def test_cashier_form_submit_creates_pending_revision_with_edited_rows(self):
        establish_otp_proof(self.client, self.cashier)
        data = _formset([
            {'inventory_item': self.pkg.pk, 'quantity': '3.000'},
            {'inventory_item': self.pkg3.pk, 'quantity': '0.500'},
        ])
        response = self.client.post(self._url(), data)

        new = PackagingProfile.objects.get(name=self.name, revision=2)
        self.assertRedirects(
            response,
            reverse('inventory:packaging_profile_detail', args=[new.pk]),
        )
        self.assertEqual(new.status, PackagingProfile.STATUS_PENDING)
        self.assertEqual(new.items.count(), 2)
        self.assertEqual(
            new.items.get(inventory_item=self.pkg).quantity,
            Decimal('3.000'),
        )
        self.assertEqual(
            new.items.get(inventory_item=self.pkg3).quantity,
            Decimal('0.500'),
        )
        self.assertFalse(new.items.filter(inventory_item=self.pkg2).exists())

        # The approved revision stays active and unchanged until approval.
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.status, PackagingProfile.STATUS_APPROVED)
        self.assertEqual(self.profile.items.count(), 2)
        self.assertEqual(
            self.profile.items.get(inventory_item=self.pkg).quantity,
            Decimal('1.500'),
        )

    def test_owner_form_submit_creates_approved_revision_and_retires_old(self):
        establish_otp_proof(self.client, self.owner)
        data = _formset([
            {'inventory_item': self.pkg.pk, 'quantity': '4.000'},
        ])
        response = self.client.post(self._url(), data)

        new = PackagingProfile.objects.get(name=self.name, revision=2)
        self.assertRedirects(
            response,
            reverse('inventory:packaging_profile_detail', args=[new.pk]),
        )
        self.assertEqual(new.status, PackagingProfile.STATUS_APPROVED)
        self.assertEqual(
            new.items.get(inventory_item=self.pkg).quantity,
            Decimal('4.000'),
        )
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.status, PackagingProfile.STATUS_RETIRED)

    def test_empty_form_submit_is_rejected(self):
        establish_otp_proof(self.client, self.cashier)
        before = PackagingProfile.objects.count()
        data = _formset([])
        response = self.client.post(self._url(), data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(PackagingProfile.objects.count(), before)
        self.assertFalse(
            PackagingProfile.objects.filter(name=self.name, revision=2).exists(),
        )

    def test_kitchen_cannot_open_or_submit_revision_form(self):
        establish_otp_proof(self.client, self.kitchen)
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 302)
        response = self.client.post(self._url(), _formset([
            {'inventory_item': self.pkg.pk, 'quantity': '1.000'},
        ]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            PackagingProfile.objects.filter(name=self.name, revision=2).exists(),
        )
