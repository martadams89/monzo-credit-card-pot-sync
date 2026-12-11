from sqlalchemy import Column, Integer, String

from app.extensions import db


class ExcludedTransactionModel(db.Model):
    """A card charge left out of the sync until it is refunded or its exclusion ends
    (see ``app.domain.exclusions``). Ended exclusions are kept for a while so the
    Transactions page can say what happened and a refund can't end two of them."""

    __tablename__ = "excluded_transaction"

    id = Column(Integer, primary_key=True)
    # The connection (AccountModel.type) and TrueLayer card the charge is on.
    account_type = Column(String(50), nullable=False, index=True)
    card_id = Column(String(255), nullable=False)
    # As listed when it was excluded, updated to the settled transaction's id.
    transaction_id = Column(String(255), nullable=False)
    provider_transaction_id = Column(String(255), nullable=True)
    description = Column(String(255), nullable=False, default="")
    merchant_name = Column(String(255), nullable=True)
    # Pence, positive.
    amount = Column(Integer, nullable=False)
    # Epoch seconds.
    transaction_at = Column(Integer, nullable=False)
    created_at = Column(Integer, nullable=False)
    expires_at = Column(Integer, nullable=False)
    # pending, settled or missing, as last seen by the sync.
    state = Column(String(10), nullable=False, default="settled")
    ended_at = Column(Integer, nullable=True, index=True)
    # refunded, expired or included.
    end_reason = Column(String(20), nullable=True)
    refund_transaction_id = Column(String(255), nullable=True)
    refund_amount = Column(Integer, nullable=True)
    refund_at = Column(Integer, nullable=True)
    # Refunds from the merchant up to this time were on the card before the charge
    # was excluded and don't end it.
    refunds_after = Column(Integer, nullable=True)
    # Pence left out when only part of the charge is excluded; NULL for all of it.
    partial_amount = Column(Integer, nullable=True)
