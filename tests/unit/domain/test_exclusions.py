"""Pure logic of excluded transactions (``app.domain.exclusions``)."""

import pytest

from app.domain import exclusions as excl
from app.domain.exclusions import CardTransaction, Exclusion

DAY = excl.DAY
NOW = 1_800_000_000


def _txn(id="t1", description="ASOS.COM LTD LONDON", amount=30000, timestamp=NOW - 2 * DAY, pending=False, **kwargs):
    return CardTransaction(id=id, card_id="card", description=description, amount=amount,
                           timestamp=timestamp, pending=pending, **kwargs)


def _exclusion(id=1, transaction_id="t1", description="ASOS.COM LTD LONDON", amount=30000,
               transaction_at=NOW - 2 * DAY, expires_at=NOW + 28 * DAY, state=excl.SETTLED, **kwargs):
    return Exclusion(id=id, account_type="American Express", card_id="card", transaction_id=transaction_id,
                     description=description, amount=amount, transaction_at=transaction_at,
                     created_at=transaction_at, expires_at=expires_at, state=state, **kwargs)


def _review(exclusions, pending=(), settled=(), counts_pending_charges=True, counts_pending_credits=True, **kwargs):
    return excl.review(list(exclusions), list(pending), None if settled is None else list(settled), now=NOW,
                       counts_pending_charges=counts_pending_charges,
                       counts_pending_credits=counts_pending_credits, **kwargs)


# --- parsing -------------------------------------------------------------------


def test_parse_transaction_reads_truelayer_fields():
    txn = excl.parse_transaction({
        "transaction_id": "abc",
        "normalised_provider_transaction_id": "stable",
        "timestamp": "2026-12-01T10:30:00+00:00",
        "description": "  ASOS.COM ",
        "amount": 123.45,
        "transaction_type": "DEBIT",
        "merchant_name": "ASOS",
    }, "card", pending=True)
    assert txn == CardTransaction(id="abc", card_id="card", description="ASOS.COM", amount=12345,
                                  timestamp=1796121000, pending=True, merchant_name="ASOS", provider_id="stable")
    assert txn.is_charge and not txn.is_credit


@pytest.mark.parametrize("raw, pence", [
    ({"amount": 12.5}, 1250),
    ({"amount": -12.5}, -1250),
    ({"amount": 12.5, "transaction_type": "CREDIT"}, -1250),
    ({"amount": -12.5, "transaction_type": "DEBIT"}, 1250),
    ({"amount": 1.1}, 110),  # float noise doesn't add a penny
])
def test_signed_pence(raw, pence):
    assert excl.signed_pence(raw) == pence


def test_parse_transaction_tolerates_missing_fields():
    txn = excl.parse_transaction({"amount": 5}, "card", pending=False)
    assert (txn.id, txn.description, txn.timestamp, txn.provider_id) == ("", "", 0, None)


@pytest.mark.parametrize("value, expected", [
    ("2026-12-01T00:00:00Z", 1796083200),
    ("2026-12-01T00:00:00", 1796083200),  # no zone: UTC
    ("2026-12-01", 1796083200),
    (None, 0),
    ("not a date", 0),
])
def test_parse_timestamp(value, expected):
    assert excl.parse_timestamp(value) == expected


# --- merchants -----------------------------------------------------------------


@pytest.mark.parametrize("text, key", [
    ("ASOS.COM LTD LONDON", "ASOS"),
    ("PAYPAL *ASOS", "ASOS"),
    ("The White Company", "WHITE"),
    ("www.next.co.uk", "NEXT"),
    ("123 456", "123"),
    ("", ""),
    (None, ""),
])
def test_merchant_key(text, key):
    assert excl.merchant_key(text) == key


@pytest.mark.parametrize("a, b, same", [
    ("ASOS.COM LTD", "ASOS REFUND", True),
    ("ASOS", "ASOSCOM LONDON", True),
    ("ASOS", "NEXT RETAIL", False),
    ("BA", "BAR 33", False),  # short names must match exactly
    ("BA", "BA.COM", True),
    ("", "ASOS", False),
    ("***", "ASOS", False),  # no name at all
])
def test_merchants_match(a, b, same):
    assert excl.merchants_match([a], [b]) is same


def test_merchants_match_uses_merchant_name_too():
    assert excl.merchants_match(["CRV*SHOP 123"], ["Refund", "ASOS"]) is False
    assert excl.merchants_match(["CRV*ASOS 123", None], ["Refund", "ASOS"]) is True


# --- matching an exclusion to its charge ----------------------------------------


def test_match_by_transaction_id():
    target = _txn(id="t1")
    assert excl.match_exclusions([_exclusion()], [_txn(id="other", amount=1), target]) == {1: target}


def test_match_by_provider_id_when_the_transaction_id_changes():
    settled = _txn(id="new", provider_id="stable", description="Something else")
    assert excl.match_exclusions([_exclusion(provider_transaction_id="stable")], [settled]) == {1: settled}


def test_pending_charge_matched_after_settling_under_a_new_id():
    settled = _txn(id="settled-1", description="ASOS.COM LONDON GB", timestamp=NOW)
    assert excl.match_exclusions([_exclusion(transaction_id="pending-1")], [settled]) == {1: settled}


@pytest.mark.parametrize("changes", [
    {"amount": 29999},
    {"description": "NEXT RETAIL"},
    {"timestamp": NOW - 2 * DAY - excl.MATCH_BEFORE - 1},
    {"timestamp": NOW - 2 * DAY + excl.MATCH_AFTER + 1},
    {"amount": -30000},  # a refund is never the charge
])
def test_no_match_for_a_different_charge(changes):
    assert excl.match_exclusions([_exclusion(transaction_id="gone")], [_txn(id="x", **changes)]) == {}


def test_identical_charges_excluded_separately_stay_separate():
    first, second = _txn(id="s1", timestamp=NOW - DAY), _txn(id="s2", timestamp=NOW - DAY + 60)
    exclusions = [_exclusion(id=1, transaction_id="p1"), _exclusion(id=2, transaction_id="p2", transaction_at=NOW - 2 * DAY + 60)]
    matches = excl.match_exclusions(exclusions, [first, second])
    assert {matches[1].id, matches[2].id} == {"s1", "s2"}


def test_id_match_wins_over_a_closer_lookalike():
    exact = _txn(id="t1", timestamp=NOW)
    lookalike = _txn(id="t2", timestamp=NOW - 2 * DAY)
    matches = excl.match_exclusions([_exclusion(id=1), _exclusion(id=2, transaction_id="p2")], [lookalike, exact])
    assert matches == {1: exact, 2: lookalike}


# --- refunds ---------------------------------------------------------------------


def _refund(id="r1", amount=-30000, timestamp=NOW - DAY, description="ASOS.COM LTD", **kwargs):
    return _txn(id=id, amount=amount, timestamp=timestamp, description=description, **kwargs)


def test_refund_from_the_merchant_ends_the_exclusion():
    refund = _refund()
    assert excl.find_refunds([_exclusion()], [refund], []) == {1: refund}


@pytest.mark.parametrize("refund", [
    _refund(description="NEXT RETAIL"),
    _refund(timestamp=NOW - 4 * DAY),  # before the charge
    _refund(amount=30000),  # a charge, not a refund
])
def test_unrelated_credits_do_not_end_an_exclusion(refund):
    assert excl.find_refunds([_exclusion()], [refund], []) == {}


def test_a_refund_ends_only_one_exclusion_preferring_the_exact_amount():
    older = _exclusion(id=1, amount=30000, transaction_at=NOW - 5 * DAY)
    exact = _exclusion(id=2, amount=5000, transaction_at=NOW - 3 * DAY)
    refund = _refund(amount=-5000)
    assert excl.find_refunds([older, exact], [refund], []) == {2: refund}


def test_without_an_exact_amount_the_oldest_exclusion_ends():
    older = _exclusion(id=1, transaction_at=NOW - 5 * DAY)
    newer = _exclusion(id=2, transaction_at=NOW - 3 * DAY)
    refund = _refund(amount=-1000)
    assert excl.find_refunds([newer, older], [refund], []) == {1: refund}


def test_a_refund_that_ended_an_earlier_exclusion_is_not_used_again():
    earlier = _exclusion(id=9, end_reason=excl.REFUNDED, ended_at=NOW, refund_transaction_id="r1",
                         refund_amount=30000, refund_at=NOW - DAY)
    assert excl.find_refunds([_exclusion()], [_refund(id="r1")], [earlier]) == {}
    # The same refund after it settled under a new id.
    assert excl.find_refunds([_exclusion()], [_refund(id="r1-settled", timestamp=NOW)], [earlier]) == {}
    # A second refund from the merchant still counts.
    second = _refund(id="r2", amount=-1000)
    assert excl.find_refunds([_exclusion()], [_refund(id="r1"), second], [earlier]) == {1: second}


def test_refunds_already_on_the_card_when_excluded_are_ignored():
    exclusion = _exclusion(refunds_after=NOW - DAY)
    assert excl.find_refunds([exclusion], [_refund(timestamp=NOW - DAY)], []) == {}
    later = _refund(id="r2", timestamp=NOW)
    assert excl.find_refunds([exclusion], [later], []) == {1: later}


# --- review ---------------------------------------------------------------------------


def test_settled_charge_is_taken_off():
    (outcome,) = _review([_exclusion()], settled=[_txn()])
    assert (outcome.state, outcome.counted, outcome.end_reason) == (excl.SETTLED, True, None)


def test_pending_charge_is_taken_off_only_where_pending_charges_count():
    exclusion = _exclusion(state=excl.PENDING)
    (counted,) = _review([exclusion], pending=[_txn(pending=True)])
    (not_counted,) = _review([exclusion], pending=[_txn(pending=True)], counts_pending_charges=False)
    assert (counted.state, counted.counted) == (excl.PENDING, True)
    assert (not_counted.state, not_counted.counted) == (excl.PENDING, False)


def test_charge_no_longer_on_the_card_is_not_taken_off():
    (outcome,) = _review([_exclusion(state=excl.PENDING)], pending=[], settled=[])
    assert (outcome.state, outcome.counted, outcome.end_reason) == (excl.MISSING, False, None)


@pytest.mark.parametrize("last_state, state, counted", [
    (excl.PENDING, excl.SETTLED, True),  # left the pending list: assumed settled
    (excl.SETTLED, excl.SETTLED, True),
    (excl.MISSING, excl.MISSING, False),
])
def test_unreadable_settled_transactions_keep_the_last_state(last_state, state, counted):
    (outcome,) = _review([_exclusion(state=last_state, transaction_id="p1")], pending=[], settled=None)
    assert (outcome.state, outcome.counted) == (state, counted)


def test_refund_ends_the_exclusion_and_stops_taking_it_off():
    refund = _refund()
    (outcome,) = _review([_exclusion()], settled=[_txn(), refund])
    assert (outcome.end_reason, outcome.refund, outcome.counted) == (excl.REFUNDED, refund, False)


def test_pending_refund_counts_only_where_pending_credits_count():
    refund = _refund(pending=True)
    (ended,) = _review([_exclusion()], pending=[refund], settled=[_txn()])
    (kept,) = _review([_exclusion()], pending=[refund], settled=[_txn()], counts_pending_credits=False)
    assert ended.end_reason == excl.REFUNDED
    assert (kept.end_reason, kept.counted) == (None, True)


def test_exclusion_expires_at_its_end_date():
    (outcome,) = _review([_exclusion(expires_at=NOW)], settled=[_txn()])
    assert (outcome.end_reason, outcome.counted) == (excl.EXPIRED, False)


# --- dates and wording ---------------------------------------------------------------


def test_new_expiry_is_thirty_days_capped_by_the_charge_age():
    assert excl.new_expiry(NOW, NOW - DAY) == NOW + 30 * DAY
    assert excl.new_expiry(NOW, NOW - 70 * DAY) == NOW + 10 * DAY


def test_extended_expiry_adds_thirty_days_up_to_the_cap():
    assert excl.extended_expiry(_exclusion(transaction_at=NOW, expires_at=NOW + 5 * DAY), NOW) == NOW + 35 * DAY
    # An exclusion that has already passed its end date extends from now.
    assert excl.extended_expiry(_exclusion(transaction_at=NOW, expires_at=NOW - DAY), NOW) == NOW + 30 * DAY
    capped = _exclusion(transaction_at=NOW - 60 * DAY, expires_at=NOW + 10 * DAY)
    assert excl.extended_expiry(capped, NOW) == NOW + 20 * DAY


def test_describe_prefers_the_merchant_name_and_shortens():
    assert excl.describe(_txn(merchant_name="ASOS")) == "ASOS"
    assert excl.describe(_txn(description="X" * 50)) == "X" * 39 + "…"
    assert excl.describe(_txn(description="")) == "the charge"


# --- part of a charge -------------------------------------------------------------------


@pytest.mark.parametrize("text, pence", [
    ("32.99", 3299), ("£32.99", 3299), (" £1,032.5 ", 103250), ("5", 500), ("0", 0), ("0.00", 0), (".5", 50),
    ("", None), (None, None), ("abc", None), ("-1", None), ("1.234", None), ("1e3", None), ("NaN", None), ("1.", None),
    ("Infinity", None), ("99999999", None),
])
def test_parse_pounds(text, pence):
    assert excl.parse_pounds(text) == pence


@pytest.mark.parametrize("charge, covered, partial", [(5999, 3299, 2700), (5999, 0, None), (5999, 5998, 1)])
def test_partial_amount_leaves_the_pot_covering_what_was_asked(charge, covered, partial):
    assert excl.partial_amount(charge, covered) == partial


@pytest.mark.parametrize("covered", [5999, 6000, -1])
def test_partial_amount_cannot_cover_the_whole_charge_or_less_than_nothing(covered):
    with pytest.raises(ValueError):
        excl.partial_amount(5999, covered)


def test_excluded_and_covered_pence():
    whole = Exclusion(1, "A", "c", "t", "ASOS", 5999, 0, 0, 1)
    part = Exclusion(2, "A", "c", "t", "ASOS", 5999, 0, 0, 1, partial_amount=2700)
    assert (whole.excluded_pence, whole.covered_pence) == (5999, 0)
    assert (part.excluded_pence, part.covered_pence) == (2700, 3299)
