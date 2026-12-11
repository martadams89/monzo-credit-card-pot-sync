"""The Transactions page: recent card transactions, and excluding a charge from the
sync until it is refunded (see app.domain.exclusions)."""

import datetime
import logging
from time import time
from urllib.parse import parse_qsl

from apscheduler.jobstores.base import JobLookupError
from flask import Blueprint, flash, redirect, render_template, request, session, url_for
from requests import RequestException

from app import security
from app.domain import exclusions as excl
from app.extensions import db, scheduler
from app.models.account_repository import SqlAlchemyAccountRepository
from app.models.exclusion_repository import SqlAlchemyExclusionRepository

transactions_bp = Blueprint("transactions", __name__)

log = logging.getLogger("transactions")
account_repository = SqlAlchemyAccountRepository(db)
exclusion_repository = SqlAlchemyExclusionRepository(db)

# How far back the page can list transactions, and how long ended exclusions are shown.
PERIODS = {"7": "Last 7 days", "14": "Last 14 days", "30": "Last 30 days", "60": "Last 60 days"}
DEFAULT_PERIOD = "30"
RECENTLY_ENDED_DAYS = 14
# A charge is looked up again this far back when it is excluded: the longest period
# listed, with a margin for a page left open.
LOOKUP_DAYS = max(int(days) for days in PERIODS) + 5

# The list's filters. Searching, filtering and paging happen in the browser, so they
# need no further TrueLayer requests; they are kept in the query string so that the
# list looks the same after excluding a charge reloads the page.
SHOW = {
    "all": "All transactions",
    "charges": "Charges",
    "credits": "Payments & refunds",
    "pending": "Pending",
    "excluded": "Excluded",
}
SORTS = {"newest": "Newest first", "oldest": "Oldest first", "largest": "Largest first"}
PAGE_SIZE = 25
FILTER_PARAMS = ("days", "account", "q", "show", "sort", "page")
MAX_PARAM_LENGTH = 100
# Refunds remembered as having ended an exclusion (matches the sync's retention).
CLAIMED_REFUND_DAYS = 90

UNAVAILABLE = "Couldn't load transactions from TrueLayer right now. Try again in a few minutes."
# The page never refreshes a connection's tokens itself: the sync holds its own copy,
# and refreshing behind its back would leave it with a used refresh token.
TOKEN_EXPIRED = (
    "Transactions will show once the next sync has refreshed this connection. "
    "Press Sync now on the home page, then try again."
)


@transactions_bp.before_request
def _confirm_it_is_you():
    """With sign in on, the page and its changes need you to have confirmed it's you
    recently (see app.security), and stay unlocked while they're being used."""
    if request.endpoint == "transactions.lock" or not security.confirmation_required():
        return None
    if security.recently_confirmed():
        security.keep_confirmed()
        return None
    if request.method == "GET":
        session["next"] = request.full_path if request.query_string else request.path
    else:
        session["next"] = _list_url(request.form.get("back", ""))
        flash("Confirm it's you, then make the change again.", "error")
    return redirect(url_for("login.confirm"))


def _token_usable(account) -> bool:
    return account.token_expiry is not None and account.token_expiry > time() + 60


def _card_label(card: dict) -> str:
    digits = card.get("partial_card_number")
    name = card.get("display_name") or "Card"
    return f"{name} ending {digits}" if digits else name


def _filters(args) -> dict:
    """The list's filters from the query string, with unknown values reset."""
    filters = {key: (args.get(key) or "")[:MAX_PARAM_LENGTH] for key in FILTER_PARAMS}
    if filters["days"] not in PERIODS:
        filters["days"] = DEFAULT_PERIOD
    if filters["show"] not in SHOW:
        filters["show"] = "all"
    if filters["sort"] not in SORTS:
        filters["sort"] = "newest"
    filters["page"] = int(filters["page"]) if filters["page"].isdecimal() and int(filters["page"]) > 0 else 1
    return filters


def _list_url(query: str) -> str:
    """The Transactions page with the filters in `query`, the page's own query string
    as the browser last had it, so the list is unchanged after an exclusion."""
    params = {key: value[:MAX_PARAM_LENGTH] for key, value in parse_qsl(query[:1000]) if key in FILTER_PARAMS and value}
    return url_for("transactions.index", **params)


def _back():
    return redirect(_list_url(request.form.get("back", "")))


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
    filters = _filters(request.args)
    days = int(filters["days"])
    accounts = account_repository.get_credit_accounts()
    icons = {a.type: a.auth_provider.icon_name for a in accounts}
    several_accounts = len(accounts) > 1
    active = exclusion_repository.active()

    rows, errors, account_options = [], [], []
    # Exclusions whose charge is pending on a card that doesn't count pending
    # charges: they start taking it off once it settles.
    waiting: set = set()
    for account in accounts:
        account.exclusions = [e for e in active if e.account_type == account.type]
        option = {"value": account.type, "label": account.type, "cards": []}
        account_options.append(option)
        if not _token_usable(account):
            errors.append({"type": account.type, "icon": icons[account.type], "message": TOKEN_EXPIRED})
            continue
        try:
            account_rows = _account_rows(account, now, days, option, several_accounts, waiting)
        except RequestException as e:
            log.warning(f"Could not list transactions for {account.type}: {e}")
            errors.append({"type": account.type, "icon": icons[account.type], "message": UNAVAILABLE})
            option["cards"] = []
            continue
        rows += account_rows
    rows.sort(key=lambda row: (row["txn"].timestamp, row["txn"].pending), reverse=True)

    excluded = [
        {
            "item": e,
            "icon": icons.get(e.account_type),
            "can_extend": excl.extended_expiry(e, now) > e.expires_at,
            "waiting": e.id in waiting,
        }
        for e in active
    ]
    ended = [
        {"item": e, "icon": icons.get(e.account_type)}
        for e in exclusion_repository.ended_since(now - RECENTLY_ENDED_DAYS * excl.DAY)
    ]
    return render_template(
        "transactions/index.html",
        has_accounts=bool(accounts),
        rows=rows,
        errors=errors,
        account_options=account_options,
        show_account_filter=several_accounts or any(option["cards"] for option in account_options),
        several_accounts=several_accounts,
        excluded=excluded,
        excluded_total=sum(e.excluded_pence for e in active if e.state != excl.MISSING and e.id not in waiting),
        ended=ended,
        filters=filters,
        back=request.query_string.decode(errors="ignore"),
        periods=PERIODS,
        show_options=SHOW,
        sorts=SORTS,
        page_size=PAGE_SIZE,
        exclusion_days=excl.EXCLUSION_DAYS,
        days=days,
        now=now,
        locks=security.confirmation_required(),
        lock_minutes=security.CONFIRM_SECONDS // 60,
    )


def _account_rows(account, now: int, days: int, option: dict, several_accounts: bool, waiting: set) -> list:
    """The rows of one connection's transactions, adding its cards to its filter option
    when it has more than one, and to `waiting` the exclusions that start once their
    charge settles."""
    rows = []
    cards = account.get_cards()
    card_ids = [card["account_id"] for card in cards]
    for card in cards:
        card_id = card["account_id"]
        card_label = _card_label(card) if len(cards) > 1 else None
        card_key = f"{account.type}|{card_id}"
        if card_label:
            option["cards"].append({"value": card_key, "label": card_label})
        transactions = _recent_transactions(account, card, now, days)
        card_exclusions = account.exclusions_for_card(card_id, card_ids)
        matched = excl.match_exclusions(card_exclusions, transactions)
        by_transaction = {id(matched[e.id]): e for e in card_exclusions if e.id in matched}
        counts_pending = account.counts_pending_charges(card)
        waiting.update(e.id for e in card_exclusions if matched.get(e.id) and matched[e.id].pending and not counts_pending)
        for txn in transactions:
            exclusion = by_transaction.get(id(txn))
            excluded = exclusion is not None
            meta = [part for part in (
                "Pending" if txn.pending else None,
                account.type if several_accounts else None,
                card_label,
            ) if part]
            rows.append({
                "txn": txn,
                "account_type": account.type,
                "icon": account.auth_provider.icon_name if several_accounts else None,
                "card_id": card_id,
                "card_key": card_key,
                "meta": " · ".join(meta),
                "search": " ".join(filter(None, (
                    txn.description, txn.merchant_name, account.type, card_label, f"{abs(txn.amount) / 100:.2f}",
                ))).lower(),
                "excluded": excluded,
                "exclusion": exclusion,
                "can_exclude": txn.is_charge and not excluded and bool(txn.id),
                # Excluding works the same, but only takes it off once it settles.
                "starts_when_settled": txn.pending and not counts_pending,
            })
    return rows


@transactions_bp.route("/exclude", methods=["POST"])
def exclude():
    back = _back()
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
        transactions = _recent_transactions(account, card, now, LOOKUP_DAYS) if card else []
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
    try:
        partial = _partial_from_form(txn.amount)
    except ValueError as e:
        flash(str(e), "error")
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
        partial_amount=partial,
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
    if partial is None:
        message = f"Excluded £{txn.amount / 100:,.2f} at {excl.describe(txn)}: the pot won't cover it"
    else:
        message = (
            f"Excluded £{partial / 100:,.2f} of the £{txn.amount / 100:,.2f} at {excl.describe(txn)}: the pot covers "
            f"the other £{(txn.amount - partial) / 100:,.2f}"
        )
    message += f" until a refund from the same merchant arrives or it ends on {ends.day} {ends:%b}."
    if txn.pending and not account.counts_pending_charges(card):
        message += f" {account.type} doesn't count a charge until it settles, so it's taken off from then."
    if earlier_refund is not None:
        message += (
            f" A £{-earlier_refund.amount / 100:,.2f} refund from them is already on the card; if it was for this "
            "charge, select Include again."
        )
    flash(message)
    return _back()


def _partial_from_form(charge: int, required: bool = False) -> int | None:
    """The part of a charge to exclude, from the amount the pot should cover in the
    form ("cover", in pounds). Leaving it out excludes the whole charge."""
    text = request.form.get("cover", "").strip()
    if not text and not required:
        return None
    covered = excl.parse_pounds(text)
    if covered is None:
        raise ValueError("Enter how much the pot should cover in pounds, such as 32.99.")
    if covered >= charge:
        raise ValueError(f"The pot can cover up to less than the whole £{charge / 100:,.2f}; to cover all of it, include it again.")
    return excl.partial_amount(charge, covered)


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
    return _back()


@transactions_bp.route("/amount", methods=["POST"])
def amount():
    """Change how much of an excluded charge the pot covers."""
    exclusion = _exclusion_from_form()
    if exclusion is None:
        return _back()
    try:
        partial = _partial_from_form(exclusion.amount, required=True)
    except ValueError as e:
        flash(str(e), "error")
        return _back()
    exclusion_repository.set_partial_amount(exclusion.id, partial)
    _request_sync()
    charge = f"£{exclusion.amount / 100:,.2f}"
    if partial is None:
        flash(f"All of the {charge} at {excl.describe(exclusion)} is excluded now.")
    else:
        flash(
            f"The pot now covers £{(exclusion.amount - partial) / 100:,.2f} of the {charge} at {excl.describe(exclusion)}; "
            f"£{partial / 100:,.2f} stays excluded."
        )
    return _back()


@transactions_bp.route("/lock", methods=["POST"])
def lock():
    security.forget_confirmation()
    if security.confirmation_required():
        flash("Transactions is locked. You'll be asked to confirm it's you next time.")
    return redirect(url_for("home.index"))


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
    return _back()


@transactions_bp.app_template_filter("short_date")
def short_date(timestamp) -> str:
    if not timestamp:
        return ""
    moment = datetime.datetime.fromtimestamp(timestamp, tz=datetime.UTC)
    return f"{moment.day} {moment:%b %Y}" if moment.year != datetime.datetime.now(datetime.UTC).year else f"{moment.day} {moment:%b}"
