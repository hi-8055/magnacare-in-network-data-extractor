"""Streamlit viewer for data/processed/magnacare.db (read-only).

Run:
    streamlit run app.py

The main rates grid is paginated with LIMIT/OFFSET ordered by rate_id. Provider
details are fetched only for the selected rate (and paginated separately), so
all rates are never joined to all providers.
"""

from __future__ import annotations

import math
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pandas as pd
import streamlit as st

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_DB = PROJECT_ROOT / "data" / "processed" / "magnacare.db"
PAGE_SIZES = [50, 100, 500]

st.set_page_config(
    page_title="MagnaCare PPO In-Network Rates",
    page_icon=":hospital:",
    layout="wide",
)


@contextmanager
def db_connection(db_path: Path):
    """Open the SQLite database read-only."""
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        yield conn
    finally:
        conn.close()


def query_rows(conn, sql, params=()):
    cur = conn.execute(sql, params)
    columns = [description[0] for description in cur.description]
    return columns, cur.fetchall()


def distinct_values(conn, column: str) -> list[str]:
    allowed = {"billing_code_type", "setting"}
    if column not in allowed:
        raise ValueError(f"Unsupported distinct column: {column}")
    rows = conn.execute(
        f"SELECT DISTINCT {column} FROM rates "
        f"WHERE {column} <> '' ORDER BY {column}"
    ).fetchall()
    return [row[0] for row in rows]


def main() -> None:
    db_path = DEFAULT_DB
    if not db_path.exists():
        st.error(
            f"Database not found at {db_path}. "
            "Run `python scripts/load_standard.py` first."
        )
        st.stop()

    st.title("MagnaCare PPO In-Network Rates")
    st.caption(f"Read-only database: `{db_path}`")

    with db_connection(db_path) as conn:
        code_types = distinct_values(conn, "billing_code_type")
        settings = distinct_values(conn, "setting")

        def reset_filters() -> None:
            for key in (
                "f_billing_code",
                "f_code_type",
                "f_setting",
                "f_tin",
                "f_npi",
                "f_page_size",
            ):
                st.session_state.pop(key, None)

        with st.sidebar:
            st.header("Filters")
            billing_code = st.text_input(
                "Billing code", placeholder="e.g. 66915", key="f_billing_code"
            )
            code_type = st.selectbox(
                "Code type", ["All"] + code_types, key="f_code_type"
            )
            setting = st.selectbox(
                "Setting", ["All"] + settings, key="f_setting"
            )
            tin = st.text_input(
                "TIN", placeholder="e.g. 04-3267217", key="f_tin"
            )
            npi = st.text_input("NPI", placeholder="10-digit NPI", key="f_npi")
            page_size = st.selectbox(
                "Rows per page", PAGE_SIZES, index=0, key="f_page_size"
            )
            st.divider()
            st.button("Reset filters", on_click=reset_filters)

        billing_code = billing_code.strip().upper()
        tin = tin.strip()
        npi = npi.strip()

        filter_sig = (billing_code, code_type, setting, tin, npi, page_size)
        if st.session_state.get("filter_sig") != filter_sig:
            st.session_state["filter_sig"] = filter_sig
            st.session_state["page"] = 1
            st.session_state["provider_page"] = 1
            st.session_state.pop("selected_rate_id", None)

        where = []
        params: list = []

        if billing_code:
            where.append("r.billing_code = ?")
            params.append(billing_code)
        if code_type != "All":
            where.append("r.billing_code_type = ?")
            params.append(code_type)
        if setting != "All":
            where.append("r.setting = ?")
            params.append(setting)
        if tin or npi:
            provider_sub = ["SELECT provider_group_id FROM providers WHERE 1=1"]
            provider_params: list = []
            if tin:
                provider_sub.append("AND tin = ?")
                provider_params.append(tin)
            if npi:
                provider_sub.append("AND npi = ?")
                provider_params.append(npi)
            provider_sql = " ".join(provider_sub)
            where.append(
                "EXISTS (SELECT 1 FROM rate_providers rp "
                "WHERE rp.rate_id = r.rate_id "
                f"AND rp.provider_group_id IN ({provider_sql}))"
            )
            params.extend(provider_params)

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""

        count_sql = f"SELECT COUNT(*) FROM rates r {where_sql}"
        total_rows = conn.execute(count_sql, params).fetchone()[0]

        total_pages = max(1, math.ceil(total_rows / page_size))
        page = int(st.session_state.get("page", 1))
        page = min(max(page, 1), total_pages)
        st.session_state["page"] = page
        offset = (page - 1) * page_size

        rate_columns = [
            "rate_id",
            "billing_code_type",
            "billing_code",
            "name",
            "setting",
            "billing_class",
            "negotiated_type",
            "negotiated_rate",
            "place_of_service_code",
            "modifier",
            "expiration_date",
            "provider_group_id",
            "dq_flag",
        ]
        # LIMIT/OFFSET are parameterized along with all filter values.
        data_sql = f"""
            SELECT {", ".join("r." + col for col in rate_columns)}
            FROM rates r
            {where_sql}
            ORDER BY r.rate_id
            LIMIT ? OFFSET ?
        """
        columns, rows = query_rows(conn, data_sql, params + [page_size, offset])

        st.subheader("Rates")
        st.write(
            f"**{total_rows:,}** matching rate rows — "
            f"page **{page:,}** of **{total_pages:,}**"
        )

        nav_left, nav_mid, nav_right = st.columns([1, 2, 1])
        with nav_left:
            if st.button(
                "← Previous page",
                disabled=page <= 1,
                key="rates_prev",
                width="stretch",
            ):
                st.session_state["page"] = page - 1
                st.rerun()
        with nav_mid:
            st.caption(
                f"Showing rows {offset + 1:,}–{min(offset + len(rows), total_rows):,} "
                f"of {total_rows:,}"
            )
        with nav_right:
            if st.button(
                "Next page →",
                disabled=page >= total_pages,
                key="rates_next",
                width="stretch",
            ):
                st.session_state["page"] = page + 1
                st.rerun()

        if not rows:
            st.info("No rate rows match the current filters.")
            st.stop()

        rates_df = pd.DataFrame(rows, columns=columns)
        st.dataframe(rates_df, width="stretch", hide_index=True)

        st.divider()
        st.subheader("Selected rate — provider details")

        rate_lookup = {int(row[0]): row for row in rows}
        rate_ids = list(rate_lookup.keys())
        options = rate_ids
        selected_rate_id = st.selectbox(
            "Select a rate_id from this page",
            options,
            format_func=lambda rid: (
                f"rate_id {rid} — {rate_lookup[rid][2]} "
                f"({rate_lookup[rid][7]}) — {rate_lookup[rid][11]}"
            ),
        )
        if st.session_state.get("selected_rate_id") != selected_rate_id:
            st.session_state["selected_rate_id"] = selected_rate_id
            st.session_state["provider_page"] = 1

        detail_columns, detail_row = query_rows(
            conn, "SELECT * FROM rates WHERE rate_id = ?", (selected_rate_id,)
        )
        if detail_row:
            detail_df = pd.DataFrame(
                [list(detail_row[0])], columns=detail_columns
            ).T.reset_index()
            detail_df.columns = ["column", "value"]
            detail_df["value"] = detail_df["value"].map(
                lambda value: "" if value is None else str(value)
            )
            st.dataframe(detail_df, width="stretch", hide_index=True)

        provider_total = conn.execute(
            """
            SELECT COUNT(*)
            FROM rate_providers rp
            JOIN providers p ON p.provider_group_id = rp.provider_group_id
            WHERE rp.rate_id = ?
            """,
            (selected_rate_id,),
        ).fetchone()[0]

        provider_page_size = st.selectbox(
            "Provider rows per page", PAGE_SIZES, index=0, key="provider_page_size"
        )
        provider_total_pages = max(1, math.ceil(provider_total / provider_page_size))
        provider_page = int(st.session_state.get("provider_page", 1))
        provider_page = min(max(provider_page, 1), provider_total_pages)
        st.session_state["provider_page"] = provider_page
        provider_offset = (provider_page - 1) * provider_page_size

        st.write(
            f"**{provider_total:,}** provider rows for rate_id "
            f"**{selected_rate_id:,}** — page **{provider_page:,}** of "
            f"**{provider_total_pages:,}**"
        )

        p_left, p_mid, p_right = st.columns([1, 2, 1])
        with p_left:
            if st.button(
                "← Previous providers",
                disabled=provider_page <= 1,
                key="providers_prev",
                width="stretch",
            ):
                st.session_state["provider_page"] = provider_page - 1
                st.rerun()
        with p_mid:
            st.caption(
                f"Showing provider rows "
                f"{provider_offset + 1 if provider_total else 0:,}–"
                f"{min(provider_offset + provider_page_size, provider_total):,} "
                f"of {provider_total:,}"
            )
        with p_right:
            if st.button(
                "Next providers →",
                disabled=provider_page >= provider_total_pages,
                key="providers_next",
                width="stretch",
            ):
                st.session_state["provider_page"] = provider_page + 1
                st.rerun()

        provider_columns, provider_rows = query_rows(
            conn,
            """
            SELECT p.provider_group_id, p.network_name, p.plan_type,
                   p.provider_name, p.tin_type, p.tin, p.npi
            FROM rate_providers rp
            JOIN providers p ON p.provider_group_id = rp.provider_group_id
            WHERE rp.rate_id = ?
            ORDER BY p.provider_group_id, p.tin, p.npi
            LIMIT ? OFFSET ?
            """,
            (selected_rate_id, provider_page_size, provider_offset),
        )
        if provider_rows:
            providers_df = pd.DataFrame(provider_rows, columns=provider_columns)
            st.dataframe(providers_df, width="stretch", hide_index=True)
        else:
            st.warning(
                "No provider rows found for this rate's provider_group_id "
                "(possibly unknown provider_group_id)."
            )


if __name__ == "__main__":
    main()
