"""
Credit notes under concurrency (SE-4380).

Every credit-note write that follows a read is guarded by the document's ETag: when Cosmos
answers 412 the request reloads, re-checks and tries again (up to 3 attempts), and answers
409 if it still cannot land. It never overwrites what another request just committed.

FakeContainer stands in for a Cosmos container with real ETag semantics. A test makes
"another request" commit between this request's read and its write by queueing a callback
in `on_replace` (runs just before the next replace_item is checked) or `on_create` (just before
the next create_item stores its document).

All names and amounts are made-up example data.
"""
import copy
import itertools
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from azure.core import MatchConditions
from azure.cosmos.exceptions import CosmosAccessConditionFailedError, CosmosHttpResponseError

from smart_invoice_pro.services.credit_notes import apply_note, build_note_lines
from tests.conftest import TENANT_A, auth_headers
from tests.test_credit_notes import PRODUCTS, REGISTERED, _invoice, _note

API = 'smart_invoice_pro.api.credit_notes_api.'
_FILTERS = {'@id': 'id', '@iid': 'invoice_id', '@tid': 'tenant_id'}


class FakeContainer:
    """In-memory Cosmos container: every write moves the document's _etag, and a replace that
    carries a stale etag with match_condition IfNotModified is refused with 412."""

    def __init__(self, *docs):
        self.docs = {}
        self.versions = itertools.count(1)
        self.replace_calls = []
        self.delete_calls = []
        self.on_replace = []
        self.on_create = []
        for doc in docs:
            self.put(doc)

    def put(self, doc):
        doc = copy.deepcopy(doc)
        doc['_etag'] = f'etag-{next(self.versions)}'
        self.docs[doc['id']] = doc

    def touch(self, doc_id, **changes):
        """Another request's committed write: change fields and move the ETag."""
        self.put({**self.docs[doc_id], **copy.deepcopy(changes)})

    def query_items(self, query=None, parameters=None, **kwargs):
        wanted = {_FILTERS[p['name']]: p['value'] for p in parameters or [] if p['name'] in _FILTERS}
        return [copy.deepcopy(d) for d in self.docs.values() if all(d.get(k) == v for k, v in wanted.items())]

    def create_item(self, body, **kwargs):
        if self.on_create:
            self.on_create.pop(0)()
        assert body['id'] not in self.docs
        self.put(body)
        return copy.deepcopy(self.docs[body['id']])

    def replace_item(self, item, body, etag=None, match_condition=None, **kwargs):
        self.replace_calls.append({'item': item, 'etag': etag, 'match_condition': match_condition})
        if self.on_replace:
            self.on_replace.pop(0)()
        if match_condition == MatchConditions.IfNotModified and etag != self.docs[item]['_etag']:
            raise CosmosAccessConditionFailedError(status_code=412, message='precondition failed')
        self.put(body)
        return copy.deepcopy(self.docs[item])

    def delete_item(self, *args, **kwargs):
        self.delete_calls.append((args, kwargs))


@pytest.fixture()
def world(client):
    """The app with fake invoice and credit-note containers holding one invoice (INV-001)."""
    invoices = FakeContainer(_invoice())
    notes = FakeContainer()
    customers, products = MagicMock(), MagicMock()
    customers.query_items.return_value = [REGISTERED]
    products.query_items.return_value = []
    numbers = itertools.count(1)
    with patch(API + 'invoices_container', invoices), patch(API + 'credit_notes_container', notes), \
            patch(API + 'customers_container', customers), patch(API + 'products_container', products), \
            patch(API + 'claim_next_number', side_effect=lambda tenant, kind: f'CN-{next(numbers):05d}'):
        yield SimpleNamespace(client=client, invoices=invoices, notes=notes)


def _issue(world, **body):
    payload = {'invoice_id': 'inv-1', 'note_date': '2026-09-20', 'reason': 'sales_return',
               'items': [{'invoice_line_index': 1}]}
    payload.update(body)
    return world.client.post('/api/credit-notes', json=payload, headers=auth_headers())


def _live(world):
    return [n for n in world.notes.docs.values() if n['status'] != 'Cancelled']


def _cancelled(world):
    return [n for n in world.notes.docs.values() if n['status'] == 'Cancelled']


def _seed_note(world, applied=560.0, **extra):
    """A stored credit note of 560.00 (invoice line 1) that is applied to the invoice."""
    invoice = _invoice()
    lines, _ = build_note_lines(invoice, [{'invoice_line_index': 1}], PRODUCTS, 'CGST_SGST')
    note = _note(lines)
    note.update({'id': 'cn-1', 'tenant_id': TENANT_A, 'note_number': 'CN-00001', 'invoice_id': 'inv-1',
                 'customer_id': 'c-1', 'applied_to_invoice': applied, 'refunded_amount': 0.0,
                 'refund_history': [], **extra})
    updated, _ = apply_note(invoice, note)
    world.invoices.put(updated)
    world.notes.put(note)
    return note


PAYMENT = {'amount_paid': 300.0, 'status': 'Partially Paid',
           'payment_history': [{'id': 'pay-1', 'amount': 300.0, 'payment_mode': 'Cash',
                                'payment_date': '2026-09-21'}]}
REFUND = {'amount': 100.0, 'payment_mode': 'Cash', 'payment_date': '2026-09-25'}


def _refund(world, **body):
    payload = {'amount': 300, 'payment_mode': 'Bank Transfer', 'payment_date': '2026-09-25'}
    payload.update(body)
    return world.client.post('/api/credit-notes/cn-1/refund', json=payload, headers=auth_headers())


def _cancel(world):
    return world.client.post('/api/credit-notes/cn-1/cancel', json={'reason': 'Raised in error'},
                             headers=auth_headers())


class TestIssue:
    def test_invoice_write_is_guarded_by_the_etag_it_was_read_with(self, world):
        etag = world.invoices.docs['inv-1']['_etag']
        assert _issue(world).status_code == 201
        call = world.invoices.replace_calls[0]
        assert call['etag'] == etag and call['match_condition'] == MatchConditions.IfNotModified

    def test_double_submit_leaves_one_live_note(self, world):
        # The same request arrives twice. Both read the invoice before either wrote; the first
        # commits while the second sits between its read and its write: the second's invoice
        # write is refused with 412, it reloads, sees the first note and the cap check rejects it.
        first = {}
        world.notes.on_create.append(lambda: first.update(resp=_issue(world)))
        second = _issue(world)
        assert first['resp'].status_code == 201
        assert second.status_code == 400 and 'items[0].quantity' in second.get_json()['details']
        assert len(world.invoices.replace_calls) == 2   # the second never got a second write in
        assert [n['id'] for n in _live(world)] == [first['resp'].get_json()['id']]   # only the winner
        invoice = world.invoices.docs['inv-1']
        assert (invoice['credit_applied'], invoice['credit_notes_total'], invoice['balance_due']) == \
            (560.0, 560.0, 1180.0)
        # The second request's note was cancelled, not left live and not deleted.
        orphan = _cancelled(world)
        assert len(orphan) == 1 and orphan[0]['applied_to_invoice'] == 0.0
        assert 'Not issued' in orphan[0]['cancel_reason']
        assert world.notes.delete_calls == []

    def test_both_land_when_they_credit_different_lines(self, world):
        # No over-credit here, so the retry succeeds on fresh data and keeps the other's effect.
        other = {}
        world.notes.on_create.append(lambda: other.update(
            resp=_issue(world, items=[{'invoice_line_index': 0, 'quantity': 2}])))
        resp = _issue(world)
        assert resp.status_code == 201 and other['resp'].status_code == 201
        assert len(_live(world)) == 2
        invoice = world.invoices.docs['inv-1']
        assert (invoice['credit_applied'], invoice['balance_due']) == (796.0, 944.0)   # 236 + 560 credited
        assert resp.get_json()['invoice']['balance_due'] == 944.0

    def test_payment_recorded_during_issue_is_kept(self, world):
        world.invoices.on_replace.append(lambda: world.invoices.touch('inv-1', **PAYMENT, balance_due=1440.0))
        resp = _issue(world)
        assert resp.status_code == 201, resp.get_json()
        invoice = world.invoices.docs['inv-1']
        assert invoice['amount_paid'] == 300.0 and invoice['payment_history'] == PAYMENT['payment_history']
        assert (invoice['credit_applied'], invoice['balance_due'], invoice['status']) == \
            (560.0, 880.0, 'Partially Paid')
        assert resp.get_json()['invoice']['balance_due'] == 880.0
        assert len(_live(world)) == 1

    def test_gives_up_with_409_and_leaves_no_live_note(self, world):
        world.invoices.on_replace = [lambda: world.invoices.touch('inv-1', updated_at='later')] * 3
        resp = _issue(world)
        assert resp.status_code == 409 and 'try again' in resp.get_json()['error']
        assert len(world.invoices.replace_calls) == 3
        assert _live(world) == []
        assert 'credit_applied' not in world.invoices.docs['inv-1']


class TestRefund:
    def test_note_write_is_guarded_by_the_etag_it_was_read_with(self, world):
        _seed_note(world, applied=200.0)
        etag = world.notes.docs['cn-1']['_etag']
        assert _refund(world).status_code == 200
        call = world.notes.replace_calls[0]
        assert call['etag'] == etag and call['match_condition'] == MatchConditions.IfNotModified

    def test_refund_recorded_meanwhile_is_not_overwritten(self, world):
        # 360.00 of credit is unapplied; another refund of 300 lands first, so only 60 is left.
        _seed_note(world, applied=200.0)
        concurrent = {'id': 'refund-first', 'amount': 300.0}
        world.notes.on_replace.append(lambda: world.notes.touch(
            'cn-1', refunded_amount=300.0, refund_history=[concurrent]))
        resp = _refund(world)
        assert resp.status_code == 400 and 'Exceeds the unapplied credit of 60.00' in \
            resp.get_json()['details']['amount']
        saved = world.notes.docs['cn-1']
        assert saved['refunded_amount'] == 300.0 and saved['refund_history'] == [concurrent]

    def test_unrelated_change_meanwhile_is_kept_and_the_refund_lands(self, world):
        _seed_note(world, applied=200.0)
        world.notes.on_replace.append(lambda: world.notes.touch('cn-1', notes='Called the customer'))
        resp = _refund(world)
        assert resp.status_code == 200
        saved = world.notes.docs['cn-1']
        assert saved['notes'] == 'Called the customer'
        assert (saved['refunded_amount'], len(saved['refund_history'])) == (300.0, 1)

    def test_gives_up_with_409_and_changes_nothing(self, world):
        _seed_note(world, applied=200.0)
        world.notes.on_replace = [lambda: world.notes.touch('cn-1', notes='busy')] * 3
        resp = _refund(world)
        assert resp.status_code == 409
        assert len(world.notes.replace_calls) == 3
        saved = world.notes.docs['cn-1']
        assert (saved['refunded_amount'], saved['refund_history']) == (0.0, [])


class TestCancel:
    def test_note_write_is_guarded_by_the_etag_it_was_read_with(self, world):
        _seed_note(world)
        note_etag = world.notes.docs['cn-1']['_etag']
        invoice_etag = world.invoices.docs['inv-1']['_etag']
        assert _cancel(world).status_code == 200
        note_call, invoice_call = world.notes.replace_calls[0], world.invoices.replace_calls[0]
        assert (note_call['etag'], note_call['match_condition']) == (note_etag, MatchConditions.IfNotModified)
        assert (invoice_call['etag'], invoice_call['match_condition']) == \
            (invoice_etag, MatchConditions.IfNotModified)

    def test_refund_recorded_meanwhile_blocks_the_cancel(self, world):
        _seed_note(world, applied=200.0)
        world.notes.on_replace.append(lambda: world.notes.touch(
            'cn-1', refunded_amount=100.0, refund_history=[{'id': 'refund-first', **REFUND}]))
        resp = _cancel(world)
        assert resp.status_code == 409 and 'recorded refunds' in resp.get_json()['error']
        saved = world.notes.docs['cn-1']
        assert saved['status'] == 'Issued' and saved['refunded_amount'] == 100.0
        assert world.invoices.replace_calls == []        # the invoice was never touched

    def test_double_cancel_reverses_the_invoice_once(self, world):
        _seed_note(world)
        first = {}
        world.notes.on_replace.append(lambda: first.update(resp=_cancel(world)))
        second = _cancel(world)
        assert first['resp'].status_code == 200
        assert second.status_code == 409 and 'already cancelled' in second.get_json()['error']
        assert len(world.invoices.replace_calls) == 1
        assert world.invoices.docs['inv-1']['balance_due'] == 1740.0

    def test_payment_recorded_during_cancel_is_kept(self, world):
        _seed_note(world)
        world.invoices.on_replace.append(lambda: world.invoices.touch('inv-1', **PAYMENT, balance_due=880.0))
        resp = _cancel(world)
        assert resp.status_code == 200, resp.get_json()
        invoice = world.invoices.docs['inv-1']
        assert invoice['amount_paid'] == 300.0 and invoice['payment_history'] == PAYMENT['payment_history']
        assert (invoice['credit_applied'], invoice['balance_due']) == (0.0, 1440.0)   # 1740 - 300 paid
        assert world.notes.docs['cn-1']['status'] == 'Cancelled'

    def test_gives_up_with_409_and_puts_the_note_back(self, world):
        _seed_note(world)
        world.invoices.on_replace = [lambda: world.invoices.touch('inv-1', updated_at='busy')] * 3
        resp = _cancel(world)
        assert resp.status_code == 409
        assert len(world.invoices.replace_calls) == 3
        saved = world.notes.docs['cn-1']
        assert saved['status'] == 'Issued' and 'cancel_reason' not in saved   # note and invoice agree
        assert world.invoices.docs['inv-1']['credit_applied'] == 560.0


class TestConflictDetection:
    def test_only_a_412_counts_as_a_conflict(self):
        from smart_invoice_pro.api.credit_notes_api import _Conflict, _replace_if_unchanged
        container = MagicMock()
        container.replace_item.side_effect = CosmosHttpResponseError(status_code=412, message='stale')
        with pytest.raises(_Conflict):
            _replace_if_unchanged(container, {'id': 'a', '_etag': 'e'})
        container.replace_item.side_effect = CosmosHttpResponseError(status_code=500, message='down')
        with pytest.raises(CosmosHttpResponseError):
            _replace_if_unchanged(container, {'id': 'a', '_etag': 'e'})
