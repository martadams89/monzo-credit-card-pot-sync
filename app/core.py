"""
Core Sync Process Overview:

SECTION 1: INITIALIZATION AND CONNECTION VALIDATION
    - Retrieve and validate the Monzo account.
    - Refresh token if necessary and ping the connection.

SECTION 2: RETRIEVE AND VALIDATE CREDIT ACCOUNTS
    - Retrieve credit card connections.
    - Refresh tokens and validate health.
    - Remove accounts with auth issues.

SECTION 3: CALCULATE BALANCE DIFFERENTIALS PER POT
    - Build a mapping of pots with their live balance minus credit card balances.
    - Card balances leave out excluded transactions; exclusions that a refund or
      their end date has ended are saved and the user is told.

SECTION 4: REFRESH PERSISTED ACCOUNT DATA
    - Reload each credit account's persisted fields (cooldown, prev_balance).

SECTION 5: EXPIRED COOLDOWN CHECK
    - For accounts with an expired cooldown, compute the shortfall.
      Branch: If shortfall exists, deposit it and clear cooldown; otherwise, simply clear cooldown.

SECTION 6: PER-ACCOUNT BALANCE ADJUSTMENT PROCESSING (DEPOSIT / WITHDRAWAL)
    - Process each credit account sequentially:
         (a) OVERRIDE BRANCH: If override flag is enabled and cooldown is active,
             deposit the difference immediately if card balance > previous balance.
         (b) STANDARD ADJUSTMENT: Compare live card vs. pot balance.
             – Deposit if card > pot.
             – Withdraw if card < pot.
             – Do nothing if equal.

SECTION 7: UPDATE BASELINE PERSISTENCE
    - For each account, if a confirmed change is detected (card balance ≠ previous balance) and not in cooldown,
      update the persisted baseline with the current card balance.
"""

import datetime  # Needed for human-readable time conversions
import logging
from time import time
from urllib.parse import quote, urlparse

from requests import RequestException
from sqlalchemy.exc import NoResultFound, SQLAlchemyError

from app import sync_status
from app.config import Config
from app.domain import exclusions as excl
from app.domain.accounts import MonzoAccount, TrueLayerAccount
from app.domain.settings import Setting
from app.errors import AuthException
from app.extensions import db, scheduler
from app.models.account_repository import SqlAlchemyAccountRepository
from app.models.exclusion_repository import SqlAlchemyExclusionRepository
from app.models.setting_repository import SqlAlchemySettingRepository
from app.utils.sync_log import record_sync_run

log = logging.getLogger("core")
account_repository = SqlAlchemyAccountRepository(db)
settings_repository = SqlAlchemySettingRepository(db)
exclusion_repository = SqlAlchemyExclusionRepository(db)

# Remind the user to reconnect a card (or Monzo) this long before its consent
# expires, at most once a day.
CONSENT_REMINDER_DAYS = 7
CONSENT_REMINDER_INTERVAL = 24 * 3600

# Tell the user once a card has been skipped this long because its balance can't be
# read, so a card the sync keeps skipping doesn't go unnoticed.
BALANCE_UNAVAILABLE_NOTIFY_AFTER = 24 * 3600

# How long ended exclusions are kept: shown on the Transactions page for a while,
# and remembered so the refund that ended one can't end another.
ENDED_EXCLUSION_RETENTION = 90 * 86400


def _app_link(path: str) -> str | None:
    """A link into Pot Sync for a notification to open when tapped, or None when the
    app's address (POT_SYNC_LOCAL_URL) is localhost and so can't be opened on a phone."""
    base = Config.LOCAL_URL.rstrip("/")
    if (urlparse(base).hostname or "localhost") in ("localhost", "127.0.0.1", "::1"):
        return None
    return base + path


def _check_consent_expiry(account, expires_at, monzo_account) -> None:
    """Record when a connection's consent expires and remind the user to reconnect it."""
    if expires_at is None:
        return
    if expires_at != account.consent_expires_at:
        account_repository.set_consent_expiry(account.type, expires_at)
        account.consent_expires_at = expires_at
    now = int(time())
    remaining = expires_at - now
    if remaining > CONSENT_REMINDER_DAYS * 86400 or monzo_account is None:
        return
    last_sent = account.consent_reminder_sent_at
    if last_sent is not None and now - last_sent < CONSENT_REMINDER_INTERVAL:
        return
    expiry_date = datetime.datetime.fromtimestamp(expires_at, tz=datetime.UTC).strftime("%d %b")
    if remaining > 0:
        log.warning(f"{account.type} connection expires on {expiry_date}; reminding the user to reconnect")
        title = f"Reconnect {account.type} by {expiry_date}"
    else:
        log.warning(f"{account.type} connection expired on {expiry_date}")
        title = f"{account.type} needs reconnecting"
    link = _app_link(f"/accounts/reconnect/{quote(account.type)}")
    try:
        monzo_account.send_notification(
            title,
            "Tap to reconnect and keep your pot in sync." if link
            else "Open Pot Sync, go to Accounts and press Reconnect to keep your pot in sync.",
            url=link,
        )
        account_repository.mark_consent_reminder_sent(account.type, now)
        account.consent_reminder_sent_at = now
    except Exception as e:  # noqa: BLE001 - a failed reminder must not stop the sync
        log.error(f"Failed to send the reconnect reminder for {account.type}: {e}")


def _record_balance_unavailable(credit_account, monzo_account) -> None:
    """Note that a card is being skipped because its balance can't be read, and tell
    the user once it has been skipped for BALANCE_UNAVAILABLE_NOTIFY_AFTER."""
    now = int(time())
    if credit_account.balance_unavailable_since is None:
        credit_account.balance_unavailable_since = now
        account_repository.set_balance_unavailable(credit_account.type, now, None)
    unavailable_for = now - credit_account.balance_unavailable_since
    if (
        monzo_account is None
        or credit_account.balance_unavailable_notified_at is not None
        or unavailable_for < BALANCE_UNAVAILABLE_NOTIFY_AFTER
    ):
        return
    hours = unavailable_for // 3600
    log.warning(f"{credit_account.type} balance has been unavailable for {hours} hours; telling the user")
    try:
        monzo_account.send_notification(
            f"{credit_account.type} isn't syncing",
            f"Its balance hasn't been available for {hours} hours, so its pot isn't being kept "
            "in sync. Pot Sync keeps retrying; the Logs page shows the error.",
            url=_app_link("/logs/"),
        )
        account_repository.set_balance_unavailable(credit_account.type, credit_account.balance_unavailable_since, now)
        credit_account.balance_unavailable_notified_at = now
    except Exception as e:  # noqa: BLE001 - a failed notification must not stop the sync
        log.error(f"Failed to send the balance notification for {credit_account.type}: {e}")


def _record_balance_available(credit_account, monzo_account) -> None:
    """Clear a card's unavailable balance once it can be read again, and tell the user
    it is syncing again if they were told it had stopped."""
    if credit_account.balance_unavailable_since is None:
        return
    log.info(f"{credit_account.type} card balance is available again")
    notified = credit_account.balance_unavailable_notified_at is not None
    account_repository.set_balance_unavailable(credit_account.type, None, None)
    credit_account.balance_unavailable_since = None
    credit_account.balance_unavailable_notified_at = None
    if not notified:
        return
    try:
        monzo_account.send_notification(
            f"{credit_account.type} is syncing again",
            "Its balance is available again, so its pot will be brought back in sync.",
        )
    except Exception as e:  # noqa: BLE001 - a failed notification must not stop the sync
        log.error(f"Failed to send the balance notification for {credit_account.type}: {e}")


def _load_exclusions(credit_accounts) -> None:
    """Give each card connection its excluded transactions for this run."""
    now = int(time())
    try:
        exclusion_repository.purge_ended(now - ENDED_EXCLUSION_RETENTION)
        for credit_account in credit_accounts:
            credit_account.exclusions = exclusion_repository.active(credit_account.type)
            credit_account.claimed_refunds = exclusion_repository.refunded_since(
                credit_account.type, now - ENDED_EXCLUSION_RETENTION
            )
    except SQLAlchemyError as e:
        db.session.rollback()
        log.error(f"Could not load excluded transactions; syncing without them: {e}")


def _pounds(pence: int) -> str:
    return f"£{pence / 100:,.2f}"


def _exclusion_ended_message(credit_account, outcome) -> tuple[str, str]:
    exclusion = outcome.exclusion
    merchant = excl.describe(exclusion)
    amount = _pounds(exclusion.amount)
    if exclusion.partial_amount is None:
        what = f"The {amount} charge you excluded on {credit_account.type}"
    else:
        what = f"The {_pounds(exclusion.excluded_pence)} you excluded from a {amount} charge on {credit_account.type}"
    if outcome.end_reason == excl.REFUNDED:
        refunded = -outcome.refund.amount
        if refunded >= exclusion.amount:
            return (
                f"{merchant} refund arrived",
                f"{what} has been refunded, so it no longer needs excluding.",
            )
        return (
            f"{merchant} refund arrived",
            (
                f"{_pounds(refunded)} of the {amount} charge at {merchant} has been refunded, so it's no longer excluded. "
                f"The other {_pounds(exclusion.amount - refunded)} is counted again, so the pot will cover it."
            ),
        )
    return (
        f"{merchant} is counted again",
        (
            f"{what} has reached its end date, so the pot will be topped up to cover "
            f"{'it' if exclusion.partial_amount is None else 'all of it'}. "
            "Exclude it again on the Transactions page if you're still waiting for a refund."
        ),
    )


def _save_exclusion_outcomes(credit_account, monzo_account) -> None:
    """Record what the latest card balance found for each excluded transaction: where
    its charge is now, and whether a refund or its end date has ended it."""
    if not credit_account.exclusion_outcomes:
        return
    now = int(time())
    ended = set()
    for outcome in credit_account.exclusion_outcomes:
        exclusion = outcome.exclusion
        try:
            if outcome.end_reason:
                exclusion_repository.end(exclusion.id, outcome.end_reason, now, refund=outcome.refund)
            elif (
                outcome.state != exclusion.state
                or outcome.card_id
                or (outcome.transaction is not None and outcome.transaction.id != exclusion.transaction_id)
            ):
                exclusion_repository.record_seen(exclusion.id, outcome.state, outcome.transaction, outcome.card_id)
                exclusion.state = outcome.state
                if outcome.transaction is not None and outcome.transaction.id:
                    exclusion.transaction_id = outcome.transaction.id
                if outcome.card_id:
                    exclusion.card_id = outcome.card_id
        except SQLAlchemyError as e:
            db.session.rollback()
            log.error(f"Could not save excluded transaction {exclusion.id} for {credit_account.type}: {e}")
            continue
        if not outcome.end_reason:
            continue
        ended.add(exclusion.id)
        exclusion.ended_at, exclusion.end_reason = now, outcome.end_reason
        if outcome.end_reason == excl.REFUNDED:
            # The rest of this run must see the refund as used, or it would end
            # another exclusion the next time the balance is worked out.
            exclusion.refund_transaction_id = outcome.refund.id
            exclusion.refund_amount = -outcome.refund.amount
            exclusion.refund_at = outcome.refund.timestamp
            credit_account.claimed_refunds.append(exclusion)
            log.info(
                f"{credit_account.type}: a refund of {_pounds(-outcome.refund.amount)} from {excl.describe(exclusion)} "
                f"arrived; the {_pounds(exclusion.amount)} charge it excluded {_pounds(exclusion.excluded_pence)} of is counted again"
            )
        else:
            log.info(
                f"{credit_account.type}: the {_pounds(exclusion.excluded_pence)} excluded from a {_pounds(exclusion.amount)} charge at {excl.describe(exclusion)} "
                "reached its end date and is counted again"
            )
        title, message = _exclusion_ended_message(credit_account, outcome)
        try:
            monzo_account.send_notification(title, message, url=_app_link("/transactions/"))
        except Exception as e:  # noqa: BLE001 - a failed notification must not stop the sync
            log.error(f"Failed to send the excluded transaction notification for {credit_account.type}: {e}")
    credit_account.exclusions = [e for e in credit_account.exclusions if e.id not in ended]


def _snapshot_status(monzo_account, credit_accounts) -> None:
    """Save each card's latest figures for the home page dashboard."""
    pots = {}
    for selection in ("personal", "joint", "business"):
        try:
            for pot in monzo_account.get_pots(selection):
                pots.setdefault(pot["id"], pot)
        except Exception as e:  # noqa: BLE001 - not every Monzo user has joint/business accounts
            log.debug(f"No {selection} pots for the dashboard: {e}")
    accounts = []
    for credit_account in credit_accounts:
        try:
            card_balance = credit_account.get_total_balance(force_refresh=False)
        except Exception:  # noqa: BLE001 - keep the rest of the snapshot
            card_balance = None
        pot = pots.get(credit_account.pot_id) or {}
        accounts.append({
            "type": credit_account.type,
            "provider": credit_account.provider_type,
            "icon": credit_account.auth_provider.icon_name,
            "card_balance": card_balance,
            "pot_id": credit_account.pot_id,
            "pot_name": pot.get("name"),
            "pot_balance": pot.get("balance"),
            "cooldown_until": credit_account.cooldown_until,
            "consent_expires_at": credit_account.consent_expires_at,
            "excluded": credit_account.excluded_amount,
        })
    sync_status.save(accounts, time())


def _setting_enabled(key: str) -> bool:
    """Read an on/off setting. Values saved from the settings page are "True"/"False"
    (returned as booleans), but the defaults written on first start are stored as "1"."""
    value = settings_repository.get(key)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "on", "yes")


def sync_balance():
    # Record this run's log output in the sync log history shown in the web UI.
    with scheduler.app.app_context(), record_sync_run():
        _sync_balance()


def _sync_balance():
    with scheduler.app.app_context():
        # --------------------------------------------------------------------
        # SECTION 1: INITIALIZATION AND CONNECTION VALIDATION
        # --------------------------------------------------------------------
        try:
            log.info("Retrieving Monzo connection")
            monzo_account: MonzoAccount = account_repository.get_monzo_account()
            log.info("Checking if Monzo access token needs refreshing")
            if (monzo_account.is_token_within_expiry_window()):
                monzo_account.refresh_access_token()
                account_repository.save(monzo_account)
            log.info("Pinging Monzo connection to verify health")
            monzo_account.ping()
            log.info("Monzo connection is healthy")
            _check_consent_expiry(monzo_account, monzo_account.consent_expires_at, monzo_account)
        except NoResultFound:
            log.error("No Monzo connection configured; sync will not run")
            monzo_account = None
        except AuthException:
            log.error("Monzo connection authentication failed; deleting configuration and aborting sync")
            account_repository.delete(monzo_account.type)
            monzo_account = None

        # --------------------------------------------------------------------
        # SECTION 2: RETRIEVE AND VALIDATE CREDIT ACCOUNTS
        # --------------------------------------------------------------------
        log.info("Retrieving credit card connections")
        credit_accounts: list[TrueLayerAccount] = account_repository.get_credit_accounts()
        log.info(f"Retrieved {len(credit_accounts)} credit card connection(s)")
        # Connections that fail their health check are left out of this run: a revoked
        # one is deleted below, and an unavailable provider is retried on the next run.
        unhealthy_accounts = []
        for credit_account in credit_accounts:
            try:
                log.info(f"Checking if {credit_account.type} access token needs refreshing")
                if credit_account.is_token_within_expiry_window():
                    credit_account.refresh_access_token()
                    account_repository.save(credit_account)
                log.info(f"Checking health of {credit_account.type} connection")
                consent_expires_at = credit_account.ping()
                log.info(f"{credit_account.type} connection is healthy")
                _check_consent_expiry(credit_account, consent_expires_at, monzo_account)
            except AuthException as e:
                details = getattr(e, 'details', {})
                description = details.get('error_description', '')
                unhealthy_accounts.append(credit_account)
                if "currently unavailable" in description or details.get('error') == 'provider_error':
                    log.info(f"Service provider for {credit_account.type} is currently unavailable, will retry later.")
                    _record_balance_unavailable(credit_account, monzo_account)
                else:
                    if monzo_account is not None:
                        monzo_account.send_notification(
                            f"{credit_account.type} Pot Sync Access Expired",
                            "Reconnect the account(s) on your Monzo Credit Card Pot Sync portal to resume sync",
                        )
                    account_repository.delete(credit_account.type)
        credit_accounts = [account for account in credit_accounts if account not in unhealthy_accounts]
        _load_exclusions(credit_accounts)

        if (monzo_account is None or len(credit_accounts) == 0):
            log.info("Either Monzo connection is invalid, or there are no valid credit card connections; exiting sync loop")
            return

        # --------------------------------------------------------------------
        # SECTION 3: CALCULATE BALANCE DIFFERENTIALS PER POT
        # --------------------------------------------------------------------
        pot_balance_map = {}
        unavailable_accounts = []
        for credit_account in credit_accounts:
            try:
                pot_id = credit_account.pot_id
                if (not pot_id):
                    raise NoResultFound(f"No designated credit card pot set for {credit_account.type}")
                account_selection = monzo_account.get_account_type(pot_id)
                if (pot_id not in pot_balance_map):
                    log.info(f"Retrieving balance for credit card pot {pot_id}")
                    pot_balance = monzo_account.get_pot_balance(pot_id)
                    pot_balance_map[pot_id] = {
                        'balance': pot_balance,
                        'account_selection': account_selection,
                        'credit_type': credit_account.type
                    }
                    log.info(f"Credit card pot {pot_id} balance is £{pot_balance / 100:.2f}")
            except NoResultFound:
                log.error(f"No designated credit card pot configured for {credit_account.type}; exiting sync loop")
                return

            log.info(f"Retrieving balance for {credit_account.type} credit card")
            try:
                credit_balance = credit_account.get_total_balance(force_refresh=True)
            except RequestException as e:
                # TrueLayer or the card provider failed (e.g. a 500 from TrueLayer). Without
                # the card balance its pot can't be reconciled, so the card sits this run
                # out rather than failing the run for every card.
                log.error(
                    f"Could not retrieve the {credit_account.type} card balance; skipping "
                    f"{credit_account.type} this run and retrying on the next sync ({e})"
                )
                unavailable_accounts.append(credit_account)
                _record_balance_unavailable(credit_account, monzo_account)
                continue
            _record_balance_available(credit_account, monzo_account)
            _save_exclusion_outcomes(credit_account, monzo_account)
            log.info(f"{credit_account.type} card balance is £{credit_balance / 100:.2f}")
            pot_balance_map[credit_account.pot_id]['balance'] -= credit_balance
        credit_accounts = [account for account in credit_accounts if account not in unavailable_accounts]

        if not _setting_enabled("enable_sync"):
            log.info("Balance sync is disabled; exiting sync loop")
            return

        # --------------------------------------------------------------------
        # SECTION 4: REFRESH PERSISTED ACCOUNT DATA
        # --------------------------------------------------------------------
        for i, credit_account in enumerate(credit_accounts):
            db.session.commit()
            db.session.expire_all()  # Clear all caches before reload.
            # The database is the source of truth. Nothing earlier in the run changes a
            # cooldown, so a cooldown missing from the fresh copy was cleared on purpose
            # (e.g. "Clear Cooldown" in settings) and must not be restored from the copy
            # loaded at the start of the run.
            refreshed = account_repository.get(credit_account.type)
            credit_accounts[i].cooldown_until = refreshed.cooldown_until
            credit_accounts[i].prev_balance = refreshed.prev_balance
            credit_accounts[i].cooldown_ref_card_balance = refreshed.cooldown_ref_card_balance
        log.info("Refreshed credit account data including cooldown values.")

        # --------------------------------------------------------------------
        # SECTION 5: EXPIRED COOLDOWN CHECK
        # --------------------------------------------------------------------
        # Accounts whose deposit was skipped for lack of funds keep their card baseline,
        # so the unfunded spending is still deposited straight away once sync is
        # re-enabled rather than being mistaken for a pot drop and put on cooldown.
        unfunded_accounts = set()
        now = int(time())
        for credit_account in credit_accounts:
            # Force fresh reload of this account's persisted values
            db.session.commit()
            refreshed = account_repository.get(credit_account.type)
            credit_account.cooldown_until = refreshed.cooldown_until
            credit_account.prev_balance = refreshed.prev_balance
            credit_account.cooldown_ref_card_balance = refreshed.cooldown_ref_card_balance

            # Immediately clear cooldown if any termination conditions are met
            if credit_account.pot_id and credit_account.cooldown_until and now < credit_account.cooldown_until:
                pre_deposit = credit_account.get_prev_balance(credit_account.pot_id)
                current_pot = monzo_account.get_pot_balance(credit_account.pot_id)
                live_card_balance = credit_account.get_total_balance(force_refresh=True)
                
                # The reference is the card balance captured when the cooldown started.
                # Records written before it was persisted hold NULL, or the 0 the column
                # used to default to. Neither is a real reference - a cooldown only starts
                # while the card is above the pot - so fall back to the card baseline,
                # which is frozen for the duration of the cooldown.
                baseline = (
                    credit_account.cooldown_ref_card_balance
                    if credit_account.cooldown_ref_card_balance
                    else pre_deposit
                )
                drop = baseline - current_pot

                # End the cooldown early only once the shortfall is genuinely gone: the pot
                # has been topped back up to where the card was, or the card has come down
                # to meet the pot because the pending payment landed. While the pot is still
                # short of the card the cooldown must hold, otherwise the pot is refilled
                # out of the current account before the payment clears.
                should_clear = (drop <= 0 or                      # Pot restored to the cooldown baseline
                               current_pot >= live_card_balance)  # Pot already covers the card

                if should_clear:
                    if drop <= 0:
                        reason = "pot matches baseline"
                    elif live_card_balance == 0:
                        reason = "card has been paid off"
                    else:
                        reason = "pot now covers the card balance"

                    log.info(f"[Cooldown Expiration] {credit_account.type}: Clearing cooldown because {reason}.")
                    log.info(f"[Cooldown Expiration] {credit_account.type}: Card balance: £{live_card_balance/100:.2f}, Pot balance: £{current_pot/100:.2f}")

                    # Only the cooldown state is cleared. The card baseline stays where the
                    # cooldown froze it so the adjustment step below still sees any real
                    # spending that happened in the meantime; overwriting it with the pot
                    # balance made the next run read the untouched card as new spending.
                    credit_account.cooldown_until = None
                    credit_account.cooldown_ref_card_balance = None
                    account_repository.update_credit_account_fields(
                        credit_account.type, credit_account.pot_id, credit_account.prev_balance, None
                    )
                    db.session.commit()
                    continue
        
            # Process expired cooldowns
            if credit_account.pot_id and credit_account.cooldown_until and now >= credit_account.cooldown_until:
                log.info(f"[Cooldown Expiration] {credit_account.type}: Expired cooldown detected.")
                current_pot = monzo_account.get_pot_balance(credit_account.pot_id)
                live_card_balance = credit_account.get_total_balance(force_refresh=True)
                # The shortfall is measured against the live card balance rather than the
                # balance the card had when the cooldown started: if the pending payment
                # landed, the card has come down to meet the pot and nothing is owed.
                drop = live_card_balance - current_pot
                if (drop > 0):
                    log.info(f"[Cooldown Expiration] {credit_account.type}: Depositing shortfall of £{drop / 100:.2f} for pot {credit_account.pot_id}.")
                    selection = monzo_account.get_account_type(credit_account.pot_id)
                    # NEW: Check if enough funds in Monzo account before deposit
                    available_funds = monzo_account.get_balance(selection)
                    if available_funds < drop:
                        insufficent_diff = drop - available_funds
                        log.error(f"Insufficient funds in Monzo account to sync pot; required: £{drop/100:.2f}, available: £{available_funds/100:.2f}; diff required £{insufficent_diff/100:.2f}; disabling sync")
                        settings_repository.save(Setting("enable_sync", "False"))
                        monzo_account.send_notification(
                            f"Lacking £{insufficent_diff/100:.2f} - Insufficient Funds, Sync Disabled",
                            f"Sync disabled due to insufficient funds. Required deposit: £{drop/100:.2f}, available: £{available_funds/100:.2f}. Please top up at least £{insufficent_diff/100:.2f} and re-enable sync.",
                            account_selection=selection
                        )
                        unfunded_accounts.add(credit_account.type)
                        continue
                    monzo_account.add_to_pot(credit_account.pot_id, drop, account_selection=selection)
                    new_balance = monzo_account.get_pot_balance(credit_account.pot_id)
                    credit_account.stable_pot_balance = new_balance
                    # The pot has been brought back up to the card, so the card balance is
                    # the baseline that has now been accounted for.
                    credit_account.prev_balance = live_card_balance
                    credit_account.cooldown_until = None
                    credit_account.cooldown_ref_card_balance = None
                    account_repository.update_credit_account_fields(
                        credit_account.type, credit_account.pot_id, live_card_balance, None
                    )
                    db.session.commit()
                    log.info(f"[Cooldown Expiration] {credit_account.type}: Updated pot balance is £{new_balance / 100:.2f}.")
                else:
                    log.info(f"[Cooldown Expiration] {credit_account.type}: No shortfall detected; validating before clearing cooldown.")
                    # Perform an extra fetch and re-calc to confirm
                    fresh_pot = monzo_account.get_pot_balance(credit_account.pot_id)
                    recomputed_drop = live_card_balance - fresh_pot
                    log.info(f"[Cooldown Expiration] {credit_account.type}: fresh_pot={fresh_pot}, live_card_balance={live_card_balance}, recomputed_drop={recomputed_drop}")
                    if recomputed_drop <= 0:
                        log.info(f"[Cooldown Expiration] {credit_account.type}: Confirmed no shortfall; clearing cooldown.")
                        # The baseline is left alone; the adjustment step below reconciles
                        # the pot against the live card balance.
                        credit_account.cooldown_until = None
                        credit_account.cooldown_ref_card_balance = None
                        account_repository.update_credit_account_fields(
                            credit_account.type, credit_account.pot_id, credit_account.prev_balance, None
                        )
                        db.session.commit()
                    else:
                        log.info(f"[Cooldown Expiration] {credit_account.type}: Recomputed drop > 0; retaining active cooldown.")


        # --------------------------------------------------------------------
        # SECTION 6: PER-ACCOUNT BALANCE ADJUSTMENT PROCESSING (DEPOSIT / WITHDRAWAL)
        # Process one account at a time with detailed logging.
        
        # Retrieve override setting once and convert to boolean.
        override_cooldown_spending = _setting_enabled("override_cooldown_spending")
        log.info(f"override_cooldown_spending is {override_cooldown_spending}")
        
        for credit_account in credit_accounts:
            db.session.commit()
            refreshed = account_repository.get(credit_account.type)
            credit_account.cooldown_until = refreshed.cooldown_until
            credit_account.prev_balance = refreshed.prev_balance
            credit_account.cooldown_ref_card_balance = refreshed.cooldown_ref_card_balance
            log.info("-------------------------------------------------------------")
            log.info(f"Step: Start processing account '{credit_account.type}'.")

            # Retrieve current live figures
            live_card_balance = credit_account.get_total_balance(force_refresh=True)
            current_pot = monzo_account.get_pot_balance(credit_account.pot_id)
            stable_pot = credit_account.stable_pot_balance if credit_account.stable_pot_balance is not None else 0

            # Log current account and pot status details
            log.info(
                f"Account '{credit_account.type}': Live Card Balance = £{live_card_balance / 100:.2f}; "
                f"Previous Card Baseline = £{credit_account.prev_balance / 100:.2f}."
            )
            log.info(
                f"Pot '{credit_account.pot_id}': Current Pot Balance = £{current_pot / 100:.2f}; "
                f"Stable Pot Balance = £{stable_pot / 100:.2f}."
            )
            if credit_account.cooldown_until:
                hr_cooldown = datetime.datetime.fromtimestamp(
                    credit_account.cooldown_until, tz=datetime.UTC
                ).strftime("%Y-%m-%d %H:%M:%S")
                if int(time()) < credit_account.cooldown_until:
                    log.info(f"Cooldown active until {hr_cooldown} (epoch: {credit_account.cooldown_until}).")
                else:
                    log.info(f"Cooldown expired at {hr_cooldown} (epoch: {credit_account.cooldown_until}).")
            else:
                log.info("No active cooldown on this account.")

            # Log debug information before the cooldown check
            if credit_account.cooldown_until is not None:
                hr_cooldown = datetime.datetime.fromtimestamp(
                    credit_account.cooldown_until, tz=datetime.UTC
                ).strftime("%Y-%m-%d %H:%M:%S")
                log.debug(
                    f"Before adjustment: credit_account.prev_balance={credit_account.prev_balance}, "
                    f"live_card_balance={live_card_balance}, current_pot={current_pot}, "
                    f"cooldown_until={hr_cooldown}"
                )
            else:
                log.debug(
                    f"Before adjustment: credit_account.prev_balance={credit_account.prev_balance}, "
                    f"live_card_balance={live_card_balance}, current_pot={current_pot}, "
                    f"cooldown_until=None"
                )

            # (a) OVERRIDE BRANCH
            if override_cooldown_spending and (credit_account.cooldown_until is not None and int(time()) < credit_account.cooldown_until):
                log.info("Step: OVERRIDE branch activated due to cooldown flag.")
                selection = monzo_account.get_account_type(credit_account.pot_id)
                # Calculate deposit as the additional spending since the previous baseline.
                diff = live_card_balance - credit_account.prev_balance
                if diff > 0:
                    monzo_account.add_to_pot(credit_account.pot_id, diff, account_selection=selection)
                    log.info(
                        f"[Override] {credit_account.type}: Override deposit of £{diff/100:.2f} executed "
                        f"as card increased from £{credit_account.prev_balance/100:.2f} to £{live_card_balance/100:.2f}."
                    )
                    # Update card baseline but keep the previous shortfall queued (cooldown remains active).
                    credit_account.prev_balance = live_card_balance
                    account_repository.save(credit_account)
                    db.session.commit()
                if live_card_balance < current_pot:
                    log.info(f"[Override] {credit_account.type}: Withdrawal due to pot exceeding card balance.")
                    diff = current_pot - live_card_balance
                    selection = monzo_account.get_account_type(credit_account.pot_id)
                    monzo_account.withdraw_from_pot(credit_account.pot_id, diff, account_selection=selection)
                    new_pot = monzo_account.get_pot_balance(credit_account.pot_id)
                    log.info(
                        f"[Override] {credit_account.type}: Withdrew £{diff / 100:.2f} as pot exceeded card. "
                        f"Pot changed from £{current_pot / 100:.2f} to £{new_pot / 100:.2f} while card remains at £{live_card_balance / 100:.2f}."
                    )
                    credit_account.prev_balance = live_card_balance
                    account_repository.save(credit_account)
                log.info(f"Step: Finished OVERRIDE branch for account '{credit_account.type}'.")

            # (b) STANDARD ADJUSTMENT:
            if credit_account.cooldown_until is None or int(time()) > credit_account.cooldown_until:
                if live_card_balance < current_pot:
                    log.info("Step: Withdrawal due to pot exceeding card balance.")
                    diff = current_pot - live_card_balance
                    selection = monzo_account.get_account_type(credit_account.pot_id)
                    monzo_account.withdraw_from_pot(credit_account.pot_id, diff, account_selection=selection)
                    new_pot = monzo_account.get_pot_balance(credit_account.pot_id)
                    log.info(
                        f"[Standard] {credit_account.type}: Withdrew £{diff / 100:.2f} as pot exceeded card. "
                        f"Pot changed from £{current_pot / 100:.2f} to £{new_pot / 100:.2f} while card remains at £{live_card_balance / 100:.2f}."
                    )
                    credit_account.prev_balance = live_card_balance
                    account_repository.save(credit_account)
                elif live_card_balance > credit_account.prev_balance:
                    log.info("Step: Regular spending detected (card balance increased).")
                    diff = live_card_balance - current_pot
                    if diff <= 0:
                        # The pot already covers the new card balance; only the baseline moves.
                        log.info(f"[Standard] {credit_account.type}: Pot already covers the card; no deposit needed.")
                        credit_account.prev_balance = live_card_balance
                        account_repository.update_credit_account_fields(
                            credit_account.type,
                            credit_account.pot_id,
                            live_card_balance,
                            credit_account.cooldown_until
                        )
                        db.session.commit()
                        log.info(f"Step: Finished processing account '{credit_account.type}'.")
                        continue
                    selection = monzo_account.get_account_type(credit_account.pot_id)
                    # NEW: Check if enough funds in Monzo account before depositing the difference
                    available_funds = monzo_account.get_balance(selection)
                    if available_funds < diff:
                        insufficent_diff = diff - available_funds
                        log.error(f"Insufficient funds in Monzo account to sync pot; required: £{diff/100:.2f}, available: £{available_funds/100:.2f}; diff required £{insufficent_diff/100:.2f}; disabling sync")
                        settings_repository.save(Setting("enable_sync", "False"))
                        monzo_account.send_notification(
                            f"Lacking £{insufficent_diff/100:.2f} - Insufficient Funds, Sync Disabled",
                            f"Sync disabled due to insufficient funds. Required deposit: £{diff/100:.2f}, available: £{available_funds/100:.2f}. Please top up at least £{insufficent_diff/100:.2f} and re-enable sync.",
                            account_selection=selection
                        )
                        unfunded_accounts.add(credit_account.type)
                        continue
                    monzo_account.add_to_pot(credit_account.pot_id, diff, account_selection=selection)
                    new_pot = monzo_account.get_pot_balance(credit_account.pot_id)
                    log.info(
                        f"[Standard] {credit_account.type}: Deposited £{diff / 100:.2f}."
                        f"Pot updated from £{current_pot / 100:.2f} to £{new_pot / 100:.2f}; card increased from £{credit_account.prev_balance / 100:.2f} to £{live_card_balance / 100:.2f}."
                    )
                    credit_account.prev_balance = live_card_balance
                    account_repository.update_credit_account_fields(
                        credit_account.type,
                        credit_account.pot_id,
                        live_card_balance,
                        credit_account.cooldown_until
                    )
                    db.session.commit()
                elif live_card_balance == credit_account.prev_balance:
                    log.info("Step: No increase in card balance detected.")
                    if current_pot < live_card_balance:
                        if not _setting_enabled("enable_sync"):
                            log.info(f"[Standard] {credit_account.type}: Sync disabled; not initiating cooldown.")
                            continue
                        if credit_account.cooldown_until is not None:
                            # Double-check persistence of the cooldown value
                            db.session.commit()
                            refreshed = account_repository.get(credit_account.type)
                            if refreshed.cooldown_until and refreshed.cooldown_until > int(time()):
                                log.info(f"[Standard] {credit_account.type}: Cooldown already active; no new cooldown initiated.")
                                # Skip initiating a new cooldown.
                                continue
                            # Fall through to cooldown initiation below.
                            log.info("Persisted cooldown check not active; proceeding to initiate cooldown.")

                        log.info("Situation: Pot dropped below card balance without confirmed spending.")
                        if credit_account.cooldown_hours:
                            # This card's own cooldown, e.g. longer for a slow-clearing direct debit.
                            cooldown_hours = credit_account.cooldown_hours
                        else:
                            try:
                                cooldown_hours = int(settings_repository.get("deposit_cooldown_hours"))
                            except (NoResultFound, TypeError, ValueError):
                                cooldown_hours = 3
                        new_cooldown = int(time()) + cooldown_hours * 3600
                        credit_account.cooldown_until = new_cooldown
                        # Record what the card owed when the cooldown started. The cooldown
                        # only ends early once the pot is back up to this figure, so it has
                        # to be persisted alongside the cooldown itself.
                        credit_account.cooldown_ref_card_balance = live_card_balance
                        hr_cooldown = datetime.datetime.fromtimestamp(
                            new_cooldown, tz=datetime.UTC
                        ).strftime("%Y-%m-%d %H:%M:%S")
                        log.info(
                            f"[Standard] {credit_account.type}: Initiating cooldown because pot (£{current_pot / 100:.2f}) is less than card (£{live_card_balance / 100:.2f}). "
                            f"Cooldown set until {hr_cooldown} (epoch: {new_cooldown})."
                        )
                        account_repository.save(credit_account)
                        try:
                            db.session.commit()
                            refreshed = account_repository.get(credit_account.type)
                            if refreshed.cooldown_until != new_cooldown:
                                log.error(f"[Standard] {credit_account.type}: Cooldown persistence error: expected {new_cooldown}, got {refreshed.cooldown_until}.")
                            elif refreshed.cooldown_ref_card_balance != live_card_balance:
                                log.error(f"[Standard] {credit_account.type}: Cooldown reference persistence error: expected {live_card_balance}, got {refreshed.cooldown_ref_card_balance}.")
                            else:
                                log.info(f"[Standard] {credit_account.type}: Cooldown persisted successfully.")
                        except SQLAlchemyError as e:
                            db.session.rollback()
                            log.error(f"[Standard] {credit_account.type}: Error committing cooldown to database: {e}")

                else:
                    log.info(f"[Standard] {credit_account.type}: Card and pot balance unchanged; no action taken.")

            log.info(f"Step: Finished processing account '{credit_account.type}'.")
            log.info("-------------------------------------------------------------")

        # --------------------------------------------------------------------
        # SECTION 7: UPDATE BASELINE PERSISTENCE
        # --------------------------------------------------------------------
        current_time = int(time())
        for credit_account in credit_accounts:
            db.session.commit()
            refreshed = account_repository.get(credit_account.type)
            # Ensure we have the latest prev_balance.
            credit_account.prev_balance = refreshed.prev_balance
            if (credit_account.pot_id):
                live = credit_account.get_total_balance(force_refresh=False)
                prev = credit_account.get_prev_balance(credit_account.pot_id)
                if (credit_account.cooldown_until and current_time < credit_account.cooldown_until):
                    log.info(f"[Baseline Update] {credit_account.type}: Cooldown active; baseline not updated.")
                    continue
                if credit_account.type in unfunded_accounts:
                    log.info(f"[Baseline Update] {credit_account.type}: Deposit skipped for insufficient funds; baseline not updated.")
                    continue
                if (live != prev):
                    log.info(f"[Baseline Update] {credit_account.type}: Updating baseline from £{prev / 100:.2f} to £{live / 100:.2f}.")
                    account_repository.update_credit_account_fields(credit_account.type, credit_account.pot_id, live, credit_account.cooldown_until)
                    db.session.commit()
                    credit_account.prev_balance = live
                else:
                    log.info(f"[Baseline Update] {credit_account.type}: Baseline remains unchanged (prev: £{prev / 100:.2f}, live: £{live / 100:.2f}).")

        # --------------------------------------------------------------------
        # END OF SYNC LOOP
        # --------------------------------------------------------------------
        _snapshot_status(monzo_account, credit_accounts)
        log.info("All credit accounts processed.")