"""Stream MagnaCare TiC JSON into a standardised SQLite database.

Usage:
    python scripts/load_standard.py [--limit N] [--json PATH] [--db PATH]

Tables:
    providers(provider_group_id, network_name, plan_type, provider_name,
              tin_type, tin, npi)
    rates(rate_id, payer_name, last_updated_on, billing_code_type,
          billing_code_type_version, billing_code, name, description,
          negotiation_arrangement, setting, billing_class,
          place_of_service_code, modifier, negotiated_type, negotiated_rate,
          expiration_date, additional_information, provider_group_id,
          dq_flag, row_hash UNIQUE)
    rate_providers(rate_id, provider_group_id)
    rejected(source, reason, raw_json)

The database is rebuilt on every run. Providers are loaded first, then rates.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import ijson

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_JSON = PROJECT_ROOT / "data" / "raw" / "MagnaCarePPO_In-Network.json"
DEFAULT_DB = PROJECT_ROOT / "data" / "processed" / "magnacare.db"

BATCH_SIZE = 50_000
PLAN_TYPE = "PPO"

DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%m/%d/%Y",
    "%Y%m%d",
)


def clean_text(value) -> str:
    """Trim surrounding whitespace; missing values become an empty string."""
    if value is None:
        return ""
    return str(value).strip()


def clean_date(value) -> str:
    """Return a date as YYYY-MM-DD (empty string when missing)."""
    text = clean_text(value)
    if not text:
        return ""
    # Fast path for ISO dates, including full timestamps.
    candidate = text[:10]
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(candidate, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime(
            "%Y-%m-%d"
        )
    except ValueError:
        return text


def join_list(value, *, sort: bool = True) -> str:
    """Clean list items, optionally sort, and join with '|'."""
    if value is None:
        return ""
    if not isinstance(value, (list, tuple)):
        return clean_text(value)
    items = [clean_text(v) for v in value if v is not None]
    items = [v for v in items if v != ""]
    if sort:
        items = sorted(items)
    return "|".join(items)


def split_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [clean_text(v) for v in value if clean_text(v) != ""]
    text = clean_text(value)
    return [text] if text else []


def is_valid_npi(npi: str) -> bool:
    return len(npi) == 10 and npi.isdigit()


def row_hash_for(fields: list) -> str:
    payload = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def read_metadata(json_path: Path) -> dict:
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


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE providers (
            provider_group_id TEXT NOT NULL,
            network_name TEXT NOT NULL,
            plan_type TEXT NOT NULL,
            provider_name TEXT NOT NULL,
            tin_type TEXT NOT NULL,
            tin TEXT NOT NULL,
            npi TEXT NOT NULL
        );

        CREATE TABLE rates (
            rate_id INTEGER PRIMARY KEY,
            payer_name TEXT NOT NULL,
            last_updated_on TEXT NOT NULL,
            billing_code_type TEXT NOT NULL,
            billing_code_type_version TEXT NOT NULL,
            billing_code TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT NOT NULL,
            negotiation_arrangement TEXT NOT NULL,
            setting TEXT NOT NULL,
            billing_class TEXT NOT NULL,
            place_of_service_code TEXT NOT NULL,
            modifier TEXT NOT NULL,
            negotiated_type TEXT NOT NULL,
            negotiated_rate REAL,
            expiration_date TEXT NOT NULL,
            additional_information TEXT NOT NULL,
            provider_group_id TEXT NOT NULL,
            dq_flag TEXT NOT NULL,
            row_hash TEXT NOT NULL UNIQUE
        );

        CREATE TABLE rate_providers (
            rate_id INTEGER NOT NULL,
            provider_group_id TEXT NOT NULL
        );

        CREATE TABLE rejected (
            source TEXT NOT NULL,
            reason TEXT NOT NULL,
            raw_json TEXT NOT NULL
        );
        """
    )


def create_indexes(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE INDEX idx_rates_billing_code ON rates(billing_code);
        CREATE INDEX idx_rates_billing_code_type ON rates(billing_code_type);
        CREATE INDEX idx_rates_setting ON rates(setting);
        CREATE INDEX idx_providers_provider_group_id ON providers(provider_group_id);
        CREATE INDEX idx_providers_tin ON providers(tin);
        CREATE INDEX idx_providers_npi ON providers(npi);
        CREATE INDEX idx_rate_providers_rate_provider
            ON rate_providers(rate_id, provider_group_id);
        CREATE INDEX idx_rate_providers_provider_group_id
            ON rate_providers(provider_group_id);
        """
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Stream MagnaCare JSON into a standard SQLite database."
    )
    parser.add_argument("--json", type=Path, default=DEFAULT_JSON)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only process the first N billing items from in_network.",
    )
    args = parser.parse_args()

    started = time.perf_counter()
    json_path = args.json
    db_path = args.db
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            candidate.unlink()

    metadata = read_metadata(json_path)
    payer_name = clean_text(metadata.get("reporting_entity_name"))
    last_updated_on = clean_date(metadata.get("last_updated_on"))

    conn = sqlite3.connect(str(db_path))
    conn.isolation_level = None  # explicit transactions
    conn.execute("PRAGMA journal_mode = OFF")
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -100000")
    create_schema(conn)

    # ------------------------------------------------------------------
    # Providers first
    # ------------------------------------------------------------------
    provider_batch: list[tuple] = []
    known_provider_groups: set[str] = set()
    bad_npi_groups: set[str] = set()
    provider_rows_inserted = 0
    total_references = 0
    total_tin_groups = 0
    providers_started = time.perf_counter()

    def flush_providers() -> None:
        nonlocal provider_rows_inserted
        if not provider_batch:
            return
        conn.execute("BEGIN")
        try:
            conn.executemany(
                """
                INSERT INTO providers (
                    provider_group_id, network_name, plan_type, provider_name,
                    tin_type, tin, npi
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                provider_batch,
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        provider_rows_inserted += len(provider_batch)
        provider_batch.clear()

    print(f"Loading providers from {json_path} ...", flush=True)
    with open(json_path, "rb") as handle:
        references = ijson.items(handle, "provider_references.item", use_float=True)
        for ref in references:
            total_references += 1
            provider_group_id = clean_text(ref.get("provider_group_id"))
            network_name = join_list(ref.get("network_name"))
            known_provider_groups.add(provider_group_id)

            for group in ref.get("provider_groups") or []:
                total_tin_groups += 1
                tin = group.get("tin") or {}
                tin_type = clean_text(tin.get("type"))
                tin_value = clean_text(tin.get("value"))
                provider_name = clean_text(tin.get("business_name"))
                npis = group.get("npi") or []
                for npi in npis:
                    npi_text = clean_text(npi)
                    if not is_valid_npi(npi_text):
                        bad_npi_groups.add(provider_group_id)
                    provider_batch.append(
                        (
                            provider_group_id,
                            network_name,
                            PLAN_TYPE,
                            provider_name,
                            tin_type,
                            tin_value,
                            npi_text,
                        )
                    )
                    if len(provider_batch) >= BATCH_SIZE:
                        flush_providers()
    flush_providers()
    print(
        f"Providers loaded: references={total_references:,}, "
        f"tin_groups={total_tin_groups:,}, npi_rows={provider_rows_inserted:,} "
        f"({time.perf_counter() - providers_started:.1f}s)",
        flush=True,
    )

    # ------------------------------------------------------------------
    # Rates
    # ------------------------------------------------------------------
    rates_batch: list[tuple] = []
    rate_providers_batch: list[tuple] = []
    rejected_batch: list[tuple] = []

    rates_read = 0
    rates_inserted = 0
    duplicate_count = 0
    rejected_count = 0
    rejected_reasons: Counter = Counter()
    dq_counts: Counter = Counter()
    seen_hashes: set[str] = set()
    next_rate_id = 1
    items_processed = 0
    processed_since_flush = 0
    rates_started = time.perf_counter()

    def flush_rates() -> None:
        nonlocal rates_inserted
        if not rates_batch and not rejected_batch:
            return
        conn.execute("BEGIN")
        try:
            if rates_batch:
                conn.executemany(
                    """
                    INSERT INTO rates (
                        rate_id, payer_name, last_updated_on, billing_code_type,
                        billing_code_type_version, billing_code, name, description,
                        negotiation_arrangement, setting, billing_class,
                        place_of_service_code, modifier, negotiated_type,
                        negotiated_rate, expiration_date, additional_information,
                        provider_group_id, dq_flag, row_hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rates_batch,
                )
            if rate_providers_batch:
                conn.executemany(
                    """
                    INSERT INTO rate_providers (rate_id, provider_group_id)
                    VALUES (?, ?)
                    """,
                    rate_providers_batch,
                )
            if rejected_batch:
                conn.executemany(
                    """
                    INSERT INTO rejected (source, reason, raw_json)
                    VALUES (?, ?, ?)
                    """,
                    rejected_batch,
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        rates_inserted += len(rates_batch)
        rates_batch.clear()
        rate_providers_batch.clear()
        rejected_batch.clear()

    def reject(raw_item: dict, price: dict, refs, reason: str) -> None:
        nonlocal rejected_count
        rejected_count += 1
        rejected_reasons[reason] += 1
        raw = {
            key: raw_item.get(key)
            for key in (
                "negotiation_arrangement",
                "name",
                "billing_code_type",
                "billing_code_type_version",
                "billing_code",
                "description",
            )
        }
        raw["negotiated_price"] = price
        raw["provider_references"] = refs
        rejected_batch.append(
            (
                "rates",
                reason,
                json.dumps(raw, ensure_ascii=False, default=str),
            )
        )

    print(f"Loading rates from {json_path} ...", flush=True)
    with open(json_path, "rb") as handle:
        items = ijson.items(handle, "in_network.item", use_float=True)
        for item in items:
            if args.limit is not None and items_processed >= args.limit:
                break
            items_processed += 1

            item_clean = {
                "billing_code_type": clean_text(item.get("billing_code_type")),
                "billing_code_type_version": clean_text(
                    item.get("billing_code_type_version")
                ),
                "billing_code": clean_text(item.get("billing_code")),
                "name": clean_text(item.get("name")),
                "description": clean_text(item.get("description")),
                "negotiation_arrangement": clean_text(
                    item.get("negotiation_arrangement")
                ),
            }

            for rate_group in item.get("negotiated_rates") or []:
                refs_raw = rate_group.get("provider_references") or []
                ref_ids = sorted(split_list(refs_raw))
                provider_group_id = "|".join(ref_ids)
                unknown_group = (
                    not ref_ids
                    or any(pg not in known_provider_groups for pg in ref_ids)
                )
                bad_npi_group = any(pg in bad_npi_groups for pg in ref_ids)

                for price in rate_group.get("negotiated_prices") or []:
                    rates_read += 1
                    processed_since_flush += 1

                    raw_rate = price.get("negotiated_rate")
                    rate_missing = raw_rate is None or (
                        isinstance(raw_rate, str) and raw_rate.strip() == ""
                    )
                    reasons = []
                    if item_clean["billing_code"] == "":
                        reasons.append("missing_billing_code")
                    if rate_missing:
                        reasons.append("missing_negotiated_rate")

                    negotiated_rate = None
                    if not rate_missing:
                        try:
                            negotiated_rate = float(raw_rate)
                        except (TypeError, ValueError):
                            reasons.append("invalid_negotiated_rate")

                    if reasons:
                        reject(item, price, refs_raw, ";".join(reasons))
                    else:
                        setting = clean_text(price.get("setting"))
                        negotiated_type = clean_text(price.get("negotiated_type"))
                        billing_class = clean_text(price.get("billing_class"))
                        place_of_service_code = join_list(price.get("service_code"))
                        modifier = join_list(price.get("billing_code_modifier"))
                        expiration_date = clean_date(price.get("expiration_date"))
                        additional_information = clean_text(
                            price.get("additional_information")
                        )

                        flags = []
                        if negotiated_rate == 0:
                            flags.append("zero_rate")
                        if (
                            negotiated_type.lower() == "percentage"
                            and negotiated_rate > 1
                        ):
                            flags.append("percentage_gt_1")
                        if unknown_group:
                            flags.append("unknown_provider_group_id")
                        if bad_npi_group:
                            flags.append("npi_not_10_digits")
                        dq_flag = ";".join(flags)

                        hash_fields = [
                            payer_name,
                            last_updated_on,
                            item_clean["billing_code_type"],
                            item_clean["billing_code_type_version"],
                            item_clean["billing_code"],
                            item_clean["name"],
                            item_clean["description"],
                            item_clean["negotiation_arrangement"],
                            setting,
                            billing_class,
                            place_of_service_code,
                            modifier,
                            negotiated_type,
                            negotiated_rate,
                            expiration_date,
                            additional_information,
                            provider_group_id,
                            dq_flag,
                        ]
                        row_hash = row_hash_for(hash_fields)

                        if row_hash in seen_hashes:
                            duplicate_count += 1
                        else:
                            seen_hashes.add(row_hash)
                            rate_id = next_rate_id
                            next_rate_id += 1
                            rates_batch.append(
                                (
                                    rate_id,
                                    payer_name,
                                    last_updated_on,
                                    item_clean["billing_code_type"],
                                    item_clean["billing_code_type_version"],
                                    item_clean["billing_code"],
                                    item_clean["name"],
                                    item_clean["description"],
                                    item_clean["negotiation_arrangement"],
                                    setting,
                                    billing_class,
                                    place_of_service_code,
                                    modifier,
                                    negotiated_type,
                                    negotiated_rate,
                                    expiration_date,
                                    additional_information,
                                    provider_group_id,
                                    dq_flag,
                                    row_hash,
                                )
                            )
                            for provider_group in ref_ids:
                                rate_providers_batch.append(
                                    (rate_id, provider_group)
                                )
                            if dq_flag:
                                dq_counts[dq_flag] += 1

                    if processed_since_flush >= BATCH_SIZE:
                        flush_rates()
                        processed_since_flush = 0

            if items_processed % 5000 == 0:
                print(
                    f"  items={items_processed:,} read={rates_read:,} "
                    f"inserted={rates_inserted + len(rates_batch):,} "
                    f"duplicates={duplicate_count:,} rejected={rejected_count:,}",
                    flush=True,
                )

    flush_rates()

    print("Building indexes ...", flush=True)
    index_started = time.perf_counter()
    create_indexes(conn)
    print(f"Indexes built in {time.perf_counter() - index_started:.1f}s", flush=True)

    conn.execute("PRAGMA optimize")
    conn.commit()

    # Summary counts from the DB.
    rate_count = conn.execute("SELECT COUNT(*) FROM rates").fetchone()[0]
    rate_provider_count = conn.execute(
        "SELECT COUNT(*) FROM rate_providers"
    ).fetchone()[0]
    provider_count = conn.execute("SELECT COUNT(*) FROM providers").fetchone()[0]
    rejected_rows = conn.execute("SELECT COUNT(*) FROM rejected").fetchone()[0]
    conn.close()

    balance = rates_inserted + duplicate_count + rejected_count
    print("")
    print(
        f"read = inserted + duplicates + rejected: "
        f"{rates_read:,} = {rates_inserted:,} + {duplicate_count:,} + {rejected_count:,}"
    )
    if balance != rates_read:
        print(f"WARNING: balance mismatch: read={rates_read:,} sum={balance:,}")
    print(f"rates DB rows: {rate_count:,}")
    print(f"rate_providers DB rows: {rate_provider_count:,}")
    print(f"providers DB rows: {provider_count:,}")
    print(f"rejected DB rows: {rejected_rows:,}")
    print(f"billing items processed: {items_processed:,}")
    if rejected_reasons:
        print("rejected reasons:", dict(rejected_reasons))
    if dq_counts:
        print("dq_flag counts (inserted):", dict(dq_counts))
    print(f"DB: {db_path} ({db_path.stat().st_size / (1024 ** 2):,.2f} MB)")
    print(f"Done in {time.perf_counter() - started:.1f}s")


if __name__ == "__main__":
    main()
