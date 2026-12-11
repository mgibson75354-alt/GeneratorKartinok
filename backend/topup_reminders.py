"""One MAX reminder and expiration for newly created, unconfirmed top-ups."""
import hmac
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

import requests

from . import config

TIMER_EVENT = 'yandex.cloud.events.serverless.triggers.TimerMessage'
MAX_MESSAGES = 'https://platform-api2.max.ru/messages'
APP_URL = 'https://max.ru/id402505467112_4_bot?startapp=generator'
MESSAGE = (
    'В ИИ-ГенераторКартинок у Вас осталась заявка на пополнение баланса. '
    'Если уже оплатили, не платите повторно, а прикрепите банковский чек к заявке. '
    'Если передумали, заявка будет удалена автоматически.'
)
log = logging.getLogger(__name__)


def enabled():
    return (
        config.flag('PAYMENTS_ENABLED')
        and config.flag('TOPUP_REMINDERS_ENABLED')
        and re.fullmatch(r'[a-fA-F0-9]{64}', os.getenv('TOPUP_REMINDER_SECRET', '')) is not None
        and bool(os.getenv('MAX_BOT_TOKEN'))
    )


def authorized(event):
    if not isinstance(event, dict):
        return False
    entries = event.get('messages')
    if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
        return False
    meta, details = entries[0].get('event_metadata'), entries[0].get('details')
    if not isinstance(meta, dict) or not isinstance(details, dict) or meta.get('event_type') != TIMER_EVENT:
        return False
    supplied = details.get('payload')
    secret = os.getenv('TOPUP_REMINDER_SECRET', '')
    return (
        isinstance(supplied, str)
        and re.fullmatch(r'[a-fA-F0-9]{64}', supplied) is not None
        and len(secret) == 64
        and hmac.compare_digest(supplied.encode('utf-8'), secret.encode('utf-8'))
    )


def _bounds(at):
    # The table stores UTC ISO strings using this exact format.
    return tuple(
        (at - timedelta(hours=h)).isoformat(timespec='microseconds')
        for h in (48, 24)
    )


def _set_state(store, tx, order_id, state):
    store.run(tx, 'UPDATE igk_topups SET reminder_state=$state WHERE order_id=$id',
              state=state, id=order_id)


def _eligible(store, tx, order_id, expected, lower, upper):
    result = store.run(tx, 'SELECT user_id,status,proof_key,created_at,reminder_state FROM igk_topups '
                       'WHERE order_id=$id', id=order_id)
    if not result:
        return None
    row = result[0]
    if (row['reminder_state'] != expected or row['status'] != 'pending' or row['proof_key']
            or not lower < row['created_at'] <= upper):
        return None
    meta = store.run(tx, 'SELECT hidden,archived FROM igk_topup_admin_meta WHERE order_id=$id', id=order_id)
    if meta and (meta[0]['hidden'] or meta[0]['archived']):
        return None
    newest = store.run(tx, 'SELECT order_id FROM igk_topups VIEW idx_user_date '
                       'WHERE user_id=$u ORDER BY created_at DESC,order_id DESC LIMIT 1',
                       u=row['user_id'])
    if not newest or newest[0]['order_id'] != order_id:
        return None
    return row['user_id']


def _claim(store, order_id, lower, upper):
    # Same token across SDK transaction retries, different for concurrent timer invocations.
    marker = 'claimed:' + uuid.uuid4().hex

    def op(tx):
        if _eligible(store, tx, order_id, marker, lower, upper):
            return marker  # Recover a committed transaction if its acknowledgement was lost.
        if _eligible(store, tx, order_id, 'queued', lower, upper):
            _set_state(store, tx, order_id, marker)
            return marker
        rows = store.run(tx, 'SELECT reminder_state FROM igk_topups WHERE order_id=$id', id=order_id)
        if rows and rows[0]['reminder_state'] == 'queued':
            _set_state(store, tx, order_id, 'skipped')
        return None

    return store.transaction(op)


def _finish(store, order_id, marker, state):
    def op(tx):
        rows = store.run(tx, 'SELECT reminder_state FROM igk_topups WHERE order_id=$id', id=order_id)
        if rows and rows[0]['reminder_state'] == marker:
            _set_state(store, tx, order_id, state)
    store.transaction(op)


def _send(user_id):
    try:
        recipient = int(user_id)
        if recipient <= 0:
            return 'rejected'
    except (ValueError, TypeError):
        return 'rejected'
    try:
        response = requests.post(
            MAX_MESSAGES,
            params={'user_id': recipient, 'disable_link_preview': 'true'},
            json={'text': MESSAGE + '\n\n' + APP_URL},
            headers={'Authorization': os.environ['MAX_BOT_TOKEN']},
            timeout=(2, 4),
            allow_redirects=False,
            verify=os.getenv('MAX_CA_BUNDLE') or True,
        )
    except requests.RequestException:
        # A timeout may mean MAX accepted the message. Never retry an ambiguous send.
        return 'uncertain'
    if response.status_code == 200:
        try:
            data = response.json()
            if isinstance(data, dict) and isinstance(data.get('message'), dict):
                return 'sent'
        except ValueError:
            pass
        return 'uncertain'
    if response.status_code == 403:
        return 'unreachable'
    return 'uncertain' if response.status_code >= 500 else 'rejected'


# A NULL marker is a pre-feature order. Preserve any record with payment
# evidence even if its status was not advanced by a previous deployment.
UNCONFIRMED = (
    "status='pending' AND reminder_state IS NOT NULL "
    "AND COALESCE(proof_key,'')='' AND COALESCE(bank_reference,'')='' "
    "AND COALESCE(receipt,'')='' AND COALESCE(confirmed_at,'')=''"
)


def _expire(store, order_id, cutoff):
    def op(tx):
        rows = store.run(tx, 'SELECT order_id FROM igk_topups WHERE order_id=$id '
                         'AND created_at<=$cutoff AND ' + UNCONFIRMED,
                         id=order_id, cutoff=cutoff)
        if not rows:
            return False
        meta = store.run(tx, 'SELECT hidden,archived FROM igk_topup_admin_meta WHERE order_id=$id', id=order_id)
        if meta and (meta[0]['hidden'] or meta[0]['archived']):
            return False
        # Serializable read/write: uploading a proof or approving/cancelling
        # concurrently prevents deleting an order whose state has changed.
        store.run(tx, 'DELETE FROM igk_topups WHERE order_id=$id', id=order_id)
        if meta:
            store.run(tx, 'DELETE FROM igk_topup_admin_meta WHERE order_id=$id', id=order_id)
        return True

    return store.transaction(op)


def expire_pending(store, at):
    cutoff = (at - timedelta(hours=72)).isoformat(timespec='microseconds')
    rows = store.query(
        'SELECT order_id FROM igk_topups VIEW idx_status_date WHERE created_at<=$cutoff '
        'AND ' + UNCONFIRMED +
        ' AND order_id NOT IN (SELECT order_id FROM igk_topup_admin_meta WHERE hidden OR archived) '
        'ORDER BY created_at LIMIT 30', cutoff=cutoff,
    )
    deadline = time.monotonic() + 8
    deleted = 0
    for row in rows:
        if time.monotonic() >= deadline:
            break
        deleted += int(_expire(store, row['order_id'], cutoff))
    return deleted


def run(store, *, clock=None):
    clock = clock or (lambda: datetime.now(timezone.utc))
    lower, upper = _bounds(clock())
    rows = store.query(
        "SELECT order_id FROM igk_topups VIEW idx_status_date WHERE status='pending' "
        "AND created_at>$lower AND created_at<=$upper AND reminder_state='queued' "
        "ORDER BY created_at LIMIT 30", lower=lower, upper=upper,
    )
    outcome = {'sent': 0, 'skipped': 0, 'unreachable': 0, 'rejected': 0, 'uncertain': 0}
    deadline = time.monotonic() + 22
    for row in rows:
        if time.monotonic() >= deadline:
            break
        order_id = row['order_id']
        lower, upper = _bounds(clock())
        marker = _claim(store, order_id, lower, upper)
        if not marker:
            outcome['skipped'] += 1
            continue
        # Recheck after the claim in case the customer just submitted a receipt.
        recipient = store.transaction(lambda tx: _eligible(store, tx, order_id, marker, lower, upper))
        state = _send(recipient) if recipient else 'skipped'
        _finish(store, order_id, marker, state)
        outcome[state] += 1
    outcome['expired_deleted'] = expire_pending(store, clock())
    log.info('Topup reminder totals: %s', outcome)
    return outcome
