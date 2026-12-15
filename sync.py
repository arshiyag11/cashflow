import json
from collections import defaultdict
from datetime import date

from plaid.exceptions import ApiException

import db
import plaid_client


def _txn_row(t):
    """Map a Plaid transaction to a DB row.

    Keeps every scalar field Plaid gives us plus the full raw object in
    raw_json, so nothing is thrown away at ingestion time.
    """
    location = t.get("location") or {}
    pfc = t.get("personal_finance_category") or {}

    return {
        "transaction_id": t["transaction_id"],
        "account_id": t["account_id"],
        "date": t.get("date"),
        "authorized_date": t.get("authorized_date"),
        "name": t.get("name"),
        "merchant_name": t.get("merchant_name"),
        "amount": t.get("amount"),
        "iso_currency_code": t.get("iso_currency_code"),
        "unofficial_currency_code": t.get("unofficial_currency_code"),
        "category_primary": pfc.get("primary"),
        "category_detailed": pfc.get("detailed"),
        "payment_channel": t.get("payment_channel"),
        "pending": int(bool(t.get("pending"))),
        "account_owner": t.get("account_owner"),
        "check_number": t.get("check_number"),
        "transaction_code": t.get("transaction_code"),
        "website": t.get("website"),
        "logo_url": t.get("logo_url"),
        "location_address": location.get("address"),
        "location_city": location.get("city"),
        "location_region": location.get("region"),
        "location_postal_code": location.get("postal_code"),
        "location_country": location.get("country"),
        "location_store_number": location.get("store_number"),
        "location_lat": location.get("lat"),
        "location_lon": location.get("lon"),
        "raw_json": json.dumps(t, default=str),
    }


def _liability_row(account_id, liability_type, item):
    """Flatten Plaid liability data into one row per account."""
    apr = None
    min_payment = None

    if liability_type == "credit":
        aprs = item.get("aprs") or []

        purchase_apr = next(
            (a for a in aprs if a.get("apr_type") == "purchase_apr"),
            None,
        )

        apr = (purchase_apr or (aprs[0] if aprs else {})).get(
            "apr_percentage"
        )
        min_payment = item.get("minimum_payment_amount")

    elif liability_type == "mortgage":
        apr = (item.get("interest_rate") or {}).get("percentage")
        min_payment = item.get("next_monthly_payment")

    elif liability_type == "student":
        apr = item.get("interest_rate_percentage")
        min_payment = item.get("minimum_payment_amount")

    return {
        "account_id": account_id,
        "liability_type": liability_type,
        "apr_percentage": apr,
        "minimum_payment_amount": min_payment,
        "next_payment_due_date": item.get("next_payment_due_date"),
        "last_payment_amount": item.get("last_payment_amount"),
        "last_payment_date": item.get("last_payment_date"),
        "origination_principal_amount": item.get(
            "origination_principal_amount"
        ),
        "raw_json": json.dumps(item, default=str),
    }


def sync_item(conn, item_row):
    access_token = item_row["access_token"]
    item_id = item_row["item_id"]
    cursor = item_row["cursor"]
    today = date.today().isoformat()

    # ------------------------------------------------------------------
    # Accounts + balances
    # ------------------------------------------------------------------

    for account in plaid_client.get_accounts(access_token):
        balances = account.get("balances") or {}

        db.upsert_account(
            conn,
            {
                "account_id": account["account_id"],
                "item_id": item_id,
                "name": account.get("name"),
                "official_name": account.get("official_name"),
                "type": str(account.get("type")),
                "subtype": str(account.get("subtype")),
                "mask": account.get("mask"),
                "current_balance": balances.get("current"),
                "available_balance": balances.get("available"),
                "credit_limit": balances.get("limit"),
                "balance_iso_currency_code": balances.get(
                    "iso_currency_code"
                ),
                "balance_updated_at": balances.get(
                    "last_updated_datetime"
                ),
                "raw_json": json.dumps(account, default=str),
            },
        )

        db.upsert_balance_snapshot(
            conn,
            account["account_id"],
            today,
            balances.get("current"),
            balances.get("available"),
            balances.get("iso_currency_code"),
        )

    # ------------------------------------------------------------------
    # Transactions
    # ------------------------------------------------------------------

    has_more = True

    while has_more:
        (
            added,
            modified,
            removed,
            next_cursor,
            has_more,
        ) = plaid_client.sync_transactions(
            access_token,
            cursor,
        )

        for t in added + modified:
            db.upsert_transaction(
                conn,
                _txn_row(t),
            )

        for r in removed:
            db.delete_transaction(
                conn,
                r["transaction_id"],
            )

        cursor = next_cursor
        db.update_item_cursor(
            conn,
            item_id,
            cursor,
        )

    # ------------------------------------------------------------------
    # Investment holdings
    # ------------------------------------------------------------------

    try:
        holdings, securities = plaid_client.get_investment_holdings(
            access_token
        )

    except ApiException:
        # Item has no investment accounts.
        pass

    else:
        # Update security information first.
        for s in securities:
            db.upsert_security(
                conn,
                {
                    "security_id": s["security_id"],
                    "name": s.get("name"),
                    "ticker_symbol": s.get("ticker_symbol"),
                    "type": s.get("type"),
                    "close_price": s.get("close_price"),
                    "close_price_as_of": s.get("close_price_as_of"),
                    "iso_currency_code": s.get("iso_currency_code"),
                    "raw_json": json.dumps(s, default=str),
                },
            )

        # The database allows only one current holding for each
        # (account_id, security_id) pair.
        #
        # If Plaid returns the same position more than once, do NOT
        # sum the records. Summing could double-count the portfolio value.
        #
        # Use a nested dictionary so each security appears only once
        # per account.
        by_account = defaultdict(dict)

        for h in holdings:
            account_id = h["account_id"]
            security_id = h["security_id"]

            by_account[account_id][security_id] = h

        for account_id, holdings_by_security in by_account.items():
            account_holdings = list(
                holdings_by_security.values()
            )

            db.replace_holdings(
                conn,
                account_id,
                [
                    {
                        "account_id": account_id,
                        "security_id": h["security_id"],
                        "quantity": h.get("quantity"),
                        "institution_value": h.get("institution_value"),
                        "institution_price": h.get(
                            "institution_price"
                        ),
                        "cost_basis": h.get("cost_basis"),
                        "as_of_date": h.get(
                            "institution_price_as_of"
                        ),
                        "raw_json": json.dumps(
                            h,
                            default=str,
                        ),
                    }
                    for h in account_holdings
                ],
            )

            # Sum only the deduplicated holdings.
            total_value = sum(
                h.get("institution_value") or 0
                for h in account_holdings
            )

            db.upsert_holding_snapshot(
                conn,
                account_id,
                today,
                total_value,
            )

    # ------------------------------------------------------------------
    # Liabilities
    # ------------------------------------------------------------------

    try:
        liabilities = plaid_client.get_liabilities(
            access_token
        )

    except ApiException:
        # Item has no liability accounts.
        pass

    else:
        for liability_type in (
            "credit",
            "mortgage",
            "student",
        ):
            for item in liabilities.get(liability_type) or []:
                db.upsert_liability(
                    conn,
                    _liability_row(
                        item["account_id"],
                        liability_type,
                        item,
                    ),
                )

def _plaid_error(e):
    """Pull (error_code, display message) out of a Plaid ApiException body."""
    try:
        body = json.loads(e.body)
    except (TypeError, ValueError):
        return None, str(e)
    return body.get("error_code"), body.get("display_message") or body.get("error_message")


def sync_all():
    """Sync every linked item. One broken item (e.g. ITEM_LOGIN_REQUIRED after
    an expired OAuth grant) is rolled back and reported instead of aborting the
    whole sync. Returns (synced_count, failures) where failures is a list of
    dicts with item_id, institution_name, error_code, message."""
    db.init_db()
    synced = 0
    failures = []

    with db.get_conn() as conn:
        items = db.list_items(conn)

        for item_row in items:
            try:
                sync_item(
                    conn,
                    item_row,
                )
            except ApiException as e:
                conn.rollback()
                error_code, message = _plaid_error(e)
                db.record_item_sync_result(conn, item_row["item_id"], error_code or "UNKNOWN", message)
                conn.commit()
                failures.append(
                    {
                        "item_id": item_row["item_id"],
                        "institution_name": item_row["institution_name"],
                        "error_code": error_code,
                        "message": message,
                    }
                )
            else:
                db.record_item_sync_result(conn, item_row["item_id"])
                conn.commit()
                synced += 1

    return synced, failures


if __name__ == "__main__":
    n, failures = sync_all()
    print(f"Synced {n} linked item(s).")
    for f in failures:
        print(f"Failed: {f['institution_name'] or f['item_id']} — {f['error_code']}: {f['message']}")