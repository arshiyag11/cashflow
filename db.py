import os
import sqlite3
from contextlib import contextmanager

from dotenv import load_dotenv

load_dotenv()

DB_PATH = os.environ.get("DB_PATH", "tracker.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    item_id TEXT PRIMARY KEY,
    access_token TEXT NOT NULL,
    institution_name TEXT,
    cursor TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES items(item_id),
    name TEXT,
    official_name TEXT,
    type TEXT,
    subtype TEXT,
    mask TEXT,
    current_balance REAL,
    available_balance REAL,
    credit_limit REAL,
    balance_iso_currency_code TEXT,
    balance_updated_at TEXT,
    raw_json TEXT
);

-- One row per account per day, so net worth can be charted over time even
-- though Plaid only ever gives us the current balance, not history.
CREATE TABLE IF NOT EXISTS balance_snapshots (
    account_id TEXT NOT NULL REFERENCES accounts(account_id),
    snapshot_date TEXT NOT NULL,
    current_balance REAL,
    available_balance REAL,
    iso_currency_code TEXT,
    PRIMARY KEY (account_id, snapshot_date)
);

CREATE TABLE IF NOT EXISTS securities (
    security_id TEXT PRIMARY KEY,
    name TEXT,
    ticker_symbol TEXT,
    type TEXT,
    close_price REAL,
    close_price_as_of TEXT,
    iso_currency_code TEXT,
    raw_json TEXT
);

CREATE TABLE IF NOT EXISTS holdings (
    account_id TEXT NOT NULL REFERENCES accounts(account_id),
    security_id TEXT NOT NULL REFERENCES securities(security_id),
    quantity REAL,
    institution_value REAL,
    institution_price REAL,
    cost_basis REAL,
    as_of_date TEXT,
    raw_json TEXT,
    PRIMARY KEY (account_id, security_id)
);

-- Total investment value per account per day, same rationale as balance_snapshots.
CREATE TABLE IF NOT EXISTS holding_snapshots (
    account_id TEXT NOT NULL REFERENCES accounts(account_id),
    snapshot_date TEXT NOT NULL,
    total_value REAL,
    PRIMARY KEY (account_id, snapshot_date)
);

CREATE TABLE IF NOT EXISTS liabilities (
    account_id TEXT PRIMARY KEY REFERENCES accounts(account_id),
    liability_type TEXT,
    apr_percentage REAL,
    minimum_payment_amount REAL,
    next_payment_due_date TEXT,
    last_payment_amount REAL,
    last_payment_date TEXT,
    origination_principal_amount REAL,
    raw_json TEXT
);

CREATE TABLE IF NOT EXISTS transactions (
    transaction_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(account_id),
    date TEXT,
    authorized_date TEXT,
    name TEXT,
    merchant_name TEXT,
    amount REAL,
    iso_currency_code TEXT,
    unofficial_currency_code TEXT,
    category_primary TEXT,
    category_detailed TEXT,
    payment_channel TEXT,
    pending INTEGER,
    account_owner TEXT,
    check_number TEXT,
    transaction_code TEXT,
    website TEXT,
    logo_url TEXT,
    location_address TEXT,
    location_city TEXT,
    location_region TEXT,
    location_postal_code TEXT,
    location_country TEXT,
    location_store_number TEXT,
    location_lat REAL,
    location_lon REAL,
    raw_json TEXT
);

CREATE TABLE IF NOT EXISTS category_overrides (
    match_key TEXT PRIMARY KEY,
    category TEXT NOT NULL
);

-- For institutions that don't give Plaid a real product name (some send
-- literally "CREDIT CARD" for every card), so the user can name their own
-- accounts once and have it stick across every sync.
CREATE TABLE IF NOT EXISTS account_name_overrides (
    account_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL
);

-- Money that's real spend/income by any accounting definition but that Plaid
-- structurally can't see, because it never touches a linked account (e.g. an
-- IOU that hasn't been settled yet). Purely a manual note —
-- nothing here is ever written by sync.py.
CREATE TABLE IF NOT EXISTS manual_adjustments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    note TEXT NOT NULL,
    amount REAL NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Per-transaction edits, as opposed to category_overrides which pin every
-- transaction from a merchant. Lets one Amazon order be "Shopping" and the
-- next be tagged apartment-setup without dragging every Amazon order along.
-- my_category NULL means "no per-transaction category, fall through to rules".
CREATE TABLE IF NOT EXISTS transaction_overrides (
    transaction_id TEXT PRIMARY KEY,
    my_category TEXT,
    tags TEXT
);

-- "match_key contains pattern => my_category", e.g. "zelle payment from
-- <name>" => Rent, so someone's share of rent nets against Rent instead of
-- sitting in an unassigned P2P lump.
CREATE TABLE IF NOT EXISTS category_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern TEXT NOT NULL UNIQUE,
    my_category TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS budgets (
    my_category TEXT PRIMARY KEY,
    monthly_amount REAL NOT NULL
);
"""


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _add_missing_columns(conn, table, new_columns):
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    for col, sql_type in new_columns.items():
        if col not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {sql_type}")


def _migrate(conn):
    """Add columns that didn't exist in earlier versions of the schema, for
    databases created before those columns were introduced."""
    _add_missing_columns(
        conn,
        "transactions",
        {
            "authorized_date": "TEXT",
            "unofficial_currency_code": "TEXT",
            "payment_channel": "TEXT",
            "account_owner": "TEXT",
            "check_number": "TEXT",
            "transaction_code": "TEXT",
            "website": "TEXT",
            "logo_url": "TEXT",
            "location_address": "TEXT",
            "location_postal_code": "TEXT",
            "location_country": "TEXT",
            "location_store_number": "TEXT",
            "raw_json": "TEXT",
        },
    )
    _add_missing_columns(
        conn,
        "accounts",
        {
            "current_balance": "REAL",
            "available_balance": "REAL",
            "credit_limit": "REAL",
            "balance_iso_currency_code": "TEXT",
            "balance_updated_at": "TEXT",
            "raw_json": "TEXT",
        },
    )
    _add_missing_columns(
        conn,
        "items",
        {
            "last_synced_at": "TEXT",
            "last_error_code": "TEXT",
            "last_error_message": "TEXT",
        },
    )
    _add_missing_columns(conn, "securities", {"raw_json": "TEXT"})
    _add_missing_columns(conn, "holdings", {"raw_json": "TEXT"})


def init_db():
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def upsert_item(conn, item_id, access_token, institution_name, cursor=None):
    conn.execute(
        """
        INSERT INTO items (item_id, access_token, institution_name, cursor)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(item_id) DO UPDATE SET
            access_token=excluded.access_token,
            institution_name=excluded.institution_name
        """,
        (item_id, access_token, institution_name, cursor),
    )


def update_item_cursor(conn, item_id, cursor):
    conn.execute("UPDATE items SET cursor = ? WHERE item_id = ?", (cursor, item_id))


def list_items(conn):
    return conn.execute("SELECT * FROM items").fetchall()


def list_items_public(conn):
    """Item list without access_token, safe to send to a browser."""
    return conn.execute("SELECT item_id, institution_name, created_at FROM items ORDER BY created_at").fetchall()


def get_item(conn, item_id):
    return conn.execute("SELECT * FROM items WHERE item_id = ?", (item_id,)).fetchone()


def delete_item(conn, item_id):
    """Cascade-remove an item and everything synced under it — for cleaning up
    an accidental duplicate link (see create_link_token's update_access_token,
    which is the right way to avoid creating one in the first place)."""
    account_ids = [r["account_id"] for r in conn.execute("SELECT account_id FROM accounts WHERE item_id = ?", (item_id,))]
    for account_id in account_ids:
        conn.execute("DELETE FROM transactions WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM balance_snapshots WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM holdings WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM holding_snapshots WHERE account_id = ?", (account_id,))
        conn.execute("DELETE FROM liabilities WHERE account_id = ?", (account_id,))
    conn.execute("DELETE FROM accounts WHERE item_id = ?", (item_id,))
    conn.execute("DELETE FROM items WHERE item_id = ?", (item_id,))


def upsert_account(conn, account):
    conn.execute(
        """
        INSERT INTO accounts (
            account_id, item_id, name, official_name, type, subtype, mask,
            current_balance, available_balance, credit_limit, balance_iso_currency_code, balance_updated_at,
            raw_json
        ) VALUES (
            :account_id, :item_id, :name, :official_name, :type, :subtype, :mask,
            :current_balance, :available_balance, :credit_limit, :balance_iso_currency_code, :balance_updated_at,
            :raw_json
        )
        ON CONFLICT(account_id) DO UPDATE SET
            name=excluded.name,
            official_name=excluded.official_name,
            type=excluded.type,
            subtype=excluded.subtype,
            mask=excluded.mask,
            current_balance=excluded.current_balance,
            available_balance=excluded.available_balance,
            credit_limit=excluded.credit_limit,
            balance_iso_currency_code=excluded.balance_iso_currency_code,
            balance_updated_at=excluded.balance_updated_at,
            raw_json=excluded.raw_json
        """,
        account,
    )


def upsert_balance_snapshot(conn, account_id, snapshot_date, current_balance, available_balance, iso_currency_code):
    conn.execute(
        """
        INSERT INTO balance_snapshots (account_id, snapshot_date, current_balance, available_balance, iso_currency_code)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(account_id, snapshot_date) DO UPDATE SET
            current_balance=excluded.current_balance,
            available_balance=excluded.available_balance,
            iso_currency_code=excluded.iso_currency_code
        """,
        (account_id, snapshot_date, current_balance, available_balance, iso_currency_code),
    )


def upsert_security(conn, security):
    conn.execute(
        """
        INSERT INTO securities (security_id, name, ticker_symbol, type, close_price, close_price_as_of, iso_currency_code, raw_json)
        VALUES (:security_id, :name, :ticker_symbol, :type, :close_price, :close_price_as_of, :iso_currency_code, :raw_json)
        ON CONFLICT(security_id) DO UPDATE SET
            name=excluded.name,
            ticker_symbol=excluded.ticker_symbol,
            type=excluded.type,
            close_price=excluded.close_price,
            close_price_as_of=excluded.close_price_as_of,
            iso_currency_code=excluded.iso_currency_code,
            raw_json=excluded.raw_json
        """,
        security,
    )


def replace_holdings(conn, account_id, holdings):
    """Holdings are a current-state snapshot, not a transaction log, so each
    sync replaces the prior set for the account (a sold-off position should
    disappear, not linger as a stale row)."""
    conn.execute("DELETE FROM holdings WHERE account_id = ?", (account_id,))
    for h in holdings:
        conn.execute(
            """
            INSERT INTO holdings (account_id, security_id, quantity, institution_value, institution_price, cost_basis, as_of_date, raw_json)
            VALUES (:account_id, :security_id, :quantity, :institution_value, :institution_price, :cost_basis, :as_of_date, :raw_json)
            """,
            h,
        )


def upsert_holding_snapshot(conn, account_id, snapshot_date, total_value):
    conn.execute(
        """
        INSERT INTO holding_snapshots (account_id, snapshot_date, total_value)
        VALUES (?, ?, ?)
        ON CONFLICT(account_id, snapshot_date) DO UPDATE SET total_value=excluded.total_value
        """,
        (account_id, snapshot_date, total_value),
    )


def upsert_liability(conn, liability):
    conn.execute(
        """
        INSERT INTO liabilities (
            account_id, liability_type, apr_percentage, minimum_payment_amount,
            next_payment_due_date, last_payment_amount, last_payment_date,
            origination_principal_amount, raw_json
        ) VALUES (
            :account_id, :liability_type, :apr_percentage, :minimum_payment_amount,
            :next_payment_due_date, :last_payment_amount, :last_payment_date,
            :origination_principal_amount, :raw_json
        )
        ON CONFLICT(account_id) DO UPDATE SET
            liability_type=excluded.liability_type,
            apr_percentage=excluded.apr_percentage,
            minimum_payment_amount=excluded.minimum_payment_amount,
            next_payment_due_date=excluded.next_payment_due_date,
            last_payment_amount=excluded.last_payment_amount,
            last_payment_date=excluded.last_payment_date,
            origination_principal_amount=excluded.origination_principal_amount,
            raw_json=excluded.raw_json
        """,
        liability,
    )


def upsert_transaction(conn, txn):
    conn.execute(
        """
        INSERT INTO transactions (
            transaction_id, account_id, date, authorized_date, name, merchant_name, amount,
            iso_currency_code, unofficial_currency_code, category_primary, category_detailed,
            payment_channel, pending, account_owner, check_number, transaction_code,
            website, logo_url, location_address, location_city, location_region,
            location_postal_code, location_country, location_store_number,
            location_lat, location_lon, raw_json
        ) VALUES (
            :transaction_id, :account_id, :date, :authorized_date, :name, :merchant_name, :amount,
            :iso_currency_code, :unofficial_currency_code, :category_primary, :category_detailed,
            :payment_channel, :pending, :account_owner, :check_number, :transaction_code,
            :website, :logo_url, :location_address, :location_city, :location_region,
            :location_postal_code, :location_country, :location_store_number,
            :location_lat, :location_lon, :raw_json
        )
        ON CONFLICT(transaction_id) DO UPDATE SET
            date=excluded.date,
            authorized_date=excluded.authorized_date,
            name=excluded.name,
            merchant_name=excluded.merchant_name,
            amount=excluded.amount,
            iso_currency_code=excluded.iso_currency_code,
            unofficial_currency_code=excluded.unofficial_currency_code,
            category_primary=excluded.category_primary,
            category_detailed=excluded.category_detailed,
            payment_channel=excluded.payment_channel,
            pending=excluded.pending,
            account_owner=excluded.account_owner,
            check_number=excluded.check_number,
            transaction_code=excluded.transaction_code,
            website=excluded.website,
            logo_url=excluded.logo_url,
            location_address=excluded.location_address,
            location_city=excluded.location_city,
            location_region=excluded.location_region,
            location_postal_code=excluded.location_postal_code,
            location_country=excluded.location_country,
            location_store_number=excluded.location_store_number,
            location_lat=excluded.location_lat,
            location_lon=excluded.location_lon,
            raw_json=excluded.raw_json
        """,
        txn,
    )


def delete_transaction(conn, transaction_id):
    conn.execute("DELETE FROM transactions WHERE transaction_id = ?", (transaction_id,))


def set_category_override(conn, match_key, category):
    conn.execute(
        """
        INSERT INTO category_overrides (match_key, category) VALUES (?, ?)
        ON CONFLICT(match_key) DO UPDATE SET category=excluded.category
        """,
        (match_key, category),
    )


def get_category_overrides(conn):
    return {row["match_key"]: row["category"] for row in conn.execute("SELECT * FROM category_overrides")}


def set_account_name_override(conn, account_id, display_name):
    conn.execute(
        """
        INSERT INTO account_name_overrides (account_id, display_name) VALUES (?, ?)
        ON CONFLICT(account_id) DO UPDATE SET display_name=excluded.display_name
        """,
        (account_id, display_name),
    )


def get_account_name_overrides(conn):
    return {row["account_id"]: row["display_name"] for row in conn.execute("SELECT * FROM account_name_overrides")}


def add_manual_adjustment(conn, note, amount):
    """amount convention: positive = money owed TO the user (reduces effective
    spend, e.g. an IOU not yet settled); negative = money the user
    owes someone else (increases effective spend)."""
    conn.execute("INSERT INTO manual_adjustments (note, amount) VALUES (?, ?)", (note, amount))


def list_manual_adjustments(conn):
    return conn.execute("SELECT * FROM manual_adjustments ORDER BY created_at DESC").fetchall()


def delete_manual_adjustment(conn, adjustment_id):
    conn.execute("DELETE FROM manual_adjustments WHERE id = ?", (adjustment_id,))


def record_item_sync_result(conn, item_id, error_code=None, error_message=None):
    """Successful sync clears any previous error and stamps last_synced_at;
    a failed one records the error and leaves last_synced_at as it was, so the
    sidebar can say "last good sync 3 days ago — needs reconnect"."""
    if error_code is None and error_message is None:
        conn.execute(
            "UPDATE items SET last_synced_at = datetime('now'), last_error_code = NULL, "
            "last_error_message = NULL WHERE item_id = ?",
            (item_id,),
        )
    else:
        conn.execute(
            "UPDATE items SET last_error_code = ?, last_error_message = ? WHERE item_id = ?",
            (error_code, error_message, item_id),
        )


def list_item_status(conn):
    """Item list without access_token, with sync health, for the sidebar."""
    return conn.execute(
        "SELECT item_id, institution_name, last_synced_at, last_error_code, last_error_message "
        "FROM items ORDER BY institution_name"
    ).fetchall()


def get_transaction_overrides(conn):
    """{transaction_id: (my_category or None, [tags])}"""
    out = {}
    for row in conn.execute("SELECT * FROM transaction_overrides"):
        tags = [t.strip() for t in (row["tags"] or "").split(",") if t.strip()]
        out[row["transaction_id"]] = (row["my_category"], tags)
    return out


def set_transaction_override(conn, transaction_id, my_category, tags):
    """Rows with neither a category nor tags are deleted rather than kept
    around as empty overrides."""
    tags_str = ", ".join(t.strip() for t in tags if t.strip()) or None
    if my_category is None and tags_str is None:
        conn.execute("DELETE FROM transaction_overrides WHERE transaction_id = ?", (transaction_id,))
        return
    conn.execute(
        """
        INSERT INTO transaction_overrides (transaction_id, my_category, tags)
        VALUES (?, ?, ?)
        ON CONFLICT(transaction_id) DO UPDATE SET
            my_category=excluded.my_category,
            tags=excluded.tags
        """,
        (transaction_id, my_category, tags_str),
    )


def list_category_rules(conn):
    return conn.execute("SELECT * FROM category_rules ORDER BY pattern").fetchall()


def add_category_rule(conn, pattern, my_category):
    conn.execute(
        """
        INSERT INTO category_rules (pattern, my_category) VALUES (?, ?)
        ON CONFLICT(pattern) DO UPDATE SET my_category=excluded.my_category
        """,
        (pattern, my_category),
    )


def delete_category_rule(conn, rule_id):
    conn.execute("DELETE FROM category_rules WHERE id = ?", (rule_id,))


def get_budgets(conn):
    return {row["my_category"]: row["monthly_amount"] for row in conn.execute("SELECT * FROM budgets")}


def set_budget(conn, my_category, monthly_amount):
    """A budget of 0 or less removes it."""
    if not monthly_amount or monthly_amount <= 0:
        conn.execute("DELETE FROM budgets WHERE my_category = ?", (my_category,))
        return
    conn.execute(
        """
        INSERT INTO budgets (my_category, monthly_amount) VALUES (?, ?)
        ON CONFLICT(my_category) DO UPDATE SET monthly_amount=excluded.monthly_amount
        """,
        (my_category, monthly_amount),
    )
