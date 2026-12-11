from flask_sqlalchemy import SQLAlchemy

from app.domain.exclusions import REFUNDED, CardTransaction, Exclusion
from app.models.excluded_transaction import ExcludedTransactionModel

# Columns copied one-to-one between the model and the domain object.
_FIELDS = [
    "id", "account_type", "card_id", "transaction_id", "description", "amount",
    "transaction_at", "created_at", "expires_at", "state", "merchant_name",
    "provider_transaction_id", "ended_at", "end_reason", "refund_transaction_id",
    "refund_amount", "refund_at", "refunds_after", "partial_amount",
]


class SqlAlchemyExclusionRepository:
    def __init__(self, db: SQLAlchemy) -> None:
        self._session = db.session

    @staticmethod
    def _to_domain(model: ExcludedTransactionModel) -> Exclusion:
        return Exclusion(**{field: getattr(model, field) for field in _FIELDS})

    def _query(self):
        return self._session.query(ExcludedTransactionModel)

    def _record(self, exclusion_id: int) -> ExcludedTransactionModel | None:
        return self._query().filter_by(id=exclusion_id).one_or_none()

    def get(self, exclusion_id: int) -> Exclusion | None:
        record = self._record(exclusion_id)
        return self._to_domain(record) if record else None

    def active(self, account_type: str | None = None) -> list[Exclusion]:
        query = self._query().filter(ExcludedTransactionModel.ended_at.is_(None))
        if account_type is not None:
            query = query.filter_by(account_type=account_type)
        return [self._to_domain(m) for m in query.order_by(ExcludedTransactionModel.transaction_at.desc())]

    def ended_since(self, since: int) -> list[Exclusion]:
        query = self._query().filter(ExcludedTransactionModel.ended_at >= since)
        return [self._to_domain(m) for m in query.order_by(ExcludedTransactionModel.ended_at.desc())]

    def refunded_since(self, account_type: str, since: int) -> list[Exclusion]:
        """Exclusions a refund ended, so that refund can't end another one."""
        query = self._query().filter(
            ExcludedTransactionModel.account_type == account_type,
            ExcludedTransactionModel.end_reason == REFUNDED,
            ExcludedTransactionModel.ended_at >= since,
        )
        return [self._to_domain(m) for m in query]

    def add(self, exclusion: Exclusion) -> Exclusion:
        values = {field: getattr(exclusion, field) for field in _FIELDS if field != "id"}
        record = ExcludedTransactionModel(**values)
        self._session.add(record)
        self._session.commit()
        return self._to_domain(record)

    def end(self, exclusion_id: int, reason: str, ended_at: int, refund: CardTransaction | None = None) -> None:
        record = self._record(exclusion_id)
        if record is None or record.ended_at is not None:
            return
        record.ended_at = ended_at
        record.end_reason = reason
        if refund is not None:
            record.refund_transaction_id = refund.id
            record.refund_amount = -refund.amount
            record.refund_at = refund.timestamp
        self._session.commit()

    def record_seen(self, exclusion_id: int, state: str, transaction: CardTransaction | None, card_id: str | None) -> None:
        """Save where the sync last found an exclusion's charge. Once a pending charge
        is found settled, its settled id is kept so it is matched exactly from then on."""
        record = self._record(exclusion_id)
        if record is None:
            return
        record.state = state
        if transaction is not None:
            record.transaction_id = transaction.id or record.transaction_id
            record.provider_transaction_id = transaction.provider_id or record.provider_transaction_id
        if card_id:
            record.card_id = card_id
        self._session.commit()

    def set_partial_amount(self, exclusion_id: int, partial_amount: int | None) -> None:
        record = self._record(exclusion_id)
        if record is not None:
            record.partial_amount = partial_amount
            self._session.commit()

    def set_expiry(self, exclusion_id: int, expires_at: int) -> None:
        record = self._record(exclusion_id)
        if record is not None:
            record.expires_at = expires_at
            self._session.commit()

    def delete_for_account(self, account_type: str) -> None:
        self._query().filter_by(account_type=account_type).delete()
        self._session.commit()

    def purge_ended(self, before: int) -> None:
        self._query().filter(ExcludedTransactionModel.ended_at < before).delete()
        self._session.commit()
