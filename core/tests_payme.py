import base64
import json
import threading
import time
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import skipUnless
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import payme
from .models import PaymeOrder, PlayPurchase

User = get_user_model()
CONF = dict(PAYME_MERCHANT_ID='m' * 24, PAYME_KEY='secret#&?', PAYME_LIVE=True, PAYME_ACCOUNT_FIELD='order_id',
            PAYME_API_URL='https://checkout.paycom.uz/api', PAYME_SITE_URL='https://study-ai.uz',
            PAYME_FISCAL_CODE='', PAYME_FISCAL_PACKAGE_CODE='', PAYME_STAFF_PRICE=0)


class FakePayme:
    """Stands in for requests.post and behaves like Payme: a receipt can be charged only once."""

    def __init__(self):
        self.receipts, self.calls, self.charged, self.lock = {}, [], 0, threading.Lock()
        self.on_pay = None     # 'decline', 'timeout_charged', 'timeout', 'slow'
        self.down = set()      # methods that get no answer

    def __call__(self, url, json, headers, timeout, allow_redirects):
        method, p = json['method'], json['params']
        with self.lock:
            self.calls.append((method, p, headers))
        if method in self.down:
            raise requests.ConnectTimeout()
        return self.answer(getattr(self, method.replace('.', '_'))(p))

    @staticmethod
    def answer(body):
        r = requests.Response()
        r.status_code, r._content = 200, json.dumps({'jsonrpc': '2.0', 'id': 1, **body}).encode()
        return r

    def receipts_create(self, p):
        with self.lock:
            rid = f'r{len(self.receipts) + 1}'
            self.receipts[rid] = {'_id': rid, 'state': 0, 'amount': p['amount'], 'account': p['account']}
        return {'result': {'receipt': self.receipts[rid]}}

    def receipts_pay(self, p):
        r = self.receipts[p['id']]
        if self.on_pay == 'slow':
            time.sleep(0.3)
        with self.lock:
            if r['state'] != 0:
                return {'error': {'code': -31602, 'message': 'Чек не найден или оплачен'}}
            if self.on_pay == 'decline':
                return {'error': {'code': -31630, 'message': 'Недостаточно средств'}}
            if self.on_pay == 'timeout':
                raise requests.ReadTimeout()
            r['state'] = 4
            self.charged += 1
            if self.on_pay == 'timeout_charged':
                raise requests.ReadTimeout()
        return {'result': {'receipt': r}}

    def receipts_check(self, p):
        return {'result': {'state': self.receipts[p['id']]['state']}}

    def count(self, method):
        return sum(c[0] == method for c in self.calls)


class PaymeMixin:
    def setUp(self):
        cache.clear()
        self.payme = FakePayme()
        patcher = patch('core.payme.requests.post', self.payme)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user = User.objects.create_user('buyer', password='x')
        self.client.force_login(self.user)

    def create(self, product='energy_50', client=None):
        return (client or self.client).post(reverse('payme_create'), {'product_id': product, 'price': 1, 'amount': 1}, secure=True)

    def order(self, product='energy_50'):
        r = self.create(product)
        self.assertEqual(r.status_code, 200, r.content)
        return PaymeOrder.objects.get(pk=r.json()['url'].rstrip('/').rsplit('/', 1)[1])

    def pay(self, order, token='tok', client=None):
        return (client or self.client).post(reverse('payme_pay', args=[order.pk]), {'token': token}, secure=True)

    def status(self, order):
        cache.delete(f'payme_sync_{order.pk}')
        return self.client.get(reverse('payme_status', args=[order.pk]), secure=True).json()['status']

    def buy(self, product):
        o = self.order(product)
        self.assertEqual(self.pay(o).json(), {'status': 'paid'})
        return o

    def energy(self):
        self.user.refresh_from_db()
        return self.user.energy


@override_settings(**CONF)
class PaymePaymentTests(PaymeMixin, TestCase):
    def test_success(self):
        o = self.buy('energy_180')
        self.assertEqual(self.energy(), Decimal('210'))
        methods = [c[0] for c in self.payme.calls]
        self.assertEqual(methods, ['receipts.create', 'receipts.pay'])
        _, params, headers = self.payme.calls[0]
        self.assertEqual((params['amount'], params['account']), (3_100_000, {'order_id': str(o.pk)}))
        self.assertNotIn('detail', params)
        self.assertEqual(headers['X-Auth'], 'm' * 24 + ':secret#&?')
        self.assertEqual(self.pay(o).json(), {'status': 'paid'})  # repeated click
        self.assertEqual((self.payme.charged, self.energy()), (1, Decimal('210')))

    def test_decline_then_retry_uses_the_same_receipt(self):
        o = self.order()
        self.payme.on_pay = 'decline'
        with self.assertLogs('core.payme', 'WARNING'):
            data = self.pay(o).json()
        self.assertEqual(data['status'], 'pending')
        self.assertIn('Недостаточно средств', data['error'])
        self.assertEqual(self.energy(), Decimal('30'))
        self.payme.on_pay = None
        self.assertEqual(self.pay(o).json(), {'status': 'paid'})
        self.assertEqual((len(self.payme.receipts), self.payme.charged, self.energy()), (1, 1, Decimal('80')))

    def test_payme_cancels_receipt_after_decline(self):
        o = self.order()
        self.payme.on_pay = 'decline'
        with self.assertLogs('core.payme', 'WARNING'):
            self.pay(o)
        self.payme.receipts['r1']['state'] = 50
        self.payme.on_pay = None
        with self.assertLogs('core.payme', 'WARNING'):
            self.assertEqual(self.pay(o).json(), {'status': 'paid'})  # the very next attempt works
        o.refresh_from_db()
        self.assertEqual((o.receipt_id, self.payme.charged, self.energy()), ('r2', 1, Decimal('80')))
        self.assertEqual(payme.settle(o.pk, 'r1', 50).status, 'paid')  # late news about the dead receipt
        self.assertEqual(self.energy(), Decimal('80'))

    def test_cancelled_during_the_attempt(self):
        o = self.order()

        def decline(p):
            self.payme.receipts[p['id']]['state'] = 50
            return {'error': {'code': -31222, 'message': 'Неправильные фискальные данные'}}
        with patch.object(self.payme, 'receipts_pay', decline), self.assertLogs('core.payme', 'WARNING'):
            data = self.pay(o).json()
        self.assertEqual(data['status'], 'pending')
        self.assertIn('фискальные', data['error'])
        self.assertEqual(self.pay(o).json(), {'status': 'paid'})

    def test_retry_finds_the_earlier_payment(self):
        o = self.order()
        self.payme.on_pay = 'timeout'
        with self.assertLogs('core.payme', 'WARNING'):
            self.pay(o)
        PaymeOrder.objects.update(processing_at=timezone.now() - timedelta(minutes=4))
        self.assertEqual(self.status(o), 'pending')
        self.payme.receipts['r1']['state'] = 4
        self.assertEqual(self.pay(o).json(), {'status': 'paid'})
        self.assertEqual((self.payme.count('receipts.pay'), self.energy()), (1, Decimal('80')))

    def test_answer_lost_after_charge(self):
        o = self.order()
        self.payme.on_pay = 'timeout_charged'
        with self.assertLogs('core.payme', 'WARNING'):
            self.assertEqual(self.pay(o).json(), {'status': 'paid'})
        self.assertEqual((self.payme.charged, self.energy()), (1, Decimal('80')))

    def test_everything_down_after_charge(self):
        o = self.order()
        self.payme.on_pay, self.payme.down = 'timeout_charged', {'receipts.check'}
        with self.assertLogs('core.payme', 'WARNING'):
            self.assertEqual(self.pay(o).json(), {'status': 'processing'})
        self.assertEqual(self.pay(o).json(), {'status': 'processing'})  # no second attempt while unknown
        self.assertEqual(self.order().pk, o.pk)                         # and no second order either
        self.assertEqual(self.status(o), 'processing')
        self.assertEqual(self.payme.count('receipts.pay'), 1)
        self.payme.down = set()
        self.assertEqual(self.status(o), 'paid')
        self.assertEqual((self.payme.charged, self.energy()), (1, Decimal('80')))

    def test_unknown_outcome_is_not_reopened_early(self):
        o = self.order()
        self.payme.on_pay = 'timeout'
        with self.assertLogs('core.payme', 'WARNING'):
            self.assertEqual(self.pay(o).json(), {'status': 'processing'})
        self.assertEqual(self.status(o), 'processing')
        PaymeOrder.objects.update(processing_at=timezone.now() - timedelta(minutes=4))
        self.assertEqual(self.status(o), 'pending')

    def test_receipt_not_created(self):
        o = self.order()
        self.payme.down = {'receipts.create'}
        with self.assertLogs('core.payme', 'ERROR'):
            data = self.pay(o).json()
        self.assertEqual(data['status'], 'pending')
        self.assertTrue(data['error'])
        self.assertEqual(self.payme.count('receipts.pay'), 0)

    def test_reconcile(self):
        o = self.order()
        self.payme.on_pay, self.payme.down = 'timeout_charged', {'receipts.check'}
        with self.assertLogs('core.payme', 'WARNING'):
            self.pay(o)
        self.payme.down = set()
        out = StringIO()
        call_command('payme_reconcile', stdout=out)
        self.assertEqual(self.energy(), Decimal('30'))  # the request may still be running
        PaymeOrder.objects.update(processing_at=timezone.now() - timedelta(minutes=2))
        call_command('payme_reconcile', stdout=out)
        call_command('payme_reconcile', '--refunds', stdout=out)
        self.assertEqual(self.energy(), Decimal('80'))
        self.assertIn(f'order {o.pk}: processing -> paid', out.getvalue())
        self.payme.receipts['r1']['state'] = 50  # refunded in the Payme cabinet
        call_command('payme_reconcile', stdout=out)
        self.assertEqual(self.energy(), Decimal('80'))
        for _ in range(2):
            call_command('payme_reconcile', '--refunds', stdout=out)
        o.refresh_from_db()
        self.assertEqual((o.status, self.energy()), ('refunded', Decimal('30')))

    def test_payment_landing_after_giving_up(self):
        o = self.order()
        self.payme.on_pay = 'timeout'
        with self.assertLogs('core.payme', 'WARNING'):
            self.pay(o)
        PaymeOrder.objects.update(processing_at=timezone.now() - timedelta(minutes=4))
        self.assertEqual(self.status(o), 'pending')
        self.payme.receipts['r1']['state'] = 4
        call_command('payme_reconcile', stdout=StringIO())
        self.assertEqual(self.energy(), Decimal('80'))

    def test_deleted_account(self):
        o = self.buy('energy_50')
        self.user.delete()
        o.refresh_from_db()
        self.assertEqual((o.status, o.user), ('paid', None))
        o2 = PaymeOrder.objects.create(user=None, product_id='energy_50', amount=1, status='processing', receipt_id='z')
        with self.assertLogs('core.payme', 'ERROR'):
            self.assertEqual(payme.settle(o2.pk, 'z', 4).status, 'paid')

    def test_garbage_answers(self):
        for body in (b'<html>', b'[]', b'{}', b'{"result":1}', b'null'):
            r = requests.Response()
            r.status_code, r._content = 502, body
            with patch('core.payme.requests.post', return_value=r), self.assertRaises(payme.PaymeUnavailable):
                payme.call('receipts.check', {})

    @override_settings(PAYME_FISCAL_CODE='123', PAYME_FISCAL_PACKAGE_CODE='456', PAYME_FISCAL_VAT=12)
    def test_fiscal(self):
        self.buy('energy_50')
        item = self.payme.calls[0][1]['detail']['items'][0]
        self.assertEqual((item['price'], item['code'], item['package_code'], item['vat_percent']), (1_250_000, '123', '456', 12))

    def test_secrets_are_not_logged_or_stored(self):
        o = self.order()
        self.payme.on_pay = 'decline'
        with self.assertLogs('core.payme') as logs:
            self.pay(o, token='very-secret-token')
        self.assertNotIn('very-secret-token', str(logs.output))
        self.assertNotIn('secret#&?', str(logs.output))
        self.assertNotIn('very-secret-token', str(PaymeOrder.objects.values()))


@override_settings(**CONF)
class PaymeSubscriptionTests(PaymeMixin, TestCase):
    def days_left(self):
        self.user.refresh_from_db()
        return round((self.user.subscription_expires_at - timezone.now()).total_seconds() / 86400)

    def refund(self, order):
        order.refresh_from_db()
        payme.settle(order.pk, order.receipt_id, 50)

    def test_buy_extend_upgrade_refund(self):
        a = self.buy('pro_monthly')
        self.assertEqual((self.days_left(), self.user.subscription_type, self.user.energy), (31, 'pro', Decimal('180')))
        b = self.buy('pro_annual')
        self.assertEqual((self.days_left(), self.user.is_annual), (397, True))
        self.refund(b)
        self.assertEqual((self.days_left(), self.user.subscription_type), (31, 'pro'))
        stale = self.order('pro_monthly')
        c = self.buy('ultra_monthly')
        self.assertEqual((self.days_left(), self.user.subscription_type), (31, 'ultra'))
        self.assertEqual(self.pay(stale).status_code, 409)
        self.assertEqual(self.create('pro_monthly').status_code, 409)
        self.refund(a)  # refunding the old PRO leaves ULTRA alone
        self.assertEqual((self.days_left(), self.user.subscription_type), (31, 'ultra'))
        self.refund(c)
        self.user.refresh_from_db()
        self.assertEqual((self.user.subscription_type, self.user.subscription_expires_at), ('free', None))

    def test_paid_lower_plan_never_downgrades(self):
        o = self.order('pro_monthly')
        self.buy('ultra_monthly')
        with self.assertLogs('core.payme', 'ERROR'):
            payme.settle(o.pk, None, 4)
        self.assertEqual((self.days_left(), self.user.subscription_type), (31, 'ultra'))

    def test_google_play_subscriber_is_not_charged_twice(self):
        User.objects.filter(pk=self.user.pk).update(
            subscription_type='pro', play_purchase_token='gp', subscription_expires_at=timezone.now() + timedelta(days=9))
        self.assertEqual(self.create('ultra_monthly').status_code, 409)
        self.assertEqual(self.create('energy_50').status_code, 200)

    def test_expires_on_web(self):
        self.buy('pro_monthly')
        self.client.get('/store/', secure=True)
        self.user.refresh_from_db()
        self.assertEqual(self.user.subscription_type, 'pro')
        User.objects.filter(pk=self.user.pk).update(subscription_expires_at=timezone.now() - timedelta(seconds=1))
        self.client.get('/store/', secure=True)
        self.user.refresh_from_db()
        self.assertEqual(self.user.subscription_type, 'free')

    def test_late_google_notice_does_not_end_payme_plan(self):
        PlayPurchase.objects.create(user=self.user, product_id='studyai_pro_monthly', purchase_token='old', purchase_type='subscription')
        self.buy('pro_monthly')
        data = base64.b64encode(json.dumps({'subscriptionNotification': {
            'purchaseToken': 'old', 'subscriptionId': 'studyai_pro_monthly', 'notificationType': 13}}).encode()).decode()
        with patch.dict('os.environ', {'GOOGLE_PLAY_RTDN_SECRET': ''}):
            self.client.post(reverse('api_google_play_rtdn'), json.dumps({'message': {'data': data}}),
                             content_type='application/json', secure=True)
        self.user.refresh_from_db()
        self.assertEqual(self.user.subscription_type, 'pro')


@override_settings(**CONF)
class PaymeWebTests(PaymeMixin, TestCase):
    def page(self, order, **kw):
        return self.client.get(reverse('payme_checkout', args=[order.pk]), **{'secure': True, **kw})

    def test_guards(self):
        o = self.order()
        self.assertEqual(self.create('free_stuff').status_code, 400)
        for name, args in (('payme_create', []), ('payme_pay', [o.pk])):
            self.assertEqual(self.client.get(reverse(name, args=args), secure=True).status_code, 405)
            self.assertEqual(Client().post(reverse(name, args=args), secure=True).status_code, 302)
            strict = Client(enforce_csrf_checks=True)
            strict.force_login(self.user)
            self.assertEqual(strict.post(reverse(name, args=args), {'token': 't'}, secure=True).status_code, 403)
        for token in ('', 'x' * 5000, 'қ'):
            self.assertEqual(self.pay(o, token=token).status_code, 400)
        self.assertEqual(self.payme.calls, [])

    def test_store_page_alone_is_enough_to_buy(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.user)
        browser.get('/store/', secure=True)
        r = browser.post(reverse('payme_create'), {'product_id': 'energy_50'}, secure=True, headers={
            'X-CSRFToken': browser.cookies['csrftoken'].value, 'Referer': 'https://testserver/store/'})
        self.assertEqual(r.status_code, 200)

    def test_attempts_are_limited(self):
        o = self.order()
        self.payme.on_pay = 'decline'
        with self.assertLogs('core.payme', 'WARNING'):
            codes = [self.pay(o).status_code for _ in range(12)]
        self.assertEqual(codes, [200] * 10 + [429] * 2)
        for _ in range(40):
            last = self.create()
        self.assertEqual(last.status_code, 429)

    def test_orders_are_private(self):
        o = self.order()
        other = Client()
        other.force_login(User.objects.create_user('other', password='x'))
        for name in ('payme_checkout', 'payme_status'):
            self.assertEqual(other.get(reverse(name, args=[o.pk]), secure=True).status_code, 404)
        self.assertEqual(self.pay(o, client=other).status_code, 404)

    def test_changed_price_or_old_order_is_closed(self):
        o = self.order()
        with patch.dict(payme.PRODUCTS['energy_50'], price=20_000):
            self.assertEqual(self.pay(o).status_code, 409)
            self.assertNotContains(self.page(o), 'id="card-form"')
            self.assertNotEqual(self.order().pk, o.pk)
        PaymeOrder.objects.update(created_at=timezone.now() - timedelta(days=2))
        self.assertEqual(self.pay(o).status_code, 409)
        self.assertEqual(self.payme.calls, [])

    def test_checkout_page_is_isolated(self):
        r = self.page(self.order())
        html = r.content.decode()
        csp = r['Content-Security-Policy']
        self.assertIn("default-src 'none'", csp)
        self.assertIn("connect-src 'self' https://checkout.paycom.uz;", csp)
        self.assertNotIn('unsafe', csp)
        self.assertNotRegex(html, r'<script[^>]+src=')
        self.assertNotRegex(html, r'<input[^>]+\bname=')      # required by Payme
        self.assertNotRegex(html, r'<form[^>]+\baction=')     # required by Payme
        self.assertIn('cdn.payme.uz/terms/main.html', html)
        self.assertNotIn('secret#', html)
        self.assertIn('no-store', r['Cache-Control'])

    def test_no_card_page_over_plain_http(self):
        o = self.order()
        r = self.page(o, secure=False)
        self.assertEqual((r.status_code, r['Location']), (302, f'https://study-ai.uz/store/payme/{o.pk}/'))
        self.assertEqual(self.client.post(reverse('payme_pay', args=[o.pk]), {'token': 't'}).status_code, 403)

    def test_page_every_state_and_language(self):
        o = self.order()
        for lang in ('uz', 'kaa', 'ru', 'en'):
            self.client.cookies['django_language'] = lang
            for status, _ in PaymeOrder.STATUSES:
                PaymeOrder.objects.filter(pk=o.pk).update(status=status)
                self.assertEqual('id="card-form"' in self.page(o).content.decode(), status == 'pending')
            self.assertEqual(self.client.get('/store/', secure=True).status_code, 200)

    @override_settings(PAYME_LIVE=False)
    def test_before_launch_only_staff(self):
        self.assertEqual(self.create().status_code, 503)
        self.assertNotContains(self.client.get('/store/', secure=True), 'id="payme-btn"')
        o = PaymeOrder.objects.create(user=self.user, product_id='energy_50', amount=1_250_000)
        self.assertEqual(self.pay(o).status_code, 503)
        self.assertNotContains(self.page(o), 'id="card-form"')
        User.objects.filter(pk=self.user.pk).update(is_staff=True)
        self.assertContains(self.client.get('/store/', secure=True), 'id="payme-btn"')
        self.assertContains(self.page(self.order()), 'class="note"')

    @override_settings(PAYME_STAFF_PRICE=5000)
    def test_staff_price_is_only_for_staff(self):
        o = self.order('ultra_annual')
        self.assertEqual(o.amount, 102_000_000)
        self.assertNotContains(self.client.get('/store/', secure=True), '"price": 5000')
        User.objects.filter(pk=self.user.pk).update(is_staff=True)
        self.assertEqual(self.pay(o).status_code, 409)  # opened at the normal price
        self.assertContains(self.client.get('/store/', secure=True), '"price": 5000', count=7)
        cheap = self.order('ultra_annual')
        self.assertEqual(cheap.amount, 500_000)
        User.objects.filter(pk=self.user.pk).update(is_staff=False)
        self.assertEqual(self.pay(cheap).status_code, 409)  # no longer staff: the cheap order is dead
        User.objects.filter(pk=self.user.pk).update(is_staff=True)
        self.assertEqual(self.pay(cheap).json(), {'status': 'paid'})

    def test_sandbox_and_real_orders_do_not_mix(self):
        real = self.order()
        with override_settings(PAYME_API_URL='https://checkout.test.paycom.uz/api'):
            self.assertEqual(self.pay(real).status_code, 409)
            sandbox = self.order()
            self.assertTrue(sandbox.is_test)
        self.assertEqual(self.pay(sandbox).status_code, 409)

    def test_admin_is_read_only(self):
        o = self.order()
        User.objects.filter(pk=self.user.pk).update(is_staff=True, is_superuser=True)
        self.assertEqual(self.client.get('/admin/core/paymeorder/?q=r1', secure=True).status_code, 200)
        self.assertEqual(self.client.post(f'/admin/core/paymeorder/{o.pk}/change/', {'status': 'paid'}, secure=True).status_code, 403)
        self.assertEqual(self.client.post(f'/admin/core/paymeorder/{o.pk}/delete/', {'post': 'yes'}, secure=True).status_code, 403)


@skipUnless(connection.vendor == 'postgresql', 'row locks need PostgreSQL')
@override_settings(**CONF)
class PaymeConcurrencyTests(PaymeMixin, TransactionTestCase):
    def together(self, n, action):
        out, barrier = [None] * n, threading.Barrier(n)

        def run(i):
            try:
                client = Client()
                client.force_login(self.user)
                barrier.wait()
                out[i] = action(client).json()
            finally:
                connections.close_all()
        threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        return out

    def test_many_clicks_charge_once(self):
        self.payme.on_pay = 'slow'
        for n in range(4):
            cache.clear()
            urls = self.together(6, lambda c: self.create(client=c))
            self.assertEqual(len({u['url'] for u in urls}), 1, urls)
            o = PaymeOrder.objects.latest('pk')
            res = self.together(6, lambda c: self.pay(o, client=c))
            # Clicks that arrive after the payment has finished rightly hear 'paid' too;
            # what matters is that Payme was asked for one receipt and one charge.
            self.assertIn({'status': 'paid'}, res)
            self.assertEqual((self.payme.count('receipts.create'), self.payme.count('receipts.pay')), (n + 1, n + 1), res)
            self.assertTrue(all(r['status'] in ('paid', 'processing') for r in res), res)
            self.assertEqual((self.payme.charged, self.energy()), (n + 1, Decimal(30 + 50 * (n + 1))))

    def test_status_polling_during_payment_credits_once(self):
        o = self.order()
        PaymeOrder.objects.filter(pk=o.pk).update(status='processing', receipt_id='r9', processing_at=timezone.now())
        self.payme.receipts['r9'] = {'state': 4}

        def poll(client):
            payme.sync(PaymeOrder.objects.get(pk=o.pk))
            return client.get(reverse('payme_status', args=[o.pk]), secure=True)
        self.assertEqual(self.together(8, poll), [{'status': 'paid'}] * 8)
        self.assertEqual(self.energy(), Decimal('80'))
