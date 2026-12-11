"""The Transactions page: listing card transactions and excluding a charge."""

import datetime
import html
import re
from time import time
from urllib.parse import parse_qs, urlparse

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


def _page(test_client, query=""):
    response = test_client.get(f"/transactions/{query}")
    assert response.status_code == 200
    return re.sub(r"\s+", " ", html.unescape(response.data.decode()))


def _text(page):
    """The page's visible words, without its markup."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page))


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


def test_pending_charge_on_any_card_can_be_excluded(test_client, seed_data, requests_mock, sync_requests):
    _mock_card(requests_mock, provider="BARCLAYCARD", pending=[_raw("p1", 300, time())])
    page = _page(test_client)
    assert 'value="p1"' in page
    assert "doesn't count a charge until it settles, so it's taken off from then." in page

    _post_exclude(test_client, "p1")

    (saved,) = _repo().active()
    assert saved.state == excl.PENDING
    assert "doesn't count a charge until it settles, so it's taken off from then." in _flashes(test_client)[0]
    # Listed as waiting, and not counted in what the pot leaves out yet.
    text = _text(_page(test_client))
    assert "Pending, taken off once it settles" in text
    assert "Excluded 1 charge" in text and "not covered by the pot" not in text


def test_pending_charge_on_a_card_that_counts_them_starts_straight_away(test_client, seed_data, requests_mock):
    _mock_card(requests_mock, pending=[_raw("p1", 300, time())])
    _exclude("p1", state=excl.PENDING, amount=30000)
    text = _text(_page(test_client))
    assert "Pending, taken off once it settles" not in text
    assert "£300.00 not covered by the pot" in text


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


def _from_dates(requests_mock):
    """The `from` dates of the settled transaction requests made."""
    return [parse_qs(urlparse(r.url).query)["from"][0] for r in requests_mock.request_history if SETTLED.match(r.url)]


def _days_ago(days):
    return datetime.datetime.fromtimestamp(time() - days * DAY, tz=datetime.UTC).strftime("%Y-%m-%d")


def _add_barclaycard():
    barclaycard = TrueLayerAccount(AuthProviderType.BARCLAYCARD.value, "bc_token", "bc_refresh", time() + 10000, "pot_id")
    SqlAlchemyAccountRepository(db).save(barclaycard)


def test_connections_share_one_list_newest_first(test_client, seed_data, requests_mock):
    _add_barclaycard()
    now = int(time())
    amex = {"Authorization": "Bearer access_token"}
    barclaycard = {"Authorization": "Bearer bc_token"}
    requests_mock.get(f"{TRUELAYER}/cards", request_headers=amex,
                      json={"results": [{"account_id": "amex-card", "provider": {"display_name": "AMEX"}}]})
    requests_mock.get(f"{TRUELAYER}/cards", request_headers=barclaycard, json={"results": [
        {"account_id": "bc1", "display_name": "Platinum", "partial_card_number": "1006", "provider": {"display_name": "BARCLAYCARD"}},
        {"account_id": "bc2", "display_name": "Rewards", "partial_card_number": "2002", "provider": {"display_name": "BARCLAYCARD"}},
    ]})
    requests_mock.get(re.compile(r".*/transactions/pending"), json={"results": []})
    requests_mock.get(f"{TRUELAYER}/cards/amex-card/transactions", json={"results": [_raw("a1", 120, now - DAY, "AMEX SHOP")]})
    requests_mock.get(f"{TRUELAYER}/cards/bc1/transactions", json={"results": [_raw("b1", 80, now - 3600, "BARCLAY SHOP")]})
    requests_mock.get(f"{TRUELAYER}/cards/bc2/transactions", json={"results": [_raw("b2", 10, now - 2 * DAY, "OTHER SHOP")]})

    page = _page(test_client)

    assert page.count('class="txn-row ') == 3
    assert page.index("BARCLAY SHOP") < page.index("AMEX SHOP") < page.index("OTHER SHOP")
    assert "Pending · Barclaycard" not in page and "Barclaycard · Platinum ending 1006" in page
    # One account picker covering both connections and Barclaycard's cards.
    assert '<option value="">All accounts</option>' in page
    assert '<option value="American Express" >American Express</option>' in page
    assert '<optgroup label="Barclaycard">' in page and ">All Barclaycard cards</option>" in page
    assert '<option value="Barclaycard|bc1" >Platinum ending 1006</option>' in page
    assert 'data-account="Barclaycard" data-card="Barclaycard|bc1"' in page
    # Each row says which connection to exclude it from.
    assert 'name="account_type" value="Barclaycard"' in page and 'name="account_type" value="American Express"' in page


def test_one_connection_failing_leaves_the_others_listed(test_client, seed_data, requests_mock):
    _add_barclaycard()
    requests_mock.get(f"{TRUELAYER}/cards", request_headers={"Authorization": "Bearer bc_token"}, status_code=500)
    requests_mock.get(f"{TRUELAYER}/cards", request_headers={"Authorization": "Bearer access_token"},
                      json={"results": [{"account_id": "card", "provider": {"display_name": "AMEX"}}]})
    requests_mock.get(re.compile(r".*/transactions/pending"), json={"results": []})
    requests_mock.get(SETTLED, json={"results": [_raw("s1", 300, time())]})

    page = _page(test_client)

    assert "Barclaycard: Couldn't load transactions from TrueLayer right now" in _text(page)
    assert "ASOS.COM LTD" in page
    # Two connections can be told apart, even while one of them can't be listed.
    assert '<option value="Barclaycard" >Barclaycard</option>' in page


def test_single_card_has_no_account_picker(test_client, seed_data, requests_mock):
    _mock_card(requests_mock, settled=[_raw("s1", 300, time())])
    page = _page(test_client)
    assert 'name="account"' not in page and "All accounts" not in page
    assert 'name="q"' in page and 'name="show"' in page and 'name="sort"' in page and 'name="days"' in page


def test_rows_carry_what_the_browser_filters_on(test_client, seed_data, requests_mock):
    now = int(time())
    _mock_card(requests_mock, pending=[_raw("p1", 45.5, now)],
               settled=[{**_raw("s1", 300, now - DAY, "ASOS.COM LTD"), "merchant_name": "Asos"}, _raw("r1", -20, now - DAY, "REFUND")])
    _exclude("s1")

    page = _page(test_client)

    assert re.search(r'data-amount="30000"[^>]*data-kind="charge" data-pending="0" data-excluded="1"', page)
    assert re.search(r'data-amount="4550"[^>]*data-kind="charge" data-pending="1" data-excluded="0"', page)
    assert re.search(r'data-amount="-2000"[^>]*data-kind="credit"', page)
    assert 'data-search="asos.com ltd asos american express 300.00"' in page
    assert 'data-page-size="25"' in page and "3 transactions" in page


def test_filters_in_the_query_string_are_filled_in(test_client, seed_data, requests_mock):
    _mock_card(requests_mock, settled=[_raw("s1", 300, time())])

    page = _page(test_client, "?q=asos&show=charges&sort=largest&page=3&days=7")

    assert 'name="q" type="search" value="asos"' in page
    assert '<option value="charges" selected>' in page
    assert '<option value="largest" selected>' in page
    assert '<option value="7" selected>' in page
    assert 'data-page="3"' in page
    # Excluding reloads the page with the same list.
    assert 'name="back" value="q=asos&show=charges&sort=largest&page=3&days=7"' in page
    assert _from_dates(requests_mock) == [_days_ago(7)]


@pytest.mark.parametrize("page_number", ["-2", "0", "two", "²", ""])
def test_unknown_filters_fall_back_to_the_defaults(test_client, seed_data, requests_mock, page_number):
    _mock_card(requests_mock, settled=[_raw("s1", 300, time())])

    page = _page(test_client, f"?show=nope&sort=nope&page={page_number}&days=365")

    assert '<option value="all" selected>' in page
    assert '<option value="newest" selected>' in page
    assert '<option value="30" selected>' in page
    assert 'data-page="1"' in page
    assert _from_dates(requests_mock) == [_days_ago(30)]


def test_longest_period_reaches_back_sixty_days(test_client, seed_data, requests_mock):
    _mock_card(requests_mock)
    page = _page(test_client, "?days=60")
    assert _from_dates(requests_mock) == [_days_ago(60)]
    assert "No transactions in the last 60 days." in page


def test_excluded_heading_totals_what_is_left_out(test_client, seed_data, requests_mock):
    _mock_card(requests_mock)
    _exclude("a", amount=30000)
    _exclude("b", amount=4550)
    _exclude("c", amount=999, state=excl.MISSING)  # not on the card, so nothing is taken off
    assert "Excluded 3 charges · £345.50 not covered by the pot" in _text(_page(test_client))


# --- excluding ------------------------------------------------------------------------


def _post_exclude(test_client, transaction_id="s1", account_type=AMEX, card_id="card", back=None):
    data = {
        "account_type": account_type, "card_id": card_id, "transaction_id": transaction_id,
        "amount": "1",  # ignored: the amount comes from TrueLayer
    }
    if back is not None:
        data["back"] = back
    return test_client.post("/transactions/exclude", data=data)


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


def test_exclude_looks_back_over_the_longest_period(test_client, seed_data, requests_mock, sync_requests):
    _mock_card(requests_mock, settled=[_raw("s1", 300, time() - 58 * DAY)])
    _post_exclude(test_client)
    assert _from_dates(requests_mock) == [_days_ago(65)]
    assert len(_repo().active()) == 1


@pytest.mark.parametrize("back, expected", [
    ("q=asos&page=2&days=7&sort=largest", {"q": ["asos"], "page": ["2"], "days": ["7"], "sort": ["largest"]}),
    ("account=Barclaycard%7Cbc1&show=excluded", {"account": ["Barclaycard|bc1"], "show": ["excluded"]}),
    ("next=https://example.com&q=", {}),  # only the list's own filters are kept
    ("https://example.com/", {}),
    ("", {}),
])
def test_exclude_returns_to_the_same_list(test_client, seed_data, requests_mock, sync_requests, back, expected):
    _mock_card(requests_mock, settled=[_raw("s1", 300, time())])
    response = _post_exclude(test_client, back=back)
    location = urlparse(response.location)
    assert (location.netloc, location.path) == ("", "/transactions/")
    assert parse_qs(location.query) == expected


def test_refused_exclusion_returns_to_the_same_list(test_client, seed_data):
    response = _post_exclude(test_client, account_type="Nope", back="q=shoes")
    assert response.location == "/transactions/?q=shoes"


@pytest.mark.parametrize("route", ["include", "extend"])
def test_include_and_extend_return_to_the_same_list(test_client, seed_data, sync_requests, route):
    exclusion = _exclude()
    response = test_client.post(f"/transactions/{route}", data={"exclusion_id": exclusion.id, "back": "page=2&show=excluded"})
    assert parse_qs(urlparse(response.location).query) == {"page": ["2"], "show": ["excluded"]}


def test_exclude_a_pending_amex_charge(test_client, seed_data, requests_mock, sync_requests):
    _mock_card(requests_mock, pending=[_raw("p1", 300, time())])
    _post_exclude(test_client, "p1")
    assert _repo().active()[0].state == excl.PENDING


@pytest.mark.parametrize("setup, transaction_id, message", [
    (lambda rm: _mock_card(rm, settled=[_raw("r1", -40, time())]), "r1", "Only charges can be excluded."),
    (lambda rm: _mock_card(rm), "nope", "That transaction isn't listed any more."),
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


# --- excluding part of a charge -----------------------------------------------------------------


def test_exclude_part_of_a_charge(test_client, seed_data, requests_mock, sync_requests):
    _mock_card(requests_mock, settled=[{**_raw("s1", 59.99, time() - DAY, "ASOS.COM LTD"), "merchant_name": "ASOS"}])

    test_client.post("/transactions/exclude", data={
        "account_type": AMEX, "card_id": "card", "transaction_id": "s1", "cover": "£32.99",
    })

    (saved,) = _repo().active()
    assert (saved.amount, saved.partial_amount, saved.excluded_pence, saved.covered_pence) == (5999, 2700, 2700, 3299)
    assert _flashes(test_client)[0].startswith("Excluded £27.00 of the £59.99 at ASOS: the pot covers the other £32.99 until")
    assert sync_requests.modify_job.called


@pytest.mark.parametrize("cover", ["", "0", "0.00", " "])
def test_covering_nothing_excludes_the_whole_charge(test_client, seed_data, requests_mock, sync_requests, cover):
    _mock_card(requests_mock, settled=[_raw("s1", 59.99, time())])
    test_client.post("/transactions/exclude", data={
        "account_type": AMEX, "card_id": "card", "transaction_id": "s1", "cover": cover,
    })
    (saved,) = _repo().active()
    assert saved.partial_amount is None and saved.excluded_pence == 5999


@pytest.mark.parametrize("cover, message", [
    ("abc", "Enter how much the pot should cover in pounds"),
    ("-1", "Enter how much the pot should cover in pounds"),
    ("1.234", "Enter how much the pot should cover in pounds"),
    ("59.99", "The pot can cover up to less than the whole £59.99"),
    ("60", "The pot can cover up to less than the whole £59.99"),
])
def test_exclude_refuses_an_amount_it_cannot_cover(test_client, seed_data, requests_mock, sync_requests, cover, message):
    _mock_card(requests_mock, settled=[_raw("s1", 59.99, time())])
    response = test_client.post("/transactions/exclude", data={
        "account_type": AMEX, "card_id": "card", "transaction_id": "s1", "cover": cover, "back": "q=asos",
    })
    assert _repo().active() == []
    assert message in _flashes(test_client)[0]
    assert response.location == "/transactions/?q=asos"
    assert not sync_requests.modify_job.called


def test_partly_excluded_charge_shows_what_is_left_out(test_client, seed_data, requests_mock):
    _mock_card(requests_mock, settled=[_raw("s1", 59.99, time() - DAY)])
    _exclude("s1", amount=5999, partial_amount=2700)

    page = _page(test_client)
    text = _text(page)

    assert "£27.00 excluded" in text  # on the charge in the list, which isn't struck through
    assert "line-through" not in page.split('data-amount="5999"')[1].split("</li>")[0]
    assert "Pot covers £32.99" in text and "£27.00 of £59.99" in text
    assert "Excluded 1 charge · £27.00 not covered by the pot" in text
    assert 'data-partial="2700"' in page and 'data-amount="5999"' in page


def test_change_amount_to_part_of_the_charge(test_client, seed_data, sync_requests):
    exclusion = _exclude(amount=5999)
    response = test_client.post("/transactions/amount", data={"exclusion_id": exclusion.id, "cover": "32.99", "back": "page=2"})
    assert _repo().get(exclusion.id).partial_amount == 2700
    assert _flashes(test_client) == ["The pot now covers £32.99 of the £59.99 at ASOS.COM LTD; £27.00 stays excluded."]
    assert response.location == "/transactions/?page=2"
    assert sync_requests.modify_job.called


def test_change_amount_back_to_all_of_it(test_client, seed_data, sync_requests):
    exclusion = _exclude(amount=5999, partial_amount=2700)
    test_client.post("/transactions/amount", data={"exclusion_id": exclusion.id, "cover": "0"})
    assert _repo().get(exclusion.id).partial_amount is None
    assert _flashes(test_client) == ["All of the £59.99 at ASOS.COM LTD is excluded now."]


@pytest.mark.parametrize("cover", ["", "lots", "59.99"])
def test_change_amount_refuses_a_bad_amount(test_client, seed_data, sync_requests, cover):
    exclusion = _exclude(amount=5999, partial_amount=2700)
    test_client.post("/transactions/amount", data={"exclusion_id": exclusion.id, "cover": cover})
    assert _repo().get(exclusion.id).partial_amount == 2700
    assert not sync_requests.modify_job.called


@pytest.mark.parametrize("exclusion_id", ["", "999"])
def test_change_amount_of_an_unknown_exclusion(test_client, seed_data, exclusion_id):
    test_client.post("/transactions/amount", data={"exclusion_id": exclusion_id, "cover": "1"})
    assert _flashes(test_client) == ["That exclusion has already ended."]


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
