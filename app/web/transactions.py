"""The Transactions page: recent card transactions, and excluding a charge from the
sync until it is refunded (see app.domain.exclusions)."""

import datetime
import logging
from time import time

from apscheduler.jobstores.base import JobLookupError
from flask import Blueprint, flash, redirect, render_template, request, url_for
from requests import RequestException

from app.domain import exclusions as excl
from app.extensions import db, scheduler
from app.models.account_repository import SqlAlchemyAccountRepository
from app.models.exclusion_repository import SqlAlchemyExclusionRepository

transactions_bp = Blueprint("transactions", __name__)

log = logging.getLogger("transactions")
account_repository = SqlAlchemyAccountRepository(db)
exclusion_repository = SqlAlchemyExclusionRepository(db)

# How far back the page lists transactions, and how long ended exclusions are shown.
LIST_DAYS = 30
RECENTLY_ENDED_DAYS = 14
# Refunds remembered as having ended an exclusion (matches the sync's retention).
CLAIMED_REFUND_DAYS = 90

UNAVAILABLE = "Couldn't load transactions from TrueLayer right now. Try again in a few minutes."
# The page never refreshes a connection's tokens itself: the sync holds its own copy,
# and refreshing behind its back would leave it with a used refresh token.
TOKEN_EXPIRED = (
    "Transactions will show once the next sync has refreshed this connection. "
    "Press Sync now on the home page, then try again."
)


def _token_usable(account) -> bool:
    return account.token_expiry is not None and account.token_expiry > time() + 60


def _card_label(card: dict) -> str:
    digits = card.get("partial_card_number")
    name = card.get("display_name") or "Card"
    return f"{name} ending {digits}" if digits else name


def _recent_transactions(account, card: dict, now: int, days: int) -> list:
    card_id = card["account_id"]
    pending = account.get_pending_transaction_details(card_id)
    settled = account.get_transactions(card_id, now - days * excl.DAY)
    return pending + settled


def _request_sync() -> None:
    """Run the sync straight away so the pot reflects the change, where possible."""
    try:
        scheduler.modify_job("sync_balance", next_run_time=datetime.datetime.now(datetime.UTC))
    except (JobLookupError, AttributeError, RuntimeError) as e:
        log.debug(f"Could not start a sync now; the next scheduled one will pick this up: {e}")


def _account(account_type: str):
    return next((a for a in account_repository.get_credit_accounts() if a.type == account_type), None)


@transactions_bp.route("/", methods=["GET"])
def index():
    now = int(time())
    accounts = account_repository.get_credit_accounts()
    icons = {a.type: a.auth_provider.icon_name for a in accounts}
    active = exclusion_repository.active()

    sections = []
    for account in accounts:
        account.exclusions = [e for e in active if e.account_type == account.type]
        section = {"type": account.type, "icon": account.auth_provider.icon_name, "rows": [], "error": None}
        sections.append(section)
        if not _token_usable(account):
            section["error"] = TOKEN_EXPIRED
            continue
        try:
            cards = account.get_cards()
            card_ids = [card["account_id"] for card in cards]
            for card in cards:
                transactions = _recent_transactions(account, card, now, LIST_DAYS)
                matched = excl.match_exclusions(account.exclusions_for_card(card["account_id"], card_ids), transactions)
                excluded_ids = {id(txn) for txn in matched.values()}
                counts_pending = account.counts_pending_charges(card)
                for txn in transactions:
                    excluded = id(txn) in excluded_ids
                    section["rows"].append({
                        "txn": txn,
                        "card_id": card["account_id"],
                        "card_label": _card_label(card) if len(cards) > 1 else None,
                        "excluded": excluded,
                        "can_exclude": txn.is_charge and not excluded and bool(txn.id) and (counts_pending or not txn.pending),
                        "wait_to_settle": txn.is_charge and not excluded and txn.pending and not counts_pending,
                    })
        except RequestException as e:
            log.warning(f"Could not list transactions for {account.type}: {e}")
            section["error"] = UNAVAILABLE
            section["rows"] = []
            continue
        section["rows"].sort(key=lambda row: (row["txn"].timestamp, row["txn"].pending), reverse=True)

    excluded = [
        {"item": e, "icon": icons.get(e.account_type), "can_extend": excl.extended_expiry(e, now) > e.expires_at}
        for e in active
    ]
    ended = [
        {"item": e, "icon": icons.get(e.account_type)}
        for e in exclusion_repository.ended_since(now - RECENTLY_ENDED_DAYS * excl.DAY)
    ]
    return render_template(
        "transactions/index.html",
        sections=sections,
        excluded=excluded,
        ended=ended,
        exclusion_days=excl.EXCLUSION_DAYS,
        list_days=LIST_DAYS,
        now=now,
    )


@transactions_bp.route("/exclude", methods=["POST"])
def exclude():
    back = redirect(url_for("transactions.index"))
    account_type = request.form.get("account_type", "")
    card_id = request.form.get("card_id", "")
    transaction_id = request.form.get("transaction_id", "")
    account = _account(account_type)
    if account is None:
        flash("Account not found", "error")
        return back
    if not _token_usable(account):
        flash(TOKEN_EXPIRED, "error")
        return back

    # Look the charge up again rather than trusting amounts from the form.
    now = int(time())
    try:
        cards = account.get_cards()
        card = next((c for c in cards if c["account_id"] == card_id), None)
        transactions = _recent_transactions(account, card, now, LIST_DAYS + 5) if card else []
    except RequestException as e:
        log.warning(f"Could not look up a transaction to exclude for {account.type}: {e}")
        flash(UNAVAILABLE, "error")
        return back
    txn = next((t for t in transactions if transaction_id and t.id == transaction_id), None)
    if txn is None:
        flash("That transaction isn't listed any more. Reload the page and try again.", "error")
        return back
    if not txn.is_charge:
        flash("Only charges can be excluded.", "error")
        return back
    if txn.pending and not account.counts_pending_charges(card):
        flash(f"{account.type} doesn't count a charge until it has settled, so exclude it once it has.", "error")
        return back

    account.exclusions = exclusion_repository.active(account.type)
    card_ids = [c["account_id"] for c in cards]
    if excl.match_exclusions(account.exclusions_for_card(card_id, card_ids), [txn]):
        flash("That charge is already excluded.")
        return back
    transaction_at = txn.timestamp or now
    expires_at = excl.new_expiry(now, transaction_at)
    if expires_at <= now:
        flash(f"Charges can only be excluded for {excl.MAX_EXCLUSION_AGE_DAYS} days after they're made.", "error")
        return back

    exclusion = excl.Exclusion(
        id=0,
        account_type=account.type,
        card_id=card_id,
        transaction_id=txn.id,
        provider_transaction_id=txn.provider_id,
        description=txn.description[:255],
        merchant_name=(txn.merchant_name or "")[:255] or None,
        amount=txn.amount,
        transaction_at=transaction_at,
        created_at=now,
        expires_at=expires_at,
        state=excl.PENDING if txn.pending else excl.SETTLED,
    )
    # A refund from the merchant that is already on the card (perhaps for another
    # order) would otherwise end the exclusion on the next sync.
    credits = [t for t in transactions if t.is_credit and (account.counts_pending_credits(card) or not t.pending)]
    claimed = exclusion_repository.refunded_since(account.type, now - CLAIMED_REFUND_DAYS * excl.DAY)
    earlier_refund = excl.find_refunds([exclusion], credits, claimed).get(0)
    if earlier_refund is not None:
        exclusion.refunds_after = max(
            c.timestamp for c in credits
            if excl.merchants_match([exclusion.description, exclusion.merchant_name], [c.description, c.merchant_name])
        )
    exclusion.id = None
    exclusion_repository.add(exclusion)
    _request_sync()

    ends = datetime.datetime.fromtimestamp(expires_at, tz=datetime.UTC)
    message = (
        f"Excluded £{txn.amount / 100:,.2f} at {excl.describe(txn)}: the pot won't cover it until a refund from the "
        f"same merchant arrives or it ends on {ends.day} {ends:%b}."
    )
    if earlier_refund is not None:
        message += (
            f" A £{-earlier_refund.amount / 100:,.2f} refund from them is already on the card; if it was for this "
            "charge, select Include again."
        )
    flash(message)
    return back


def _exclusion_from_form():
    try:
        exclusion = exclusion_repository.get(int(request.form.get("exclusion_id", "")))
    except ValueError:
        exclusion = None
    if exclusion is None or not exclusion.active:
        flash("That exclusion has already ended.", "error")
        return None
    return exclusion


@transactions_bp.route("/include", methods=["POST"])
def include():
    exclusion = _exclusion_from_form()
    if exclusion is not None:
        exclusion_repository.end(exclusion.id, excl.INCLUDED, int(time()))
        _request_sync()
        flash(
            f"£{exclusion.amount / 100:,.2f} at {excl.describe(exclusion)} is counted again; the pot will be "
            "topped up to cover it at the next sync."
        )
    return redirect(url_for("transactions.index"))


@transactions_bp.route("/extend", methods=["POST"])
def extend():
    exclusion = _exclusion_from_form()
    if exclusion is not None:
        expires_at = excl.extended_expiry(exclusion, int(time()))
        if expires_at <= exclusion.expires_at:
            flash(f"Charges can only be excluded for {excl.MAX_EXCLUSION_AGE_DAYS} days after they're made.", "error")
        else:
            exclusion_repository.set_expiry(exclusion.id, expires_at)
            ends = datetime.datetime.fromtimestamp(expires_at, tz=datetime.UTC)
            flash(f"{excl.describe(exclusion)} now stays excluded until {ends.day} {ends:%b}.")
    return redirect(url_for("transactions.index"))


@transactions_bp.app_template_filter("short_date")
def short_date(timestamp) -> str:
    if not timestamp:
        return ""
    moment = datetime.datetime.fromtimestamp(timestamp, tz=datetime.UTC)
    return f"{moment.day} {moment:%b %Y}" if moment.year != datetime.datetime.now(datetime.UTC).year else f"{moment.day} {moment:%b}"
