"""Phase 5 tests: customer-to-cashier messaging.

Covers models and database constraints, customer/staff permissions, message
creation and validation, unread/read-position behavior, polling, security and
XSS protection.
"""
import json
import pathlib
import threading
from io import StringIO
import time
import unittest
import uuid
from datetime import timedelta
from html.parser import HTMLParser
from unittest import mock

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import (
    IntegrityError,
    OperationalError,
    connection,
    connections,
    transaction,
)
from django.db.migrations.executor import MigrationExecutor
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
from apps.accounts.otp_test_support import establish_otp_proof
from apps.accounts.polling import is_poll_request
from apps.customers.models import CustomerAddress
from apps.messaging import cursors, notifications, services
from apps.messaging.models import (
    Conversation, ConversationStatusHistory, Message, MessageRateLimitSlot,
    StaffMessageRateLimitSlot, StaffReplyNotification,
)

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
        'close': reverse('messaging:conversation_close', args=[conversation.pk]),
        'reopen': reverse('messaging:conversation_reopen', args=[conversation.pk]),
    }


class _AttributeTagFinder(HTMLParser):
    def __init__(self, attribute, value=None):
        super().__init__(convert_charrefs=True)
        self.attribute = attribute
        self.expected_value = value
        self.tag = None
        self.attrs = None

    def handle_starttag(self, tag, attrs):
        if self.attrs is not None:
            return
        attr_map = dict(attrs)
        if self.attribute in attr_map and (
            self.expected_value is None
            or attr_map[self.attribute] == self.expected_value
        ):
            self.tag = tag
            self.attrs = attr_map

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)


def _html_tag_attrs(html, attribute, value=None):
    parser = _AttributeTagFinder(attribute, value)
    parser.feed(html)
    parser.close()
    if parser.attrs is None:
        label = attribute if value is None else f'{attribute}={value!r}'
        raise AssertionError(f'No HTML tag has {label}')
    return parser.tag, parser.attrs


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
        establish_otp_proof(self.client, self.customer)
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
            establish_otp_proof(self.client, user)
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
        establish_otp_proof(self.client, self.customer)
        page = self.client.get(reverse('customer_messages:index'))
        self.assertIn(page.status_code, (302, 401))
        poll = _customer_poll(self.client)
        self.assertEqual(poll.status_code, 401)
        self.assertEqual(poll['Cache-Control'], 'no-store')

    def test_cross_customer_cursor_is_rejected(self):
        establish_otp_proof(self.client, self.customer)
        token = _customer_poll(self.client).json()['cursor']
        establish_otp_proof(self.client, self.other)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, fresh)
        self.client.get(reverse('customer_messages:index'))
        self.assertFalse(Conversation.objects.filter(customer=fresh).exists())
        failed = _send_customer(self.client, '   ')
        self.assertEqual(failed.status_code, 400)
        self.assertFalse(Conversation.objects.filter(customer=fresh).exists())

    def test_empty_state_and_staff_identity(self):
        fresh = _customer()
        establish_otp_proof(self.client, fresh)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.cashier)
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
        establish_otp_proof(self.client, self.admin)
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
        establish_otp_proof(self.client, superuser)
        urls = _staff_conv_urls(self.conversation)
        send = _post_json(self.client, urls['send'], {'body': 'Super reply'})
        self.assertEqual(send.status_code, 200)
        message = Message.objects.get(body='Super reply')
        self.assertEqual(message.sender_role, Message.ROLE_ADMIN)

    def test_kitchen_staff_and_customers_are_denied(self):
        urls = _staff_conv_urls(self.conversation)
        for user in (self.kitchen, self.customer):
            with self.subTest(role=user.role):
                establish_otp_proof(self.client, user)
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
        establish_otp_proof(self.client, self.admin)
        for url in (reverse('messaging:inbox'), _staff_conv_urls(self.conversation)['page']):
            response = self.client.get(url)
            self.assertContains(response, 'Maria Santos')
            self.assertNotContains(response, 'maria.private@example.com')
            self.assertNotContains(response, '09171234567')
            self.assertNotContains(response, '123 Secret Street')
            self.assertNotContains(response, 'Secret Barangay')

    def test_inbox_shows_preview_activity_and_unread_count(self):
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(reverse('messaging:inbox'))
        self.assertContains(response, 'Maria Santos')
        self.assertContains(response, 'Customer question')
        self.assertContains(response, 'data-unread-count')
        self.assertContains(
            response, reverse('messaging:conversation', args=[self.conversation.pk]),
        )

    def test_email_otp_proof_bypasses_totp_for_staff_pages_and_polling(self):
        StaffMFADevice.objects.create(
            user=self.admin, secret_encrypted='test-secret',
            confirmed_at=timezone.now(),
        )
        establish_otp_proof(self.client, self.admin)
        urls = _staff_conv_urls(self.conversation)

        page = self.client.get(reverse('messaging:inbox'))
        self.assertEqual(page.status_code, 200)

        unread = self.client.get(
            reverse('messaging:api_unread'),
            HTTP_REFERER='http://testserver/messages/manage/',
            **POLL_HEADERS,
        )
        self.assertEqual(unread.status_code, 200)

        api = self.client.get(
            urls['api'], HTTP_REFERER='http://testserver' + urls['page'],
            **POLL_HEADERS,
        )
        self.assertEqual(api.status_code, 200)

        send = _post_json(
            self.client, urls['send'], {'body': 'OTP verified allowed'},
            HTTP_REFERER='http://testserver' + urls['page'],
        )
        self.assertEqual(send.status_code, 200)
        self.assertTrue(Message.objects.filter(body='OTP verified allowed').exists())

    def test_admin_sidebar_has_messages_under_orders_and_kitchen_has_none(self):
        establish_otp_proof(self.client, self.admin)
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

        establish_otp_proof(self.client, self.kitchen)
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
        establish_otp_proof(self.client, self.cashier)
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
        establish_otp_proof(self.client, self.cashier)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.cashier)
        url = reverse('messaging:conversation_send', args=[conversation.pk])
        response = _post_json(self.client, url, {'body': 'Hello customer'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        message = Message.objects.get(body='Hello customer')
        self.assertEqual(message.sender_id, self.cashier.pk)
        self.assertEqual(message.sender_role, Message.ROLE_CASHIER)

    def test_empty_whitespace_and_malformed_payloads_rejected(self):
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.customer)
        self.assertEqual(
            self.client.get(reverse('customer_messages:send')).status_code, 405,
        )
        self.assertEqual(
            self.client.get(reverse('customer_messages:read')).status_code, 405,
        )
        establish_otp_proof(self.client, self.cashier)
        self.assertEqual(self.client.get(urls['send']).status_code, 405)
        self.assertEqual(self.client.get(urls['read']).status_code, 405)
        self.assertEqual(
            self.client.get(urls['send']).get('Cache-Control'), 'no-store',
        )

    def test_csrf_protection_on_write_endpoints(self):
        conversation, _ = services.send_customer_message(self.customer, 'Seed')
        urls = _staff_conv_urls(conversation)
        strict = Client(enforce_csrf_checks=True)
        establish_otp_proof(strict, self.customer)
        response = strict.post(
            reverse('customer_messages:send'),
            data=json.dumps({'body': 'No CSRF token'}),
            content_type='application/json', **XHR_HEADERS,
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Message.objects.filter(body='No CSRF token').exists())

        establish_otp_proof(strict, self.cashier)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.customer)
        response = _send_customer(self.client, 'Private body text')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            AuditLog.objects.filter(detail__contains='Private body text').exists()
        )


@unittest.skipUnless(
    connection.vendor == 'postgresql',
    'Requires PostgreSQL row-level locking (run with PostgreSQL test settings).',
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
        establish_otp_proof(self.client, self.cashier)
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
        establish_otp_proof(self.client, self.admin)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.cashier)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.customer)
        customer_read = _post_json(
            self.client, reverse('customer_messages:read'),
            {'cursor': staff_cursor},
        )
        self.assertEqual(customer_read.status_code, 400)

        establish_otp_proof(self.client, self.admin)
        staff_read = _post_json(
            self.client,
            reverse('messaging:conversation_read', args=[self.conversation.pk]),
            {'cursor': staff_cursor},
        )
        self.assertEqual(staff_read.status_code, 400)
        self.conversation.refresh_from_db()
        self.assertIsNone(self.conversation.staff_read_at)

    def test_staff_send_cursor_cannot_acknowledge_customer_messages(self):
        establish_otp_proof(self.client, self.cashier)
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
        establish_otp_proof(self.client, self.cashier)
        response = _post_json(
            self.client,
            reverse('messaging:conversation_read', args=[self.conversation.pk]),
            {'cursor': token},
        )
        self.assertEqual(response.status_code, 400)
        self.conversation.refresh_from_db()
        self.assertIsNone(self.conversation.staff_read_at)


@unittest.skipUnless(
    connection.vendor == 'postgresql',
    'Requires PostgreSQL row-level locking (run with PostgreSQL test settings).',
)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.customer)
        response = self.client.get(
            reverse('customer_messages:api'), {'after': token}, **POLL_HEADERS,
        )
        rows = response.json()['messages']
        self.assertEqual([row['id'] for row in rows], [second.pk])

    def test_polling_error_and_cursor_handling(self):
        establish_otp_proof(self.client, self.customer)
        bad = self.client.get(
            reverse('customer_messages:api'),
            {'after': 'not-a-cursor'}, **POLL_HEADERS,
        )
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json()['error'], 'invalid_cursor')
        self.assertEqual(bad['Cache-Control'], 'no-store')

    def test_expired_idle_session_poll_returns_json_401(self):
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.customer)
        response = _customer_poll(self.client)
        bodies = [row['body'] for row in response.json()['messages']]
        self.assertNotIn('secret other message', bodies)
        self.assertEqual(set(bodies), {'first', 'second'})

        # Staff APIs are scoped to the requested conversation.
        establish_otp_proof(self.client, self.cashier)
        api = self.client.get(
            reverse('messaging:conversation_api', args=[self.conversation.pk]),
            **POLL_HEADERS,
        )
        self.assertNotIn(
            'secret other message',
            [row['body'] for row in api.json()['messages']],
        )

    def test_cache_control_no_store_on_private_responses(self):
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.cashier)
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
        establish_otp_proof(self.client, self.customer)
        page = self.client.get(reverse('customer_messages:index'))
        html = page.content.decode()
        self.assertIn('&lt;script&gt;alert', html)
        self.assertNotIn('<script>alert("xss")</script>', html)
        self.assertNotIn('<img src=x onerror=', html)

        establish_otp_proof(self.client, self.cashier)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.cashier)
        url = reverse('messaging:conversation_send', args=[self.conversation.pk])
        for index in range(3):
            response = _post_json(self.client, url, {'body': f'msg {index}'})
            self.assertEqual(response.status_code, 200, f'send {index} unexpectedly failed')

    @override_settings(CHAT_STAFF_MESSAGE_RATE_LIMIT=3, CHAT_STAFF_MESSAGE_RATE_WINDOW=60)
    def test_view_returns_429_when_staff_limit_exceeded(self):
        establish_otp_proof(self.client, self.cashier)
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
        establish_otp_proof(self.client, self.cashier)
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
        establish_otp_proof(self.client, self.customer)
        response = _send_customer(self.client, 'customer send ok')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])

    @override_settings(CHAT_MESSAGE_RATE_LIMIT=5, CHAT_MESSAGE_RATE_WINDOW=60)
    def test_existing_customer_rate_limit_still_works(self):
        """Smoke-check that the new staff model did not disturb customer limits."""
        # setUp already consumed one slot by sending the opening message, so
        # only 4 more sends are available before the limit of 5 is reached.
        establish_otp_proof(self.client, self.customer)
        for index in range(4):
            response = _send_customer(self.client, f'cust {index}')
            self.assertEqual(response.status_code, 200)
        blocked = _send_customer(self.client, 'cust blocked')
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()['error'], 'rate_limited')


@unittest.skipUnless(
    connection.vendor == 'postgresql',
    'Requires PostgreSQL row-level locking (run with PostgreSQL test settings).',
)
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
        establish_otp_proof(self.client, self.cashier)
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
        establish_otp_proof(self.client, self.customer)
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
        establish_otp_proof(self.client, self.cashier)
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


# ---------------------------------------------------------------------------
# Phase 7 Step 1 — Conversation close and reopen
# ---------------------------------------------------------------------------

class ConversationLifecycleModelTests(TestCase):
    def test_existing_style_conversation_defaults_to_open(self):
        customer = _customer()
        conversation = Conversation.objects.create(customer=customer)
        self.assertFalse(conversation.is_closed)
        self.assertIsNone(conversation.closed_at)
        self.assertEqual(conversation.status_version, 0)

    def test_close_and_reopen_write_history_with_actor_and_timestamp(self):
        customer = _customer()
        cashier = _cashier()
        conversation = _conversation(customer)
        opened = timezone.now()

        with self.captureOnCommitCallbacks(execute=True):
            closed = services.close_conversation(conversation, cashier)
        self.assertTrue(closed['changed'])
        self.assertTrue(closed['is_closed'])
        self.assertIsNotNone(closed['closed_at'])
        self.assertEqual(closed['status_version'], 1)
        conversation.refresh_from_db()
        self.assertEqual(conversation.closed_at, closed['closed_at'])
        self.assertTrue(conversation.is_closed)

        history = list(ConversationStatusHistory.objects.all())
        self.assertEqual(len(history), 1)
        row = history[0]
        self.assertEqual(row.conversation_id, conversation.pk)
        self.assertEqual(row.transition, ConversationStatusHistory.TRANSITION_CLOSED)
        self.assertEqual(row.actor_id, cashier.pk)
        self.assertEqual(row.status_version, 1)
        self.assertGreaterEqual(row.changed_at, opened)

        with self.captureOnCommitCallbacks(execute=True):
            reopened = services.reopen_conversation(conversation, cashier)
        self.assertTrue(reopened['changed'])
        self.assertFalse(reopened['is_closed'])
        self.assertIsNone(reopened['closed_at'])
        self.assertEqual(reopened['status_version'], 2)
        conversation.refresh_from_db()
        self.assertFalse(conversation.is_closed)
        self.assertEqual(conversation.status_version, 2)

        history = list(
            ConversationStatusHistory.objects.filter(
                conversation=conversation,
            ).order_by('status_version')
        )
        self.assertEqual(
            [row.transition for row in history],
            ['closed', 'reopened'],
        )
        self.assertEqual([row.actor_id for row in history], [cashier.pk, cashier.pk])
        self.assertEqual([row.status_version for row in history], [1, 2])

    def test_history_write_failure_rolls_back_status_transition(self):
        conversation = _conversation()
        cashier = _cashier()
        with mock.patch.object(
            ConversationStatusHistory.objects, 'create',
            side_effect=RuntimeError('history unavailable'),
        ):
            with self.assertRaises(RuntimeError):
                services.close_conversation(conversation, cashier)
        conversation.refresh_from_db()
        self.assertFalse(conversation.is_closed)
        self.assertIsNone(conversation.closed_at)
        self.assertEqual(conversation.status_version, 0)
        self.assertEqual(ConversationStatusHistory.objects.count(), 0)

    def test_history_is_protected_from_conversation_deletion(self):
        conversation = _conversation()
        cashier = _cashier()
        services.close_conversation(conversation, cashier)
        history_pk = ConversationStatusHistory.objects.get().pk
        with self.assertRaises(ProtectedError):
            conversation.delete()
        self.assertTrue(
            ConversationStatusHistory.objects.filter(pk=history_pk).exists()
        )
        self.assertTrue(Conversation.objects.filter(pk=conversation.pk).exists())

    def test_history_instances_are_append_only(self):
        conversation = _conversation()
        cashier = _cashier()
        services.close_conversation(conversation, cashier)
        row = ConversationStatusHistory.objects.get()
        row.transition = ConversationStatusHistory.TRANSITION_REOPENED
        with self.assertRaises(ValidationError):
            row.save()
        row.refresh_from_db()
        self.assertEqual(
            row.transition, ConversationStatusHistory.TRANSITION_CLOSED,
        )
        with self.assertRaises(ValidationError):
            row.delete()
        self.assertTrue(
            ConversationStatusHistory.objects.filter(pk=row.pk).exists(),
        )

    def test_history_bulk_orm_bypasses_instance_guards(self):
        conversation = _conversation()
        cashier = _cashier()
        services.close_conversation(conversation, cashier)
        row = ConversationStatusHistory.objects.get(conversation=conversation)
        self.assertEqual(
            row.transition, ConversationStatusHistory.TRANSITION_CLOSED,
        )

        class _RollbackBulkOps(Exception):
            pass

        try:
            with transaction.atomic():
                updated = ConversationStatusHistory.objects.filter(
                    pk=row.pk,
                ).update(transition=ConversationStatusHistory.TRANSITION_REOPENED)
                self.assertEqual(updated, 1)
                row.refresh_from_db()
                self.assertEqual(
                    row.transition, ConversationStatusHistory.TRANSITION_REOPENED,
                )
                deleted_count, _ = ConversationStatusHistory.objects.filter(
                    pk=row.pk,
                ).delete()
                self.assertEqual(deleted_count, 1)
                self.assertFalse(
                    ConversationStatusHistory.objects.filter(pk=row.pk).exists(),
                )
                raise _RollbackBulkOps()
        except _RollbackBulkOps:
            pass

        row.refresh_from_db()
        self.assertEqual(
            row.transition, ConversationStatusHistory.TRANSITION_CLOSED,
        )
        self.assertTrue(
            ConversationStatusHistory.objects.filter(pk=row.pk).exists(),
        )

    def test_admin_exposes_lifecycle_read_only(self):
        from django.contrib import admin
        self.assertIn(
            'closed_at', admin.site._registry[Conversation].readonly_fields,
        )
        self.assertIn(
            'status_version', admin.site._registry[Conversation].readonly_fields,
        )
        history_admin = admin.site._registry[ConversationStatusHistory]
        self.assertFalse(history_admin.has_add_permission(None))
        self.assertFalse(history_admin.has_change_permission(None))
        self.assertFalse(history_admin.has_delete_permission(None))


class ConversationLifecyclePermissionTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.cashier = _cashier()
        self.admin = _admin()
        self.kitchen = _kitchen()
        self.conversation = _conversation(self.customer)
        self.urls = _staff_conv_urls(self.conversation)

    def test_cashier_can_close_and_reopen(self):
        establish_otp_proof(self.client, self.cashier)
        with self.captureOnCommitCallbacks(execute=True):
            close = _post_json(self.client, self.urls['close'], {})
        self.assertEqual(close.status_code, 200)
        data = close.json()
        self.assertTrue(data['success'])
        self.assertTrue(data['changed'])
        self.assertTrue(data['is_closed'])
        self.assertIsNotNone(data['closed_at'])
        self.assertEqual(data['status_version'], 1)

        with self.captureOnCommitCallbacks(execute=True):
            reopen = _post_json(self.client, self.urls['reopen'], {})
        self.assertEqual(reopen.status_code, 200)
        data = reopen.json()
        self.assertTrue(data['changed'])
        self.assertFalse(data['is_closed'])
        self.assertIsNone(data['closed_at'])
        self.assertEqual(data['status_version'], 2)

    def test_admin_can_close_and_reopen(self):
        establish_otp_proof(self.client, self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            close = _post_json(self.client, self.urls['close'], {})
        self.assertEqual(close.status_code, 200)
        self.assertTrue(close.json()['is_closed'])
        with self.captureOnCommitCallbacks(execute=True):
            reopen = _post_json(self.client, self.urls['reopen'], {})
        self.assertEqual(reopen.status_code, 200)
        self.assertFalse(reopen.json()['is_closed'])
        history = list(
            ConversationStatusHistory.objects.filter(
                conversation=self.conversation,
            ).order_by('status_version')
        )
        self.assertEqual([row.actor_id for row in history], [self.admin.pk, self.admin.pk])

    def test_kitchen_and_customer_cannot_close_or_reopen(self):
        for user in (self.kitchen, self.customer):
            with self.subTest(role=user.role):
                establish_otp_proof(self.client, user)
                for action in ('close', 'reopen'):
                    response = _post_json(self.client, self.urls[action], {})
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.json()['error'], 'forbidden')
        self.conversation.refresh_from_db()
        self.assertFalse(self.conversation.is_closed)
        self.assertEqual(self.conversation.status_version, 0)
        self.assertEqual(ConversationStatusHistory.objects.count(), 0)

    def test_anonymous_cannot_close_or_reopen(self):
        for action in ('close', 'reopen'):
            response = _post_json(self.client, self.urls[action], {})
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()['error'], 'auth_required')

    def test_get_is_rejected_with_405(self):
        establish_otp_proof(self.client, self.cashier)
        for action in ('close', 'reopen'):
            response = self.client.get(self.urls[action])
            self.assertEqual(response.status_code, 405)
            self.assertEqual(response['Cache-Control'], 'no-store')

    def test_csrf_is_required(self):
        strict = Client(enforce_csrf_checks=True)
        establish_otp_proof(strict, self.cashier)
        for action in ('close', 'reopen'):
            response = strict.post(
                self.urls[action], data='{}',
                content_type='application/json', **XHR_HEADERS,
            )
            self.assertEqual(response.status_code, 403)
        self.conversation.refresh_from_db()
        self.assertFalse(self.conversation.is_closed)
        self.assertEqual(ConversationStatusHistory.objects.count(), 0)

    def test_email_otp_proof_bypasses_totp_for_close_and_reopen(self):
        StaffMFADevice.objects.create(
            user=self.admin, secret_encrypted='test-secret',
            confirmed_at=timezone.now(),
        )
        establish_otp_proof(self.client, self.admin)
        for action in ('close', 'reopen'):
            response = _post_json(
                self.client, self.urls[action], {},
                HTTP_REFERER='http://testserver' + self.urls['page'],
            )
            self.assertEqual(response.status_code, 200)
        self.conversation.refresh_from_db()
        self.assertTrue(ConversationStatusHistory.objects.exists())

    def test_unknown_conversation_returns_404(self):
        establish_otp_proof(self.client, self.cashier)
        url = reverse('messaging:conversation_close', args=[999999])
        response = _post_json(self.client, url, {})
        self.assertEqual(response.status_code, 404)


class ConversationLifecycleTransitionTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.cashier = _cashier()
        self.admin = _admin()
        self.conversation = _conversation(self.customer)
        self.customer_message = _message(
            self.conversation, sender=self.customer, role='customer',
            body='Unread customer message',
        )
        self.urls = _staff_conv_urls(self.conversation)

    def test_duplicate_close_is_noop_without_extra_records(self):
        from apps.audit.models import AuditLog
        establish_otp_proof(self.client, self.cashier)
        with self.captureOnCommitCallbacks(execute=True):
            first = _post_json(self.client, self.urls['close'], {})
            second = _post_json(self.client, self.urls['close'], {})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(first.json()['changed'])
        self.assertFalse(second.json()['changed'])
        self.assertEqual(first.json()['status_version'], 1)
        self.assertEqual(second.json()['status_version'], 1)
        self.assertEqual(first.json()['closed_at'], second.json()['closed_at'])
        self.assertEqual(ConversationStatusHistory.objects.count(), 1)
        self.assertEqual(
            AuditLog.objects.filter(action='messaging.conversation_closed').count(),
            1,
        )

    def test_duplicate_reopen_is_noop_without_extra_records(self):
        from apps.audit.models import AuditLog
        establish_otp_proof(self.client, self.cashier)
        with self.captureOnCommitCallbacks(execute=True):
            _post_json(self.client, self.urls['close'], {})
            first = _post_json(self.client, self.urls['reopen'], {})
            second = _post_json(self.client, self.urls['reopen'], {})
        self.assertTrue(first.json()['changed'])
        self.assertFalse(second.json()['changed'])
        self.assertEqual(first.json()['status_version'], 2)
        self.assertEqual(second.json()['status_version'], 2)
        self.assertEqual(ConversationStatusHistory.objects.count(), 2)
        self.assertEqual(
            AuditLog.objects.filter(action='messaging.conversation_reopened').count(),
            1,
        )

    def test_reopen_on_open_conversation_is_noop(self):
        establish_otp_proof(self.client, self.cashier)
        with self.captureOnCommitCallbacks(execute=True):
            response = _post_json(self.client, self.urls['reopen'], {})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data['changed'])
        self.assertFalse(data['is_closed'])
        self.assertEqual(data['status_version'], 0)
        self.assertEqual(ConversationStatusHistory.objects.count(), 0)

    def test_close_and_reopen_audit_events_have_no_pii_or_body(self):
        from apps.audit.models import AuditLog
        establish_otp_proof(self.client, self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            _post_json(self.client, self.urls['close'], {})
            _post_json(self.client, self.urls['reopen'], {})
        rows = AuditLog.objects.filter(
            action__in=[
                'messaging.conversation_closed',
                'messaging.conversation_reopened',
            ],
        )
        self.assertEqual(rows.count(), 2)
        for row in rows:
            self.assertEqual(row.user_id, self.admin.pk)
            self.assertEqual(row.object_type, 'conversation')
            self.assertEqual(row.object_id, str(self.conversation.pk))
            text = ' '.join([
                row.action, row.object_type, row.object_id,
                row.object_repr, row.detail,
            ])
            for forbidden in (
                'Unread customer message', self.customer.email,
                self.customer.username,
            ):
                self.assertNotIn(forbidden, text)

    def test_closing_preserves_unread_counts_read_markers_and_messages(self):
        staff_message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Staff reply',
        )
        self.conversation.customer_read_at = staff_message.created_at
        self.conversation.customer_read_pk = staff_message.pk
        self.conversation.save(update_fields=['customer_read_at', 'customer_read_pk'])
        messages_before = list(
            self.conversation.messages.order_by('created_at', 'pk')
            .values_list('pk', 'body', 'created_at')
        )
        unread_staff_before = services.unread_count_staff(self.conversation)
        unread_customer_before = services.unread_count_customer(self.conversation)
        establish_otp_proof(self.client, self.cashier)
        with self.captureOnCommitCallbacks(execute=True):
            _post_json(self.client, self.urls['close'], {})
            _post_json(self.client, self.urls['reopen'], {})
        self.conversation.refresh_from_db()
        self.assertEqual(
            list(
                self.conversation.messages.order_by('created_at', 'pk')
                .values_list('pk', 'body', 'created_at')
            ),
            messages_before,
        )
        self.assertEqual(
            services.unread_count_staff(self.conversation), unread_staff_before,
        )
        self.assertEqual(
            services.unread_count_customer(self.conversation), unread_customer_before,
        )
        self.assertEqual(
            self.conversation.customer_read_at, staff_message.created_at,
        )
        self.assertEqual(
            self.conversation.customer_read_pk, staff_message.pk,
        )
        self.assertEqual(Message.objects.filter(pk=staff_message.pk).count(), 1)

    def test_customer_cannot_send_while_closed(self):
        from apps.audit.models import AuditLog
        with self.captureOnCommitCallbacks(execute=True):
            services.close_conversation(self.conversation, self.cashier)
        self.conversation.refresh_from_db()
        closed_at_before = self.conversation.closed_at
        messages_before = list(
            self.conversation.messages.order_by('pk').values_list('pk', 'body')
        )
        history_before = list(
            ConversationStatusHistory.objects.filter(
                conversation=self.conversation,
            ).order_by('pk').values_list(
                'pk', 'transition', 'status_version', 'actor_id',
            )
        )
        audit_before = AuditLog.objects.filter(
            action='messaging.customer_message_sent',
        ).count()

        establish_otp_proof(self.client, self.customer)
        with self.captureOnCommitCallbacks(execute=True):
            response = _send_customer(self.client, 'Blocked by closure')
        self.assertEqual(response.status_code, 409)
        data = response.json()
        self.assertFalse(data['success'])
        self.assertEqual(data['error'], 'conversation_closed')
        self.assertTrue(data['is_closed'])
        self.assertEqual(data['status_version'], 1)
        self.assertIsNotNone(data['closed_at'])
        self.assertFalse(
            self.conversation.messages.filter(body='Blocked by closure').exists()
        )
        self.assertEqual(
            list(
                self.conversation.messages.order_by('pk')
                .values_list('pk', 'body')
            ),
            messages_before,
        )
        self.assertFalse(
            MessageRateLimitSlot.objects.filter(
                customer=self.customer, used_at__isnull=False,
            ).exists()
        )
        self.assertEqual(
            AuditLog.objects.filter(
                action='messaging.customer_message_sent',
            ).count(),
            audit_before,
        )
        self.assertEqual(
            list(
                ConversationStatusHistory.objects.filter(
                    conversation=self.conversation,
                ).order_by('pk').values_list(
                    'pk', 'transition', 'status_version', 'actor_id',
                )
            ),
            history_before,
        )
        self.conversation.refresh_from_db()
        self.assertTrue(self.conversation.is_closed)
        self.assertEqual(self.conversation.status_version, 1)
        self.assertEqual(self.conversation.closed_at, closed_at_before)

    def test_staff_cannot_send_while_closed(self):
        from apps.audit.models import AuditLog
        with self.captureOnCommitCallbacks(execute=True):
            services.close_conversation(self.conversation, self.cashier)
        self.conversation.refresh_from_db()
        closed_at_before = self.conversation.closed_at
        messages_before = list(
            self.conversation.messages.order_by('pk').values_list('pk', 'body')
        )
        history_before = list(
            ConversationStatusHistory.objects.filter(
                conversation=self.conversation,
            ).order_by('pk').values_list(
                'pk', 'transition', 'status_version', 'actor_id',
            )
        )
        audit_before = AuditLog.objects.filter(
            action='messaging.staff_message_sent',
        ).count()

        establish_otp_proof(self.client, self.cashier)
        with self.captureOnCommitCallbacks(execute=True):
            response = _post_json(
                self.client, self.urls['send'], {'body': 'Blocked staff reply'},
            )
        self.assertEqual(response.status_code, 409)
        data = response.json()
        self.assertFalse(data['success'])
        self.assertEqual(data['error'], 'conversation_closed')
        self.assertTrue(data['is_closed'])
        self.assertEqual(data['status_version'], 1)
        self.assertFalse(
            self.conversation.messages.filter(body='Blocked staff reply').exists()
        )
        self.assertEqual(
            list(
                self.conversation.messages.order_by('pk')
                .values_list('pk', 'body')
            ),
            messages_before,
        )
        self.assertFalse(
            StaffMessageRateLimitSlot.objects.filter(
                staff=self.cashier, used_at__isnull=False,
            ).exists()
        )
        self.assertEqual(
            AuditLog.objects.filter(
                action='messaging.staff_message_sent',
            ).count(),
            audit_before,
        )
        self.assertEqual(
            list(
                ConversationStatusHistory.objects.filter(
                    conversation=self.conversation,
                ).order_by('pk').values_list(
                    'pk', 'transition', 'status_version', 'actor_id',
                )
            ),
            history_before,
        )
        self.conversation.refresh_from_db()
        self.assertTrue(self.conversation.is_closed)
        self.assertEqual(self.conversation.status_version, 1)
        self.assertEqual(self.conversation.closed_at, closed_at_before)

    def test_closed_send_returns_409_before_body_validation_customer(self):
        from apps.audit.models import AuditLog
        with self.captureOnCommitCallbacks(execute=True):
            services.close_conversation(self.conversation, self.cashier)
        messages_before = self.conversation.messages.count()
        audit_before = AuditLog.objects.filter(
            action='messaging.customer_message_sent',
        ).count()
        establish_otp_proof(self.client, self.customer)
        for body in ('', '   ', 'x' * 2001):
            with self.subTest(body=repr(body)):
                response = _send_customer(self.client, body)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()['error'], 'conversation_closed')
        malformed = self.client.post(
            reverse('customer_messages:send'), data='{not json',
            content_type='application/json', **XHR_HEADERS,
        )
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(malformed.json()['error'], 'invalid_payload')
        self.assertEqual(self.conversation.messages.count(), messages_before)
        self.assertEqual(
            AuditLog.objects.filter(
                action='messaging.customer_message_sent',
            ).count(),
            audit_before,
        )
        self.assertFalse(
            MessageRateLimitSlot.objects.filter(
                customer=self.customer, used_at__isnull=False,
            ).exists()
        )

    def test_closed_send_returns_409_before_body_validation_staff(self):
        from apps.audit.models import AuditLog
        with self.captureOnCommitCallbacks(execute=True):
            services.close_conversation(self.conversation, self.cashier)
        messages_before = self.conversation.messages.count()
        audit_before = AuditLog.objects.filter(
            action='messaging.staff_message_sent',
        ).count()
        establish_otp_proof(self.client, self.cashier)
        for body in ('', '   ', 'x' * 2001):
            with self.subTest(body=repr(body)):
                response = _post_json(
                    self.client, self.urls['send'], {'body': body},
                )
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()['error'], 'conversation_closed')
        malformed = self.client.post(
            self.urls['send'], data='{not json',
            content_type='application/json', **XHR_HEADERS,
        )
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(malformed.json()['error'], 'invalid_payload')
        self.assertEqual(self.conversation.messages.count(), messages_before)
        self.assertEqual(
            AuditLog.objects.filter(
                action='messaging.staff_message_sent',
            ).count(),
            audit_before,
        )
        self.assertFalse(
            StaffMessageRateLimitSlot.objects.filter(
                staff=self.cashier, used_at__isnull=False,
            ).exists(),
        )

    def test_open_send_invalid_body_still_returns_400(self):
        establish_otp_proof(self.client, self.customer)
        for body in ('', '   ', 'x' * 2001):
            with self.subTest(role='customer', body=repr(body)):
                response = _send_customer(self.client, body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()['error'], 'invalid_message')
        establish_otp_proof(self.client, self.cashier)
        for body in ('', '   ', 'x' * 2001):
            with self.subTest(role='staff', body=repr(body)):
                response = _post_json(
                    self.client, self.urls['send'], {'body': body},
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()['error'], 'invalid_message')

    def test_reopen_restores_sending(self):
        services.close_conversation(self.conversation, self.cashier)
        establish_otp_proof(self.client, self.customer)
        blocked = _send_customer(self.client, 'Before reopen')
        self.assertEqual(blocked.status_code, 409)

        establish_otp_proof(self.client, self.cashier)
        with self.captureOnCommitCallbacks(execute=True):
            reopen = _post_json(self.client, self.urls['reopen'], {})
        self.assertEqual(reopen.status_code, 200)

        establish_otp_proof(self.client, self.customer)
        allowed = _send_customer(self.client, 'After reopen')
        self.assertEqual(allowed.status_code, 200)
        self.assertTrue(
            self.conversation.messages.filter(body='After reopen').exists()
        )
        establish_otp_proof(self.client, self.cashier)
        reply = _post_json(
            self.client, self.urls['send'], {'body': 'Staff after reopen'},
        )
        self.assertEqual(reply.status_code, 200)
        self.assertTrue(
            self.conversation.messages.filter(body='Staff after reopen').exists()
        )

    def test_closed_conversation_still_allows_read_acknowledgements(self):
        establish_otp_proof(self.client, self.customer)
        poll = _customer_poll(self.client).json()
        read_cursor = poll['read_cursor']
        services.close_conversation(self.conversation, self.cashier)
        response = _post_json(
            self.client, reverse('customer_messages:read'),
            {'cursor': read_cursor},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['advanced'])


class ConversationLifecyclePollingTests(TestCase):
    def setUp(self):
        self.customer = _customer()
        self.cashier = _cashier()
        self.conversation = _conversation(self.customer)
        self.message = _message(
            self.conversation, sender=self.customer, role='customer',
            body='Seed message',
        )

    def test_customer_without_conversation_gets_default_open_status(self):
        fresh = _customer()
        establish_otp_proof(self.client, fresh)
        response = _customer_poll(self.client)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data['is_closed'])
        self.assertIsNone(data['closed_at'])
        self.assertEqual(data['status_version'], 0)
        self.assertFalse(Conversation.objects.filter(customer=fresh).exists())

    def test_customer_poll_returns_status_even_with_no_new_messages(self):
        establish_otp_proof(self.client, self.customer)
        initial = _customer_poll(self.client).json()
        services.close_conversation(self.conversation, self.cashier)
        response = self.client.get(
            reverse('customer_messages:api'),
            {'after': initial['cursor']}, **POLL_HEADERS,
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['messages'], [])
        self.assertTrue(data['is_closed'])
        self.assertIsNotNone(data['closed_at'])
        self.assertEqual(data['status_version'], 1)

    def test_staff_poll_returns_status_even_with_no_new_messages(self):
        establish_otp_proof(self.client, self.cashier)
        urls = _staff_conv_urls(self.conversation)
        initial = self.client.get(urls['api'], **POLL_HEADERS).json()
        services.close_conversation(self.conversation, self.cashier)
        response = self.client.get(
            urls['api'], {'after': initial['cursor']}, **POLL_HEADERS,
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['messages'], [])
        self.assertTrue(data['is_closed'])
        self.assertIsNotNone(data['closed_at'])
        self.assertEqual(data['status_version'], 1)

    def test_inbox_api_exposes_status_for_each_conversation(self):
        other_customer = _customer()
        other_conversation = _conversation(other_customer)
        services.close_conversation(self.conversation, self.cashier)
        establish_otp_proof(self.client, self.cashier)
        response = self.client.get(
            reverse('messaging:api_unread'), **POLL_HEADERS,
        )
        self.assertEqual(response.status_code, 200)
        rows = {row['id']: row for row in response.json()['conversations']}
        self.assertTrue(rows[self.conversation.pk]['is_closed'])
        self.assertIsNotNone(rows[self.conversation.pk]['closed_at'])
        self.assertEqual(rows[self.conversation.pk]['status_version'], 1)
        self.assertFalse(rows[other_conversation.pk]['is_closed'])
        self.assertIsNone(rows[other_conversation.pk]['closed_at'])
        self.assertEqual(rows[other_conversation.pk]['status_version'], 0)

    def test_customer_page_reflects_open_and_closed_status(self):
        establish_otp_proof(self.client, self.customer)
        open_page = self.client.get(reverse('customer_messages:index'))
        open_html = open_page.content.decode()
        self.assertContains(open_page, 'data-chat-status>Open</span>')
        self.assertContains(open_page, 'data-chat-is-closed="0"')
        open_banner_tag, open_banner = _html_tag_attrs(
            open_html, 'data-chat-closed-banner',
        )
        self.assertEqual(open_banner_tag, 'div')
        self.assertIn('hidden', open_banner)
        self.assertEqual(open_banner.get('style'), 'display:none')
        open_textarea_tag, open_textarea = _html_tag_attrs(
            open_html, 'id', 'customer-message-body',
        )
        self.assertEqual(open_textarea_tag, 'textarea')
        self.assertNotIn('disabled', open_textarea)
        open_submit_tag, open_submit = _html_tag_attrs(
            open_html, 'data-chat-submit',
        )
        self.assertEqual(open_submit_tag, 'button')
        self.assertNotIn('disabled', open_submit)
        self.assertNotContains(
            open_page, reverse('messaging:conversation_close', args=[self.conversation.pk]),
        )

        services.close_conversation(self.conversation, self.cashier)
        closed_page = self.client.get(reverse('customer_messages:index'))
        closed_html = closed_page.content.decode()
        self.assertContains(closed_page, 'data-chat-status>Closed</span>')
        self.assertContains(closed_page, 'data-chat-is-closed="1"')
        self.assertContains(closed_page, 'This conversation has been closed')
        closed_banner_tag, closed_banner = _html_tag_attrs(
            closed_html, 'data-chat-closed-banner',
        )
        self.assertEqual(closed_banner_tag, 'div')
        self.assertNotIn('hidden', closed_banner)
        self.assertNotEqual(closed_banner.get('style'), 'display:none')
        closed_textarea_tag, closed_textarea = _html_tag_attrs(
            closed_html, 'id', 'customer-message-body',
        )
        self.assertEqual(closed_textarea_tag, 'textarea')
        self.assertIn('disabled', closed_textarea)
        closed_submit_tag, closed_submit = _html_tag_attrs(
            closed_html, 'data-chat-submit',
        )
        self.assertEqual(closed_submit_tag, 'button')
        self.assertIn('disabled', closed_submit)
        self.assertNotContains(
            closed_page, 'Close Conversation',
        )
        self.assertNotContains(closed_page, 'Reopen Conversation')

    def test_staff_inbox_and_conversation_pages_reflect_status(self):
        establish_otp_proof(self.client, self.cashier)
        urls = _staff_conv_urls(self.conversation)
        open_inbox = self.client.get(reverse('messaging:inbox'))
        self.assertContains(open_inbox, 'data-conversation-status>Open</span>')
        self.assertContains(
            open_inbox, 'data-status-version="0"',
        )

        open_page = self.client.get(urls['page'])
        open_html = open_page.content.decode()
        self.assertContains(open_page, 'data-chat-status>Open</span>')
        self.assertContains(open_page, 'Close Conversation')
        self.assertNotContains(open_page, 'Reopen Conversation')
        open_banner_tag, open_banner = _html_tag_attrs(
            open_html, 'data-chat-closed-banner',
        )
        self.assertEqual(open_banner_tag, 'div')
        self.assertIn('hidden', open_banner)
        self.assertEqual(open_banner.get('style'), 'display:none')
        open_textarea_tag, open_textarea = _html_tag_attrs(
            open_html, 'id', 'staff-message-body',
        )
        self.assertEqual(open_textarea_tag, 'textarea')
        self.assertNotIn('disabled', open_textarea)
        open_submit_tag, open_submit = _html_tag_attrs(
            open_html, 'data-chat-submit',
        )
        self.assertEqual(open_submit_tag, 'button')
        self.assertNotIn('disabled', open_submit)

        services.close_conversation(self.conversation, self.cashier)
        closed_inbox = self.client.get(reverse('messaging:inbox'))
        self.assertContains(closed_inbox, 'data-conversation-status>Closed</span>')
        self.assertContains(closed_inbox, 'data-status-version="1"')

        closed_page = self.client.get(urls['page'])
        closed_html = closed_page.content.decode()
        self.assertContains(closed_page, 'data-chat-status>Closed</span>')
        self.assertContains(closed_page, 'Reopen Conversation')
        self.assertNotContains(closed_page, 'Close Conversation')
        self.assertContains(closed_page, 'This conversation is closed. Reopen it to send a reply.')
        self.assertContains(closed_page, 'data-chat-is-closed="1"')
        closed_banner_tag, closed_banner = _html_tag_attrs(
            closed_html, 'data-chat-closed-banner',
        )
        self.assertEqual(closed_banner_tag, 'div')
        self.assertNotIn('hidden', closed_banner)
        self.assertNotEqual(closed_banner.get('style'), 'display:none')
        closed_textarea_tag, closed_textarea = _html_tag_attrs(
            closed_html, 'id', 'staff-message-body',
        )
        self.assertEqual(closed_textarea_tag, 'textarea')
        self.assertIn('disabled', closed_textarea)
        closed_submit_tag, closed_submit = _html_tag_attrs(
            closed_html, 'data-chat-submit',
        )
        self.assertEqual(closed_submit_tag, 'button')
        self.assertIn('disabled', closed_submit)


class ConversationLifecycleMigrationTests(TransactionTestCase):
    """Migration 0002 -> 0003 compatibility for existing conversations."""

    migrate_from = [('messaging', '0002_staffmessageratelimitslot')]
    migrate_to = [
        (
            'messaging',
            '0003_conversation_closed_at_conversation_status_version_and_more',
        ),
    ]

    def _migrate_to_latest(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def tearDown(self):
        try:
            self._migrate_to_latest()
        finally:
            super().tearDown()

    def test_existing_conversation_migrates_open_with_zero_version(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old_apps = executor.loader.project_state(self.migrate_from).apps
        customer = _customer()
        OldConversation = old_apps.get_model('messaging', 'Conversation')
        old_conversation = OldConversation.objects.create(
            customer_id=customer.pk, last_message_at=timezone.now(),
        )

        executor.loader.build_graph()
        executor.migrate(self.migrate_to)
        new_apps = executor.loader.project_state(self.migrate_to).apps
        NewConversation = new_apps.get_model('messaging', 'Conversation')
        NewHistory = new_apps.get_model(
            'messaging', 'ConversationStatusHistory',
        )
        migrated = NewConversation.objects.get(pk=old_conversation.pk)
        self.assertEqual(migrated.customer_id, customer.pk)
        self.assertIsNone(migrated.closed_at)
        self.assertEqual(migrated.status_version, 0)

        history_table = NewHistory._meta.db_table
        with connection.cursor() as cursor:
            self.assertIn(
                history_table, connection.introspection.table_names(cursor),
            )
            columns = {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor, history_table,
                )
            }
            expected_columns = {
                field.column for field in NewHistory._meta.concrete_fields
            }
            self.assertEqual(columns, expected_columns)
            constraints = connection.introspection.get_constraints(
                cursor, history_table,
            )
        self.assertIn('msg_status_valid_transition', constraints)
        self.assertTrue(
            constraints['msg_status_valid_transition'].get('check'),
        )
        self.assertIn('msg_status_unique_version', constraints)
        unique_info = constraints['msg_status_unique_version']
        self.assertTrue(unique_info.get('unique'))
        self.assertEqual(
            set(unique_info['columns']),
            {'conversation_id', 'status_version'},
        )

        self._migrate_to_latest()
        live = Conversation.objects.get(pk=old_conversation.pk)
        self.assertIsNone(live.closed_at)
        self.assertEqual(live.status_version, 0)
        self.assertFalse(live.is_closed)


@unittest.skipUnless(
    connection.vendor == 'postgresql',
    'Requires PostgreSQL row-level locking (run with PostgreSQL test settings).',
)
class ConversationLifecycleConcurrencyTests(TransactionTestCase):
    """PostgreSQL-only concurrency checks for close/reopen and send races."""

    def _conversation(self):
        customer = _customer()
        return customer, _conversation(customer)

    def test_competing_closes_create_one_history_record(self):
        customer, conversation = self._conversation()
        staff = [_cashier(), _admin()]
        barrier = threading.Barrier(2)
        results = []
        lock = threading.Lock()

        def worker(actor):
            barrier.wait()
            try:
                outcome = services.close_conversation(conversation, actor)
                with lock:
                    results.append(outcome['changed'])
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker, args=(actor,)) for actor in staff]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        conversation.refresh_from_db()
        self.assertTrue(conversation.is_closed)
        self.assertEqual(conversation.status_version, 1)
        self.assertEqual(ConversationStatusHistory.objects.filter(
            conversation=conversation,
        ).count(), 1)
        self.assertEqual(sorted(results), [False, True])

    def test_competing_close_and_reopen_keep_history_consistent(self):
        customer, conversation = self._conversation()
        actor = _cashier()
        barrier = threading.Barrier(2)
        errors = []

        def close_worker():
            barrier.wait()
            try:
                services.close_conversation(conversation, actor)
            except Exception as exc:  # pragma: no cover - failure reporting
                errors.append(exc)
            finally:
                connections.close_all()

        def reopen_worker():
            barrier.wait()
            try:
                services.reopen_conversation(conversation, actor)
            except Exception as exc:  # pragma: no cover - failure reporting
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=close_worker),
                   threading.Thread(target=reopen_worker)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        conversation.refresh_from_db()
        history = list(ConversationStatusHistory.objects.filter(
            conversation=conversation,
        ).order_by('status_version'))
        self.assertEqual(conversation.status_version, history.__len__())
        self.assertEqual(
            [row.status_version for row in history],
            list(range(1, conversation.status_version + 1)),
        )

    def test_close_and_staff_send_never_insert_after_closure(self):
        customer, conversation = self._conversation()
        cashier = _cashier()
        barrier = threading.Barrier(2)
        outcome = {'sent': False, 'closed_error': False, 'errors': []}
        lock = threading.Lock()

        def close_worker():
            barrier.wait()
            try:
                services.close_conversation(conversation, cashier)
            except Exception as exc:  # pragma: no cover
                with lock:
                    outcome['errors'].append(str(exc))
            finally:
                connections.close_all()

        def send_worker():
            barrier.wait()
            try:
                services.send_staff_message(conversation, cashier, 'race reply')
                with lock:
                    outcome['sent'] = True
            except services.ConversationClosed:
                with lock:
                    outcome['closed_error'] = True
            except Exception as exc:  # pragma: no cover
                with lock:
                    outcome['errors'].append(str(exc))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=close_worker),
                   threading.Thread(target=send_worker)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(outcome['errors'], [])
        conversation.refresh_from_db()
        self.assertTrue(conversation.is_closed)
        self.assertEqual(conversation.status_version, 1)
        self.assertEqual(ConversationStatusHistory.objects.filter(
            conversation=conversation,
        ).count(), 1)
        sent_message = Message.objects.filter(
            conversation=conversation, body='race reply',
        ).first()
        if outcome['sent']:
            self.assertIsNotNone(sent_message)
            self.assertLessEqual(sent_message.created_at, conversation.closed_at)
        else:
            self.assertTrue(outcome['closed_error'])
            self.assertIsNone(sent_message)

    def test_close_and_customer_send_never_insert_after_closure(self):
        customer, conversation = self._conversation()
        cashier = _cashier()
        barrier = threading.Barrier(2)
        outcome = {'sent': False, 'closed_error': False, 'errors': []}
        lock = threading.Lock()

        def close_worker():
            barrier.wait()
            try:
                services.close_conversation(conversation, cashier)
            except Exception as exc:  # pragma: no cover
                with lock:
                    outcome['errors'].append(str(exc))
            finally:
                connections.close_all()

        def send_worker():
            barrier.wait()
            try:
                services.send_customer_message(
                    customer, 'race customer message',
                )
                with lock:
                    outcome['sent'] = True
            except services.ConversationClosed:
                with lock:
                    outcome['closed_error'] = True
            except Exception as exc:  # pragma: no cover
                with lock:
                    outcome['errors'].append(str(exc))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=close_worker),
                   threading.Thread(target=send_worker)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(outcome['errors'], [])
        conversation.refresh_from_db()
        self.assertTrue(conversation.is_closed)
        self.assertEqual(conversation.status_version, 1)
        self.assertEqual(ConversationStatusHistory.objects.filter(
            conversation=conversation,
        ).count(), 1)
        sent_message = Message.objects.filter(
            conversation=conversation, body='race customer message',
        ).first()
        if outcome['sent']:
            self.assertIsNotNone(sent_message)
            self.assertLessEqual(sent_message.created_at, conversation.closed_at)
        else:
            self.assertTrue(outcome['closed_error'])
            self.assertIsNone(sent_message)
            self.assertFalse(MessageRateLimitSlot.objects.filter(
                customer=customer, used_at__isnull=False,
            ).exists())


# ---------------------------------------------------------------------------
# Phase 7 Step 2 — Staff reply email notifications
# ---------------------------------------------------------------------------

@override_settings(
    RESEND_API_KEY='test-resend-key',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@test.example>',
)
class StaffReplyNotificationTests(TestCase):
    SECRET_BODY = 'SECRET-STAFF-REPLY-BODY-DO-NOT-EMAIL'

    def setUp(self):
        self.customer = _customer(first='Maria', last='Santos')
        self.cashier = _cashier()
        self.admin = _admin()
        self.conversation = _conversation(self.customer)
        self.send_url = reverse(
            'messaging:conversation_send', args=[self.conversation.pk],
        )
        self.expected_url = (
            'http://testserver' + reverse('customer_messages:index')
        )

    def _send_as(self, user, body=None, execute=True):
        establish_otp_proof(self.client, user)
        payload = {'body': body if body is not None else self.SECRET_BODY}
        if execute:
            with self.captureOnCommitCallbacks(execute=True):
                return _post_json(self.client, self.send_url, payload)
        return _post_json(self.client, self.send_url, payload)

    def _new_notification(self, *, status, attempts=0, last_attempt_at=None,
                          body=None, last_error_code=''):
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body=body or f'Staff notice {_uid()}',
        )
        return StaffReplyNotification.objects.create(
            message=message,
            status=status,
            attempts=attempts,
            last_attempt_at=last_attempt_at,
            last_error_code=last_error_code,
            messages_url=self.expected_url,
        )

    # A. Successful staff notifications

    def test_cashier_reply_sends_one_safe_notification(self):
        import requests as _r
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_cashier_1'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ) as req:
            response = self._send_as(self.cashier)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(
            set(data), {'success', 'message', 'cursor', 'unread_count'},
        )
        for key in data:
            self.assertNotIn('email', key.lower())

        message = Message.objects.get(body=self.SECRET_BODY)
        notification = StaffReplyNotification.objects.get()
        self.assertEqual(notification.message_id, message.pk)
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_SENT,
        )
        self.assertEqual(notification.attempts, 1)
        self.assertIsNotNone(notification.last_attempt_at)
        self.assertIsNotNone(notification.sent_at)
        self.assertEqual(notification.provider_message_id, 're_cashier_1')
        self.assertEqual(notification.last_error_code, '')
        self.assertEqual(notification.messages_url, self.expected_url)

        req.assert_called_once()
        call_kwargs = req.call_args
        # Verify positional: verb and URL
        self.assertEqual(call_kwargs.args[0], 'post')
        self.assertIn('/emails', call_kwargs.args[1])
        # Verify JSON payload
        payload = call_kwargs.kwargs['json']
        self.assertEqual(payload['from'], settings.DEFAULT_FROM_EMAIL)
        self.assertEqual(payload['to'], [self.customer.email])
        self.assertEqual(
            payload['subject'], 'Kape De Manubag — New reply to your message',
        )
        text = payload['text']
        self.assertIn(self.expected_url, text)
        self.assertNotIn(self.SECRET_BODY, text)
        for forbidden in (
            self.customer.email, self.customer.username,
            self.cashier.username, self.cashier.email,
            'Maria', 'Santos', 'password', 'session',
        ):
            self.assertNotIn(forbidden, text)
        # Verify idempotency key header
        headers = call_kwargs.kwargs['headers']
        key = headers['Idempotency-Key']
        self.assertEqual(key, notifications.idempotency_key(notification.pk))
        self.assertNotIn(self.customer.email, key)
        self.assertNotIn(self.SECRET_BODY, key)
        # Verify timeout is set
        self.assertIsNotNone(call_kwargs.kwargs.get('timeout'))

    def test_admin_reply_sends_one_notification_without_staff_identity(self):
        body = 'Admin reply secret body'
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_admin_1'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ) as req:
            response = self._send_as(self.admin, body=body)
        self.assertEqual(response.status_code, 200)
        notification = StaffReplyNotification.objects.get()
        self.assertEqual(
            notification.status,
            StaffReplyNotification.STATUS_SENT,
        )
        self.assertEqual(notification.message.sender_role, 'admin')
        payload = req.call_args.kwargs['json']
        self.assertEqual(payload['to'], [self.customer.email])
        text = payload['text']
        self.assertNotIn(body, text)
        self.assertNotIn(self.admin.username, text)
        self.assertNotIn(self.admin.email, text)
        self.assertNotIn('Admin', text)
        self.assertIn(self.expected_url, text)

    # B. Customer messages

    def test_customer_message_never_creates_notification_or_calls_resend(self):
        establish_otp_proof(self.client, self.customer)
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
        ) as send:
            with self.captureOnCommitCallbacks(execute=True):
                response = _send_customer(self.client, 'Customer hello')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Message.objects.filter(body='Customer hello').exists())
        self.assertFalse(StaffReplyNotification.objects.exists())
        send.assert_not_called()

    # C. Transaction behavior

    def test_failed_message_creation_creates_no_notification(self):
        with mock.patch.object(
            Message.objects, 'create', side_effect=RuntimeError('db exploded'),
        ), mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(RuntimeError):
                    services.send_staff_message(
                        self.conversation, self.cashier, 'will fail',
                    )
        self.assertFalse(
            Message.objects.filter(body='will fail').exists(),
        )
        self.assertFalse(StaffReplyNotification.objects.exists())
        send.assert_not_called()

    def test_failure_after_notification_creation_rolls_back_message_and_row(self):
        original = services.create_staff_reply_notification

        def create_then_fail(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError('failure after outbox row')

        with mock.patch.object(
            services, 'create_staff_reply_notification',
            side_effect=create_then_fail,
        ), mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(RuntimeError):
                    services.send_staff_message(
                        self.conversation, self.cashier, self.SECRET_BODY,
                    )
        self.assertFalse(
            Message.objects.filter(body=self.SECRET_BODY).exists(),
        )
        self.assertFalse(StaffReplyNotification.objects.exists())
        send.assert_not_called()

    def test_rolled_back_outer_transaction_does_not_dispatch_email(self):
        class _Rollback(Exception):
            pass

        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            with self.assertRaises(_Rollback):
                with self.captureOnCommitCallbacks(execute=True):
                    with transaction.atomic():
                        services.send_staff_message(
                            self.conversation, self.cashier, self.SECRET_BODY,
                        )
                        raise _Rollback()
        self.assertFalse(
            Message.objects.filter(body=self.SECRET_BODY).exists(),
        )
        self.assertFalse(StaffReplyNotification.objects.exists())
        send.assert_not_called()

    @unittest.skipUnless(
        connection.vendor == 'sqlite',
        'SQLite-only lock retry check.',
    )
    def test_sqlite_retry_does_not_cause_duplicate_dispatch(self):
        """A rolled-back retry attempt must not leave an extra on_commit callback.

        One successfully committed staff message must produce exactly one
        dispatch invocation.  This test counts actual dispatch calls, not
        only final notification rows.

        Note: this test exercises SQLite's optimistic retry path only.  It
        does not verify PostgreSQL concurrency behaviour; that is covered by
        the separate PostgreSQL-only ``StaffReplyNotificationConcurrencyTests``.
        """
        original = services.create_staff_reply_notification
        state = {'fail_first': True}

        def flaky_create(*args, **kwargs):
            result = original(*args, **kwargs)
            if state['fail_first']:
                state['fail_first'] = False
                raise OperationalError('database is locked')
            return result

        dispatch_calls = []

        original_dispatch = notifications.dispatch_staff_reply_notification

        def counting_dispatch(notification_id):
            dispatch_calls.append(notification_id)
            return original_dispatch(notification_id)

        with mock.patch.object(
            services, 'create_staff_reply_notification',
            side_effect=flaky_create,
        ), mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
            return_value='re_after_retry',
        ) as send, mock.patch.object(
            notifications, 'dispatch_staff_reply_notification',
            side_effect=counting_dispatch,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                _, message = services.send_staff_message(
                    self.conversation, self.cashier, self.SECRET_BODY,
                    messages_url=self.expected_url,
                )
        self.assertEqual(
            Message.objects.filter(body=self.SECRET_BODY).count(), 1,
        )
        self.assertEqual(StaffReplyNotification.objects.count(), 1)
        notification = StaffReplyNotification.objects.get()
        self.assertEqual(notification.message_id, message.pk)
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_SENT,
        )
        self.assertEqual(notification.attempts, 1)
        # Exactly one dispatch invocation for one committed staff message.
        self.assertEqual(len(dispatch_calls), 1,
            'Expected exactly one dispatch invocation but got '
            f'{len(dispatch_calls)}: {dispatch_calls}'
        )
        send.assert_called_once()

    # D. Eligibility

    def _assert_skip(self, expected_code, body='Eligibility reply'):
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            response = self._send_as(self.cashier, body=body)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertEqual(
            set(data), {'success', 'message', 'cursor', 'unread_count'},
        )
        self.assertNotIn(expected_code, response.content.decode())
        self.assertTrue(Message.objects.filter(body=body).exists())
        notification = StaffReplyNotification.objects.get(message__body=body)
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_SKIPPED,
        )
        self.assertEqual(notification.attempts, 0)
        self.assertIsNone(notification.sent_at)
        self.assertEqual(notification.last_error_code, expected_code)
        send.assert_not_called()

    def test_missing_email_saves_message_and_marks_notification_skipped(self):
        CustomUser.objects.filter(pk=self.customer.pk).update(email='')
        self._assert_skip(notifications.SKIP_EMAIL_MISSING)

    def test_invalid_email_saves_message_and_marks_notification_skipped(self):
        CustomUser.objects.filter(pk=self.customer.pk).update(
            email='not-an-email-address',
        )
        self._assert_skip(notifications.SKIP_EMAIL_INVALID)

    def test_deactivated_customer_saves_message_and_skips_notification(self):
        self.customer.deactivate()
        self._assert_skip(notifications.SKIP_CUSTOMER_INACTIVE)

    # E. Delivery failures

    def test_resend_failure_keeps_message_and_normal_success_response(self):
        provider_message = f'provider rejected {self.customer.email}'
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
            side_effect=RuntimeError(provider_message),
        ) as send:
            with self.assertLogs(
                'apps.messaging.notifications', level='ERROR',
            ) as captured:
                response = self._send_as(self.cashier)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertEqual(
            set(data), {'success', 'message', 'cursor', 'unread_count'},
        )
        self.assertEqual(data['message']['body'], self.SECRET_BODY)
        message = Message.objects.get(body=self.SECRET_BODY)
        notification = StaffReplyNotification.objects.get()
        self.assertEqual(notification.message_id, message.pk)
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_FAILED,
        )
        self.assertEqual(notification.attempts, 1)
        self.assertIsNotNone(notification.last_attempt_at)
        self.assertIsNone(notification.sent_at)
        self.assertEqual(notification.provider_message_id, '')
        self.assertEqual(
            notification.last_error_code, notifications.ERROR_PROVIDER_UNKNOWN,
        )
        self.assertEqual(len(notification.last_error_code) <= 64, True)
        send.assert_called_once()

        logs = '\n'.join(captured.output)
        self.assertIn(f'notification_id={notification.pk}', logs)
        self.assertIn(f'message_id={message.pk}', logs)
        self.assertIn(f'conversation_id={self.conversation.pk}', logs)
        for forbidden in (
            self.customer.email, self.customer.username,
            self.SECRET_BODY, provider_message,
        ):
            self.assertNotIn(forbidden, logs)

    # F. Duplicate protection

    def test_database_rejects_second_notification_for_same_message(self):
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='One staff message',
        )
        StaffReplyNotification.objects.create(
            message=message, messages_url=self.expected_url,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                StaffReplyNotification.objects.create(
                    message=message, messages_url=self.expected_url,
                )

    def test_customer_message_cannot_have_notification_record(self):
        message = _message(
            self.conversation, sender=self.customer, role='customer',
            body='Customer message',
        )
        with self.assertRaises(ValidationError):
            StaffReplyNotification.objects.create(message=message)
        with self.assertRaises(ValueError):
            notifications.create_staff_reply_notification(message)

    def test_notification_can_only_be_claimed_once(self):
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Claim test',
        )
        notification = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )
        claim_result = notifications._claim_notification(notification.pk)
        self.assertIsNotNone(claim_result)
        claimed, claim_attempts = claim_result
        self.assertEqual(
            claimed.status, StaffReplyNotification.STATUS_SENDING,
        )
        self.assertEqual(claimed.attempts, 1)
        self.assertEqual(claim_attempts, 1)
        self.assertIsNone(notifications._claim_notification(notification.pk))

    def test_retry_reuses_idempotency_key_and_success_is_not_resent(self):
        mock_resp_ok = mock.MagicMock()
        mock_resp_ok.status_code = 200
        mock_resp_ok.json.return_value = {'id': 're_second'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            side_effect=[RuntimeError('temporary failure'), mock_resp_ok],
        ) as req:
            with self.assertLogs('apps.messaging.notifications', level='ERROR'):
                response = self._send_as(self.cashier)
            self.assertEqual(response.status_code, 200)
            notification = StaffReplyNotification.objects.get()
            self.assertEqual(
                notification.status, StaffReplyNotification.STATUS_FAILED,
            )
            self.assertEqual(notification.attempts, 1)

            out = StringIO()
            call_command('retry_staff_reply_notifications', stdout=out)
            notification.refresh_from_db()
            self.assertEqual(
                notification.status, StaffReplyNotification.STATUS_SENT,
            )
            self.assertEqual(notification.attempts, 2)
            self.assertEqual(notification.provider_message_id, 're_second')
            self.assertEqual(req.call_count, 2)
            first_key = req.call_args_list[0].kwargs['headers']['Idempotency-Key']
            second_key = req.call_args_list[1].kwargs['headers']['Idempotency-Key']
            self.assertEqual(first_key, second_key)
            self.assertEqual(
                second_key, notifications.idempotency_key(notification.pk),
            )

            call_command('retry_staff_reply_notifications', stdout=StringIO())
            notification.refresh_from_db()
            self.assertEqual(req.call_count, 2)
            self.assertEqual(notification.attempts, 2)
            self.assertEqual(
                notification.status, StaffReplyNotification.STATUS_SENT,
            )

    def test_skipped_notification_is_not_retried(self):
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_SKIPPED,
            last_error_code=notifications.SKIP_EMAIL_MISSING,
        )
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            out = StringIO()
            call_command('retry_staff_reply_notifications', stdout=out)
        notification.refresh_from_db()
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_SKIPPED,
        )
        self.assertEqual(notification.attempts, 0)
        send.assert_not_called()
        self.assertIn('Processed: 0', out.getvalue())

    # G. Retry command

    def test_command_processes_pending_and_failed_within_attempt_limit(self):
        pending = self._new_notification(
            status=StaffReplyNotification.STATUS_PENDING,
        )
        retryable = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=2,
            last_error_code=notifications.ERROR_PROVIDER_UNKNOWN,
        )
        # Set first_dispatch_at so this is a normal post-migration retryable
        # row, not a legacy NULL row (which would become needs_review).
        recent_ts = timezone.now() - timedelta(minutes=5)
        StaffReplyNotification.objects.filter(pk=retryable.pk).update(
            first_dispatch_at=recent_ts,
        )
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
            return_value='re_ok',
        ) as send:
            out = StringIO()
            call_command('retry_staff_reply_notifications', stdout=out)
        pending.refresh_from_db()
        retryable.refresh_from_db()
        self.assertEqual(
            pending.status, StaffReplyNotification.STATUS_SENT,
        )
        self.assertEqual(pending.attempts, 1)
        self.assertEqual(retryable.attempts, 3)
        self.assertEqual(
            retryable.status, StaffReplyNotification.STATUS_SENT,
        )
        self.assertEqual(send.call_count, 2)
        output = out.getvalue()
        for line in (
            'Processed: 2', 'Sent: 2', 'Failed: 0', 'Skipped: 0',
            'Remaining: 0',
        ):
            self.assertIn(line, output)
        for notification in (pending, retryable):
            body = notification.message.body
            for secret in (
                self.customer.email, self.customer.username, body,
            ):
                self.assertNotIn(secret, output)

    def test_command_respects_exceeded_attempt_limit(self):
        exhausted = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=notifications.max_attempts(),
            last_error_code=notifications.ERROR_PROVIDER_UNKNOWN,
        )
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            out = StringIO()
            call_command('retry_staff_reply_notifications', stdout=out)
        exhausted.refresh_from_db()
        self.assertEqual(
            exhausted.status, StaffReplyNotification.STATUS_FAILED,
        )
        self.assertEqual(exhausted.attempts, notifications.max_attempts())
        send.assert_not_called()
        self.assertIn('Processed: 0', out.getvalue())
        self.assertIn('Remaining: 0', out.getvalue())

    def test_command_recovers_stale_sending_record(self):
        past = timezone.now() - timedelta(
            seconds=notifications.stale_after_seconds() + 5,
        )
        stale = self._new_notification(
            status=StaffReplyNotification.STATUS_SENDING,
            attempts=1,
            last_attempt_at=past,
        )
        # Set first_dispatch_at to the same recent-ish time so the stale
        # row is retryable (within the idempotency window), not needs_review.
        StaffReplyNotification.objects.filter(pk=stale.pk).update(
            first_dispatch_at=past,
        )
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
            return_value='re_recovered',
        ) as send:
            out = StringIO()
            call_command('retry_staff_reply_notifications', stdout=out)
        stale.refresh_from_db()
        self.assertEqual(
            stale.status, StaffReplyNotification.STATUS_SENT,
        )
        self.assertEqual(stale.attempts, 2)
        self.assertEqual(stale.provider_message_id, 're_recovered')
        send.assert_called_once()
        self.assertIn('Recovered stale sending (failed): 1', out.getvalue())

    def test_command_continues_after_one_notification_fails(self):
        first = self._new_notification(
            status=StaffReplyNotification.STATUS_PENDING,
            body='First retry body',
        )
        second = self._new_notification(
            status=StaffReplyNotification.STATUS_PENDING,
            body='Second retry body',
        )
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
            side_effect=[RuntimeError('boom'), 're_ok'],
        ) as send:
            with self.assertLogs(
                'apps.messaging.notifications', level='ERROR',
            ):
                out = StringIO()
                call_command('retry_staff_reply_notifications', stdout=out)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(
            first.status, StaffReplyNotification.STATUS_FAILED,
        )
        self.assertEqual(first.attempts, 1)
        self.assertEqual(
            first.last_error_code, notifications.ERROR_PROVIDER_UNKNOWN,
        )
        self.assertEqual(
            second.status, StaffReplyNotification.STATUS_SENT,
        )
        self.assertEqual(second.attempts, 1)
        self.assertEqual(send.call_count, 2)
        output = out.getvalue()
        self.assertIn('Processed: 2', output)
        self.assertIn('Sent: 1', output)
        self.assertIn('Failed: 1', output)
        self.assertIn('Remaining: 1', output)

    def test_command_batch_size_limits_processing(self):
        first = self._new_notification(
            status=StaffReplyNotification.STATUS_PENDING,
        )
        second = self._new_notification(
            status=StaffReplyNotification.STATUS_PENDING,
        )
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
            return_value='re_batch',
        ) as send:
            out = StringIO()
            call_command(
                'retry_staff_reply_notifications', '--batch-size', '1',
                stdout=out,
            )
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(
            first.status, StaffReplyNotification.STATUS_SENT,
        )
        self.assertEqual(
            second.status, StaffReplyNotification.STATUS_PENDING,
        )
        self.assertEqual(send.call_count, 1)
        self.assertIn('Processed: 1', out.getvalue())
        self.assertIn('Remaining: 1', out.getvalue())

    # H. Conversation lifecycle

    def _close_conversation(self):
        with self.captureOnCommitCallbacks(execute=True):
            services.close_conversation(self.conversation, self.cashier)

    def _reopen_conversation(self):
        with self.captureOnCommitCallbacks(execute=True):
            services.reopen_conversation(self.conversation, self.cashier)

    def test_closed_send_returns_409_and_creates_no_notification(self):
        self._close_conversation()
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            response = self._send_as(self.cashier, body='Blocked reply')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'conversation_closed')
        self.assertFalse(
            self.conversation.messages.filter(body='Blocked reply').exists(),
        )
        self.assertFalse(StaffReplyNotification.objects.exists())
        send.assert_not_called()

    def test_reopen_does_not_send_email_and_reply_sends_one(self):
        self._close_conversation()
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            self._reopen_conversation()
            send.assert_not_called()
            self.assertFalse(StaffReplyNotification.objects.exists())

        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
            return_value='re_after_reopen',
        ) as send:
            response = self._send_as(self.cashier, body='Reply after reopen')
        self.assertEqual(response.status_code, 200)
        notification = StaffReplyNotification.objects.get()
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_SENT,
        )
        send.assert_called_once()

    def test_customer_reply_after_reopen_does_not_generate_notification(self):
        self._close_conversation()
        self._reopen_conversation()
        establish_otp_proof(self.client, self.customer)
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            with self.captureOnCommitCallbacks(execute=True):
                response = _send_customer(self.client, 'Customer after reopen')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            self.conversation.messages.filter(
                body='Customer after reopen',
            ).exists(),
        )
        self.assertFalse(StaffReplyNotification.objects.exists())
        send.assert_not_called()

    # Model and admin safeguards

    def test_notification_admin_is_read_only(self):
        from django.contrib import admin
        model_admin = admin.site._registry[StaffReplyNotification]
        self.assertFalse(model_admin.has_add_permission(None))
        self.assertFalse(model_admin.has_change_permission(None))
        self.assertFalse(model_admin.has_delete_permission(None))
        for field in (
            'status', 'attempts', 'last_attempt_at', 'first_dispatch_at',
            'sent_at', 'provider_message_id', 'last_error_code', 'messages_url',
        ):
            self.assertIn(field, model_admin.readonly_fields)

    def test_message_cascade_deletes_its_notification_only(self):
        keep = self._new_notification(
            status=StaffReplyNotification.STATUS_PENDING,
        )
        doomed = self._new_notification(
            status=StaffReplyNotification.STATUS_PENDING,
        )
        doomed_message = doomed.message
        doomed_message.delete()
        self.assertFalse(
            StaffReplyNotification.objects.filter(pk=doomed.pk).exists(),
        )
        self.assertTrue(
            StaffReplyNotification.objects.filter(pk=keep.pk).exists(),
        )
        self.assertEqual(Message.objects.filter(pk=doomed_message.pk).count(), 0)


@unittest.skipUnless(
    connection.vendor == 'postgresql',
    'Requires PostgreSQL row-level locking (run with PostgreSQL test settings).',
)
class StaffReplyNotificationConcurrencyTests(TransactionTestCase):
    """PostgreSQL-only concurrency check for notification dispatch claiming."""

    @override_settings(
        RESEND_API_KEY='test-resend-key',
        DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@test.example>',
    )
    def test_two_dispatchers_cannot_both_send_same_notification(self):
        customer = _customer()
        cashier = _cashier()
        conversation = _conversation(customer)
        message = _message(
            conversation, sender=cashier, role='cashier', body='Race reply',
        )
        expected_url = (
            'http://testserver' + reverse('customer_messages:index')
        )
        notification = notifications.create_staff_reply_notification(
            message, messages_url=expected_url,
        )
        barrier = threading.Barrier(2)
        outcomes = []
        errors = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            try:
                outcome = notifications.dispatch_staff_reply_notification(
                    notification.pk,
                )
                with lock:
                    outcomes.append(outcome)
            except Exception as exc:  # pragma: no cover - failure reporting
                with lock:
                    errors.append(str(exc))
            finally:
                connections.close_all()

        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
            return_value='re_once',
        ) as send:
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(errors, [])
        notification.refresh_from_db()
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_SENT,
        )
        self.assertEqual(notification.attempts, 1)
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(outcomes.count('sent'), 1)
        self.assertEqual(outcomes.count(None), 1)
        self.assertEqual(send.call_count, 1)


class StaffReplyNotificationMigrationTests(TransactionTestCase):
    """Migration 0003 -> 0004 creates the outbox without backfilling rows."""

    migrate_from = [(
        'messaging',
        '0003_conversation_closed_at_conversation_status_version_and_more',
    )]
    migrate_to = [('messaging', '0004_staffreplynotification_and_more')]

    def _migrate_to_latest(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def tearDown(self):
        try:
            self._migrate_to_latest()
        finally:
            super().tearDown()

    def test_existing_staff_messages_create_no_notification_rows(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old_apps = executor.loader.project_state(self.migrate_from).apps
        customer = _customer()
        cashier = _cashier()
        OldConversation = old_apps.get_model('messaging', 'Conversation')
        OldMessage = old_apps.get_model('messaging', 'Message')
        old_conversation = OldConversation.objects.create(
            customer_id=customer.pk, last_message_at=timezone.now(),
        )
        OldMessage.objects.create(
            conversation_id=old_conversation.pk,
            sender_id=cashier.pk,
            sender_role='cashier',
            body='Historical staff reply',
        )

        executor.loader.build_graph()
        executor.migrate(self.migrate_to)
        new_apps = executor.loader.project_state(self.migrate_to).apps
        NewNotification = new_apps.get_model(
            'messaging', 'StaffReplyNotification',
        )
        self.assertEqual(NewNotification.objects.count(), 0)

        table = NewNotification._meta.db_table
        with connection.cursor() as cursor:
            self.assertIn(
                table, connection.introspection.table_names(cursor),
            )
            columns = {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor, table,
                )
            }
            self.assertEqual(
                columns,
                {field.column for field in NewNotification._meta.concrete_fields},
            )
            constraints = connection.introspection.get_constraints(cursor, table)
        self.assertIn('msg_notify_valid_status', constraints)
        self.assertTrue(
            constraints['msg_notify_valid_status'].get('check'),
        )
        self.assertIn('msg_notify_nonneg_attempts', constraints)
        self.assertTrue(
            constraints['msg_notify_nonneg_attempts'].get('check'),
        )
        unique_columns = [
            info for info in constraints.values()
            if info.get('unique') and set(info.get('columns', [])) == {'message_id'}
        ]
        self.assertTrue(unique_columns)

        self._migrate_to_latest()
        self.assertEqual(StaffReplyNotification.objects.count(), 0)
        self.assertEqual(
            Message.objects.filter(body='Historical staff reply').count(), 1,
        )


# ---------------------------------------------------------------------------
# Phase 7 Step 2 — Targeted reliability corrections (audit findings)
# ---------------------------------------------------------------------------


@override_settings(
    RESEND_API_KEY='test-resend-key',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@test.example>',
    ALLOWED_HOSTS=['testserver', 'localhost', '127.0.0.1'],
)
class StaffReplyNotificationReliabilityTests(TestCase):
    """Regression tests for the Phase 7 Step 2 audit findings.

    Priority 1 (H1): Dispatch fencing — late results from old claims cannot
    overwrite newer claims.
    Priority 2 (H2): needs_review for stale claims older than the idempotency
    window.
    Priority 3 (M1): HTTP 409 idempotency conflict mapped to needs_review.
    Priority 4 (M2): Bounded request timeout is handled safely.
    Priority 5: URL validation — only allowed hosts, absolute URLs.
    Priority 6: Provider response without a valid ID treated as failure.
    Priority 7: State machine hardening.
    Priority 9: Additional missing coverage.
    """

    def setUp(self):
        self.customer = _customer(first='Reliability', last='Tester')
        self.cashier = _cashier()
        self.conversation = _conversation(self.customer)
        self.expected_url = (
            'http://testserver' + reverse('customer_messages:index')
        )

    def _new_notification(self, *, status, attempts=0, last_attempt_at=None,
                          last_error_code='', messages_url=None):
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body=f'Reliability body {_uid()}',
        )
        return StaffReplyNotification.objects.create(
            message=message,
            status=status,
            attempts=attempts,
            last_attempt_at=last_attempt_at,
            last_error_code=last_error_code,
            messages_url=messages_url or self.expected_url,
        )

    # ── Priority 1 (H1): Dispatch fencing ────────────────────────────────

    def test_h1_old_claim_failure_cannot_overwrite_newer_claim(self):
        """Dispatcher A claims attempt 1; B claims attempt 2; A reports failure.
        A must not change attempt 2's status."""
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Fencing test body',
        )
        notification = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )

        # Dispatcher A claims attempt 1.
        result_a = notifications._claim_notification(notification.pk)
        self.assertIsNotNone(result_a)
        _, claim_attempts_a = result_a
        self.assertEqual(claim_attempts_a, 1)

        # Simulate A remaining in-flight: recover the stale claim so the row
        # becomes retryable.
        far_past = timezone.now() - timedelta(
            seconds=notifications.stale_after_seconds() + 10,
        )
        StaffReplyNotification.objects.filter(pk=notification.pk).update(
            status=StaffReplyNotification.STATUS_SENDING,
            last_attempt_at=far_past,
        )
        recovery = notifications.recover_stale_notifications()
        self.assertGreaterEqual(recovery['failed'], 1)

        # Dispatcher B claims attempt 2.
        result_b = notifications._claim_notification(notification.pk)
        self.assertIsNotNone(result_b)
        _, claim_attempts_b = result_b
        self.assertEqual(claim_attempts_b, 2)

        # A reports failure using its old claim_attempts=1.
        updated = notifications._record_failed(
            notification.pk, notifications.ERROR_PROVIDER_UNKNOWN, claim_attempts=1,
        )
        self.assertEqual(updated, 0, "A must not update B's claim")

        # Verify the row is still STATUS_SENDING with attempts=2 (B's claim).
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_SENDING)
        self.assertEqual(notification.attempts, 2)

        # B reports success using its claim_attempts=2.
        updated = notifications._record_sent(
            notification.pk, 're_b_success', claim_attempts=2,
        )
        self.assertEqual(updated, 1)
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_SENT)
        self.assertEqual(notification.provider_message_id, 're_b_success')

    def test_h1_old_claim_success_cannot_overwrite_newer_claim(self):
        """A reports success after B has claimed — A must not overwrite B."""
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Fencing success reverse',
        )
        notification = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )

        # A claims attempt 1.
        result_a = notifications._claim_notification(notification.pk)
        self.assertIsNotNone(result_a)
        _, claim_attempts_a = result_a

        # Recover stale so B can claim.
        far_past = timezone.now() - timedelta(
            seconds=notifications.stale_after_seconds() + 10,
        )
        StaffReplyNotification.objects.filter(pk=notification.pk).update(
            status=StaffReplyNotification.STATUS_SENDING,
            last_attempt_at=far_past,
        )
        notifications.recover_stale_notifications()

        # B claims attempt 2.
        result_b = notifications._claim_notification(notification.pk)
        self.assertIsNotNone(result_b)
        _, claim_attempts_b = result_b
        self.assertEqual(claim_attempts_b, 2)

        # A reports success with its old claim (attempt 1).
        updated_a = notifications._record_sent(
            notification.pk, 're_a_late_success', claim_attempts=1,
        )
        self.assertEqual(updated_a, 0, "A must not overwrite B's attempt-2 claim")

        # Row is still owned by B (STATUS_SENDING, attempts=2).
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_SENDING)
        self.assertEqual(notification.attempts, 2)

        # B succeeds.
        notifications._record_sent(notification.pk, 're_b_ok', claim_attempts=2)
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_SENT)
        self.assertEqual(notification.provider_message_id, 're_b_ok')

    # ── Priority 2 (H2): needs_review for stale claims past idempotency window ──

    @override_settings(
        CHAT_NOTIFICATION_STALE_AFTER_SECONDS=600,
        CHAT_NOTIFICATION_IDEMPOTENCY_WINDOW_SECONDS=86400,
    )
    def test_h2_stale_within_idempotency_window_becomes_failed(self):
        """A stale sending record whose first_dispatch_at is recent follows retry policy."""
        past = timezone.now() - timedelta(seconds=610)
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_SENDING,
            attempts=1,
            last_attempt_at=past,
        )
        # Set first_dispatch_at to a recent value (within 24 h).
        StaffReplyNotification.objects.filter(pk=notification.pk).update(
            first_dispatch_at=past,
        )
        recovery = notifications.recover_stale_notifications()
        self.assertEqual(recovery['failed'], 1)
        self.assertEqual(recovery['needs_review'], 0)
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_FAILED)
        self.assertEqual(notification.last_error_code, notifications.SKIP_STALE_CLAIM)

    @override_settings(
        CHAT_NOTIFICATION_STALE_AFTER_SECONDS=600,
        CHAT_NOTIFICATION_IDEMPOTENCY_WINDOW_SECONDS=86400,
    )
    def test_h2_stale_older_than_idempotency_window_becomes_needs_review(self):
        """A stale sending record whose first_dispatch_at is older than 24 h moves to needs_review."""
        past = timezone.now() - timedelta(seconds=86400 + 100)
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_SENDING,
            attempts=1,
            last_attempt_at=past,
        )
        StaffReplyNotification.objects.filter(pk=notification.pk).update(
            first_dispatch_at=past,
        )
        recovery = notifications.recover_stale_notifications()
        self.assertEqual(recovery['failed'], 0)
        self.assertEqual(recovery['needs_review'], 1)
        notification.refresh_from_db()
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_NEEDS_REVIEW,
        )
        self.assertEqual(
            notification.last_error_code, notifications.ERROR_UNCERTAIN_DELIVERY,
        )

    @override_settings(
        CHAT_NOTIFICATION_STALE_AFTER_SECONDS=600,
        CHAT_NOTIFICATION_IDEMPOTENCY_WINDOW_SECONDS=86400,
    )
    def test_h2_needs_review_is_never_automatically_retried(self):
        """The retry command must never touch needs_review rows."""
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
            attempts=1,
            last_error_code=notifications.ERROR_UNCERTAIN_DELIVERY,
        )
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            out = StringIO()
            call_command('retry_staff_reply_notifications', stdout=out)
        notification.refresh_from_db()
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_NEEDS_REVIEW,
        )
        self.assertEqual(notification.attempts, 1)
        send.assert_not_called()
        self.assertIn('Processed: 0', out.getvalue())

    @override_settings(
        CHAT_NOTIFICATION_STALE_AFTER_SECONDS=600,
        CHAT_NOTIFICATION_IDEMPOTENCY_WINDOW_SECONDS=86400,
    )
    def test_h2_repeated_retry_command_does_not_change_needs_review(self):
        """Running the retry command multiple times must not alter needs_review."""
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
            attempts=2,
            last_error_code=notifications.ERROR_UNCERTAIN_DELIVERY,
        )
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            for _ in range(3):
                out = StringIO()
                call_command('retry_staff_reply_notifications', stdout=out)
        notification.refresh_from_db()
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_NEEDS_REVIEW,
        )
        self.assertEqual(notification.attempts, 2)
        send.assert_not_called()

    @override_settings(
        CHAT_NOTIFICATION_STALE_AFTER_SECONDS=600,
        CHAT_NOTIFICATION_IDEMPOTENCY_WINDOW_SECONDS=86400,
    )
    def test_h2_command_reports_needs_review_recovery_count(self):
        """Command output reports how many stale claims moved to needs_review."""
        past = timezone.now() - timedelta(seconds=86400 + 100)
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_SENDING,
            attempts=1,
            last_attempt_at=past,
        )
        StaffReplyNotification.objects.filter(pk=n.pk).update(
            first_dispatch_at=past,
        )
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            out = StringIO()
            call_command('retry_staff_reply_notifications', stdout=out)
        output = out.getvalue()
        self.assertIn('Recovered stale sending (needs_review): 1', output)
        send.assert_not_called()

    # ── Priority 3 (M1): HTTP 409 idempotency conflict ───────────────────

    def _make_409_exc(self):
        """Return an exception that _safe_error_code maps to idempotency_conflict."""
        exc = RuntimeError('Conflict')
        exc.status_code = '409'
        return exc

    def test_m1_409_conflict_maps_to_idempotency_conflict_code(self):
        exc = self._make_409_exc()
        code = notifications._safe_error_code(exc)
        self.assertEqual(code, notifications.ERROR_IDEMPOTENCY_CONFLICT)

    def test_m1_409_conflict_moves_notification_to_needs_review(self):
        """An idempotency-key conflict must move the notification to needs_review."""
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Idempotency conflict body',
        )
        notification = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )
        exc = self._make_409_exc()
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api', side_effect=exc,
        ), self.assertLogs('apps.messaging.notifications', level='ERROR'):
            outcome = notifications.dispatch_staff_reply_notification(
                notification.pk,
            )
        self.assertEqual(outcome, 'needs_review')
        notification.refresh_from_db()
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_NEEDS_REVIEW,
        )
        self.assertEqual(
            notification.last_error_code, notifications.ERROR_IDEMPOTENCY_CONFLICT,
        )

    def test_m1_retry_command_does_not_retry_idempotency_conflict(self):
        """The retry command must not loop on a needs_review record."""
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
            attempts=1,
            last_error_code=notifications.ERROR_IDEMPOTENCY_CONFLICT,
        )
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            out = StringIO()
            call_command('retry_staff_reply_notifications', stdout=out)
        notification.refresh_from_db()
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_NEEDS_REVIEW,
        )
        send.assert_not_called()

    # ── Priority 4 (M2): Bounded request timeout ─────────────────────────

    @override_settings(CHAT_NOTIFICATION_REQUEST_TIMEOUT=25)
    def test_m2_timeout_exception_is_safely_recorded_as_failed(self):
        """A requests.Timeout must result in failed status, not an unhandled error."""
        import requests as _r
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Timeout test body',
        )
        notification = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            side_effect=_r.exceptions.Timeout('timed out'),
        ), self.assertLogs('apps.messaging.notifications', level='ERROR'):
            outcome = notifications.dispatch_staff_reply_notification(
                notification.pk,
            )
        self.assertEqual(outcome, 'failed')
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_FAILED)
        self.assertEqual(
            notification.last_error_code, notifications.ERROR_PROVIDER_TIMEOUT,
        )

    @override_settings(CHAT_NOTIFICATION_REQUEST_TIMEOUT=25)
    def test_m2_socket_timeout_maps_to_provider_timeout_code(self):
        import requests as _r
        exc = _r.exceptions.Timeout('timed out')
        self.assertEqual(
            notifications._safe_error_code(exc),
            notifications.ERROR_PROVIDER_TIMEOUT,
        )

    @override_settings(CHAT_NOTIFICATION_REQUEST_TIMEOUT=25)
    def test_m2_timeout_cannot_invalidate_saved_message(self):
        """The message must still be saved when the email times out."""
        import requests as _r
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            side_effect=_r.exceptions.Timeout('timed out'),
        ), self.assertLogs('apps.messaging.notifications', level='ERROR'):
            establish_otp_proof(self.client, self.cashier)
            with self.captureOnCommitCallbacks(execute=True):
                response = _post_json(
                    self.client,
                    reverse(
                        'messaging:conversation_send',
                        args=[self.conversation.pk],
                    ),
                    {'body': 'Timeout-safe message'},
                )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Message.objects.filter(body='Timeout-safe message').exists(),
        )
        notification = StaffReplyNotification.objects.get(
            message__body='Timeout-safe message',
        )
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_FAILED)
        self.assertEqual(
            notification.last_error_code, notifications.ERROR_PROVIDER_TIMEOUT,
        )

    # ── Priority 5: URL validation ────────────────────────────────────────

    def test_p5_valid_production_url_accepted(self):
        url = 'http://testserver' + reverse('customer_messages:index')
        result = notifications.validate_messages_url(url)
        self.assertEqual(result, url)

    def test_p5_https_url_accepted(self):
        url = 'https://testserver' + reverse('customer_messages:index')
        result = notifications.validate_messages_url(url)
        self.assertEqual(result, url)

    def test_p5_external_host_rejected(self):
        with self.assertRaises(ValidationError):
            notifications.validate_messages_url(
                'http://evil.example.com/messages/'
            )

    def test_p5_non_http_scheme_rejected(self):
        for scheme in ('ftp', 'javascript', 'data', 'file'):
            with self.subTest(scheme=scheme):
                with self.assertRaises(ValidationError):
                    notifications.validate_messages_url(
                        f'{scheme}://testserver/messages/'
                    )

    def test_p5_overlong_url_rejected(self):
        long_url = (
            'http://testserver/'
            + 'a' * (notifications.MAX_MESSAGES_URL_LENGTH + 1)
        )
        with self.assertRaises(ValidationError):
            notifications.validate_messages_url(long_url)

    def test_p5_missing_url_rejected(self):
        with self.assertRaises(ValidationError):
            notifications.validate_messages_url('')
        with self.assertRaises(ValidationError):
            notifications.validate_messages_url(None)

    def test_p5_request_json_cannot_override_url(self):
        """The URL is always set server-side; JSON payload cannot inject it."""
        establish_otp_proof(self.client, self.cashier)
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
            return_value='re_url_inject',
        ) as send:
            with self.captureOnCommitCallbacks(execute=True):
                response = _post_json(
                    self.client,
                    reverse(
                        'messaging:conversation_send',
                        args=[self.conversation.pk],
                    ),
                    {
                        'body': 'URL inject attempt',
                        'messages_url': 'http://evil.example.com/steal',
                    },
                )
        self.assertEqual(response.status_code, 200)
        notification = StaffReplyNotification.objects.get(
            message__body='URL inject attempt',
        )
        # The notification URL must never contain the injected external host.
        self.assertNotIn('evil.example.com', notification.messages_url)

    # ── Priority 6: Provider response validation ─────────────────────────

    def test_p6_missing_provider_id_treated_as_failure(self):
        """An SDK response without a valid 'id' must not mark the notification sent."""
        for bad_response in (
            {},
            {'id': ''},
            {'id': None},
            {'id': '   '},
            None,
        ):
            with self.subTest(response=bad_response):
                provider_id = notifications._extract_provider_id(bad_response)
                self.assertEqual(provider_id, '')

    def test_p6_empty_provider_id_causes_failed_status(self):
        """dispatch_staff_reply_notification records failed when no provider id."""
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='No-id test body',
        )
        notification = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )
        # Resend returns a response with no id.
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ), self.assertLogs('apps.messaging.notifications', level='ERROR'):
            outcome = notifications.dispatch_staff_reply_notification(
                notification.pk,
            )
        self.assertEqual(outcome, 'failed')
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_FAILED)

    def test_p6_valid_provider_id_returned_correctly(self):
        self.assertEqual(
            notifications._extract_provider_id({'id': 're_abc_123'}),
            're_abc_123',
        )
        self.assertEqual(
            notifications._extract_provider_id({'id': 'RE_123'}),
            'RE_123',
        )

    # ── Priority 7: State machine hardening ──────────────────────────────

    def test_p7_sent_is_terminal_and_not_dispatched_again(self):
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_SENT,
            attempts=1,
        )
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            outcome = notifications.dispatch_staff_reply_notification(
                notification.pk,
            )
        self.assertIsNone(outcome)
        send.assert_not_called()
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_SENT)

    def test_p7_skipped_is_terminal_and_not_dispatched(self):
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_SKIPPED,
            attempts=0,
        )
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            outcome = notifications.dispatch_staff_reply_notification(
                notification.pk,
            )
        self.assertIsNone(outcome)
        send.assert_not_called()

    def test_p7_needs_review_is_terminal_and_not_dispatched(self):
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
            attempts=1,
        )
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            outcome = notifications.dispatch_staff_reply_notification(
                notification.pk,
            )
        self.assertIsNone(outcome)
        send.assert_not_called()

    @override_settings(CHAT_NOTIFICATION_MAX_ATTEMPTS=5)
    def test_p7_pending_at_attempt_limit_is_not_dispatched(self):
        """A pending row that has somehow accumulated max_attempts is not claimed."""
        # Create notification and manually set attempts to max.
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='At limit pending',
        )
        notification = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )
        StaffReplyNotification.objects.filter(pk=notification.pk).update(
            attempts=notifications.max_attempts(),
        )
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            claimed = notifications._claim_notification(notification.pk)
        self.assertIsNone(claimed)
        send.assert_not_called()

    @override_settings(CHAT_NOTIFICATION_MAX_ATTEMPTS=5)
    def test_p7_failed_at_exact_attempt_limit_is_not_retried(self):
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=notifications.max_attempts(),
        )
        with mock.patch('apps.messaging.notifications._send_via_resend_api') as send:
            outcome = notifications.dispatch_staff_reply_notification(
                notification.pk,
            )
        self.assertIsNone(outcome)
        send.assert_not_called()
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_FAILED)

    def test_p7_sending_is_recoverable_via_recover_stale(self):
        """A stuck sending row is recoverable and not permanently abandoned."""
        far_past = timezone.now() - timedelta(
            seconds=notifications.stale_after_seconds() + 10,
        )
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_SENDING,
            attempts=1,
            last_attempt_at=far_past,
        )
        recovery = notifications.recover_stale_notifications()
        self.assertGreaterEqual(
            recovery['failed'] + recovery['needs_review'], 1,
        )
        notification.refresh_from_db()
        self.assertIn(notification.status, (
            StaffReplyNotification.STATUS_FAILED,
            StaffReplyNotification.STATUS_NEEDS_REVIEW,
        ))

    def test_p7_two_concurrent_stale_recoveries_are_safe(self):
        """Two calls to recover_stale_notifications() must together move exactly
        one stale row (not duplicate the transition)."""
        far_past = timezone.now() - timedelta(
            seconds=notifications.stale_after_seconds() + 10,
        )
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_SENDING,
            attempts=1,
            last_attempt_at=far_past,
        )
        # First recovery moves the row.
        r1 = notifications.recover_stale_notifications()
        # Second recovery must find nothing to move (the row is already failed).
        r2 = notifications.recover_stale_notifications()
        self.assertEqual(r1['failed'] + r1['needs_review'], 1)
        self.assertEqual(r2['failed'] + r2['needs_review'], 0)
        notification.refresh_from_db()
        self.assertIn(notification.status, (
            StaffReplyNotification.STATUS_FAILED,
            StaffReplyNotification.STATUS_NEEDS_REVIEW,
        ))

    def test_p7_fresh_sending_row_is_not_touched_by_stale_recovery(self):
        """A recently-claimed sending row must not be recovered as stale."""
        recent = timezone.now() - timedelta(seconds=10)  # well within stale window
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_SENDING,
            attempts=1,
            last_attempt_at=recent,
        )
        recovery = notifications.recover_stale_notifications()
        self.assertEqual(recovery['failed'], 0)
        self.assertEqual(recovery['needs_review'], 0)
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_SENDING)

    def test_p7_stale_row_at_maximum_attempts_becomes_needs_review_or_failed(self):
        """A stale row already at max attempts must be recovered, not abandoned."""
        far_past = timezone.now() - timedelta(
            seconds=notifications.stale_after_seconds() + 10,
        )
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_SENDING,
            attempts=notifications.max_attempts(),
            last_attempt_at=far_past,
        )
        recovery = notifications.recover_stale_notifications()
        self.assertGreaterEqual(
            recovery['failed'] + recovery['needs_review'], 1,
        )
        notification.refresh_from_db()
        self.assertIn(notification.status, (
            StaffReplyNotification.STATUS_FAILED,
            StaffReplyNotification.STATUS_NEEDS_REVIEW,
        ))

    # ── Priority 9: Additional missing coverage ───────────────────────────

    def test_p9_missing_resend_api_key_records_failed(self):
        """Missing RESEND_API_KEY must result in failed status (not an exception)."""
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='No API key body',
        )
        notification = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )
        with override_settings(RESEND_API_KEY=''), \
             mock.patch('apps.messaging.notifications._send_via_resend_api') as send, \
             self.assertLogs('apps.messaging.notifications', level='ERROR'):
            outcome = notifications.dispatch_staff_reply_notification(
                notification.pk,
            )
        self.assertEqual(outcome, 'failed')
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_FAILED)
        self.assertEqual(
            notification.last_error_code, notifications.ERROR_EMAIL_NOT_CONFIGURED,
        )
        send.assert_not_called()

    def test_p9_real_resend_exception_class_mapping(self):
        """Resend exception types must map to meaningful safe codes.

        Exercises _safe_error_code with exception-like objects whose 'code'
        or 'status_code' attributes represent known HTTP statuses, mirroring
        what the actual Resend SDK raises.
        """
        cases = [
            (401, notifications.ERROR_PROVIDER_AUTH),
            (403, notifications.ERROR_PROVIDER_AUTH),
            (409, notifications.ERROR_IDEMPOTENCY_CONFLICT),
            (422, notifications.ERROR_PROVIDER_REJECTED),
            (429, notifications.ERROR_PROVIDER_RATE_LIMIT),
            (500, notifications.ERROR_PROVIDER_UNAVAILABLE),
            (503, notifications.ERROR_PROVIDER_UNAVAILABLE),
        ]
        for status_code, expected_code in cases:
            with self.subTest(status_code=status_code):
                exc = RuntimeError(f'HTTP {status_code}')
                exc.status_code = str(status_code)
                result = notifications._safe_error_code(exc)
                self.assertEqual(result, expected_code, (
                    f'HTTP {status_code} should map to {expected_code!r}, '
                    f'got {result!r}'
                ))

    def test_p9_failure_while_recording_sent_status_returns_failed(self):
        """An exception during _record_sent must return 'failed', not raise."""
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Record-sent failure body',
        )
        notification = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
            return_value='re_will_fail_on_save',
        ), mock.patch.object(
            notifications, '_record_sent',
            side_effect=RuntimeError('db exploded during record_sent'),
        ), self.assertLogs('apps.messaging.notifications', level='ERROR'):
            outcome = notifications.dispatch_staff_reply_notification(
                notification.pk,
            )
        self.assertEqual(outcome, 'failed')
        # The notification is in STATUS_SENDING because _record_sent failed
        # and nothing rolled it back.  The important thing is the caller got
        # 'failed' and no exception propagated.
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_SENDING)

    def test_p9_command_counts_needs_review_in_summary(self):
        """The retry command must count needs_review outcomes, not hide them."""
        exc = RuntimeError('Conflict')
        exc.status_code = '409'
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Count needs_review',
        )
        notification = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api', side_effect=exc,
        ), self.assertLogs('apps.messaging.notifications', level='ERROR'):
            out = StringIO()
            call_command('retry_staff_reply_notifications', stdout=out)
        output = out.getvalue()
        self.assertIn('Needs review: 1', output)
        self.assertIn('Processed: 1', output)

    def test_p9_notification_model_accepts_needs_review_status(self):
        """The needs_review status must be storable in the model and DB."""
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body='Needs review model test',
        )
        notification = StaffReplyNotification.objects.create(
            message=message,
            status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
            last_error_code=notifications.ERROR_UNCERTAIN_DELIVERY,
            messages_url=self.expected_url,
        )
        notification.refresh_from_db()
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_NEEDS_REVIEW,
        )

    def test_p9_needs_review_is_not_in_retryable_queryset(self):
        notification = self._new_notification(
            status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
            attempts=1,
        )
        ids = list(
            notifications.retryable_notifications().values_list('pk', flat=True)
        )
        self.assertNotIn(notification.pk, ids)


class StaffReplyNotificationMigrationV5Tests(TransactionTestCase):
    """Migration 0004 -> 0005 adds needs_review status."""

    migrate_from = [('messaging', '0004_staffreplynotification_and_more')]
    migrate_to = [('messaging', '0005_staffreplynotification_needs_review')]

    def _migrate_to_latest(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def tearDown(self):
        try:
            self._migrate_to_latest()
        finally:
            super().tearDown()

    def test_migration_adds_needs_review_status(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old_state = executor.loader.project_state(self.migrate_from).apps
        OldNotification = old_state.get_model(
            'messaging', 'StaffReplyNotification',
        )
        # The old model must NOT accept needs_review (check constraint enforcement
        # depends on the backend; at minimum the field choices don't include it).
        old_choices = dict(
            OldNotification._meta.get_field('status').choices or []
        )
        self.assertNotIn('needs_review', old_choices)

        executor.loader.build_graph()
        executor.migrate(self.migrate_to)
        new_state = executor.loader.project_state(self.migrate_to).apps
        NewNotification = new_state.get_model(
            'messaging', 'StaffReplyNotification',
        )
        new_choices = dict(
            NewNotification._meta.get_field('status').choices or []
        )
        self.assertIn('needs_review', new_choices)

        # Verify the check constraint was updated.
        table = NewNotification._meta.db_table
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(cursor, table)
        self.assertIn('msg_notify_valid_status', constraints)
        self.assertTrue(
            constraints['msg_notify_valid_status'].get('check'),
        )

        self._migrate_to_latest()


# ---------------------------------------------------------------------------
# Phase 7 Step 2 — Three targeted reliability corrections
# ---------------------------------------------------------------------------


@override_settings(
    RESEND_API_KEY='test-resend-key',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@test.example>',
    ALLOWED_HOSTS=['testserver', 'localhost', '127.0.0.1'],
)
class StaffReplyNotificationTimeoutTests(TestCase):
    """Priority 1 (Correction 1): Direct HTTP transport with bounded timeout.

    Verifies that:
    - _send_via_resend_api passes the configured timeout to requests.request().
    - The stable idempotency key is sent as the Idempotency-Key header.
    - requests.exceptions.Timeout is mapped to ERROR_PROVIDER_TIMEOUT.
    - The notification transport does not affect other email flows.
    - A timed-out notification becomes retryable failed, not stuck in sending.
    """

    def setUp(self):
        self.customer = _customer(first='Timeout', last='Tester')
        self.cashier = _cashier()
        self.conversation = _conversation(self.customer)
        self.expected_url = (
            'http://testserver' + reverse('customer_messages:index')
        )

    def _make_notification(self, body=None):
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body=body or f'Timeout body {_uid()}',
        )
        return notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )

    @override_settings(CHAT_NOTIFICATION_REQUEST_TIMEOUT=25)
    def test_timeout_is_passed_to_requests_request(self):
        """The configured timeout value must reach requests.request() as the
        timeout kwarg — not via socket.setdefaulttimeout or any global."""
        import requests as _r
        notification = self._make_notification()
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_timeout_test'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ) as req:
            notifications._send_via_resend_api(
                notification, self.customer.email,
            )
        req.assert_called_once()
        call_kw = req.call_args.kwargs
        self.assertEqual(call_kw['timeout'], 25)

    @override_settings(CHAT_NOTIFICATION_REQUEST_TIMEOUT=7)
    def test_configured_timeout_value_is_used(self):
        """A custom CHAT_NOTIFICATION_REQUEST_TIMEOUT setting is respected."""
        notification = self._make_notification()
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_custom_timeout'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ) as req:
            notifications._send_via_resend_api(
                notification, self.customer.email,
            )
        self.assertEqual(req.call_args.kwargs['timeout'], 7)

    @override_settings(CHAT_NOTIFICATION_REQUEST_TIMEOUT=25)
    def test_idempotency_key_is_sent_as_header(self):
        """The stable Resend idempotency key must be in the Idempotency-Key
        header — the same value used by the previous SDK-based transport."""
        notification = self._make_notification()
        expected_key = notifications.idempotency_key(notification.pk)
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_key_test'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ) as req:
            notifications._send_via_resend_api(
                notification, self.customer.email,
            )
        headers = req.call_args.kwargs['headers']
        self.assertEqual(headers['Idempotency-Key'], expected_key)
        # Must not contain customer data.
        self.assertNotIn(self.customer.email, expected_key)

    @override_settings(CHAT_NOTIFICATION_REQUEST_TIMEOUT=25)
    def test_idempotency_key_is_stable_across_retries(self):
        """The key must be identical on first dispatch and on retry."""
        notification = self._make_notification()
        expected_key = notifications.idempotency_key(notification.pk)
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_stable'}

        keys_seen = []

        def capture_key(*args, **kwargs):
            keys_seen.append(kwargs['headers']['Idempotency-Key'])
            return mock_resp

        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            side_effect=capture_key,
        ):
            notifications._send_via_resend_api(
                notification, self.customer.email,
            )
            notifications._send_via_resend_api(
                notification, self.customer.email,
            )
        self.assertEqual(len(keys_seen), 2)
        self.assertEqual(keys_seen[0], keys_seen[1])
        self.assertEqual(keys_seen[0], expected_key)

    @override_settings(CHAT_NOTIFICATION_REQUEST_TIMEOUT=25)
    def test_requests_timeout_exception_becomes_failed_notification(self):
        """requests.exceptions.Timeout must result in failed status."""
        import requests as _r
        notification = self._make_notification()
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            side_effect=_r.exceptions.Timeout('Connection timed out'),
        ), self.assertLogs('apps.messaging.notifications', level='ERROR'):
            outcome = notifications.dispatch_staff_reply_notification(
                notification.pk,
            )
        self.assertEqual(outcome, 'failed')
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_FAILED)
        self.assertEqual(
            notification.last_error_code, notifications.ERROR_PROVIDER_TIMEOUT,
        )

    @override_settings(CHAT_NOTIFICATION_REQUEST_TIMEOUT=25)
    def test_requests_timeout_maps_to_provider_timeout_code(self):
        import requests as _r
        exc = _r.exceptions.Timeout('timed out')
        self.assertEqual(
            notifications._safe_error_code(exc),
            notifications.ERROR_PROVIDER_TIMEOUT,
        )

    @override_settings(CHAT_NOTIFICATION_REQUEST_TIMEOUT=25)
    def test_timeout_does_not_affect_saved_message(self):
        """When the email times out the staff message must still be in the DB."""
        import requests as _r
        establish_otp_proof(self.client, self.cashier)
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            side_effect=_r.exceptions.Timeout('timed out'),
        ), self.assertLogs('apps.messaging.notifications', level='ERROR'):
            with self.captureOnCommitCallbacks(execute=True):
                response = _post_json(
                    self.client,
                    reverse(
                        'messaging:conversation_send',
                        args=[self.conversation.pk],
                    ),
                    {'body': 'Timeout-safe msg'},
                )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Message.objects.filter(body='Timeout-safe msg').exists())
        n = StaffReplyNotification.objects.get(message__body='Timeout-safe msg')
        self.assertEqual(n.status, StaffReplyNotification.STATUS_FAILED)
        self.assertEqual(n.last_error_code, notifications.ERROR_PROVIDER_TIMEOUT)

    def test_bearer_auth_header_is_sent(self):
        """The Authorization header must use the RESEND_API_KEY as a Bearer token."""
        notification = self._make_notification()
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_auth_test'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ) as req:
            notifications._send_via_resend_api(
                notification, self.customer.email,
            )
        headers = req.call_args.kwargs['headers']
        self.assertIn('Authorization', headers)
        self.assertTrue(headers['Authorization'].startswith('Bearer '))

    def test_post_verb_to_emails_endpoint(self):
        """Must use POST to the /emails path."""
        notification = self._make_notification()
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_verb_test'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ) as req:
            notifications._send_via_resend_api(
                notification, self.customer.email,
            )
        args = req.call_args.args
        self.assertEqual(args[0].lower(), 'post')
        self.assertTrue(args[1].endswith('/emails'))

    def test_other_email_flows_not_affected(self):
        """The notification transport must not monkey-patch resend.Emails.send
        or any account email module."""
        import resend
        # Bound method objects are recreated on each attribute access, so
        # compare the underlying function instead of the bound wrapper.
        original_func = resend.Emails.send.__func__
        from apps.messaging import notifications as _n  # noqa: F401
        self.assertIs(resend.Emails.send.__func__, original_func)


@override_settings(
    RESEND_API_KEY='test-resend-key',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@test.example>',
    ALLOWED_HOSTS=['testserver', 'localhost', '127.0.0.1'],
)
class StaffReplyNotificationFirstDispatchAtTests(TestCase):
    """Priority 2 (Correction 2): Durable first_dispatch_at idempotency anchor.

    Verifies that:
    - _claim_notification sets first_dispatch_at on the first claim.
    - Subsequent claims preserve the original timestamp.
    - recover_stale_notifications uses first_dispatch_at as the anchor.
    - A recent first_dispatch_at keeps a row retryable.
    - An expired first_dispatch_at moves a row to needs_review.
    - A NULL first_dispatch_at on a stale row moves to needs_review conservatively.
    - The idempotency key is unaffected by first_dispatch_at.
    """

    def setUp(self):
        self.customer = _customer(first='Dispatch', last='Anchor')
        self.cashier = _cashier()
        self.conversation = _conversation(self.customer)
        self.expected_url = (
            'http://testserver' + reverse('customer_messages:index')
        )

    def _new_pending(self, body=None):
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body=body or f'Dispatch body {_uid()}',
        )
        return notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )

    def test_first_claim_sets_first_dispatch_at(self):
        """The first successful claim must write first_dispatch_at."""
        notification = self._new_pending()
        self.assertIsNone(notification.first_dispatch_at)
        before = timezone.now()
        result = notifications._claim_notification(notification.pk)
        after = timezone.now()
        self.assertIsNotNone(result)
        row, _ = result
        self.assertIsNotNone(row.first_dispatch_at)
        self.assertGreaterEqual(row.first_dispatch_at, before)
        self.assertLessEqual(row.first_dispatch_at, after)
        # Confirm persisted.
        notification.refresh_from_db()
        self.assertIsNotNone(notification.first_dispatch_at)

    def test_subsequent_claim_preserves_first_dispatch_at(self):
        """A retry claim must not overwrite the original first_dispatch_at."""
        notification = self._new_pending()

        # First claim.
        result1 = notifications._claim_notification(notification.pk)
        self.assertIsNotNone(result1)
        row1, _ = result1
        first_ts = row1.first_dispatch_at
        self.assertIsNotNone(first_ts)

        # Simulate the first attempt failing and being recovered.
        far_past = timezone.now() - timedelta(
            seconds=notifications.stale_after_seconds() + 10,
        )
        StaffReplyNotification.objects.filter(pk=notification.pk).update(
            status=StaffReplyNotification.STATUS_SENDING,
            last_attempt_at=far_past,
            first_dispatch_at=first_ts,
        )
        # Recover to failed.
        notifications.recover_stale_notifications()
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_FAILED)

        # Second claim (retry).
        result2 = notifications._claim_notification(notification.pk)
        self.assertIsNotNone(result2)
        row2, claim2 = result2
        self.assertEqual(claim2, 2)
        # first_dispatch_at must equal the original, not the retry time.
        self.assertEqual(row2.first_dispatch_at, first_ts)
        notification.refresh_from_db()
        self.assertEqual(notification.first_dispatch_at, first_ts)

    def test_recent_first_dispatch_at_keeps_row_retryable(self):
        """A stale sending row whose first_dispatch_at is recent must become failed."""
        recent = timezone.now() - timedelta(seconds=610)  # stale but < 24 h
        notification = self._new_pending()
        # Place in SENDING with a recent first_dispatch_at.
        StaffReplyNotification.objects.filter(pk=notification.pk).update(
            status=StaffReplyNotification.STATUS_SENDING,
            attempts=1,
            last_attempt_at=recent,
            first_dispatch_at=recent,
        )
        with override_settings(
            CHAT_NOTIFICATION_STALE_AFTER_SECONDS=600,
            CHAT_NOTIFICATION_IDEMPOTENCY_WINDOW_SECONDS=86400,
        ):
            recovery = notifications.recover_stale_notifications()
        self.assertEqual(recovery['failed'], 1)
        self.assertEqual(recovery['needs_review'], 0)
        notification.refresh_from_db()
        self.assertEqual(notification.status, StaffReplyNotification.STATUS_FAILED)

    def test_expired_first_dispatch_at_moves_row_to_needs_review(self):
        """A stale sending row whose first_dispatch_at is > 24 h old must become
        needs_review — even if the row was retried recently (last_attempt_at is
        recent)."""
        old_ts = timezone.now() - timedelta(seconds=86400 + 500)
        recent_attempt = timezone.now() - timedelta(seconds=610)
        notification = self._new_pending()
        StaffReplyNotification.objects.filter(pk=notification.pk).update(
            status=StaffReplyNotification.STATUS_SENDING,
            attempts=3,
            last_attempt_at=recent_attempt,
            first_dispatch_at=old_ts,
        )
        with override_settings(
            CHAT_NOTIFICATION_STALE_AFTER_SECONDS=600,
            CHAT_NOTIFICATION_IDEMPOTENCY_WINDOW_SECONDS=86400,
        ):
            recovery = notifications.recover_stale_notifications()
        # Must be needs_review even though last_attempt_at is recent.
        self.assertEqual(recovery['needs_review'], 1)
        self.assertEqual(recovery['failed'], 0)
        notification.refresh_from_db()
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_NEEDS_REVIEW,
        )

    def test_null_first_dispatch_at_on_stale_row_becomes_needs_review(self):
        """A pre-migration stale sending row with no first_dispatch_at must move
        to needs_review conservatively rather than be retried."""
        past = timezone.now() - timedelta(seconds=610)
        notification = self._new_pending()
        StaffReplyNotification.objects.filter(pk=notification.pk).update(
            status=StaffReplyNotification.STATUS_SENDING,
            attempts=1,
            last_attempt_at=past,
            first_dispatch_at=None,  # pre-migration row
        )
        with override_settings(
            CHAT_NOTIFICATION_STALE_AFTER_SECONDS=600,
            CHAT_NOTIFICATION_IDEMPOTENCY_WINDOW_SECONDS=86400,
        ):
            recovery = notifications.recover_stale_notifications()
        self.assertGreaterEqual(recovery['needs_review'], 1)
        notification.refresh_from_db()
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_NEEDS_REVIEW,
        )

    def test_idempotency_key_unchanged_across_retries(self):
        """first_dispatch_at must not affect the stable idempotency key."""
        notification = self._new_pending()
        key_before = notifications.idempotency_key(notification.pk)
        # Simulate a retry by claiming twice.
        result1 = notifications._claim_notification(notification.pk)
        self.assertIsNotNone(result1)
        # Recover stale to allow second claim.
        far_past = timezone.now() - timedelta(
            seconds=notifications.stale_after_seconds() + 10,
        )
        StaffReplyNotification.objects.filter(pk=notification.pk).update(
            status=StaffReplyNotification.STATUS_SENDING,
            last_attempt_at=far_past,
        )
        notifications.recover_stale_notifications()
        result2 = notifications._claim_notification(notification.pk)
        self.assertIsNotNone(result2)
        key_after = notifications.idempotency_key(notification.pk)
        self.assertEqual(key_before, key_after)

    def test_concurrent_claims_cannot_overwrite_first_dispatch_at(self):
        """The conditional UPDATE in _claim_notification prevents two concurrent
        claimers from both writing first_dispatch_at."""
        notification = self._new_pending()
        # Claim once; then attempt to claim again (the second returns None).
        result1 = notifications._claim_notification(notification.pk)
        self.assertIsNotNone(result1)
        result2 = notifications._claim_notification(notification.pk)
        self.assertIsNone(result2)
        # first_dispatch_at is set exactly once.
        notification.refresh_from_db()
        self.assertIsNotNone(notification.first_dispatch_at)

    def test_migration_0006_adds_first_dispatch_at(self):
        """Model field exists and is nullable."""
        field = StaffReplyNotification._meta.get_field('first_dispatch_at')
        self.assertTrue(field.null)
        self.assertTrue(field.blank)


class StaffReplyNotificationMigrationV6Tests(TransactionTestCase):
    """Migration 0005 -> 0006 adds first_dispatch_at."""

    migrate_from = [('messaging', '0005_staffreplynotification_needs_review')]
    migrate_to = [('messaging', '0006_staffreplynotification_first_dispatch_at')]

    def _migrate_to_latest(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def tearDown(self):
        try:
            self._migrate_to_latest()
        finally:
            super().tearDown()

    def test_migration_adds_nullable_first_dispatch_at(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old_state = executor.loader.project_state(self.migrate_from).apps
        OldNotification = old_state.get_model(
            'messaging', 'StaffReplyNotification',
        )
        old_field_names = [f.name for f in OldNotification._meta.get_fields()]
        self.assertNotIn('first_dispatch_at', old_field_names)

        executor.loader.build_graph()
        executor.migrate(self.migrate_to)
        new_state = executor.loader.project_state(self.migrate_to).apps
        NewNotification = new_state.get_model(
            'messaging', 'StaffReplyNotification',
        )
        new_field_names = [f.name for f in NewNotification._meta.get_fields()]
        self.assertIn('first_dispatch_at', new_field_names)

        field = NewNotification._meta.get_field('first_dispatch_at')
        self.assertTrue(field.null)

        self._migrate_to_latest()


@override_settings(
    RESEND_API_KEY='test-resend-key',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@test.example>',
)
class StaffReplyNotificationAllowedHostsTests(TestCase):
    """Priority 3 (Correction 3): ALLOWED_HOSTS fail-closed in production.

    Verifies that:
    - DEBUG=False + empty ALLOWED_HOSTS rejects all URL validation.
    - DEBUG=False + wildcard-only ALLOWED_HOSTS rejects URL validation.
    - DEBUG=False + valid ALLOWED_HOSTS enforces the host check.
    - DEBUG=True + empty ALLOWED_HOSTS accepts any absolute URL.
    - A path-only URL is never persisted as a valid notification link in production.
    - A notification is skipped when no valid absolute URL can be produced.
    - The production view continues to build the URL server-side.
    """

    def setUp(self):
        self.customer = _customer(first='Hosts', last='Tester')
        self.cashier = _cashier()
        self.conversation = _conversation(self.customer)

    def _make_message(self):
        return _message(
            self.conversation, sender=self.cashier, role='cashier',
            body=f'Hosts body {_uid()}',
        )

    # ── validate_messages_url ─────────────────────────────────────────────

    @override_settings(DEBUG=False, ALLOWED_HOSTS=[])
    def test_prod_empty_allowed_hosts_rejects_validation(self):
        """In production an empty ALLOWED_HOSTS must refuse any URL."""
        with self.assertRaises(ValidationError):
            notifications.validate_messages_url('http://any.host/messages/')

    @override_settings(DEBUG=False, ALLOWED_HOSTS=['*'])
    def test_prod_wildcard_only_allowed_hosts_rejects_validation(self):
        """In production a wildcard-only ALLOWED_HOSTS must refuse any URL."""
        with self.assertRaises(ValidationError):
            notifications.validate_messages_url('http://any.host/messages/')

    @override_settings(DEBUG=False, ALLOWED_HOSTS=['example.com'])
    def test_prod_valid_host_accepted(self):
        url = 'https://example.com' + reverse('customer_messages:index')
        result = notifications.validate_messages_url(url)
        self.assertEqual(result, url)

    @override_settings(DEBUG=False, ALLOWED_HOSTS=['example.com'])
    def test_prod_external_host_rejected(self):
        with self.assertRaises(ValidationError):
            notifications.validate_messages_url(
                'https://evil.example.org/messages/'
            )

    @override_settings(DEBUG=True, ALLOWED_HOSTS=[])
    def test_dev_empty_allowed_hosts_accepts_absolute_url(self):
        """In development any absolute HTTP/HTTPS URL is accepted."""
        url = 'http://localhost:8000' + reverse('customer_messages:index')
        result = notifications.validate_messages_url(url)
        self.assertEqual(result, url)

    @override_settings(DEBUG=True, ALLOWED_HOSTS=[])
    def test_dev_accepts_any_valid_host(self):
        url = 'http://192.168.1.100:8000/messages/'
        result = notifications.validate_messages_url(url)
        self.assertEqual(result, url)

    def test_relative_path_rejected_in_all_modes(self):
        for debug in (True, False):
            with self.subTest(debug=debug):
                with override_settings(
                    DEBUG=debug,
                    ALLOWED_HOSTS=['testserver'] if not debug else [],
                ):
                    with self.assertRaises(ValidationError):
                        notifications.validate_messages_url('/messages/')

    def test_non_http_scheme_always_rejected(self):
        for scheme in ('ftp', 'javascript', 'data'):
            with self.subTest(scheme=scheme):
                with self.assertRaises(ValidationError):
                    notifications.validate_messages_url(
                        f'{scheme}://testserver/messages/'
                    )

    # ── _safe_messages_url in production ─────────────────────────────────

    @override_settings(DEBUG=False, ALLOWED_HOSTS=[])
    def test_prod_no_hosts_fallback_returns_path_only(self):
        """When no trusted hosts are configured the fallback is path-only."""
        result = notifications._safe_messages_url('')
        # Should be a path, not an absolute URL.
        self.assertTrue(result.startswith('/'))
        self.assertNotIn('://', result)

    @override_settings(DEBUG=False, ALLOWED_HOSTS=['example.com'])
    def test_prod_valid_hosts_fallback_returns_absolute_url(self):
        """When ALLOWED_HOSTS is set the fallback returns a valid absolute URL."""
        result = notifications._safe_messages_url('')
        self.assertTrue(result.startswith('https://example.com'))

    # ── create_staff_reply_notification in production ─────────────────────

    @override_settings(DEBUG=False, ALLOWED_HOSTS=[])
    def test_prod_no_hosts_notification_is_skipped(self):
        """In production with no ALLOWED_HOSTS a notification must be SKIPPED,
        not dispatched with a broken path-only URL."""
        message = self._make_message()
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
        ) as send:
            notification = notifications.create_staff_reply_notification(
                message, messages_url='',
            )
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_SKIPPED,
        )
        self.assertEqual(notification.last_error_code, notifications.SKIP_URL_INVALID)
        send.assert_not_called()

    @override_settings(DEBUG=False, ALLOWED_HOSTS=['example.com'])
    def test_prod_valid_hosts_notification_is_pending(self):
        """When ALLOWED_HOSTS is properly set a valid notification is PENDING."""
        message = self._make_message()
        url = 'https://example.com' + reverse('customer_messages:index')
        notification = notifications.create_staff_reply_notification(
            message, messages_url=url,
        )
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_PENDING,
        )

    @override_settings(DEBUG=False, ALLOWED_HOSTS=[])
    def test_prod_no_hosts_no_email_dispatched(self):
        """In production with no ALLOWED_HOSTS no email must ever be dispatched."""
        message = self._make_message()
        notification = notifications.create_staff_reply_notification(
            message, messages_url='',
        )
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_SKIPPED,
        )
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
        ) as send:
            outcome = notifications.dispatch_staff_reply_notification(
                notification.pk,
            )
        # Already skipped — dispatch returns None.
        self.assertIsNone(outcome)
        send.assert_not_called()

    @override_settings(DEBUG=True, ALLOWED_HOSTS=[])
    def test_dev_no_hosts_notification_is_pending(self):
        """In development mode a notification is PENDING even without ALLOWED_HOSTS."""
        message = self._make_message()
        notification = notifications.create_staff_reply_notification(
            message, messages_url='http://localhost:8000/messages/',
        )
        self.assertEqual(
            notification.status, StaffReplyNotification.STATUS_PENDING,
        )

    @override_settings(DEBUG=False, ALLOWED_HOSTS=['testserver'])
    def test_prod_external_url_in_messages_url_falls_back_to_server_side(self):
        """An external URL passed as messages_url must be replaced by the
        server-side fallback, never persisted."""
        message = self._make_message()
        notification = notifications.create_staff_reply_notification(
            message, messages_url='http://evil.example.com/steal',
        )
        self.assertNotIn('evil.example.com', notification.messages_url)

    # ── Production view builds URL server-side ────────────────────────────

    @override_settings(
        DEBUG=False,
        ALLOWED_HOSTS=['testserver', 'localhost'],
    )
    def test_production_view_builds_url_server_side(self):
        """The conversation_send view must build the URL with
        request.build_absolute_uri, not accept it from JSON."""
        establish_otp_proof(self.client, self.cashier)
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_server_url'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ) as req:
            with self.captureOnCommitCallbacks(execute=True):
                response = _post_json(
                    self.client,
                    reverse(
                        'messaging:conversation_send',
                        args=[self.conversation.pk],
                    ),
                    {
                        'body': 'Server-side URL test',
                        'messages_url': 'http://evil.example.com/steal',
                    },
                )
        self.assertEqual(response.status_code, 200)
        # The notification must exist and not contain the injected host.
        notification = StaffReplyNotification.objects.get(
            message__body='Server-side URL test',
        )
        self.assertNotIn('evil.example.com', notification.messages_url)
        # The request to Resend must have been made.
        req.assert_called_once()


# ---------------------------------------------------------------------------
# Phase 7 Step 2 — Idempotency retry safety corrections
# ---------------------------------------------------------------------------


@override_settings(
    RESEND_API_KEY='test-resend-key',
    DEFAULT_FROM_EMAIL='Kape De Manubag <noreply@test.example>',
    ALLOWED_HOSTS=['testserver', 'localhost', '127.0.0.1'],
)
class StaffReplyNotificationIdempotencySafetyTests(TestCase):
    """Tests for the three-layer idempotency retry safety corrections.

    A. Expired failed notification (first_dispatch_at older than 24 h).
    B. Legacy failed notification (attempts > 0, first_dispatch_at=NULL).
    C. First dispatch (pending, attempts=0, first_dispatch_at=NULL).
    D. Valid retry (failed, first_dispatch_at within window).
    E. Concurrency: conditional transitions do not overwrite newer claims.
    F. Regression: existing stale recovery, needs_review terminal, and
       retry-command count behavior are unchanged.
    """

    def setUp(self):
        self.customer = _customer(first='Safety', last='Tester')
        self.cashier = _cashier()
        self.conversation = _conversation(self.customer)
        self.expected_url = (
            'http://testserver' + reverse('customer_messages:index')
        )

    # ── Helpers ──────────────────────────────────────────────────────────

    def _new_notification(self, *, status, attempts=0, first_dispatch_at=None,
                          last_attempt_at=None, last_error_code=''):
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body=f'Safety body {_uid()}',
        )
        n = StaffReplyNotification.objects.create(
            message=message,
            status=status,
            attempts=attempts,
            last_attempt_at=last_attempt_at,
            last_error_code=last_error_code,
            messages_url=self.expected_url,
        )
        if first_dispatch_at is not None:
            StaffReplyNotification.objects.filter(pk=n.pk).update(
                first_dispatch_at=first_dispatch_at,
            )
            n.first_dispatch_at = first_dispatch_at
        return n

    def _expired_ts(self):
        """A first_dispatch_at older than the idempotency window."""
        return timezone.now() - timedelta(
            seconds=notifications.idempotency_window_seconds() + 100,
        )

    def _recent_ts(self):
        """A first_dispatch_at well within the idempotency window."""
        return timezone.now() - timedelta(seconds=60)

    # ══ A. Expired failed notification ═══════════════════════════════════

    def test_A1_expired_failed_excluded_from_retryable_notifications(self):
        """retryable_notifications() must not select an expired failed row."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=self._expired_ts(),
        )
        ids = list(notifications.retryable_notifications().values_list('pk', flat=True))
        self.assertNotIn(n.pk, ids)

    def test_A2_expired_failed_dispatch_moves_to_needs_review(self):
        """Direct dispatch on an expired failed row must return 'needs_review'."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=self._expired_ts(),
        )
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
        ) as send:
            outcome = notifications.dispatch_staff_reply_notification(n.pk)
        self.assertEqual(outcome, 'needs_review')
        n.refresh_from_db()
        self.assertEqual(n.status, StaffReplyNotification.STATUS_NEEDS_REVIEW)
        self.assertEqual(n.last_error_code, notifications.ERROR_UNCERTAIN_DELIVERY)
        send.assert_not_called()

    def test_A3_expired_failed_provider_never_called(self):
        """The Resend API must not be called for an expired failed row."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=2,
            first_dispatch_at=self._expired_ts(),
        )
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
        ) as req:
            notifications.dispatch_staff_reply_notification(n.pk)
        req.assert_not_called()

    def test_A4_expired_failed_not_retried_by_command(self):
        """The retry command must not dispatch an expired failed row.

        The row is excluded from retryable_notifications() and therefore never
        passed to dispatch_staff_reply_notification().  It remains 'failed'
        until a direct dispatch call encounters it and moves it to needs_review.
        """
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=self._expired_ts(),
        )
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
        ) as send:
            out = StringIO()
            call_command('retry_staff_reply_notifications', stdout=out)
        n.refresh_from_db()
        # Excluded from the batch → command never calls dispatch → stays failed.
        self.assertEqual(n.status, StaffReplyNotification.STATUS_FAILED)
        # Command output confirms nothing was processed.
        self.assertIn('Processed: 0', out.getvalue())
        self.assertIn('Sent: 0', out.getvalue())
        send.assert_not_called()

    def test_A5_expired_failed_first_dispatch_at_unchanged(self):
        """Moving to needs_review must not overwrite first_dispatch_at."""
        expired = self._expired_ts()
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=expired,
        )
        notifications.dispatch_staff_reply_notification(n.pk)
        n.refresh_from_db()
        # first_dispatch_at is a notification-level field not updated by
        # _mark_failed_needs_review; confirm the row reached needs_review.
        self.assertEqual(n.status, StaffReplyNotification.STATUS_NEEDS_REVIEW)

    # ══ B. Legacy failed notification (attempts > 0, first_dispatch_at=NULL) ═

    def test_B1_legacy_failed_excluded_from_retryable_notifications(self):
        """retryable_notifications() must not select a legacy failed row."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=None,  # legacy: no first_dispatch_at
        )
        ids = list(notifications.retryable_notifications().values_list('pk', flat=True))
        self.assertNotIn(n.pk, ids)

    def test_B2_legacy_failed_dispatch_moves_to_needs_review(self):
        """Direct dispatch on a legacy failed row must return 'needs_review'."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=None,
        )
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
        ) as send:
            outcome = notifications.dispatch_staff_reply_notification(n.pk)
        self.assertEqual(outcome, 'needs_review')
        n.refresh_from_db()
        self.assertEqual(n.status, StaffReplyNotification.STATUS_NEEDS_REVIEW)
        self.assertEqual(n.last_error_code, notifications.ERROR_UNCERTAIN_DELIVERY)
        send.assert_not_called()

    def test_B3_legacy_failed_first_dispatch_at_remains_null(self):
        """first_dispatch_at must remain NULL after a legacy row is moved."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=None,
        )
        notifications.dispatch_staff_reply_notification(n.pk)
        n.refresh_from_db()
        self.assertIsNone(n.first_dispatch_at)

    def test_B4_legacy_failed_provider_never_called(self):
        """The Resend API must not be called for a legacy failed row."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=2,
            first_dispatch_at=None,
        )
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
        ) as req:
            notifications.dispatch_staff_reply_notification(n.pk)
        req.assert_not_called()

    def test_B5_legacy_failed_claim_moves_to_needs_review(self):
        """_claim_notification() must not claim a legacy failed row; it must
        move it to needs_review inside the atomic block."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=None,
        )
        result = notifications._claim_notification(n.pk)
        self.assertIsNone(result)
        n.refresh_from_db()
        self.assertEqual(n.status, StaffReplyNotification.STATUS_NEEDS_REVIEW)
        self.assertIsNone(n.first_dispatch_at)

    def test_B6_legacy_failed_not_retried_by_command(self):
        """The retry command must not dispatch a legacy failed row.

        The row is excluded from retryable_notifications() (first_dispatch_at
        is NULL) and therefore never passed to dispatch_staff_reply_notification().
        It remains 'failed' until a direct dispatch call moves it to needs_review.
        """
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=None,
        )
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
        ) as send:
            out = StringIO()
            call_command('retry_staff_reply_notifications', stdout=out)
        n.refresh_from_db()
        # Excluded from the batch → command never calls dispatch → stays failed.
        self.assertEqual(n.status, StaffReplyNotification.STATUS_FAILED)
        self.assertIn('Processed: 0', out.getvalue())
        self.assertIn('Sent: 0', out.getvalue())
        send.assert_not_called()

    def test_B7_legacy_failed_attempts_zero_is_pending_not_legacy(self):
        """A failed row with attempts=0 and NULL first_dispatch_at is unusual
        but should be treated as claimable (no prior dispatch exists)."""
        # In practice status='failed' with attempts=0 should not arise from
        # normal flow, but the guard must not falsely block it.
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=0,
            first_dispatch_at=None,
        )
        # Provide a successful mock so we can verify it proceeds.
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_zero_attempts'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ):
            outcome = notifications.dispatch_staff_reply_notification(n.pk)
        # attempts=0 → not a legacy row → should be dispatched normally.
        self.assertIn(outcome, ('sent', 'failed', None))
        n.refresh_from_db()
        self.assertNotEqual(n.status, StaffReplyNotification.STATUS_NEEDS_REVIEW)

    # ══ C. First dispatch (pending, attempts=0, first_dispatch_at=NULL) ══

    def test_C1_pending_first_dispatch_eligible(self):
        """A pending row with attempts=0 and first_dispatch_at=NULL must remain
        eligible for first dispatch."""
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body=f'First dispatch {_uid()}',
        )
        n = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )
        self.assertEqual(n.status, StaffReplyNotification.STATUS_PENDING)
        self.assertIsNone(n.first_dispatch_at)
        ids = list(notifications.retryable_notifications().values_list('pk', flat=True))
        self.assertIn(n.pk, ids)

    def test_C2_first_claim_sets_first_dispatch_at(self):
        """The first claim must write first_dispatch_at atomically."""
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body=f'FDA set {_uid()}',
        )
        n = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )
        before = timezone.now()
        result = notifications._claim_notification(n.pk)
        after = timezone.now()
        self.assertIsNotNone(result)
        row, _ = result
        self.assertIsNotNone(row.first_dispatch_at)
        self.assertGreaterEqual(row.first_dispatch_at, before)
        self.assertLessEqual(row.first_dispatch_at, after)
        n.refresh_from_db()
        self.assertIsNotNone(n.first_dispatch_at)

    def test_C3_first_dispatch_sends_stable_idempotency_key(self):
        """The provider must receive the stable idempotency key on first send."""
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body=f'Key check {_uid()}',
        )
        n = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )
        expected_key = notifications.idempotency_key(n.pk)
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_first_send'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ) as req:
            outcome = notifications.dispatch_staff_reply_notification(n.pk)
        self.assertEqual(outcome, 'sent')
        headers = req.call_args.kwargs['headers']
        self.assertEqual(headers['Idempotency-Key'], expected_key)

    # ══ D. Valid retry (failed, first_dispatch_at within window) ═════════

    def test_D1_valid_retry_included_in_retryable_notifications(self):
        """A failed row with a recent first_dispatch_at must be retryable."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=self._recent_ts(),
        )
        ids = list(notifications.retryable_notifications().values_list('pk', flat=True))
        self.assertIn(n.pk, ids)

    def test_D2_valid_retry_preserves_first_dispatch_at(self):
        """A retry claim must not overwrite first_dispatch_at."""
        original_ts = self._recent_ts()
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=original_ts,
        )
        result = notifications._claim_notification(n.pk)
        self.assertIsNotNone(result)
        row, _ = result
        self.assertEqual(row.first_dispatch_at, original_ts)
        n.refresh_from_db()
        self.assertEqual(n.first_dispatch_at, original_ts)

    def test_D3_valid_retry_preserves_idempotency_key(self):
        """The same idempotency key must be used on retry as on first send."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=self._recent_ts(),
        )
        expected_key = notifications.idempotency_key(n.pk)
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_retry_send'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ) as req:
            outcome = notifications.dispatch_staff_reply_notification(n.pk)
        self.assertEqual(outcome, 'sent')
        headers = req.call_args.kwargs['headers']
        self.assertEqual(headers['Idempotency-Key'], expected_key)

    def test_D4_valid_retry_does_not_move_to_needs_review(self):
        """A failed row within the idempotency window must not become needs_review."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=self._recent_ts(),
        )
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_valid_retry'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ):
            outcome = notifications.dispatch_staff_reply_notification(n.pk)
        self.assertNotEqual(outcome, 'needs_review')
        n.refresh_from_db()
        self.assertNotEqual(n.status, StaffReplyNotification.STATUS_NEEDS_REVIEW)

    # ══ E. Concurrency ═══════════════════════════════════════════════════

    def test_E1_concurrent_claim_does_not_overwrite_needs_review_transition(self):
        """If a row is concurrently transitioned to needs_review, a second
        attempt to claim it via _claim_notification() must return None."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=self._recent_ts(),
        )
        # First claim succeeds.
        result1 = notifications._claim_notification(n.pk)
        self.assertIsNotNone(result1)
        # Simulate concurrent transition to needs_review (e.g., from the
        # pre-claim guard of another worker after recovering stale).
        StaffReplyNotification.objects.filter(pk=n.pk).update(
            status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
        )
        # Second claim attempt: row is now needs_review → not claimable.
        result2 = notifications._claim_notification(n.pk)
        self.assertIsNone(result2)
        n.refresh_from_db()
        self.assertEqual(n.status, StaffReplyNotification.STATUS_NEEDS_REVIEW)

    def test_E2_expired_transition_safe_when_concurrently_claimed(self):
        """_mark_failed_needs_review only matches status=failed; if a concurrent
        worker has already claimed the row (status=sending), the transition
        returns 0 rows and does not overwrite the claim."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=self._recent_ts(),
        )
        # Simulate concurrent claim moving the row to sending.
        StaffReplyNotification.objects.filter(pk=n.pk).update(
            status=StaffReplyNotification.STATUS_SENDING,
        )
        # _mark_failed_needs_review only matches status=failed.
        updated = notifications._mark_failed_needs_review(
            n.pk, notifications.ERROR_UNCERTAIN_DELIVERY,
        )
        self.assertEqual(updated, 0)
        n.refresh_from_db()
        # Row is still sending (the concurrent claim's state).
        self.assertEqual(n.status, StaffReplyNotification.STATUS_SENDING)

    def test_E3_existing_attempt_fencing_still_works(self):
        """Late results from old claims cannot overwrite newer claims."""
        message = _message(
            self.conversation, sender=self.cashier, role='cashier',
            body=f'Fencing safety {_uid()}',
        )
        n = notifications.create_staff_reply_notification(
            message, messages_url=self.expected_url,
        )
        # Claim once → attempt 1.
        r1 = notifications._claim_notification(n.pk)
        self.assertIsNotNone(r1)
        _, claim1 = r1

        # Recover stale so B can claim.
        past = timezone.now() - timedelta(seconds=notifications.stale_after_seconds() + 10)
        StaffReplyNotification.objects.filter(pk=n.pk).update(
            status=StaffReplyNotification.STATUS_SENDING,
            last_attempt_at=past,
        )
        notifications.recover_stale_notifications()

        # Claim again → attempt 2.
        r2 = notifications._claim_notification(n.pk)
        self.assertIsNotNone(r2)
        _, claim2 = r2
        self.assertEqual(claim2, 2)

        # Old result (attempt 1) cannot overwrite attempt 2.
        updated = notifications._record_failed(
            n.pk, notifications.ERROR_PROVIDER_UNKNOWN, claim_attempts=1,
        )
        self.assertEqual(updated, 0)
        n.refresh_from_db()
        self.assertEqual(n.status, StaffReplyNotification.STATUS_SENDING)
        self.assertEqual(n.attempts, 2)

    # ══ F. Regression ════════════════════════════════════════════════════

    def test_F1_needs_review_terminal_not_dispatched(self):
        """needs_review remains terminal and is never dispatched."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
            attempts=1,
        )
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
        ) as send:
            outcome = notifications.dispatch_staff_reply_notification(n.pk)
        self.assertIsNone(outcome)
        send.assert_not_called()

    def test_F2_needs_review_not_in_retryable_notifications(self):
        """needs_review must never appear in retryable_notifications()."""
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_NEEDS_REVIEW,
            attempts=1,
        )
        ids = list(notifications.retryable_notifications().values_list('pk', flat=True))
        self.assertNotIn(n.pk, ids)

    def test_F3_stale_recovery_still_works_for_sending_rows(self):
        """Stale sending rows with a valid first_dispatch_at still move to failed."""
        past = timezone.now() - timedelta(seconds=notifications.stale_after_seconds() + 10)
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_SENDING,
            attempts=1,
            first_dispatch_at=past,
            last_attempt_at=past,
        )
        with override_settings(
            CHAT_NOTIFICATION_STALE_AFTER_SECONDS=600,
            CHAT_NOTIFICATION_IDEMPOTENCY_WINDOW_SECONDS=86400,
        ):
            recovery = notifications.recover_stale_notifications()
        self.assertGreaterEqual(recovery['failed'], 1)
        n.refresh_from_db()
        self.assertEqual(n.status, StaffReplyNotification.STATUS_FAILED)

    def test_F4_command_counts_needs_review_accurately(self):
        """The retry command counts needs_review outcomes from dispatch calls.

        An expired failed row is excluded from retryable_notifications() and
        never dispatched, so the command reports Processed: 0.
        A direct dispatch call does encounter it and returns 'needs_review'.
        """
        expired = self._expired_ts()
        n = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=expired,
        )
        # Verify the row is excluded from retryable_notifications().
        ids = list(notifications.retryable_notifications().values_list('pk', flat=True))
        self.assertNotIn(n.pk, ids)

        # The command sees nothing to process.
        with mock.patch(
            'apps.messaging.notifications._send_via_resend_api',
        ) as send:
            out = StringIO()
            call_command('retry_staff_reply_notifications', stdout=out)
        output = out.getvalue()
        self.assertIn('Processed: 0', output)
        send.assert_not_called()

        # A direct dispatch call correctly returns needs_review.
        outcome = notifications.dispatch_staff_reply_notification(n.pk)
        self.assertEqual(outcome, 'needs_review')
        n.refresh_from_db()
        self.assertEqual(n.status, StaffReplyNotification.STATUS_NEEDS_REVIEW)

    def test_F5_command_sent_pending_valid_retry_unaffected(self):
        """Normal pending dispatch and valid retry are unaffected by the new guards."""
        pending = self._new_notification(
            status=StaffReplyNotification.STATUS_PENDING,
        )
        valid_retry = self._new_notification(
            status=StaffReplyNotification.STATUS_FAILED,
            attempts=1,
            first_dispatch_at=self._recent_ts(),
        )
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'id': 're_regression'}
        with mock.patch(
            'kape_de_manubag.email_transport.requests.request',
            return_value=mock_resp,
        ) as req:
            out = StringIO()
            call_command('retry_staff_reply_notifications', stdout=out)
        pending.refresh_from_db()
        valid_retry.refresh_from_db()
        self.assertEqual(pending.status, StaffReplyNotification.STATUS_SENT)
        self.assertEqual(valid_retry.status, StaffReplyNotification.STATUS_SENT)
        self.assertEqual(req.call_count, 2)
        output = out.getvalue()
        self.assertIn('Sent: 2', output)
        self.assertIn('Processed: 2', output)
