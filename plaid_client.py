import os

import plaid
from dotenv import load_dotenv
from plaid.api import plaid_api
from plaid.model.country_code import CountryCode
from plaid.model.item_public_token_exchange_request import ItemPublicTokenExchangeRequest
from plaid.model.link_token_create_request import LinkTokenCreateRequest
from plaid.model.link_token_create_request_update import LinkTokenCreateRequestUpdate
from plaid.model.link_token_create_request_user import LinkTokenCreateRequestUser
from plaid.model.products import Products
from plaid.model.transactions_sync_request import TransactionsSyncRequest

load_dotenv()

PLAID_ENV = os.environ.get("PLAID_ENV", "sandbox")
_HOSTS = {
    "sandbox": plaid.Environment.Sandbox,
    "production": plaid.Environment.Production,
}


def _client():
    client_id = os.environ["PLAID_CLIENT_ID"]
    secret = (
        os.environ["PLAID_SECRET_SANDBOX"]
        if PLAID_ENV == "sandbox"
        else os.environ["PLAID_SECRET_PRODUCTION"]
    )
    configuration = plaid.Configuration(
        host=_HOSTS[PLAID_ENV],
        api_key={"clientId": client_id, "secret": secret},
    )
    return plaid_api.PlaidApi(plaid.ApiClient(configuration))


def create_link_token(user_id="local-user", flavor="bank", update_access_token=None):
    """flavor picks which *additional* (non-required) products to consent to.
    "transactions" is always required — nearly every institution supports it,
    and requiring it (rather than just consenting) is what lets Link filter
    the institution picker sensibly.

    investments and liabilities are mutually exclusive here on purpose:
    consenting to "liabilities" against a pure brokerage
    dead-ends Link with a "no liability accounts" error, since those
    institutions can structurally never have a liability account, and
    consenting to "investments" against a bank with no brokerage arm has the
    same failure mode in reverse. Splitting into two flavors — one per
    institution shape — avoids asking for a consent the institution can't
    satisfy.

    update_access_token puts Link in "update mode" against an *existing* item
    instead of creating a new one — the right way to add accounts you didn't
    select the first time, or re-auth a broken login, without burning another
    slot against the item cap and without duplicating accounts/transactions
    in the database under a second item_id for the same real institution.
    Plaid requires `products` to be omitted entirely in this mode.
    """
    client = _client()
    country_codes = [CountryCode(c) for c in os.environ.get("PLAID_COUNTRY_CODES", "US").split(",")]
    kwargs = dict(
        client_name="CashFlow",
        country_codes=country_codes,
        language="en",
        user=LinkTokenCreateRequestUser(client_user_id=user_id),
    )
    if update_access_token:
        kwargs["access_token"] = update_access_token
        # Without this, update mode only re-authenticates the existing login —
        # it won't show the account-selection screen needed to add accounts
        # that weren't picked the first time.
        kwargs["update"] = LinkTokenCreateRequestUpdate(account_selection_enabled=True)
    else:
        kwargs["products"] = [Products("transactions")]
        kwargs["additional_consented_products"] = (
            [Products("liabilities")] if flavor == "bank" else [Products("investments")]
        )
    request = LinkTokenCreateRequest(**kwargs)
    response = client.link_token_create(request)
    return response.to_dict()["link_token"]


def exchange_public_token(public_token):
    client = _client()
    request = ItemPublicTokenExchangeRequest(public_token=public_token)
    response = client.item_public_token_exchange(request)
    body = response.to_dict()
    return body["access_token"], body["item_id"]


def get_accounts(access_token):
    from plaid.model.accounts_get_request import AccountsGetRequest

    client = _client()
    response = client.accounts_get(AccountsGetRequest(access_token=access_token))
    return response.to_dict()["accounts"]


def sync_transactions(access_token, cursor=None):
    """One page of the Plaid transactions/sync endpoint.

    Returns (added, modified, removed, next_cursor, has_more). Caller loops
    while has_more is True to drain all pages.
    """
    client = _client()
    request = TransactionsSyncRequest(access_token=access_token, cursor=cursor) if cursor else TransactionsSyncRequest(
        access_token=access_token
    )
    response = client.transactions_sync(request).to_dict()
    return (
        response["added"],
        response["modified"],
        response["removed"],
        response["next_cursor"],
        response["has_more"],
    )


def get_investment_holdings(access_token):
    """Returns (holdings, securities). Raises plaid.ApiException if the linked
    item wasn't set up with the Investments product (e.g. a plain checking-only
    bank) — callers should catch that and skip, not fail the whole sync."""
    from plaid.model.investments_holdings_get_request import InvestmentsHoldingsGetRequest

    client = _client()
    response = client.investments_holdings_get(InvestmentsHoldingsGetRequest(access_token=access_token)).to_dict()
    return response["holdings"], response["securities"]


def get_liabilities(access_token):
    """Returns a dict with 'credit', 'mortgage', 'student' lists (whichever
    apply). Raises plaid.ApiException if the item has no liability accounts."""
    from plaid.model.liabilities_get_request import LiabilitiesGetRequest

    client = _client()
    response = client.liabilities_get(LiabilitiesGetRequest(access_token=access_token)).to_dict()
    return response["liabilities"]
