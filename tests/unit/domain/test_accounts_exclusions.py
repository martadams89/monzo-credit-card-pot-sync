"""Card balances leave out excluded transactions (``TrueLayerAccount``)."""

import datetime
import logging
import re
from time import time
from urllib.parse import parse_qs, urlparse

import pytest

from app.domain import exclusions as excl
from app.domain.accounts import TrueLayerAccount
from app.domain.exclusions import Exclusion

TRUELAYER = "https://api.truelayer.com/data/v1"
DAY = excl.DAY
SETTLED_URL = re.compile(rf"{re.escape(TRUELAYER)}/cards/(\w+)/transactions\?")


def _iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, tz=datetime.UTC).isoformat()


def _raw(id, amount, when, description="ASOS.COM LTD"):
    return {"transaction_id": id, "amount": amount, "timestamp": _iso(when), "description": description}


def _mock_card(requests_mock, *, provider="AMEX", current=1000.0, pending=(), settled=(), card_id="1", settled_status=200):
    requests_mock.get(f"{TRUELAYER}/cards", json={"results": [{"account_id": card_id, "provider": {"display_name": provider}}]})
    requests_mock.get(f"{TRUELAYER}/cards/{card_id}/balance", json={"results": [{"current": current, "available": 0, "credit_limit": current}]})
    requests_mock.get(f"{TRUELAYER}/cards/{card_id}/transactions/pending", json={"results": list(pending)})
    return requests_mock.get(SETTLED_URL, status_code=settled_status, json={"results": list(settled)})


def _exclusion(id=1, card_id="1", transaction_id="t1", amount=30000, transaction_at=None, state=excl.SETTLED, **kwargs):
    transaction_at = transaction_at or int(time()) - 2 * DAY
    return Exclusion(id=id, account_type="American Express", card_id=card_id, transaction_id=transaction_id,
                     description="ASOS.COM LTD", amount=amount, transaction_at=transaction_at,
                     created_at=transaction_at, expires_at=int(time()) + 20 * DAY, state=state, **kwargs)


def _account(exclusions=(), provider_type="American Express", **kwargs):
    account = TrueLayerAccount(provider_type, "access", "refresh", time() + 1000, provider_type=provider_type, **kwargs)
    account.exclusions = list(exclusions)
    return account


def test_get_transactions_asks_for_a_date_range_within_the_history_limit(requests_mock):
    route = requests_mock.get(SETTLED_URL, json={"results": [_raw("t1", 12.5, time())]})
    now = int(time())

    (txn,) = _account().get_transactions("1", now - 200 * DAY)

    query = parse_qs(urlparse(route.last_request.url).query)
    today = datetime.datetime.fromtimestamp(now, tz=datetime.UTC)
    oldest = datetime.datetime.fromtimestamp(now - excl.HISTORY_DAYS * DAY, tz=datetime.UTC)
    assert query == {"from": [oldest.strftime("%Y-%m-%d")], "to": [today.strftime("%Y-%m-%d")]}
    assert (txn.id, txn.amount, txn.pending, txn.card_id) == ("t1", 1250, False, "1")


def test_without_exclusions_no_settled_transactions_are_fetched(requests_mock):
    settled = _mock_card(requests_mock, current=1000, pending=[_raw("p1", 300, time())])
    assert _account().get_total_balance() == 130000
    assert not settled.called


def test_excluded_pending_amex_charge_is_taken_off(requests_mock):
    when = int(time()) - DAY
    _mock_card(requests_mock, current=1000, pending=[_raw("p1", 300, when), _raw("p2", 20, when)])
    account = _account([_exclusion(transaction_id="p1", transaction_at=when, state=excl.PENDING)])

    # 1000 + 300 + 20 pending, less the excluded 300.
    assert account.get_total_balance() == 102000
    assert account.excluded_amount == 30000
    (outcome,) = account.exclusion_outcomes
    assert (outcome.state, outcome.counted, outcome.end_reason) == (excl.PENDING, True, None)


def test_partly_excluded_charge_takes_off_only_the_excluded_part(requests_mock):
    when = int(time()) - DAY
    _mock_card(requests_mock, current=1000, pending=[_raw("p1", 59.99, when)])
    account = _account([_exclusion(transaction_id="p1", amount=5999, transaction_at=when, state=excl.PENDING,
                                   partial_amount=2700)])

    # 1000 + 59.99 pending, less the £27.00 left out: the pot covers £32.99 of it.
    assert account.get_total_balance() == 103299
    assert account.excluded_amount == 2700


def test_excluded_charge_found_after_it_settles_is_still_taken_off(requests_mock):
    when = int(time()) - 2 * DAY
    _mock_card(requests_mock, current=1300, settled=[_raw("s1", 300, when + DAY)])
    account = _account([_exclusion(transaction_id="p1", transaction_at=when, state=excl.PENDING)])

    assert account.get_total_balance() == 100000
    (outcome,) = account.exclusion_outcomes
    assert (outcome.state, outcome.transaction.id) == (excl.SETTLED, "s1")


def test_excluded_charge_no_longer_on_the_card_is_not_taken_off(requests_mock, caplog):
    caplog.set_level(logging.INFO)
    _mock_card(requests_mock, current=1000)
    account = _account([_exclusion(transaction_id="p1", state=excl.PENDING)])

    assert account.get_total_balance() == 100000
    assert account.excluded_amount == 0
    assert "not on the card balance right now" in caplog.text


def test_refund_ends_the_exclusion_so_nothing_is_taken_off(requests_mock):
    when = int(time()) - 5 * DAY
    _mock_card(requests_mock, current=1000, settled=[_raw("s1", 300, when), _raw("r1", -300, when + 3 * DAY)])
    account = _account([_exclusion(transaction_id="s1", transaction_at=when)])

    # The refund already brought the card back down, so nothing more comes off.
    assert account.get_total_balance() == 100000
    (outcome,) = account.exclusion_outcomes
    assert (outcome.end_reason, outcome.refund.id) == (excl.REFUNDED, "r1")


def test_unreadable_settled_transactions_fall_back_to_the_last_state(requests_mock, caplog):
    _mock_card(requests_mock, current=1300, settled_status=500)
    account = _account([_exclusion(state=excl.SETTLED)])

    assert account.get_total_balance() == 100000
    assert "Could not check the excluded transactions" in caplog.text


def test_settled_transactions_are_read_once_per_run(requests_mock):
    settled = _mock_card(requests_mock, current=1300, settled=[_raw("t1", 300, time() - 2 * DAY)])
    account = _account([_exclusion()])

    account.get_total_balance(force_refresh=True)
    account.get_total_balance(force_refresh=True)
    assert settled.call_count == 1


def test_exclusion_follows_a_reconnected_single_card_to_its_new_id(requests_mock):
    _mock_card(requests_mock, current=1300, card_id="new", settled=[_raw("t1", 300, time() - 2 * DAY)])
    account = _account([_exclusion(card_id="old")])

    assert account.get_total_balance() == 100000
    assert account.exclusion_outcomes[0].card_id == "new"


def test_exclusion_on_another_card_of_the_connection_is_left_alone(requests_mock):
    requests_mock.get(f"{TRUELAYER}/cards", json={"results": [
        {"account_id": "a", "provider": {"display_name": "AMEX"}},
        {"account_id": "b", "provider": {"display_name": "AMEX"}},
    ]})
    for card_id, current in (("a", 100), ("b", 400)):
        requests_mock.get(f"{TRUELAYER}/cards/{card_id}/balance", json={"results": [{"current": current}]})
        requests_mock.get(f"{TRUELAYER}/cards/{card_id}/transactions/pending", json={"results": []})
    requests_mock.get(SETTLED_URL, json={"results": [_raw("t1", 300, time() - 2 * DAY)]})
    account = _account([_exclusion(card_id="b")])

    assert account.get_total_balance() == 20000  # 100 + (400 - 300)


def test_an_excluded_charge_cannot_put_the_card_below_zero(requests_mock):
    # The card was paid down after the charge, so less is owed than was excluded.
    _mock_card(requests_mock, current=100, settled=[_raw("t1", 300, time() - 2 * DAY)])
    assert _account([_exclusion()]).get_total_balance() == 0


@pytest.mark.parametrize("provider, counted", [("AMEX", True), ("LLOYDS", True), ("HALIFAX", True), ("BARCLAYCARD", False), ("NATWEST", False)])
def test_pending_charges_are_taken_off_only_where_the_balance_counts_them(requests_mock, provider, counted):
    when = int(time()) - DAY
    _mock_card(requests_mock, provider=provider, current=1000, pending=[_raw("p1", 300, when)])
    account = _account([_exclusion(transaction_id="p1", transaction_at=when, state=excl.PENDING)])

    account.get_total_balance()
    assert account.exclusion_outcomes[0].counted is counted


def test_pending_refunds_end_an_exclusion_only_when_pending_credits_count(requests_mock):
    when = int(time()) - 3 * DAY
    _mock_card(requests_mock, current=1300, pending=[_raw("r1", -300, when + DAY)], settled=[_raw("t1", 300, when)])

    counting = _account([_exclusion(transaction_at=when)])
    counting.get_total_balance()
    assert counting.exclusion_outcomes[0].end_reason == excl.REFUNDED

    switched_off = _account([_exclusion(transaction_at=when)], include_pending_credits=False)
    switched_off.get_total_balance()
    assert switched_off.exclusion_outcomes[0].end_reason is None


def test_card_provider_helpers():
    account = _account()
    assert account.counts_pending_charges({"provider": {"display_name": "HALIFAX"}})
    assert not account.counts_pending_credits({"provider": {"display_name": "HALIFAX"}})
    assert not account.counts_pending_charges({})
    assert TrueLayerAccount.card_provider({"provider": None}) is None
