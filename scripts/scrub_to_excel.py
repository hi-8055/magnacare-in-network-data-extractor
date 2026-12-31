"""Stream the raw MagnaCare TiC JSON into a scrubbed Excel workbook.

Sheets:
    PR          one row per unique provider_group_id + npi + tinT + tin
    NR_1..n     one row per negotiated price per referenced provider_group_id
                (max 1,000,000 data rows per sheet)

Usage:
    python scripts/scrub_to_excel.py [--limit N] [--json PATH] [--output PATH]

Unlisted ``bCls``, ``negA``, ``negT`` or ``tinT`` values stop the run and
report the offending field/value; no value is guessed. Unlisted ``bCT`` values
are kept exactly as in the source and reported as a warning.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import ijson
import xlsxwriter

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_JSON = PROJECT_ROOT / "data" / "raw" / "MagnaCarePPO_In-Network.json"
DEFAULT_OUTPUT = PROJECT_ROOT / "output" / "magnacare_scrubbed.xlsx"

MAX_DATA_ROWS_PER_SHEET = 1_000_000
AUDIT_BATCH_SIZE = 50_000

PR_HEADERS = ["provider_group_id", "npi", "tinT", "tin"]
NR_HEADERS = [
    "provider_group_id",
    "bC",
    "bCT",
    "bCls",
    "bCModifier",
    "svcCode",
    "negT",
    "negR",
    "negA",
]

BILLING_CLASS_CODES = {
    "institutional": 1,
    "professional": 2,
}
NEGOTIATION_ARRANGEMENT_CODES = {
    "ffs": 1,
    "bundle": 2,
    "capitation": 3,
}
NEGOTIATED_TYPE_CODES = {
    "negotiated": 1,
    "derived": 2,
    "fee schedule": 3,
    "percentage": 4,
    "per diem": 5,
}
TIN_TYPE_CODES = {
    "ein": 1,
    "npi": 2,
}
BILLING_CODE_TYPES = {
    "CPT",
    "HIPPS",
    "MS-DRG",
    "RC",
    "LOCAL",
    "ICD",
    "HCPCS",
    "CDT",
    "APC",
}


class InvalidCodeError(Exception):
    """Raised when a source value is outside the supported code lists."""

    def __init__(self, field: str, value, context: str = ""):
        self.field = field
        self.value = value
        self.context = context
        super().__init__(f"{field}={value!r}" + (f" ({context})" if context else ""))


def clean_text(value) -> str:
    """Trim surrounding whitespace; missing values become empty strings."""
    if value is None:
        return ""
    return str(value).strip()


def clean_tin(value) -> str:
    """Trim and remove hyphens; never pad."""
    return clean_text(value).replace("-", "")


def join_sorted(value) -> str:
    """Clean list items, sort them, and join with '|'."""
    if value is None:
        return ""
    if not isinstance(value, (list, tuple)):
        items = [clean_text(value)]
    else:
        items = [clean_text(v) for v in value if v is not None]
    items = [v for v in items if v != ""]
    return "|".join(sorted(items))


def map_code(field: str, value, mapping: dict, context: str) -> int | None:
    """Map a code value; missing -> None, unknown -> InvalidCodeError."""
    raw = clean_text(value)
    if raw == "":
        return None
    if raw not in mapping:
        raise InvalidCodeError(field, raw, context)
    return mapping[raw]


def map_tin_type(value, context: str) -> int | None:
    """Map tin.type case-insensitively."""
    raw = clean_text(value)
    if raw == "":
        return None
    key = raw.lower()
    if key not in TIN_TYPE_CODES:
        raise InvalidCodeError("tinT", raw, context)
    return TIN_TYPE_CODES[key]


def parse_rate(value, context: str):
    """Return negotiated_rate as a number unchanged, or None when missing."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise InvalidCodeError("negR", value, context)
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            return None
        try:
            return float(text)
        except ValueError:
            raise InvalidCodeError("negR", value, context) from None
    raise InvalidCodeError("negR", value, context)


def is_valid_ein(tin: str) -> bool:
    return len(tin) == 9 and tin.isdigit()


def is_valid_npi(npi: str) -> bool:
    return len(npi) == 10 and npi.isdigit()


def audit_value(value):
    """Normalize empty strings to None for the temporary SQLite audit table."""
    if value == "":
        return None
    return value


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Stream MagnaCare JSON into a scrubbed Excel workbook."
    )
    parser.add_argument("--json", type=Path, default=DEFAULT_JSON)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only process the first N billing items from in_network.",
    )
    args = parser.parse_args()

    started = time.perf_counter()
    json_path = args.json
    output_path = args.output
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_output = output_path.with_name(f".{output_path.stem}.tmp.xlsx")
    if temp_output.exists():
        temp_output.unlink()

    # Temporary SQLite table used to count exact repeated NR rows.
    audit_fd, audit_path_str = tempfile.mkstemp(
        prefix="magnacare_scrub_audit_", suffix=".sqlite"
    )
    os.close(audit_fd)
    audit_path = Path(audit_path_str)
    audit_conn = sqlite3.connect(str(audit_path))
    audit_conn.isolation_level = None
    audit_conn.execute("PRAGMA journal_mode = OFF")
    audit_conn.execute("PRAGMA synchronous = OFF")
    audit_conn.execute("PRAGMA temp_store = OFF")
    audit_conn.execute(
        """
        CREATE TABLE nr_rows (
            provider_group_id TEXT,
            bC TEXT,
            bCT TEXT,
            bCls INTEGER,
            bCModifier TEXT,
            svcCode TEXT,
            negT INTEGER,
            negR REAL,
            negA INTEGER
        )
        """
    )
    audit_batch: list[tuple] = []

    def flush_audit() -> None:
        if not audit_batch:
            return
        audit_conn.execute("BEGIN")
        try:
            audit_conn.executemany(
                "INSERT INTO nr_rows VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                audit_batch,
            )
            audit_conn.execute("COMMIT")
        except Exception:
            audit_conn.execute("ROLLBACK")
            raise
        audit_batch.clear()

    def close_audit() -> None:
        try:
            audit_conn.close()
        finally:
            if audit_path.exists():
                audit_path.unlink()

    unlisted_bct_item_counts: Counter = Counter()
    unlisted_bct_nr_counts: Counter = Counter()

    workbook = xlsxwriter.Workbook(
        str(temp_output),
        {
            "constant_memory": True,
            "strings_to_formulas": False,
            "strings_to_urls": False,
            "strings_to_numbers": False,
        },
    )
    header_fmt = workbook.add_format({"bold": True})

    # ------------------------------------------------------------------
    # Provider references -> PR sheet
    # ------------------------------------------------------------------
    pr_sheet = workbook.add_worksheet("PR")
    pr_sheet.write_row(0, 0, PR_HEADERS, header_fmt)
    pr_sheet.freeze_panes(1, 0)

    known_provider_groups: set[str] = set()
    seen_pr: set[tuple] = set()
    total_references = 0
    total_provider_source_rows = 0
    duplicate_provider_rows = 0
    pr_rows = 0
    invalid_ein_count = 0
    invalid_npi_count = 0
    invalid_npi_tin_count = 0

    print(f"Streaming provider_references from {json_path} ...", flush=True)
    try:
        with open(json_path, "rb") as handle:
            references = ijson.items(
                handle, "provider_references.item", use_float=True
            )
            for ref in references:
                total_references += 1
                provider_group_id = clean_text(ref.get("provider_group_id"))
                known_provider_groups.add(provider_group_id)
                for group in ref.get("provider_groups") or []:
                    tin_obj = group.get("tin") or {}
                    tin_context = f"provider_group_id={provider_group_id}"
                    tin_type = map_tin_type(tin_obj.get("type"), tin_context)
                    tin = clean_tin(tin_obj.get("value"))
                    npis = group.get("npi") or []
                    for raw_npi in npis:
                        total_provider_source_rows += 1
                        npi = clean_text(raw_npi)
                        key = (provider_group_id, npi, tin_type, tin)
                        if key in seen_pr:
                            duplicate_provider_rows += 1
                            continue
                        seen_pr.add(key)
                        pr_rows += 1
                        if tin_type == TIN_TYPE_CODES["ein"] and not is_valid_ein(tin):
                            invalid_ein_count += 1
                        if tin_type == TIN_TYPE_CODES["npi"] and not is_valid_npi(tin):
                            invalid_npi_tin_count += 1
                        if not is_valid_npi(npi):
                            invalid_npi_count += 1
                        pr_sheet.write_row(
                            pr_rows,
                            0,
                            [provider_group_id, npi, tin_type, tin],
                        )
    except InvalidCodeError as error:
        print(
            f"ERROR: unexpected code value: {error}. Stopping without writing output.",
            file=sys.stderr,
            flush=True,
        )
        workbook.close()
        if temp_output.exists():
            temp_output.unlink()
        close_audit()
        raise SystemExit(2) from None

    print(
        f"PR rows: unique={pr_rows:,}, source_npi_rows="
        f"{total_provider_source_rows:,}, duplicate_source_rows="
        f"{duplicate_provider_rows:,}",
        flush=True,
    )

    # ------------------------------------------------------------------
    # In-network -> NR_1..n sheets
    # ------------------------------------------------------------------
    nr_sheet_number = 0
    current_nr_sheet = None
    current_nr_sheet_rows = 0
    nr_sheets_written: list[tuple[str, int]] = []
    nr_rows = 0
    nr_rows_no_pr = 0
    items_processed = 0

    def new_nr_sheet():
        nonlocal nr_sheet_number, current_nr_sheet, current_nr_sheet_rows
        nr_sheet_number += 1
        sheet = workbook.add_worksheet(f"NR_{nr_sheet_number}")
        sheet.write_row(0, 0, NR_HEADERS, header_fmt)
        sheet.freeze_panes(1, 0)
        current_nr_sheet = sheet
        current_nr_sheet_rows = 0
        nr_sheets_written.append((f"NR_{nr_sheet_number}", 0))
        return sheet

    new_nr_sheet()

    print(f"Streaming in_network from {json_path} ...", flush=True)
    try:
        with open(json_path, "rb") as handle:
            items = ijson.items(handle, "in_network.item", use_float=True)
            for item in items:
                if args.limit is not None and items_processed >= args.limit:
                    break
                items_processed += 1
                item_context = (
                    f"item={items_processed} "
                    f"billing_code={clean_text(item.get('billing_code'))}"
                )
                billing_code_type = clean_text(item.get("billing_code_type"))
                unlisted_bct = (
                    billing_code_type != ""
                    and billing_code_type not in BILLING_CODE_TYPES
                )
                if unlisted_bct:
                    unlisted_bct_item_counts[billing_code_type] += 1
                negotiation_arrangement = map_code(
                    "negA",
                    item.get("negotiation_arrangement"),
                    NEGOTIATION_ARRANGEMENT_CODES,
                    item_context,
                )
                billing_code = clean_text(item.get("billing_code"))
                for rate_group in item.get("negotiated_rates") or []:
                    refs = [
                        clean_text(ref)
                        for ref in (rate_group.get("provider_references") or [])
                        if clean_text(ref) != ""
                    ]
                    refs = sorted(refs)
                    for price in rate_group.get("negotiated_prices") or []:
                        price_context = f"{item_context} price"
                        billing_class = map_code(
                            "bCls",
                            price.get("billing_class"),
                            BILLING_CLASS_CODES,
                            price_context,
                        )
                        negotiated_type = map_code(
                            "negT",
                            price.get("negotiated_type"),
                            NEGOTIATED_TYPE_CODES,
                            price_context,
                        )
                        negotiated_rate = parse_rate(
                            price.get("negotiated_rate"), price_context
                        )

                        modifier = join_sorted(price.get("billing_code_modifier"))
                        service_code = join_sorted(price.get("service_code"))

                        for provider_group_id in refs:
                            if (
                                current_nr_sheet is None
                                or current_nr_sheet_rows
                                >= MAX_DATA_ROWS_PER_SHEET
                            ):
                                new_nr_sheet()
                            current_nr_sheet_rows += 1
                            nr_rows += 1
                            current_nr_sheet.write_row(
                                current_nr_sheet_rows,
                                0,
                                [
                                    provider_group_id,
                                    billing_code,
                                    billing_code_type,
                                    billing_class,
                                    modifier,
                                    service_code,
                                    negotiated_type,
                                    negotiated_rate,
                                    negotiation_arrangement,
                                ],
                            )
                            nr_sheets_written[-1] = (
                                nr_sheets_written[-1][0],
                                current_nr_sheet_rows,
                            )
                            if provider_group_id not in known_provider_groups:
                                nr_rows_no_pr += 1
                            if unlisted_bct:
                                unlisted_bct_nr_counts[billing_code_type] += 1
                            audit_batch.append(
                                (
                                    audit_value(provider_group_id),
                                    audit_value(billing_code),
                                    audit_value(billing_code_type),
                                    billing_class,
                                    audit_value(modifier),
                                    audit_value(service_code),
                                    negotiated_type,
                                    negotiated_rate,
                                    negotiation_arrangement,
                                )
                            )
                            if len(audit_batch) >= AUDIT_BATCH_SIZE:
                                flush_audit()

                if items_processed % 5000 == 0:
                    print(
                        f"  items={items_processed:,} nr_rows={nr_rows:,}",
                        flush=True,
                    )
    except InvalidCodeError as error:
        print(
            f"ERROR: unexpected code value: {error}. Stopping without writing output.",
            file=sys.stderr,
            flush=True,
        )
        flush_audit()
        workbook.close()
        if temp_output.exists():
            temp_output.unlink()
        close_audit()
        raise SystemExit(2) from None

    flush_audit()

    # Count exact repeated NR rows with the temporary SQLite table.
    duplicate_row = audit_conn.execute(
        """
        SELECT
            COALESCE(SUM(c - 1), 0),
            COALESCE(SUM(CASE WHEN c > 1 THEN c ELSE 0 END), 0),
            COUNT(*)
        FROM (
            SELECT COUNT(*) AS c
            FROM nr_rows
            GROUP BY
                provider_group_id, bC, bCT, bCls, bCModifier,
                svcCode, negT, negR, negA
            HAVING COUNT(*) > 1
        )
        """
    ).fetchone()
    repeated_extra_rows = int(duplicate_row[0])
    rows_in_repeated_groups = int(duplicate_row[1])
    repeated_combinations = int(duplicate_row[2])
    close_audit()

    workbook.close()
    os.replace(temp_output, output_path)
    elapsed = time.perf_counter() - started
    output_size = output_path.stat().st_size

    print("")
    print("Scrub summary")
    print(f"  PR rows: {pr_rows:,}")
    print(f"  NR rows: {nr_rows:,}")
    print(
        "  NR sheets: "
        + ", ".join(f"{name}={count:,}" for name, count in nr_sheets_written)
    )
    print(
        f"  Repeated NR rows (extra duplicates): {repeated_extra_rows:,} "
        f"(rows in repeated combinations={rows_in_repeated_groups:,}, "
        f"repeated combinations={repeated_combinations:,})"
    )
    print(f"  NR rows with no PR match: {nr_rows_no_pr:,}")
    print(f"  Invalid EINs (not 9 digits): {invalid_ein_count:,}")
    print(
        "  Invalid NPIs (not 10 digits): "
        f"{invalid_npi_count:,} in npi column, {invalid_npi_tin_count:,} in tin"
    )
    if unlisted_bct_item_counts:
        print("  WARNING: unlisted bCT values kept as source text:")
        for value in sorted(unlisted_bct_item_counts):
            print(
                f"    bCT={value!r}: items={unlisted_bct_item_counts[value]:,}, "
                f"NR rows={unlisted_bct_nr_counts[value]:,}"
            )
    print(f"  Output: {output_path} ({output_size:,} bytes, "
          f"{output_size / (1024 ** 2):,.2f} MB)")
    print(f"  Runtime: {elapsed:.1f}s")


if __name__ == "__main__":
    main()
