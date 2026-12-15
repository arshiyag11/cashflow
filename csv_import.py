"""Import bank/card CSV statement exports into a standalone SQLite DB, using
the same schema as db.py, for the Plaid-free import experiment. Deliberately
does not import db.py or touch tracker.db — writes to its own file
(default csv_import_test.db) so nothing here can pollute the real trial data.

Usage: python csv_import.py [csv_data_dir] [output_db_path]
"""
import csv as csvmod
import hashlib
import sys
from pathlib import Path

import db as _db_module  # only used for its SCHEMA string, never its get_conn/DB_PATH
import categorize  # reused read-only for Zelle/merchant normalization, matches Plaid-path behavior
import sqlite3
from contextlib import contextmanager

try:
    import local_rules
except ImportError:
    local_rules = None


@contextmanager
def get_test_conn(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(_db_module.SCHEMA)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _clean_amount(raw):
    return float(str(raw).replace(",", "").replace("$", "").strip())


def _is_payment_type(row, col, values):
    return (row.get(col) or "").strip() in values


def _desc_has_any(row, col, keywords):
    desc = (row.get(col) or "").upper()
    return any(kw in desc for kw in keywords)


# Bank deposit accounts (checking/savings) carry no Plaid-style category at
# all, unlike card exports where "spend vs. payment" is nearly the whole
# vocabulary — so these need real classification from the description text,
# not just a payment/no-payment flag. classify_if returns (category_primary,
# category_detailed) to stamp on the row, reusing categorize.py's own
# Zelle-detection so p2p netting behaves identically to the Plaid path.
#
# "Known own-account" transfer keywords are a best-effort fallback (option B,
# not pair-matching): they assume money moving to/from these institution
# names is the user's own transfer, without verifying a matching leg exists
# in another imported account. Which institutions those are is personal, so
# the list lives in local_rules.py (gitignored).
_OWN_ACCOUNT_TRANSFER_KEYWORDS = ("ONLINE TRANSFER",) + tuple(
    getattr(local_rules, "OWN_ACCOUNT_TRANSFER_KEYWORDS", ())
)

# Description keywords for reimbursements (e.g. an employer expense tool)
# that should net into spend like Venmo/Zelle — personal, in local_rules.py.
_REIMBURSEMENT_KEYWORDS = tuple(getattr(local_rules, "REIMBURSEMENT_KEYWORDS", ()))

# Marker for money that isn't Venmo/Zelle/etc. but should net into spend the
# same way (a reimbursement for something already counted as spend, or cash
# whose origin isn't a tracked account) — the category_primary/detailed
# vocabulary in categorize.py only recognizes named P2P apps, so this stays a
# CSV-side-only concept, relabeled after the fact in apply_csv_p2p_relabel
# rather than by touching categorize.py's shared classify_flow.
CSV_P2P_STYLE_NET_MARKER = "CSV_P2P_STYLE_NET"

# The checking-account (money-out) leg of paying a credit card bill — same
# real-world event as the card-side "Payment" rows already flagged per
# format, just described completely differently on this side of the ledger.
# Phrases are specific enough to stand alone; issuer names in
# CARD_PAYMENT_ISSUER_PLUS_TRIGGER additionally require a payment-ish trigger
# word to avoid catching an unrelated purchase made at/with that issuer. The
# issuer-specific phrases depend on which cards you hold, so they live in
# local_rules.py (gitignored); only generic ACH codes are built in.
_CARD_PAYMENT_PHRASES = ("CRCARDPMT", "CREDIT CRD AUTOPAY") + tuple(
    getattr(local_rules, "CARD_PAYMENT_PHRASES", ())
)
_CARD_PAYMENT_ISSUER_PLUS_TRIGGER = tuple(getattr(local_rules, "CARD_PAYMENT_ISSUER_PLUS_TRIGGER", ()))


def _looks_like_card_bill_payment(upper):
    if any(p in upper for p in _CARD_PAYMENT_PHRASES):
        return True
    return any(issuer in upper and any(t in upper for t in triggers)
               for issuer, triggers in _CARD_PAYMENT_ISSUER_PLUS_TRIGGER)


def _classify_checking_row(row, amount):
    desc = row.get("Description") or ""
    upper = desc.upper()
    if categorize.is_p2p_transfer(None, desc):
        return ("TRANSFER_OUT" if amount > 0 else "TRANSFER_IN", None)
    if _looks_like_card_bill_payment(upper):
        return (None, "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT")
    # Same payroll source, but only some deposit rows include the word
    # "PAYROLL" — personal tuning (this specific payroll vendor), kept in
    # local_rules.py (gitignored) rather than hardcoded here.
    vendor_keywords = getattr(local_rules, "CHECKING_INCOME_VENDOR_KEYWORDS", ())
    if amount < 0 and any(kw in upper for kw in vendor_keywords):
        return ("INCOME", None)
    if "PAYROLL" in upper:
        return ("INCOME", None)
    if "TAX REF" in upper or "TAXRFD" in upper:
        return ("INCOME", None)
    if any(kw in upper for kw in _REIMBURSEMENT_KEYWORDS):
        return (None, CSV_P2P_STYLE_NET_MARKER)
    if "ATM CASH DEPOSIT" in upper:
        # Plaid's own sync classifies the equivalent real-world transaction
        # as a plain internal transfer, not a P2P-style reimbursement — no
        # identifiable counterparty here (unlike reimbursements/Venmo/Zelle), so
        # matching that treatment rather than assuming it nets against spend.
        return ("TRANSFER_OUT" if amount > 0 else "TRANSFER_IN", None)
    if any(kw in upper for kw in _OWN_ACCOUNT_TRANSFER_KEYWORDS):
        return ("TRANSFER_OUT" if amount > 0 else "TRANSFER_IN", None)
    return (None, None)


def apply_csv_p2p_relabel(txns):
    """Post-process flow_type after categorize.classify_flow() has run:
    rows marked CSV_P2P_STYLE_NET_MARKER (reimbursements matched by
    REIMBURSEMENT_KEYWORDS — money that isn't a named P2P app but should net into spend
    the same way) get moved into the 'p2p_transfer' bucket."""
    mask = txns["category_detailed"] == CSV_P2P_STYLE_NET_MARKER
    txns.loc[mask, "flow_type"] = "p2p_transfer"
    return txns


# Raw CSV category text -> Plaid-shaped category_primary, just enough to let
# categorize.find_self_transfer_pairs's category filter (which looks for
# category_primary in a suspect set including "TRAVEL") recognize same-card
# charge+refund pairs (e.g. a re-booked hotel stay) that Plaid's own
# taxonomy would normally flag. Only mapped where it's needed for pairing to
# work — not a general Plaid-taxonomy reimplementation.
def _map_category_to_primary(raw_cat):
    if not raw_cat:
        return None
    if "TRAVEL" in raw_cat.upper():
        return "TRAVEL"
    return None


def _classify_by_rules(row, amount, fmt):
    """Data-driven classification for a CSV format, so each account's export
    shape can be described as plain data in local_rules.py (which accounts
    you hold is personal and stays out of the repo). Recognized keys:

      type_col          column holding a transaction-type code
      payment_types     type values meaning "credit card bill payment"
      interest_types    type values meaning interest earned
      income_types      type values meaning income (e.g. direct deposit)
      payment_keywords  description substrings meaning bill payment
      travel_keywords   description substrings to tag TRAVEL, so a same-card
                        charge/refund pair is picked up by pair-matching
                        when the export has no category column
      own_transfers     True to apply OWN_ACCOUNT_TRANSFER_KEYWORDS
    """
    desc = (row.get(fmt["desc_col"]) or "").upper()
    typ = (row.get(fmt["type_col"]) or "").strip() if fmt.get("type_col") else ""
    if typ and typ in fmt.get("interest_types", ()):
        return (None, "INCOME_INTEREST_EARNED")
    if typ and typ in fmt.get("income_types", ()):
        return ("INCOME", None)
    if (typ and typ in fmt.get("payment_types", ())) or any(kw in desc for kw in fmt.get("payment_keywords", ())):
        return (None, "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT")
    if any(kw in desc for kw in fmt.get("travel_keywords", ())):
        return ("TRAVEL", None)
    if fmt.get("own_transfers") and any(kw in desc for kw in _OWN_ACCOUNT_TRANSFER_KEYWORDS):
        return ("TRANSFER_OUT" if amount > 0 else "TRANSFER_IN", None)
    return (None, None)


# One dict per CSV export shape, defined in local_rules.py as CSV_FORMATS
# (see local_rules.py.example). Keys: match_prefix or match_exact (filename),
# account_id, account_name, account_type, account_subtype, date_col,
# date_format, desc_col, then either amount_col (+ sign_flip) or
# amount_mode="debit_credit" with debit_col/credit_col, optional
# category_col, and either classifier="checking" (deposit-account
# description parsing) or the _classify_by_rules keys above. Multiple files
# can share an account_id (e.g. monthly exports of the same card).
FORMATS = list(getattr(local_rules, "CSV_FORMATS", ()))


def _format_matches(fmt, fname):
    if "match_exact" in fmt:
        return fname == fmt["match_exact"]
    return fname.startswith(fmt["match_prefix"])


def _rows_for_format(path, fmt):
    from datetime import datetime

    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csvmod.DictReader(f)
        for row in reader:
            date_raw = (row.get(fmt["date_col"]) or "").strip()
            if not date_raw:
                continue
            date = datetime.strptime(date_raw, fmt["date_format"]).date().isoformat()
            desc = (row.get(fmt["desc_col"]) or "").strip()

            if fmt.get("amount_mode") == "debit_credit":
                debit, credit = row.get(fmt["debit_col"]), row.get(fmt["credit_col"])
                amount = _clean_amount(debit) if (debit or "").strip() else -_clean_amount(credit)
            else:
                amount = _clean_amount(row[fmt["amount_col"]])
                if fmt.get("sign_flip"):
                    amount = -amount

            category_primary = None
            category_detailed = None
            raw_cat = row.get(fmt.get("category_col") or "", None)
            if raw_cat and str(raw_cat).strip():
                category_detailed = str(raw_cat).strip()
                category_primary = _map_category_to_primary(category_detailed)
            if fmt.get("classifier") == "checking":
                cp, cd = _classify_checking_row(row, amount)
            else:
                cp, cd = _classify_by_rules(row, amount, fmt)
            category_primary = cp or category_primary
            category_detailed = cd or category_detailed

            txn_id = "csv:" + hashlib.sha256(
                f"{fmt['account_id']}|{date}|{amount}|{desc}".encode()
            ).hexdigest()[:24]

            yield {
                "transaction_id": txn_id,
                "account_id": fmt["account_id"],
                "date": date,
                "authorized_date": None,
                "name": desc,
                "merchant_name": None,
                "amount": amount,
                "iso_currency_code": "USD",
                "unofficial_currency_code": None,
                "category_primary": category_primary,
                "category_detailed": category_detailed,
                "payment_channel": None,
                "pending": 0,
                "account_owner": None,
                "check_number": None,
                "transaction_code": None,
                "website": None,
                "logo_url": None,
                "location_address": None,
                "location_city": None,
                "location_region": None,
                "location_postal_code": None,
                "location_country": None,
                "location_store_number": None,
                "location_lat": None,
                "location_lon": None,
                "raw_json": None,
            }


def _ensure_account(conn, fmt):
    item_id = f"item:{fmt['account_id']}"
    conn.execute(
        "INSERT INTO items (item_id, access_token, institution_name) VALUES (?, 'csv-import', ?) "
        "ON CONFLICT(item_id) DO NOTHING",
        (item_id, fmt["account_name"]),
    )
    conn.execute(
        """
        INSERT INTO accounts (account_id, item_id, name, type, subtype)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(account_id) DO NOTHING
        """,
        (fmt["account_id"], item_id, fmt["account_name"], fmt["account_type"], fmt["account_subtype"]),
    )


def _upsert_txn(conn, txn):
    cols = list(txn.keys())
    placeholders = ", ".join(f":{c}" for c in cols)
    updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c != "transaction_id")
    conn.execute(
        f"INSERT INTO transactions ({', '.join(cols)}) VALUES ({placeholders}) "
        f"ON CONFLICT(transaction_id) DO UPDATE SET {updates}",
        txn,
    )


def import_all(csv_dir, db_path):
    csv_dir = Path(csv_dir)
    files = sorted(p for p in csv_dir.glob("*.csv"))
    with get_test_conn(db_path) as conn:
        summary = {}
        for path in files:
            fmt = next((f for f in FORMATS if _format_matches(f, path.name)), None)
            if fmt is None:
                print(f"SKIP (no format matched — add one to CSV_FORMATS in local_rules.py): {path.name}")
                continue
            _ensure_account(conn, fmt)
            n = 0
            for txn in _rows_for_format(path, fmt):
                _upsert_txn(conn, txn)
                n += 1
            summary[path.name] = (fmt["account_id"], n)
            print(f"{path.name:45s} -> {fmt['account_id']:28s} {n:5d} rows")
    return summary


if __name__ == "__main__":
    csv_dir = sys.argv[1] if len(sys.argv) > 1 else "csv_data"
    db_path = sys.argv[2] if len(sys.argv) > 2 else "csv_import_test.db"
    import_all(csv_dir, db_path)
