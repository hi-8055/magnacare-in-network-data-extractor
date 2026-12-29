"""Stream the raw MagnaCare TiC JSON into an Excel workbook.

No cleaning or renaming is applied: field names and values come straight from
the source JSON. Lists are joined with "|" so that each output row is flat.

Sheets:
    Metadata
    Rates_1 .. Rates_n   (max 1,000,000 data rows per sheet)
    Providers            (one row per provider_group_id + TIN + NPI)

Usage:
    python scripts/json_to_excel.py [--limit N] [--json PATH] [--output PATH]
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

import ijson
import xlsxwriter

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_JSON = PROJECT_ROOT / "data" / "raw" / "MagnaCarePPO_In-Network.json"
DEFAULT_OUTPUT = PROJECT_ROOT / "output" / "magnacare_raw.xlsx"

MAX_DATA_ROWS_PER_SHEET = 1_000_000

RATE_HEADERS = [
    "negotiation_arrangement",
    "name",
    "billing_code_type",
    "billing_code_type_version",
    "billing_code",
    "description",
    "setting",
    "negotiated_type",
    "negotiated_rate",
    "expiration_date",
    "service_code",
    "billing_class",
    "billing_code_modifier",
    "additional_information",
    "provider_references",
]

PROVIDER_HEADERS = [
    "provider_group_id",
    "network_name",
    "npi",
    "tin_type",
    "tin",
    "business_name",
]


def as_text(value) -> str:
    """Return a string without altering the value (missing -> empty string)."""
    if value is None:
        return ""
    return str(value)


def join_list(value) -> str:
    """Join a JSON list with '|' preserving source order; scalars pass through."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "|".join(as_text(v) for v in value)
    return as_text(value)


def read_metadata(json_path: Path) -> dict:
    """Read top-level scalar metadata before the large arrays begin."""
    metadata = {}
    with open(json_path, "rb") as handle:
        for prefix, event, value in ijson.parse(handle):
            if (
                prefix
                and "." not in prefix
                and event in ("string", "number", "boolean")
            ):
                metadata[prefix] = value
            if (
                prefix in ("provider_references", "in_network")
                and event == "start_array"
            ):
                break
    return metadata


def as_rate_number(value):
    """Return negotiated_rate as a numeric cell value (blank if missing)."""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return as_text(value)


def build_rate_row(item: dict, price: dict, refs) -> list:
    """Build one raw output row from an item, a price and its references."""
    return [
        as_text(item.get("negotiation_arrangement")),
        as_text(item.get("name")),
        as_text(item.get("billing_code_type")),
        as_text(item.get("billing_code_type_version")),
        as_text(item.get("billing_code")),
        as_text(item.get("description")),
        as_text(price.get("setting")),
        as_text(price.get("negotiated_type")),
        as_rate_number(price.get("negotiated_rate")),
        as_text(price.get("expiration_date")),
        join_list(price.get("service_code")),
        as_text(price.get("billing_class")),
        join_list(price.get("billing_code_modifier")),
        as_text(price.get("additional_information")),
        join_list(refs),
    ]


def write_metadata_sheet(workbook, sheet, metadata: dict, json_path: Path) -> None:
    """Write the Metadata sheet as field/value pairs using original key names."""
    sheet.write_row(0, 0, ["field", "value"])
    row = 1
    for key, value in metadata.items():
        sheet.write_row(row, 0, [key, value])
        row += 1
    sheet.write_row(row, 0, ["source_file", json_path.name])
    row += 1
    sheet.write_row(
        row, 0, ["file_size_mb", round(json_path.stat().st_size / (1024 ** 2), 2)]
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Stream MagnaCare JSON into a raw Excel workbook."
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

    metadata = read_metadata(json_path)

    workbook = xlsxwriter.Workbook(
        str(output_path),
        {
            "constant_memory": True,
            "strings_to_formulas": False,
            "strings_to_urls": False,
        },
    )
    header_fmt = workbook.add_format({"bold": True})

    # Sheet order: Metadata, Rates_1..n, Providers.
    metadata_sheet = workbook.add_worksheet("Metadata")
    write_metadata_sheet(workbook, metadata_sheet, metadata, json_path)

    rate_sheets = []
    current_rate_sheet = None
    current_sheet_data_rows = 0
    total_rate_rows = 0
    total_items = 0
    next_rate_sheet_number = 1

    def new_rate_sheet():
        nonlocal next_rate_sheet_number
        sheet = workbook.add_worksheet(f"Rates_{next_rate_sheet_number}")
        sheet.write_row(0, 0, RATE_HEADERS, header_fmt)
        sheet.freeze_panes(1, 0)
        next_rate_sheet_number += 1
        rate_sheets.append(sheet)
        return sheet

    print(f"Streaming in_network from {json_path} ...", flush=True)
    with open(json_path, "rb") as handle:
        items = ijson.items(handle, "in_network.item", use_float=True)
        for item in items:
            if args.limit is not None and total_items >= args.limit:
                break
            total_items += 1
            item_arrays = item.get("negotiated_rates") or []
            for rate_group in item_arrays:
                refs = rate_group.get("provider_references") or []
                prices = rate_group.get("negotiated_prices") or []
                for price in prices:
                    if (
                        current_rate_sheet is None
                        or current_sheet_data_rows >= MAX_DATA_ROWS_PER_SHEET
                    ):
                        current_rate_sheet = new_rate_sheet()
                        current_sheet_data_rows = 0
                    current_sheet_data_rows += 1
                    current_rate_sheet.write_row(
                        current_sheet_data_rows,
                        0,
                        build_rate_row(item, price, refs),
                    )
                    total_rate_rows += 1
            if total_items % 5000 == 0:
                print(
                    f"  items={total_items:,} rate_rows={total_rate_rows:,}",
                    flush=True,
                )

    print(
        f"Wrote {total_rate_rows:,} rate rows across {len(rate_sheets)} sheet(s).",
        flush=True,
    )

    # Providers: one row per provider_group_id + TIN + NPI.
    provider_sheet = workbook.add_worksheet("Providers")
    provider_sheet.write_row(0, 0, PROVIDER_HEADERS, header_fmt)
    provider_sheet.freeze_panes(1, 0)

    total_references = 0
    total_tin_groups = 0
    total_provider_rows = 0
    provider_row_idx = 0

    print(f"Streaming provider_references from {json_path} ...", flush=True)
    with open(json_path, "rb") as handle:
        references = ijson.items(handle, "provider_references.item", use_float=True)
        for ref in references:
            total_references += 1
            provider_group_id = as_text(ref.get("provider_group_id"))
            network_name = join_list(ref.get("network_name"))
            for group in ref.get("provider_groups") or []:
                total_tin_groups += 1
                tin = group.get("tin") or {}
                tin_type = as_text(tin.get("type"))
                tin_value = as_text(tin.get("value"))
                business_name = as_text(tin.get("business_name"))
                for npi in group.get("npi") or []:
                    provider_row_idx += 1
                    provider_sheet.write_row(
                        provider_row_idx,
                        0,
                        [
                            provider_group_id,
                            network_name,
                            as_text(npi),
                            tin_type,
                            tin_value,
                            business_name,
                        ],
                    )
                    total_provider_rows += 1

    workbook.close()
    elapsed = time.perf_counter() - started
    print(
        f"Providers: references={total_references:,}, "
        f"tin_groups={total_tin_groups:,}, npi_rows={total_provider_rows:,}",
        flush=True,
    )
    print(f"Output: {output_path} ({output_path.stat().st_size / (1024 ** 2):,.2f} MB)")
    print(f"Done in {elapsed:.1f}s")


if __name__ == "__main__":
    main()
