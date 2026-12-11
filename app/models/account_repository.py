from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import and_, or_
from sqlalchemy.exc import NoResultFound

from app.domain.accounts import Account, MonzoAccount, TrueLayerAccount
from app.models.account import AccountModel
from app.models.excluded_transaction import ExcludedTransactionModel


class SqlAlchemyAccountRepository:
    def __init__(self, db: SQLAlchemy) -> None:
        self._session = db.session

    def _to_model(self, account: Account) -> AccountModel:
        return AccountModel(
            type=account.type,
            provider=account.provider_type,
            access_token=account.access_token,
            refresh_token=account.refresh_token,
            token_expiry=account.token_expiry,
            pot_id=account.pot_id,
            account_id=account.account_id,
            cooldown_until=account.cooldown_until,
            prev_balance=account.prev_balance if isinstance(account.prev_balance, int) else 0,
            cooldown_ref_card_balance=account.cooldown_ref_card_balance,
            cooldown_ref_pot_balance=account.cooldown_ref_pot_balance,
            stable_pot_balance=account.stable_pot_balance,
            include_pending_credits=account.include_pending_credits,
            cooldown_hours=account.cooldown_hours,
            consent_expires_at=account.consent_expires_at,
            consent_reminder_sent_at=account.consent_reminder_sent_at,
            balance_unavailable_since=account.balance_unavailable_since,
            balance_unavailable_notified_at=account.balance_unavailable_notified_at,
        )

    def _to_domain(self, model: AccountModel) -> Account:
        return Account(
            type=model.type,
            provider_type=model.provider or model.type,
            access_token=model.access_token,
            refresh_token=model.refresh_token,
            token_expiry=model.token_expiry,
            pot_id=model.pot_id,
            account_id=model.account_id,
            cooldown_until=(int(model.cooldown_until) if model.cooldown_until is not None else None),
            prev_balance=model.prev_balance,
            cooldown_ref_card_balance=model.cooldown_ref_card_balance,
            cooldown_ref_pot_balance=model.cooldown_ref_pot_balance,
            stable_pot_balance=model.stable_pot_balance,
            include_pending_credits=model.include_pending_credits is not False,
            cooldown_hours=model.cooldown_hours,
            consent_expires_at=model.consent_expires_at,
            consent_reminder_sent_at=model.consent_reminder_sent_at,
            balance_unavailable_since=model.balance_unavailable_since,
            balance_unavailable_notified_at=model.balance_unavailable_notified_at,
        )

    def get_all(self) -> list[Account]:
        results: list[AccountModel] = (
            self._session.query(AccountModel).order_by(AccountModel.id).all()
        )
        return list(map(self._to_domain, results))

    def get_monzo_account(self) -> MonzoAccount:
        result: AccountModel = (
            self._session.query(AccountModel).filter_by(type="Monzo").one()
        )
        account = self._to_domain(result)
        return MonzoAccount(
            account.access_token,
            account.refresh_token,
            account.token_expiry,
            account.pot_id,
            account_id=account.account_id,
            prev_balance=account.prev_balance,
            consent_expires_at=account.consent_expires_at,
            consent_reminder_sent_at=account.consent_reminder_sent_at,
        )

    def get_credit_accounts(self) -> list[TrueLayerAccount]:
        results: list[AccountModel] = (
            self._session.query(AccountModel)
            .filter(AccountModel.type != "Monzo")
            .order_by(AccountModel.id)
            .all()
        )
        accounts = list(map(self._to_domain, results))
        return [
            TrueLayerAccount(
                a.type,
                a.access_token,
                a.refresh_token,
                a.token_expiry,
                a.pot_id,
                account_id=a.account_id,
                prev_balance=a.prev_balance,
                stable_pot_balance=a.stable_pot_balance,
                cooldown_ref_card_balance=a.cooldown_ref_card_balance,
                cooldown_ref_pot_balance=a.cooldown_ref_pot_balance,
                cooldown_until=a.cooldown_until,
                provider_type=a.provider_type,
                include_pending_credits=a.include_pending_credits,
                cooldown_hours=a.cooldown_hours,
                consent_expires_at=a.consent_expires_at,
                consent_reminder_sent_at=a.consent_reminder_sent_at,
                balance_unavailable_since=a.balance_unavailable_since,
                balance_unavailable_notified_at=a.balance_unavailable_notified_at,
            )
            for a in accounts
        ]

    def get_next_account_name(self, provider_type: str) -> str:
        """Return a stable, unique label for a new provider connection."""
        results = (
            self._session.query(AccountModel.type)
            .filter(
                or_(
                    AccountModel.provider == provider_type,
                    and_(
                        AccountModel.provider.is_(None),
                        AccountModel.type.startswith(provider_type),
                    ),
                )
            )
            .all()
        )
        names = {result[0] for result in results}
        if provider_type not in names:
            return provider_type

        suffixes = [1]
        prefix = f"{provider_type} "
        for name in names:
            if name.startswith(prefix) and name.removeprefix(prefix).isdigit():
                suffixes.append(int(name.removeprefix(prefix)))

        return f"{provider_type} {max(suffixes) + 1}"

    def get(self, type: str) -> Account:
        result: AccountModel = (
            self._session.query(AccountModel).filter_by(type=type).one_or_none()
        )
        if result is None:
            # Log the issue and handle gracefully
            raise NoResultFound(f"Account with type '{type}' not found.")
        return self._to_domain(result)

    def save(self, account: Account) -> None:
        # Check if an account with the same type exists
        existing = self._session.query(AccountModel).filter_by(type=account.type).one_or_none()
        if existing:
            # Update existing record
            existing.provider = account.provider_type
            existing.access_token = account.access_token
            existing.refresh_token = account.refresh_token
            existing.token_expiry = account.token_expiry
            existing.pot_id = account.pot_id
            existing.account_id = account.account_id
            existing.prev_balance = account.prev_balance
            # Only overwrite the cooldown fields if the domain object is explicitly setting them
            if account.cooldown_until is not None:
                existing.cooldown_until = account.cooldown_until
            if account.cooldown_ref_card_balance is not None:
                existing.cooldown_ref_card_balance = account.cooldown_ref_card_balance
            existing.cooldown_ref_pot_balance = account.cooldown_ref_pot_balance
            existing.stable_pot_balance = account.stable_pot_balance
        else:
            # No record exists, add new.
            model = self._to_model(account)
            self._session.merge(model)
        self._session.commit()

    def set_include_pending_credits(self, account_type: str, include: bool) -> None:
        """Set whether pending refunds and payments count towards a connection's balance.

        Deliberately not part of ``save()``: the sync saves the copies it loaded at
        the start of a run, which must not undo a change made while it runs.
        """
        record: AccountModel = self._session.query(AccountModel).filter_by(type=account_type).one()
        record.include_pending_credits = include
        self._session.commit()

    # The setters below change one field each and are deliberately not part of
    # ``save()``, for the same reason as ``set_include_pending_credits``.

    def set_cooldown_hours(self, account_type: str, hours: int | None) -> None:
        record: AccountModel = self._session.query(AccountModel).filter_by(type=account_type).one()
        record.cooldown_hours = hours
        self._session.commit()

    def set_consent_expiry(self, account_type: str, expires_at: int | None) -> None:
        record: AccountModel = self._session.query(AccountModel).filter_by(type=account_type).one()
        record.consent_expires_at = expires_at
        self._session.commit()

    def mark_consent_reminder_sent(self, account_type: str, sent_at: int | None) -> None:
        record: AccountModel = self._session.query(AccountModel).filter_by(type=account_type).one()
        record.consent_reminder_sent_at = sent_at
        self._session.commit()

    def set_balance_unavailable(self, account_type: str, since: int | None, notified_at: int | None) -> None:
        """Record since when a card's balance has been unavailable and when the user
        was told; ``None`` for both once the balance can be read again."""
        record: AccountModel = self._session.query(AccountModel).filter_by(type=account_type).one()
        record.balance_unavailable_since = since
        record.balance_unavailable_notified_at = notified_at
        self._session.commit()

    def update_tokens(self, account_type: str, access_token: str, refresh_token: str, token_expiry: int) -> None:
        """Replace a connection's tokens after it is reconnected, keeping its pot,
        balances, cooldown and options. The consent expiry is cleared until the next
        sync reads the new one."""
        record: AccountModel = self._session.query(AccountModel).filter_by(type=account_type).one()
        record.access_token = access_token
        record.refresh_token = refresh_token
        record.token_expiry = token_expiry
        record.consent_expires_at = None
        record.consent_reminder_sent_at = None
        self._session.commit()

    def delete(self, type: str) -> None:
        self._session.query(AccountModel).filter_by(type=type).delete()
        # A connection's excluded transactions go with it; a new connection with the
        # same name starts without them.
        self._session.query(ExcludedTransactionModel).filter_by(account_type=type).delete()
        self._session.commit()

    def update_credit_account_fields(self, account_type: str, pot_id: str,
                                     new_balance: int, cooldown_until: int | None = None,
                                     cooldown_ref_card_balance: int | None = None) -> Account:
        record: AccountModel = self._session.query(AccountModel).filter_by(type=account_type).one()
        record.prev_balance = new_balance
        record.cooldown_until = cooldown_until
        # The reference card balance is only meaningful while a cooldown is running, so
        # it is written and cleared alongside it. A reference left behind by a cleared
        # cooldown would be read as a real baseline by the next cooldown.
        if cooldown_until is None:
            record.cooldown_ref_card_balance = None
        elif cooldown_ref_card_balance is not None:
            record.cooldown_ref_card_balance = cooldown_ref_card_balance
        self._session.commit()
        return self._to_domain(record)
