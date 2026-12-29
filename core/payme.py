"""
Payme Business (Paycom) Subscribe API: one-off web payments for energy packs and subscriptions.

How a payment runs
1. The store creates a PaymeOrder; product and price are fixed on the server.
2. The checkout page sends the card number straight from the browser to Payme and gets a one-time
   token after the SMS code. The card number never reaches this server, the token is never stored.
3. pay() creates a Payme receipt for the order and pays it with the token.

Why a customer cannot be charged twice: an order has at most one live receipt (a new one is created
only after Payme reports the old one cancelled), Payme accepts payment for a receipt once, and an
order whose outcome is unknown (timeout, crash) stays in `processing`
until receipts.check gives the answer. `manage.py payme_reconcile` finishes orders nobody is watching.

Docs: https://developer.help.paycom.uz/protokol-subscribe-api/
"""
import logging
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .billing import SUBSCRIPTION_ENERGY_REWARDS
from .models import CustomUser, PaymeOrder

logger = logging.getLogger('core.payme')

# Prices are in so'm and are the exact amount charged (annual = 12 discounted months at once).
PRODUCTS = {
    'energy_50': {'kind': 'energy', 'energy': 50, 'price': 12_500, 'title': 'StudyAi: 50 energiya'},
    'energy_180': {'kind': 'energy', 'energy': 180, 'price': 31_000, 'title': 'StudyAi: 180 energiya'},
    'energy_500': {'kind': 'energy', 'energy': 500, 'price': 62_000, 'title': 'StudyAi: 500 energiya'},
    'pro_monthly': {'kind': 'sub', 'plan': 'pro', 'annual': False, 'days': 31, 'price': 49_000, 'title': 'StudyAi PRO: 1 oy'},
    'pro_annual': {'kind': 'sub', 'plan': 'pro', 'annual': True, 'days': 366, 'price': 420_000, 'title': 'StudyAi PRO: 1 yil'},
    'ultra_monthly': {'kind': 'sub', 'plan': 'ultra', 'annual': False, 'days': 31, 'price': 119_000, 'title': 'StudyAi ULTRA: 1 oy'},
    'ultra_annual': {'kind': 'sub', 'plan': 'ultra', 'annual': True, 'days': 366, 'price': 1_020_000, 'title': 'StudyAi ULTRA: 1 yil'},
}
PLAN_RANK = {'free': 0, 'pro': 1, 'ultra': 2}
TOKEN_PREFIX = 'payme:'

# Receipt states: https://developer.help.paycom.uz/metody-subscribe-api/sostoyaniya-cheka
RECEIPT_WAITING = 0
RECEIPT_PAID = 4
RECEIPT_CANCELLED = (21, 50)

# A payment request may legitimately still be running for this long.
STALE_AFTER = timedelta(minutes=3)
# How long an unpaid order can be reused or paid.
ORDER_LIFETIME = timedelta(hours=24)


# --------------------------------------------------------------------------- availability

def configured() -> bool:
    return bool(settings.PAYME_MERCHANT_ID and settings.PAYME_KEY)


def is_sandbox() -> bool:
    return '.test.' in urlsplit(settings.PAYME_API_URL).netloc


def available_for(user) -> bool:
    return configured() and (settings.PAYME_LIVE or user.is_staff)


def is_payme_subscription(user) -> bool:
    return (user.play_purchase_token or '').startswith(TOKEN_PREFIX)


def purchase_block(user, product_id: str) -> str | None:
    """Why this user may not buy the product right now: 'store', 'current', 'higher' or None."""
    product = PRODUCTS[product_id]
    if product['kind'] == 'energy' or user.subscription_type not in ('pro', 'ultra'):
        return None
    expires_at = user.subscription_expires_at
    if expires_at and expires_at <= timezone.now():
        return None
    if user.play_purchase_token and not is_payme_subscription(user):
        return 'store'  # auto-renewed by Google/Apple: paying here too would charge twice
    current, wanted = PLAN_RANK[user.subscription_type], PLAN_RANK[product['plan']]
    if wanted < current:
        return 'higher'
    if wanted == current and not expires_at:
        return 'current'  # granted without an end date; there is nothing to extend
    return None


def price_for(user, product_id: str) -> int:
    """Price in so'm. Staff may get a small fixed price (PAYME_STAFF_PRICE) for trying real payments."""
    if user and user.is_staff and settings.PAYME_STAFF_PRICE > 0:
        return settings.PAYME_STAFF_PRICE
    return PRODUCTS[product_id]['price']


def get_or_create_order(user, product_id: str) -> PaymeOrder:
    """Reuses an unfinished order, so going back and buying again cannot leave two payable ones."""
    amount = price_for(user, product_id) * 100
    with transaction.atomic():
        CustomUser.objects.select_for_update().get(pk=user.pk)
        existing = PaymeOrder.objects.filter(
            Q(status=PaymeOrder.PROCESSING) | Q(status=PaymeOrder.PENDING, amount=amount),
            user=user, product_id=product_id, is_test=is_sandbox(),
            created_at__gte=timezone.now() - ORDER_LIFETIME,
        ).order_by('-status', '-pk').first()  # 'processing' sorts before 'pending'
        return existing or PaymeOrder.objects.create(
            user=user, product_id=product_id, amount=amount, is_test=is_sandbox())


def is_payable(order: PaymeOrder) -> bool:
    return (order.status == PaymeOrder.PENDING
            and order.is_test == is_sandbox()
            and order.product_id in PRODUCTS
            and order.amount == price_for(order.user, order.product_id) * 100
            and order.created_at >= timezone.now() - ORDER_LIFETIME)


# --------------------------------------------------------------------------- entitlements

def _clear_user_caches(user_id):
    cache.delete(f'courses_list_v2_{user_id}')
    cache.delete('api_leaderboard_cache')


def _grant(order: PaymeOrder, user: CustomUser):
    """Credits a paid order. `user` must be locked by the caller."""
    product = PRODUCTS[order.product_id]
    if product['kind'] == 'energy':
        energy = Decimal(product['energy'])
    else:
        now = timezone.now()
        energy = SUBSCRIPTION_ENERGY_REWARDS[product['plan']]
        block = purchase_block(user, order.product_id)
        if block:
            # Paid while another plan became active in the same moment. Never downgrade a customer.
            logger.error('Payme order %s is paid but the plan was not applied (%s): resolve by hand', order.pk, block)
        else:
            current = user.subscription_expires_at
            extends = user.subscription_type == product['plan'] and current and current > now
            user.subscription_type = product['plan']
            user.is_annual = product['annual']
            user.subscription_expires_at = (current if extends else now) + timedelta(days=product['days'])
            user.play_purchase_token = f'{TOKEN_PREFIX}{order.pk}'
            user.last_play_product_id = ''
            user.save(update_fields=[
                'subscription_type', 'is_annual', 'subscription_expires_at',
                'play_purchase_token', 'last_play_product_id',
            ])
    CustomUser.objects.filter(pk=user.pk).update(energy=F('energy') + energy)
    order.energy_granted = energy


def _revoke(order: PaymeOrder, user: CustomUser):
    """Takes back what a refunded order gave, as far as it has not been used."""
    product = PRODUCTS[order.product_id]
    user.energy = max(Decimal('0'), user.energy - order.energy_granted)
    fields = ['energy']
    if (product['kind'] == 'sub' and is_payme_subscription(user)
            and user.subscription_type == product['plan'] and user.subscription_expires_at):
        user.subscription_expires_at -= timedelta(days=product['days'])
        fields.append('subscription_expires_at')
        if user.subscription_expires_at <= timezone.now() + timedelta(minutes=1):
            user.subscription_type = 'free'
            user.is_annual = False
            user.subscription_expires_at = None
            user.play_purchase_token = ''
            fields += ['subscription_type', 'is_annual', 'play_purchase_token']
    user.save(update_fields=fields)


# --------------------------------------------------------------------------- Payme client

class PaymeUnavailable(Exception):
    """No usable answer: the outcome of the call is unknown."""


class PaymeRejected(Exception):
    """Payme answered with an error."""

    def __init__(self, code, message):
        super().__init__(f'{code} {message}')
        self.code, self.message = code, message


def call(method: str, params: dict, timeout: int = 15):
    try:
        response = requests.post(
            settings.PAYME_API_URL,
            json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params},
            headers={'X-Auth': f'{settings.PAYME_MERCHANT_ID}:{settings.PAYME_KEY}', 'Cache-Control': 'no-cache'},
            timeout=(5, timeout), allow_redirects=False,
        )
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise PaymeUnavailable(f'{method}: {type(exc).__name__}') from None
    if isinstance(data, dict) and isinstance(data.get('error'), dict):
        error = data['error']
        message = error.get('message')
        if isinstance(message, dict):
            message = message.get('uz') or message.get('ru') or message.get('en')
        raise PaymeRejected(error.get('code'), str(message or '')[:200])
    if not isinstance(data, dict) or not isinstance(data.get('result'), dict):
        raise PaymeUnavailable(f'{method}: unexpected answer (HTTP {response.status_code})')
    return data['result']


def _receipt_params(order):
    product = PRODUCTS[order.product_id]
    params = {
        'amount': order.amount,
        'account': {settings.PAYME_ACCOUNT_FIELD: str(order.pk)},
        'description': product['title'],
    }
    if settings.PAYME_FISCAL_CODE and settings.PAYME_FISCAL_PACKAGE_CODE:
        params['detail'] = {
            'receipt_type': 0,
            'items': [{
                'title': product['title'],
                'price': order.amount,
                'count': 1,
                'code': settings.PAYME_FISCAL_CODE,
                'package_code': settings.PAYME_FISCAL_PACKAGE_CODE,
                'vat_percent': settings.PAYME_FISCAL_VAT,
            }],
        }
    return params


# --------------------------------------------------------------------------- payment flow

def settle(order_pk: int, receipt_id: str | None, state: int, attempt_over: bool = False) -> PaymeOrder:
    """
    Applies a receipt state reported by Payme to the order; safe to repeat.
    attempt_over: the payment request has certainly finished, so "waiting" means "not charged".
    """
    with transaction.atomic():
        order = PaymeOrder.objects.select_for_update().get(pk=order_pk)
        if order.receipt_id != receipt_id:
            return order  # news about a receipt that has been replaced meanwhile
        old = order.status
        if state == RECEIPT_PAID:
            if old not in (PaymeOrder.PAID, PaymeOrder.REFUNDED):
                user = CustomUser.objects.select_for_update().filter(pk=order.user_id).first()
                if user:
                    _grant(order, user)
                else:
                    logger.error('Payme order %s is paid but its account was deleted: refund by hand', order.pk)
                order.status, order.paid_at = PaymeOrder.PAID, timezone.now()
        elif state in RECEIPT_CANCELLED:
            if old == PaymeOrder.PAID:
                user = CustomUser.objects.select_for_update().filter(pk=order.user_id).first()
                if user:
                    _revoke(order, user)
                order.status = PaymeOrder.REFUNDED
            elif old in (PaymeOrder.PENDING, PaymeOrder.PROCESSING):
                # Payme cancels the receipt after a failed payment. The order itself can still be
                # paid, so the customer may try another card: the next attempt gets a new receipt.
                logger.warning('Payme order %s: receipt %s was cancelled unpaid', order.pk, receipt_id)
                order.status, order.receipt_id = PaymeOrder.PENDING, None
        elif state == RECEIPT_WAITING:
            if old == PaymeOrder.PROCESSING and (attempt_over or _is_stale(order)):
                order.status = PaymeOrder.PENDING
        elif old == PaymeOrder.PENDING:
            order.status, order.processing_at = PaymeOrder.PROCESSING, timezone.now()
        if (order.status, order.receipt_id) != (old, receipt_id):
            order.save(update_fields=['status', 'paid_at', 'energy_granted', 'processing_at', 'receipt_id'])
            if order.user_id:
                transaction.on_commit(lambda: _clear_user_caches(order.user_id))
    return order


def _is_stale(order):
    return not order.processing_at or order.processing_at < timezone.now() - STALE_AFTER


def sync(order: PaymeOrder) -> PaymeOrder:
    """Asks Payme for the receipt state and applies it. Raises PaymeUnavailable when there is no answer."""
    if not order.receipt_id:
        return settle(order.pk, None, RECEIPT_WAITING)
    try:
        state = call('receipts.check', {'id': order.receipt_id}).get('state')
    except PaymeRejected as exc:
        raise PaymeUnavailable(f'receipts.check: {exc}') from None
    if type(state) is not int:
        raise PaymeUnavailable('receipts.check: no state')
    return settle(order.pk, order.receipt_id, state)


def pay(order_pk: int, token: str) -> tuple[PaymeOrder, str]:
    """
    Charges the card behind a verified one-time token. Returns the order and, when the card was
    certainly not charged, the reason given by Payme.
    """
    # A receipt left from a failed attempt is usually dead by now: find out before using up the token
    order = PaymeOrder.objects.get(pk=order_pk)
    if order.receipt_id and is_payable(order):
        try:
            order = sync(order)
        except PaymeUnavailable as exc:
            logger.warning('Payme order %s: not started: %s', order.pk, exc)
            return order, ''
    checked = order.receipt_id

    with transaction.atomic():
        order = PaymeOrder.objects.select_for_update().get(pk=order_pk)
        if is_payable(order) and order.receipt_id != checked:
            return order, ''  # another attempt got in between
        if not is_payable(order):
            return order, ''
        order.status, order.processing_at = PaymeOrder.PROCESSING, timezone.now()
        order.save(update_fields=['status', 'processing_at'])

    if not order.receipt_id:
        try:
            receipt_id = (call('receipts.create', _receipt_params(order)).get('receipt') or {}).get('_id')
        except (PaymeRejected, PaymeUnavailable) as exc:
            logger.error('Payme order %s: receipt was not created: %s', order.pk, exc)
            receipt_id = None
        if not isinstance(receipt_id, str) or not 1 <= len(receipt_id) <= 64:
            return settle(order.pk, None, RECEIPT_WAITING, attempt_over=True), ''
        # Saved before charging: from here on the outcome can always be looked up.
        order.receipt_id = receipt_id
        order.save(update_fields=['receipt_id'])

    try:
        receipt = call('receipts.pay', {
            'id': order.receipt_id, 'token': token, 'payer': {'id': str(order.user_id)},
        }, timeout=45).get('receipt') or {}
        if type(receipt.get('state')) is int:
            return settle(order.pk, order.receipt_id, receipt['state']), ''
        reason, answered = '', False
    except PaymeRejected as exc:
        logger.warning('Payme order %s: payment rejected: %s', order.pk, exc)
        reason, answered = exc.message, True
    except PaymeUnavailable as exc:
        logger.warning('Payme order %s: outcome unknown: %s', order.pk, exc)
        reason, answered = '', False

    # Never trust an error alone: the receipt itself says whether money moved.
    try:
        state = call('receipts.check', {'id': order.receipt_id}).get('state')
    except (PaymeRejected, PaymeUnavailable):
        state = None
    if type(state) is int:
        order = settle(order.pk, order.receipt_id, state, attempt_over=answered)
    else:
        order.refresh_from_db()
    return order, reason if order.status == PaymeOrder.PENDING else ''
