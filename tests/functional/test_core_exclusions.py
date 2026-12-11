"""The sync leaves excluded transactions out of what the pot has to cover, and ends an
exclusion when the refund arrives or it reaches its end date."""

import datetime
import re
from time import time
from urllib.parse import parse_qs

import pytest

from app import sync_status
from app.core import sync_balance
from app.domain import exclusions as excl
from app.domain.auth_providers import AuthProviderType
from app.domain.exclusions import Exclusion
from app.domain.settings import Setting
from app.extensions import db
from app.models.account import AccountModel
from app.models.exclusion_repository import SqlAlchemyExclusionRepository
from app.models.setting_repository import SqlAlchemySettingRepository

AMEX = AuthProviderType.AMEX.value
DAY = excl.DAY
TRUELAYER = "https://api.truelayer.com/data/v1"


def _iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, tz=datetime.UTC).isoformat()


def _raw(id, amount, when, description="ASOS.COM LTD LONDON"):
    return {"transaction_id": id, "amount": amount, "timestamp": _iso(when), "description": description}


class _World:
    """Monzo and an Amex card whose figures a test can change between runs."""

    def __init__(self, requests_mock, *, pot, current, pending=(), settled=()):
        self.pot = pot
        self.current = current
        self.pending = list(pending)
        self.settled = list(settled)
        self.deposits = []
        self.withdrawals = []
        self.settled_requests = 0
        requests_mock.get("https://api.monzo.com/ping/whoami")
        requests_mock.get(f"{TRUELAYER}/me")
        requests_mock.get(
            "https://api.monzo.com/pots",
            json=lambda request, context: {"pots": [{"id": "pot_id", "name": "Cards", "balance": self.pot, "deleted": False}]},
        )
        requests_mock.get(
            "https://api.monzo.com/accounts",
            json={"accounts": [{"id": "acc_id", "type": "uk_retail", "currency": "GBP"}]},
        )
        requests_mock.get("https://api.monzo.com/balance?account_id=acc_id", json={"balance": 10_000_000})
        requests_mock.post("https://api.monzo.com/feed", json={})
        requests_mock.put("https://api.monzo.com/pots/pot_id/deposit", json=self._deposit)
        requests_mock.put("https://api.monzo.com/pots/pot_id/withdraw", json=self._withdraw)
        requests_mock.get(f"{TRUELAYER}/cards", json={"results": [{"account_id": "card", "provider": {"display_name": "AMEX"}}]})
        requests_mock.get(f"{TRUELAYER}/cards/card/balance", json=lambda request, context: {"results": [{"current": self.current}]})
        requests_mock.get(f"{TRUELAYER}/cards/card/transactions/pending", json=lambda request, context: {"results": self.pending})
        requests_mock.get(re.compile(rf"{re.escape(TRUELAYER)}/cards/card/transactions\?"), json=self._settled)
        self.requests_mock = requests_mock

    def _deposit(self, request, context):
        amount = int(parse_qs(request.text)["amount"][0])
        self.deposits.append(amount)
        self.pot += amount
        return {}

    def _withdraw(self, request, context):
        amount = int(parse_qs(request.text)["amount"][0])
        self.withdrawals.append(amount)
        self.pot -= amount
        return {}

    def _settled(self, request, context):
        self.settled_requests += 1
        return {"results": self.settled}

    def notifications(self):
        return [
            (parse_qs(req.text)["params[title]"][0], parse_qs(req.text)["params[body]"][0])
            for req in self.requests_mock.request_history
            if req.method == "POST" and req.url == "https://api.monzo.com/feed"
        ]


def _set_baseline(pence):
    record = AccountModel.query.filter_by(type=AMEX).one()
    record.prev_balance = pence
    db.session.commit()


def _exclude(transaction_id, when, amount=30000, state=excl.SETTLED, expires_at=None, description="ASOS.COM LTD LONDON",
             partial_amount=None):
    return SqlAlchemyExclusionRepository(db).add(Exclusion(
        id=None, account_type=AMEX, card_id="card", transaction_id=transaction_id, description=description,
        amount=amount, transaction_at=when, created_at=when, expires_at=expires_at or int(time()) + 20 * DAY,
        state=state, partial_amount=partial_amount,
    ))


def _get(exclusion_id):
    db.session.expire_all()
    return SqlAlchemyExclusionRepository(db).get(exclusion_id)


@pytest.fixture
def ready(mocker, test_client, seed_data):
    mocker.patch("app.core.scheduler")


def test_excluded_order_is_not_moved_into_the_pot(ready, requests_mock):
    # £10 owed and in the pot; a £300 order is pending and excluded.
    when = int(time()) - DAY
    _set_baseline(1000)
    world = _World(requests_mock, pot=1000, current=10, pending=[_raw("p1", 300, when)])
    exclusion = _exclude("p1", when, state=excl.PENDING)

    sync_balance()

    assert world.deposits == [] and world.withdrawals == []
    assert _get(exclusion.id).active
    (entry,) = sync_status.load()["accounts"]
    assert (entry["card_balance"], entry["excluded"]) == (1000, 30000)
    assert world.settled_requests == 1  # checked once a run, however often the balance is worked out


def test_excluding_after_the_pot_was_topped_up_moves_the_money_back(ready, requests_mock):
    when = int(time()) - DAY
    _set_baseline(31000)
    world = _World(requests_mock, pot=31000, current=10, pending=[_raw("p1", 300, when)])
    _exclude("p1", when, state=excl.PENDING)

    sync_balance()

    assert world.withdrawals == [30000]
    assert world.pot == 1000


def test_excluded_charge_settling_under_a_new_id_moves_no_money(ready, requests_mock):
    when = int(time()) - 2 * DAY
    _set_baseline(1000)
    world = _World(requests_mock, pot=1000, current=10, pending=[_raw("p1", 300, when)])
    exclusion = _exclude("p1", when, state=excl.PENDING)
    sync_balance()

    world.pending = []
    world.current = 310
    world.settled = [_raw("s1", 300, when + DAY)]
    sync_balance()

    assert world.deposits == [] and world.withdrawals == []
    saved = _get(exclusion.id)
    assert (saved.state, saved.transaction_id) == (excl.SETTLED, "s1")


def test_full_refund_ends_the_exclusion_without_moving_money(ready, requests_mock):
    when = int(time()) - 5 * DAY
    _set_baseline(1000)
    world = _World(requests_mock, pot=1000, current=10,
                   settled=[_raw("s1", 300, when), _raw("r1", -300, when + 3 * DAY, "ASOS.COM REFUND")])
    exclusion = _exclude("s1", when)

    sync_balance()

    assert world.deposits == [] and world.withdrawals == []
    ended = _get(exclusion.id)
    assert (ended.end_reason, ended.refund_transaction_id, ended.refund_amount) == (excl.REFUNDED, "r1", 30000)
    ((title, body),) = world.notifications()
    assert title == "ASOS.COM LTD LONDON refund arrived"
    assert "has been refunded, so it no longer needs excluding" in body


def test_partial_refund_tops_the_pot_up_for_what_was_kept(ready, requests_mock):
    when = int(time()) - 5 * DAY
    _set_baseline(1000)
    # £300 order, £100 of it sent back: £10 + £300 - £100 is owed.
    world = _World(requests_mock, pot=1000, current=210,
                   settled=[_raw("s1", 300, when), _raw("r1", -100, when + 3 * DAY)])
    exclusion = _exclude("s1", when)

    sync_balance()

    assert world.deposits == [20000]
    assert _get(exclusion.id).end_reason == excl.REFUNDED
    ((_, body),) = world.notifications()
    assert "£100.00 of the £300.00 charge" in body and "The other £200.00 is counted again" in body


def test_one_refund_ends_one_of_two_exclusions_and_only_once(ready, requests_mock):
    when = int(time()) - 5 * DAY
    _set_baseline(1000)
    world = _World(requests_mock, pot=1000, current=310, settled=[
        _raw("s1", 300, when), _raw("s2", 50, when + 60), _raw("r1", -50, when + 3 * DAY),
    ])
    big = _exclude("s1", when)
    small = _exclude("s2", when + 60, amount=5000)

    sync_balance()
    sync_balance()

    assert _get(small.id).end_reason == excl.REFUNDED
    assert _get(big.id).active
    assert world.deposits == [] and world.withdrawals == []
    assert len(world.notifications()) == 1


def test_exclusion_reaching_its_end_date_is_counted_again(ready, requests_mock):
    when = int(time()) - 31 * DAY
    _set_baseline(1000)
    world = _World(requests_mock, pot=1000, current=310, settled=[_raw("s1", 300, when)])
    exclusion = _exclude("s1", when, expires_at=int(time()) - 1)

    sync_balance()

    assert world.deposits == [30000]
    assert _get(exclusion.id).end_reason == excl.EXPIRED
    ((title, body),) = world.notifications()
    assert title == "ASOS.COM LTD LONDON is counted again"
    assert "reached its end date" in body


def test_partly_excluded_order_is_partly_moved_into_the_pot(ready, requests_mock):
    # £10 owed and in the pot; a £59.99 order is pending and the pot should cover
    # only £32.99 of it.
    when = int(time()) - DAY
    _set_baseline(1000)
    world = _World(requests_mock, pot=1000, current=10, pending=[_raw("p1", 59.99, when)])
    _exclude("p1", when, amount=5999, state=excl.PENDING, partial_amount=2700)

    sync_balance()

    assert world.deposits == [3299] and world.withdrawals == []
    (entry,) = sync_status.load()["accounts"]
    assert (entry["card_balance"], entry["excluded"]) == (4299, 2700)


def test_partly_excluded_charge_reaching_its_end_date_is_covered_in_full(ready, requests_mock):
    when = int(time()) - 31 * DAY
    _set_baseline(4299)
    world = _World(requests_mock, pot=4299, current=69.99, settled=[_raw("s1", 59.99, when)])
    exclusion = _exclude("s1", when, amount=5999, partial_amount=2700, expires_at=int(time()) - 1)

    sync_balance()

    assert world.deposits == [2700]
    assert _get(exclusion.id).end_reason == excl.EXPIRED
    ((_, body),) = world.notifications()
    assert body.startswith("The £27.00 you excluded from a £59.99 charge on American Express has reached its end date")
    assert "topped up to cover all of it" in body


def test_refund_ends_a_partly_excluded_charge(ready, requests_mock):
    when = int(time()) - 5 * DAY
    _set_baseline(4299)
    world = _World(requests_mock, pot=4299, current=10,
                   settled=[_raw("s1", 59.99, when), _raw("r1", -59.99, when + 3 * DAY, "ASOS.COM REFUND")])
    exclusion = _exclude("s1", when, amount=5999, partial_amount=2700)

    sync_balance()

    # All of it came back, so the pot no longer needs the £32.99 it covered.
    assert world.withdrawals == [3299]
    assert _get(exclusion.id).end_reason == excl.REFUNDED
    ((_, body),) = world.notifications()
    assert body == ("The £27.00 you excluded from a £59.99 charge on American Express has been refunded, "
                    "so it no longer needs excluding.")


def test_exclusions_are_reviewed_while_sync_is_switched_off(ready, requests_mock):
    SqlAlchemySettingRepository(db).save(Setting("enable_sync", "False"))
    when = int(time()) - 5 * DAY
    _set_baseline(1000)
    world = _World(requests_mock, pot=1000, current=10, settled=[_raw("s1", 300, when), _raw("r1", -300, when + DAY)])
    exclusion = _exclude("s1", when)

    sync_balance()

    assert _get(exclusion.id).end_reason == excl.REFUNDED
    assert world.deposits == [] and world.withdrawals == []


def test_old_ended_exclusions_are_purged(ready, requests_mock):
    _set_baseline(1000)
    _World(requests_mock, pot=1000, current=10)
    old = _exclude("old", int(time()) - 200 * DAY)
    SqlAlchemyExclusionRepository(db).end(old.id, excl.EXPIRED, int(time()) - 100 * DAY)

    sync_balance()

    assert _get(old.id) is None


def test_failed_notification_does_not_stop_the_sync(ready, requests_mock, caplog):
    when = int(time()) - 5 * DAY
    _set_baseline(1000)
    world = _World(requests_mock, pot=1000, current=210, settled=[_raw("s1", 300, when), _raw("r1", -100, when + DAY)])
    requests_mock.post("https://api.monzo.com/feed", exc=ConnectionError("down"))
    _exclude("s1", when)

    sync_balance()

    assert world.deposits == [20000]
    assert "Failed to send the excluded transaction notification" in caplog.text


def test_sync_runs_without_exclusions_if_they_cannot_be_loaded(ready, requests_mock, mocker, caplog):
    from sqlalchemy.exc import OperationalError

    _set_baseline(1000)
    world = _World(requests_mock, pot=1000, current=310, settled=[_raw("s1", 300, int(time()) - DAY)])
    _exclude("s1", int(time()) - DAY)
    mocker.patch("app.core.exclusion_repository.active", side_effect=OperationalError("select", {}, Exception("locked")))

    sync_balance()

    assert "Could not load excluded transactions" in caplog.text
    assert world.deposits == [30000]  # without its exclusions the card is synced in full


def test_a_failed_save_of_an_ended_exclusion_is_logged_and_retried(ready, requests_mock, mocker, caplog):
    from sqlalchemy.exc import OperationalError

    when = int(time()) - 5 * DAY
    _set_baseline(1000)
    world = _World(requests_mock, pot=1000, current=10, settled=[_raw("s1", 300, when), _raw("r1", -300, when + DAY)])
    exclusion = _exclude("s1", when)
    mocker.patch("app.core.exclusion_repository.end", side_effect=OperationalError("update", {}, Exception("locked")))

    sync_balance()

    assert "Could not save excluded transaction" in caplog.text
    assert _get(exclusion.id).active  # ended on a later run
    assert world.notifications() == []


def test_exclusion_moves_to_a_reconnected_cards_new_id(ready, requests_mock):
    when = int(time()) - 2 * DAY
    _set_baseline(1000)
    world = _World(requests_mock, pot=1000, current=310, settled=[_raw("s1", 300, when)])
    exclusion = SqlAlchemyExclusionRepository(db).add(Exclusion(
        id=None, account_type=AMEX, card_id="card-before-reconnecting", transaction_id="s1",
        description="ASOS", amount=30000, transaction_at=when, created_at=when, expires_at=int(time()) + DAY,
    ))

    sync_balance()

    assert _get(exclusion.id).card_id == "card"
    assert world.deposits == [] and world.withdrawals == []
