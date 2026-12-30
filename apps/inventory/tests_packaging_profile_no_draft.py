"""Packaging Profile workflow without the obsolete Draft status.

Verifies that Packaging Profiles use only:
  pending  -> "Needs Approval"
  approved -> "Approved"
  retired  -> "Retired"

All fixtures are synthetic. No existing data is changed.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.otp_test_support import establish_otp_proof, unique_email
from apps.inventory.models import (
    InventoryItem,
    PackagingProfile,
    PackagingProfileItem,
    ProductPackagingRule,
)
from apps.inventory.services import (
    PackagingConfigError,
    approve_packaging_profile,
    create_packaging_profile_revision,
    next_packaging_profile_revision,
)
from apps.menu.models import Category, Product

User = get_user_model()
_PASSWORD = 'no-draft-test-pass'
_counter = 0


def _uid():
    global _counter
    _counter += 1
    return str(_counter)


def _user(role='cashier'):
    return User.objects.create_user(
        username=f'nodraft_{role}_{_uid()}', password=_PASSWORD, role=role,
        email=unique_email(),
    )


def _packaging_item():
    return InventoryItem.objects.create(
        name=f'NoDraftPkg_{_uid()}',
        item_type=InventoryItem.ITEM_TYPE_PACKAGING,
        base_unit=InventoryItem.BASE_UNIT_PCS,
        on_hand_quantity=Decimal('500.000'),
    )


def _profile(name=None, revision=1, status=PackagingProfile.STATUS_PENDING):
    return PackagingProfile.objects.create(
        name=name or f'NoDraftProfile_{_uid()}',
        revision=revision,
        status=status,
        approved_at=(
            timezone.now()
            if status == PackagingProfile.STATUS_APPROVED else None
        ),
    )


def _product():
    name = f'NoDraftProd_{_uid()}'
    category = Category.objects.create(name=name, slug=name.lower())
    return Product.objects.create(
        category=category,
        name=name,
        price=Decimal('50.00'),
        has_sizes=False,
        stock_quantity=0,
    )


def _profile_formset(pkg):
    return {
        'items-TOTAL_FORMS': '1',
        'items-INITIAL_FORMS': '0',
        'items-MIN_NUM_FORMS': '0',
        'items-MAX_NUM_FORMS': '1000',
        'items-0-inventory_item': str(pkg.pk),
        'items-0-quantity': '1.000',
    }


class PackagingProfileStatusTests(TestCase):

    def test_status_choices_are_pending_approved_retired_only(self):
        self.assertEqual(
            PackagingProfile.STATUS_CHOICES,
            [
                ('pending', 'Needs Approval'),
                ('approved', 'Approved'),
                ('retired', 'Retired'),
            ],
        )
        self.assertFalse(hasattr(PackagingProfile, 'STATUS_DRAFT'))

    def test_default_status_is_pending(self):
        profile = PackagingProfile.objects.create(
            name=f'DefaultPending_{_uid()}', revision=1,
        )
        self.assertEqual(profile.status, PackagingProfile.STATUS_PENDING)
        self.assertEqual(profile.get_status_display(), 'Needs Approval')

    def test_db_rejects_draft_status(self):
        with self.assertRaises(Exception):
            with transaction.atomic():
                PackagingProfile.objects.create(
                    name=f'RejectedDraft_{_uid()}',
                    revision=1,
                    status='draft',
                )

    def test_list_status_filter_has_no_draft_option(self):
        establish_otp_proof(self.client, _user('admin'))
        response = self.client.get(
            reverse('inventory:packaging_profile_list')
        )
        body = response.content.decode()
        self.assertNotIn('value="draft"', body)
        self.assertIn('value="pending"', body)
        self.assertIn('Needs Approval', body)

    def test_list_filter_ignores_draft_parameter(self):
        establish_otp_proof(self.client, _user('admin'))
        response = self.client.get(
            reverse('inventory:packaging_profile_list'), {'status': 'draft'}
        )
        self.assertEqual(response.context['status_filter'], '')


class PackagingProfileWorkflowTests(TestCase):

    def setUp(self):
        self.owner = _user('admin')
        self.cashier = _user('cashier')
        self.pkg = _packaging_item()

    def test_cashier_submission_is_pending(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.post(
            reverse('inventory:packaging_profile_create'),
            {'name': f'CashierPending_{_uid()}', **_profile_formset(self.pkg)},
        )
        self.assertEqual(response.status_code, 302)
        profile = PackagingProfile.objects.latest('pk')
        self.assertEqual(profile.status, PackagingProfile.STATUS_PENDING)
        self.assertEqual(profile.get_status_display(), 'Needs Approval')

    def test_owner_approval_transitions_pending_to_approved(self):
        profile = _profile(status=PackagingProfile.STATUS_PENDING)
        PackagingProfileItem.objects.create(
            profile=profile, inventory_item=self.pkg,
            quantity=Decimal('1.000'),
        )
        result = approve_packaging_profile(
            profile.pk, self.owner, 'Approved in test',
        )
        result.refresh_from_db()
        self.assertEqual(result.status, PackagingProfile.STATUS_APPROVED)

    def test_revision_defaults_to_pending_not_draft(self):
        profile = _profile(
            name=f'RevDefault_{_uid()}', revision=1,
            status=PackagingProfile.STATUS_APPROVED,
        )
        revision = create_packaging_profile_revision(profile.pk)
        self.assertEqual(revision.status, PackagingProfile.STATUS_PENDING)
        self.assertEqual(revision.revision, 2)

    def test_revision_numbering_uses_all_statuses(self):
        name = f'RevNumbers_{_uid()}'
        _profile(name=name, revision=1, status=PackagingProfile.STATUS_RETIRED)
        _profile(name=name, revision=2, status=PackagingProfile.STATUS_APPROVED)
        _profile(name=name, revision=3, status=PackagingProfile.STATUS_PENDING)
        self.assertEqual(next_packaging_profile_revision(name), 4)

    def test_approved_profile_is_selectable_for_packaging_rule(self):
        approved = _profile(status=PackagingProfile.STATUS_APPROVED)
        pending = _profile(status=PackagingProfile.STATUS_PENDING)
        retired = _profile(status=PackagingProfile.STATUS_RETIRED)
        establish_otp_proof(self.client, self.owner)
        response = self.client.get(
            reverse('inventory:packaging_rule_create')
        )
        form = response.context['form']
        choices = dict(form.fields['profile_id'].widget.choices)
        self.assertIn(approved.pk, choices)
        self.assertNotIn(pending.pk, choices)
        self.assertNotIn(retired.pk, choices)

    def test_rule_creation_accepts_approved_profile(self):
        product = _product()
        approved = _profile(status=PackagingProfile.STATUS_APPROVED)
        establish_otp_proof(self.client, self.owner)
        response = self.client.post(
            reverse('inventory:packaging_rule_create'),
            {
                'product_id': product.pk,
                'size': 'none',
                'order_type': 'takeout',
                'use_packaging_profile': 'on',
                'profile_id': approved.pk,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            ProductPackagingRule.objects.filter(
                product=product, profile=approved,
            ).exists()
        )

    def test_rule_creation_rejects_non_approved_profiles(self):
        for status in (
            PackagingProfile.STATUS_PENDING,
            PackagingProfile.STATUS_RETIRED,
        ):
            with self.subTest(status=status):
                product = _product()
                profile = _profile(status=status)
                establish_otp_proof(self.client, self.owner)
                response = self.client.post(
                    reverse('inventory:packaging_rule_create'),
                    {
                        'product_id': product.pk,
                        'size': 'none',
                        'order_type': 'takeout',
                        'use_packaging_profile': 'on',
                        'profile_id': profile.pk,
                    },
                )
                self.assertIn(response.status_code, (200, 302))
                self.assertFalse(
                    ProductPackagingRule.objects.filter(
                        product=product, profile=profile,
                    ).exists()
                )

    def test_previous_revisions_and_pending_revision_still_display(self):
        name = f'History_{_uid()}'
        retired = _profile(
            name=name, revision=1, status=PackagingProfile.STATUS_RETIRED,
        )
        current = _profile(
            name=name, revision=2, status=PackagingProfile.STATUS_APPROVED,
        )
        pending = _profile(
            name=name, revision=3, status=PackagingProfile.STATUS_PENDING,
        )
        establish_otp_proof(self.client, self.owner)
        response = self.client.get(
            reverse('inventory:packaging_profile_detail', args=[current.pk])
        )
        self.assertEqual(
            [p.pk for p in response.context['retired_revisions']],
            [retired.pk],
        )
        self.assertEqual(
            [p.pk for p in response.context['pending_revisions']],
            [pending.pk],
        )
        body = response.content.decode()
        self.assertIn('Previous Revisions', body)
        self.assertIn('Other Open Revisions', body)
        self.assertIn('Needs Approval', body)
        self.assertNotIn('>Draft</span>', body)

    def test_retired_profile_is_not_revised_and_existing_relations_remain(self):
        approved = _profile(status=PackagingProfile.STATUS_APPROVED)
        retired = _profile(status=PackagingProfile.STATUS_RETIRED)
        PackagingProfileItem.objects.create(
            profile=approved, inventory_item=self.pkg,
            quantity=Decimal('2.000'),
        )
        PackagingProfileItem.objects.create(
            profile=retired, inventory_item=self.pkg,
            quantity=Decimal('1.000'),
        )
        with self.assertRaises(PackagingConfigError):
            create_packaging_profile_revision(retired.pk)
        self.assertTrue(
            PackagingProfileItem.objects.filter(profile=approved).exists()
        )
        self.assertTrue(
            PackagingProfileItem.objects.filter(profile=retired).exists()
        )
        self.assertEqual(
            PackagingProfile.objects.filter(pk=retired.pk).count(), 1,
        )
