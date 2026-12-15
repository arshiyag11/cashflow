import math
import os
from datetime import datetime, timedelta, timezone

import pandas as pd
import plotly.express as px
import streamlit as st

import categorize
import csv_import
import db
import sync
try:
    import local_rules
except ImportError:
    local_rules = None

st.set_page_config(page_title="CashFlow", layout="wide")
db.init_db()

TRANSFER_LABELS = {
    "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT": "Credit card payment (internal transfer)",
    "INCOME_INTEREST_EARNED": "Interest earned (kept out of income)",
    "_default": "Account transfer (internal)",
}
MY_CATEGORY_ORDER = categorize.MY_CATEGORIES + [categorize.P2P_UNASSIGNED]
ASSET_TYPES = {"depository", "investment"}
LIABILITY_TYPES = {"credit", "loan"}


@st.cache_data(ttl=30)
def load_data():
    with db.get_conn() as conn:
        txns = pd.read_sql_query("SELECT * FROM transactions", conn)
        accounts = pd.read_sql_query("SELECT * FROM accounts", conn)
        overrides = db.get_category_overrides(conn)
        account_name_overrides = db.get_account_name_overrides(conn)
        txn_overrides = db.get_transaction_overrides(conn)
        rules = [(r["pattern"], r["my_category"]) for r in db.list_category_rules(conn)]

    if txns.empty:
        return txns, accounts, overrides

    txns["date"] = pd.to_datetime(txns["date"])
    txns["match_key"] = txns.apply(
        lambda r: categorize.match_key_for(r["merchant_name"], r["name"]), axis=1
    )
    txns["has_override"] = txns["match_key"].isin(overrides)
    txns["category"] = txns.apply(
        lambda r: categorize.resolve_category(
            r["merchant_name"], r["name"], r["category_detailed"], r["category_primary"], overrides
        ),
        axis=1,
    )
    txns["flow_type"] = txns.apply(
        lambda r: categorize.classify_flow(
            r["category_primary"], r["category_detailed"], r["merchant_name"], r["name"], r["has_override"]
        ),
        axis=1,
    )

    # Catch same-user transfers Plaid's category alone doesn't flag as such (e.g.
    # a rent-via-credit-card product tagging both settlement legs as real rent
    # spend/income instead of a transfer category) — matched by opposite-signed
    # equal amounts across different accounts. Manual overrides still win.
    pair_matched = categorize.find_self_transfer_pairs(txns[~txns["has_override"]])
    txns.loc[txns["transaction_id"].isin(pair_matched), "flow_type"] = "internal_transfer"

    # CSV-only rows tagged as reimbursement-like (REIMBURSEMENT_KEYWORDS —
    # see csv_import.py) net into spend the same way Venmo/Zelle already do,
    # unless a manual override already decided the category (override wins).
    csv_p2p_mask = (txns["category_detailed"] == csv_import.CSV_P2P_STYLE_NET_MARKER) & (~txns["has_override"])
    txns.loc[csv_p2p_mask, "flow_type"] = "p2p_transfer"

    # Per-transaction category/tags. Picking a category for a single
    # transaction is an explicit "count this", same as a merchant override, so
    # it pulls an internal_transfer back into spend.
    txns["txn_category"] = txns["transaction_id"].map(lambda i: txn_overrides.get(i, (None, []))[0])
    txns["tags"] = txns["transaction_id"].map(lambda i: ", ".join(txn_overrides.get(i, (None, []))[1]))
    pinned = txns["txn_category"].notna() & (txns["flow_type"] == "internal_transfer")
    txns.loc[pinned, "flow_type"] = "spend"
    txns["my_category"] = txns.apply(
        lambda r: categorize.my_category_for(
            r["category"], r["flow_type"], r["match_key"], rules, r["txn_category"]
        ),
        axis=1,
    )

    # Broad-bucket grouping, computed from the pre-relabel category (still a
    # Plaid-taxonomy-shaped string at this point, or an override value shaped
    # like one) before it gets overwritten with friendly display labels below.
    txns["broad_category"] = txns.apply(
        lambda r: categorize.broad_category_for(r["category_primary"], r["category"], r["flow_type"]), axis=1
    )

    # Relabel the display category for transfers/P2P so the transactions table and
    # category chart make it obvious *why* something is excluded from (or netted
    # into) spend, instead of showing Plaid's raw internal taxonomy string.
    def relabel(row):
        if row["has_override"]:
            return row["category"]
        if row["flow_type"] == "p2p_transfer":
            return "P2P transfer (Venmo/Zelle/etc., netted into spend)"
        if row["flow_type"] == "internal_transfer":
            return TRANSFER_LABELS.get(row["category_detailed"], TRANSFER_LABELS["_default"])
        return row["category"]

    txns["category"] = txns.apply(relabel, axis=1)

    txns["location_label"] = txns.apply(categorize.location_label_for, axis=1)
    # Coordinates on non-in-store rows are the merchant's HQ, same as the label.
    txns.loc[txns["location_label"].isna(), ["location_lat", "location_lon"]] = None

    accounts = categorize.disambiguate_account_names(accounts, account_name_overrides)
    account_cols = accounts[["account_id", "display_name", "type", "subtype", "mask"]].rename(
        columns={"display_name": "account_name"}
    )
    txns = txns.merge(account_cols, on="account_id")
    return txns, accounts, overrides


@st.cache_data(ttl=30)
def load_portfolio_data():
    with db.get_conn() as conn:
        accounts = pd.read_sql_query("SELECT * FROM accounts", conn)
        holdings = pd.read_sql_query("SELECT * FROM holdings", conn)
        securities = pd.read_sql_query("SELECT * FROM securities", conn)
        liabilities = pd.read_sql_query("SELECT * FROM liabilities", conn)
        snapshots = pd.read_sql_query("SELECT * FROM balance_snapshots", conn)
        account_name_overrides = db.get_account_name_overrides(conn)

    accounts = categorize.disambiguate_account_names(accounts, account_name_overrides)
    if not holdings.empty:
        holdings = holdings.merge(securities, on="security_id")
        holdings = holdings.merge(
            accounts[["account_id", "display_name"]].rename(columns={"display_name": "account_name"}), on="account_id"
        )
    if not liabilities.empty:
        liabilities = liabilities.merge(
            accounts[["account_id", "display_name", "current_balance"]].rename(columns={"display_name": "account_name"}),
            on="account_id",
        )
    if not snapshots.empty:
        snapshots = snapshots.merge(accounts[["account_id", "type"]], on="account_id")

    return accounts, holdings, liabilities, snapshots


def render_cash_flow_tab(txns):
    if txns.empty:
        st.info("No transactions yet. Link an account from the sidebar, then hit **Sync now**.")
        return

    with st.sidebar:
        st.header("Cash flow filters")
        min_date, max_date = txns["date"].min().date(), txns["date"].max().date()
        # A single date_input with a (start, end) tuple renders Streamlit's
        # range-calendar popup, whose month-navigation arrow doesn't reliably
        # register clicks in practice — and even a typed change needs an
        # extra click elsewhere to commit, which is easy to miss and silently
        # leaves the old range active. Presets sidestep the popup entirely
        # for the common case; "Custom range" falls back to two independent
        # single-date pickers (no tuple, no multi-month popup) instead.
        PRESET_DAYS = {"Last 30 days": 30, "Last 3 months": 90, "Last 6 months": 182, "Last 12 months": 365}
        PRESET_OPTIONS = list(PRESET_DAYS) + ["All time", "Custom range"]
        # A personal default (e.g. "the date I actually started using these
        # linked accounts") lives in local_rules.py (gitignored) rather than
        # here, so the generic default below stays sensible for anyone else.
        personal_start = getattr(local_rules, "DEFAULT_START_DATE", None)
        default_preset_index = PRESET_OPTIONS.index("Custom range") if personal_start else 3
        preset = st.selectbox("Date range", PRESET_OPTIONS, index=default_preset_index)
        if preset == "Custom range":
            # Plain text entry, not st.date_input — its calendar popup's year
            # selector has shown up broken (missing the current year
            # entirely) for both the range-tuple and single-date variants in
            # practice, on a real browser, not just in automated testing.
            # Typed YYYY-MM-DD sidesteps that widget completely.
            c1, c2 = st.columns(2)
            if personal_start:
                default_start = datetime.strptime(personal_start, "%Y-%m-%d").date()
                default_end = datetime.now().date()
            else:
                default_start = max(min_date, max_date - timedelta(days=365))
                default_end = max_date
            start_text = c1.text_input("From (YYYY-MM-DD)", value=str(default_start))
            end_text = c2.text_input("To (YYYY-MM-DD)", value=str(default_end))
            try:
                start_date = datetime.strptime(start_text.strip(), "%Y-%m-%d").date()
                end_date = datetime.strptime(end_text.strip(), "%Y-%m-%d").date()
            except ValueError:
                st.sidebar.error("Dates must be in YYYY-MM-DD format — showing last 12 months instead.")
                start_date, end_date = default_start, max_date
        elif preset == "All time":
            start_date, end_date = min_date, max_date
        else:
            start_date, end_date = max(min_date, max_date - timedelta(days=PRESET_DAYS[preset])), max_date
        account_options = sorted(txns["account_name"].dropna().unique())
        selected_accounts = st.multiselect("Accounts", account_options, default=account_options)
        category_options = MY_CATEGORY_ORDER + sorted(set(txns["my_category"]) - set(MY_CATEGORY_ORDER))
        category_options = [c for c in category_options if c in set(txns["my_category"])]
        selected_categories = st.multiselect("Categories", category_options, default=category_options)
        search = st.text_input("Search description / merchant", help="Narrows everything below, e.g. 'amazon'.")
        location_options = sorted(txns["location_label"].dropna().unique())
        selected_locations = st.multiselect(
            "Locations", location_options, default=location_options,
            help="Only card-present / geotagged transactions carry a location. Online purchases usually won't.",
        )
        include_pending = st.checkbox("Include pending", value=False)

    mask = (
        (txns["date"].dt.date >= start_date)
        & (txns["date"].dt.date <= end_date)
        & (txns["account_name"].isin(selected_accounts))
        & (txns["my_category"].isin(selected_categories))
        & (txns["location_label"].isin(selected_locations) | txns["location_label"].isna())
    )
    if not include_pending:
        mask &= txns["pending"] == 0
    if search.strip():
        needle = search.strip()
        mask &= txns["name"].str.contains(needle, case=False, na=False, regex=False) | txns[
            "merchant_name"
        ].str.contains(needle, case=False, na=False, regex=False)
    filtered = txns[mask].copy()

    # A totals number silently averages together accounts with wildly
    # different data coverage (e.g. a card whose CSV export only starts 6
    # months ago) unless that gap is surfaced — flag any selected account
    # whose own data doesn't span the full selected date range, so a low
    # total can be traced to "missing data" rather than assumed to be real.
    # A day or two of edge difference between accounts is normal (exports
    # pulled at slightly different times) and not worth flagging — only
    # gaps of real size (different export cadences, a closed/replaced card)
    # are actually informative here.
    GAP_THRESHOLD = timedelta(days=14)
    coverage = txns[txns["account_name"].isin(selected_accounts)].groupby("account_name")["date"].agg(["min", "max"])
    gaps = []
    for account_name, row in coverage.iterrows():
        acct_min, acct_max = row["min"].date(), row["max"].date()
        if acct_min - start_date > GAP_THRESHOLD:
            gaps.append(f"**{account_name}**: data starts {acct_min:%b %Y}")
        elif end_date - acct_max > GAP_THRESHOLD:
            gaps.append(f"**{account_name}**: data ends {acct_max:%b %Y}")
    if gaps:
        st.warning(
            "Totals below include accounts whose data doesn't fully cover the selected range — "
            "treat totals as understated, not a real dip in spend: " + "; ".join(gaps)
        )

    # "Spend" = real purchases. "p2p_transfer" (Venmo/Zelle/PayPal/Cash App) is
    # netted in too: money you send covers a real expense, money you get back is a
    # reimbursement, and summing the signed amounts nets those out automatically
    # even when a payback is late, partial, or combines several friends into one
    # transfer. "internal_transfer" (credit card bill payments, account-to-account
    # transfers) is excluded entirely so it doesn't double-count purchases already
    # recorded on the other account.
    spend_rows = filtered[filtered["flow_type"].isin(["spend", "p2p_transfer"])]
    income_rows = filtered[filtered["flow_type"] == "income"]
    transfer_rows = filtered[filtered["flow_type"] == "internal_transfer"]
    p2p_rows = filtered[filtered["flow_type"] == "p2p_transfer"]

    total_spend = spend_rows["amount"].sum()
    total_income = -income_rows["amount"].sum()
    net = total_income - total_spend
    p2p_net = p2p_rows["amount"].sum()
    transfers_excluded = transfer_rows["amount"].abs().sum()

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Total spend", f"${total_spend:,.2f}")
    col2.metric("Income", f"${total_income:,.2f}")
    col3.metric("Net", f"${net:,.2f}")
    col4.metric("Transactions", f"{len(filtered):,}")

    st.caption(
        # Streamlit's markdown renders text between $...$ as LaTeX, so literal
        # dollar signs in a caption must be escaped or amounts render as garbled math.
        f"Spend includes **\\${p2p_net:,.2f}** net Venmo/Zelle/PayPal/Cash App (money you sent minus money "
        f"sent back to you) — so fronting a friend's tab counts as spend and getting paid back, even combined "
        f"or partial, nets it back down automatically. Excludes **\\${transfers_excluded:,.2f}** in credit-card-bill "
        f"payments and account-to-account transfers, which would otherwise double-count purchases already "
        f"recorded on the other account. Manually editing a transaction's category below (e.g. to pin one "
        f"specific reimbursement against \"Food and Drink\") always counts it as spend under that category."
    )

    with db.get_conn() as conn:
        adjustments = db.list_manual_adjustments(conn)
    adjustments_total = sum(row["amount"] for row in adjustments)
    with st.expander(
        f"Manual adjustments ({len(adjustments)}) — net \\${adjustments_total:,.2f}, "
        f"would put spend at \\${total_spend - adjustments_total:,.2f}"
    ):
        st.caption(
            "For money Plaid structurally can't see, like an IOU that hasn't been settled yet. Purely informational — "
            "doesn't change the numbers above, shown here as a separate note. Positive = owed to you (reduces "
            "effective spend); negative = you owe someone (increases it)."
        )
        for row in adjustments:
            arow1, arow2 = st.columns([5, 1])
            arow1.write(f"${row['amount']:,.2f} — {row['note']} ({row['created_at']})")
            if arow2.button("Delete", key=f"del_adj_{row['id']}"):
                with db.get_conn() as conn:
                    db.delete_manual_adjustment(conn, row["id"])
                st.rerun()
        with st.form("add_adjustment", clear_on_submit=True):
            note = st.text_input("Note")
            amount = st.number_input("Amount (positive = owed to you)", step=1.0, format="%.2f")
            if st.form_submit_button("Add") and note:
                with db.get_conn() as conn:
                    db.add_manual_adjustment(conn, note, amount)
                st.rerun()

    render_monthly_table(spend_rows)
    render_category_rules(filtered)

    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Spend by category")
        detail_level = st.radio(
            "Detail level", ["My categories", "Plaid broad", "Detailed"], horizontal=True, label_visibility="collapsed"
        )
        group_col = {"My categories": "my_category", "Plaid broad": "broad_category", "Detailed": "category"}[detail_level]
        by_cat = spend_rows.groupby(group_col, as_index=False)["amount"].sum().sort_values("amount", ascending=False)
        # Plotly's default 450px chart height doesn't scale with row count, so
        # a category breakdown this size (often 25-35 distinct categories)
        # crams every bar into a sliver — labels and bars desync visually even
        # though the underlying data is correct. Give it room per row instead.
        cat_fig = px.bar(by_cat, x="amount", y=group_col, orientation="h", labels={group_col: "category"})
        cat_fig.update_layout(height=max(400, 28 * len(by_cat)), yaxis={"categoryorder": "total ascending"})
        st.plotly_chart(cat_fig, width="stretch")

    with c2:
        st.subheader("Spend over time")
        by_day = spend_rows.groupby(spend_rows["date"].dt.date, as_index=False)["amount"].sum()
        st.plotly_chart(px.line(by_day, x="date", y="amount"), width="stretch")

    st.subheader("Top merchants")
    by_merchant = (
        spend_rows.assign(merchant=spend_rows["merchant_name"].fillna(spend_rows["name"]))
        .groupby("merchant", as_index=False)["amount"]
        .sum()
        .sort_values("amount", ascending=False)
        .head(15)
    )
    merchant_fig = px.bar(by_merchant, x="amount", y="merchant", orientation="h")
    merchant_fig.update_layout(height=max(400, 28 * len(by_merchant)), yaxis={"categoryorder": "total ascending"})
    st.plotly_chart(merchant_fig, width="stretch")

    labeled = spend_rows[spend_rows["location_label"].notna()]
    if len(labeled) > 0:
        st.subheader("Spend by location")
        located = labeled[labeled["location_lat"].notna() & labeled["location_lon"].notna()]
        st.caption(
            f"{len(labeled)} of {len(spend_rows)} spend transactions were in-store purchases with a city "
            f"(online orders and transfers don't have a real location). {len(located)} of those also have exact "
            f"coordinates for the map; the bar chart uses all {len(labeled)}."
        )
        lc1, lc2 = st.columns([3, 2])
        with lc1:
            if len(located) > 0:
                # Frame the map on wherever the points actually are, rather than
                # the whole USA, where every purchase in one city collapses into a
                # single dot and filter changes look like nothing happened.
                lat_span = located["location_lat"].max() - located["location_lat"].min()
                lon_span = located["location_lon"].max() - located["location_lon"].min()
                span = max(lat_span, lon_span, 0.01)
                zoom = float(min(14, max(2, math.log2(360 / span) - 1)))
                map_fig = px.scatter_map(
                    located,
                    lat="location_lat",
                    lon="location_lon",
                    size=located["amount"].abs(),
                    size_max=25,
                    color="my_category",
                    hover_name="name",
                    hover_data={"amount": ":$,.2f", "date": True, "location_lat": False, "location_lon": False},
                    center={"lat": located["location_lat"].mean(), "lon": located["location_lon"].mean()},
                    zoom=zoom,
                    map_style="carto-positron",
                    labels={"my_category": "category"},
                )
                map_fig.update_layout(height=450, margin={"l": 0, "r": 0, "t": 0, "b": 0})
                st.plotly_chart(map_fig, width="stretch")
            else:
                st.caption("None of these have map coordinates.")
        with lc2:
            by_loc = (
                labeled.groupby("location_label", as_index=False)
                .agg(amount=("amount", "sum"), transactions=("amount", "size"))
                .sort_values("amount", ascending=False)
                .head(15)
            )
            loc_fig = px.bar(by_loc, x="amount", y="location_label", orientation="h", hover_data=["transactions"],
                             labels={"location_label": "location"})
            loc_fig.update_layout(height=max(400, 28 * len(by_loc)), yaxis={"categoryorder": "total ascending"})
            st.plotly_chart(loc_fig, width="stretch")

    render_tags(filtered)

    st.subheader("Transactions")
    st.caption(
        "**My category** and **Tags** apply to that one transaction only (tags are comma-separated, e.g. "
        "`apartment-setup`). **Category** is Plaid's label — editing it pins every transaction from that "
        "merchant, on every future sync."
    )
    editable = filtered[
        ["transaction_id", "date", "name", "merchant_name", "amount", "my_category", "tags", "category",
         "flow_type", "account_name", "location_label", "match_key", "txn_category"]
    ].sort_values("date", ascending=False)
    edited = st.data_editor(
        editable.drop(columns=["match_key", "txn_category"]),
        disabled=["transaction_id", "date", "name", "merchant_name", "amount", "flow_type", "account_name",
                  "location_label"],
        column_config={
            "my_category": st.column_config.SelectboxColumn("My category", options=MY_CATEGORY_ORDER),
            "tags": st.column_config.TextColumn("Tags"),
            "transaction_id": None,
        },
        hide_index=True,
        width="stretch",
        key="txn_editor",
    )

    if st.button("Save edits"):
        changed = edited.merge(
            editable[["transaction_id", "category", "my_category", "tags", "match_key", "txn_category"]],
            on="transaction_id",
            suffixes=("_new", "_old"),
        )
        changed["tags_new"] = changed["tags_new"].fillna("")
        merchant_changed = changed[changed["category_new"] != changed["category_old"]]
        cat_changed = changed["my_category_new"] != changed["my_category_old"]
        txn_changed = changed[cat_changed | (changed["tags_new"] != changed["tags_old"])]
        if merchant_changed.empty and txn_changed.empty:
            st.info("No changes to save.")
        else:
            with db.get_conn() as conn:
                for _, row in merchant_changed.iterrows():
                    db.set_category_override(conn, row["match_key"], row["category_new"])
                for idx, row in txn_changed.iterrows():
                    new_cat = row["my_category_new"] if cat_changed.loc[idx] else row["txn_category"]
                    db.set_transaction_override(
                        conn,
                        row["transaction_id"],
                        None if pd.isna(new_cat) else new_cat,
                        row["tags_new"].split(","),
                    )
            st.cache_data.clear()
            st.success(f"Saved {len(merchant_changed) + len(txn_changed)} edit(s).")
            st.rerun()


def _money(v):
    return "—" if pd.isna(v) else f"${v:,.0f}"


def render_monthly_table(spend_rows):
    st.subheader("Monthly by category")
    if spend_rows.empty:
        st.caption("No spend in the selected range.")
        return
    with db.get_conn() as conn:
        budgets = db.get_budgets(conn)

    monthly = spend_rows.assign(month=spend_rows["date"].dt.strftime("%b %Y"), sort=spend_rows["date"].dt.strftime("%Y-%m"))
    month_order = monthly.drop_duplicates("sort").sort_values("sort")["month"].tolist()
    table = monthly.pivot_table(index="my_category", columns="month", values="amount", aggfunc="sum", fill_value=0)
    table = table[month_order]
    row_order = [c for c in MY_CATEGORY_ORDER if c in table.index] + sorted(set(table.index) - set(MY_CATEGORY_ORDER))
    table = table.reindex(row_order)
    table["Total"] = table[month_order].sum(axis=1)
    table["Avg / month"] = table[month_order].mean(axis=1)
    table["Budget"] = table.index.map(budgets)
    table.loc["Total"] = table.sum(numeric_only=True, min_count=1)

    def over_budget(row):
        budget = row["Budget"]
        if row.name == "Total":
            return [""] * len(row)
        return [
            "color: #d62728; font-weight: 600" if col in month_order and pd.notna(budget) and row[col] > budget else ""
            for col in row.index
        ]

    st.dataframe(table.style.apply(over_budget, axis=1).format(_money), width="stretch")
    st.caption(
        "Months over budget are in red. The first and last months may be partial, which pulls the average down. "
        f"**{categorize.P2P_UNASSIGNED}** is Zelle/Venmo money with no category rule yet — add rules below so a "
        "shared-rent payment counts against Rent instead of sitting here."
    )

    with st.expander("Set monthly budgets"):
        budget_df = pd.DataFrame(
            {"category": categorize.MY_CATEGORIES, "monthly_budget": [budgets.get(c) for c in categorize.MY_CATEGORIES]}
        )
        edited = st.data_editor(
            budget_df,
            disabled=["category"],
            column_config={"monthly_budget": st.column_config.NumberColumn("Monthly budget ($)", min_value=0, step=10)},
            hide_index=True,
            key="budget_editor",
        )
        if st.button("Save budgets"):
            with db.get_conn() as conn:
                for _, row in edited.iterrows():
                    db.set_budget(conn, row["category"], None if pd.isna(row["monthly_budget"]) else float(row["monthly_budget"]))
            st.rerun()


def _counterparty(match_key):
    """Zelle keys end in a per-payment numeric reference ("zelle payment from
    jane doe 12345678901") — drop it so payments from one person group."""
    tokens = match_key.split(" ")
    if len(tokens) > 1 and tokens[-1].isdigit():
        tokens = tokens[:-1]
    return " ".join(tokens)


def render_category_rules(filtered):
    with db.get_conn() as conn:
        rules = db.list_category_rules(conn)
    with st.expander(f"Category rules ({len(rules)})"):
        st.caption(
            "Any transaction whose description contains the text goes in that category — e.g. "
            "`zelle payment from <name>` → Rent, so someone's share of rent nets against yours. "
            "Overrides Plaid's category; a per-transaction pick in the table below still wins."
        )
        for rule in rules:
            hits = filtered[filtered["match_key"].str.contains(categorize.normalize_merchant(rule["pattern"]), regex=False)]
            rc1, rc2 = st.columns([5, 1])
            rc1.write(
                f"`{rule['pattern']}` → **{rule['my_category']}** "
                f"({len(hits)} in range, {_money(hits['amount'].sum())})"
            )
            if rc2.button("Delete", key=f"del_rule_{rule['id']}"):
                with db.get_conn() as conn:
                    db.delete_category_rule(conn, rule["id"])
                st.cache_data.clear()
                st.rerun()
        with st.form("add_rule", clear_on_submit=True):
            fc1, fc2 = st.columns([3, 1])
            pattern = fc1.text_input("Description contains")
            my_category = fc2.selectbox("Category", categorize.MY_CATEGORIES)
            if st.form_submit_button("Add rule") and pattern.strip():
                with db.get_conn() as conn:
                    db.add_category_rule(conn, pattern.strip().lower(), my_category)
                st.cache_data.clear()
                st.rerun()

        unassigned = filtered[filtered["my_category"] == categorize.P2P_UNASSIGNED]
        if not unassigned.empty:
            st.markdown("**Unassigned Zelle/Venmo by person** (negative = they paid you) — copy a name into a rule:")
            by_person = (
                unassigned.assign(person=unassigned["match_key"].map(_counterparty))
                .groupby("person", as_index=False)
                .agg(net=("amount", "sum"), payments=("amount", "size"))
                .sort_values("net")
            )
            st.dataframe(by_person, hide_index=True, width="stretch",
                         column_config={"net": st.column_config.NumberColumn(format="$%.2f")})


def render_tags(filtered):
    tagged = filtered[filtered["tags"] != ""]
    st.subheader("Tags")
    if not tagged.empty:
        exploded = tagged.assign(tag=tagged["tags"].str.split(",")).explode("tag")
        exploded["tag"] = exploded["tag"].str.strip()
        by_tag = (
            exploded.groupby("tag", as_index=False)
            .agg(total=("amount", "sum"), transactions=("amount", "size"))
            .sort_values("total", ascending=False)
        )
        tc1, tc2 = st.columns([2, 3])
        tc1.dataframe(by_tag, hide_index=True, width="stretch",
                      column_config={"total": st.column_config.NumberColumn(format="$%.2f")})
        pick = tc2.selectbox("Show transactions for tag", by_tag["tag"])
        tc2.dataframe(
            exploded[exploded["tag"] == pick][["date", "name", "amount", "my_category", "account_name"]]
            .sort_values("date"),
            hide_index=True,
            width="stretch",
        )
    else:
        st.caption("No tagged transactions in this range yet.")

    with st.form("bulk_tag", clear_on_submit=True):
        st.caption(
            f"Tag every transaction currently shown ({len(filtered)}). Narrow it first with the sidebar — "
            "date range, accounts, search — then add the tag here."
        )
        bc1, bc2 = st.columns([3, 1])
        new_tag = bc1.text_input("Tag", placeholder="apartment-setup", label_visibility="collapsed")
        remove = bc2.checkbox("Remove instead")
        if st.form_submit_button("Apply to shown transactions") and new_tag.strip():
            tag = new_tag.strip()
            with db.get_conn() as conn:
                for _, row in filtered.iterrows():
                    tags = [t.strip() for t in row["tags"].split(",") if t.strip()]
                    if remove:
                        tags = [t for t in tags if t != tag]
                    elif tag not in tags:
                        tags.append(tag)
                    db.set_transaction_override(
                        conn, row["transaction_id"], None if pd.isna(row["txn_category"]) else row["txn_category"], tags
                    )
            st.cache_data.clear()
            st.rerun()


def render_portfolio_tab():
    accounts, holdings, liabilities, snapshots = load_portfolio_data()
    if accounts.empty:
        st.info("No accounts yet. Link one from the sidebar.")
        return

    total_assets = accounts.loc[accounts["type"].isin(ASSET_TYPES), "current_balance"].sum()
    total_liabilities = accounts.loc[accounts["type"].isin(LIABILITY_TYPES), "current_balance"].sum()
    net_worth = total_assets - total_liabilities

    col1, col2, col3 = st.columns(3)
    col1.metric("Total assets", f"${total_assets:,.2f}")
    col2.metric("Total liabilities", f"${total_liabilities:,.2f}")
    col3.metric("Net worth", f"${net_worth:,.2f}")

    st.subheader("Balances by account")
    bal = accounts.dropna(subset=["current_balance"]).copy()
    bal["signed_balance"] = bal.apply(
        lambda r: -r["current_balance"] if r["type"] in LIABILITY_TYPES else r["current_balance"], axis=1
    )
    bal = bal.sort_values("signed_balance")
    bal_fig = px.bar(bal, x="signed_balance", y="display_name", color="type", orientation="h",
                      labels={"signed_balance": "balance (liabilities shown negative)", "display_name": "account"})
    bal_fig.update_layout(height=max(400, 28 * len(bal)))
    st.plotly_chart(bal_fig, width="stretch")

    st.subheader("Net worth over time")
    if not snapshots.empty:
        snapshots = snapshots.dropna(subset=["current_balance"]).copy()
        snapshots["signed"] = snapshots.apply(
            lambda r: -r["current_balance"] if r["type"] in LIABILITY_TYPES else r["current_balance"], axis=1
        )
        nw_by_day = snapshots.groupby("snapshot_date", as_index=False)["signed"].sum().rename(columns={"signed": "net_worth"})
        if len(nw_by_day) >= 2:
            st.plotly_chart(px.line(nw_by_day, x="snapshot_date", y="net_worth", markers=True), width="stretch")
        else:
            # A single point breaks Plotly's date-axis auto-ranging (renders an
            # empty chart with a nonsensical sub-millisecond-wide axis) and a
            # one-point "trend" isn't meaningful anyway, so skip straight to
            # the explanation instead of showing a broken chart.
            st.caption(
                f"Only one data point so far (\\${nw_by_day.iloc[0]['net_worth']:,.2f}) — Plaid only reports the "
                f"current balance, not history, so this trend fills in over time as you keep syncing "
                f"(once a day is plenty)."
            )
    else:
        st.caption("No balance history yet.")

    if not holdings.empty:
        st.subheader("Investment holdings")
        holdings = holdings.copy()
        holdings["gain_loss"] = holdings["institution_value"] - holdings["cost_basis"]
        holdings["display_type"] = holdings.apply(
            lambda r: categorize.display_asset_type(r["type"], r["ticker_symbol"]), axis=1
        )
        hc1, hc2 = st.columns([2, 3])
        with hc1:
            alloc = holdings.groupby("display_type", as_index=False)["institution_value"].sum()
            st.plotly_chart(
                px.pie(alloc, names="display_type", values="institution_value", title="Allocation by asset type"),
                width="stretch",
            )
        with hc2:
            st.dataframe(
                holdings[
                    ["account_name", "name", "ticker_symbol", "type", "quantity", "institution_value", "cost_basis", "gain_loss"]
                ].sort_values("institution_value", ascending=False).rename(columns={"name": "security"}),
                hide_index=True,
                width="stretch",
            )

    if not liabilities.empty:
        st.subheader("Loans & credit")
        st.dataframe(
            liabilities[
                ["account_name", "liability_type", "current_balance", "apr_percentage",
                 "minimum_payment_amount", "next_payment_due_date"]
            ].rename(columns={"apr_percentage": "apr_%", "minimum_payment_amount": "min_payment"}),
            hide_index=True,
            width="stretch",
        )


st.title("CashFlow")

link_port = os.environ.get("LINK_SERVER_PORT", 5001)
with st.sidebar:
    st.header("Accounts")
    with db.get_conn() as conn:
        item_status = db.list_item_status(conn)
    for item in item_status:
        name = item["institution_name"] or item["item_id"]
        synced = (
            datetime.strptime(item["last_synced_at"], "%Y-%m-%d %H:%M:%S")
            .replace(tzinfo=timezone.utc)
            .astimezone()
            .strftime("%b %d, %I:%M %p")
            if item["last_synced_at"]
            else "not yet"
        )
        if item["last_error_code"]:
            label = "needs login" if item["last_error_code"] == "ITEM_LOGIN_REQUIRED" else item["last_error_code"]
            st.markdown(
                f"⚠️ **{name}** — {label} · last good sync {synced} · "
                f"[Reconnect](http://localhost:{link_port}/?item_id={item['item_id']})"
            )
        elif item["last_synced_at"]:
            st.markdown(f"✅ **{name}** — synced {synced}")
        else:
            # Sync tracking was added after these items were linked, so
            # "never recorded" isn't the same as "never synced" — stay neutral.
            st.markdown(f"⚪ **{name}** — no sync recorded yet (hit **Sync now**)")
    st.markdown(f"[Link a new account](http://localhost:{link_port})")
    if st.button("Sync now"):
        with st.spinner("Syncing from Plaid..."):
            n, failures = sync.sync_all()
        st.cache_data.clear()
        st.success(f"Synced {n} item(s).")
        for f in failures:
            name = f["institution_name"] or f["item_id"]
            if f["error_code"] == "ITEM_LOGIN_REQUIRED":
                st.warning(
                    f"**{name}** needs you to log in again. Open the "
                    f"[link page](http://localhost:{link_port}) and click "
                    f"**Add more accounts** next to it, then sync again."
                )
            else:
                st.error(f"**{name}** failed to sync: {f['error_code']} — {f['message']}")

txns, accounts, overrides = load_data()

if txns.empty and accounts.empty:
    st.info("No accounts yet. Link one from the sidebar, then hit **Sync now**.")
    st.stop()

cash_flow_tab, portfolio_tab = st.tabs(["Cash Flow", "Portfolio"])
with cash_flow_tab:
    render_cash_flow_tab(txns)
with portfolio_tab:
    render_portfolio_tab()
