"""Phase 5 tests: customer-to-cashier messaging.

Covers models and database constraints, customer/staff permissions, message
creation and validation, unread/read-position behavior, polling, security and
XSS protection.
"""
import json
import pathlib
import threading
import time
import uuid
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import (
    IntegrityError,
    OperationalError,
    connection,
    connections,
    transaction,
)
from django.db.models.deletion import ProtectedError
from django.test import (
    Client,
    RequestFactory,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CustomUser, StaffMFADevice
from apps.accounts.polling import is_poll_request
from apps.customers.models import CustomerAddress
from apps.messaging import cursors, services
from apps.messaging.models import Conversation, Message, MessageRateLimitSlot

PASSWORD = 'phase5-messaging-test-pass-1'
POLL_HEADERS = {'HTTP_X_KDM_POLL': '1', 'HTTP_ACCEPT': 'application/json'}
XHR_HEADERS = {
    'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest',
    'HTTP_ACCEPT': 'application/json',
}


def _uid():
    return uuid.uuid4().hex[:8]


def _customer(username=None, *, first='Juan', last='Dela Cruz', email=None):
    uid = _uid()
    username = username or f'p5cust_{uid}'
    email = email or f'{username}@example.com'
    return CustomUser.objects.create_user(
        username=username, password=PASSWORD, role='customer',
        email=email, first_name=first, last_name=last,
    )


def _cashier(username=None):
    uid = _uid()
    username = username or f'p5cashier_{uid}'
    return CustomUser.objects.create_user(
        username=username, password=PASSWORD, role='cashier',
        email=f'{username}@example.com',
    )


def _admin(username=None):
    uid = _uid()
    username = username or f'p5admin_{uid}'
    return CustomUser.objects.create_superuser(
        username=username, password=PASSWORD, role='admin',
        email=f'{username}@example.com',
    )


def _kitchen(username=None):
    uid = _uid()
    username = username or f'p5kitchen_{uid}'
    return CustomUser.objects.create_user(
        username=username, password=PASSWORD, role='kitchen_staff',
        email=f'{username}@example.com',
    )


def _conversation(customer=None):
    customer = customer or _customer()
    return Conversation.objects.create(
        customer=customer, last_message_at=timezone.now(),
    )


def _message(conversation, *, sender=None, role='customer', body='Hello',
             created_at=None):
    message = Message.objects.create(
        conversation=conversation,
        sender=sender,
        sender_role=role,
        body=body,
    )
    if created_at is not None:
        Message.objects.filter(pk=message.pk).update(created_at=created_at)
        message.refresh_from_db()
    return message


def _post_json(client, url, payload, **extra):
    headers = dict(XHR_HEADERS)
    headers.update(extra)
    return client.post(
        url, data=json.dumps(payload), content_type='application/json',
        **headers,
    )


def _send_customer(client, body, **extra):
    return _post_json(
        client, reverse('customer_messages:send'), {'body': body}, **extra
    )


def _customer_poll(client, **extra):
    headers = dict(POLL_HEADERS)
    headers.update(extra)
    return client.get(reverse('customer_messages:api'), **headers)


def _staff_conv_urls(conversation):
    return {
        'page': reverse('messaging:conversation', args=[conversation.pk]),
        'send': reverse('messaging:conversation_send', args=[conversation.pk]),
        'api': reverse('messaging:conversation_api', args=[conversation.pk]),
        'read': reverse('messaging:conversation_read', args=[conversation.pk]),
    }


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class MessagingModelTests(TestCase):
    def test_one_conversation_per_customer(self):
        customer = _customer()
        _conversation(customer)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Conversation.objects.create(customer=customer)
        self.assertEqual(
            Conversation.objects.filter(customer=customer).count(), 1,
        )

    def test_invalid_sender_role_is_rejected_by_database(self):
        conversation = _conversation()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Message.objects.create(
                    conversation=conversation,
                    sender_role='kitchen_staff',
                    body='Invalid role',
                )

    def test_blank_and_whitespace_bodies_are_rejected_by_database(self):
        conversation = _conversation()
        for body in ('', '   ', '\n\t '):
            with self.subTest(body=repr(body)):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        Message.objects.create(
                            conversation=conversation,
                            sender_role='customer',
                            body=body,
                        )

    def test_model_clean_rejects_blank_and_too_long_bodies(self):
        conversation = _conversation()
        blank = Message(
            conversation=conversation, sender_role='customer', body='   ',
        )
        with self.assertRaises(ValidationError):
            blank.full_clean()
        too_long = Message(
            conversation=conversation, sender_role='customer',
            body='a' * 2001,
        )
        with self.assertRaises(ValidationError):
            too_long.full_clean()

    def test_message_ordering_uses_created_at_then_pk(self):
        conversation = _conversation()
        when = timezone.now()
        first = _message(conversation, body='first', created_at=when)
        second = _message(conversation, body='second', created_at=when)
        third = _message(conversation, body='third', created_at=when)
        ordered = list(conversation.messages.all())
        self.assertEqual(
            [message.pk for message in ordered],
            sorted([first.pk, second.pk, third.pk]),
        )

    def test_conversation_activity_updates_on_customer_and_staff_messages(self):
        customer = _customer()
        conversation, message = services.send_customer_message(customer, 'Hi')
        self.assertEqual(conversation.last_message_at, message.created_at)

        staff = _cashier()
        conversation, reply = services.send_staff_message(
            conversation, staff, 'Hello back',
        )
        self.assertEqual(conversation.last_message_at, reply.created_at)

    def test_sender_role_snapshot_survives_later_role_change(self):
        customer = _customer()
        staff = _cashier()
        conversation = _conversation(customer)
        conversation, message = services.send_staff_message(
            conversation=conversation,
            staff=staff,
            raw_body='Snapshot',
        )
        self.assertEqual(message.sender_role, Message.ROLE_CASHIER)
        staff.role = 'customer'
        staff.save(update_fields=['role'])
        message.refresh_from_db()
        self.assertEqual(message.sender_role, Message.ROLE_CASHIER)

    def test_sender_deletion_behavior_is_set_null_and_preserves_role(self):
        field = Message._meta.get_field('sender')
        self.assertTrue(field.null)
        self.assertEqual(field.remote_field.on_delete.__name__, 'SET_NULL')
        conversation = _conversation()
        staff = _cashier()
        message = _message(
            conversation, sender=staff, role='cashier', body='Keep role',
        )
        Message.objects.filter(pk=message.pk).update(sender=None)
        message.refresh_from_db()
        self.assertIsNone(message.sender_id)
        self.assertEqual(message.sender_role, Message.ROLE_CASHIER)

    def test_conversation_deletion_behavior(self):
        customer_field = Conversation._meta.get_field('customer')
        self.assertEqual(
            customer_field.remote_field.on_delete.__name__, 'PROTECT',
        )
        message_field = Message._meta.get_field('conversation')
        self.assertEqual(
            message_field.remote_field.on_delete.__name__, 'CASCADE',
        )
        conversation = _conversation()
        _message(conversation, body='Will cascade')
        customer = conversation.customer
        self.assertEqual(customer_field.remote_field.on_delete.__name__, 'PROTECT')
        conversation.delete()
        self.assertFalse(Message.objects.filter(pk=conversation.pk).exists())
        self.assertFalse(Conversation.objects.filter(customer=customer).exists())


# ---------------------------------------------------------------------------
# Customer permissions and access
# ---------------------------------------------------------------------------

class CustomerPermissionTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.other = _customer(first='Other', last='Person')
        self.conversation = _conversation(self.customer)
        self.other_conversation = _conversation(self.other)
        self.message = _message(
            self.conversation, role='customer', body='My private message',
        )
        self.other_message = _message(
            self.other_conversation, role='customer', body='Other private message',
        )

    def test_anonymous_page_redirects_to_login(self):
        response = self.client.get(reverse('customer_messages:index'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response.url)

    def test_anonymous_poll_and_fetch_receive_json_401(self):
        response = _customer_poll(self.client)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'auth_required')
        self.assertEqual(response['Cache-Control'], 'no-store')

        send = _send_customer(self.client, 'Anonymous message')
        self.assertEqual(send.status_code, 401)
        self.assertEqual(send.json()['error'], 'auth_required')
        self.assertEqual(send['Cache-Control'], 'no-store')

        read = _post_json(
            self.client, reverse('customer_messages:read'), {'cursor': 'x'},
        )
        self.assertEqual(read.status_code, 401)

    def test_customer_sees_only_own_conversation_and_messages(self):
        self.client.force_login(self.customer)
        page = self.client.get(reverse('customer_messages:index'))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'My private message')
        self.assertNotContains(page, 'Other private message')

        api = _customer_poll(self.client)
        self.assertEqual(api.status_code, 200)
        bodies = [row['body'] for row in api.json()['messages']]
        self.assertEqual(bodies, ['My private message'])

    def test_staff_cannot_access_customer_chat(self):
        for user in (_cashier(), _admin(), _kitchen()):
            self.client.force_login(user)
            page = self.client.get(reverse('customer_messages:index'))
            self.assertEqual(page.status_code, 302)
            self.assertEqual(page.url, reverse('menu:index'))
            poll = _customer_poll(self.client)
            self.assertEqual(poll.status_code, 403)
            self.assertEqual(poll.json()['error'], 'forbidden')
            send = _send_customer(self.client, 'Staff message')
            self.assertEqual(send.status_code, 403)
            self.assertEqual(
                Message.objects.filter(body='Staff message').count(), 0,
            )

    def test_deactivated_customer_is_denied(self):
        self.customer.deactivate()
        self.client.force_login(self.customer)
        page = self.client.get(reverse('customer_messages:index'))
        self.assertIn(page.status_code, (302, 401))
        poll = _customer_poll(self.client)
        self.assertEqual(poll.status_code, 401)
        self.assertEqual(poll['Cache-Control'], 'no-store')

    def test_cross_customer_cursor_is_rejected(self):
        self.client.force_login(self.customer)
        token = _customer_poll(self.client).json()['cursor']
        self.client.force_login(self.other)
        # `after` from customer A is bound to A's conversation and user id.
        response = self.client.get(
            reverse('customer_messages:api'),
            {'after': token}, **POLL_HEADERS,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_cursor')
        read = _post_json(
            self.client, reverse('customer_messages:read'), {'cursor': token},
        )
        self.assertEqual(read.status_code, 400)
        self.other_conversation.refresh_from_db()
        self.assertIsNone(self.other_conversation.customer_read_at)

    def test_sender_and_ownership_spoofing_is_ignored(self):
        self.client.force_login(self.customer)
        response = _post_json(
            self.client,
            reverse('customer_messages:send'),
            {
                'body': 'Spoof attempt',
                'sender': self.other.pk,
                'sender_id': self.other.pk,
                'sender_role': 'admin',
                'customer': self.other.pk,
                'customer_id': self.other.pk,
                'conversation': self.other_conversation.pk,
                'conversation_id': self.other_conversation.pk,
            },
        )
        self.assertEqual(response.status_code, 200)
        message = Message.objects.get(body='Spoof attempt')
        self.assertEqual(message.sender_id, self.customer.pk)
        self.assertEqual(message.sender_role, Message.ROLE_CUSTOMER)
        self.assertEqual(message.conversation_id, self.conversation.pk)
        self.assertFalse(
            self.other_conversation.messages.filter(body='Spoof attempt').exists()
        )

    def test_no_conversation_is_created_by_page_or_failed_send(self):
        fresh = _customer()
        self.client.force_login(fresh)
        self.client.get(reverse('customer_messages:index'))
        self.assertFalse(Conversation.objects.filter(customer=fresh).exists())
        failed = _send_customer(self.client, '   ')
        self.assertEqual(failed.status_code, 400)
        self.assertFalse(Conversation.objects.filter(customer=fresh).exists())

    def test_empty_state_and_staff_identity(self):
        fresh = _customer()
        self.client.force_login(fresh)
        empty = self.client.get(reverse('customer_messages:index'))
        self.assertContains(
            empty, 'No messages yet. Send a message to the cashier.',
        )
        conversation = _conversation(fresh)
        staff = _cashier()
        _message(
            conversation, sender=staff, role='cashier',
            body='Reply from the team',
        )
        page = self.client.get(reverse('customer_messages:index'))
        self.assertContains(page, 'Kape De Manubag Staff')
        self.assertNotContains(page, staff.username)

    def test_customer_navigation_and_home_actions(self):
        staff_reply = _message(
            self.conversation, role='cashier', body='Unread note',
        )
        self.client.force_login(self.customer)
        home = self.client.get(reverse('customers:home'))
        self.assertContains(home, reverse('customer_messages:index'))
        self.assertContains(home, 'Messages')
        self.assertContains(
            home, 'cust-nav-badge', msg_prefix='unread indicator on home',
        )

        page = self.client.get(reverse('customer_messages:index'))
        html = page.content.decode()
        self.assertLess(
            html.index(reverse('customers:order_list')),
            html.index(reverse('customer_messages:index')),
            'Messages tab must come after My Orders',
        )


# ---------------------------------------------------------------------------
# Staff permissions
# ---------------------------------------------------------------------------

class StaffPermissionTests(TestCase):
    def setUp(self):
        self.customer = _customer(
            first='Maria', last='Santos',
            email='maria.private@example.com',
        )
        self.customer.phone = '09171234567'
        self.customer.save(update_fields=['phone'])
        CustomerAddress.objects.create(
            user=self.customer, recipient_name='Maria', mobile_number='09171234567',
            delivery_address='123 Secret Street', barangay='Secret Barangay',
            is_default=True,
        )
        self.conversation = _conversation(self.customer)
        self.customer_message = _message(
            self.conversation, sender=self.customer, role='customer',
            body='Customer question',
        )
        self.cashier = _cashier()
        self.admin = _admin()
        self.kitchen = _kitchen()

    def test_cashier_can_access_and_reply(self):
        self.client.force_login(self.cashier)
        self.assertEqual(
            self.client.get(reverse('messaging:inbox')).status_code, 200,
        )
        urls = _staff_conv_urls(self.conversation)
        self.assertEqual(self.client.get(urls['page']).status_code, 200)
        self.assertEqual(
            self.client.get(urls['api'], **POLL_HEADERS).status_code, 200,
        )
        send = _post_json(self.client, urls['send'], {'body': 'Cashier reply'})
        self.assertEqual(send.status_code, 200)
        message = Message.objects.get(body='Cashier reply')
        self.assertEqual(message.sender_id, self.cashier.pk)
        self.assertEqual(message.sender_role, Message.ROLE_CASHIER)
        self.assertEqual(
            self.client.get(
                reverse('messaging:api_unread'), **POLL_HEADERS,
            ).status_code, 200,
        )

    def test_admin_can_access_and_reply_with_admin_role(self):
        self.client.force_login(self.admin)
        self.assertEqual(
            self.client.get(reverse('messaging:inbox')).status_code, 200,
        )
        urls = _staff_conv_urls(self.conversation)
        self.assertEqual(self.client.get(urls['page']).status_code, 200)
        send = _post_json(self.client, urls['send'], {'body': 'Admin reply'})
        self.assertEqual(send.status_code, 200)
        message = Message.objects.get(body='Admin reply')
        self.assertEqual(message.sender_id, self.admin.pk)
        self.assertEqual(message.sender_role, Message.ROLE_ADMIN)

    def test_superuser_reply_role_is_admin(self):
        superuser = CustomUser.objects.create_superuser(
            username=f'p5super_{_uid()}', password=PASSWORD, role='cashier',
            email=f'p5super_{_uid()}@example.com',
        )
        self.client.force_login(superuser)
        urls = _staff_conv_urls(self.conversation)
        send = _post_json(self.client, urls['send'], {'body': 'Super reply'})
        self.assertEqual(send.status_code, 200)
        message = Message.objects.get(body='Super reply')
        self.assertEqual(message.sender_role, Message.ROLE_ADMIN)

    def test_kitchen_staff_and_customers_are_denied(self):
        urls = _staff_conv_urls(self.conversation)
        for user in (self.kitchen, self.customer):
            with self.subTest(role=user.role):
                self.client.force_login(user)
                for page_url in (
                    reverse('messaging:inbox'), urls['page'],
                ):
                    page = self.client.get(page_url)
                    self.assertEqual(page.status_code, 302)
                    self.assertEqual(page.url, reverse('menu:index'))
                for api_url in (
                    reverse('messaging:api_unread'), urls['api'],
                ):
                    poll = self.client.get(api_url, **POLL_HEADERS)
                    self.assertEqual(poll.status_code, 403)
                    self.assertEqual(poll.json()['error'], 'forbidden')
                send = _post_json(self.client, urls['send'], {'body': 'Nope'})
                self.assertEqual(send.status_code, 403)
                read = _post_json(self.client, urls['read'], {'cursor': 'x'})
                self.assertEqual(read.status_code, 403)
        self.assertFalse(Message.objects.filter(body='Nope').exists())

    def test_anonymous_staff_requests_fail_safely(self):
        inbox = self.client.get(reverse('messaging:inbox'))
        self.assertEqual(inbox.status_code, 302)
        self.assertIn('/accounts/login/', inbox.url)
        poll = self.client.get(reverse('messaging:api_unread'), **POLL_HEADERS)
        self.assertEqual(poll.status_code, 401)
        self.assertEqual(poll.json()['error'], 'auth_required')
        urls = _staff_conv_urls(self.conversation)
        send = _post_json(self.client, urls['send'], {'body': 'Anonymous'})
        self.assertEqual(send.status_code, 401)

    def test_staff_pages_do_not_expose_unnecessary_pii(self):
        self.client.force_login(self.admin)
        for url in (reverse('messaging:inbox'), _staff_conv_urls(self.conversation)['page']):
            response = self.client.get(url)
            self.assertContains(response, 'Maria Santos')
            self.assertNotContains(response, 'maria.private@example.com')
            self.assertNotContains(response, '09171234567')
            self.assertNotContains(response, '123 Secret Street')
            self.assertNotContains(response, 'Secret Barangay')

    def test_inbox_shows_preview_activity_and_unread_count(self):
        self.client.force_login(self.cashier)
        response = self.client.get(reverse('messaging:inbox'))
        self.assertContains(response, 'Maria Santos')
        self.assertContains(response, 'Customer question')
        self.assertContains(response, 'data-unread-count')
        self.assertContains(
            response, reverse('messaging:conversation', args=[self.conversation.pk]),
        )

    def test_mfa_blocks_staff_pages_and_polling_returns_json(self):
        StaffMFADevice.objects.create(
            user=self.admin, secret_encrypted='test-secret',
            confirmed_at=timezone.now(),
        )
        self.client.force_login(self.admin)
        urls = _staff_conv_urls(self.conversation)

        page = self.client.get(reverse('messaging:inbox'))
        self.assertEqual(page.status_code, 302)
        self.assertIn('/accounts/mfa/', page.url)

        unread = self.client.get(
            reverse('messaging:api_unread'),
            HTTP_REFERER='http://testserver/messages/manage/',
            **POLL_HEADERS,
        )
        self.assertEqual(unread.status_code, 403)
        self.assertEqual(unread.json()['error'], 'mfa_required')
        self.assertIn('/accounts/mfa/', unread.json()['redirect'])

        api = self.client.get(
            urls['api'], HTTP_REFERER='http://testserver' + urls['page'],
            **POLL_HEADERS,
        )
        self.assertEqual(api.status_code, 403)
        self.assertEqual(api.json()['error'], 'mfa_required')

        send = _post_json(
            self.client, urls['send'], {'body': 'MFA blocked'},
            HTTP_REFERER='http://testserver' + urls['page'],
        )
        self.assertEqual(send.status_code, 403)
        self.assertEqual(send.json()['error'], 'mfa_required')
        self.assertFalse(Message.objects.filter(body='MFA blocked').exists())

    def test_admin_sidebar_has_messages_under_orders_and_kitchen_has_none(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('messaging:inbox'))
        html = response.content.decode()
        self.assertIn(reverse('messaging:inbox'), html)
        self.assertIn('sidebar-messages-badge', html)
        self.assertIn('data-messages-badge', html)
        self.assertLess(
            html.index(reverse('orders:order_list')),
            html.index(reverse('messaging:inbox')),
        )
        self.assertLess(
            html.index(reverse('messaging:inbox')),
            html.index('nav-section-title">Menu'),
        )

        self.client.force_login(self.kitchen)
        kitchen = self.client.get(reverse('kitchen:orders'))
        self.assertNotContains(kitchen, reverse('messaging:inbox'))
        self.assertNotContains(kitchen, 'sidebar-messages-badge')


class InboxSummaryTests(TestCase):
    def setUp(self):
        self.customer = _customer(
            first='Maria', last='Santos',
            email='maria.private@example.com',
        )
        self.customer.phone = '09171234567'
        self.customer.save(update_fields=['phone'])
        CustomerAddress.objects.create(
            user=self.customer, recipient_name='Maria',
            mobile_number='09171234567',
            delivery_address='123 Secret Street',
            barangay='Secret Barangay', is_default=True,
        )
        self.cashier = _cashier()
        self.conversation, self.message = services.send_customer_message(
            self.customer, 'Customer question',
        )

    def test_unread_api_includes_display_name_and_reverse_url_without_pii(self):
        self.client.force_login(self.cashier)
        response = self.client.get(
            reverse('messaging:api_unread'), **POLL_HEADERS,
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['unread_total'], 1)
        row = data['conversations'][0]
        self.assertEqual(row['id'], self.conversation.pk)
        self.assertEqual(row['display_name'], 'Maria Santos')
        self.assertEqual(
            row['url'],
            reverse('messaging:conversation', args=[self.conversation.pk]),
        )
        self.assertEqual(row['unread_count'], 1)
        self.assertEqual(row['preview'], 'Customer question')
        serialized = json.dumps(data)
        self.assertNotIn('maria.private@example.com', serialized)
        self.assertNotIn('09171234567', serialized)
        self.assertNotIn('123 Secret Street', serialized)
        self.assertNotIn('Secret Barangay', serialized)

    def test_inbox_template_has_persistent_list_and_empty_state(self):
        self.client.force_login(self.cashier)
        response = self.client.get(reverse('messaging:inbox'))
        html = response.content.decode()
        self.assertIn('data-inbox-list', html)
        self.assertIn('data-inbox-empty', html)
        self.assertIn('data-conversation-name', html)

    def test_inbox_query_count_does_not_grow_with_conversation_count(self):
        from apps.messaging.views import _inbox_conversations

        with CaptureQueriesContext(connection) as one_conv:
            rows = _inbox_conversations()
        self.assertEqual(len(rows), 1)

        for index in range(8):
            other = _customer(first=f'Extra{index}', last='Customer')
            conversation, _ = services.send_customer_message(
                other, f'Extra customer {index}',
            )
            _message(
                conversation, sender=self.cashier, role='cashier',
                body='Staff reply',
            )
            conversation.staff_read_at = conversation.messages.filter(
                sender_role='customer',
            ).first().created_at
            conversation.staff_read_pk = conversation.messages.filter(
                sender_role='customer',
            ).first().pk
            conversation.save(update_fields=['staff_read_at', 'staff_read_pk'])

        with CaptureQueriesContext(connection) as many_convs:
            rows = _inbox_conversations()
        self.assertEqual(len(rows), 9)
        self.assertEqual(len(many_convs), len(one_conv))
        self.assertLessEqual(len(many_convs), 2)

    def test_unread_annotation_matches_service_unread_counts(self):
        from apps.messaging.views import _inbox_conversations

        # Read position between two customer messages should leave one unread.
        second = _message(
            self.conversation, sender=self.customer, role='customer',
            body='Customer second',
        )
        self.conversation.refresh_from_db()
        self.conversation.staff_read_at = self.message.created_at
        self.conversation.staff_read_pk = self.message.pk
        self.conversation.save(update_fields=['staff_read_at', 'staff_read_pk'])

        rows = _inbox_conversations()
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0].unread_count,
            services.unread_count_staff(rows[0]),
        )
        self.assertEqual(rows[0].unread_count, 1)


# ---------------------------------------------------------------------------
# Message creation and validation
# ---------------------------------------------------------------------------

class MessageCreationTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.cashier = _cashier()

    def test_customer_send_creates_conversation_and_message(self):
        self.client.force_login(self.customer)
        response = _send_customer(self.client, '  Hello cashier  ')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['message']['body'], 'Hello cashier')
        self.assertEqual(data['message']['sender_role'], 'customer')
        self.assertTrue(data['cursor'])
        self.assertEqual(response['Cache-Control'], 'no-store')

        conversation = Conversation.objects.get(customer=self.customer)
        message = Message.objects.get(conversation=conversation)
        self.assertEqual(message.sender_id, self.customer.pk)
        self.assertEqual(message.sender_role, Message.ROLE_CUSTOMER)
        self.assertEqual(message.body, 'Hello cashier')
        self.assertEqual(conversation.last_message_at, message.created_at)

    def test_staff_reply_creates_message(self):
        conversation, _ = services.send_customer_message(self.customer, 'Hi')
        self.client.force_login(self.cashier)
        url = reverse('messaging:conversation_send', args=[conversation.pk])
        response = _post_json(self.client, url, {'body': 'Hello customer'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        message = Message.objects.get(body='Hello customer')
        self.assertEqual(message.sender_id, self.cashier.pk)
        self.assertEqual(message.sender_role, Message.ROLE_CASHIER)

    def test_empty_whitespace_and_malformed_payloads_rejected(self):
        self.client.force_login(self.customer)
        for body in ('', '   ', '\n\t'):
            with self.subTest(body=repr(body)):
                response = _send_customer(self.client, body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()['error'], 'invalid_message')
        self.assertFalse(Conversation.objects.exists())

        for payload in ({}, {'body': None}, {'body': 123}, {'body': ['x']}):
            with self.subTest(payload=payload):
                response = _post_json(
                    self.client, reverse('customer_messages:send'), payload,
                )
                self.assertEqual(response.status_code, 400)
        self.assertFalse(Message.objects.exists())

        malformed = self.client.post(
            reverse('customer_messages:send'), data='{not json',
            content_type='application/json', **XHR_HEADERS,
        )
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(malformed.json()['error'], 'invalid_payload')

        unsupported = self.client.post(
            reverse('customer_messages:send'), data='plain text',
            content_type='text/plain', **XHR_HEADERS,
        )
        self.assertEqual(unsupported.status_code, 415)
        self.assertFalse(Message.objects.exists())

    def test_maximum_length_is_enforced(self):
        self.client.force_login(self.customer)
        response = _send_customer(self.client, 'a' * 2000)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(Message.objects.get().body), 2000)
        Conversation.objects.all().delete()
        Message.objects.all().delete()
        too_long = _send_customer(self.client, 'b' * 2001)
        self.assertEqual(too_long.status_code, 400)
        self.assertEqual(too_long.json()['error'], 'invalid_message')
        self.assertEqual(Message.objects.count(), 0)

    def test_get_on_write_endpoints_returns_405(self):
        conversation, _ = services.send_customer_message(self.customer, 'Hi')
        urls = _staff_conv_urls(conversation)
        self.client.force_login(self.customer)
        self.assertEqual(
            self.client.get(reverse('customer_messages:send')).status_code, 405,
        )
        self.assertEqual(
            self.client.get(reverse('customer_messages:read')).status_code, 405,
        )
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(urls['send']).status_code, 405)
        self.assertEqual(self.client.get(urls['read']).status_code, 405)
        self.assertEqual(
            self.client.get(urls['send']).get('Cache-Control'), 'no-store',
        )

    def test_csrf_protection_on_write_endpoints(self):
        conversation, _ = services.send_customer_message(self.customer, 'Seed')
        urls = _staff_conv_urls(conversation)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.customer)
        response = strict.post(
            reverse('customer_messages:send'),
            data=json.dumps({'body': 'No CSRF token'}),
            content_type='application/json', **XHR_HEADERS,
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Message.objects.filter(body='No CSRF token').exists())

        strict.force_login(self.cashier)
        staff_send = strict.post(
            urls['send'], data=json.dumps({'body': 'No CSRF staff'}),
            content_type='application/json', **XHR_HEADERS,
        )
        self.assertEqual(staff_send.status_code, 403)
        staff_read = strict.post(
            urls['read'], data=json.dumps({'cursor': 'x'}),
            content_type='application/json', **XHR_HEADERS,
        )
        self.assertEqual(staff_read.status_code, 403)

    def test_failed_message_save_rolls_back_conversation_and_rate_limit(self):
        with mock.patch.object(
            Message.objects, 'create', side_effect=RuntimeError('boom'),
        ):
            with self.assertRaises(RuntimeError):
                services.send_customer_message(self.customer, 'Will fail')
        self.assertFalse(Conversation.objects.filter(
            customer=self.customer,
        ).exists())
        self.assertFalse(MessageRateLimitSlot.objects.filter(
            customer=self.customer,
        ).exists())
        self.assertFalse(Message.objects.exists())

    def test_customer_rate_limit_is_20_per_minute(self):
        self.client.force_login(self.customer)
        for index in range(20):
            response = _send_customer(self.client, f'message {index}')
            self.assertEqual(response.status_code, 200, f'send {index} failed')
        rejected = _send_customer(self.client, 'message 21')
        self.assertEqual(rejected.status_code, 429)
        self.assertEqual(rejected.json()['error'], 'rate_limited')
        self.assertEqual(rejected['Cache-Control'], 'no-store')
        self.assertEqual(
            Message.objects.filter(
                conversation__customer=self.customer,
                sender_role=Message.ROLE_CUSTOMER,
            ).count(),
            20,
        )
        self.assertFalse(Message.objects.filter(body='message 21').exists())

    def test_rate_limit_resets_in_a_new_window(self):
        now = timezone.now()
        with mock.patch('apps.messaging.services.timezone.now', return_value=now):
            for index in range(20):
                services.send_customer_message(self.customer, f'w1 {index}')
            with self.assertRaises(services.RateLimited):
                services.send_customer_message(self.customer, 'w1 blocked')
        later = now + timedelta(minutes=2)
        with mock.patch('apps.messaging.services.timezone.now', return_value=later):
            conversation, message = services.send_customer_message(
                self.customer, 'w2 allowed',
            )
        self.assertEqual(message.conversation_id, conversation.pk)

    def test_model_error_response_does_not_use_audit_log_for_body(self):
        from apps.audit.models import AuditLog
        self.client.force_login(self.customer)
        response = _send_customer(self.client, 'Private body text')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            AuditLog.objects.filter(detail__contains='Private body text').exists()
        )


class RateLimitConcurrencyTests(TransactionTestCase):
    """Concurrent sends must never exceed the 20-per-minute customer limit."""

    def test_concurrent_sends_never_exceed_limit(self):
        customer = _customer()
        fixed_now = timezone.now()
        barrier = threading.Barrier(4)
        results = {'ok': 0, 'limited': 0, 'errors': []}
        lock = threading.Lock()

        def worker(worker_id):
            barrier.wait()
            try:
                for index in range(8):
                    try:
                        services.send_customer_message(
                            customer, f'w{worker_id}-{index}',
                        )
                        with lock:
                            results['ok'] += 1
                    except services.RateLimited:
                        with lock:
                            results['limited'] += 1
                    except OperationalError as exc:
                        with lock:
                            results['errors'].append(str(exc))
            finally:
                connections.close_all()

        with mock.patch(
            'apps.messaging.services.timezone.now', return_value=fixed_now,
        ):
            threads = [
                threading.Thread(target=worker, args=(worker_id,))
                for worker_id in range(4)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        created = Message.objects.filter(
            conversation__customer=customer,
            sender_role=Message.ROLE_CUSTOMER,
        ).count()
        self.assertEqual(results['errors'], [])
        self.assertEqual(results['ok'], 20)
        self.assertEqual(results['limited'], 12)
        self.assertEqual(created, 20)


# ---------------------------------------------------------------------------
# Unread and read positions
# ---------------------------------------------------------------------------

class UnreadTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.cashier = _cashier()
        self.admin = _admin()
        self.conversation, self.customer_message = services.send_customer_message(
            self.customer, 'Customer first',
        )

    def _customer_cursor(self, message=None):
        message = message or self.customer_message
        return cursors.encode_cursor(
            cursors.SCOPE_CUSTOMER, self.conversation.pk,
            self.customer.pk, message.created_at, message.pk,
            cursors.PURPOSE_READ,
        )

    def _staff_cursor(self, viewer, message=None):
        message = message or self.customer_message
        return cursors.encode_cursor(
            cursors.SCOPE_STAFF, self.conversation.pk,
            viewer.pk, message.created_at, message.pk,
            cursors.PURPOSE_READ,
        )

    def test_customer_unread_counts_only_staff_messages(self):
        self.assertEqual(
            services.unread_count_customer(self.conversation), 0,
        )
        staff_message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Staff reply',
        )
        self.assertEqual(
            services.unread_count_customer(self.conversation), 1,
        )
        _message(
            self.conversation, sender=self.customer, role='customer',
            body='Customer follow up',
        )
        self.assertEqual(
            services.unread_count_customer(self.conversation), 1,
        )

    def test_staff_unread_counts_customer_messages_and_is_shared(self):
        self.assertEqual(services.unread_count_staff(self.conversation), 1)
        _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Staff reply excluded',
        )
        self.assertEqual(services.unread_count_staff(self.conversation), 1)

        # Cashier A acknowledges the customer message.
        self.client.force_login(self.cashier)
        url = reverse('messaging:conversation_read', args=[self.conversation.pk])
        read = _post_json(
            self.client, url,
            {'cursor': self._staff_cursor(self.cashier)},
        )
        self.assertEqual(read.status_code, 200)
        self.assertTrue(read.json()['advanced'])
        self.assertEqual(read.json()['unread_count'], 0)

        # Cashier B sees the same shared staff read state.
        self.conversation.refresh_from_db()
        self.client.force_login(self.admin)
        api = self.client.get(
            reverse('messaging:conversation_api', args=[self.conversation.pk]),
            **POLL_HEADERS,
        )
        self.assertEqual(api.json()['unread_count'], 0)
        unread = self.client.get(
            reverse('messaging:api_unread'), **POLL_HEADERS,
        )
        self.assertEqual(unread.json()['unread_total'], 0)

    def test_delivered_cursor_read_marks_only_delivered_messages(self):
        staff_message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='First reply',
        )
        self.client.force_login(self.customer)
        poll = _customer_poll(self.client)
        data = poll.json()
        self.assertEqual(len(data['messages']), 2)
        self.assertEqual(data['unread_count'], 1)
        poll_cursor = data['cursor']
        delivered = data['read_cursor']
        self.assertIsNotNone(delivered)

        read = _post_json(
            self.client, reverse('customer_messages:read'),
            {'cursor': delivered},
        )
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read.json()['unread_count'], 0)

        # A newer message arrives AFTER the delivered position.
        newer = _message(
            self.conversation, sender=self.admin, role='admin',
            body='Second reply',
        )
        # Re-acknowledging the old read cursor must not mark the new message read.
        stale = _post_json(
            self.client, reverse('customer_messages:read'),
            {'cursor': delivered},
        )
        self.assertEqual(stale.status_code, 200)
        self.assertFalse(stale.json()['advanced'])
        self.assertEqual(stale.json()['unread_count'], 1)

        after = self.client.get(
            reverse('customer_messages:api'),
            {'after': poll_cursor}, **POLL_HEADERS,
        )
        after_data = after.json()
        bodies = [row['body'] for row in after_data['messages']]
        self.assertEqual(bodies, ['Second reply'])
        self.assertEqual(after_data['unread_count'], 1)
        # Delivery in the poll response provides a new acknowledgement cursor.
        read_new = _post_json(
            self.client, reverse('customer_messages:read'),
            {'cursor': after_data['read_cursor']},
        )
        self.assertEqual(read_new.status_code, 200)
        self.assertEqual(read_new.json()['unread_count'], 0)

    def test_poll_cursor_cannot_be_submitted_to_read_endpoint(self):
        _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Unread staff reply',
        )
        self.client.force_login(self.customer)
        data = _customer_poll(self.client).json()
        self.assertIsNotNone(data['cursor'])
        self.assertIsNotNone(data['read_cursor'])
        response = _post_json(
            self.client, reverse('customer_messages:read'),
            {'cursor': data['cursor']},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_cursor')
        self.conversation.refresh_from_db()
        self.assertIsNone(self.conversation.customer_read_at)

    def test_read_cursor_cannot_be_used_for_poll_continuation(self):
        self.client.force_login(self.customer)
        data = _customer_poll(self.client).json()
        response = self.client.get(
            reverse('customer_messages:api'),
            {'after': data['read_cursor']}, **POLL_HEADERS,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_cursor')

    def test_send_cursor_cannot_acknowledge_earlier_undelivered_messages(self):
        _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Earlier staff reply',
        )
        self.client.force_login(self.customer)
        send = _send_customer(self.client, 'New customer message')
        self.assertEqual(send.status_code, 200)
        send_data = send.json()
        self.assertTrue(send_data['cursor'])
        self.assertNotIn('read_cursor', send_data)

        # The send cursor is a poll cursor, not a read acknowledgement.
        response = _post_json(
            self.client, reverse('customer_messages:read'),
            {'cursor': send_data['cursor']},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_cursor')
        self.conversation.refresh_from_db()
        self.assertIsNone(self.conversation.customer_read_at)
        self.assertEqual(
            services.unread_count_customer(self.conversation), 1,
        )

    def test_poll_read_cursor_only_issued_when_rows_delivered(self):
        self.client.force_login(self.customer)
        data = _customer_poll(self.client).json()
        self.assertIsNotNone(data['read_cursor'])
        empty = self.client.get(
            reverse('customer_messages:api'),
            {'after': data['cursor']}, **POLL_HEADERS,
        ).json()
        self.assertEqual(empty['messages'], [])
        self.assertIsNone(empty['cursor'])
        self.assertIsNone(empty['read_cursor'])

    def test_page_issues_separate_poll_and_read_cursors(self):
        staff_reply = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Delivered on page',
        )
        self.client.force_login(self.customer)
        page = self.client.get(reverse('customer_messages:index'))
        html = page.content.decode()
        self.assertIn('data-poll-cursor="', html)
        self.assertIn('data-read-cursor="', html)
        poll_cursor = page.context['initial_poll_cursor']
        read_cursor = page.context['initial_read_cursor']
        self.assertNotEqual(poll_cursor, read_cursor)
        # Read cursor from the rendered page acknowledges all rendered messages.
        read = _post_json(
            self.client, reverse('customer_messages:read'),
            {'cursor': read_cursor},
        )
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read.json()['unread_count'], 0)

    def test_same_timestamp_messages_are_ordered_by_pk_for_unread(self):
        when = timezone.now()
        first = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='same-ts first', created_at=when,
        )
        second = _message(
            self.conversation, sender=self.admin, role='admin',
            body='same-ts second', created_at=when,
        )
        self.assertLess(first.pk, second.pk)
        self.client.force_login(self.customer)
        cursor_first = cursors.encode_cursor(
            cursors.SCOPE_CUSTOMER, self.conversation.pk,
            self.customer.pk, first.created_at, first.pk,
            cursors.PURPOSE_READ,
        )
        read = _post_json(
            self.client, reverse('customer_messages:read'),
            {'cursor': cursor_first},
        )
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read.json()['unread_count'], 1)

        cursor_second = cursors.encode_cursor(
            cursors.SCOPE_CUSTOMER, self.conversation.pk,
            self.customer.pk, second.created_at, second.pk,
            cursors.PURPOSE_READ,
        )
        read2 = _post_json(
            self.client, reverse('customer_messages:read'),
            {'cursor': cursor_second},
        )
        self.assertEqual(read2.json()['unread_count'], 0)

    def test_read_position_never_moves_backwards(self):
        later = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='later', created_at=timezone.now() + timedelta(seconds=5),
        )
        earlier = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='earlier', created_at=timezone.now(),
        )
        staff_cursor_later = cursors.encode_cursor(
            cursors.SCOPE_STAFF, self.conversation.pk,
            self.cashier.pk, later.created_at, later.pk,
            cursors.PURPOSE_READ,
        )
        staff_cursor_earlier = cursors.encode_cursor(
            cursors.SCOPE_STAFF, self.conversation.pk,
            self.cashier.pk, earlier.created_at, earlier.pk,
            cursors.PURPOSE_READ,
        )
        self.client.force_login(self.cashier)
        url = reverse('messaging:conversation_read', args=[self.conversation.pk])
        first = _post_json(
            self.client, url, {'cursor': staff_cursor_later},
        )
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.json()['advanced'])
        self.conversation.refresh_from_db()
        stored = (
            self.conversation.staff_read_at,
            self.conversation.staff_read_pk,
        )
        back = _post_json(
            self.client, url, {'cursor': staff_cursor_earlier},
        )
        self.assertEqual(back.status_code, 200)
        self.assertFalse(back.json()['advanced'])
        self.conversation.refresh_from_db()
        self.assertEqual(
            (self.conversation.staff_read_at, self.conversation.staff_read_pk),
            stored,
        )

    def test_invalid_cursors_are_rejected_without_changing_positions(self):
        other_customer = _customer()
        other_conv = _conversation(other_customer)
        other_msg = _message(other_conv, body='Other')
        self.client.force_login(self.customer)
        url = reverse('customer_messages:read')
        wrong_audience = cursors.encode_cursor(
            cursors.SCOPE_CUSTOMER, other_conv.pk,
            other_customer.pk, other_msg.created_at, other_msg.pk,
            cursors.PURPOSE_READ,
        )
        for token in ('not-a-token', '', 'a' * 2000, wrong_audience):
            with self.subTest(token=str(token)[:20]):
                response = _post_json(self.client, url, {'cursor': token})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()['error'], 'invalid_cursor')
        self.conversation.refresh_from_db()
        self.assertIsNone(self.conversation.customer_read_at)

    def test_scope_and_viewer_mismatch_are_rejected(self):
        # A staff token for cashier A must not work for customer or cashier B.
        staff_cursor = self._staff_cursor(self.cashier)
        self.client.force_login(self.customer)
        customer_read = _post_json(
            self.client, reverse('customer_messages:read'),
            {'cursor': staff_cursor},
        )
        self.assertEqual(customer_read.status_code, 400)

        self.client.force_login(self.admin)
        staff_read = _post_json(
            self.client,
            reverse('messaging:conversation_read', args=[self.conversation.pk]),
            {'cursor': staff_cursor},
        )
        self.assertEqual(staff_read.status_code, 400)
        self.conversation.refresh_from_db()
        self.assertIsNone(self.conversation.staff_read_at)

    def test_staff_send_cursor_cannot_acknowledge_customer_messages(self):
        self.client.force_login(self.cashier)
        url = reverse('messaging:conversation_send', args=[self.conversation.pk])
        send = _post_json(self.client, url, {'body': 'Staff reply'})
        self.assertEqual(send.status_code, 200)
        data = send.json()
        self.assertTrue(data['cursor'])
        self.assertNotIn('read_cursor', data)
        read = _post_json(
            self.client,
            reverse('messaging:conversation_read', args=[self.conversation.pk]),
            {'cursor': data['cursor']},
        )
        self.assertEqual(read.status_code, 400)
        self.conversation.refresh_from_db()
        self.assertIsNone(self.conversation.staff_read_at)

    def test_staff_cursor_from_other_conversation_rejected(self):
        other_customer = _customer()
        other_conv = _conversation(other_customer)
        other_msg = _message(other_conv, body='Other')
        token = cursors.encode_cursor(
            cursors.SCOPE_STAFF, other_conv.pk,
            self.cashier.pk, other_msg.created_at, other_msg.pk,
            cursors.PURPOSE_READ,
        )
        self.client.force_login(self.cashier)
        response = _post_json(
            self.client,
            reverse('messaging:conversation_read', args=[self.conversation.pk]),
            {'cursor': token},
        )
        self.assertEqual(response.status_code, 400)
        self.conversation.refresh_from_db()
        self.assertIsNone(self.conversation.staff_read_at)


class ReadPositionConcurrencyTests(TransactionTestCase):
    """Concurrent older/newer acknowledgements never move the marker back."""

    def test_concurrent_older_and_newer_acknowledgements_keep_newest_position(self):
        customer = _customer()
        cashier = _cashier()
        conversation = _conversation(customer)
        now = timezone.now()
        earlier = _message(
            conversation, sender=cashier, role='cashier',
            body='earlier', created_at=now - timedelta(seconds=10),
        )
        later = _message(
            conversation, sender=cashier, role='cashier',
            body='later', created_at=now,
        )
        barrier = threading.Barrier(2)
        errors = []
        lock = threading.Lock()

        def worker(message):
            barrier.wait()
            try:
                services.mark_read(
                    conversation, cursors.SCOPE_CUSTOMER,
                    message.created_at, message.pk,
                )
            except Exception as exc:  # pragma: no cover - failure reporting
                with lock:
                    errors.append(exc)
            finally:
                connections.close_all()

        threads = [
            threading.Thread(target=worker, args=(message,))
            for message in (earlier, later)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        conversation.refresh_from_db()
        self.assertEqual(
            (conversation.customer_read_at, conversation.customer_read_pk),
            (later.created_at, later.pk),
        )

    def test_older_acknowledgement_after_newer_is_a_no_op(self):
        customer = _customer()
        cashier = _cashier()
        conversation = _conversation(customer)
        now = timezone.now()
        earlier = _message(
            conversation, sender=cashier, role='cashier',
            body='earlier', created_at=now - timedelta(seconds=10),
        )
        later = _message(
            conversation, sender=cashier, role='cashier', body='later',
            created_at=now,
        )
        first, advanced = services.mark_read(
            conversation, cursors.SCOPE_CUSTOMER,
            later.created_at, later.pk,
        )
        self.assertTrue(advanced)
        second, advanced_back = services.mark_read(
            conversation, cursors.SCOPE_CUSTOMER,
            earlier.created_at, earlier.pk,
        )
        self.assertFalse(advanced_back)
        second.refresh_from_db()
        self.assertEqual(
            (second.customer_read_at, second.customer_read_pk),
            (later.created_at, later.pk),
        )


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------

class MessagingPollingTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.cashier = _cashier()
        self.conversation = _conversation(self.customer)
        self.first = _message(
            self.conversation, sender=self.customer, role='customer',
            body='first', created_at=timezone.now() - timedelta(minutes=2),
        )
        self.second = _message(
            self.conversation, sender=self.customer, role='customer',
            body='second', created_at=timezone.now() - timedelta(minutes=1),
        )

    def test_cursor_filtering_returns_only_newer_messages(self):
        self.client.force_login(self.customer)
        initial = _customer_poll(self.client).json()
        self.assertEqual(
            [row['body'] for row in initial['messages']],
            ['first', 'second'],
        )
        token = initial['cursor']
        empty = self.client.get(
            reverse('customer_messages:api'), {'after': token}, **POLL_HEADERS,
        )
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.json()['messages'], [])
        self.assertIsNone(empty.json()['cursor'])

        _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='third', created_at=timezone.now(),
        )
        newer = self.client.get(
            reverse('customer_messages:api'), {'after': token}, **POLL_HEADERS,
        )
        self.assertEqual(
            [row['body'] for row in newer.json()['messages']], ['third'],
        )

    def test_response_cap_is_50_messages(self):
        when = timezone.now() - timedelta(minutes=1)
        Message.objects.filter(pk=self.first.pk).delete()
        Message.objects.filter(pk=self.second.pk).delete()
        for index in range(60):
            _message(
                self.conversation, sender=self.customer, role='customer',
                body=f'bulk {index}', created_at=when,
            )
        self.client.force_login(self.customer)
        page1 = _customer_poll(self.client)
        self.assertEqual(page1.status_code, 200)
        data1 = page1.json()
        self.assertEqual(len(data1['messages']), 50)
        ids1 = [row['id'] for row in data1['messages']]

        page2 = self.client.get(
            reverse('customer_messages:api'),
            {'after': data1['cursor']}, **POLL_HEADERS,
        )
        data2 = page2.json()
        self.assertEqual(len(data2['messages']), 10)
        ids2 = [row['id'] for row in data2['messages']]
        self.assertFalse(set(ids1) & set(ids2))
        self.assertEqual(len(ids1) + len(ids2), 60)

        page3 = self.client.get(
            reverse('customer_messages:api'),
            {'after': data2['cursor']}, **POLL_HEADERS,
        )
        self.assertEqual(page3.json()['messages'], [])

    def test_same_timestamp_pagination_does_not_duplicate(self):
        when = timezone.now()
        Message.objects.filter(pk__in=[self.first.pk, self.second.pk]).delete()
        first = _message(
            self.conversation, sender=self.customer, role='customer',
            body='same1', created_at=when,
        )
        second = _message(
            self.conversation, sender=self.customer, role='customer',
            body='same2', created_at=when,
        )
        token = cursors.encode_cursor(
            cursors.SCOPE_CUSTOMER, self.conversation.pk,
            self.customer.pk, first.created_at, first.pk,
            cursors.PURPOSE_POLL,
        )
        self.client.force_login(self.customer)
        response = self.client.get(
            reverse('customer_messages:api'), {'after': token}, **POLL_HEADERS,
        )
        rows = response.json()['messages']
        self.assertEqual([row['id'] for row in rows], [second.pk])

    def test_polling_error_and_cursor_handling(self):
        self.client.force_login(self.customer)
        bad = self.client.get(
            reverse('customer_messages:api'),
            {'after': 'not-a-cursor'}, **POLL_HEADERS,
        )
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json()['error'], 'invalid_cursor')
        self.assertEqual(bad['Cache-Control'], 'no-store')

    def test_expired_idle_session_poll_returns_json_401(self):
        self.client.force_login(self.customer)
        session = self.client.session
        session['last_activity'] = time.time() - 6 * 60
        session.save()
        with override_settings(SESSION_IDLE_TIMEOUT_MINUTES=5):
            response = _customer_poll(self.client)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'session_expired')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_no_cross_conversation_data_leakage(self):
        other = _customer()
        other_conv = _conversation(other)
        _message(other_conv, body='secret other message')
        self.client.force_login(self.customer)
        response = _customer_poll(self.client)
        bodies = [row['body'] for row in response.json()['messages']]
        self.assertNotIn('secret other message', bodies)
        self.assertEqual(set(bodies), {'first', 'second'})

        # Staff APIs are scoped to the requested conversation.
        self.client.force_login(self.cashier)
        api = self.client.get(
            reverse('messaging:conversation_api', args=[self.conversation.pk]),
            **POLL_HEADERS,
        )
        self.assertNotIn(
            'secret other message',
            [row['body'] for row in api.json()['messages']],
        )

    def test_cache_control_no_store_on_private_responses(self):
        self.client.force_login(self.customer)
        page = self.client.get(reverse('customer_messages:index'))
        self.assertEqual(page['Cache-Control'], 'no-store')
        api = _customer_poll(self.client)
        self.assertEqual(api['Cache-Control'], 'no-store')
        send = _send_customer(self.client, 'Cache check')
        self.assertEqual(send['Cache-Control'], 'no-store')
        read = _post_json(
            self.client, reverse('customer_messages:read'), {'cursor': 'bad'},
        )
        self.assertEqual(read['Cache-Control'], 'no-store')

        conversation = Conversation.objects.get(customer=self.customer)
        self.client.force_login(self.cashier)
        for url in (
            reverse('messaging:inbox'),
            reverse('messaging:conversation', args=[conversation.pk]),
        ):
            response = self.client.get(url)
            self.assertEqual(response['Cache-Control'], 'no-store')
        for url in (
            reverse('messaging:api_unread'),
            reverse('messaging:conversation_api', args=[conversation.pk]),
        ):
            response = self.client.get(url, **POLL_HEADERS)
            self.assertEqual(response['Cache-Control'], 'no-store')

    def test_exact_chat_polling_paths_are_recognized(self):
        factory = RequestFactory()
        approved = [
            '/customers/messages/api/',
            '/messages/manage/api/unread/',
            '/messages/manage/12/api/',
        ]
        for path in approved:
            with self.subTest(path=path):
                self.assertTrue(is_poll_request(
                    factory.get(path, HTTP_X_KDM_POLL='1')
                ))
                self.assertFalse(is_poll_request(factory.get(path)))
        rejected = [
            '/customers/messages/',
            '/customers/messages/send/',
            '/customers/messages/read/',
            '/customers/messages/api/extra/',
            '/messages/manage/',
            '/messages/manage/api/unread/extra/',
            '/messages/manage/12/',
            '/messages/manage/12/send/',
            '/messages/manage/12/read/',
            '/messages/manage/12/api/extra/',
            '/customers/orders/',
        ]
        for path in rejected:
            with self.subTest(path=path):
                self.assertFalse(is_poll_request(
                    factory.get(path, HTTP_X_KDM_POLL='1')
                ))


# ---------------------------------------------------------------------------
# XSS protection
# ---------------------------------------------------------------------------

class XssProtectionTests(TestCase):
    PAYLOAD = '<script>alert("xss")</script><img src=x onerror="evil()">'

    def setUp(self):
        self.customer = _customer()
        self.cashier = _cashier()
        self.conversation = _conversation(self.customer)
        self.staff_message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body=self.PAYLOAD,
        )

    def test_html_payload_is_escaped_in_customer_and_staff_templates(self):
        self.client.force_login(self.customer)
        page = self.client.get(reverse('customer_messages:index'))
        html = page.content.decode()
        self.assertIn('&lt;script&gt;alert', html)
        self.assertNotIn('<script>alert("xss")</script>', html)
        self.assertNotIn('<img src=x onerror=', html)

        self.client.force_login(self.cashier)
        staff_page = self.client.get(
            reverse('messaging:conversation', args=[self.conversation.pk]),
        )
        staff_html = staff_page.content.decode()
        self.assertIn('&lt;script&gt;alert', staff_html)
        self.assertNotIn('<script>alert("xss")</script>', staff_html)

        inbox = self.client.get(reverse('messaging:inbox'))
        inbox_html = inbox.content.decode()
        self.assertNotIn('<script>alert("xss")</script>', inbox_html)

    def test_api_returns_plain_body_for_textcontent_rendering(self):
        self.client.force_login(self.customer)
        response = _customer_poll(self.client)
        self.assertEqual(response['Content-Type'], 'application/json')
        bodies = [row['body'] for row in response.json()['messages']]
        self.assertIn(self.PAYLOAD, bodies)

    def test_templates_do_not_use_safe_filter(self):
        base = pathlib.Path(settings.BASE_DIR)
        for relative in (
            'templates/customers/messages.html',
            'templates/messaging/inbox.html',
            'templates/messaging/conversation.html',
        ):
            with self.subTest(template=relative):
                source = (base / relative).read_text(encoding='utf-8')
                self.assertNotIn('|safe', source)

    def test_javascript_uses_textcontent_not_innerhtml(self):
        source = (
            pathlib.Path(settings.BASE_DIR) / 'static/js/chat_polling.js'
        ).read_text(encoding='utf-8')
        self.assertIn('textContent', source)
        self.assertNotIn('innerHTML', source)


# ---------------------------------------------------------------------------
# Phase 6 Step 1 — Staff message rate limiting
# ---------------------------------------------------------------------------
class StaffRateLimitTests(TestCase):
    """Staff sends are limited to CHAT_STAFF_MESSAGE_RATE_LIMIT per window.

    Uses override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=3) throughout so
    tests run in milliseconds with a small slot count, matching the shape of
    the existing customer rate-limit tests.
    """

    def setUp(self):
        self.customer = _customer()
        self.cashier = _cashier()
        self.admin = _admin()
        self.conversation, _ = services.send_customer_message(
            self.customer, 'Opening message',
        )
        from apps.messaging.models import StaffMessageRateLimitSlot
        self.SlotModel = StaffMessageRateLimitSlot

    # -- Service-layer tests --------------------------------------------------

    @override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=3, CHAT_STAFF_MESSAGE_RATE_WINDOW=60)
    def test_staff_can_send_up_to_configured_limit(self):
        for index in range(3):
            services.send_staff_message(self.conversation, self.cashier, f'msg {index}')
        self.assertEqual(
            Message.objects.filter(
                sender=self.cashier, sender_role=Message.ROLE_CASHIER,
            ).count(),
            3,
        )

    @override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=3, CHAT_STAFF_MESSAGE_RATE_WINDOW=60)
    def test_staff_send_beyond_limit_raises_rate_limited(self):
        for index in range(3):
            services.send_staff_message(self.conversation, self.cashier, f'ok {index}')
        with self.assertRaises(services.RateLimited):
            services.send_staff_message(self.conversation, self.cashier, 'blocked')
        self.assertFalse(Message.objects.filter(body='blocked').exists())

    @override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=3, CHAT_STAFF_MESSAGE_RATE_WINDOW=60)
    def test_rate_limited_has_correct_retry_after(self):
        now = timezone.now()
        with mock.patch('apps.messaging.services.timezone.now', return_value=now):
            for index in range(3):
                services.send_staff_message(self.conversation, self.cashier, f'ok {index}')
            with self.assertRaises(services.RateLimited) as cm:
                services.send_staff_message(self.conversation, self.cashier, 'blocked')
        self.assertGreater(cm.exception.retry_after, 0)
        self.assertLessEqual(cm.exception.retry_after, 60)

    @override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=3, CHAT_STAFF_MESSAGE_RATE_WINDOW=60)
    def test_different_staff_users_have_independent_quotas(self):
        for index in range(3):
            services.send_staff_message(self.conversation, self.cashier, f'cashier {index}')
        with self.assertRaises(services.RateLimited):
            services.send_staff_message(self.conversation, self.cashier, 'cashier blocked')
        # Admin has an independent quota -- this must not raise.
        services.send_staff_message(self.conversation, self.admin, 'admin ok')
        self.assertTrue(Message.objects.filter(body='admin ok').exists())

    @override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=3, CHAT_STAFF_MESSAGE_RATE_WINDOW=60)
    def test_customer_quota_is_independent_of_staff_quota(self):
        """Exhausting the staff quota must not affect the customer's slots."""
        from apps.messaging.models import MessageRateLimitSlot
        for index in range(3):
            services.send_staff_message(self.conversation, self.cashier, f's {index}')
        with self.assertRaises(services.RateLimited):
            services.send_staff_message(self.conversation, self.cashier, 'staff blocked')
        # The customer can still send even though the staff quota is exhausted.
        services.send_customer_message(self.customer, 'customer ok')
        self.assertTrue(Message.objects.filter(body='customer ok').exists())
        # Staff slots must never appear in the customer MessageRateLimitSlot table.
        self.assertFalse(
            MessageRateLimitSlot.objects.filter(customer=self.cashier).exists()
        )

    @override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=3, CHAT_STAFF_MESSAGE_RATE_WINDOW=60)
    def test_failed_send_does_not_consume_staff_slot(self):
        """A RuntimeError inside the transaction rolls back the slot claim."""
        with mock.patch.object(
            Message.objects, 'create', side_effect=RuntimeError('db exploded'),
        ):
            with self.assertRaises(RuntimeError):
                services.send_staff_message(
                    self.conversation, self.cashier, 'will fail',
                )
        self.assertFalse(
            self.SlotModel.objects.filter(
                staff=self.cashier, used_at__isnull=False,
            ).exists()
        )
        # The staff member can still send up to the full limit after the failure.
        for index in range(3):
            services.send_staff_message(self.conversation, self.cashier, f'ok {index}')
        self.assertEqual(
            Message.objects.filter(
                sender=self.cashier, sender_role=Message.ROLE_CASHIER,
            ).count(),
            3,
        )

    @override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=3, CHAT_STAFF_MESSAGE_RATE_WINDOW=60)
    def test_expired_slots_become_available_again(self):
        now = timezone.now()
        with mock.patch('apps.messaging.services.timezone.now', return_value=now):
            for index in range(3):
                services.send_staff_message(self.conversation, self.cashier, f'w1 {index}')
            with self.assertRaises(services.RateLimited):
                services.send_staff_message(self.conversation, self.cashier, 'w1 blocked')
        later = now + timedelta(minutes=2)
        with mock.patch('apps.messaging.services.timezone.now', return_value=later):
            services.send_staff_message(self.conversation, self.cashier, 'w2 ok')
        self.assertTrue(Message.objects.filter(body='w2 ok').exists())

    # -- View-layer tests -----------------------------------------------------

    @override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=3, CHAT_STAFF_MESSAGE_RATE_WINDOW=60)
    def test_view_returns_200_within_limit(self):
        self.client.force_login(self.cashier)
        url = reverse('messaging:conversation_send', args=[self.conversation.pk])
        for index in range(3):
            response = _post_json(self.client, url, {'body': f'msg {index}'})
            self.assertEqual(response.status_code, 200, f'send {index} unexpectedly failed')

    @override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=3, CHAT_STAFF_MESSAGE_RATE_WINDOW=60)
    def test_view_returns_429_when_staff_limit_exceeded(self):
        self.client.force_login(self.cashier)
        url = reverse('messaging:conversation_send', args=[self.conversation.pk])
        for index in range(3):
            _post_json(self.client, url, {'body': f'msg {index}'})
        response = _post_json(self.client, url, {'body': 'over limit'})
        self.assertEqual(response.status_code, 429)
        data = response.json()
        self.assertEqual(data['error'], 'rate_limited')
        self.assertIn('retry_after', data)
        self.assertGreater(data['retry_after'], 0)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertFalse(Message.objects.filter(body='over limit').exists())

    @override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=3, CHAT_STAFF_MESSAGE_RATE_WINDOW=60)
    def test_view_429_does_not_expose_internal_details(self):
        self.client.force_login(self.cashier)
        url = reverse('messaging:conversation_send', args=[self.conversation.pk])
        for index in range(3):
            _post_json(self.client, url, {'body': f'msg {index}'})
        response = _post_json(self.client, url, {'body': 'over limit'})
        self.assertEqual(response.status_code, 429)
        allowed_keys = {'error', 'message', 'retry_after'}
        unexpected = set(response.json().keys()) - allowed_keys
        self.assertFalse(unexpected, f'Unexpected keys in 429 body: {unexpected}')

    @override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=3, CHAT_STAFF_MESSAGE_RATE_WINDOW=60)
    def test_customer_view_unaffected_by_staff_rate_limit(self):
        """Exhausting the staff limit must not block the customer send view."""
        for index in range(3):
            services.send_staff_message(self.conversation, self.cashier, f's {index}')
        self.client.force_login(self.customer)
        response = _send_customer(self.client, 'customer send ok')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])

    @override_settings(CHAT_MESSAGE_RATE_LIMIT=5, CHAT_MESSAGE_RATE_WINDOW=60)
    def test_existing_customer_rate_limit_still_works(self):
        """Smoke-check that the new staff model did not disturb customer limits."""
        # setUp already consumed one slot by sending the opening message, so
        # only 4 more sends are available before the limit of 5 is reached.
        self.client.force_login(self.customer)
        for index in range(4):
            response = _send_customer(self.client, f'cust {index}')
            self.assertEqual(response.status_code, 200)
        blocked = _send_customer(self.client, 'cust blocked')
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()['error'], 'rate_limited')


class StaffRateLimitConcurrencyTests(TransactionTestCase):
    """Concurrent staff sends must never exceed CHAT_STAFF_MESSAGE_RATE_LIMIT.

    Uses threading to match the shape of RateLimitConcurrencyTests.  Three
    workers each attempt 4 sends (12 total) against a limit of 5; exactly 5
    must succeed and 7 must be rejected.
    """

    @override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=5, CHAT_STAFF_MESSAGE_RATE_WINDOW=60)
    def test_concurrent_staff_sends_never_exceed_limit(self):
        customer = _customer()
        cashier = _cashier()
        conversation, _ = services.send_customer_message(customer, 'seed')

        fixed_now = timezone.now()
        barrier = threading.Barrier(3)
        results = {'ok': 0, 'limited': 0, 'errors': []}
        lock = threading.Lock()

        def worker(worker_id):
            barrier.wait()
            try:
                for index in range(4):
                    try:
                        services.send_staff_message(
                            conversation, cashier, f'w{worker_id}-{index}',
                        )
                        with lock:
                            results['ok'] += 1
                    except services.RateLimited:
                        with lock:
                            results['limited'] += 1
                    except OperationalError as exc:
                        with lock:
                            results['errors'].append(str(exc))
            finally:
                connections.close_all()

        with mock.patch(
            'apps.messaging.services.timezone.now', return_value=fixed_now,
        ):
            threads = [
                threading.Thread(target=worker, args=(worker_id,))
                for worker_id in range(3)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        created = Message.objects.filter(
            sender=cashier,
            sender_role=Message.ROLE_CASHIER,
        ).count()

        self.assertEqual(results['errors'], [])
        self.assertEqual(results['ok'], 5)
        self.assertEqual(results['limited'], 7)
        self.assertEqual(created, 5)


# ---------------------------------------------------------------------------
# Phase 6 Step 2 — Messaging audit logging
# ---------------------------------------------------------------------------
class MessagingAuditTests(TestCase):
    """Audit rows are written for messaging events, and only for successes.

    The audit call sites are registered through ``transaction.on_commit``, so
    under ``TestCase`` (which wraps each test in an outer transaction that
    never commits) the callbacks must be executed explicitly.  Every action
    under test therefore runs inside ``self.captureOnCommitCallbacks(
    execute=True)``, the same convention the orders test suite uses for its
    on_commit assertions.
    """

    SECRET_BODY = 'SECRET-BODY-DO-NOT-LOG'

    def setUp(self):
        self.customer = _customer(email=f'audit-{_uid()}@example.com')
        self.cashier = _cashier()
        self.conversation = _conversation(self.customer)
        self.staff_message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='staff seed',
        )
        from apps.audit.models import AuditLog
        AuditLog.objects.all().delete()

    def _staff_read_url(self):
        return reverse(
            'messaging:conversation_read', args=[self.conversation.pk],
        )

    def _read_cursor(self, scope, viewer, message=None):
        message = message or self.staff_message
        return cursors.encode_cursor(
            scope, self.conversation.pk, viewer.pk,
            message.created_at, message.pk, cursors.PURPOSE_READ,
        )

    def test_customer_send_audits_conversation_then_message(self):
        from apps.audit.models import AuditLog
        fresh_customer = _customer()
        with self.captureOnCommitCallbacks(execute=True):
            conversation, message = services.send_customer_message(
                fresh_customer, self.SECRET_BODY,
            )
        created = AuditLog.objects.filter(
            action='messaging.conversation_created',
        )
        self.assertEqual(created.count(), 1)
        row = created.get()
        self.assertEqual(row.user_id, fresh_customer.pk)
        self.assertEqual(row.object_type, 'conversation')
        self.assertEqual(row.object_id, str(conversation.pk))
        self.assertEqual(row.object_repr, str(conversation))

        sent = AuditLog.objects.filter(
            action='messaging.customer_message_sent',
        )
        self.assertEqual(sent.count(), 1)
        sent_row = sent.get()
        self.assertEqual(sent_row.user_id, fresh_customer.pk)
        self.assertEqual(sent_row.object_type, 'message')
        self.assertEqual(sent_row.object_id, str(message.pk))
        self.assertEqual(sent_row.detail, f'conversation={conversation.pk}')

        # A second send appends a message event but never a second
        # conversation-created event.
        with self.captureOnCommitCallbacks(execute=True):
            services.send_customer_message(fresh_customer, 'follow up')
        self.assertEqual(
            AuditLog.objects.filter(
                action='messaging.conversation_created',
            ).count(),
            1,
        )
        self.assertEqual(
            AuditLog.objects.filter(
                action='messaging.customer_message_sent',
            ).count(),
            2,
        )

    def test_staff_send_is_audited_with_staff_actor(self):
        from apps.audit.models import AuditLog
        with self.captureOnCommitCallbacks(execute=True):
            _, message = services.send_staff_message(
                self.conversation, self.cashier, self.SECRET_BODY,
            )
        rows = AuditLog.objects.filter(
            action='messaging.staff_message_sent',
        )
        self.assertEqual(rows.count(), 1)
        row = rows.get()
        self.assertEqual(row.user_id, self.cashier.pk)
        self.assertEqual(row.object_type, 'message')
        self.assertEqual(row.object_id, str(message.pk))
        self.assertEqual(row.detail, f'conversation={self.conversation.pk}')
        # No conversation-created event fires for a staff reply.
        self.assertFalse(
            AuditLog.objects.filter(
                action='messaging.conversation_created',
            ).exists()
        )

    def test_staff_read_advancement_is_audited_once(self):
        from apps.audit.models import AuditLog
        token = self._read_cursor(cursors.SCOPE_STAFF, self.cashier)
        self.client.force_login(self.cashier)
        url = self._staff_read_url()
        with self.captureOnCommitCallbacks(execute=True):
            response = _post_json(self.client, url, {'cursor': token})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['advanced'])

        rows = AuditLog.objects.filter(action='messaging.staff_read')
        self.assertEqual(rows.count(), 1)
        row = rows.get()
        self.assertEqual(row.user_id, self.cashier.pk)
        self.assertEqual(row.object_type, 'conversation')
        self.assertEqual(row.object_id, str(self.conversation.pk))

        # Acknowledging the same position again does not advance the cursor
        # and must not add another audit row.
        with self.captureOnCommitCallbacks(execute=True):
            again = _post_json(self.client, url, {'cursor': token})
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.json()['advanced'])
        self.assertEqual(
            AuditLog.objects.filter(action='messaging.staff_read').count(), 1,
        )

    def test_customer_read_is_never_audited(self):
        from apps.audit.models import AuditLog
        token = self._read_cursor(cursors.SCOPE_CUSTOMER, self.customer)
        self.client.force_login(self.customer)
        with self.captureOnCommitCallbacks(execute=True):
            response = _post_json(
                self.client, reverse('customer_messages:read'),
                {'cursor': token},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_failed_send_is_not_audited(self):
        from apps.audit.models import AuditLog
        with mock.patch.object(
            Message.objects, 'create', side_effect=RuntimeError('db exploded'),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(RuntimeError):
                    services.send_staff_message(
                        self.conversation, self.cashier, 'will fail',
                    )
        self.assertEqual(AuditLog.objects.count(), 0)

    @override_settings(
        CHAT_STAFF_MESSAGE_RATE_LIMIT=3, CHAT_STAFF_MESSAGE_RATE_WINDOW=60,
    )
    def test_rate_limited_send_is_not_audited(self):
        from apps.audit.models import AuditLog
        with self.captureOnCommitCallbacks(execute=True):
            for index in range(3):
                services.send_staff_message(
                    self.conversation, self.cashier, f'ok {index}',
                )
            with self.assertRaises(services.RateLimited):
                services.send_staff_message(
                    self.conversation, self.cashier, 'blocked',
                )
        # Exactly one audit row per successful send; the rejected fourth send
        # produced neither a message nor an audit entry.
        self.assertEqual(
            AuditLog.objects.filter(
                action='messaging.staff_message_sent',
            ).count(),
            3,
        )
        self.assertEqual(AuditLog.objects.count(), 3)

    def test_audit_rows_omit_bodies_and_pii(self):
        from apps.audit.models import AuditLog
        with self.captureOnCommitCallbacks(execute=True):
            services.send_customer_message(self.customer, self.SECRET_BODY)
            services.send_staff_message(
                self.conversation, self.cashier, self.SECRET_BODY,
            )
            token = self._read_cursor(cursors.SCOPE_STAFF, self.cashier)
        self.client.force_login(self.cashier)
        with self.captureOnCommitCallbacks(execute=True):
            _post_json(self.client, self._staff_read_url(), {'cursor': token})

        forbidden = [
            self.SECRET_BODY,
            self.customer.email,
            self.customer.username,
        ]
        for row in AuditLog.objects.all():
            fields = (row.action, row.object_type, row.object_id,
                      row.object_repr, row.detail)
            for secret in forbidden:
                for field in fields:
                    self.assertNotIn(
                        secret, field,
                        f'{secret!r} leaked into audit field {field!r}',
                    )
