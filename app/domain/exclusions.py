"""Excluded transactions: card charges the user doesn't want the pot to cover yet.

A typical case is an order that will probably be returned. While a charge is
excluded its amount is taken off the card's balance, so the sync neither moves
money into the pot for it nor keeps money there that was already moved.

An exclusion is only taken off while its charge is actually counted in the card
balance (pending on a provider whose balance includes pending charges, or
settled). A pending charge that disappears, because it settled under a new
transaction id that isn't found yet or was cancelled, stops being deducted
rather than leaving the pot short.

An exclusion ends by itself, erring on the side of funding the pot:

- when a refund from the same merchant arrives on the card (a partial refund ends
  it too, so whatever was kept is covered), or
- when it reaches its end date.

The user can also include the charge again or extend the end date.

This module is pure logic. Fetching transactions lives on ``TrueLayerAccount`` and
persistence in ``app.models.exclusion_repository``.
"""

import datetime
import re
from dataclasses import dataclass
from decimal import Decimal

DAY = 86400
# How long an exclusion lasts unless it is ended sooner, and how much "Extend" adds.
EXCLUSION_DAYS = 30
# Never exclude a charge for longer than this after it was made: by then it is on a
# statement that has to be paid. It also keeps every excluded charge within the
# transaction history providers let us read (about 90 days).
MAX_EXCLUSION_AGE_DAYS = 80
HISTORY_DAYS = 89

# A charge can be listed under a new id once it settles, dated a little before
# (time zones) or a few days after the pending one.
MATCH_BEFORE = 3 * DAY
MATCH_AFTER = 10 * DAY

# Exclusion states, as last seen by the sync.
PENDING = "pending"
SETTLED = "settled"
MISSING = "missing"

# Why an exclusion ended.
REFUNDED = "refunded"
EXPIRED = "expired"
INCLUDED = "included"

# An amount in pounds as typed: digits with up to two decimal places.
_POUNDS = re.compile(r"(\d+(\.\d{1,2})?|\.\d{1,2})")

# Leading words that say how a payment was taken rather than who it was paid to,
# e.g. "PAYPAL *ASOS" or "SQ *COFFEE SHOP".
_NOISE_WORDS = {"THE", "WWW", "PAYPAL", "PP", "SQ", "SUMUP", "IZ", "ZETTLE", "SP", "CRV"}


@dataclass
class CardTransaction:
    """A card transaction from TrueLayer, in whole pence: charges are positive and
    refunds and payments negative."""

    id: str
    card_id: str
    description: str
    amount: int
    timestamp: int
    pending: bool
    merchant_name: str | None = None
    # TrueLayer's id that stays the same across requests, where it gives one.
    provider_id: str | None = None

    @property
    def is_charge(self) -> bool:
        return self.amount > 0

    @property
    def is_credit(self) -> bool:
        return self.amount < 0


@dataclass
class Exclusion:
    id: int | None
    account_type: str
    card_id: str
    transaction_id: str
    description: str
    amount: int
    transaction_at: int
    created_at: int
    expires_at: int
    state: str = SETTLED
    merchant_name: str | None = None
    provider_transaction_id: str | None = None
    ended_at: int | None = None
    end_reason: str | None = None
    refund_transaction_id: str | None = None
    refund_amount: int | None = None
    refund_at: int | None = None
    # Refunds from the merchant made up to this time were already on the card when
    # the charge was excluded (perhaps for another order), so they don't end it.
    refunds_after: int | None = None
    # Pence left out when only part of the charge is excluded (the pot covers the
    # rest); None leaves out all of it. ``amount`` stays the whole charge, which is
    # what the charge is recognised by once it settles.
    partial_amount: int | None = None

    @property
    def active(self) -> bool:
        return self.ended_at is None

    @property
    def excluded_pence(self) -> int:
        """What is taken off the card balance while the charge is counted in it."""
        return self.amount if self.partial_amount is None else self.partial_amount

    @property
    def covered_pence(self) -> int:
        """The part of the charge the pot still covers."""
        return self.amount - self.excluded_pence


@dataclass
class Outcome:
    """What one sync found for an exclusion."""

    exclusion: Exclusion
    # Where its charge is now: PENDING, SETTLED or MISSING.
    state: str
    # Whether its amount was taken off the card balance.
    counted: bool
    # The transaction it was matched to, if found.
    transaction: CardTransaction | None = None
    # The card it was found on, when that is not the card it was recorded against
    # (a reconnected card can get a new id).
    card_id: str | None = None
    end_reason: str | None = None
    refund: CardTransaction | None = None


def signed_pence(txn: dict) -> int:
    """A TrueLayer card transaction amount in whole pence, charge-positive.

    Charges add to what is owed and must be positive; refunds and payments
    reduce it and must be negative. The sign normally comes from the amount
    itself, but where the provider labels the transaction DEBIT or CREDIT that
    label wins, so a credit reported with a positive amount is not counted as a
    charge (and vice versa).
    """
    # round() rather than ceil(): ceil turns float noise such as 1.1 * 100 ==
    # 110.00000000000001 into an extra penny, and rounds charges and credits in
    # opposite directions.
    pence = round(float(txn["amount"]) * 100)
    transaction_type = str(txn.get("transaction_type") or "").upper()
    if transaction_type == "CREDIT":
        pence = -abs(pence)
    elif transaction_type == "DEBIT":
        pence = abs(pence)
    return pence


def parse_timestamp(value) -> int:
    """Epoch seconds from a TrueLayer timestamp; 0 when it is missing or unreadable."""
    try:
        parsed = datetime.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return int(parsed.timestamp())


def parse_transaction(txn: dict, card_id: str, pending: bool) -> CardTransaction:
    provider_id = txn.get("normalised_provider_transaction_id") or txn.get("provider_transaction_id")
    return CardTransaction(
        id=str(txn.get("transaction_id") or ""),
        card_id=card_id,
        description=str(txn.get("description") or "").strip(),
        amount=signed_pence(txn),
        timestamp=parse_timestamp(txn.get("timestamp")),
        pending=pending,
        merchant_name=txn.get("merchant_name") or None,
        provider_id=str(provider_id) if provider_id else None,
    )


def merchant_key(text: str | None) -> str:
    """The word that names a merchant, e.g. "ASOS" for "ASOS.COM LTD LONDON"."""
    words = re.findall(r"[A-Z0-9]+", (text or "").upper())
    named = [w for w in words if w not in _NOISE_WORDS and not w.isdigit()]
    return (named or words or [""])[0]


def _keys_match(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if len(a) < 3 or len(b) < 3:
        return a == b
    # "ASOS" and "ASOSCOM" are the same merchant written two ways.
    return a.startswith(b) or b.startswith(a)


def merchants_match(names_a, names_b) -> bool:
    """Whether any name in one list looks like the same merchant as any in the other."""
    keys_a = {merchant_key(n) for n in names_a if n}
    keys_b = {merchant_key(n) for n in names_b if n}
    return any(_keys_match(a, b) for a in keys_a for b in keys_b)


def _names(item) -> list:
    return [item.description, item.merchant_name]


def _same_ids(exclusion: Exclusion, txn: CardTransaction) -> bool:
    if exclusion.transaction_id and txn.id == exclusion.transaction_id:
        return True
    return bool(exclusion.provider_transaction_id) and txn.provider_id == exclusion.provider_transaction_id


def _looks_like(exclusion: Exclusion, txn: CardTransaction) -> bool:
    return (
        txn.amount == exclusion.amount
        and exclusion.transaction_at - MATCH_BEFORE <= txn.timestamp <= exclusion.transaction_at + MATCH_AFTER
        and merchants_match(_names(exclusion), _names(txn))
    )


def match_exclusions(exclusions: list, transactions: list) -> dict:
    """Pair each exclusion with the charge it was made for, wherever it is now.

    A charge usually gets a new transaction id when it moves from pending to
    settled, so an exclusion matches by id first, then by amount, merchant and
    date. Each transaction pairs with at most one exclusion, so two identical
    charges excluded separately stay separate. Returns {exclusion.id: transaction}.
    """
    charges = [t for t in transactions if t.is_charge]
    matches: dict = {}
    taken: set = set()
    for exclusion in exclusions:
        for index, txn in enumerate(charges):
            if index not in taken and _same_ids(exclusion, txn):
                matches[exclusion.id] = txn
                taken.add(index)
                break
    for exclusion in sorted(exclusions, key=lambda e: e.transaction_at):
        if exclusion.id in matches:
            continue
        candidates = [
            (abs(txn.timestamp - exclusion.transaction_at), index)
            for index, txn in enumerate(charges)
            if index not in taken and _looks_like(exclusion, txn)
        ]
        if candidates:
            _, index = min(candidates)
            matches[exclusion.id] = charges[index]
            taken.add(index)
    return matches


def _already_claimed(credit: CardTransaction, claimed: list) -> bool:
    """Whether a refund already ended an earlier exclusion. A pending refund gets a
    new id once it settles, so it is also recognised by amount, merchant and date."""
    for earlier in claimed:
        if earlier.refund_transaction_id and credit.id == earlier.refund_transaction_id:
            return True
        if (
            earlier.refund_amount is not None
            and earlier.refund_at is not None
            and -credit.amount == earlier.refund_amount
            and abs(credit.timestamp - earlier.refund_at) <= MATCH_AFTER
            and merchants_match(_names(earlier), _names(credit))
        ):
            return True
    return False


def find_refunds(exclusions: list, credits: list, claimed: list) -> dict:
    """Find refunds that end exclusions: a credit from the same merchant made no
    earlier than the charge, that wasn't already on the card when the charge was
    excluded and hasn't ended another exclusion. A refund for the exact amount goes
    to that charge, otherwise to the oldest one. Returns {exclusion.id: refund}."""
    found: dict = {}
    for credit in sorted((c for c in credits if c.is_credit), key=lambda c: c.timestamp):
        if _already_claimed(credit, claimed):
            continue
        candidates = [
            e for e in exclusions
            if e.id not in found
            and credit.timestamp >= e.transaction_at - DAY
            and (e.refunds_after is None or credit.timestamp > e.refunds_after)
            and merchants_match(_names(e), _names(credit))
        ]
        if not candidates:
            continue
        exact = [e for e in candidates if e.amount == -credit.amount]
        chosen = min(exact or candidates, key=lambda e: e.transaction_at)
        found[chosen.id] = credit
    return found


def review(
    exclusions: list,
    pending: list,
    settled: list | None,
    *,
    now: int,
    counts_pending_charges: bool,
    counts_pending_credits: bool,
    claimed: list = (),
) -> list:
    """Work out, for one card, which exclusions to take off its balance and which
    have ended.

    ``settled`` is None when the settled transactions couldn't be read; each
    exclusion then keeps the state it had last time, with one that has left the
    pending list assumed to have settled.
    """
    transactions = list(pending) + list(settled or [])
    matches = match_exclusions(exclusions, transactions)
    credits = [t for t in settled or [] if t.is_credit]
    if counts_pending_credits:
        credits += [t for t in pending if t.is_credit]
    refunds = find_refunds(exclusions, credits, list(claimed))

    outcomes = []
    for exclusion in exclusions:
        txn = matches.get(exclusion.id)
        if txn is not None:
            state = PENDING if txn.pending else SETTLED
        elif settled is None:
            state = MISSING if exclusion.state == MISSING else SETTLED
        else:
            state = MISSING
        counted = state == SETTLED or (state == PENDING and counts_pending_charges)
        outcome = Outcome(exclusion, state, counted, txn)
        if exclusion.id in refunds:
            outcome.end_reason, outcome.refund, outcome.counted = REFUNDED, refunds[exclusion.id], False
        elif now >= exclusion.expires_at:
            outcome.end_reason, outcome.counted = EXPIRED, False
        outcomes.append(outcome)
    return outcomes


def parse_pounds(text) -> int | None:
    """Whole pence from an amount typed in pounds, such as "32.99", "£1,032" or
    "5". None for anything else, including negative amounts and fractions of a penny."""
    cleaned = str(text or "").strip().replace("£", "").replace(",", "").replace(" ", "")
    if not _POUNDS.fullmatch(cleaned):
        return None
    pounds = Decimal(cleaned)
    return int(pounds * 100) if pounds <= 10_000_000 else None


def partial_amount(charge: int, covered: int) -> int | None:
    """The ``partial_amount`` that leaves the pot covering ``covered`` pence of a
    ``charge``: None (all of it left out) when it covers nothing."""
    if not 0 <= covered < charge:
        raise ValueError("the pot can cover from nothing up to less than the whole charge")
    return charge - covered if covered else None


def new_expiry(now: int, transaction_at: int) -> int:
    return min(now + EXCLUSION_DAYS * DAY, transaction_at + MAX_EXCLUSION_AGE_DAYS * DAY)


def extended_expiry(exclusion: Exclusion, now: int) -> int:
    return min(
        max(exclusion.expires_at, now) + EXCLUSION_DAYS * DAY,
        exclusion.transaction_at + MAX_EXCLUSION_AGE_DAYS * DAY,
    )


def describe(item) -> str:
    """A short merchant name for messages."""
    text = item.merchant_name or item.description or "the charge"
    return text if len(text) <= 40 else text[:39].rstrip() + "…"
