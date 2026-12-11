from app.domain import exclusions as excl
from app.domain.accounts import TrueLayerAccount
from app.domain.exclusions import CardTransaction, Exclusion
from app.extensions import db
from app.models.account_repository import SqlAlchemyAccountRepository
from app.models.exclusion_repository import SqlAlchemyExclusionRepository

NOW = 1_800_000_000


def _new(account_type="American Express", transaction_id="t1", transaction_at=NOW - 86400, **kwargs):
    return Exclusion(id=None, account_type=account_type, card_id="card", transaction_id=transaction_id,
                     description="ASOS.COM", amount=30000, transaction_at=transaction_at,
                     created_at=NOW, expires_at=NOW + 30 * 86400, **kwargs)


def _repo():
    return SqlAlchemyExclusionRepository(db)


def test_add_and_read_back(test_client):
    saved = _repo().add(_new(merchant_name="ASOS", provider_transaction_id="stable", refunds_after=NOW - 10))
    assert saved.id is not None
    assert _repo().get(saved.id) == saved
    assert saved.active and saved.state == excl.SETTLED
    assert _repo().get(12345) is None


def test_partial_amount_is_saved_and_can_be_changed(test_client):
    saved = _repo().add(_new(partial_amount=12000))
    assert _repo().get(saved.id).partial_amount == 12000
    assert (saved.excluded_pence, saved.covered_pence) == (12000, 18000)

    _repo().set_partial_amount(saved.id, None)
    assert _repo().get(saved.id).partial_amount is None
    _repo().set_partial_amount(12345, 100)  # unknown: nothing to change


def test_active_lists_newest_charge_first_and_filters_by_account(test_client):
    older = _repo().add(_new(transaction_id="a", transaction_at=NOW - 5 * 86400))
    newer = _repo().add(_new(transaction_id="b", transaction_at=NOW - 86400))
    other = _repo().add(_new(account_type="Lloyds", transaction_id="c"))
    _repo().end(other.id, excl.INCLUDED, NOW)

    assert [e.id for e in _repo().active()] == [newer.id, older.id]
    assert _repo().active("Lloyds") == []


def test_end_records_the_refund_once(test_client):
    saved = _repo().add(_new())
    refund = CardTransaction(id="r1", card_id="card", description="ASOS", amount=-12000, timestamp=NOW - 5, pending=False)

    _repo().end(saved.id, excl.REFUNDED, NOW, refund=refund)
    _repo().end(saved.id, excl.EXPIRED, NOW + 100)  # already ended: ignored
    _repo().end(999, excl.EXPIRED, NOW)  # unknown: ignored

    ended = _repo().get(saved.id)
    assert (ended.ended_at, ended.end_reason) == (NOW, excl.REFUNDED)
    assert (ended.refund_transaction_id, ended.refund_amount, ended.refund_at) == ("r1", 12000, NOW - 5)
    assert [e.id for e in _repo().ended_since(NOW)] == [saved.id]
    assert [e.id for e in _repo().refunded_since("American Express", NOW - 1)] == [saved.id]
    assert _repo().refunded_since("American Express", NOW + 1) == []


def test_record_seen_keeps_the_settled_id(test_client):
    saved = _repo().add(_new(state=excl.PENDING))
    settled = CardTransaction(id="s1", card_id="card", description="ASOS", amount=30000, timestamp=NOW,
                              pending=False, provider_id="stable")

    _repo().record_seen(saved.id, excl.SETTLED, settled, "new-card")
    _repo().record_seen(999, excl.SETTLED, None, None)  # unknown: ignored

    seen = _repo().get(saved.id)
    assert (seen.state, seen.transaction_id, seen.provider_transaction_id, seen.card_id) == (excl.SETTLED, "s1", "stable", "new-card")
    _repo().record_seen(saved.id, excl.MISSING, None, None)
    assert (_repo().get(saved.id).state, _repo().get(saved.id).card_id) == (excl.MISSING, "new-card")


def test_set_expiry(test_client):
    saved = _repo().add(_new())
    _repo().set_expiry(saved.id, NOW + 99)
    _repo().set_expiry(999, NOW)  # unknown: ignored
    assert _repo().get(saved.id).expires_at == NOW + 99


def test_purge_ended_removes_only_old_ended_exclusions(test_client):
    old, recent, active = (_repo().add(_new(transaction_id=t)) for t in ("a", "b", "c"))
    _repo().end(old.id, excl.EXPIRED, NOW - 100)
    _repo().end(recent.id, excl.EXPIRED, NOW)

    _repo().purge_ended(NOW - 50)

    assert _repo().get(old.id) is None
    assert _repo().get(recent.id) is not None and _repo().get(active.id) is not None


def test_deleting_a_connection_deletes_its_exclusions(test_client):
    accounts = SqlAlchemyAccountRepository(db)
    accounts.save(TrueLayerAccount("American Express", "a", "r", NOW, "pot"))
    mine = _repo().add(_new())
    theirs = _repo().add(_new(account_type="Lloyds"))

    accounts.delete("American Express")

    assert _repo().get(mine.id) is None
    assert _repo().get(theirs.id) is not None
    _repo().delete_for_account("Lloyds")
    assert _repo().get(theirs.id) is None
