"""With sign in on, Transactions asks you to confirm it's you once it hasn't been used
for a while (see app.security), because excluding a charge moves money."""

from time import time
from urllib.parse import urlparse

import pyotp
import pytest

from app import security
from app.extensions import db
from app.models.passkey import PasskeyModel

PASSWORD = "correct horse battery"
TOTP_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
TRUELAYER = "https://api.truelayer.com/data/v1"
STALE = security.CONFIRM_SECONDS + 60


@pytest.fixture(autouse=True)
def _reset_throttle(monkeypatch):
    monkeypatch.delenv("POT_SYNC_DISABLE_AUTH", raising=False)
    security.reset_throttle()
    yield
    security.reset_throttle()


@pytest.fixture
def cards(requests_mock):
    requests_mock.get(f"{TRUELAYER}/cards", json={"results": [{"account_id": "card", "provider": {"display_name": "AMEX"}}]})
    requests_mock.get(f"{TRUELAYER}/cards/card/transactions/pending", json={"results": []})
    requests_mock.get(f"{TRUELAYER}/cards/card/transactions", json={"results": []})
    return requests_mock


@pytest.fixture
def signed_in(test_client, seed_data):
    """Sign in on, signed in just now."""
    security.set_password(PASSWORD)
    security.set_setting("auth_mode", security.AUTH_MODE_PASSWORD)
    response = test_client.post("/login", data={"password": PASSWORD})
    assert response.status_code == 302
    return test_client


def _age_confirmation(client, seconds=STALE):
    with client.session_transaction() as session:
        session["confirmed_at"] = time() - seconds


def _target(response):
    parsed = urlparse(response.location)
    return parsed.path + (f"?{parsed.query}" if parsed.query else "")


def _next(client):
    with client.session_transaction() as session:
        return session.get("next")


def test_sign_in_off_never_asks(test_client, seed_data, cards):
    response = test_client.get("/transactions/")
    assert response.status_code == 200
    assert b"Lock now" not in response.data


def test_signing_in_counts_as_confirming(signed_in, cards):
    response = signed_in.get("/transactions/")
    assert response.status_code == 200
    assert b"Locks after 15 minutes without use" in response.data and b"Lock now" in response.data


def test_stale_confirmation_asks_again_and_returns_to_the_same_list(signed_in, cards):
    _age_confirmation(signed_in)

    response = signed_in.get("/transactions/?q=asos&page=2")

    assert _target(response) == "/login/confirm"
    assert _next(signed_in) == "/transactions/?q=asos&page=2"
    page = signed_in.get("/login/confirm")
    assert page.status_code == 200 and b"Confirm it's you" in page.data
    assert b'name="code"' not in page.data and b"Use a passkey" not in page.data

    response = signed_in.post("/login/confirm", data={"password": PASSWORD})

    assert _target(response) == "/transactions/?q=asos&page=2"
    assert signed_in.get("/transactions/?q=asos&page=2").status_code == 200


def test_using_the_page_keeps_it_unlocked(signed_in, cards):
    _age_confirmation(signed_in, security.CONFIRM_SECONDS - 60)
    assert signed_in.get("/transactions/").status_code == 200
    with signed_in.session_transaction() as session:
        assert time() - session["confirmed_at"] < 5


def test_wrong_password_is_refused_and_counted(signed_in, cards):
    _age_confirmation(signed_in)
    signed_in.get("/transactions/")

    response = signed_in.post("/login/confirm", data={"password": "nope"})

    assert response.status_code == 401 and b"Incorrect password" in response.data
    assert _target(signed_in.get("/transactions/")) == "/login/confirm"


def test_confirming_needs_the_authenticator_code_when_2fa_is_on(signed_in, cards):
    security.set_setting("auth_totp_secret", TOTP_SECRET)
    _age_confirmation(signed_in)
    signed_in.get("/transactions/")
    assert b'name="code"' in signed_in.get("/login/confirm").data

    refused = signed_in.post("/login/confirm", data={"password": PASSWORD, "code": "000000"})
    assert refused.status_code == 401 and b"That password or code didn" in refused.data

    accepted = signed_in.post("/login/confirm", data={"password": PASSWORD, "code": pyotp.TOTP(TOTP_SECRET).now()})
    assert _target(accepted) == "/transactions/"


def test_confirm_page_offers_a_passkey_when_one_is_registered(signed_in):
    db.session.add(PasskeyModel(credential_id="cred", public_key=b"k", sign_count=0, name="Phone", created_at=1))
    db.session.commit()
    _age_confirmation(signed_in)
    assert b"Use a passkey" in signed_in.get("/login/confirm").data


def test_confirming_is_throttled_with_sign_in(signed_in, cards):
    _age_confirmation(signed_in)
    for _ in range(security.MAX_FAILED_ATTEMPTS):
        signed_in.post("/login/confirm", data={"password": "nope"})
    response = signed_in.post("/login/confirm", data={"password": PASSWORD})
    assert response.status_code == 429
    assert _target(signed_in.get("/transactions/")) == "/login/confirm"


def test_a_change_after_the_page_locked_asks_first_and_changes_nothing(signed_in, cards, mocker):
    sync = mocker.patch("app.web.transactions.scheduler")
    _age_confirmation(signed_in)

    response = signed_in.post("/transactions/exclude", data={
        "account_type": "American Express", "card_id": "card", "transaction_id": "s1", "back": "show=charges",
    })

    assert _target(response) == "/login/confirm"
    assert _next(signed_in) == "/transactions/?show=charges"
    assert not sync.modify_job.called
    page = signed_in.get("/login/confirm")
    assert b"Confirm it&#39;s you, then make the change again." in page.data


@pytest.mark.parametrize("route", ["include", "extend", "amount"])
def test_every_change_is_guarded(signed_in, route):
    _age_confirmation(signed_in)
    assert _target(signed_in.post(f"/transactions/{route}", data={"exclusion_id": "1"})) == "/login/confirm"


def test_lock_now(signed_in, cards):
    response = signed_in.post("/transactions/lock")
    assert _target(response) == "/"
    with signed_in.session_transaction() as session:
        assert "confirmed_at" not in session
        assert "Transactions is locked" in session["_flashes"][0][1]
    assert _target(signed_in.get("/transactions/")) == "/login/confirm"


def test_lock_when_sign_in_is_off_just_goes_home(test_client, seed_data):
    response = test_client.post("/transactions/lock")
    assert _target(response) == "/"
    with test_client.session_transaction() as session:
        assert "_flashes" not in session


def test_signed_out_visitors_sign_in_first(signed_in):
    signed_in.post("/logout")
    assert _target(signed_in.get("/transactions/")) == "/login"
    assert _target(signed_in.get("/login/confirm")) == "/login"


def test_confirm_page_sends_you_on_when_nothing_needs_confirming(signed_in, cards):
    # Already confirmed: straight to Transactions.
    assert _target(signed_in.get("/login/confirm")) == "/transactions/"
    # Turned off: likewise, whatever the age.
    security.set_setting("confirm_transactions", False)
    _age_confirmation(signed_in)
    assert _target(signed_in.post("/login/confirm", data={"password": "nope"})) == "/transactions/"
    assert signed_in.get("/transactions/").status_code == 200


def test_escape_hatch_skips_confirming(signed_in, cards, monkeypatch):
    _age_confirmation(signed_in)
    monkeypatch.setenv("POT_SYNC_DISABLE_AUTH", "true")
    assert signed_in.get("/transactions/").status_code == 200


# --- the setting ------------------------------------------------------------------------------


def test_setting_is_on_by_default_and_shown(signed_in):
    assert security.confirm_transactions_enabled()
    page = signed_in.get("/settings/security/").data
    assert b"Confirm it's you for Transactions" in page and b"hasn't been used for 15 minutes" in page


def test_turning_it_off_needs_the_current_password(signed_in):
    refused = signed_in.post("/settings/security/transactions", data={"enabled": "0", "current_password": "nope"})
    assert _target(refused) == "/settings/security/"
    assert security.confirm_transactions_enabled()

    signed_in.post("/settings/security/transactions", data={"enabled": "0", "current_password": PASSWORD})
    assert not security.confirm_transactions_enabled()


def test_turning_it_on_needs_no_password(signed_in):
    security.set_setting("confirm_transactions", False)
    signed_in.post("/settings/security/transactions", data={"enabled": "1"})
    assert security.confirm_transactions_enabled()


def test_setting_says_it_needs_sign_in(test_client, seed_data):
    assert b"This only applies once sign in is on." in test_client.get("/settings/security/").data
