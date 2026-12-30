"""Phase 6 Step 3 tests: customer self-service account closure.

Covers authorization (anonymous/staff/superuser rejection), the GET/POST
behaviour of ``customers:close_account`` (password confirmation, soft
deactivation via ``CustomUser.deactivate()``, logout, success message on the
login page), data retention across closure (orders, addresses, conversation,
messages, audit rows), audit logging of ``account.deactivate``, and the
surrounding authentication regressions (login/reset for a closed account,
registration duplicate handling, staff/MFA protections staying intact).
"""
import uuid

from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from apps.accounts.otp_test_support import establish_otp_proof
from apps.audit.models import AuditLog
from apps.audit.views import ACTION_CATEGORIES, ACTION_TO_CATEGORY
from apps.customers.models import CustomerAddress
from apps.messaging.models import Conversation, Message
from apps.orders.models import Order

from .forms import CustomerCloseAccountForm
from apps.accounts.otp_test_support import patched_email_transport

CustomUser = get_user_model()
PASSWORD = 'phase6-closure-test-pass-1'
CLOSE_URL_NAME = 'customers:close_account'


def _uid():
    return uuid.uuid4().hex[:8]


def _customer(username=None, *, email=None):
    username = username or f'p6close_{_uid()}'
    return CustomUser.objects.create_user(
        username=username, password=PASSWORD, role='customer',
        email=email or f'{username}@example.com',
        first_name='Closure', last_name='Tester',
    )


def _staff(role, *, superuser=False):
    username = f'p6close_{role}_{_uid()}'
    if superuser:
        return CustomUser.objects.create_superuser(
            username=username, password=PASSWORD, role='admin',
            email=f'{username}@example.com',
        )
    return CustomUser.objects.create_user(
        username=username, password=PASSWORD, role=role,
        email=f'{username}@example.com',
    )


class CustomerAccountClosureTests(TestCase):
    """One view, one URL, full closure behaviour."""

    def setUp(self):
        self.customer = _customer()
        self.cashier = _staff('cashier')
        # Retention fixtures owned by the customer under test.
        self.address = CustomerAddress.objects.create(
            user=self.customer, label='home',
            recipient_name='Retention Person',
            mobile_number='09171234567',
            delivery_address='123 Sample Street', barangay='Sample Bgy',
            is_default=True,
        )
        self.order = Order.objects.create(
            customer=self.customer, customer_name='Retention Person',
            order_type='takeout', status='awaiting_payment',
            payment_method='cash',
        )
        self.conversation = Conversation.objects.create(
            customer=self.customer, last_message_at=timezone.now(),
        )
        self.customer_message = Message.objects.create(
            conversation=self.conversation, sender=self.customer,
            sender_role=Message.ROLE_CUSTOMER, body='customer seed',
        )
        self.staff_message = Message.objects.create(
            conversation=self.conversation, sender=self.cashier,
            sender_role=Message.ROLE_CASHIER, body='staff seed',
        )
        AuditLog.objects.all().delete()
        self.close_url = reverse(CLOSE_URL_NAME)

    # ── helpers ──────────────────────────────────────────────────────────────

    def _close_post(self, password=PASSWORD, *, follow=False):
        return self.client.post(
            self.close_url, {'current_password': password}, follow=follow,
        )

    def _reload_customer(self):
        return CustomUser.objects.get(pk=self.customer.pk)

    # ── authorization ────────────────────────────────────────────────────────

    def test_customer_get_returns_confirmation_page(self):
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(self.close_url)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('id_close_current_password', content)
        # Consequence copy required by the closure flow.
        self.assertIn('inactive', content)
        self.assertIn('no longer be able to log in', content)
        self.assertIn('retained', content)
        # GET must leave state untouched.
        self.assertTrue(self._reload_customer().is_active)
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_anonymous_get_and_post_are_rejected(self):
        get_response = self.client.get(self.close_url)
        self.assertEqual(get_response.status_code, 302)
        self.assertIn('/accounts/login/', get_response['Location'])
        post_response = self.client.post(
            self.close_url, {'current_password': PASSWORD},
        )
        self.assertEqual(post_response.status_code, 302)
        self.assertIn('/accounts/login/', post_response['Location'])
        self.assertTrue(self._reload_customer().is_active)
        self.assertEqual(AuditLog.objects.count(), 0)

    def _assert_staff_rejected(self, user):
        establish_otp_proof(self.client, user)
        get_response = self.client.get(self.close_url)
        self.assertIn(get_response.status_code, (302, 403))
        post_response = self.client.post(
            self.close_url, {'current_password': PASSWORD},
        )
        self.assertIn(post_response.status_code, (302, 403))
        self.client.logout()
        self.assertTrue(self._reload_customer().is_active)
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_cashier_get_and_post_are_rejected(self):
        self._assert_staff_rejected(self.cashier)

    def test_kitchen_get_and_post_are_rejected(self):
        self._assert_staff_rejected(_staff('kitchen_staff'))

    def test_admin_get_and_post_are_rejected(self):
        self._assert_staff_rejected(_staff('admin'))

    def test_superuser_get_and_post_are_rejected(self):
        self._assert_staff_rejected(_staff('admin', superuser=True))

    def test_inactive_customer_is_rejected(self):
        self.customer.deactivate()
        self.client.force_login(self.customer)
        # Django refuses to restore an inactive session, so the request is
        # treated as anonymous and sent to login.
        response = self.client.get(self.close_url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response['Location'])
        self.assertFalse(self._reload_customer().is_active)
        self.assertEqual(AuditLog.objects.count(), 0)

    # ── behaviour ─────────────────────────────────────────────────────────────

    def test_get_never_deactivates_the_account(self):
        establish_otp_proof(self.client, self.customer)
        self.client.get(self.close_url)
        fresh = self._reload_customer()
        self.assertTrue(fresh.is_active)
        self.assertIsNone(fresh.deactivated_at)
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_incorrect_password_leaves_account_active_without_audit(self):
        establish_otp_proof(self.client, self.customer)
        response = self._close_post(password='definitely-wrong')
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('Your current password is incorrect.', content)
        fresh = self._reload_customer()
        self.assertTrue(fresh.is_active)
        self.assertIsNone(fresh.deactivated_at)
        self.assertEqual(AuditLog.objects.count(), 0)
        # The session must remain authenticated for retry.
        self.assertTrue(int(self.client.session.get('_auth_user_id', 0)))

    def test_correct_password_deactivates_and_populates_deactivated_at(self):
        establish_otp_proof(self.client, self.customer)
        with self.captureOnCommitCallbacks(execute=True):
            response = self._close_post()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], reverse('accounts:login'))
        fresh = self._reload_customer()
        self.assertFalse(fresh.is_active)
        self.assertIsNotNone(fresh.deactivated_at)

    def test_successful_closure_logs_out_customer(self):
        establish_otp_proof(self.client, self.customer)
        self._close_post()
        self.assertFalse(int(self.client.session.get('_auth_user_id', 0)))
        follow_up = self.client.get(reverse('customers:home'))
        self.assertEqual(follow_up.status_code, 302)
        self.assertIn('/accounts/login/', follow_up['Location'])

    def test_success_message_survives_logout_and_shows_on_login_page(self):
        establish_otp_proof(self.client, self.customer)
        response = self._close_post(follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.request['PATH_INFO'].endswith('/accounts/login/'))
        content = response.content.decode()
        self.assertIn('Your account has been closed. You have been logged out.', content)

    def test_closed_customer_cannot_log_in_again(self):
        self.customer.deactivate()
        response = self.client.post(
            reverse('accounts:login'),
            {'username': self.customer.username, 'password': PASSWORD},
        )
        self.assertEqual(response.status_code, 200)  # form re-render, no login
        self.assertFalse(int(self.client.session.get('_auth_user_id', 0)))
        self.assertFalse(self._reload_customer().is_active)

    def test_closed_customer_cannot_regain_access_via_password_reset(self):
        # Token minted while the account was still active.
        uidb64 = urlsafe_base64_encode(force_bytes(self.customer.pk))
        token = default_token_generator.make_token(self.customer)
        confirm_url = reverse(
            'accounts:password_reset_confirm',
            kwargs={'uidb64': uidb64, 'token': token},
        )
        self.customer.deactivate()
        page = self.client.get(confirm_url)
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context['invalid_link'])
        posted = self.client.post(confirm_url, {
            'new_password1': 'brand-new-pass-2A!',
            'new_password2': 'brand-new-pass-2A!',
        })
        self.assertEqual(posted.status_code, 200)
        self.assertTrue(posted.context['invalid_link'])
        # The password is unchanged: closure is not reversible via reset.
        self.assertTrue(self.customer.check_password(PASSWORD))
        self.assertFalse(self._reload_customer().is_active)

    # ── data retention ───────────────────────────────────────────────────────

    def test_closure_preserves_orders_addresses_conversation_and_messages(self):
        establish_otp_proof(self.client, self.customer)
        with self.captureOnCommitCallbacks(execute=True):
            self._close_post()

        order = Order.objects.get(pk=self.order.pk)
        self.assertEqual(order.customer_id, self.customer.pk)

        address = CustomerAddress.objects.get(pk=self.address.pk)
        self.assertEqual(address.user_id, self.customer.pk)
        self.assertEqual(address.delivery_address, '123 Sample Street')

        conversation = Conversation.objects.get(pk=self.conversation.pk)
        self.assertEqual(conversation.customer_id, self.customer.pk)

        customer_msg = Message.objects.get(pk=self.customer_message.pk)
        self.assertEqual(customer_msg.sender_id, self.customer.pk)
        self.assertEqual(customer_msg.sender_role, Message.ROLE_CUSTOMER)
        self.assertEqual(customer_msg.body, 'customer seed')

        staff_msg = Message.objects.get(pk=self.staff_message.pk)
        self.assertEqual(staff_msg.sender_id, self.cashier.pk)
        self.assertEqual(staff_msg.sender_role, Message.ROLE_CASHIER)
        self.assertEqual(Message.objects.filter(
            conversation=conversation,
        ).count(), 2)

    def test_staff_inbox_still_accesses_conversation_after_closure(self):
        establish_otp_proof(self.client, self.customer)
        self._close_post()
        establish_otp_proof(self.client, self.cashier)
        inbox = self.client.get(reverse('messaging:inbox'))
        self.assertEqual(inbox.status_code, 200)
        detail = self.client.get(
            reverse('messaging:conversation', args=[self.conversation.pk]),
        )
        self.assertEqual(detail.status_code, 200)

    # ── audit logging ────────────────────────────────────────────────────────

    def test_successful_closure_creates_account_deactivate_audit_entry(self):
        establish_otp_proof(self.client, self.customer)
        with self.captureOnCommitCallbacks(execute=True):
            self._close_post()
        rows = AuditLog.objects.filter(action='account.deactivate')
        self.assertEqual(rows.count(), 1)
        row = rows.get()
        self.assertEqual(row.user_id, self.customer.pk)
        self.assertEqual(row.object_type, 'customuser')
        self.assertEqual(row.object_id, str(self.customer.pk))
        self.assertEqual(row.detail, 'self-service closure')
        # Category wiring: the new action is filterable as authentication.
        self.assertIn(
            'account.deactivate', ACTION_CATEGORIES['authentication'],
        )
        self.assertEqual(
            ACTION_TO_CATEGORY['account.deactivate'], 'authentication',
        )

    def test_submitted_password_never_appears_in_audit_fields(self):
        establish_otp_proof(self.client, self.customer)
        with self.captureOnCommitCallbacks(execute=True):
            self._close_post(password=PASSWORD)
        for row in AuditLog.objects.all():
            fields = (
                row.action, row.object_type, row.object_id,
                row.object_repr, row.detail,
            )
            for field in fields:
                self.assertNotIn(PASSWORD, field)

    # ── regressions ──────────────────────────────────────────────────────────

    def test_form_verifies_password_via_check_password(self):
        form = CustomerCloseAccountForm(
            user=self.customer,
            data={'current_password': 'wrong'},
        )
        self.assertFalse(form.is_valid())
        self.assertIn(
            'Your current password is incorrect.',
            form.errors['current_password'],
        )
        good = CustomerCloseAccountForm(
            user=self.customer,
            data={'current_password': PASSWORD},
        )
        self.assertTrue(good.is_valid())

    @override_settings(
        RESEND_API_KEY='re_test_only',
        DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@kapedemanubag.com>',
    )
    def test_registration_still_works_and_closed_email_stays_unique(self):
        # A brand-new registration succeeds and completes Email OTP login.
        fresh_email = f'fresh_{_uid()}@example.com'
        capture, patcher = patched_email_transport()
        with patcher:
            response = self.client.post(reverse('accounts:register'), {
                'username': f'fresh_{_uid()}',
                'first_name': 'Fresh', 'last_name': 'Customer',
                'email': fresh_email,
                'password1': PASSWORD, 'password2': PASSWORD,
            })
            self.assertEqual(response.status_code, 302)
            self.assertEqual(
                response.url, reverse('accounts:email_otp_verify'),
            )
            response = self.client.post(
                reverse('accounts:email_otp_verify'),
                {'otp': capture.last_otp},
            )
            self.assertEqual(response.status_code, 302)
        self.assertTrue(int(self.client.session.get('_auth_user_id', 0)))
        self.client.logout()

        # Closing an account keeps its email reserved: a duplicate
        # registration is refused with the existing generic message and no
        # new account row appears.
        establish_otp_proof(self.client, self.customer)
        self._close_post()
        users_before = CustomUser.objects.count()
        duplicate = self.client.post(reverse('accounts:register'), {
            'username': f'dup_{_uid()}',
            'first_name': 'Dup', 'last_name': 'Customer',
            'email': self.customer.email,
            'password1': PASSWORD, 'password2': PASSWORD,
        })
        self.assertEqual(duplicate.status_code, 200)
        self.assertIn('already exists', duplicate.content.decode())
        self.assertEqual(CustomUser.objects.count(), users_before)

    def test_guest_menu_and_cart_flows_remain_available(self):
        self.assertEqual(self.client.get(reverse('menu:index')).status_code, 200)
        self.assertEqual(self.client.get(reverse('orders:cart')).status_code, 200)

    def test_staff_deactivation_flow_unchanged(self):
        # The admin staff-toggle endpoint still deactivates/reactivates a
        # staff account and reports JSON success, untouched by closure work.
        establish_otp_proof(self.client, _staff('admin'))
        target = _staff('cashier')
        off = self.client.post(
            reverse('accounts:staff_toggle', args=[target.pk]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(off.status_code, 200)
        self.assertTrue(off.json()['success'])
        self.assertFalse(
            CustomUser.objects.get(pk=target.pk).is_active,
        )
        on = self.client.post(
            reverse('accounts:staff_toggle', args=[target.pk]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(on.status_code, 200)
        self.assertTrue(on.json()['success'])
        self.assertTrue(CustomUser.objects.get(pk=target.pk).is_active)

    def test_customer_mfa_controls_still_hidden_and_staff_visible(self):
        # Customers never see MFA controls on the profile page; the closure
        # card is rendered only for customer accounts.
        establish_otp_proof(self.client, self.customer)
        customer_profile = self.client.get(reverse('accounts:profile'))
        self.assertEqual(customer_profile.status_code, 200)
        self.assertNotIn('id_close_current_password', customer_profile.content.decode())
        # The closure card renders for customer accounts only: assert on the
        # resolved URL and the action label, not the template token.
        self.assertIn(
            '/customers/close-account/', customer_profile.content.decode(),
        )
        self.assertIn(
            'Close Account', customer_profile.content.decode(),
        )

        staff = _staff('admin')
        establish_otp_proof(self.client, staff)
        staff_profile = self.client.get(reverse('accounts:profile'))
        self.assertEqual(staff_profile.status_code, 200)
        staff_html = staff_profile.content.decode()
        self.assertNotIn('/customers/close-account/', staff_html)
        self.assertNotIn('Close Account', staff_html)

    # ── method restriction (Phase 6 Step 3 correction) ──────────────────────

    def _assert_method_rejected_without_side_effects(self, method):
        establish_otp_proof(self.client, self.customer)
        sender = getattr(self.client, method)
        response = sender(
            self.close_url,
            data={'current_password': PASSWORD},
            content_type='application/x-www-form-urlencoded',
        )
        self.assertEqual(response.status_code, 405)
        self.assertIn(
            response.get('Allow', ''), ('GET, POST', 'POST, GET'),
        )
        fresh = self._reload_customer()
        self.assertTrue(fresh.is_active)
        self.assertIsNone(fresh.deactivated_at)
        self.assertEqual(AuditLog.objects.count(), 0)
        # The rejected session must remain usable for a normal retry.
        self.assertEqual(
            int(self.client.session.get('_auth_user_id', 0)),
            self.customer.pk,
        )

    def test_put_returns_405_without_deactivating_or_auditing(self):
        self._assert_method_rejected_without_side_effects('put')

    def test_patch_returns_405_without_deactivating_or_auditing(self):
        self._assert_method_rejected_without_side_effects('patch')
