import re

try:
    import local_rules
except ImportError:
    local_rules = None

_WHITESPACE = re.compile(r"\s+")


def _is_missing(value):
    """True for None and for NaN, which is what pandas gives back for SQL NULLs
    (and is truthy, so a plain `if not value` check doesn't catch it)."""
    return value is None or (isinstance(value, float) and value != value)


def normalize_merchant(name):
    if _is_missing(name):
        return ""
    name = str(name).lower().strip()
    name = re.sub(r"[^a-z0-9 ]", "", name)
    return _WHITESPACE.sub(" ", name)


def _looks_like_reference_code(token):
    """A per-transaction reference code (Zelle's trailing token is a mix of
    letters and digits, e.g. "bacx7q2m9k4p") as opposed to a real word or a
    plain store/model number (all-digit tokens like "3402" are left alone)."""
    return len(token) >= 6 and any(c.isdigit() for c in token) and any(c.isalpha() for c in token)


def match_key_for(merchant_name, name):
    """Prefer Plaid's cleaned merchant_name; fall back to the raw transaction name."""
    key = normalize_merchant(name if _is_missing(merchant_name) else merchant_name)
    # Zelle appends a unique reference code per transaction (e.g. "...JANE
    # DOE BACx7q2m9k4p"), which would otherwise give every payment from the
    # same person a different match_key — defeating category overrides (like
    # pinning a recurring reimbursement) for anything after the first one.
    if key.startswith("zelle payment from ") or key.startswith("zelle payment to "):
        tokens = key.split(" ")
        if _looks_like_reference_code(tokens[-1]):
            key = " ".join(tokens[:-1])
    return key


def resolve_category(merchant_name, name, category_detailed, category_primary, overrides):
    key = match_key_for(merchant_name, name)
    if key in overrides:
        return overrides[key]
    if not _is_missing(category_detailed):
        return category_detailed
    if not _is_missing(category_primary):
        return category_primary
    return "UNCATEGORIZED"


# Plaid's own personal_finance_category is the classification signal for cash-flow
# type: INCOME is real money in; TRANSFER_IN/TRANSFER_OUT and credit-card-bill
# payments are money moving between the user's own accounts, not real spend or
# income, and double-count against the purchases that already appear on the
# other side of that transfer if left in the "spend" bucket.
P2P_KEYWORDS = ("venmo", "zelle", "cash app", "cashapp", "paypal")


def is_p2p_transfer(merchant_name, name):
    key = match_key_for(merchant_name, name)
    return any(kw.replace(" ", "") in key.replace(" ", "") for kw in P2P_KEYWORDS)


def is_self_transfer(merchant_name, name):
    """A Zelle/Venmo/etc. payment whose counterparty is the account holder's
    own name (SELF_NAME in local_rules.py, gitignored/personal) is money
    moving between the user's own accounts, not a friend reimbursing them —
    same real-world event as an internal_transfer, just described with a P2P
    app's name in the middle. Only meaningful alongside is_p2p_transfer;
    without a configured SELF_NAME this always returns False."""
    self_name = getattr(local_rules, "SELF_NAME", None)
    if not self_name:
        return False
    key = match_key_for(merchant_name, name)
    return normalize_merchant(self_name) in key


def classify_flow(category_primary, category_detailed, merchant_name, name, has_override):
    """Bucket a transaction as 'spend', 'income', 'p2p_transfer', or
    'internal_transfer' so totals don't double-count money moving between the
    user's own accounts (e.g. paying a credit card bill from checking), while
    still counting P2P apps (Venmo/Zelle/etc.) as spend-equivalent so fronting
    a friend's share nets correctly against getting paid back later.

    A manual category override means the user explicitly wants this
    transaction counted as spend under a category they chose, so it takes
    precedence over Plaid's own classification.
    """
    if has_override:
        return "spend"
    if category_detailed == "INCOME_INTEREST_EARNED":
        # Kept out of the Income total — shown separately like a transfer
        # rather than folded into spend (which it isn't) or income (it isn't
        # earned income for cash-flow purposes).
        return "internal_transfer"
    if category_primary == "INCOME":
        return "income"
    if category_detailed == "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT":
        return "internal_transfer"
    if category_primary in ("TRANSFER_IN", "TRANSFER_OUT"):
        if is_p2p_transfer(merchant_name, name):
            if is_self_transfer(merchant_name, name):
                return "internal_transfer"
            return "p2p_transfer"
        return "internal_transfer"
    return "spend"


# Categories Plaid mis-tags as real spend/income when they're actually one leg of
# a same-user transfer it failed to recognize as LOAN_PAYMENTS_CREDIT_CARD_PAYMENT
# (e.g. a rent-via-credit-card product whose checking-side settlement is tagged
# RENT_AND_UTILITIES_RENT and card-side credit INCOME_RENTAL, instead of a
# transfer category on either leg) or a refunded purchase whose credit lands
# under an unrelated category (e.g. a travel refund tagged INCOME_CONTRACTOR
# against a TRAVEL_OTHER_TRAVEL charge).
# OTHER is included because the card-side credit for a checking-funded card
# payment can come through as OTHER_OTHER (charge + checking ACH + card
# credit, where only the first leg is real spend).
_TRANSFER_SUSPECT_CATEGORIES = {
    "RENT_AND_UTILITIES", "LOAN_PAYMENTS", "INCOME", "TRANSFER_IN", "TRANSFER_OUT", "BANK_FEES", "TRAVEL", "OTHER",
}


def find_self_transfer_pairs(df, day_window=2):
    """Catch transfers/refunds between the user's own money that Plaid's
    category alone doesn't flag as such (see classify_flow's
    LOAN_PAYMENTS_CREDIT_CARD_PAYMENT check for the common case this
    supplements) — the credit-card-bill-payment shape (checking pays, card
    receives, different accounts) and the refunded-purchase shape (charge and
    refund land in different flow_type buckets, e.g. spend vs income, same or
    different account).

    Looks for two transactions with exactly opposite signed amounts within a
    few days of each other. Restricted to rows where at least one side's
    category is already transfer-adjacent, so an unrelated purchase and a
    coincidentally-equal refund elsewhere aren't swept in.

    df needs columns: transaction_id, account_id, amount, date (datetime64),
    category_primary. Returns a set of transaction_ids to force to
    'internal_transfer'.
    """
    candidates = df[df["category_primary"].isin(_TRANSFER_SUSPECT_CATEGORIES)]
    if candidates.empty:
        return set()

    matched = set()
    by_amount = candidates.assign(abs_amount=candidates["amount"].abs()).groupby("abs_amount")
    for _, group in by_amount:
        if len(group) < 2:
            continue
        positives = list(group[group["amount"] > 0].itertuples())
        negatives = list(group[group["amount"] < 0].itertuples())

        # Each transaction can only be one leg of one pair — greedily pairing
        # every positive against every negative in the amount bucket (as a
        # plain nested loop would) over-matches whenever more than one
        # candidate shares the exact amount, e.g. a real card charge, its
        # checking-side settlement, and its offsetting card-side credit are
        # all $2850: the real charge must NOT be swept in just because it
        # shares an amount with the other two. Cross-account is the far more
        # common real shape (a bill paid from one account landing on
        # another), so pair those first; only fall back to same-account
        # pairing (the refunded-purchase shape) for whatever's left over.
        for prefer_cross_account in (True, False):
            for neg in negatives:
                if neg.transaction_id in matched:
                    continue
                for pos in positives:
                    if pos.transaction_id in matched:
                        continue
                    if prefer_cross_account and pos.account_id == neg.account_id:
                        continue
                    if abs((pos.date - neg.date).days) <= day_window:
                        matched.add(pos.transaction_id)
                        matched.add(neg.transaction_id)
                        break

    return matched


# Tickers Plaid tags "equity" that are actually index funds (single-security
# equity classification doesn't fit a fund holding hundreds of names) —
# found by inspection, so this is personal tuning kept in local_rules.py
# (gitignored) rather than guessed at broadly, since misclassifying an
# actual individual stock as a fund would be worse than leaving it alone.
_EQUITY_TICKERS_THAT_ARE_ACTUALLY_FUNDS = getattr(local_rules, "EQUITY_TICKERS_THAT_ARE_ACTUALLY_FUNDS", set())


def display_asset_type(security_type, ticker_symbol):
    """Asset type for allocation display purposes, not stored — collapses
    mutual funds into the ETF bucket (same diversified-fund shape, and the
    user doesn't care about the wrapper distinction) and fixes known
    mistagged index funds."""
    if security_type == "mutual fund":
        return "etf"
    if ticker_symbol in _EQUITY_TICKERS_THAT_ARE_ACTUALLY_FUNDS:
        return "etf"
    return security_type


def disambiguate_account_names(accounts_df, name_overrides=None):
    """Some institutions don't give Plaid a real product name, so every card
    comes back named literally "CREDIT CARD" — two of
    them are then indistinguishable everywhere in the UI. A manual name
    override (the user's own name for the account, e.g. "Travel Card")
    wins if set; otherwise fall back to appending the last-4 mask, and only
    to the names that actually collide, so accounts with a real distinct
    name aren't cluttered with a redundant mask suffix."""
    name_overrides = name_overrides or {}
    accounts_df = accounts_df.copy()
    dupe_names = accounts_df["name"][accounts_df["name"].notna()]
    dupe_names = set(dupe_names[dupe_names.duplicated(keep=False)])

    def _display(row):
        if row["account_id"] in name_overrides:
            return name_overrides[row["account_id"]]
        if row["name"] in dupe_names and not _is_missing(row.get("mask")):
            return f"{row['name']} ({row['mask']})"
        return row["name"]

    accounts_df["display_name"] = accounts_df.apply(_display, axis=1)
    return accounts_df


# Plaid's category_primary is already the natural "broad bucket" layer sitting
# above the granular category_detailed we show by default — no need to invent
# a separate taxonomy, just group the primaries down to a shorter, friendlier
# list. Order matters: checked longest-prefix-first so e.g. GENERAL_MERCHANDISE
# doesn't get shadowed by a shorter unrelated prefix.
_BROAD_CATEGORY_MAP = {
    "FOOD_AND_DRINK": "Food & Drink",
    "GENERAL_MERCHANDISE": "Shopping",
    "RENT_AND_UTILITIES": "Housing & Utilities",
    "TRANSPORTATION": "Transportation",
    "TRAVEL": "Travel",
    "ENTERTAINMENT": "Entertainment",
    "MEDICAL": "Health & Personal Care",
    "PERSONAL_CARE": "Health & Personal Care",
    "GENERAL_SERVICES": "Services & Fees",
    "BANK_FEES": "Services & Fees",
    "GOVERNMENT_AND_NON_PROFIT": "Giving & Government",
}
_BROAD_PRIMARIES_BY_LENGTH = sorted(_BROAD_CATEGORY_MAP, key=len, reverse=True)


def broad_category_for(category_primary, resolved_category, flow_type):
    """resolved_category is checked first (not just category_primary) because
    a manual override replaces it with a Plaid-taxonomy-shaped string of the
    user's choosing (e.g. "RENT_AND_UTILITIES_RENT" for a reimbursement pinned
    to rent) — that choice should decide the broad bucket too, not the
    original Plaid classification the user overrode."""
    if flow_type == "p2p_transfer":
        return "P2P / Reimbursements"
    for primary in _BROAD_PRIMARIES_BY_LENGTH:
        if resolved_category == primary or resolved_category.startswith(primary + "_"):
            return _BROAD_CATEGORY_MAP[primary]
    return _BROAD_CATEGORY_MAP.get(category_primary, "Other")


# The user's own top-level buckets, coarser than _BROAD_CATEGORY_MAP above and
# shaped around how they actually think about spend. Anything not listed falls
# into Misc. P2P money with no category rule stays in its own bucket rather
# than being guessed into one — someone's share of rent and a friend paying
# back dinner look identical to Plaid.
MY_CATEGORIES = ["Rent", "Food", "Transit", "Shopping", "Travel", "Misc"]
P2P_UNASSIGNED = "Zelle/Venmo (unassigned)"

_MY_CATEGORY_PREFIXES = [
    ("RENT_AND_UTILITIES_RENT", "Rent"),
    ("FOOD_AND_DRINK", "Food"),
    ("TRANSPORTATION", "Transit"),
    ("GENERAL_MERCHANDISE", "Shopping"),
    ("HOME_IMPROVEMENT_FURNITURE", "Shopping"),
    ("TRAVEL", "Travel"),
]


def match_category_rule(match_key, rules):
    """rules: list of (pattern, my_category). Longest matching pattern wins, so
    a specific rule ("zelle payment from jane doe") beats a broad one
    ("zelle payment from")."""
    hits = [(p, c) for p, c in rules if p and normalize_merchant(p) in match_key]
    if not hits:
        return None
    return max(hits, key=lambda pc: len(pc[0]))[1]


def my_category_for(resolved_category, flow_type, match_key, rules, txn_category=None):
    """Precedence: per-transaction pick > keyword rule > Plaid-derived bucket.
    resolved_category already reflects merchant-level category_overrides."""
    if not _is_missing(txn_category) and txn_category:
        return txn_category
    ruled = match_category_rule(match_key, rules)
    if ruled:
        return ruled
    if flow_type == "p2p_transfer":
        return P2P_UNASSIGNED
    for prefix, bucket in _MY_CATEGORY_PREFIXES:
        if resolved_category == prefix or resolved_category.startswith(prefix + "_"):
            return bucket
    return "Misc"


_US_STATE = re.compile(r"^[A-Z]{2}$")

# Chains Plaid tags "in store" but reports at their corporate HQ city, as
# {merchant prefix: HQ city}. Only applied when there's no street address, so
# a real visit to a store in that city would still count. Which chains show
# up depends on your own spending, so the list lives in local_rules.py.
_HQ_CITIES = getattr(local_rules, "HQ_CITIES", {})
# {(city, region) as Plaid sends it: corrected city}, for truncated city
# names some issuers send. Also personal (depends on where you shop).
_CITY_FIXES = getattr(local_rules, "CITY_FIXES", {})


def location_label_for(row):
    """"City, ST" for an in-store purchase, else None.

    Only in-store rows count: for online orders Plaid reports the merchant's
    HQ, which would put spend in places the user never was. Also repairs
    issuer quirks: truncated city names (via CITY_FIXES), a merchant-name
    fragment as the city (a store called "Acme Market" -> city "Market"),
    and non-state junk in the region field.
    """
    if row.get("payment_channel") != "in store":
        return None
    city = None if _is_missing(row.get("location_city")) else str(row["location_city"]).strip()
    region = None if _is_missing(row.get("location_region")) else str(row["location_region"]).strip()
    if region and not _US_STATE.match(region):
        region = None
    merchant = normalize_merchant(row.get("merchant_name") or row.get("name"))
    if city and _is_missing(row.get("location_address")) and any(
        merchant.startswith(chain) and city == hq for chain, hq in _HQ_CITIES.items()
    ):
        return None
    city = _CITY_FIXES.get((city, region), city)
    if city and not region and city.lower() in str(row.get("name") or "").lower():
        city = None
    if city and region:
        return f"{city}, {region}"
    return city or region
