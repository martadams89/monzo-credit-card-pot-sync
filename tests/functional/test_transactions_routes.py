"""The Transactions page: listing card transactions and excluding a charge."""

import datetime
import html
import re
from time import time
from urllib.parse import urlparse

import pytest

from app import sync_status
from app.domain import exclusions as excl
from app.domain.accounts import TrueLayerAccount
from app.domain.auth_providers import AuthProviderType
from app.domain.exclusions import Exclusion
from app.domain.settings import Setting
from app.extensions import db
from app.models.account import AccountModel
from app.models.account_repository import SqlAlchemyAccountRepository
from app.models.exclusion_repository import SqlAlchemyExclusionRepository
from app.models.setting_repository import SqlAlchemySettingRepository
from app.web.transactions import short_date

AMEX = AuthProviderType.AMEX.value
DAY = excl.DAY
TRUELAYER = "https://api.truelayer.com/data/v1"
SETTLED = re.compile(rf"{re.escape(TRUELAYER)}/cards/(\w+)/transactions\?")


def _iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, tz=datetime.UTC).isoformat()


def _raw(id, amount, when, description="ASOS.COM LTD"):
    return {"transaction_id": id, "amount": amount, "timestamp": _iso(when), "description": description}


def _mock_card(requests_mock, *, pending=(), settled=(), provider="AMEX", cards=None):
    cards = cards or [{"account_id": "card", "provider": {"display_name": provider}}]
    requests_mock.get(f"{TRUELAYER}/cards", json={"results": cards})
    for card in cards:
        requests_mock.get(f"{TRUELAYER}/cards/{card['account_id']}/transactions/pending", json={"results": list(pending)})
    return requests_mock.get(SETTLED, json={"results": list(settled)})


def _page(test_client):
    response = test_client.get("/transactions/")
    assert response.status_code == 200
    return re.sub(r"\s+", " ", html.unescape(response.data.decode()))


def _flashes(test_client):
    with test_client.session_transaction() as session:
        return [message for _, message in session.get("_flashes", [])]


def _repo():
    return SqlAlchemyExclusionRepository(db)


def _exclude(transaction_id="s1", when=None, **kwargs):
    when = when or int(time()) - 2 * DAY
    values = {
        "id": None, "account_type": AMEX, "card_id": "card", "transaction_id": transaction_id,
        "description": "ASOS.COM LTD", "amount": 30000, "transaction_at": when, "created_at": when,
        "expires_at": int(time()) + 20 * DAY,
    }
    values.update(kwargs)
    return _repo().add(Exclusion(**values))


@pytest.fixture
def sync_requests(mocker):
    return mocker.patch("app.web.transactions.scheduler")


# --- the page ---------------------------------------------------------------------


def test_page_lists_recent_transactions_newest_first(test_client, seed_data, requests_mock):
    now = int(time())
    _mock_card(
        requests_mock,
        pending=[_raw("p1", 300, now - 3600, "NEW ORDER")],
        settled=[_raw("s1", 25.5, now - 5 * DAY, "OLD COFFEE"), _raw("r1", -40, now - 2 * DAY, "SOME REFUND")],
    )

    page = _page(test_client)

    assert 'href="/transactions/"' in page  # in the menu
    assert page.index("NEW ORDER") < page.index("SOME REFUND") < page.index("OLD COFFEE")
    assert "Pending" in page
    assert "+£40.00" in page and "£300.00" in page and "£25.50" in page
    # Charges can be excluded; the refund can't.
    assert page.count('name="transaction_id"') == 2
    assert 'value="p1"' in page and 'value="s1"' in page and 'value="r1"' not in page


def test_excluded_charge_is_marked_and_listed_with_its_options(test_client, seed_data, requests_mock):
    when = int(time()) - 2 * DAY
    _mock_card(requests_mock, settled=[_raw("settled-id", 300, when + DAY)])
    exclusion = _exclude("pending-id", when, state=excl.PENDING)

    page = _page(test_client)

    assert ">Excluded</span>" in page
    assert 'value="settled-id"' not in page  # matched after settling, so no Exclude button
    assert "Include again" in page and "Extend 30 days" in page
    assert f'name="exclusion_id" value="{exclusion.id}"' in page
    assert "Ends in 19 days" in page


def test_missing_charge_says_nothing_is_taken_off(test_client, seed_data, requests_mock):
    _mock_card(requests_mock)
    _exclude(state=excl.MISSING)
    assert "Not on the card right now, so nothing is taken off" in _page(test_client)


def test_extend_is_hidden_at_the_maximum(test_client, seed_data, requests_mock):
    _mock_card(requests_mock)
    when = int(time()) - 70 * DAY
    _exclude(when=when, expires_at=when + excl.MAX_EXCLUSION_AGE_DAYS * DAY)
    page = _page(test_client)
    assert "Include again" in page and "Extend 30 days" not in page


def test_recently_ended_exclusions_are_shown(test_client, seed_data, requests_mock):
    _mock_card(requests_mock)
    refunded = _exclude("a", description="REFUNDED SHOP")
    _repo().end(refunded.id, excl.REFUNDED, int(time()) - 3600,
                refund=excl.CardTransaction("r", "card", "x", -12000, int(time()), False))
    expired = _exclude("b", description="EXPIRED SHOP")
    _repo().end(expired.id, excl.EXPIRED, int(time()))
    included = _exclude("c", description="INCLUDED SHOP")
    _repo().end(included.id, excl.INCLUDED, int(time()))

    page = _page(test_client)

    assert "Recently ended" in page
    assert "Refund of £120.00 arrived 1 hour ago" in page
    assert "Reached its end date" in page and "Included again just now" in page


def test_pending_charge_on_a_card_that_does_not_count_them_waits_to_settle(test_client, seed_data, requests_mock):
    _mock_card(requests_mock, provider="BARCLAYCARD", pending=[_raw("p1", 300, time())])
    page = _page(test_client)
    assert "Exclude once settled" in page and 'value="p1"' not in page


def test_cards_are_named_when_a_connection_has_several(test_client, seed_data, requests_mock):
    _mock_card(requests_mock, settled=[_raw("s1", 5, time())], cards=[
        {"account_id": "c1", "display_name": "Gold", "partial_card_number": "1001", "provider": {"display_name": "AMEX"}},
        {"account_id": "c2", "provider": {"display_name": "AMEX"}},
    ])
    page = _page(test_client)
    assert "Gold ending 1001" in page and " &middot; Card" not in page


def test_expired_token_is_not_refreshed_by_the_page(test_client, seed_data, requests_mock):
    record = AccountModel.query.filter_by(type=AMEX).one()
    record.token_expiry = int(time()) - 10
    db.session.commit()

    page = _page(test_client)

    assert "once the next sync has refreshed this connection" in page
    assert not requests_mock.called


def test_truelayer_error_is_reported_on_the_page(test_client, seed_data, requests_mock):
    requests_mock.get(f"{TRUELAYER}/cards", status_code=500)
    assert "Couldn't load transactions from TrueLayer right now" in _page(test_client)


def test_page_without_cards_points_to_connecting_one(test_client):
    assert "Connect a credit card" in _page(test_client)


def test_page_with_no_recent_transactions(test_client, seed_data, requests_mock):
    _mock_card(requests_mock)
    assert "No transactions in the last 30 days." in _page(test_client)


# --- excluding ------------------------------------------------------------------------


def _post_exclude(test_client, transaction_id="s1", account_type=AMEX, card_id="card"):
    return test_client.post("/transactions/exclude", data={
        "account_type": account_type, "card_id": card_id, "transaction_id": transaction_id,
        "amount": "1",  # ignored: the amount comes from TrueLayer
    })


def test_exclude_saves_the_charge_as_truelayer_reports_it(test_client, seed_data, requests_mock, sync_requests):
    when = int(time()) - 2 * DAY
    _mock_card(requests_mock, settled=[{**_raw("s1", 300, when, "ASOS.COM LTD"), "merchant_name": "ASOS",
                                        "normalised_provider_transaction_id": "stable"}])

    response = _post_exclude(test_client)

    assert response.status_code == 302 and urlparse(response.location).path == "/transactions/"
    (saved,) = _repo().active()
    assert (saved.account_type, saved.card_id, saved.transaction_id, saved.amount) == (AMEX, "card", "s1", 30000)
    assert (saved.description, saved.merchant_name, saved.provider_transaction_id) == ("ASOS.COM LTD", "ASOS", "stable")
    assert (saved.transaction_at, saved.state, saved.refunds_after) == (when, excl.SETTLED, None)
    assert saved.expires_at - saved.created_at == 30 * DAY
    assert sync_requests.modify_job.called
    (message,) = _flashes(test_client)
    assert message.startswith("Excluded £300.00 at ASOS")


def test_exclude_a_pending_amex_charge(test_client, seed_data, requests_mock, sync_requests):
    _mock_card(requests_mock, pending=[_raw("p1", 300, time())])
    _post_exclude(test_client, "p1")
    assert _repo().active()[0].state == excl.PENDING


@pytest.mark.parametrize("setup, transaction_id, message", [
    (lambda rm: _mock_card(rm, settled=[_raw("r1", -40, time())]), "r1", "Only charges can be excluded."),
    (lambda rm: _mock_card(rm), "nope", "That transaction isn't listed any more."),
    (lambda rm: _mock_card(rm, provider="BARCLAYCARD", pending=[_raw("p1", 300, time())]), "p1", "doesn't count a charge until it has settled"),
    (lambda rm: _mock_card(rm, settled=[_raw("s1", 300, time() - 85 * DAY)]), "s1", "only be excluded for 80 days"),
    (lambda rm: rm.get(f"{TRUELAYER}/cards", status_code=500), "s1", "Couldn't load transactions from TrueLayer"),
])
def test_exclude_refusals(test_client, seed_data, requests_mock, sync_requests, setup, transaction_id, message):
    setup(requests_mock)
    _post_exclude(test_client, transaction_id)
    assert _repo().active() == []
    assert any(message in m for m in _flashes(test_client))
    assert not sync_requests.modify_job.called


def test_exclude_unknown_account(test_client, seed_data):
    _post_exclude(test_client, account_type="Nope")
    assert _flashes(test_client) == ["Account not found"]


def test_exclude_unknown_card(test_client, seed_data, requests_mock, sync_requests):
    _mock_card(requests_mock, settled=[_raw("s1", 300, time())])
    _post_exclude(test_client, card_id="other")
    assert _repo().active() == []


def test_exclude_with_an_expired_token(test_client, seed_data):
    record = AccountModel.query.filter_by(type=AMEX).one()
    record.token_expiry = int(time()) - 10
    db.session.commit()
    _post_exclude(test_client)
    assert "once the next sync has refreshed this connection" in _flashes(test_client)[0]


def test_exclude_twice_is_refused(test_client, seed_data, requests_mock, sync_requests):
    when = int(time()) - 2 * DAY
    _mock_card(requests_mock, settled=[_raw("s1", 300, when + DAY)])
    _exclude("p1", when, state=excl.PENDING)  # the same charge, excluded while pending

    _post_exclude(test_client)

    assert len(_repo().active()) == 1
    assert _flashes(test_client) == ["That charge is already excluded."]


def test_refund_already_on_the_card_does_not_end_the_new_exclusion(test_client, seed_data, requests_mock, sync_requests):
    when = int(time()) - 3 * DAY
    _mock_card(requests_mock, settled=[_raw("s1", 300, when), _raw("r1", -50, when + DAY, "ASOS REFUND")])

    _post_exclude(test_client)

    (saved,) = _repo().active()
    assert saved.refunds_after == when + DAY
    assert "A £50.00 refund from them is already on the card" in _flashes(test_client)[0]


# --- include again and extend ----------------------------------------------------------------


def test_include_again_ends_the_exclusion(test_client, seed_data, sync_requests):
    exclusion = _exclude()
    response = test_client.post("/transactions/include", data={"exclusion_id": exclusion.id})
    assert response.status_code == 302
    assert _repo().get(exclusion.id).end_reason == excl.INCLUDED
    assert sync_requests.modify_job.called
    assert "is counted again" in _flashes(test_client)[0]


def test_extend_adds_thirty_days(test_client, seed_data):
    exclusion = _exclude()
    test_client.post("/transactions/extend", data={"exclusion_id": exclusion.id})
    assert _repo().get(exclusion.id).expires_at == exclusion.expires_at + 30 * DAY
    assert "now stays excluded until" in _flashes(test_client)[0]


def test_extend_at_the_maximum_is_refused(test_client, seed_data):
    when = int(time()) - 70 * DAY
    exclusion = _exclude(when=when, expires_at=when + excl.MAX_EXCLUSION_AGE_DAYS * DAY)
    test_client.post("/transactions/extend", data={"exclusion_id": exclusion.id})
    assert _repo().get(exclusion.id).expires_at == exclusion.expires_at
    assert "only be excluded for 80 days" in _flashes(test_client)[0]


@pytest.mark.parametrize("route", ["include", "extend"])
@pytest.mark.parametrize("exclusion_id", ["", "abc", "999"])
def test_include_and_extend_unknown_exclusion(test_client, seed_data, route, exclusion_id):
    test_client.post(f"/transactions/{route}", data={"exclusion_id": exclusion_id})
    assert _flashes(test_client) == ["That exclusion has already ended."]


def test_include_an_ended_exclusion(test_client, seed_data):
    exclusion = _exclude()
    _repo().end(exclusion.id, excl.EXPIRED, int(time()))
    test_client.post("/transactions/include", data={"exclusion_id": exclusion.id})
    assert _repo().get(exclusion.id).end_reason == excl.EXPIRED
    assert _flashes(test_client) == ["That exclusion has already ended."]


def test_request_sync_tolerates_no_scheduler(test_client, seed_data, mocker):
    mocker.patch("app.web.transactions.scheduler.modify_job", side_effect=RuntimeError("not running"))
    exclusion = _exclude()
    response = test_client.post("/transactions/include", data={"exclusion_id": exclusion.id})
    assert response.status_code == 302


# --- elsewhere ----------------------------------------------------------------------------------


def test_dashboard_says_how_much_is_excluded(test_client, seed_data):
    SqlAlchemySettingRepository(db).save(Setting("monzo_client_id", "id"))
    SqlAlchemySettingRepository(db).save(Setting("truelayer_client_id", "id"))
    sync_status.save([{
        "type": AMEX, "provider": AMEX, "icon": "amex.svg", "card_balance": 1000, "pot_id": "pot_id",
        "pot_name": "Cards", "pot_balance": 1000, "cooldown_until": None, "consent_expires_at": None,
        "excluded": 30000,
    }], time())

    page = html.unescape(test_client.get("/").data.decode())

    assert re.search(r"Leaves out .*£300\.00.* of excluded charges", page)


def test_short_date():
    this_year = datetime.datetime.now(datetime.UTC).year
    assert short_date(datetime.datetime(this_year, 3, 4, tzinfo=datetime.UTC).timestamp()) == "4 Mar"
    assert short_date(datetime.datetime(2020, 3, 4, tzinfo=datetime.UTC).timestamp()) == "4 Mar 2020"
    assert short_date(None) == ""


def test_new_connection_with_the_same_name_starts_without_exclusions(test_client, seed_data):
    _exclude()
    accounts = SqlAlchemyAccountRepository(db)
    accounts.delete(AMEX)
    accounts.save(TrueLayerAccount(AMEX, "a", "r", int(time()) + 1000, "pot_id"))
    assert _repo().active(AMEX) == []
